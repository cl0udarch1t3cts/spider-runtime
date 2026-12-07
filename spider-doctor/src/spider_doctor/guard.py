"""Stop the Doctor from burning work on failures it cannot fix by retrying.

Two mechanisms, both stored in ``runtime_state`` so the console can show and
clear them through the Executor API:

* **Breaker** (``doctor_control.breaker``): a *systemic* failure is the
  broker or provider refusing the request (expired login, a model the broker
  does not route, a model the subscription does not serve). It is not the
  task's fault, so the attempt is refunded. After ``threshold`` of them in a
  row the breaker opens and the Doctor claims nothing until an operator
  resumes it. Any attempt that reaches the model resets the count.
* **Quarantine** (``quarantine:<entry_id>``): an entry whose Doctor tasks end
  failed or exhausted ``quarantine_after`` times in a row is set aside: its
  tasks are no longer claimed until an operator releases it. A published
  scraper resets the count.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime

from pymongo import ReturnDocument

logger = logging.getLogger(__name__)

# Refusals by the broker or the model provider, as Hermes prints them when a
# model request fails (the stdout tail of a failed run; launcher._failure_tails).
# Only Hermes runs that exited are considered: an agent reporting that a
# business website answered 403 is the task's problem, not a systemic one.
_HERMES_EXIT = "Hermes Doctor container exited"
_SYSTEMIC = [
    (re.compile(r'"error"\s*:\s*"model not allowed"'), "broker: model not allowed"),
    (re.compile(r"model is not supported when using Codex"), "Codex: model not supported"),
    (re.compile(r"\bHTTP 401: "), "HTTP 401: login rejected"),
    (re.compile(r'\bHTTP 403: \{"error"'), "HTTP 403: broker refused the request"),
]


def systemic_signature(error: str) -> str | None:
    """A short description when ``error`` is a broker/provider refusal."""
    if _HERMES_EXIT not in error:
        return None
    for pattern, description in _SYSTEMIC:
        if pattern.search(error):
            return description
    return None


class MongoGuard:
    def __init__(self, db, *, threshold: int = 3, quarantine_after: int = 3) -> None:
        self.state = db.runtime_state
        self.threshold = threshold
        self.quarantine_after = quarantine_after

    # --- breaker -------------------------------------------------------------

    def halted(self) -> str | None:
        control = self.state.find_one({"_id": "doctor_control"}, {"breaker": 1}) or {}
        breaker = control.get("breaker") or {}
        if breaker.get("open"):
            return str(breaker.get("reason") or "halted")
        return None

    def systemic_failure(self, task_id: str, error: str) -> bool:
        """Count one refusal; return True when this one opened the breaker."""
        now = datetime.now(UTC)
        signature = systemic_signature(error) or "systemic failure"
        control = self.state.find_one_and_update(
            {"_id": "doctor_control"},
            {
                "$inc": {"breaker.failures": 1},
                "$set": {
                    "breaker.last_task": task_id,
                    "breaker.last_error": error[:1000],
                    "breaker.updated_at": now,
                },
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        breaker = control.get("breaker") or {}
        failures = int(breaker.get("failures", 0))
        if failures < self.threshold or breaker.get("open"):
            return False
        reason = f"{failures} attempts in a row refused ({signature})"
        opened = self.state.update_one(
            {"_id": "doctor_control", "breaker.open": {"$ne": True}},
            {"$set": {"breaker.open": True, "breaker.reason": reason, "breaker.since": now}},
        )
        if opened.modified_count:
            logger.error("Doctor halted: %s; last task %s: %s", reason, task_id, error[:300])
            return True
        return False

    def healthy(self) -> None:
        self.state.update_one(
            {"_id": "doctor_control", "breaker.failures": {"$gt": 0}},
            {"$set": {"breaker.failures": 0}},
        )

    # --- quarantine ----------------------------------------------------------

    def quarantined(self) -> set[str]:
        return {
            str(document["entry_id"])
            for document in self.state.find(
                {"_id": {"$regex": "^quarantine:"}, "active": True}, {"entry_id": 1}
            )
            if document.get("entry_id")
        }

    def terminal_failure(self, entry_id: str, error: str) -> bool:
        """Count a task that ended failed/exhausted; True when this one
        quarantined the entry."""
        now = datetime.now(UTC)
        document = self.state.find_one_and_update(
            {"_id": f"quarantine:{entry_id}"},
            {
                "$inc": {"failures": 1},
                "$set": {"entry_id": entry_id, "last_error": error[:1000], "updated_at": now},
                "$setOnInsert": {"active": False},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        failures = int(document.get("failures", 0))
        if failures < self.quarantine_after or document.get("active"):
            return False
        reason = f"{failures} Doctor tasks in a row ended failed or exhausted"
        changed = self.state.update_one(
            {"_id": f"quarantine:{entry_id}", "active": {"$ne": True}},
            {"$set": {"active": True, "since": now, "by": "doctor", "reason": reason}},
        )
        if changed.modified_count:
            logger.warning("entry %s quarantined: %s", entry_id, reason)
            return True
        return False

    def entry_succeeded(self, entry_id: str) -> None:
        self.state.update_one(
            {"_id": f"quarantine:{entry_id}", "failures": {"$gt": 0}},
            {"$set": {"failures": 0}},
        )

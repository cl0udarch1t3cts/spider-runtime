"""Operator retry of Doctor tasks that ended without a published scraper.

A retried task goes back to ``queued`` with a fresh attempt budget, exactly
as if it had just been created, and keeps its history: every retry is
appended to the task's ``retries`` list (``doctor_tasks`` is the audit trail
and is never deleted).

Safety rules:

* ``running``, ``queued`` and ``succeeded`` tasks are never touched.
* A task is only requeued if its entry has no other active task: the unique
  ``active_key`` index allows one active Doctor task per entry, and among
  several candidates for one entry only the most recently updated is taken.
* A repair task whose failure class the Doctor never claims is skipped; it
  would otherwise sit in the queue forever and block its entry.
* Writes are fenced on the status the plan saw, so a task that changed in
  the meantime is reported as lost instead of being overwritten.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from pymongo import DESCENDING
from pymongo.collection import Collection
from pymongo.errors import DuplicateKeyError

from spider_executor.models import FailureClass

# Terminal outcomes an operator may send back to the Doctor.
RETRYABLE_STATUSES = ("exhausted", "failed", "no_website", "human_review_required")
# Bulk retry default: real failures. no_website is a finding and
# human_review_required a migration conflict; both need an explicit choice.
DEFAULT_BULK_STATUSES = ("exhausted", "failed")


@dataclass(frozen=True)
class RetrySelection:
    task_ids: tuple[str, ...] = ()
    entry_ids: tuple[str, ...] = ()
    statuses: tuple[str, ...] = DEFAULT_BULK_STATUSES
    error_contains: str | None = None
    since: datetime | None = None
    limit: int = 200
    all: bool = False

    def __post_init__(self) -> None:
        for status in self.statuses:
            if status not in RETRYABLE_STATUSES:
                raise ValueError(f"status {status} is never retried")
        if not self.statuses:
            raise ValueError("select at least one status")
        if not 1 <= self.limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        filtered = self.task_ids or self.entry_ids or self.error_contains or self.since
        if not filtered and not self.all:
            raise ValueError("narrow the selection or confirm retrying all with all=true")

    def query(self) -> dict:
        query: dict = {"status": {"$in": list(self.statuses)}}
        if self.task_ids:
            query["_id"] = {"$in": list(self.task_ids)}
        if self.entry_ids:
            query["entry_id"] = {"$in": list(self.entry_ids)}
        if self.error_contains:
            query["last_error"] = {"$regex": re.escape(self.error_contains)}
        if self.since is not None:
            query["updated_at"] = {"$gte": self.since}
        return query


def _summary(task: dict, reason: str | None = None) -> dict:
    return {
        "task_id": str(task["_id"]),
        "entry_id": task.get("entry_id"),
        "type": task.get("type"),
        "status": task.get("status"),
        "last_error": (task.get("last_error") or "")[:300] or None,
        "reason": reason,
    }


def _never_claimed(task: dict) -> str | None:
    if task.get("type") != "repair":
        return None
    failure_class = task.get("failure_class")
    try:
        eligible = FailureClass(failure_class).doctor_eligible
    except ValueError:
        eligible = False
    if eligible:
        return None
    return f"repair failure class {failure_class} is never claimed by the Doctor"


def plan_retry(tasks: Collection, selection: RetrySelection) -> tuple[list[dict], list[dict]]:
    """Return ``(retryable, skipped)`` task documents with a skip reason each."""
    candidates = list(
        tasks.find(selection.query()).sort("updated_at", DESCENDING).limit(selection.limit)
    )
    retryable: list[dict] = []
    skipped: list[dict] = []
    chosen_by_entry: dict[str, str] = {}
    for task in candidates:
        entry_id = task.get("entry_id")
        reason = _never_claimed(task)
        if reason is None and not entry_id:
            reason = "task has no entry_id"
        if reason is None and entry_id in chosen_by_entry:
            reason = f"entry {entry_id} already has task {chosen_by_entry[entry_id]} selected for retry"
        if reason is None:
            active = tasks.find_one(
                {"active_key": entry_id, "_id": {"$ne": task["_id"]}}, {"status": 1}
            )
            if active is not None:
                reason = (
                    f"entry {entry_id} already has active task {active['_id']} "
                    f"({active.get('status')})"
                )
        if reason is None:
            chosen_by_entry[entry_id] = str(task["_id"])
            retryable.append(task)
        else:
            skipped.append({**task, "_reason": reason})
    return retryable, skipped


def apply_retry(
    tasks: Collection,
    retryable: list[dict],
    *,
    now: datetime,
    priority: int | None = None,
    source: str = "console",
) -> tuple[list[dict], list[dict]]:
    """Requeue the planned tasks; return ``(retried, lost)``."""
    retried: list[dict] = []
    lost: list[dict] = []
    for task in retryable:
        set_values = {
            "status": "queued",
            "attempts": 0,
            "available_at": now,
            "lease": None,
            "active_key": task["entry_id"],
            "updated_at": now,
            # The previous attempt's outcome moves into the audit entry; left
            # on the task it would read as this retry's result.
            "last_error": None,
            "result": None,
        }
        if priority is not None:
            set_values["priority"] = priority
        audit = {
            "at": now,
            "previous_status": task.get("status"),
            "previous_attempts": int(task.get("attempts", 0)),
            "previous_error": task.get("last_error"),
            "source": source,
        }
        if task.get("result") is not None:
            audit["previous_result"] = task["result"]
        try:
            outcome = tasks.update_one(
                {
                    "_id": task["_id"],
                    "status": task.get("status"),
                    # Either no active slot, or the task holds its own
                    # entry's slot (human_review_required from the repair
                    # budget keeps it).
                    "$or": [
                        {"active_key": {"$exists": False}},
                        {"active_key": task["entry_id"]},
                    ],
                },
                {"$set": set_values, "$push": {"retries": audit}},
            )
        except DuplicateKeyError:
            lost.append(task)
            continue
        (retried if outcome.modified_count == 1 else lost).append(task)
    return retried, lost

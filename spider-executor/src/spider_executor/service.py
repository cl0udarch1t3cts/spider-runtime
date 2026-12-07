from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse
from uuid import uuid4

from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.database import Database
from pymongo.errors import PyMongoError

from spider_contract import entry_contract_from_doctor_result

from spider_executor.model_policy import ModelPolicy
from spider_executor.doctor_retry import (
    RETRYABLE_STATUSES,
    RetrySelection,
    apply_retry,
    plan_retry,
)
from spider_executor.doctor_retry import _summary as _retry_summary
from spider_executor.jobs import MongoJobRepository
from spider_executor.models import (
    Artifact,
    Entry,
    ExecutionJob,
    ExecutionRun,
    FailureClass,
    JobStatus,
    ScrapedRecord,
)


def _encode(model, *, identifier: str | None = None) -> dict:
    document = model.model_dump(mode="python")
    if "id" in document:
        document["_id"] = document.pop("id")
    elif identifier is not None:
        document["_id"] = identifier
    return document


def _decode(model_type, document: dict | None, *, id_field: bool = False):
    if document is None:
        return None
    data = dict(document)
    if id_field:
        data["id"] = str(data.pop("_id"))
    else:
        data.pop("_id", None)
    return model_type.model_validate(data)


class MongoControlService:
    def __init__(
        self,
        db: Database,
        *,
        release_provider: Callable[[], str] | None = None,
        provisioner: Callable[[str], None] | None = None,
    ) -> None:
        self.db = db
        self.jobs = MongoJobRepository(db.execution_jobs)
        self.release_provider = release_provider
        self.provisioner = provisioner

    @staticmethod
    def _activation_key(entry_id: str) -> str:
        return f"activated_entry:{entry_id}"

    def _get_activation(self, entry_id: str, session=None) -> dict | None:
        kwargs = self._session_kwargs(session)
        activation = self.db.runtime_state.find_one(
            {"_id": self._activation_key(entry_id)}, **kwargs
        )
        if activation is not None:
            return activation
        # Pre-multi-entry deployments used one singleton activation record.
        legacy = self.db.runtime_state.find_one({"_id": "activated_entry"}, **kwargs)
        if legacy is not None and legacy.get("entry_id") == entry_id:
            return legacy
        return None

    def ensure_indexes(self) -> None:
        self.jobs.ensure_indexes()
        legacy_activation = self.db.runtime_state.find_one({"_id": "activated_entry"})
        if legacy_activation is not None and isinstance(
            legacy_activation.get("entry_id"), str
        ):
            self.db.runtime_state.replace_one(
                {"_id": self._activation_key(legacy_activation["entry_id"])},
                {
                    "_id": self._activation_key(legacy_activation["entry_id"]),
                    "entry_id": legacy_activation["entry_id"],
                    "scraper_release": legacy_activation.get("scraper_release"),
                },
                upsert=True,
            )
            self.db.runtime_state.delete_one({"_id": "activated_entry"})
        self.db.execution_runs.create_index([("entry_id", ASCENDING), ("started_at", DESCENDING)])
        self.db.records.create_index("run_id", unique=True)
        self.db.artifacts.create_index("run_id", unique=True)
        legacy_tasks = list(
            self.db.doctor_tasks.find(
                {"active_key": {"$exists": True}, "entry_id": {"$exists": True}, "type": {"$in": ["create", "repair"]}},
                {"_id": 1, "entry_id": 1, "type": 1, "active_key": 1},
            )
        )
        tasks_by_entry: dict[str, list[dict]] = {}
        for task in legacy_tasks:
            tasks_by_entry.setdefault(task["entry_id"], []).append(task)
        for entry_id, tasks in tasks_by_entry.items():
            tasks.sort(key=lambda task: (task.get("type") != "create", str(task["_id"])))
            winner, *conflicts = tasks
            self.db.doctor_tasks.update_one(
                {"_id": winner["_id"]},
                {"$set": {"active_key": entry_id}},
            )
            for conflict in conflicts:
                self.db.doctor_tasks.update_one(
                    {"_id": conflict["_id"]},
                    {
                        "$set": {
                            "status": "human_review_required",
                            "migration_error": "conflicting legacy active Doctor task",
                        },
                        "$unset": {"active_key": ""},
                    },
                )
        if "active_repair_per_slug" in self.db.doctor_tasks.index_information():
            self.db.doctor_tasks.drop_index("active_repair_per_slug")
        if "active_doctor_task_per_entry_operation" in self.db.doctor_tasks.index_information():
            self.db.doctor_tasks.drop_index("active_doctor_task_per_entry_operation")
        self.db.doctor_tasks.create_index(
            "active_key",
            name="active_doctor_task_per_entry",
            unique=True,
            sparse=True,
        )

    def ready(self) -> bool:
        try:
            self.db.command("ping")
            return True
        except PyMongoError:
            return False

    def register(self, entry_id: str, businessname: str, address: str) -> dict:
        registration = Entry(entry_id=entry_id, businessname=businessname, address=address)
        entry_id = registration.entry_id
        businessname = registration.businessname
        address = registration.address
        if self.release_provider is None:
            raise RuntimeError("registration requires a spider-scripts release provider")
        base_release = self.release_provider().strip().lower()
        if re.fullmatch(r"[0-9a-f]{40}", base_release) is None:
            raise RuntimeError("release provider did not return a full Git commit SHA")
        now = datetime.now(UTC)
        active_key = entry_id
        with self._transaction() as session:
            kwargs = self._session_kwargs(session)
            existing_entry = self.db.entries.find_one(
                {"_id": entry_id},
                {"businessname": 1, "address": 1},
                **kwargs,
            )
            identity_changed = existing_entry is not None and (
                existing_entry.get("businessname") != businessname
                or existing_entry.get("address") != address
            )
            active_task = self.db.doctor_tasks.find_one(
                {"active_key": active_key},
                {"type": 1, "status": 1},
                **kwargs,
            )
            if identity_changed and active_task is not None and (
                active_task.get("type") != "create"
                or active_task.get("status") != "queued"
            ):
                raise RuntimeError(
                    "cannot correct registration while a non-queued create task is active"
                )
            self.db.entries.update_one(
                {"_id": entry_id},
                {
                    "$set": {
                        "entry_id": entry_id,
                        "businessname": businessname,
                        "address": address,
                        "updated_at": now,
                    },
                    "$setOnInsert": {"created_at": now},
                },
                upsert=True,
                **kwargs,
            )
            self.db.doctor_tasks.update_one(
                {"active_key": active_key},
                {
                    "$setOnInsert": {
                        "_id": str(uuid4()),
                        "active_key": active_key,
                        "entry_id": entry_id,
                        "type": "create",
                        "base_release": base_release,
                        "status": "queued",
                        "priority": 50,
                        "attempts": 0,
                        "max_attempts": 2,
                        "available_at": now,
                        "lease": None,
                        "created_at": now,
                        "updated_at": now,
                        "source_run_id": None,
                        "failure_class": None,
                        "errors": [],
                    }
                },
                upsert=True,
                **kwargs,
            )
            if identity_changed and active_task is not None:
                self.db.doctor_tasks.update_one(
                    {"active_key": active_key, "type": "create", "status": "queued"},
                    {
                        "$set": {
                            "base_release": base_release,
                            "attempts": 0,
                            "max_attempts": 2,
                            "available_at": now,
                            "lease": None,
                            "updated_at": now,
                            "source_run_id": None,
                            "failure_class": None,
                            "errors": [],
                        },
                        "$unset": {
                            "last_error": "",
                            "candidate_sha": "",
                            "candidate_result": "",
                            "result": "",
                        },
                    },
                    **kwargs,
                )
            task = self.db.doctor_tasks.find_one({"active_key": active_key}, **kwargs)
            if task is None:  # Defensive: the upsert and read share one transaction.
                raise RuntimeError("registered Doctor task could not be loaded")
        return {
            "entry_id": entry_id,
            "task_id": str(task["_id"]),
            "status": task["status"],
            "operation": task["type"],
        }

    def consume_doctor_handoff(self, task_id: str) -> ExecutionJob | None:
        task = self.db.doctor_tasks.find_one({"_id": task_id, "status": "succeeded"})
        if task is None:
            return None
        if task.get("handoff_job_id"):
            return self.get_job(str(task["handoff_job_id"]))
        result = task.get("result") or {}
        commit_sha = result.get("commit_sha")
        if not isinstance(commit_sha, str) or re.fullmatch(r"[0-9a-fA-F]{40}", commit_sha) is None:
            return None
        entry_contract = entry_contract_from_doctor_result(result)
        commit_sha = commit_sha.lower()
        entry_id = task["entry_id"]

        # Provisioning may fetch and fast-forward Git, so it must never run in a
        # MongoDB transaction. The provisioner is idempotent at an exact SHA.
        if self.provisioner is not None:
            self.provisioner(commit_sha)

        with self._transaction() as session:
            kwargs = self._session_kwargs(session)
            task = self.db.doctor_tasks.find_one(
                {"_id": task_id, "status": "succeeded"},
                **kwargs,
            )
            if task is None:
                return None
            if task.get("handoff_job_id"):
                return self.get_job(str(task["handoff_job_id"]))
            persisted_result = task.get("result") or {}
            persisted_sha = persisted_result.get("commit_sha")
            if not isinstance(persisted_sha, str) or persisted_sha.lower() != commit_sha:
                return None
            if entry_contract_from_doctor_result(persisted_result) != entry_contract:
                raise RuntimeError("Doctor result metadata changed during handoff")
            entry_updates = {
                "scraper_release": commit_sha,
                "updated_at": datetime.now(UTC),
                **entry_contract,
            }
            # Which model/provider built this scraper (ADR-008 audit); runs
            # copy it so every record is attributable to its builder.
            if isinstance(task.get("model"), str):
                entry_updates["scraper_model"] = task["model"]
            if isinstance(task.get("provider"), str):
                entry_updates["scraper_provider"] = task["provider"]
            if self.db.entries.update_one(
                {"_id": entry_id},
                {"$set": entry_updates},
                **kwargs,
            ).matched_count != 1:
                return None
            self.db.runtime_state.replace_one(
                {"_id": self._activation_key(entry_id)},
                {
                    "_id": self._activation_key(entry_id),
                    "entry_id": entry_id,
                    "scraper_release": commit_sha,
                },
                upsert=True,
                **kwargs,
            )
            job = ExecutionJob(
                entry_id=entry_id,
                idempotency_key=f"doctor-handoff:{task_id}:{commit_sha}",
                trigger="doctor_handoff",
                scraper_release=commit_sha,
            )
            self.db.execution_jobs.update_one(
                {"idempotency_key": job.idempotency_key},
                {"$setOnInsert": _encode(job)},
                upsert=True,
                **kwargs,
            )
            job_document = self.db.execution_jobs.find_one(
                {"idempotency_key": job.idempotency_key},
                **kwargs,
            )
            if job_document is None:
                raise RuntimeError("Doctor handoff job could not be loaded")
            handed_off_job = _decode(ExecutionJob, job_document, id_field=True)
            if handed_off_job is None:
                raise RuntimeError("Doctor handoff job could not be decoded")
            self.db.doctor_tasks.update_one(
                {"_id": task_id, "status": "succeeded"},
                {
                    "$set": {
                        "handoff_job_id": handed_off_job.id,
                        "handed_off_at": datetime.now(UTC),
                    },
                    "$unset": {"active_key": ""},
                },
                **kwargs,
            )
        return handed_off_job

    def consume_next_doctor_handoff(self) -> ExecutionJob | None:
        # A malformed result must not wedge every later handoff: record the
        # error on the offending task and move on to the next pending one.
        pending = self.db.doctor_tasks.find(
            {"status": "succeeded", "handed_off_at": {"$exists": False}},
            sort=[("completed_at", ASCENDING), ("created_at", ASCENDING)],
            limit=25,
        )
        for task in pending:
            try:
                job = self.consume_doctor_handoff(str(task["_id"]))
            except RuntimeError as exc:
                self.db.doctor_tasks.update_one(
                    {"_id": task["_id"]},
                    {"$set": {"handoff_error": str(exc)[:1000]}},
                )
                continue
            if job is not None:
                return job
        return None

    def enqueue(self, job: ExecutionJob) -> ExecutionJob:
        entry = self.get_entry(job.entry_id)
        if entry is None or not entry.scraper_release:
            raise RuntimeError(f"entry {job.entry_id!r} has no activated scraper release")
        activation = self._get_activation(job.entry_id)
        if activation is None or activation.get("scraper_release") != entry.scraper_release:
            raise RuntimeError(f"entry {job.entry_id!r} has no activated scraper release")
        job.scraper_release = entry.scraper_release
        return self.jobs.enqueue(job)

    def enqueue_all(self, trigger: str = "console") -> dict:
        """Enqueue one execution job for every active, activated entry.

        The idempotency key is bucketed by hour, so repeated sweeps within
        the same hour reuse the existing jobs instead of duplicating them.
        Entries without an activated release are skipped, not errors.
        """
        bucket = datetime.now(UTC).strftime("%Y-%m-%dT%H")
        enqueued = 0
        skipped = 0
        quarantined = self.quarantined_entries()
        for document in self.db.entries.find(
            {"active": {"$ne": False}}, {"_id": 1, "scraper_release": 1}
        ):
            entry_id = str(document["_id"])
            if entry_id in quarantined:
                skipped += 1
                continue
            try:
                self.enqueue(
                    ExecutionJob(
                        entry_id=entry_id,
                        idempotency_key=f"scrape-all:{entry_id}:{bucket}",
                        trigger=trigger,
                    )
                )
                enqueued += 1
            except RuntimeError:
                skipped += 1
        return {"enqueued": enqueued, "skipped": skipped}

    def enqueue_failing(self, trigger: str = "console") -> dict:
        """Enqueue a fresh run for every entry whose latest run failed.

        Same hour-bucketed idempotency as enqueue_all, under its own key
        prefix so a targeted retry sweep and a full sweep don't collide.
        """
        bucket = datetime.now(UTC).strftime("%Y-%m-%dT%H")
        enqueued = 0
        skipped = 0
        quarantined = self.quarantined_entries()
        for run in self.list_recent_runs(limit=1000, unresolved=True):
            entry_id = run.get("entry_id")
            if not entry_id:
                continue
            if entry_id in quarantined:
                skipped += 1
                continue
            try:
                self.enqueue(
                    ExecutionJob(
                        entry_id=entry_id,
                        idempotency_key=f"scrape-failed:{entry_id}:{bucket}",
                        trigger=trigger,
                    )
                )
                enqueued += 1
            except RuntimeError:
                skipped += 1
        return {"enqueued": enqueued, "skipped": skipped}

    def is_entry_release_activated(self, entry_id: str, release: str | None) -> bool:
        entry = self.get_entry(entry_id)
        if entry is None or not entry.scraper_release or release != entry.scraper_release:
            return False
        activation = self._get_activation(entry_id)
        return activation is not None and activation.get("scraper_release") == release

    def claim(self, worker_id: str) -> ExecutionJob | None:
        return self.jobs.claim(worker_id)

    def get_job(self, job_id: str) -> ExecutionJob | None:
        return self.jobs.get(job_id)

    def finish_job(self, job_id: str, lease_token: str, status) -> bool:
        return self.jobs.finish(job_id, lease_token, status)

    def put_entry(self, entry: Entry) -> Entry:
        now = datetime.now(UTC)
        document = _encode(entry, identifier=entry.entry_id)
        document.pop("_id")
        document["updated_at"] = now
        document.pop("created_at", None)
        self.db.entries.update_one(
            {"_id": entry.entry_id},
            {"$set": document, "$setOnInsert": {"created_at": entry.created_at}},
            upsert=True,
        )
        return self.get_entry(entry.entry_id)

    def get_entry(self, entry_id: str) -> Entry | None:
        return _decode(Entry, self.db.entries.find_one({"_id": entry_id}))

    def save_run(self, run: ExecutionRun) -> ExecutionRun:
        self.db.execution_runs.replace_one({"_id": run.id}, _encode(run), upsert=True)
        return run

    def list_runs(self, entry_id: str) -> list[ExecutionRun]:
        return [
            _decode(ExecutionRun, document, id_field=True)
            for document in self.db.execution_runs.find({"entry_id": entry_id}).sort("started_at", DESCENDING)
        ]

    def save_record(self, run_id: str, record: ScrapedRecord) -> str:
        record_id = str(uuid4())
        document = record.model_dump(mode="python")
        document.update({"_id": record_id, "run_id": run_id})
        self.db.records.insert_one(document)
        return record_id

    def get_record(self, record_id: str) -> ScrapedRecord | None:
        document = self.db.records.find_one({"_id": record_id})
        if document is None:
            return None
        document.pop("_id", None)
        document.pop("run_id", None)
        return ScrapedRecord.model_validate(document)

    def _upsert_doctor_task(
        self,
        entry_id: str,
        run_id: str,
        failure_class: str,
        errors: list[str],
        *,
        session=None,
        operator: bool = False,
    ) -> None:
        now = datetime.now(UTC)
        active_key = entry_id
        kwargs = self._session_kwargs(session)
        latest = {
            "source_run_id": run_id,
            "failure_class": failure_class,
            "errors": errors,
            "updated_at": now,
        }
        if not operator and self.db.runtime_state.find_one(
            {"_id": f"quarantine:{entry_id}", "active": True}, {"_id": 1}, **kwargs
        ):
            # Quarantined: no automatic repairs until an operator releases it.
            return
        active = self.db.doctor_tasks.find_one({"active_key": active_key}, **kwargs)
        if active is not None:
            if active.get("type") == "repair" and active.get("status") == "queued":
                self.db.doctor_tasks.update_one({"_id": active["_id"]}, {"$set": latest}, **kwargs)
            return

        entry = self.db.entries.find_one({"_id": entry_id}, {"repair_attempts": 1}, **kwargs)
        repair_attempts = int((entry or {}).get("repair_attempts", 0))
        # The budget bounds automatic repair loops. An operator request is the
        # human review it waits for, so it bypasses the cap (but still counts).
        review_required = repair_attempts >= 2 and not operator
        if not review_required:
            self.db.entries.update_one(
                {"_id": entry_id},
                {"$inc": {"repair_attempts": 1}, "$set": {"updated_at": now}},
                **kwargs,
            )
        self.db.doctor_tasks.update_one(
            {"active_key": active_key},
            {
                "$setOnInsert": {
                    "_id": str(uuid4()),
                    "active_key": active_key,
                    "entry_id": entry_id,
                    "type": "repair",
                    "status": "human_review_required" if review_required else "queued",
                    "repair_sequence": repair_attempts + 1,
                    "requested_by": "operator" if operator else "executor",
                    "priority": 50,
                    "attempts": 0,
                    "max_attempts": 2,
                    "available_at": now,
                    "lease": None,
                    "created_at": now,
                    **latest,
                }
            },
            upsert=True,
            **kwargs,
        )

    def ensure_doctor_task(
        self,
        entry_id: str,
        run_id: str,
        failure_class: str,
        errors: list[str],
        *,
        operator: bool = False,
    ) -> None:
        with self._transaction() as session:
            self._upsert_doctor_task(
                entry_id, run_id, failure_class, errors, session=session, operator=operator
            )

    def auto_repair_enabled(self) -> bool:
        # Operator policy: automatic Doctor referral is suspended by default;
        # broken scrapes are sent manually via request_repair.
        document = self.db.runtime_state.find_one({"_id": "auto_repair"})
        return bool(document and document.get("enabled"))

    def set_auto_repair(self, enabled: bool) -> bool:
        self.db.runtime_state.update_one(
            {"_id": "auto_repair"}, {"$set": {"enabled": bool(enabled)}}, upsert=True
        )
        return bool(enabled)

    def request_repair(self, run_id: str) -> dict | None:
        """Operator-initiated repair for a recorded run.

        Unlike the worker's automatic path this ignores failure-class
        gating (a human decided the scrape doesn't work) and bypasses the
        repair budget; per-entry dedupe applies, and a quarantined entry is
        refused until it is released.
        """
        run = self.db.execution_runs.find_one({"_id": run_id})
        if run is None or not run.get("entry_id"):
            return None
        self._refuse_if_quarantined(str(run["entry_id"]))
        entry_id = run["entry_id"]
        errors = [str(error) for error in run.get("errors") or []]
        failure_class = run.get("failure_class")
        try:
            claimable = FailureClass(failure_class).doctor_eligible
        except ValueError:
            claimable = False
        if not claimable:
            # The Doctor only claims repairs of code-level failures. An
            # operator decision overrides that; the run's own class stays
            # visible in the task's errors.
            errors = [
                f"operator requested repair; run failure class: {failure_class or 'none'}",
                *errors,
            ]
            failure_class = FailureClass.OPERATOR_REQUESTED.value
        self.ensure_doctor_task(entry_id, run_id, failure_class, errors, operator=True)
        task = self.db.doctor_tasks.find_one({"active_key": entry_id})
        if task is None:
            return {"task_id": None, "entry_id": entry_id, "status": "unknown"}
        return {
            "task_id": str(task["_id"]),
            "entry_id": entry_id,
            "status": task.get("status"),
        }

    # --- operator retry of Doctor tasks ---------------------------------------

    def retry_doctor_tasks(
        self,
        selection: RetrySelection,
        *,
        apply: bool,
        now: datetime | None = None,
        priority: int | None = None,
    ) -> dict:
        """Preview (``apply=False``) or requeue Doctor tasks; see doctor_retry."""
        now = now or datetime.now(UTC)
        retryable, skipped = plan_retry(self.db.doctor_tasks, selection)
        retried: list[dict] = []
        lost: list[dict] = []
        if apply:
            retried, lost = apply_retry(
                self.db.doctor_tasks, retryable, now=now, priority=priority
            )
        return {
            "dry_run": not apply,
            "retryable": [_retry_summary(task) for task in retryable],
            "skipped": [_retry_summary(task, task["_reason"]) for task in skipped],
            "retried": [_retry_summary(task) for task in retried],
            "lost": [
                _retry_summary(task, "task changed before it could be requeued") for task in lost
            ],
        }

    def retry_doctor_task(self, task_id: str, *, now: datetime | None = None) -> dict | None:
        """Per-task retry: any terminal failure status, at raised priority."""
        task = self.db.doctor_tasks.find_one({"_id": task_id}, {"entry_id": 1, "status": 1})
        if task is None:
            return None
        status = task.get("status")
        entry_id = task.get("entry_id")
        if status not in RETRYABLE_STATUSES:
            reason = f"status {status} is never retried"
            return {"task_id": task_id, "entry_id": entry_id, "status": status, "retried": False, "reason": reason}
        outcome = self.retry_doctor_tasks(
            RetrySelection(task_ids=(task_id,), statuses=RETRYABLE_STATUSES),
            apply=True,
            now=now,
            priority=60,
        )
        if outcome["retried"]:
            return {"task_id": task_id, "entry_id": entry_id, "status": "queued", "retried": True, "reason": None}
        refused = (outcome["skipped"] or outcome["lost"])[0]
        return {
            "task_id": task_id,
            "entry_id": entry_id,
            "status": status,
            "retried": False,
            "reason": refused["reason"],
        }

    def request_doctor(self, entry_id: str) -> dict | None:
        """Operator trigger for one entry: create a scraper or repair it.

        Without an activated scraper this is a create task (as on
        registration); with one, a repair of the entry's latest run. An
        entry that already has an active Doctor task gets that task back
        instead of a duplicate.
        """
        entry = self.db.entries.find_one({"_id": entry_id})
        if entry is None:
            return None
        self._refuse_if_quarantined(entry_id)
        active = self.db.doctor_tasks.find_one({"active_key": entry_id})
        if active is not None and active.get("status") == "human_review_required":
            # Parked by the repair budget; this request is the human review.
            outcome = self.retry_doctor_task(str(active["_id"]))
            if outcome is not None and outcome["retried"]:
                requeued = self.db.doctor_tasks.find_one({"_id": active["_id"]})
                return self._doctor_request_view(requeued or active, created=True)
        if active is not None:
            return self._doctor_request_view(active, created=False)
        if not entry.get("scraper_release"):
            businessname = entry.get("businessname")
            address = entry.get("address")
            if not businessname or not address:
                raise ValueError("entry has no business name and address to build a scraper from")
            registration = self.register(entry_id, businessname, address)
            task = self.db.doctor_tasks.find_one({"_id": registration["task_id"]})
        else:
            latest = self.db.execution_runs.find_one(
                {"entry_id": entry_id}, sort=[("started_at", DESCENDING)]
            )
            if latest is None:
                raise ValueError(
                    "entry has a scraper but no execution run to repair yet; "
                    "trigger an execution first"
                )
            self.request_repair(str(latest["_id"]))
            task = self.db.doctor_tasks.find_one({"active_key": entry_id})
        if task is None:
            raise RuntimeError("Doctor task was not created")
        return self._doctor_request_view(task, created=True)

    @staticmethod
    def _doctor_request_view(task: dict, *, created: bool) -> dict:
        return {
            "task_id": str(task["_id"]),
            "entry_id": task.get("entry_id"),
            "type": task.get("type"),
            "status": task.get("status"),
            "created": created,
        }

    def doctor_task_count(self) -> int:
        return self.db.doctor_tasks.count_documents({})

    # --- entry quarantine and Doctor halt (spider_doctor.guard) -------------

    @staticmethod
    def _quarantine_view(document: dict) -> dict:
        return {
            "entry_id": document.get("entry_id"),
            "active": bool(document.get("active")),
            "by": document.get("by"),
            "reason": document.get("reason"),
            "since": document.get("since"),
            "failures": int(document.get("failures", 0)),
            "last_error": document.get("last_error"),
        }

    def quarantined_entries(self) -> dict[str, dict]:
        return {
            str(document["entry_id"]): self._quarantine_view(document)
            for document in self.db.runtime_state.find(
                {"_id": {"$regex": "^quarantine:"}, "active": True}
            )
            if document.get("entry_id")
        }

    def _refuse_if_quarantined(self, entry_id: str) -> None:
        document = self.db.runtime_state.find_one(
            {"_id": f"quarantine:{entry_id}", "active": True}, {"reason": 1}
        )
        if document is not None:
            raise ValueError(
                f"entry {entry_id} is quarantined ({document.get('reason') or 'no reason'}); "
                "release it first"
            )

    def quarantine_entry(self, entry_id: str, reason: str | None) -> dict | None:
        """Set an entry aside: no Doctor claims, automatic repairs or sweeps."""
        if self.db.entries.find_one({"_id": entry_id}, {"_id": 1}) is None:
            return None
        now = datetime.now(UTC)
        document = self.db.runtime_state.find_one_and_update(
            {"_id": f"quarantine:{entry_id}"},
            {
                "$set": {
                    "entry_id": entry_id,
                    "active": True,
                    "by": "operator",
                    "reason": (reason or "").strip() or "quarantined by an operator",
                    "since": now,
                    "updated_at": now,
                },
                "$setOnInsert": {"failures": 0},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return self._quarantine_view(document)

    def release_quarantine(self, entry_id: str) -> dict | None:
        if self.db.entries.find_one({"_id": entry_id}, {"_id": 1}) is None:
            return None
        now = datetime.now(UTC)
        document = self.db.runtime_state.find_one_and_update(
            {"_id": f"quarantine:{entry_id}"},
            {
                "$set": {
                    "entry_id": entry_id,
                    "active": False,
                    "failures": 0,
                    "released_at": now,
                    "updated_at": now,
                }
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return self._quarantine_view(document)

    def doctor_halt(self) -> dict | None:
        control = self.db.runtime_state.find_one({"_id": "doctor_control"}, {"breaker": 1}) or {}
        breaker = control.get("breaker") or {}
        if not breaker.get("open"):
            return None
        return {
            "reason": breaker.get("reason"),
            "since": breaker.get("since"),
            "last_task": breaker.get("last_task"),
            "last_error": breaker.get("last_error"),
        }

    def clear_doctor_halt(self) -> None:
        self.db.runtime_state.update_one(
            {"_id": "doctor_control"},
            {"$set": {"breaker.open": False, "breaker.failures": 0, "updated_at": datetime.now(UTC)}},
        )

    # --- doctor pause control ------------------------------------------------

    def doctor_paused(self) -> bool:
        control = self.db.runtime_state.find_one({"_id": "doctor_control"})
        return bool(control and control.get("paused"))

    def set_doctor_paused(self, paused: bool) -> bool:
        # $set, not replace: the same document carries the budget override.
        self.db.runtime_state.update_one(
            {"_id": "doctor_control"},
            {"$set": {"paused": bool(paused), "updated_at": datetime.now(UTC)}},
            upsert=True,
        )
        return bool(paused)

    def doctor_budget(self) -> dict:
        control = self.db.runtime_state.find_one({"_id": "doctor_control"}) or {}
        daily = control.get("daily_percent")
        reserve = control.get("reserve_percent")
        return {
            "daily_percent": float(daily) if daily is not None else None,
            "reserve_percent": float(reserve) if reserve is not None else None,
        }

    def set_doctor_budget(
        self,
        daily_percent: float | None = None,
        reserve_percent: float | None = None,
    ) -> dict:
        updates: dict = {"updated_at": datetime.now(UTC)}
        if daily_percent is not None:
            if not 0 < daily_percent <= 100:
                raise ValueError("daily_percent must be within (0, 100]")
            updates["daily_percent"] = float(daily_percent)
        if reserve_percent is not None:
            if not 0 <= reserve_percent < 100:
                raise ValueError("reserve_percent must be within [0, 100)")
            updates["reserve_percent"] = float(reserve_percent)
        self.db.runtime_state.update_one(
            {"_id": "doctor_control"}, {"$set": updates}, upsert=True
        )
        return self.doctor_budget()

    # --- Doctor model policy (ADR-008) ----------------------------------------

    def model_policy(self) -> dict:
        document = self.db.runtime_state.find_one({"_id": "model_policy"}) or {}
        try:
            policy = ModelPolicy.model_validate(
                {key: document.get(key) for key in ("rules", "split", "default_model", "budget_fallback_model")
                 if document.get(key) is not None}
            ).document()
        except ValueError:
            # Hand-edited and invalid: show it raw so the operator can fix it.
            policy = {
                "rules": document.get("rules") or [],
                "split": document.get("split") or [],
                "default_model": document.get("default_model"),
                "budget_fallback_model": document.get("budget_fallback_model"),
            }
        return {**policy, "updated_at": document.get("updated_at")}

    def set_model_policy(self, policy: dict | ModelPolicy) -> dict:
        validated = policy if isinstance(policy, ModelPolicy) else ModelPolicy.model_validate(policy)
        # Replace, not $set: the saved form is the whole policy.
        self.db.runtime_state.replace_one(
            {"_id": "model_policy"},
            {**validated.document(), "updated_at": datetime.now(UTC)},
            upsert=True,
        )
        return self.model_policy()

    def clear_model_policy(self) -> dict:
        self.db.runtime_state.delete_one({"_id": "model_policy"})
        return self.model_policy()

    # --- read-only console listings -----------------------------------------

    def list_entries(self) -> list[dict]:
        last_scraped = {
            item["_id"]: item["at"]
            for item in self.db.execution_runs.aggregate(
                [
                    {"$match": {"status": "succeeded", "entry_id": {"$type": "string"}}},
                    {"$group": {"_id": "$entry_id", "at": {"$max": "$started_at"}}},
                ]
            )
        }
        # Latest run and latest Doctor task per entry, projected to the few
        # fields the list shows (runs carry log tails; never group $$ROOT).
        last_runs = {
            item["_id"]: {
                "id": str(item["run_id"]),
                "status": item.get("status"),
                "failure_class": item.get("failure_class"),
                "error": (item.get("errors") or [None])[0],
                "started_at": item.get("started_at"),
                "finished_at": item.get("finished_at"),
            }
            for item in self.db.execution_runs.aggregate(
                [
                    {"$match": {"entry_id": {"$type": "string"}}},
                    {"$sort": {"started_at": DESCENDING}},
                    {
                        "$group": {
                            "_id": "$entry_id",
                            "run_id": {"$first": "$_id"},
                            "status": {"$first": "$status"},
                            "failure_class": {"$first": "$failure_class"},
                            "errors": {"$first": "$errors"},
                            "started_at": {"$first": "$started_at"},
                            "finished_at": {"$first": "$finished_at"},
                        }
                    },
                ]
            )
        }
        last_tasks = {
            item["_id"]: {
                "id": str(item["task_id"]),
                "type": item.get("type"),
                "status": item.get("status"),
                "last_error": item.get("last_error"),
                "updated_at": item.get("updated_at"),
            }
            for item in self.db.doctor_tasks.aggregate(
                [
                    {"$match": {"entry_id": {"$type": "string"}}},
                    {"$sort": {"updated_at": DESCENDING}},
                    {
                        "$group": {
                            "_id": "$entry_id",
                            "task_id": {"$first": "$_id"},
                            "type": {"$first": "$type"},
                            "status": {"$first": "$status"},
                            "last_error": {"$first": "$last_error"},
                            "updated_at": {"$first": "$updated_at"},
                        }
                    },
                ]
            )
        }
        quarantined = self.quarantined_entries()
        # View dicts, not Entry models: pre-contract entry documents lack
        # entry_id/businessname and must still be listable.
        return [
            {
                "id": str(document["_id"]),
                "businessname": document.get("businessname") or document.get("name"),
                "website": document.get("website"),
                "active": bool(document.get("active", True)),
                "scraper_release": document.get("scraper_release"),
                "created_at": document.get("created_at"),
                "updated_at": document.get("updated_at"),
                "last_scraped_at": last_scraped.get(str(document["_id"])),
                "last_run": last_runs.get(str(document["_id"])),
                "last_doctor_task": last_tasks.get(str(document["_id"])),
                "quarantine": quarantined.get(str(document["_id"])),
            }
            for document in self.db.entries.find().sort("updated_at", DESCENDING)
        ]

    def list_recent_runs(self, limit: int = 50, unresolved: bool = False) -> list[dict]:
        failed_attempts: dict[str, int] = {}
        if unresolved:
            # Latest run per entry, kept only while that latest run is not a
            # success: a failure a later run already fixed is history. The
            # status history yields the consecutive-failure streak ("tries").
            grouped = self.db.execution_runs.aggregate(
                [
                    {"$match": {"entry_id": {"$type": "string"}}},
                    {"$sort": {"started_at": DESCENDING}},
                    {
                        "$group": {
                            "_id": "$entry_id",
                            "doc": {"$first": "$$ROOT"},
                            "statuses": {"$push": "$status"},
                        }
                    },
                    {"$match": {"doc.status": {"$ne": "succeeded"}}},
                    {"$sort": {"doc.started_at": DESCENDING}},
                    {"$limit": limit},
                ]
            )
            documents = []
            for item in grouped:
                documents.append(item["doc"])
                streak = 0
                for status in item["statuses"]:
                    if status == "succeeded":
                        break
                    streak += 1
                failed_attempts[str(item["doc"]["_id"])] = streak
        else:
            documents = (
                self.db.execution_runs.find().sort("started_at", DESCENDING).limit(limit)
            )
        # View dicts, not ExecutionRun models: legacy run documents (e.g.
        # missing entry_id) must still be listable.
        return [
            {
                "id": str(document["_id"]),
                "job_id": document.get("job_id"),
                "entry_id": document.get("entry_id"),
                "scraper_release": document.get("scraper_release"),
                "scraper_model": document.get("scraper_model"),
                "scraper_provider": document.get("scraper_provider"),
                "status": document.get("status"),
                "failure_class": document.get("failure_class"),
                "record_id": document.get("record_id"),
                "errors": [str(error) for error in document.get("errors") or []],
                "failed_attempts": failed_attempts.get(str(document["_id"])),
                "started_at": document.get("started_at"),
                "finished_at": document.get("finished_at"),
            }
            for document in documents
        ]

    def get_run_log(self, run_id: str) -> dict | None:
        document = self.db.execution_runs.find_one({"_id": run_id})
        if document is None:
            return None
        return {
            "id": str(document["_id"]),
            "entry_id": document.get("entry_id"),
            "status": document.get("status"),
            "failure_class": document.get("failure_class"),
            "errors": [str(error) for error in document.get("errors") or []],
            "log_tail": document.get("log_tail"),
        }

    def list_doctor_tasks(
        self,
        limit: int = 50,
        status: str | None = None,
        entry_id: str | None = None,
    ) -> list[dict]:
        tasks = []
        query: dict = {"status": status} if status else {}
        if entry_id:
            query["entry_id"] = entry_id
        for document in (
            self.db.doctor_tasks.find(query).sort("updated_at", DESCENDING).limit(limit)
        ):
            lease = document.get("lease")
            # Generation timing recorded by the Doctor worker; the published
            # result wins over a pending candidate payload.
            result = document.get("result") or document.get("candidate_result") or {}
            metadata = result.get("metadata") if isinstance(result, dict) else None
            metadata = metadata if isinstance(metadata, dict) else {}
            tasks.append(
                {
                    "id": str(document["_id"]),
                    "entry_id": document.get("entry_id"),
                    "type": document.get("type"),
                    "status": document.get("status"),
                    "attempts": int(document.get("attempts", 0)),
                    "max_attempts": int(document.get("max_attempts", 0)),
                    "failure_class": document.get("failure_class"),
                    "last_error": document.get("last_error"),
                    "candidate_sha": document.get("candidate_sha"),
                    "model": document.get("model"),
                    "attempt_seconds": metadata.get("attempt_seconds"),
                    "hermes_seconds": metadata.get("hermes_seconds"),
                    "available_at": document.get("available_at"),
                    "created_at": document.get("created_at"),
                    "updated_at": document.get("updated_at"),
                    # The fencing token stays private to the Doctor.
                    "lease": {
                        "worker_id": lease.get("worker_id"),
                        "expires_at": lease.get("expires_at"),
                    }
                    if isinstance(lease, dict)
                    else None,
                }
            )
        return tasks

    def stats(self) -> dict:
        def by_status(collection) -> dict[str, int]:
            return {
                str(group["_id"]): int(group["count"])
                for group in collection.aggregate(
                    [{"$group": {"_id": "$status", "count": {"$sum": 1}}}]
                )
            }

        return {
            "entries": self.db.entries.count_documents({}),
            "records": self.db.records.count_documents({}),
            "doctor_tasks": by_status(self.db.doctor_tasks),
            "execution_jobs": by_status(self.db.execution_jobs),
            "execution_runs": by_status(self.db.execution_runs),
            "doctor_paused": self.doctor_paused(),
            "doctor_halted": self.doctor_halt(),
            "doctor_budget": self.doctor_budget(),
            "doctor_throughput": self._doctor_throughput(),
        }

    def _doctor_throughput(self) -> dict:
        now = datetime.now(UTC)
        terminal = ["succeeded", "failed", "exhausted", "human_review_required"]

        def count(statuses: list[str], since: datetime) -> int:
            return self.db.doctor_tasks.count_documents(
                {"status": {"$in": statuses}, "updated_at": {"$gte": since}}
            )

        hour = now - timedelta(hours=1)
        day = now - timedelta(hours=24)
        return {
            "succeeded_1h": count(["succeeded"], hour),
            "succeeded_24h": count(["succeeded"], day),
            "finished_1h": count(terminal, hour),
            "finished_24h": count(terminal, day),
        }

    @contextmanager
    def _transaction(self):
        client = self.db.client
        if type(client).__module__.startswith("mongomock"):
            yield None
            return
        with client.start_session() as session, session.start_transaction():
            yield session

    @staticmethod
    def _session_kwargs(session) -> dict:
        return {"session": session} if session is not None else {}

    def complete_success(
        self,
        job: ExecutionJob,
        run: ExecutionRun,
        record: ScrapedRecord,
        artifact: Artifact,
    ) -> bool:
        if job.lease is None:
            return False
        with self._transaction() as session:
            kwargs = self._session_kwargs(session)
            result = self.db.execution_jobs.update_one(
                {
                    "_id": job.id,
                    "status": str(JobStatus.RUNNING),
                    "lease.token": job.lease.token,
                },
                {
                    "$set": {
                        "status": str(JobStatus.SUCCEEDED),
                        "lease": None,
                        "updated_at": datetime.now(UTC),
                    }
                },
                **kwargs,
            )
            if result.modified_count != 1:
                return False
            run.status = JobStatus.SUCCEEDED
            run.record_id = run.id
            run.finished_at = datetime.now(UTC)
            record_document = record.model_dump(mode="python")
            record_document.update({"_id": run.id, "run_id": run.id})
            self.db.records.replace_one({"_id": run.id}, record_document, upsert=True, **kwargs)
            self.db.execution_runs.replace_one({"_id": run.id}, _encode(run), upsert=True, **kwargs)
            artifact_document = artifact.model_dump(mode="python")
            artifact_document.update({"_id": run.id, "run_id": run.id})
            self.db.artifacts.replace_one({"_id": run.id}, artifact_document, upsert=True, **kwargs)
            # The Doctor's free-form result metadata often omits the website;
            # a validated production record is authoritative enough to fill
            # the gap (never to overwrite an existing value).
            parsed = urlparse(record.website) if record.website else None
            if parsed and parsed.scheme in {"http", "https"} and parsed.hostname:
                self.db.entries.update_one(
                    {"_id": run.entry_id, "website": {"$in": [None, ""]}},
                    {"$set": {"website": record.website, "updated_at": datetime.now(UTC)}},
                    **kwargs,
                )
        return True

    def complete_failure(
        self,
        job: ExecutionJob,
        run: ExecutionRun,
        failure: FailureClass,
        errors: list[str],
    ) -> bool:
        if job.lease is None:
            return False
        with self._transaction() as session:
            kwargs = self._session_kwargs(session)
            result = self.db.execution_jobs.update_one(
                {
                    "_id": job.id,
                    "status": str(JobStatus.RUNNING),
                    "lease.token": job.lease.token,
                },
                {
                    "$set": {
                        "status": str(JobStatus.FAILED),
                        "lease": None,
                        "updated_at": datetime.now(UTC),
                    }
                },
                **kwargs,
            )
            if result.modified_count != 1:
                return False
            run.status = JobStatus.FAILED
            run.failure_class = failure
            run.errors = errors
            run.finished_at = datetime.now(UTC)
            self.db.execution_runs.replace_one({"_id": run.id}, _encode(run), upsert=True, **kwargs)
            if failure.doctor_eligible and self.auto_repair_enabled():
                self._upsert_doctor_task(
                    run.entry_id,
                    run.id,
                    str(failure),
                    errors,
                    session=session,
                )
        return True

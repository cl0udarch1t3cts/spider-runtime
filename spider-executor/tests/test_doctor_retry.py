from datetime import UTC, datetime, timedelta

import mongomock
import pytest

from spider_executor.doctor_retry import RetrySelection, apply_retry, plan_retry
from spider_executor.service import MongoControlService

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
AUTH_ERROR = "RuntimeError: Hermes Doctor container exited 1: [hermes] WARNING: ..."


@pytest.fixture
def service():
    control = MongoControlService(mongomock.MongoClient().spider)
    control.ensure_indexes()
    return control


def add(service, task_id, *, entry_id=None, status="exhausted", type_="create", **fields):
    document = {
        "_id": task_id,
        "entry_id": entry_id or task_id,
        "type": type_,
        "status": status,
        "attempts": 2,
        "max_attempts": 2,
        "priority": 50,
        "lease": None,
        "errors": [],
        "last_error": AUTH_ERROR,
        "available_at": NOW - timedelta(hours=3),
        "created_at": NOW - timedelta(hours=4),
        "updated_at": NOW - timedelta(hours=2),
        **fields,
    }
    if status in {"queued", "running"}:
        document["active_key"] = document["entry_id"]
    service.db.doctor_tasks.insert_one(document)


def preview(service, selection):
    outcome = service.retry_doctor_tasks(selection, apply=False, now=NOW)
    return {item["task_id"]: item.get("reason") for item in outcome["retryable"] + outcome["skipped"]}


# --- selection ---------------------------------------------------------------


def test_bulk_selects_exhausted_and_failed_by_default(service) -> None:
    add(service, "a", status="exhausted")
    add(service, "b", status="failed")
    add(service, "c", status="no_website")
    add(service, "d", status="succeeded")

    assert preview(service, RetrySelection(all=True)) == {"a": None, "b": None}


def test_explicit_status_includes_terminal_findings(service) -> None:
    add(service, "a", status="no_website")

    assert preview(service, RetrySelection(statuses=("no_website",), all=True)) == {"a": None}


def test_never_retries_running_queued_or_succeeded() -> None:
    for status in ("running", "queued", "succeeded"):
        with pytest.raises(ValueError, match="never retried"):
            RetrySelection(statuses=(status,), all=True)


def test_filters_by_error_text_and_time(service) -> None:
    add(service, "auth", updated_at=NOW - timedelta(hours=1))
    add(service, "old", updated_at=NOW - timedelta(days=3))
    add(service, "other", last_error="publish gate rejected the scraper", updated_at=NOW)

    selection = RetrySelection(error_contains="container exited 1", since=NOW - timedelta(hours=6))

    assert preview(service, selection) == {"auth": None}


def test_error_text_is_matched_literally(service) -> None:
    add(service, "a", last_error="exited 1 (code)")

    assert preview(service, RetrySelection(error_contains="exited 1 (code)")) == {"a": None}
    assert preview(service, RetrySelection(error_contains="exited .")) == {}


def test_filters_by_entry_and_limit(service) -> None:
    for index in range(5):
        add(service, f"t{index}")

    assert set(preview(service, RetrySelection(entry_ids=("t1", "t2")))) == {"t1", "t2"}
    assert len(preview(service, RetrySelection(all=True, limit=3))) == 3


def test_bulk_requires_a_filter_or_all() -> None:
    with pytest.raises(ValueError, match="all"):
        RetrySelection()


# --- skip rules --------------------------------------------------------------


def test_skips_entry_that_already_has_an_active_task(service) -> None:
    add(service, "old", entry_id="business-1")
    add(service, "new", entry_id="business-1", status="queued")

    assert preview(service, RetrySelection(all=True)) == {
        "old": "entry business-1 already has active task new (queued)"
    }


def test_only_one_task_per_entry_is_retried(service) -> None:
    add(service, "newer", entry_id="business-1", updated_at=NOW - timedelta(hours=1))
    add(service, "older", entry_id="business-1", updated_at=NOW - timedelta(hours=2))

    assert preview(service, RetrySelection(all=True)) == {
        "newer": None,
        "older": "entry business-1 already has task newer selected for retry",
    }


def test_skips_repair_the_doctor_never_claims(service) -> None:
    add(service, "net", type_="repair", failure_class="NETWORK_TIMEOUT")
    add(service, "op", type_="repair", failure_class="OPERATOR_REQUESTED")
    add(service, "bug", type_="repair", failure_class="SCRAPER_EXCEPTION")

    # Operator-requested repairs are claimable (FailureClass.OPERATOR_REQUESTED).
    assert preview(service, RetrySelection(all=True)) == {
        "bug": None,
        "op": None,
        "net": "repair failure class NETWORK_TIMEOUT is never claimed by the Doctor",
    }


# --- apply -------------------------------------------------------------------


def test_apply_requeues_with_fresh_budget_and_audit_trail(service) -> None:
    add(service, "a")

    outcome = service.retry_doctor_tasks(RetrySelection(task_ids=("a",)), apply=True, now=NOW)

    task = service.db.doctor_tasks.find_one({"_id": "a"})
    assert [item["task_id"] for item in outcome["retried"]] == ["a"]
    assert task["status"] == "queued"
    assert task["attempts"] == 0
    # Mongo returns naive UTC datetimes.
    assert task["available_at"] == NOW.replace(tzinfo=None)
    assert task["lease"] is None
    assert task["active_key"] == "a"
    assert task["priority"] == 50
    assert task["retries"] == [
        {
            "at": NOW.replace(tzinfo=None),
            "previous_status": "exhausted",
            "previous_attempts": 2,
            "previous_error": AUTH_ERROR,
            "source": "console",
        }
    ]


def test_apply_can_raise_priority(service) -> None:
    add(service, "a")

    service.retry_doctor_tasks(RetrySelection(task_ids=("a",)), apply=True, now=NOW, priority=60)

    assert service.db.doctor_tasks.find_one({"_id": "a"})["priority"] == 60


def test_retried_task_is_claimable_by_the_doctor(service) -> None:
    # Mirrors the Doctor's claim filter (spider_doctor.repository.claim).
    add(service, "a")
    service.retry_doctor_tasks(RetrySelection(task_ids=("a",)), apply=True, now=NOW)

    claimable = service.db.doctor_tasks.find_one(
        {"_id": "a", "status": "queued", "available_at": {"$lte": NOW}, "type": "create"}
    )

    assert claimable is not None


def test_apply_does_not_overwrite_a_task_that_changed_meanwhile(service) -> None:
    add(service, "a")
    retryable, _ = plan_retry(service.db.doctor_tasks, RetrySelection(task_ids=("a",)))
    service.db.doctor_tasks.update_one({"_id": "a"}, {"$set": {"status": "succeeded"}})

    retried, lost = apply_retry(service.db.doctor_tasks, retryable, now=NOW)

    assert retried == []
    assert [task["_id"] for task in lost] == ["a"]
    assert service.db.doctor_tasks.find_one({"_id": "a"})["status"] == "succeeded"


def test_apply_loses_the_race_against_a_new_active_task(service) -> None:
    add(service, "old", entry_id="business-1")
    retryable, _ = plan_retry(service.db.doctor_tasks, RetrySelection(task_ids=("old",)))
    add(service, "new", entry_id="business-1", status="queued")

    retried, lost = apply_retry(service.db.doctor_tasks, retryable, now=NOW)

    assert retried == []
    assert [task["_id"] for task in lost] == ["old"]
    assert service.db.doctor_tasks.find_one({"_id": "old"})["status"] == "exhausted"


def test_dry_run_writes_nothing(service) -> None:
    add(service, "a")

    outcome = service.retry_doctor_tasks(RetrySelection(task_ids=("a",)), apply=False, now=NOW)

    assert outcome["dry_run"] is True
    assert service.db.doctor_tasks.find_one({"_id": "a"})["status"] == "exhausted"


# --- single task (per-row button) ----------------------------------------------


def test_single_retry_allows_any_terminal_failure_status(service) -> None:
    add(service, "a", status="no_website")

    outcome = service.retry_doctor_task("a", now=NOW)

    assert outcome == {"task_id": "a", "entry_id": "a", "status": "queued", "retried": True, "reason": None}


def test_single_retry_reports_why_it_refused(service) -> None:
    add(service, "done", status="succeeded")
    add(service, "old", entry_id="business-1")
    add(service, "new", entry_id="business-1", status="queued")

    assert service.retry_doctor_task("missing", now=NOW) is None
    assert service.retry_doctor_task("done", now=NOW)["reason"] == "status succeeded is never retried"
    assert service.retry_doctor_task("old", now=NOW)["reason"] == (
        "entry business-1 already has active task new (queued)"
    )


def test_retries_a_task_that_holds_its_own_entry_slot(service) -> None:
    # The repair budget parks a task as human_review_required while it keeps
    # the entry's active_key; retrying it must not count as "changed".
    add(service, "parked", status="human_review_required", type_="repair",
        failure_class="SCRAPER_EXCEPTION", active_key="parked")

    outcome = service.retry_doctor_task("parked", now=NOW)

    assert outcome["retried"] is True
    assert service.db.doctor_tasks.find_one({"_id": "parked"})["status"] == "queued"


def test_apply_clears_the_previous_outcome_but_keeps_it_in_the_audit(service) -> None:
    # A requeued task that still shows the last attempt's error and result
    # reads as failed again (a later finding looked like an infra crash).
    result = {"status": "failed", "resolution": "no_reliable_website"}
    add(service, "a", status="failed", result=result)

    service.retry_doctor_tasks(RetrySelection(task_ids=("a",)), apply=True, now=NOW)

    task = service.db.doctor_tasks.find_one({"_id": "a"})
    assert task["last_error"] is None
    assert task["result"] is None
    assert task["retries"][-1]["previous_error"] == AUTH_ERROR
    assert task["retries"][-1]["previous_result"] == result

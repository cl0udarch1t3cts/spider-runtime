from datetime import UTC, datetime, timedelta

import mongomock
import pytest
from fastapi.testclient import TestClient

from spider_executor.api import create_app
from spider_executor.models import Entry, FailureClass
from spider_executor.service import MongoControlService

RELEASE = "a" * 40
BASE = "b" * 40
NOW = datetime.now(UTC)


@pytest.fixture
def service():
    control = MongoControlService(mongomock.MongoClient().spider, release_provider=lambda: BASE)
    control.ensure_indexes()
    return control


def entry(service, entry_id="example", *, release=RELEASE):
    service.put_entry(
        Entry(entry_id=entry_id, businessname="Example AG", address="Bern", scraper_release=release)
    )


def run(service, run_id, *, entry_id="example", status="failed", failure_class=None, age_minutes=10):
    service.db.execution_runs.insert_one(
        {
            "_id": run_id,
            "entry_id": entry_id,
            "status": status,
            "failure_class": failure_class,
            "errors": ["boom"] if status == "failed" else [],
            "scraper_release": RELEASE,
            "started_at": NOW - timedelta(minutes=age_minutes),
        }
    )


# --- operator repairs must be claimable --------------------------------------


def test_operator_requested_is_a_doctor_claimable_failure_class() -> None:
    assert FailureClass.OPERATOR_REQUESTED.doctor_eligible


def test_operator_repair_of_a_non_code_failure_stays_claimable(service) -> None:
    # A network timeout is not something the Doctor repairs on its own, but an
    # operator explicitly asked; the task must not sit unclaimed forever.
    entry(service)
    run(service, "r1", failure_class="NETWORK_TIMEOUT")

    service.request_repair("r1")

    task = service.db.doctor_tasks.find_one({"active_key": "example"})
    assert task["failure_class"] == "OPERATOR_REQUESTED"
    assert task["errors"][0] == "operator requested repair; run failure class: NETWORK_TIMEOUT"


def test_operator_repair_keeps_a_claimable_run_failure_class(service) -> None:
    entry(service)
    run(service, "r1", failure_class="SCRAPER_EXCEPTION")

    service.request_repair("r1")

    assert service.db.doctor_tasks.find_one({"active_key": "example"})["failure_class"] == "SCRAPER_EXCEPTION"


# --- trigger the Doctor for an entry -----------------------------------------


def test_doctor_for_unknown_entry_is_none(service) -> None:
    assert service.request_doctor("missing") is None


def test_doctor_for_entry_without_scraper_creates_one(service) -> None:
    entry(service, release=None)

    outcome = service.request_doctor("example")

    task = service.db.doctor_tasks.find_one({"active_key": "example"})
    assert outcome == {
        "task_id": task["_id"],
        "entry_id": "example",
        "type": "create",
        "status": "queued",
        "created": True,
    }
    assert task["base_release"] == BASE


def test_doctor_for_entry_with_scraper_repairs_from_the_latest_run(service) -> None:
    entry(service)
    run(service, "older", failure_class="SCRAPER_EXCEPTION", age_minutes=60)
    run(service, "latest", status="succeeded", age_minutes=5)

    outcome = service.request_doctor("example")

    task = service.db.doctor_tasks.find_one({"active_key": "example"})
    assert outcome["type"] == "repair"
    assert outcome["created"] is True
    assert task["source_run_id"] == "latest"
    assert task["failure_class"] == "OPERATOR_REQUESTED"


def test_doctor_for_entry_with_scraper_but_no_run_asks_for_an_execution(service) -> None:
    entry(service)

    with pytest.raises(ValueError, match="trigger an execution first"):
        service.request_doctor("example")


def test_doctor_for_entry_with_active_task_returns_it(service) -> None:
    entry(service, release=None)
    first = service.request_doctor("example")

    again = service.request_doctor("example")

    assert again == {**first, "created": False}
    assert service.db.doctor_tasks.count_documents({"entry_id": "example"}) == 1


def test_operator_request_is_the_human_review_and_bypasses_the_repair_budget(service) -> None:
    # The budget stops automatic repair loops; an operator clicking "doctor"
    # is the human decision it waits for. It still counts toward the budget.
    entry(service)
    run(service, "r1", failure_class="SCRAPER_EXCEPTION")
    service.db.entries.update_one({"_id": "example"}, {"$set": {"repair_attempts": 2}})

    outcome = service.request_doctor("example")

    assert outcome["status"] == "queued"
    task = service.db.doctor_tasks.find_one({"active_key": "example"})
    assert task["repair_sequence"] == 3
    assert task["requested_by"] == "operator"
    assert service.db.entries.find_one({"_id": "example"})["repair_attempts"] == 3


def test_operator_run_repair_bypasses_the_repair_budget(service) -> None:
    entry(service)
    run(service, "r1", failure_class="NETWORK_TIMEOUT")
    service.db.entries.update_one({"_id": "example"}, {"$set": {"repair_attempts": 5}})

    assert service.request_repair("r1")["status"] == "queued"


def test_automatic_repair_still_stops_at_the_budget(service) -> None:
    entry(service)
    service.db.entries.update_one({"_id": "example"}, {"$set": {"repair_attempts": 2}})

    service.ensure_doctor_task("example", "r1", "SCRAPER_EXCEPTION", ["boom"])

    assert service.db.doctor_tasks.find_one({"active_key": "example"})["status"] == "human_review_required"


# --- entry list carries the latest run and Doctor task -------------------------


def test_entry_list_shows_latest_run_and_latest_doctor_task(service) -> None:
    entry(service)
    entry(service, "untouched", release=None)
    run(service, "old", failure_class="SCRAPER_EXCEPTION", age_minutes=60)
    run(service, "new", status="failed", failure_class="NETWORK_TIMEOUT", age_minutes=5)
    service.db.doctor_tasks.insert_many(
        [
            {"_id": "t-old", "entry_id": "example", "type": "create", "status": "succeeded",
             "updated_at": NOW - timedelta(days=2)},
            {"_id": "t-new", "entry_id": "example", "type": "repair", "status": "exhausted",
             "last_error": "publish gate rejected the scraper", "updated_at": NOW - timedelta(hours=1)},
        ]
    )

    entries = {item["id"]: item for item in service.list_entries()}

    last_run = entries["example"]["last_run"]
    assert last_run["id"] == "new"
    assert last_run["status"] == "failed"
    assert last_run["failure_class"] == "NETWORK_TIMEOUT"
    assert last_run["error"] == "boom"
    last_task = entries["example"]["last_doctor_task"]
    assert last_task["id"] == "t-new"
    assert last_task["type"] == "repair"
    assert last_task["status"] == "exhausted"
    assert last_task["last_error"] == "publish gate rejected the scraper"
    assert entries["untouched"]["last_run"] is None
    assert entries["untouched"]["last_doctor_task"] is None


# --- API --------------------------------------------------------------------


def test_api_triggers_the_doctor_for_an_entry(service) -> None:
    entry(service, release=None)
    client = TestClient(create_app(service))

    response = client.post("/api/v1/entries/example/doctor")

    assert response.status_code == 202
    assert response.json()["type"] == "create"
    assert client.post("/api/v1/entries/missing/doctor").status_code == 404


def test_api_explains_why_the_doctor_cannot_start(service) -> None:
    entry(service)
    client = TestClient(create_app(service))

    response = client.post("/api/v1/entries/example/doctor")

    assert response.status_code == 409
    assert "trigger an execution first" in response.json()["detail"]


def test_api_entry_list_includes_latest_run_and_task(service) -> None:
    entry(service)
    run(service, "r1", status="succeeded")
    client = TestClient(create_app(service))

    (item,) = client.get("/api/v1/entries").json()

    assert item["last_run"]["id"] == "r1"
    assert item["last_doctor_task"] is None


def test_doctor_requeues_a_task_parked_for_human_review(service) -> None:
    # Created before operator requests bypassed the budget: the parked task
    # holds the entry's slot; the operator's click is the review.
    entry(service)
    run(service, "r1", failure_class="SCRAPER_EXCEPTION")
    service.db.entries.update_one({"_id": "example"}, {"$set": {"repair_attempts": 2}})
    service.ensure_doctor_task("example", "r1", "SCRAPER_EXCEPTION", ["boom"])
    parked = service.db.doctor_tasks.find_one({"active_key": "example"})
    assert parked["status"] == "human_review_required"

    outcome = service.request_doctor("example")

    assert outcome["task_id"] == parked["_id"]
    assert outcome["status"] == "queued"
    assert outcome["created"] is True
    assert service.db.doctor_tasks.find_one({"_id": parked["_id"]})["status"] == "queued"

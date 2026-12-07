from datetime import UTC, datetime

import mongomock
import pytest
from fastapi.testclient import TestClient

from spider_executor.api import create_app
from spider_executor.models import Entry
from spider_executor.service import MongoControlService

RELEASE = "a" * 40


@pytest.fixture
def service():
    control = MongoControlService(mongomock.MongoClient().spider, release_provider=lambda: "b" * 40)
    control.ensure_indexes()
    return control


@pytest.fixture
def client(service):
    return TestClient(create_app(service))


def activated(service, entry_id):
    service.put_entry(Entry(entry_id=entry_id, businessname="Example", address="Bern", scraper_release=RELEASE))
    service.db.runtime_state.insert_one(
        {"_id": f"activated_entry:{entry_id}", "entry_id": entry_id, "scraper_release": RELEASE}
    )


def failed_run(service, entry_id):
    service.db.execution_runs.insert_one(
        {
            "_id": f"{entry_id}-run",
            "entry_id": entry_id,
            "status": "failed",
            "failure_class": "SCRAPER_EXCEPTION",
            "errors": ["boom"],
            "started_at": datetime.now(UTC),
        }
    )


# --- quarantine itself ---------------------------------------------------------


def test_operator_quarantines_and_releases_an_entry(service) -> None:
    activated(service, "example")

    state = service.quarantine_entry("example", "keeps breaking the publish gate")

    assert state["active"] is True
    assert state["by"] == "operator"
    assert state["reason"] == "keeps breaking the publish gate"
    document = service.db.runtime_state.find_one({"_id": "quarantine:example"})
    assert document["active"] is True and document["entry_id"] == "example"

    released = service.release_quarantine("example")

    assert released["active"] is False
    document = service.db.runtime_state.find_one({"_id": "quarantine:example"})
    assert document["active"] is False
    assert document["failures"] == 0


def test_quarantine_of_unknown_entry_is_none(service) -> None:
    assert service.quarantine_entry("missing", None) is None
    assert service.release_quarantine("missing") is None


def test_entry_list_shows_quarantine(service) -> None:
    activated(service, "example")
    activated(service, "fine")
    # As the Doctor writes it on auto-quarantine.
    service.db.runtime_state.insert_one(
        {
            "_id": "quarantine:example",
            "entry_id": "example",
            "active": True,
            "by": "doctor",
            "reason": "3 Doctor tasks in a row ended failed or exhausted",
            "since": datetime.now(UTC),
            "failures": 3,
        }
    )

    entries = {item["id"]: item for item in service.list_entries()}

    assert entries["example"]["quarantine"]["by"] == "doctor"
    assert "3 Doctor tasks" in entries["example"]["quarantine"]["reason"]
    assert entries["fine"]["quarantine"] is None


# --- what a quarantine blocks -------------------------------------------------


def test_sweeps_skip_quarantined_entries(service) -> None:
    activated(service, "example")
    activated(service, "fine")
    failed_run(service, "example")
    failed_run(service, "fine")
    service.quarantine_entry("example", None)

    assert service.enqueue_all() == {"enqueued": 1, "skipped": 1}
    assert service.enqueue_failing() == {"enqueued": 1, "skipped": 1}
    assert service.db.execution_jobs.count_documents({"entry_id": "example"}) == 0


def test_operator_doctor_requests_are_refused_while_quarantined(service) -> None:
    activated(service, "example")
    failed_run(service, "example")
    service.quarantine_entry("example", None)

    with pytest.raises(ValueError, match="quarantined"):
        service.request_doctor("example")
    with pytest.raises(ValueError, match="quarantined"):
        service.request_repair("example-run")
    assert service.db.doctor_tasks.count_documents({}) == 0


def test_automatic_repair_skips_quarantined_entries(service) -> None:
    activated(service, "example")
    service.quarantine_entry("example", None)

    service.ensure_doctor_task("example", "run-1", "SCRAPER_EXCEPTION", ["boom"])

    assert service.db.doctor_tasks.count_documents({}) == 0


# --- Doctor breaker -------------------------------------------------------------


def test_doctor_control_reports_and_clears_the_breaker(service) -> None:
    service.db.runtime_state.insert_one(
        {
            "_id": "doctor_control",
            "paused": False,
            "breaker": {"open": True, "reason": "3 attempts in a row refused", "failures": 3,
                        "since": datetime.now(UTC), "last_error": "HTTP 403"},
        }
    )

    assert service.doctor_halt()["reason"] == "3 attempts in a row refused"

    service.clear_doctor_halt()

    assert service.doctor_halt() is None
    breaker = service.db.runtime_state.find_one({"_id": "doctor_control"})["breaker"]
    assert breaker["open"] is False
    assert breaker["failures"] == 0


# --- API --------------------------------------------------------------------------


def test_api_quarantine_round_trip(client, service) -> None:
    activated(service, "example")

    response = client.post("/api/v1/entries/example/quarantine", json={"reason": "flaky site"})

    assert response.status_code == 200
    assert response.json()["active"] is True
    assert client.post("/api/v1/entries/missing/quarantine", json={}).status_code == 404
    assert client.delete("/api/v1/entries/example/quarantine").json()["active"] is False


def test_api_doctor_request_on_quarantined_entry_is_409(client, service) -> None:
    activated(service, "example")
    failed_run(service, "example")
    service.quarantine_entry("example", None)

    assert client.post("/api/v1/entries/example/doctor").status_code == 409
    assert client.post("/api/v1/runs/example-run/repair").status_code == 409


def test_api_doctor_control_exposes_and_resumes_the_halt(client, service) -> None:
    service.db.runtime_state.insert_one(
        {"_id": "doctor_control", "breaker": {"open": True, "reason": "refused", "failures": 3}}
    )

    assert client.get("/api/v1/doctor-control").json()["halted"]["reason"] == "refused"
    assert client.put("/api/v1/doctor-control", json={"resume": True}).json()["halted"] is None
    assert client.get("/api/v1/stats").json()["doctor_halted"] is None

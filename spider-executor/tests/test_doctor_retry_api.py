from datetime import UTC, datetime, timedelta

import mongomock
import pytest
from fastapi.testclient import TestClient

from spider_executor.api import create_app
from spider_executor.service import MongoControlService

ERROR = "RuntimeError: Hermes Doctor container exited 1: [hermes] WARNING: ..."


@pytest.fixture
def control():
    service = MongoControlService(mongomock.MongoClient().spider)
    service.ensure_indexes()
    return service


@pytest.fixture
def client(control):
    return TestClient(create_app(control))


def add(control, task_id, *, entry_id=None, status="exhausted", **fields):
    now = datetime.now(UTC)
    document = {
        "_id": task_id,
        "entry_id": entry_id or task_id,
        "type": "create",
        "status": status,
        "attempts": 2,
        "max_attempts": 2,
        "priority": 50,
        "lease": None,
        "errors": [],
        "last_error": ERROR,
        "available_at": now - timedelta(hours=1),
        "created_at": now - timedelta(hours=2),
        "updated_at": now - timedelta(minutes=30),
        **fields,
    }
    if status in {"queued", "running"}:
        document["active_key"] = document["entry_id"]
    control.db.doctor_tasks.insert_one(document)


def test_single_retry_requeues_the_task(client, control) -> None:
    add(control, "a")

    response = client.post("/api/v1/doctor-tasks/a/retry")

    assert response.status_code == 202
    assert response.json() == {"task_id": "a", "entry_id": "a", "status": "queued", "retried": True, "reason": None}
    task = control.db.doctor_tasks.find_one({"_id": "a"})
    assert task["status"] == "queued"
    assert task["priority"] == 60


def test_single_retry_unknown_task_is_404(client) -> None:
    assert client.post("/api/v1/doctor-tasks/missing/retry").status_code == 404


def test_single_retry_refusal_is_409_with_the_reason(client, control) -> None:
    add(control, "old", entry_id="business-1")
    add(control, "new", entry_id="business-1", status="queued")

    response = client.post("/api/v1/doctor-tasks/old/retry")

    assert response.status_code == 409
    assert response.json()["detail"] == "entry business-1 already has active task new (queued)"


def test_bulk_retry_previews_by_default(client, control) -> None:
    add(control, "a")
    add(control, "b", status="failed")

    response = client.post("/api/v1/doctor-tasks/retry", json={"all": True})

    assert response.status_code == 200
    body = response.json()
    assert body["dry_run"] is True
    assert {item["task_id"] for item in body["retryable"]} == {"a", "b"}
    assert control.db.doctor_tasks.count_documents({"status": "queued"}) == 0


def test_bulk_retry_applies_with_filters(client, control) -> None:
    add(control, "auth")
    add(control, "other", last_error="publish gate rejected the scraper")

    response = client.post(
        "/api/v1/doctor-tasks/retry",
        json={"error_contains": "container exited 1", "apply": True},
    )

    body = response.json()
    assert [item["task_id"] for item in body["retried"]] == ["auth"]
    assert control.db.doctor_tasks.find_one({"_id": "auth"})["status"] == "queued"
    assert control.db.doctor_tasks.find_one({"_id": "other"})["status"] == "exhausted"


def test_bulk_retry_rejects_unfiltered_or_forbidden_selections(client) -> None:
    assert client.post("/api/v1/doctor-tasks/retry", json={}).status_code == 422
    response = client.post(
        "/api/v1/doctor-tasks/retry", json={"statuses": ["succeeded"], "all": True}
    )
    assert response.status_code == 422
    assert "never retried" in response.text

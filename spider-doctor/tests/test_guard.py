from datetime import UTC, datetime, timedelta

import mongomock
import pytest

from spider_doctor.guard import MongoGuard, systemic_signature

REFUSED = (
    "RuntimeError: Hermes Doctor container exited 1: … HTTP 403: "
    '{"error":"model not allowed","model":"gpt-6.2-sol"} | stderr: … (attempt_seconds=9.6)'
)


@pytest.fixture
def db():
    return mongomock.MongoClient().spider


@pytest.mark.parametrize(
    ("error", "systemic"),
    [
        (REFUSED, True),
        (
            (
                "RuntimeError: Hermes Doctor container exited 1: HTTP 400: The 'gpt-5.4' model "
                "is not supported when using Codex with a ChatGPT account."
            ),
            True,
        ),
        ("RuntimeError: Hermes Doctor container exited 1: HTTP 401: {\"error\":\"unauthorized\"}", True),
        ("publish gate rejected the scraper: live run exited 1", False),
        # A business website refusing the agent is the task's problem, not systemic.
        ("RuntimeError: Hermes reported failure: www.example.ch answered HTTP 403", False),
        ("RuntimeError: Hermes Doctor container exited 1: fetch failed: HTTP 403 Forbidden", False),
        ("ValueError: Hermes result file is unsafe or oversized", False),
        ("TimeoutError: Hermes Doctor timed out", False),
    ],
)
def test_systemic_errors_are_provider_or_broker_refusals(error, systemic) -> None:
    assert (systemic_signature(error) is not None) is systemic


def test_breaker_opens_after_three_systemic_failures_in_a_row(db) -> None:
    guard = MongoGuard(db)

    assert guard.systemic_failure("t1", REFUSED) is False
    assert guard.systemic_failure("t2", REFUSED) is False
    assert guard.halted() is None
    assert guard.systemic_failure("t3", REFUSED) is True

    reason = guard.halted()
    assert "3 attempts in a row" in reason
    assert "model not allowed" in reason
    breaker = db.runtime_state.find_one({"_id": "doctor_control"})["breaker"]
    assert breaker["open"] is True
    assert breaker["last_task"] == "t3"


def test_a_healthy_attempt_resets_the_count(db) -> None:
    guard = MongoGuard(db)
    guard.systemic_failure("t1", REFUSED)
    guard.systemic_failure("t2", REFUSED)

    guard.healthy()
    guard.systemic_failure("t3", REFUSED)

    assert guard.halted() is None


def test_the_breaker_keeps_pause_and_budget_fields(db) -> None:
    db.runtime_state.insert_one({"_id": "doctor_control", "paused": False, "daily_percent": 12.0})
    guard = MongoGuard(db, threshold=1)

    guard.systemic_failure("t1", REFUSED)

    control = db.runtime_state.find_one({"_id": "doctor_control"})
    assert control["daily_percent"] == 12.0
    assert control["breaker"]["open"] is True


def test_entry_is_quarantined_after_three_failed_tasks_in_a_row(db) -> None:
    guard = MongoGuard(db)

    assert guard.terminal_failure("example", "publish gate rejected") is False
    assert guard.terminal_failure("example", "publish gate rejected") is False
    assert guard.quarantined() == set()
    assert guard.terminal_failure("example", "publish gate rejected") is True

    assert guard.quarantined() == {"example"}
    document = db.runtime_state.find_one({"_id": "quarantine:example"})
    assert document["active"] is True
    assert document["by"] == "doctor"
    assert "3 Doctor tasks in a row" in document["reason"]
    assert document["last_error"] == "publish gate rejected"


def test_a_published_scraper_clears_the_entry_failure_count(db) -> None:
    guard = MongoGuard(db)
    guard.terminal_failure("example", "x")
    guard.terminal_failure("example", "x")

    guard.entry_succeeded("example")
    guard.terminal_failure("example", "x")

    assert guard.quarantined() == set()


def test_released_entries_are_not_quarantined(db) -> None:
    db.runtime_state.insert_one(
        {"_id": "quarantine:example", "entry_id": "example", "active": False, "failures": 0}
    )

    assert MongoGuard(db).quarantined() == set()


def test_halt_reason_is_read_fresh(db) -> None:
    guard = MongoGuard(db)
    db.runtime_state.insert_one(
        {
            "_id": "doctor_control",
            "breaker": {"open": True, "reason": "refused", "since": datetime.now(UTC) - timedelta(minutes=1)},
        }
    )
    assert guard.halted() == "refused"

    db.runtime_state.update_one({"_id": "doctor_control"}, {"$set": {"breaker.open": False}})

    assert guard.halted() is None

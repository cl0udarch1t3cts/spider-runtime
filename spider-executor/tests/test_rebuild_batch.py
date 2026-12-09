import importlib.util
from datetime import UTC, datetime
from pathlib import Path

import mongomock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "rebuild_batch.py"
spec = importlib.util.spec_from_file_location("rebuild_batch", SCRIPT)
rebuild_batch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rebuild_batch)

CUTOVER = datetime(2026, 12, 8, tzinfo=UTC)
BEFORE = datetime(2026, 9, 1)
AFTER = datetime(2026, 12, 9)


def db_with(*entry_ids: str):
    db = mongomock.MongoClient().spider
    for index, entry_id in enumerate(entry_ids):
        db.entries.insert_one(
            {
                "_id": entry_id,
                "entry_id": entry_id,
                "businessname": entry_id.title(),
                "address": "Bern",
                "scraper_release": "a" * 40,
                "created_at": datetime(2026, 9, 1, index),
            }
        )
    return db


def test_selects_provisioned_entries_not_yet_rebuilt_oldest_first() -> None:
    db = db_with("old", "busy", "done", "quarantined", "fresh")
    db.entries.insert_one({"_id": "never", "entry_id": "never", "businessname": "N", "address": "B"})
    db.doctor_tasks.insert_many(
        [
            # an older create from the first build does not count
            {"_id": "t0", "entry_id": "old", "type": "create", "status": "succeeded", "created_at": BEFORE},
            {"_id": "t1", "entry_id": "busy", "type": "repair", "status": "queued", "active_key": "busy"},
            {"_id": "t2", "entry_id": "done", "type": "create", "status": "succeeded", "created_at": AFTER},
        ]
    )
    db.runtime_state.insert_one({"_id": "quarantine:quarantined", "active": True})

    picked = rebuild_batch.select_candidates(db, since=CUTOVER, limit=10)

    assert [entry["entry_id"] for entry in picked] == ["old", "fresh"]


def test_batch_tops_the_queue_up_to_the_limit_instead_of_piling_on() -> None:
    db = db_with("a", "b", "c", "d")
    db.doctor_tasks.insert_one({"_id": "q", "entry_id": "x", "status": "queued", "active_key": "x"})

    picked = rebuild_batch.select_candidates(db, since=CUTOVER, limit=3)

    assert [entry["entry_id"] for entry in picked] == ["a", "b"]


def test_registers_each_candidate_through_the_api() -> None:
    sent = []

    def post(url, payload):
        sent.append((url, payload))
        return {"task_id": f"task-{payload['entry_id']}", "status": "queued"}

    results = rebuild_batch.register_all(
        [{"entry_id": "a", "businessname": "A", "address": "Bern", "_id": "a"}],
        api="http://api:8000",
        post=post,
    )

    assert sent == [
        ("http://api:8000/api/v1/register", {"entry_id": "a", "businessname": "A", "address": "Bern"})
    ]
    assert results == [("a", "task-a")]

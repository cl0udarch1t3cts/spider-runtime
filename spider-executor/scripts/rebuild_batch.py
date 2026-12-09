#!/usr/bin/env python3
"""Queue the next batch of the staged scraper rebuild.

Since the 2026-12-08 record reduction (OPENING_HOURS, MENU, JOBS only), every
provisioned scraper is rebuilt once to the new contract. A rebuild is a
re-registration: it opens a ``create`` task pinned at the current
spider-scripts HEAD, and the agent rewrites the entry's existing scraper.

Each run selects provisioned entries (oldest first) that

* have no ``create`` task created since ``--since`` (not rebuilt or tried yet),
* have no active Doctor task, and
* are not quarantined,

and tops the Doctor queue up to ``--limit`` queued tasks, so a daily run
never piles work on top of an unfinished batch. Run it on the VM:

    make rebuild-batch                       # dry run: lists the batch
    make rebuild-batch ARGS="--apply"        # registers it
"""

from __future__ import annotations

import argparse
import json
import os
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime

CUTOVER = "2026-12-08T00:00:00+00:00"


def select_candidates(db, *, since: datetime, limit: int) -> list[dict]:
    queued = db.doctor_tasks.count_documents({"status": "queued"})
    room = max(0, limit - queued)
    if room == 0:
        return []
    naive_since = since.astimezone(UTC).replace(tzinfo=None)
    rebuilt = set(
        db.doctor_tasks.distinct(
            "entry_id", {"type": "create", "created_at": {"$gte": naive_since}}
        )
    )
    active = set(db.doctor_tasks.distinct("active_key", {"active_key": {"$exists": True}}))
    quarantined = {
        document["_id"].removeprefix("quarantine:")
        for document in db.runtime_state.find(
            {"_id": {"$regex": "^quarantine:"}, "active": True}, {"_id": 1}
        )
    }
    picked: list[dict] = []
    cursor = db.entries.find(
        {"scraper_release": {"$type": "string"}},
        {"entry_id": 1, "businessname": 1, "address": 1},
    ).sort("created_at", 1)
    for entry in cursor:
        entry_id = entry["entry_id"]
        if entry_id in rebuilt or entry_id in active or entry_id in quarantined:
            continue
        picked.append(entry)
        if len(picked) == room:
            break
    return picked


def _post(url: str, payload: dict) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read())


def register_all(
    entries: list[dict], *, api: str, post: Callable[[str, dict], dict] = _post
) -> list[tuple[str, str]]:
    results = []
    for entry in entries:
        payload = {
            "entry_id": entry["entry_id"],
            "businessname": entry["businessname"],
            "address": entry["address"],
        }
        response = post(f"{api.rstrip('/')}/api/v1/register", payload)
        results.append((entry["entry_id"], response.get("task_id")))
    return results


def main() -> None:
    from pymongo import MongoClient

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--uri",
        default=os.environ.get(
            "SPIDER_MONGODB_URI", "mongodb://127.0.0.1:27017/?directConnection=true"
        ),
    )
    parser.add_argument("--api", default="http://api:8000")
    parser.add_argument("--since", default=CUTOVER, help="rebuild cutover (ISO time)")
    parser.add_argument("--limit", type=int, default=20, help="fill the queue up to this many")
    parser.add_argument("--apply", action="store_true", help="register (default is a dry run)")
    args = parser.parse_args()

    db = MongoClient(args.uri, serverSelectionTimeoutMS=8000).spider
    since = datetime.fromisoformat(args.since)
    remaining = len(
        set(db.entries.distinct("entry_id", {"scraper_release": {"$type": "string"}}))
        - set(
            db.doctor_tasks.distinct(
                "entry_id",
                {"type": "create", "created_at": {"$gte": since.astimezone(UTC).replace(tzinfo=None)}},
            )
        )
    )
    batch = select_candidates(db, since=since, limit=args.limit)
    print(f"provisioned entries not rebuilt since {since:%Y-%m-%d}: {remaining}")
    print(f"queued now: {db.doctor_tasks.count_documents({'status': 'queued'})}; batch: {len(batch)}")
    for entry in batch:
        print(f"  {entry['entry_id']}  {entry['businessname']}")
    if not args.apply:
        print("dry run: nothing registered (add --apply)")
        return
    for entry_id, task_id in register_all(batch, api=args.api):
        print(f"  registered {entry_id}: task {task_id}")


if __name__ == "__main__":
    main()

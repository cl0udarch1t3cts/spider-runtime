#!/usr/bin/env python3
"""Recover Doctor tasks exhausted by the Codex "model not supported" rejection.

Run on the VM with ``make requeue-codex-rejected ARGS="..."`` (it uses the
Doctor's own Mongo URI), or from a workstation with the Mongo tunnel open
(``ssh -N -L 27017:127.0.0.1:27017 spider@spider-01``):

    cd spider-doctor
    uv run --frozen scripts/requeue_codex_rejected.py            # dry run
    uv run --frozen scripts/requeue_codex_rejected.py --apply    # write

It does three things, in order:

1. Points the attempt-2 rule of ``runtime_state.model_policy`` at
   ``--fallback-model`` (default qwen3-coder) so retries stop hitting the
   rejected Codex model.
2. Requeues the tasks that were exhausted by that rejection since
   ``--since`` (default 2026-09-05T05:21Z): status back to ``queued``,
   attempts reset, ``active_key`` restored so per-entry dedup holds.
3. Optionally puts one entry's task at the front with ``--first ENTRY_ID``.

Tasks whose entry already has an active task are skipped, never duplicated.
A requeued task's last_error and result are cleared (a stale outcome reads as
the retry's) and kept in a ``retries`` audit entry, as the console's retry does.
"""

from __future__ import annotations

import argparse
import os
from datetime import UTC, datetime

from pymongo import MongoClient
from pymongo.errors import DuplicateKeyError

REJECTION_PREFIX = "^RuntimeError: Hermes Doctor container exited 1"


def requeue_update(task: dict, now: datetime, priority: int) -> dict:
    """The update that requeues ``task``, moving its last outcome to the audit."""
    audit = {
        "at": now,
        "previous_status": task.get("status"),
        "previous_attempts": int(task.get("attempts") or 0),
        "previous_error": task.get("last_error"),
        "source": "requeue-script",
    }
    if task.get("result") is not None:
        audit["previous_result"] = task["result"]
    return {
        "$set": {
            "status": "queued",
            "attempts": 0,
            "available_at": now,
            "lease": None,
            "active_key": task["entry_id"],
            "priority": priority,
            "updated_at": now,
            "last_error": None,
            "result": None,
        },
        "$push": {"retries": audit},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--uri",
        default=os.environ.get(
            "SPIDER_DOCTOR_MONGODB_URI", "mongodb://127.0.0.1:27017/?directConnection=true"
        ),
        help="Mongo URI (default: $SPIDER_DOCTOR_MONGODB_URI, else the workstation tunnel)",
    )
    parser.add_argument("--since", default="2026-09-05T05:21:00+00:00")
    parser.add_argument("--rejected-model", default="gpt-5.4")
    parser.add_argument("--fallback-model", default="qwen3-coder")
    parser.add_argument("--first", default=None, help="entry_id whose task is queued at priority 60")
    parser.add_argument(
        "--task",
        default=None,
        help="requeue exactly this task id (any non-running status) instead of the rejection set",
    )
    parser.add_argument("--apply", action="store_true", help="write changes (default is a dry run)")
    args = parser.parse_args()

    db = MongoClient(args.uri, serverSelectionTimeoutMS=8000).spider
    tasks = db.doctor_tasks
    now = datetime.now(UTC)
    since = datetime.fromisoformat(args.since)

    if args.task:
        requeue_single(tasks, args.task, now, apply=args.apply)
        return

    policy = db.runtime_state.find_one({"_id": "model_policy"}) or {}
    rules = [dict(rule) for rule in policy.get("rules", []) if isinstance(rule, dict)]
    for rule in rules:
        if rule.get("model") == args.rejected_model:
            rule["model"] = args.fallback_model
    print(f"policy rules: {policy.get('rules')} -> {rules}")

    query = {
        "status": "exhausted",
        "model": args.rejected_model,
        "updated_at": {"$gte": since},
        "last_error": {"$regex": REJECTION_PREFIX},
    }
    candidates = list(tasks.find(query))
    print(f"tasks exhausted by the rejection since {since:%Y-%m-%d %H:%M}: {len(candidates)}")
    if args.first and not any(t["entry_id"] == args.first for t in candidates):
        print(f"warning: --first {args.first} is not among the candidates")

    if not args.apply:
        print("dry run: nothing written (add --apply)")
        return

    db.runtime_state.update_one(
        {"_id": "model_policy"},
        {"$set": {"rules": rules, "updated_at": now}},
    )
    requeued, skipped = 0, []
    for task in candidates:
        entry_id = task["entry_id"]
        if tasks.count_documents({"active_key": entry_id}):
            skipped.append((task["_id"], "entry already has an active task"))
            continue
        priority = 60 if entry_id == args.first else 50
        try:
            result = tasks.update_one(
                {"_id": task["_id"], "status": "exhausted"},
                requeue_update(task, now, priority),
            )
        except DuplicateKeyError:
            skipped.append((task["_id"], "duplicate active_key"))
            continue
        requeued += result.modified_count
    print(f"requeued: {requeued}, skipped: {len(skipped)}")
    for task_id, reason in skipped:
        print(f"  skipped {task_id}: {reason}")
    print(
        "queued now:",
        tasks.count_documents({"status": "queued"}),
        "exhausted:",
        tasks.count_documents({"status": "exhausted"}),
    )


def requeue_single(tasks, task_id: str, now: datetime, *, apply: bool) -> None:
    task = tasks.find_one({"_id": task_id})
    if task is None:
        raise SystemExit(f"task {task_id} not found")
    print(
        f"task {task_id}: entry {task['entry_id']} status {task['status']} "
        f"attempts {task.get('attempts')} last_error {(task.get('last_error') or '')[:80]!r}"
    )
    if task["status"] == "running":
        raise SystemExit("task is running; not touching it")
    other = tasks.find_one({"active_key": task["entry_id"], "_id": {"$ne": task_id}})
    if other is not None:
        raise SystemExit(f"entry already has an active task {other['_id']} ({other['status']})")
    if not apply:
        print("dry run: nothing written (add --apply)")
        return
    result = tasks.update_one(
        {"_id": task_id, "status": {"$ne": "running"}},
        requeue_update(task, now, 60),
    )
    print("requeued:", result.modified_count)


if __name__ == "__main__":
    main()

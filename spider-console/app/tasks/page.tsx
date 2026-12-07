"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";
import { useOverview } from "@/components/overview-provider";
import { Ago } from "@/components/ago";
import { StatusBadge } from "@/components/status-badge";
import {
  formatSeconds,
  isLive,
  sha,
  sortedStatusCounts,
  taskDuration,
  type DoctorTask,
} from "@/lib/types";
import { replaceParam } from "@/lib/url-state";

// Mirrors the Executor's spider_executor.doctor_retry rules.
const RETRYABLE = new Set(["exhausted", "failed", "no_website", "human_review_required"]);
const BULK_RETRYABLE = new Set(["exhausted", "failed"]);

interface RetryTask {
  task_id: string;
  entry_id: string | null;
  reason: string | null;
}

interface RetryOutcome {
  dry_run: boolean;
  retryable: RetryTask[];
  skipped: RetryTask[];
  retried: RetryTask[];
  lost: RetryTask[];
}

function errorText(body: unknown, status: number): string {
  const value = body as { detail?: unknown; error?: unknown } | null;
  return String(value?.detail ?? value?.error ?? `HTTP ${status}`);
}

function skippedSummary(skipped: RetryTask[]): string {
  if (!skipped.length) return "";
  const reasons = new Map<string, number>();
  for (const task of skipped) {
    // Group "entry X already has …" style reasons by their generic part.
    const key = (task.reason ?? "unknown").replace(/^entry \S+ /, "entry ");
    reasons.set(key, (reasons.get(key) ?? 0) + 1);
  }
  return [...reasons.entries()].map(([reason, count]) => `${count}× ${reason}`).join("; ");
}

function TasksView() {
  const { data, error } = useOverview();
  const search = useSearchParams();
  const status = search.get("status");
  const entry = search.get("entry");
  const setStatus = (value: string | null) => replaceParam("status", value);
  const [tasks, setTasks] = useState<DoctorTask[] | null>(null);
  const [tasksError, setTasksError] = useState<string | null>(null);

  const counts = data?.executor.stats?.doctor_tasks ?? {};
  const [note, setNote] = useState<string | null>(null);
  const [preview, setPreview] = useState<RetryOutcome | null>(null);
  const [reloadKey, setReloadKey] = useState(0);
  const reload = () => setReloadKey((value) => value + 1);

  const bulkSelection = (apply: boolean) => ({
    statuses: status ? [status] : [],
    entry_ids: entry ? [entry] : [],
    all: !entry,
    limit: 1000,
    apply,
  });

  const retryOne = async (task: DoctorTask) => {
    setNote(`requeueing ${task.entry_id ?? task.id}…`);
    try {
      const response = await fetch(`/api/task-retry/${encodeURIComponent(task.id)}`, {
        method: "POST",
      });
      const body = await response.json().catch(() => null);
      setNote(
        response.ok
          ? `${task.entry_id}: task queued again with a fresh attempt budget (priority 60)`
          : `${task.entry_id}: not requeued — ${errorText(body, response.status)}`,
      );
      reload();
    } catch (exc) {
      setNote(`${task.entry_id}: ${String(exc)}`);
    }
  };

  const previewBulk = async () => {
    setPreview(null);
    setNote(`checking which ${status} tasks can be requeued…`);
    try {
      const response = await fetch("/api/tasks-retry", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(bulkSelection(false)),
      });
      const body = await response.json().catch(() => null);
      if (!response.ok) {
        setNote(errorText(body, response.status));
        return;
      }
      const outcome = body as RetryOutcome;
      setPreview(outcome);
      const skipped = skippedSummary(outcome.skipped);
      setNote(
        `${outcome.retryable.length} ${status} tasks can be requeued` +
          (skipped ? `; skipped: ${skipped}` : ""),
      );
    } catch (exc) {
      setNote(String(exc));
    }
  };

  const applyBulk = async () => {
    setNote(`requeueing ${preview?.retryable.length ?? 0} tasks…`);
    setPreview(null);
    try {
      const response = await fetch("/api/tasks-retry", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(bulkSelection(true)),
      });
      const body = await response.json().catch(() => null);
      if (!response.ok) {
        setNote(errorText(body, response.status));
        return;
      }
      const outcome = body as RetryOutcome;
      const skipped = skippedSummary([...outcome.skipped, ...outcome.lost]);
      setNote(
        `${outcome.retried.length} tasks queued again` + (skipped ? `; skipped: ${skipped}` : ""),
      );
      reload();
    } catch (exc) {
      setNote(String(exc));
    }
  };

  // A preview belongs to one filter; changing the filter discards it.
  useEffect(() => {
    setPreview(null);
    setNote(null);
  }, [status, entry]);

  // Server-side filtering: with hundreds of task docs, the newest-200 window
  // for the selected status comes from the API, not from slicing the overview.
  useEffect(() => {
    let cancelled = false;
    setTasks(null);
    const load = async () => {
      try {
        const params = new URLSearchParams();
        if (status) params.set("status", status);
        if (entry) params.set("entry", entry);
        const query = params.size ? `?${params}` : "";
        const response = await fetch(`/api/tasks${query}`, {
          cache: "no-store",
        });
        const body = (await response.json()) as
          | DoctorTask[]
          | { error: string };
        if (cancelled) return;
        if (Array.isArray(body)) {
          setTasks(body);
          setTasksError(null);
        } else {
          setTasksError(body.error);
        }
      } catch (exc) {
        if (!cancelled) setTasksError(String(exc));
      }
    };
    load();
    const timer = setInterval(load, 10_000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [status, entry, reloadKey]);

  if (!data && !tasks) {
    return <p className="muted">loading{error ? ` — ${error}` : "…"}</p>;
  }

  return (
    <div className="grid">
      <section className="panel wide">
        <div className="toolbar">
          <div className="chips">
            <button
              className={`chip ${status === null ? "active" : ""}`}
              onClick={() => setStatus(null)}
            >
              all
            </button>
            {sortedStatusCounts(counts).map(([name, count]) => (
              <button
                key={name}
                className={`chip ${status === name ? "active" : ""}`}
                onClick={() => setStatus(status === name ? null : name)}
              >
                {name} <span className="chip-count">{count}</span>
              </button>
            ))}
            {entry ? (
              <button
                className="chip active"
                title="Showing only this entry's tasks; click to clear"
                onClick={() => replaceParam("entry", null)}
              >
                entry: {entry} ✕
              </button>
            ) : null}
          </div>
          <div className="toolbar-actions">
            <span className="muted">
              {tasks
                ? `newest ${tasks.length}${status ? ` ${status}` : ""} shown`
                : "loading…"}
            </span>
            {status && BULK_RETRYABLE.has(status) ? (
              preview ? (
                <>
                  <button
                    className="action"
                    disabled={!preview.retryable.length}
                    title="Requeue these tasks with a fresh attempt budget (uses LLM budget when claimed)"
                    onClick={applyBulk}
                  >
                    confirm: requeue {preview.retryable.length}
                  </button>
                  <button
                    className="chip"
                    onClick={() => {
                      setPreview(null);
                      setNote(null);
                    }}
                  >
                    cancel
                  </button>
                </>
              ) : (
                <button
                  className="action"
                  title={`Preview a requeue of all ${status} tasks${entry ? " of this entry" : ""}; nothing is changed until you confirm`}
                  onClick={previewBulk}
                >
                  requeue all {status}…
                </button>
              )
            ) : null}
          </div>
        </div>
        {note ? <p className="note">{note}</p> : null}
        {tasksError ? <p className="error">{tasksError}</p> : null}
        <div className="scroll tall">
          <table>
            <thead>
              <tr>
                <th>entry</th>
                <th>type</th>
                <th>status</th>
                <th>att</th>
                <th title="Model that ran (or is running) the latest attempt">model</th>
                <th>worker / lease</th>
                <th title="How long the current attempt has been running, or how long the recorded attempt took (claim to verified candidate)">duration</th>
                <th>candidate</th>
                <th title="Time since the Doctor last touched this task: claimed it, finished an attempt, or changed its status">last activity</th>
                <th title="Why this task's most recent attempt failed; retries overwrite it. Each create/repair cycle is its own task row, so an entry can have several">error</th>
                <th></th>
              </tr>
            </thead>
            <tbody>
              {(tasks ?? []).map((task) => (
                <tr key={task.id}>
                  <td title={task.id}>
                    {task.entry_id ? (
                      <Link
                        className="link"
                        href={`/entries/${encodeURIComponent(task.entry_id)}`}
                      >
                        {task.entry_id}
                      </Link>
                    ) : (
                      "—"
                    )}
                  </td>
                  <td>
                    <Link
                      className="link"
                      title="Open the Hermes transcript for this task"
                      href={`/tasks/${encodeURIComponent(task.id)}`}
                    >
                      {task.type}
                    </Link>
                  </td>
                  <td>
                    <StatusBadge value={task.status} />
                    {isLive(task) ? " ●" : ""}
                  </td>
                  <td>
                    {task.attempts}/{task.max_attempts}
                  </td>
                  <td className="muted">{task.model ?? "—"}</td>
                  <td>
                    {task.lease ? (
                      <>
                        {task.lease.worker_id} → <Ago iso={task.lease.expires_at} />
                      </>
                    ) : (
                      "—"
                    )}
                  </td>
                  <td
                    title={
                      task.hermes_seconds !== null && task.hermes_seconds !== undefined
                        ? `Hermes container: ${formatSeconds(task.hermes_seconds)}`
                        : undefined
                    }
                  >
                    {taskDuration(task)}
                  </td>
                  <td>{sha(task.candidate_sha)}</td>
                  <td><Ago iso={task.updated_at} /></td>
                  <td
                    className="err-cell"
                    title={task.status === "succeeded" ? "" : (task.last_error ?? "")}
                  >
                    {task.status === "succeeded" ? "—" : (task.last_error ?? "—")}
                  </td>
                  <td>
                    {task.status && RETRYABLE.has(task.status) ? (
                      <button
                        className="action"
                        title="Send this task back to the Doctor with a fresh attempt budget, ahead of the normal queue (uses LLM budget when claimed)"
                        onClick={() => retryOne(task)}
                      >
                        requeue
                      </button>
                    ) : null}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}

export default function TasksPage() {
  return (
    <Suspense fallback={<p className="muted">loading…</p>}>
      <TasksView />
    </Suspense>
  );
}

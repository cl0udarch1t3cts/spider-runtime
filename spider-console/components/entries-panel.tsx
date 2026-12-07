"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useMemo, useState } from "react";
import { Ago } from "@/components/ago";
import { StatusBadge } from "@/components/status-badge";
import { parseUtc, type EntryRow } from "@/lib/types";
import { replaceParam } from "@/lib/url-state";

// Statuses that count as "the last attempt went wrong".
const RUN_ERRORS = new Set(["failed", "exhausted"]);
const TASK_ERRORS = new Set(["failed", "exhausted", "human_review_required"]);
const TASK_ACTIVE = new Set(["queued", "running"]);

const HOUR = 3_600_000;
const WINDOWS = [
  { key: "any", label: "any time" },
  { key: "1h", label: "last hour", within: HOUR },
  { key: "24h", label: "last 24 hours", within: 24 * HOUR },
  { key: "7d", label: "last 7 days", within: 7 * 24 * HOUR },
  { key: "older", label: "older than 7 days" },
  { key: "never", label: "never" },
] as const;
type WindowKey = (typeof WINDOWS)[number]["key"];

const ERROR_FILTERS = [
  { key: "any", label: "any status" },
  { key: "exec", label: "execution failed" },
  { key: "doctor", label: "Doctor failed" },
  { key: "either", label: "execution or Doctor failed" },
  { key: "none", label: "no errors" },
  { key: "quarantined", label: "quarantined" },
] as const;
type ErrorKey = (typeof ERROR_FILTERS)[number]["key"];

const SORTS = [
  { key: "activity", label: "latest activity" },
  { key: "exec", label: "last execution" },
  { key: "doctor", label: "last Doctor task" },
] as const;
type SortKey = (typeof SORTS)[number]["key"];

function pick<T extends string>(value: string | null, options: readonly { key: T }[], fallback: T): T {
  return options.some((option) => option.key === value) ? (value as T) : fallback;
}

function millis(iso: string | null | undefined): number | null {
  return iso ? parseUtc(iso).getTime() : null;
}

function inWindow(at: number | null, key: WindowKey, now: number): boolean {
  if (key === "any") return true;
  if (key === "never") return at === null;
  if (at === null) return false;
  if (key === "older") return now - at > 7 * 24 * HOUR;
  const window = WINDOWS.find((item) => item.key === key);
  return window !== undefined && "within" in window && now - at <= window.within;
}

function execFailed(entry: EntryRow): boolean {
  return RUN_ERRORS.has(entry.last_run?.status ?? "");
}

function doctorFailed(entry: EntryRow): boolean {
  return TASK_ERRORS.has(entry.last_doctor_task?.status ?? "");
}

function matchesError(entry: EntryRow, key: ErrorKey): boolean {
  switch (key) {
    case "exec":
      return execFailed(entry);
    case "doctor":
      return doctorFailed(entry);
    case "either":
      return execFailed(entry) || doctorFailed(entry);
    case "none":
      return !execFailed(entry) && !doctorFailed(entry);
    case "quarantined":
      return entry.quarantine?.active === true;
    default:
      return true;
  }
}

function errorText(body: unknown, status: number): string {
  const value = body as { detail?: unknown; error?: unknown } | null;
  return String(value?.detail ?? value?.error ?? `HTTP ${status}`);
}

export function EntriesPanel({ entries }: { entries: EntryRow[] }) {
  const params = useSearchParams();
  const query = params.get("q") ?? "";
  const execWindow = pick(params.get("exec"), WINDOWS, "any");
  const doctorWindow = pick(params.get("doctor"), WINDOWS, "any");
  const errorFilter = pick(params.get("error"), ERROR_FILTERS, "any");
  const sort = pick(params.get("sort"), SORTS, "activity");
  // Per-row feedback instead of a panel-wide message: an execution shows as
  // "queued" in its row until the entry's latest run changes; a Doctor
  // request until the entry's latest task is the one it created.
  const [pendingRun, setPendingRun] = useState<Record<string, string | null>>({});
  const [pendingTask, setPendingTask] = useState<Record<string, string>>({});
  const [rowNote, setRowNote] = useState<Record<string, { text: string; error: boolean }>>({});
  const note = (entryId: string, text: string | null, error = false) =>
    setRowNote((notes) => {
      const next = { ...notes };
      if (text) next[entryId] = { text, error };
      else delete next[entryId];
      return next;
    });

  const rows = useMemo(() => {
    const now = Date.now();
    const needle = query.trim().toLowerCase();
    const execAt = (entry: EntryRow) => millis(entry.last_run?.started_at);
    const doctorAt = (entry: EntryRow) => millis(entry.last_doctor_task?.updated_at);
    const sortKey = (entry: EntryRow): number => {
      const exec = execAt(entry) ?? -Infinity;
      const doctor = doctorAt(entry) ?? -Infinity;
      if (sort === "exec") return exec;
      if (sort === "doctor") return doctor;
      return Math.max(exec, doctor);
    };
    return entries
      .filter((entry) => {
        if (!inWindow(execAt(entry), execWindow, now)) return false;
        if (!inWindow(doctorAt(entry), doctorWindow, now)) return false;
        if (!matchesError(entry, errorFilter)) return false;
        if (!needle) return true;
        return (
          entry.id.toLowerCase().includes(needle) ||
          (entry.businessname ?? "").toLowerCase().includes(needle) ||
          (entry.website ?? "").toLowerCase().includes(needle)
        );
      })
      .sort((a, b) => sortKey(b) - sortKey(a));
  }, [entries, query, execWindow, doctorWindow, errorFilter, sort]);

  const execute = async (entry: EntryRow) => {
    note(entry.id, null);
    setPendingRun((pending) => ({ ...pending, [entry.id]: entry.last_run?.id ?? null }));
    const failed = (text: string) => {
      setPendingRun(({ [entry.id]: _, ...rest }) => rest);
      note(entry.id, text, true);
    };
    try {
      const response = await fetch("/api/refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ entryId: entry.id }),
      });
      if (!response.ok) failed(errorText(await response.json().catch(() => null), response.status));
    } catch (exc) {
      failed(String(exc));
    }
  };

  const doctor = async (entry: EntryRow) => {
    note(entry.id, null);
    try {
      const response = await fetch(`/api/entry-doctor/${encodeURIComponent(entry.id)}`, {
        method: "POST",
      });
      const body = (await response.json().catch(() => null)) as {
        task_id?: string;
        type?: string;
        status?: string;
        created?: boolean;
      } | null;
      if (!response.ok) {
        note(entry.id, errorText(body, response.status), true);
      } else if (body?.created === false) {
        note(entry.id, `already has an active ${body.type} task (${body.status})`);
      } else if (body?.status === "human_review_required") {
        note(entry.id, "repair budget used up — requeue the task on the Tasks page", true);
      } else if (body?.task_id) {
        setPendingTask((pending) => ({ ...pending, [entry.id]: body.task_id as string }));
      }
    } catch (exc) {
      note(entry.id, String(exc), true);
    }
  };

  const setQuarantine = async (entry: EntryRow, quarantine: boolean) => {
    note(entry.id, null);
    let body: string | undefined;
    if (quarantine) {
      const reason = window.prompt(
        `Quarantine ${entry.businessname ?? entry.id}: no Doctor work, automatic repairs or sweeps until released. Reason (optional):`,
        "",
      );
      if (reason === null) return;
      body = JSON.stringify({ reason });
    }
    try {
      const response = await fetch(`/api/entry-quarantine/${encodeURIComponent(entry.id)}`, {
        method: quarantine ? "POST" : "DELETE",
        headers: body ? { "Content-Type": "application/json" } : undefined,
        body,
      });
      if (!response.ok) {
        note(entry.id, errorText(await response.json().catch(() => null), response.status), true);
      } else {
        note(entry.id, quarantine ? "quarantined" : "released from quarantine — shows with the next refresh");
      }
    } catch (exc) {
      note(entry.id, String(exc), true);
    }
  };

  const select = (
    label: string,
    param: string,
    value: string,
    options: readonly { key: string; label: string }[],
    fallback: string,
  ) => (
    <label className="filter">
      <span className="muted">{label}</span>
      <select
        className="filter-select"
        value={value}
        onChange={(event) =>
          replaceParam(param, event.target.value === fallback ? null : event.target.value)
        }
      >
        {options.map((option) => (
          <option key={option.key} value={option.key}>
            {option.label}
          </option>
        ))}
      </select>
    </label>
  );

  return (
    <section className="panel wide">
      <h2>
        Entries{" "}
        <Link className="more" href="/entries">
          entries page →
        </Link>
      </h2>
      <div className="toolbar">
        <input
          className="search"
          type="search"
          placeholder="search business, entry id, or website…"
          value={query}
          onChange={(event) => replaceParam("q", event.target.value || null)}
        />
        {select("last execution", "exec", execWindow, WINDOWS, "any")}
        {select("last Doctor task", "doctor", doctorWindow, WINDOWS, "any")}
        {select("errors", "error", errorFilter, ERROR_FILTERS, "any")}
        {select("sort by", "sort", sort, SORTS, "activity")}
        <span className="muted">
          {rows.length} / {entries.length}
        </span>
      </div>
      <div className="scroll tall">
        <table>
          <thead>
            <tr>
              <th>entry</th>
              <th title="Status of the most recent execution run; click it to open the run">last execution</th>
              <th title="Status of the most recent Doctor task; click it to open the task transcript">last Doctor task</th>
              <th>actions</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((entry) => {
              const run = entry.last_run;
              const task = entry.last_doctor_task;
              // Still waiting while the latest run/task is the one seen at click time.
              const runQueued =
                entry.id in pendingRun && (run?.id ?? null) === pendingRun[entry.id];
              const taskQueued = entry.id in pendingTask && task?.id !== pendingTask[entry.id];
              const taskActive = taskQueued || TASK_ACTIVE.has(task?.status ?? "");
              const rowMessage = rowNote[entry.id];
              const quarantine = entry.quarantine?.active ? entry.quarantine : null;
              return (
                <tr key={entry.id}>
                  <td title={entry.id}>
                    <Link
                      className="link"
                      title="Open the entry with all its runs and Doctor tasks"
                      href={`/entries/${encodeURIComponent(entry.id)}`}
                    >
                      {entry.businessname ?? entry.id}
                    </Link>
                    <div className="muted small">{entry.website ?? entry.id}</div>
                    {quarantine ? (
                      <div
                        title={`Quarantined by ${quarantine.by ?? "?"}: ${quarantine.reason ?? ""}${
                          quarantine.last_error ? `\nLast error: ${quarantine.last_error.slice(0, 300)}` : ""
                        }`}
                      >
                        <StatusBadge value="quarantined" />{" "}
                        <span className="muted small">
                          by {quarantine.by} <Ago iso={quarantine.since} />
                        </span>
                      </div>
                    ) : null}
                  </td>
                  <td title={run?.error ?? run?.failure_class ?? ""}>
                    {runQueued ? (
                      <div title="Execution requested; the run appears once the worker picks it up">
                        <StatusBadge value="queued" /> <span className="muted small">execution requested</span>
                      </div>
                    ) : null}
                    {run ? (
                      <>
                        <Link href={`/runs/${encodeURIComponent(run.id)}`}>
                          <StatusBadge value={run.status} />
                        </Link>{" "}
                        <Ago iso={run.started_at} />
                        {run.failure_class ? (
                          <div className="muted small">{run.failure_class}</div>
                        ) : null}
                      </>
                    ) : (
                      <span className="muted">never</span>
                    )}
                  </td>
                  <td title={task?.last_error ?? ""}>
                    {taskQueued ? (
                      <div title="Doctor task created; it shows here with the next refresh">
                        <StatusBadge value="queued" /> <span className="muted small">sent to the Doctor</span>
                      </div>
                    ) : task ? (
                      <>
                        <Link href={`/tasks/${encodeURIComponent(task.id)}`}>
                          <StatusBadge value={task.status} />
                        </Link>{" "}
                        <Ago iso={task.updated_at} />
                        <div className="muted small">
                          {task.type}
                          {" · "}
                          <Link
                            className="link"
                            title="All Doctor tasks of this entry"
                            href={`/tasks?entry=${encodeURIComponent(entry.id)}`}
                          >
                            all tasks
                          </Link>
                        </div>
                      </>
                    ) : (
                      <span className="muted">never</span>
                    )}
                  </td>
                  <td>
                    <button
                      className="action"
                      disabled={!entry.scraper_release || runQueued}
                      title={
                        entry.scraper_release
                          ? "Run this entry's scraper now (deterministic, no LLM)"
                          : "No scraper yet: send the entry to the Doctor first"
                      }
                      onClick={() => execute(entry)}
                    >
                      execute
                    </button>{" "}
                    <button
                      className="action"
                      disabled={taskActive || quarantine !== null}
                      title={
                        quarantine
                          ? "Quarantined: release the entry first"
                          : taskActive
                          ? `A ${task?.type} task is already ${task?.status}`
                          : entry.scraper_release
                            ? "Send to the Doctor: repair the scraper from its latest run (uses LLM budget when claimed)"
                            : "Send to the Doctor: build this entry's scraper (uses LLM budget when claimed)"
                      }
                      onClick={() => doctor(entry)}
                    >
                      doctor
                    </button>{" "}
                    <button
                      className="chip"
                      title={
                        quarantine
                          ? "Release: the Doctor and the sweeps may work on this entry again"
                          : "Quarantine: no Doctor work, automatic repairs or sweeps until released"
                      }
                      onClick={() => setQuarantine(entry, quarantine === null)}
                    >
                      {quarantine ? "release" : "quarantine"}
                    </button>
                    {rowMessage ? (
                      <div className={rowMessage.error ? "error" : "muted small"}>
                        {rowMessage.text}{" "}
                        <button className="link-button" title="Dismiss" onClick={() => note(entry.id, null)}>
                          ✕
                        </button>
                      </div>
                    ) : null}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}

"use client";

import { useCallback, useEffect, useState } from "react";
import { Ago } from "@/components/ago";
import type { AttemptRule, BrokerModels, ModelPolicy, SplitPart } from "@/lib/types";

const EMPTY: ModelPolicy = { rules: [], split: [], default_model: null, budget_fallback_model: null };
// Doctor tasks run up to max_attempts (2 by default); a requeue starts at 1 again.
const PREVIEW_ATTEMPTS = [1, 2, 3];

function errorText(body: unknown, status: number): string {
  const value = body as { detail?: unknown; error?: unknown } | null;
  const detail = value?.detail ?? value?.error;
  if (Array.isArray(detail)) {
    // FastAPI validation errors: [{loc, msg}, ...]
    return detail
      .map((item: { loc?: unknown[]; msg?: string }) =>
        `${(item.loc ?? []).slice(1).join(".")}: ${item.msg ?? ""}`.replace(/^: /, ""),
      )
      .join("; ");
  }
  return String(detail ?? `HTTP ${status}`);
}

function normalize(policy: ModelPolicy): ModelPolicy {
  return {
    rules: policy.rules.map((rule) => ({ attempt: rule.attempt, model: rule.model.trim() })),
    split: policy.split.map((part) => ({ model: part.model.trim(), weight: part.weight })),
    default_model: policy.default_model?.trim() || null,
    budget_fallback_model: policy.budget_fallback_model?.trim() || null,
  };
}

/** Mirrors spider_doctor.model_policy.resolve_model for one attempt. */
function resolve(policy: ModelPolicy, attempt: number, codexModel: string): { model: string; reason: string } {
  const rule = policy.rules
    .filter((item) => item.model && item.attempt <= attempt)
    .sort((a, b) => b.attempt - a.attempt)[0];
  if (rule) return { model: rule.model, reason: `rule for attempt ${rule.attempt}` };
  const parts = policy.split.filter((part) => part.model && part.weight > 0);
  if (parts.length) {
    const total = parts.reduce((sum, part) => sum + part.weight, 0);
    return {
      model: parts.map((part) => `${part.model} ${Math.round((part.weight / total) * 100)}%`).join(" / "),
      reason: "weighted split (fixed per task)",
    };
  }
  if (policy.default_model) return { model: policy.default_model, reason: "policy default" };
  return { model: codexModel, reason: "no policy: the Doctor's configured model" };
}

/** A drop-down of the broker's models; free text only when the broker's
 *  list is unavailable. A saved name the broker no longer routes stays
 *  selectable (and flagged) so opening the page never rewrites the policy. */
function ModelPicker({
  value,
  onChange,
  emptyLabel,
  broker,
}: {
  value: string;
  onChange: (value: string) => void;
  emptyLabel: string;
  broker: BrokerModels | null;
}) {
  if (!broker) {
    return (
      <input
        className="search model-input"
        value={value}
        placeholder={emptyLabel}
        onChange={(event) => onChange(event.target.value)}
      />
    );
  }
  // Names match regardless of case, as in the broker: show the broker's spelling.
  const typed = value.trim();
  const match = broker.models.find((model) => model.name.toLowerCase() === typed.toLowerCase());
  const current = match ? match.name : typed;
  const unknown = current !== "" && !match;
  return (
    <span>
      <select
        className="filter-select model-input"
        value={current}
        onChange={(event) => onChange(event.target.value)}
      >
        <option value="">{emptyLabel}</option>
        {broker.models.map((model) => (
          <option key={model.name} value={model.name}>
            {model.name} ({model.name === broker.codex_model ? "Codex subscription" : model.upstream})
          </option>
        ))}
        {unknown ? <option value={current}>{current} (not routable)</option> : null}
      </select>
      {unknown ? (
        <span className="warn" title="The broker refuses models outside its registry; this attempt would fail">
          {" "}
          ⚠ not routable by the broker
        </span>
      ) : null}
    </span>
  );
}

export default function ModelsPage() {
  const [saved, setSaved] = useState<ModelPolicy | null>(null);
  const [draft, setDraft] = useState<ModelPolicy>(EMPTY);
  const [broker, setBroker] = useState<BrokerModels | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [confirmClear, setConfirmClear] = useState(false);

  const load = useCallback(async () => {
    try {
      const response = await fetch("/api/model-policy", { cache: "no-store" });
      const body = (await response.json()) as
        | { policy: ModelPolicy; broker: BrokerModels | null }
        | { error: string };
      if ("error" in body) {
        setLoadError(body.error);
        return;
      }
      setSaved(body.policy);
      setDraft(body.policy);
      setBroker(body.broker);
      setLoadError(null);
    } catch (exc) {
      setLoadError(String(exc));
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const codexModel = broker?.codex_model ?? "the configured Codex model";
  const dirty =
    saved !== null && JSON.stringify(normalize(draft)) !== JSON.stringify(normalize(saved));
  const isEmpty = JSON.stringify(normalize(draft)) === JSON.stringify(EMPTY);
  // A rule or split row without a chosen model cannot be saved.
  const incomplete =
    draft.rules.some((rule) => !rule.model.trim()) || draft.split.some((part) => !part.model.trim());

  const setRule = (index: number, patch: Partial<AttemptRule>) =>
    setDraft((policy) => ({
      ...policy,
      rules: policy.rules.map((rule, i) => (i === index ? { ...rule, ...patch } : rule)),
    }));
  const setPart = (index: number, patch: Partial<SplitPart>) =>
    setDraft((policy) => ({
      ...policy,
      split: policy.split.map((part, i) => (i === index ? { ...part, ...patch } : part)),
    }));

  const save = async () => {
    setNote("saving…");
    try {
      const response = await fetch("/api/model-policy", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(normalize(draft)),
      });
      const body = await response.json().catch(() => null);
      if (!response.ok) {
        setNote(`not saved — ${errorText(body, response.status)}`);
        return;
      }
      setSaved(body as ModelPolicy);
      setDraft(body as ModelPolicy);
      setNote("saved — applies from the next task the Doctor claims");
    } catch (exc) {
      setNote(String(exc));
    }
  };

  const clear = async () => {
    setConfirmClear(false);
    setNote("removing the policy…");
    try {
      const response = await fetch("/api/model-policy", { method: "DELETE" });
      const body = await response.json().catch(() => null);
      if (!response.ok) {
        setNote(`not removed — ${errorText(body, response.status)}`);
        return;
      }
      setSaved(body as ModelPolicy);
      setDraft(body as ModelPolicy);
      setNote(`policy removed — every attempt uses ${codexModel} again`);
    } catch (exc) {
      setNote(String(exc));
    }
  };

  if (!saved) {
    return <p className="muted">{loadError ? `cannot load the model policy — ${loadError}` : "loading…"}</p>;
  }

  const fallbackApplies = (model: string) => broker !== null && model === broker.codex_model;

  return (
    <div className="grid">

      <section className="panel wide">
        <h2 className="panel-head">
          Doctor model policy
          <span className="spacer" />
          <span className="muted small">
            {saved.updated_at ? (
              <>
                saved <Ago iso={saved.updated_at} />
              </>
            ) : (
              "no policy saved"
            )}
          </span>
        </h2>
        <p className="muted">
          For every attempt the Doctor picks the model by the first matching step: an{" "}
          <b>attempt rule</b>, else the <b>weighted split</b>, else the <b>default model</b>, else{" "}
          <b>{codexModel}</b>. {codexModel} runs on the Codex subscription and is paced by the budget
          gate; any other model goes through OpenRouter. Changes apply to the next task the Doctor
          claims; a running attempt keeps its model.
        </p>
        <div className="model-list">
          <span className="muted">broker models:</span>{" "}
          {broker ? (
            broker.models.map((model) => (
              <span key={model.name} className="chip" title={`routed to ${model.upstream}`}>
                {model.name} <span className="chip-count">{model.upstream}</span>
              </span>
            ))
          ) : (
            <span className="warn">
              broker not reachable from the console — names cannot be checked; a name the broker does
              not know makes the attempt fail
            </span>
          )}
        </div>
      </section>

      <section className="panel">
        <h2>Attempt rules</h2>
        <p className="muted small">
          A rule applies from its attempt on, until a rule for a later attempt. Attempt 1 is the first
          try; a requeued task starts at attempt 1 again.
        </p>
        <table>
          <thead>
            <tr>
              <th>from attempt</th>
              <th>model</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {draft.rules.map((rule, index) => (
              <tr key={index}>
                <td>
                  <input
                    className="search pct"
                    type="number"
                    min={1}
                    max={100}
                    value={rule.attempt}
                    onChange={(event) => setRule(index, { attempt: Number(event.target.value) })}
                  />
                </td>
                <td>
                  <ModelPicker value={rule.model} broker={broker} emptyLabel="choose a model…" onChange={(model) => setRule(index, { model })} />
                </td>
                <td>
                  <button
                    className="chip"
                    onClick={() =>
                      setDraft((policy) => ({ ...policy, rules: policy.rules.filter((_, i) => i !== index) }))
                    }
                  >
                    remove
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        <button
          className="chip"
          onClick={() =>
            setDraft((policy) => ({
              ...policy,
              rules: [
                ...policy.rules,
                { attempt: Math.max(0, ...policy.rules.map((rule) => rule.attempt)) + 1, model: "" },
              ],
            }))
          }
        >
          + add rule
        </button>
      </section>

      <section className="panel">
        <h2>Weighted split</h2>
        <p className="muted small">
          Used only when no attempt rule matches. Each task lands in one bucket for good (by its id),
          so its retries stay on the same model.
        </p>
        <table>
          <thead>
            <tr>
              <th>model</th>
              <th>weight</th>
              <th>share</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {draft.split.map((part, index) => {
              const total = draft.split.reduce((sum, item) => sum + (item.weight > 0 ? item.weight : 0), 0);
              return (
                <tr key={index}>
                  <td>
                    <ModelPicker value={part.model} broker={broker} emptyLabel="choose a model…" onChange={(model) => setPart(index, { model })} />
                  </td>
                  <td>
                    <input
                      className="search pct"
                      type="number"
                      min={1}
                      max={1000}
                      value={part.weight}
                      onChange={(event) => setPart(index, { weight: Number(event.target.value) })}
                    />
                  </td>
                  <td className="muted">{total > 0 && part.weight > 0 ? `${Math.round((part.weight / total) * 100)}%` : "—"}</td>
                  <td>
                    <button
                      className="chip"
                      onClick={() =>
                        setDraft((policy) => ({ ...policy, split: policy.split.filter((_, i) => i !== index) }))
                      }
                    >
                      remove
                    </button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
        <button
          className="chip"
          onClick={() => setDraft((policy) => ({ ...policy, split: [...policy.split, { model: "", weight: 50 }] }))}
        >
          + add model
        </button>
      </section>

      <section className="panel">
        <h2>Default and budget fallback</h2>
        <table>
          <tbody>
            <tr>
              <td title="Used when no attempt rule and no split applies">default model</td>
              <td>
                <ModelPicker
                  value={draft.default_model ?? ""}
                  broker={broker}
                  emptyLabel={`none: ${codexModel}`}
                  onChange={(value) => setDraft((policy) => ({ ...policy, default_model: value }))}
                />
              </td>
            </tr>
            <tr>
              <td title="Replaces a Codex-routed choice while the subscription budget is used up; empty: the task waits">
                budget fallback
              </td>
              <td>
                <ModelPicker
                  value={draft.budget_fallback_model ?? ""}
                  broker={broker}
                  emptyLabel="none: wait for budget"
                  onChange={(value) => setDraft((policy) => ({ ...policy, budget_fallback_model: value }))}
                />
              </td>
            </tr>
          </tbody>
        </table>
      </section>

      <section className="panel">
        <h2>What the Doctor will use</h2>
        <table>
          <thead>
            <tr>
              <th>attempt</th>
              <th>model</th>
              <th>why</th>
            </tr>
          </thead>
          <tbody>
            {PREVIEW_ATTEMPTS.map((attempt) => {
              const choice = resolve(normalize(draft), attempt, codexModel);
              const fallback = normalize(draft).budget_fallback_model;
              return (
                <tr key={attempt}>
                  <td>{attempt}</td>
                  <td>
                    {choice.model}
                    {fallbackApplies(choice.model) ? (
                      <div className="muted small">
                        over budget: {fallback ? `→ ${fallback}` : "waits for budget"}
                      </div>
                    ) : null}
                  </td>
                  <td className="muted">{choice.reason}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
        <div className="toolbar">
          <button
            className="action"
            disabled={!dirty || incomplete}
            title={incomplete ? "Choose a model for every rule and split row first" : undefined}
            onClick={save}
          >
            save policy
          </button>
          <button className="chip" disabled={!dirty} onClick={() => setDraft(saved)}>
            discard changes
          </button>
          <span className="spacer" />
          {confirmClear ? (
            <>
              <button className="action" onClick={clear}>
                confirm: remove policy
              </button>
              <button className="chip" onClick={() => setConfirmClear(false)}>
                cancel
              </button>
            </>
          ) : (
            <button
              className="chip"
              disabled={saved.updated_at == null && isEmpty}
              title={`Delete the policy: every attempt uses ${codexModel}`}
              onClick={() => setConfirmClear(true)}
            >
              remove policy…
            </button>
          )}
        </div>
        {note ? <p className="note">{note}</p> : null}
      </section>
    </div>
  );
}

/* Translog Express — M5 intent-shadow review.
 *
 * Reads and writes only through /api/live/shadow/intent-view and
 * /api/live/shadow/assess-intent. A verdict is stored for evaluation and changes
 * no enquiry. Every node is built with createElement and text nodes; evidence
 * spans are shown as text, never parsed as markup.
 */
"use strict";

const shadowUi = { filter: "outstanding", data: null, busy: false, error: null, drafts: {} };

const STATE_LABELS = {
  exclusion: ["Would exclude", "pill-red"],
  disagreement: ["Disagrees with regex", "pill-amber"],
  agreement: ["Agrees with regex", "pill-green"],
  abstained: ["AI abstained", "pill-gray"],
  deferred: ["Deferred", "pill-gray"],
  timeout: ["Model timeout", "pill-red"],
  rate_limited: ["Model rate-limited", "pill-red"],
  model_error: ["Model error", "pill-red"],
  budget_exhausted: ["Over daily budget", "pill-gray"],
};
const FILTER_LABELS = {
  all: "All readings", needs_review: "Needs review", outstanding: "Not yet reviewed",
};
const INTENT_LABELS = { quotation: "Quotation", operational: "Operational", uncertain: "Uncertain" };

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value == null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : String(value));
  }
  for (const child of children.flat()) {
    if (child == null || child === false) continue;
    node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
}

function percent(value) {
  return value == null ? "—" : `${Math.round(value * 1000) / 10}%`;
}

async function call(route, body) {
  const response = await fetch(`/api/live/shadow/${route}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (response.status === 401) {
    window.location.assign("/login");
    return null;
  }
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || `Request failed (${response.status}).`);
  return payload;
}

async function load() {
  shadowUi.error = null;
  try {
    const data = await call("intent-view", { filter: shadowUi.filter });
    if (data) shadowUi.data = data;
  } catch (exc) {
    shadowUi.error = exc.message;
  }
  render();
}

async function submit(row) {
  if (shadowUi.busy) return;
  const draft = shadowUi.drafts[row.decision_id] || {};
  if (!draft.verdict) {
    shadowUi.error = "Choose a verdict first.";
    render();
    return;
  }
  shadowUi.busy = true;
  shadowUi.error = null;
  render();
  try {
    const data = await call("assess-intent", {
      account: shadowUi.data.account,
      message_id: row.message_id,
      decision_id: row.decision_id,
      verdict: draft.verdict,
      note: draft.note || "",
      evidence: draft.evidence && draft.evidence.length ? draft.evidence : [row.message_id],
      filter: shadowUi.filter,
    });
    if (data) {
      shadowUi.data = data;
      delete shadowUi.drafts[row.decision_id];
    }
  } catch (exc) {
    shadowUi.error = exc.message;
  } finally {
    shadowUi.busy = false;
    render();
  }
}

function summary(data) {
  const c = data.coverage;
  const m = data.drift.metrics;
  const alerts = Object.entries(data.drift.alerts).filter(([, v]) => v === "alert");
  const fact = (label, value) => el("div", { class: "shadow-fact" },
    el("dt", null, label), el("dd", null, String(value)));
  return el("div", { class: "card" },
    el("h2", null, "Review coverage"),
    el("dl", { class: "shadow-facts" },
      fact("Exclusions reviewed", `${c.terminal_reviewed} of ${c.terminal_targets} (${percent(c.terminal_coverage)})`),
      fact("Disagreements reviewed", `${c.disagreements_reviewed} of ${c.disagreements}`),
      fact("Outstanding reviews", c.outstanding),
      fact("Full exclusion coverage", c.meets_full_terminal_coverage ? "Yes" : "Not yet")),
    el("h2", null, "Drift"),
    el("dl", { class: "shadow-facts" },
      fact("Readings", m.readings),
      fact("Disagreement rate", percent(m.disagreement_rate)),
      fact("Deferred", percent(m.defer_rate)),
      fact("AI needs review", percent(m.needs_review_rate)),
      fact("Model failures", percent(m.failure_rate)),
      fact("Timeouts", percent(m.timeout_rate)),
      fact("Flip rate", percent(m.flip_rate)),
      fact("Tokens (prompt / completion)", `${m.prompt_tokens} / ${m.completion_tokens}`),
      fact("Latency (mean / p95)", m.latency_ms_mean == null ? "—" : `${m.latency_ms_mean} / ${m.latency_ms_p95} ms`),
      fact("Redis writes", m.redis_commands.hset_intent_shadow)),
    baselineLine(data.drift.baseline),
    alerts.length
      ? el("p", { class: "pill pill-red", role: "status" },
        `Above twice the baseline: ${alerts.map(([k]) => k).join(", ")}`)
      : null,
    retentionLine(data.drift.retention));
}

function baselineLine(baseline) {
  if (!baseline) {
    return el("p", { class: "muted small", "data-baseline": "none" },
      "No baseline: drift alerts need a baseline approved by an administrator.");
  }
  return el("p", { class: "muted small", "data-baseline": baseline.version },
    `Baseline ${baseline.version}, approved by ${baseline.approved_by} on ${baseline.created_at.slice(0, 10)}`
    + ` (${baseline.readings} readings, model ${baseline.model_id || "none"}, prompt ${baseline.prompt_version}).`);
}

function retentionLine(plan) {
  if (!plan) return null;
  return el("p", { class: "muted small" },
    `Retention (proposed ${plan.retention_days} days, dry run, nothing removed): evidence of `
    + `${plan.eligible.length} reading(s) would be removed; ${plan.held_unreviewed.length} held until reviewed.`);
}

function reviewForm(row) {
  const draft = (shadowUi.drafts[row.decision_id] = shadowUi.drafts[row.decision_id] || { evidence: [] });
  const ids = [row.message_id, ...row.evidence.map((e) => e.message_id)]
    .filter((id, i, all) => id && all.indexOf(id) === i);
  return el("div", { class: "shadow-review" },
    el("label", null, "Verdict ",
      el("select", {
        "aria-label": "Verdict",
        onchange: (event) => { draft.verdict = event.target.value; },
      },
      el("option", { value: "" }, "Choose…"),
      ...["correct", "incorrect", "uncertain"].map((v) =>
        el("option", { value: v, selected: draft.verdict === v }, v[0].toUpperCase() + v.slice(1))))),
    el("fieldset", null, el("legend", { class: "small" }, "Evidence it rests on"),
      ...ids.map((id) => el("label", { class: "small" },
        el("input", {
          type: "checkbox",
          checked: draft.evidence.includes(id),
          onchange: (event) => {
            draft.evidence = event.target.checked
              ? [...draft.evidence, id] : draft.evidence.filter((x) => x !== id);
          },
        }), ` ${id}`))),
    el("label", null, "Note ",
      el("input", {
        type: "text", maxlength: 500, value: draft.note || "",
        oninput: (event) => { draft.note = event.target.value; },
      })),
    el("button", {
      class: "btn", type: "button", disabled: shadowUi.busy,
      onclick: () => submit(row),
    }, shadowUi.busy ? "Saving…" : "Save verdict"));
}

function readingCard(row) {
  const [label, tone] = STATE_LABELS[row.state] || [row.state, "pill-gray"];
  return el("article", { class: "card shadow-reading", "data-state": row.state },
    el("div", { class: "card-head" },
      el("h3", null, el("span", { class: `pill ${tone}` }, label), " ", row.message_id)),
    el("p", null,
      "Regex: ", el("strong", null, INTENT_LABELS[row.regex_intent] || row.regex_intent),
      " · AI: ", el("strong", null, row.candidate_kind || "no reading"),
      row.candidate_rule ? ` (rule ${row.candidate_rule})` : "",
      " · Model: ", row.model_outcome, row.failure ? ` (${row.failure})` : ""),
    row.evidence.length
      ? el("ul", { class: "small" }, ...row.evidence.map((e) =>
        el("li", null, el("strong", null, e.kind), ": ", e.span)))
      : el("p", { class: "muted small" }, "No evidence quoted."),
    row.reviews.length
      ? el("ul", { class: "small" }, ...row.reviews.map((r) =>
        el("li", null, `${r.reviewer}: ${r.verdict}${r.note ? ` — ${r.note}` : ""}`)))
      : null,
    row.needs_review ? reviewForm(row) : null);
}

function render() {
  const summaryNode = document.getElementById("shadow-summary");
  const list = document.getElementById("shadow-list");
  const data = shadowUi.data;
  const error = shadowUi.error ? el("p", { class: "pill pill-red", role: "alert" }, shadowUi.error) : null;
  if (!data) {
    summaryNode.replaceChildren(...[error || el("p", { class: "muted" }, "Loading…")]);
    list.replaceChildren();
    return;
  }
  summaryNode.replaceChildren(...[error, summary(data)].filter(Boolean));
  const filter = el("label", null, "Show ",
    el("select", {
      "aria-label": "Filter readings",
      onchange: (event) => { shadowUi.filter = event.target.value; load(); },
    }, ...data.filters.map((f) =>
      el("option", { value: f, selected: f === shadowUi.filter },
        FILTER_LABELS[f] || (STATE_LABELS[f] ? STATE_LABELS[f][0] : f)))));
  list.replaceChildren(filter,
    ...(data.readings.length
      ? data.readings.map(readingCard)
      : [el("p", { class: "muted" }, "Nothing to show for this filter.")]));
}

document.addEventListener("DOMContentLoaded", load);

/* Behavioural tests for the M5 shadow-review page, run under node.
 *
 * Run directly: node tests/js/shadow_ui.test.js
 */
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SOURCE = path.join(
  __dirname, "..", "..", "src", "translog_quote", "interface", "web", "static", "shadow.js"
);

class Node {
  constructor(tag) {
    this.tagName = tag; this.children = []; this.attrs = {}; this.listeners = {};
    this.className = ""; this._text = "";
  }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener(e, fn) { (this.listeners[e] = this.listeners[e] || []).push(fn); }
  fire(e, event) { (this.listeners[e] || []).forEach((fn) => fn(event || { target: this })); }
  appendChild(c) { this.children.push(c); return c; }
  replaceChildren(...n) { this.children = n; }
  get textContent() { return this.children.length ? this.children.map((c) => c.textContent).join("") : this._text; }
  findAll(pred, out = []) { for (const c of this.children) { if (pred(c)) out.push(c); c.findAll(pred, out); } return out; }
  find(pred) { return this.findAll(pred)[0]; }
}

function row(over) {
  return Object.assign({
    message_id: "m1@c.test", decision_id: "intent:m1@c.test|I10|exclude", at: null,
    state: "exclusion", regex_intent: "uncertain", candidate_kind: "exclude",
    candidate_rule: "I10", model_outcome: "ok", failure: "", prediction: true,
    terminal_target: true, disagrees: true, needs_review: true,
    evidence: [{ message_id: "m1@c.test", kind: "booking_or_execution", span: "<b>Booking confirmed</b>" }],
    reviews: [],
  }, over);
}

function view(readings, over) {
  return Object.assign({
    account: "account-a", filter: "outstanding",
    filters: ["all", "needs_review", "outstanding", "exclusion", "timeout"],
    coverage: { terminal_targets: 2, terminal_reviewed: 1, terminal_coverage: 0.5,
      meets_full_terminal_coverage: false, disagreements: 3, disagreements_reviewed: 1, outstanding: 2 },
    drift: { metrics: { readings: 4, disagreement_rate: 0.5, defer_rate: 0.25, needs_review_rate: 0,
      failure_rate: 0.25, timeout_rate: 0.25, flip_rate: null, prompt_tokens: 812, completion_tokens: 96,
      latency_ms_mean: 900, latency_ms_p95: 1200, redis_commands: { hset_intent_shadow: 4 } },
    alerts: { disagreement_rate: "alert", defer_rate: "ok" }, classes: {}, baseline: null,
    retention: { retention_days: 90, eligible: ["m9"], held_unreviewed: [] } },
    readings,
  }, over);
}

function page(responses) {
  const byId = {};
  const calls = [];
  const assigned = [];
  const queue = responses.slice();
  const document = {
    createElement: (t) => new Node(t),
    createTextNode: (t) => { const n = new Node("#text"); n._text = t; return n; },
    getElementById: (id) => (byId[id] = byId[id] || new Node("section")),
    addEventListener: () => {},
  };
  const fetch = (url, init) => {
    calls.push({ url, body: JSON.parse(init.body) });
    const [status, payload] = queue.shift();
    return Promise.resolve({ status, ok: status < 400, json: () => Promise.resolve(payload) });
  };
  const ctx = vm.createContext({
    document, fetch, console, Object, Array, String, JSON, Math, Promise,
    window: { location: { assign: (u) => assigned.push(u) } },
  });
  vm.runInContext(fs.readFileSync(SOURCE, "utf8") +
    "\n;globalThis.__t = { shadowUi, load, submit, render };", ctx);
  return { t: ctx.__t, calls, assigned, list: () => byId["shadow-list"], summary: () => byId["shadow-summary"] };
}

let failed = 0;
const checks = [];
function check(name, fn) { checks.push([name, fn]); }
function eq(a, b, msg) { if (a !== b) throw new Error(`${msg}: expected ${JSON.stringify(b)}, got ${JSON.stringify(a)}`); }

check("it asks for outstanding readings first and shows coverage and drift", async () => {
  const p = page([[200, view([row()])]]);
  await p.t.load();
  eq(p.calls[0].url, "/api/live/shadow/intent-view", "the read route");
  eq(p.calls[0].body.filter, "outstanding", "outstanding first");
  const text = p.summary().textContent;
  eq(/1 of 2 \(50%\)/.test(text), true, "exclusion coverage");
  eq(/Outstanding reviews2/.test(text), true, "outstanding count");
  eq(/Above twice the baseline: disagreement_rate/.test(text), true, "the alert is shown");
  eq(/812 \/ 96/.test(text), true, "tokens");
});

check("a missing baseline says so; an approved one names its version and approver", async () => {
  const p = page([[200, view([row()])]]);
  await p.t.load();
  eq(/No baseline: drift alerts need a baseline/.test(p.summary().textContent), true, "none");
  eq(/evidence of 1 reading\(s\) would be removed/.test(p.summary().textContent), true, "retention dry run");
  const approved = view([row()]);
  approved.drift.baseline = { version: "v2", approved_by: "boss@x", created_at: "2026-12-13T00:00:00+00:00",
    readings: 40, model_id: "m", prompt_version: "p" };
  const q = page([[200, approved]]);
  await q.t.load();
  eq(/Baseline v2, approved by boss@x on 2026-12-13/.test(q.summary().textContent), true, "approved");
});

check("each state is labelled distinctly", async () => {
  const states = ["exclusion", "disagreement", "deferred", "timeout", "model_error"];
  const p = page([[200, view(states.map((s, i) => row({ message_id: `m${i}`, state: s, needs_review: false })))]]);
  await p.t.load();
  const pills = p.list().findAll((n) => /^pill /.test(n.className)).map((n) => n.textContent);
  eq(pills.join("|"), "Would exclude|Disagrees with regex|Deferred|Model timeout|Model error", "labels");
});

check("evidence is text, never markup", async () => {
  const p = page([[200, view([row()])]]);
  await p.t.load();
  const li = p.list().find((n) => n.tagName === "li");
  eq(li.textContent, "booking_or_execution: <b>Booking confirmed</b>", "shown literally");
  eq(p.list().findAll((n) => n.tagName === "b").length, 0, "no element was parsed from it");
});

check("only readings that need review get a form", async () => {
  const p = page([[200, view([row(), row({ message_id: "m2", decision_id: "d2", needs_review: false, state: "agreement" })])]]);
  await p.t.load();
  eq(p.list().findAll((n) => n.tagName === "button").length, 1, "one save button");
});

check("a verdict is required, and a save sends the decision id and evidence once", async () => {
  const done = view([], { coverage: Object.assign(view([]).coverage, { terminal_reviewed: 2, outstanding: 1 }) });
  const p = page([[200, view([row()])], [200, done]]);
  await p.t.load();
  const r = p.t.shadowUi.data.readings[0];
  await p.t.submit(r);
  eq(p.calls.length, 1, "nothing sent without a verdict");
  eq(p.t.shadowUi.error, "Choose a verdict first.", "and it says why");
  p.t.shadowUi.drafts[r.decision_id].verdict = "correct";
  const first = p.t.submit(r);
  const second = p.t.submit(r);  // a double click while the first is in flight
  await first; await second;
  eq(p.calls.length, 2, "one save, not two");
  const body = p.calls[1].body;
  eq(p.calls[1].url, "/api/live/shadow/assess-intent", "the review route");
  eq([body.account, body.decision_id, body.verdict, body.evidence.join()].join(" "),
    "account-a intent:m1@c.test|I10|exclude correct m1@c.test", "what is sent");
  eq(p.t.shadowUi.data.coverage.terminal_reviewed, 2, "coverage comes back updated");
});

check("a stale or duplicate verdict is refused and shown", async () => {
  const p = page([[200, view([row()])], [409, { error: "That reading has been replaced; reload it." }]]);
  await p.t.load();
  const r = p.t.shadowUi.data.readings[0];
  p.t.shadowUi.drafts[r.decision_id] = { verdict: "correct", evidence: [] };
  await p.t.submit(r);
  eq(p.t.shadowUi.error, "That reading has been replaced; reload it.", "the refusal is shown");
  eq(p.t.shadowUi.busy, false, "and the form is usable again");
});

check("signed out goes to the sign-in page", async () => {
  const p = page([[401, { error: "unauthorized" }]]);
  await p.t.load();
  eq(p.assigned[0], "/login", "redirected");
});

check("changing the filter asks the server again", async () => {
  const p = page([[200, view([row()])], [200, view([], { filter: "timeout" })]]);
  await p.t.load();
  const select = p.list().find((n) => n.tagName === "select");
  select.fire("change", { target: { value: "timeout" } });
  await new Promise((r) => setTimeout(r, 0));
  eq(p.calls[1].body.filter, "timeout", "the chosen filter");
});

(async () => {
  for (const [name, fn] of checks) {
    try { await fn(); console.log(`  ok   ${name}`); }
    catch (exc) { failed += 1; console.log(`  FAIL ${name}\n       ${exc.message}`); }
  }
  console.log(failed ? `${failed} failed` : "all passed");
  process.exit(failed ? 1 : 0);
})();

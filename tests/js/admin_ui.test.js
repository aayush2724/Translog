/* Behavioural tests for the admin console page, run under node.
 *
 * Run directly: node tests/js/admin_ui.test.js
 */
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SOURCE = path.join(
  __dirname, "..", "..", "src", "translog_quote", "interface", "web", "static", "admin.js"
);

class Node {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this.className = "";
    this.disabled = false;
    this.hidden = false;
    this.value = "";
    this.name = "";
    this._text = "";
  }
  setAttribute(key, value) {
    this.attrs[key] = value;
    if (key === "value") this.value = value;
    if (key === "name") this.name = value;
  }
  addEventListener(event, fn) { (this.listeners[event] = this.listeners[event] || []).push(fn); }
  appendChild(child) { this.children.push(child); return child; }
  replaceChildren(...nodes) { this.children = nodes; }
  set textContent(value) { this._text = value; this.children = []; }
  get textContent() {
    return this.children.length ? this.children.map((c) => c.textContent).join("") : this._text;
  }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  reset() { this.wasReset = true; }
}

function load(fetchStub, assign) {
  const byId = {};
  const document = {
    createElement: (tag) => new Node(tag),
    createTextNode: (text) => { const n = new Node("#text"); n._text = text; return n; },
    getElementById: (id) => (byId[id] = byId[id] || new Node("div")),
    addEventListener: () => {},
  };
  const context = vm.createContext({
    Node, document, console, window: { location: { assign: assign || (() => {}) } }, fetch: fetchStub,
    setTimeout, clearTimeout, Date, Number, JSON, Math, Object, Array, String,
  });
  const source = fs.readFileSync(SOURCE, "utf8") +
    "\n;globalThis.__t = { admin, render, post, submitRotation, holderFor: (id) => document.getElementById(id) };";
  vm.runInContext(source, context);
  return context.__t;
}

let failures = 0;
function check(name, fn) {
  try { fn(); console.log(`  ok   ${name}`); }
  catch (err) { failures += 1; console.log(`  FAIL ${name}\n       ${err.message}`); }
}
const asyncChecks = [];
function checkAsync(name, fn) { asyncChecks.push([name, fn]); }
function eq(actual, expected, what) {
  if (actual !== expected) throw new Error(`${what}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
}

const NEW_DESK = "a-brand-new-desk-password-01";
const NEW_ADMIN = "a-brand-new-admin-secret-0001";

function state(overrides) {
  return Object.assign({
    secrets: { dashboard: { configured: true, source: "env" }, admin: { configured: true, source: "admin" } },
    audit: [
      { at: "2026-10-30T09:00:00+00:00", event: "admin_secret_rotated", detail: { kind: "dashboard", by: "Dana" } },
      { at: "2026-10-30T09:05:00+00:00", event: "admin_secret_rotated", detail: { kind: "admin", by: "Ravi" } },
    ],
  }, overrides);
}

function okReply(payload) {
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(payload) });
}

check("each card says where its secret comes from", () => {
  const t = load();
  t.admin.state = state();
  t.render();
  eq(/Set from the environment/.test(t.holderFor("dashboard-secret-status").textContent), true, "dashboard");
  eq(/Changed in this console/.test(t.holderFor("admin-secret-status").textContent), true, "admin");
  t.admin.state = state({ secrets: { dashboard: { configured: false, source: null }, admin: { configured: true, source: "env" } } });
  t.render();
  eq(/Not configured/.test(t.holderFor("dashboard-secret-status").textContent), true, "unset");
});

check("the record of changes reads as sentences, newest first, with the name", () => {
  const t = load();
  t.admin.state = state();
  t.render();
  const items = t.holderFor("audit-list").children.map((li) => li.textContent);
  eq(items.length, 2, "two entries");
  eq(/Admin secret changed/.test(items[0]) && /by Ravi/.test(items[0]), true, `newest first: ${items[0]}`);
  eq(/Quotation desk password changed/.test(items[1]) && /by Dana/.test(items[1]), true, `then the older: ${items[1]}`);
  t.admin.state = state({ audit: [] });
  t.render();
  eq(/Nothing changed here yet/.test(t.holderFor("audit-list").textContent), true, "empty");
});

checkAsync("a rotation posts kind, current, new and the name — never the confirmation — and the reply becomes the page", async () => {
  const calls = [];
  const t = load((url, init) => {
    calls.push({ url, body: JSON.parse(init.body) });
    return okReply({ ok: true, state: state({ secrets: { dashboard: { configured: true, source: "admin" }, admin: { configured: true, source: "env" } } }) });
  });
  t.admin.state = state();
  const done = await t.submitRotation("dashboard", { current: "the-admin-secret", new: NEW_DESK, confirm: NEW_DESK, by: "Dana" });
  eq(!!done, true, "resolved");
  eq(calls[0].url, "/api/admin/secrets/rotate", "route");
  eq(JSON.stringify(calls[0].body), JSON.stringify({ kind: "dashboard", current: "the-admin-secret", new: NEW_DESK, by: "Dana" }), "exact body");
  eq(t.admin.state.secrets.dashboard.source, "admin", "state replaced");
  eq(/every operator must sign in again/.test(t.holderFor("admin-notice").textContent), true, "notice");
});

checkAsync("a mismatched confirmation never reaches the server", async () => {
  let posted = 0;
  const t = load(() => { posted += 1; return okReply({}); });
  t.admin.state = state();
  const done = await t.submitRotation("admin", { current: "x", new: NEW_ADMIN, confirm: `${NEW_ADMIN}-typo`, by: "Dana" });
  eq(done, null, "nothing sent");
  eq(posted, 0, "no fetch");
  eq(/do not match/.test(t.holderFor("admin-error").textContent), true, "the reason");
});

checkAsync("a refused rotation shows the server's sentence and leaves the page alone", async () => {
  const t = load(() => Promise.resolve({ ok: false, status: 409, json: () => Promise.resolve({ error: "The current admin secret does not match." }) }));
  t.admin.state = state();
  await t.post("secrets/rotate", { kind: "admin", current: "wrong", new: NEW_ADMIN, by: "Dana" }, "done");
  eq(t.holderFor("admin-error").textContent, "⚠ The current admin secret does not match.", "the sentence");
  eq(t.admin.state.secrets.admin.source, "admin", "unchanged");
  eq(t.holderFor("admin-notice").hidden, true, "no success notice");
});

checkAsync("an expired admin session sends the page back to the sign-in", async () => {
  const assigned = [];
  const t = load(
    () => Promise.resolve({ ok: false, status: 401, json: () => Promise.resolve({ error: "unauthorized" }) }),
    (url) => assigned.push(url),
  );
  t.admin.state = state();
  await t.post("secrets/rotate", { kind: "admin" }, "done");
  eq(assigned[0], "/admin/login", "redirected");
});

(async () => {
  for (const [name, fn] of asyncChecks) {
    try { await fn(); console.log(`  ok   ${name}`); }
    catch (err) { failures += 1; console.log(`  FAIL ${name}\n       ${err.message}`); }
  }
  console.log(failures ? `\n  ${failures} failure(s)` : "\n  all passed");
  process.exit(failures ? 1 : 0);
})();

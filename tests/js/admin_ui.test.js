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
    body: { dataset: {} },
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
    "\n;globalThis.__t = { admin, render, post, submitRotation, renderMailboxes, mailboxAction, loadMailboxes, loadHandlers, hideLink, document," +
    " holderFor: (id) => document.getElementById(id) };";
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

check("the admin console secret card says where its secret comes from", () => {
  const t = load();
  t.admin.state = state();
  t.render();
  eq(/Changed in this console/.test(t.holderFor("admin-secret-status").textContent), true, "admin");
  t.admin.state = state({ secrets: { admin: { configured: false, source: null } } });
  t.render();
  eq(/Not configured/.test(t.holderFor("admin-secret-status").textContent), true, "unset");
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

/* ---- Employee mailboxes ---- */

const LINK = "https://desk.example/onboard#abcdef0123456789.SECRETSECRETSECRETSECRETSECRETSECRETSECRET1";

function slots(overrides) {
  const rows = "abcdefghijklmnop".split("").map((slot) => ({
    slot, state: "available", address: null, connected_at: null, invite_expires_at: null,
  }));
  for (const [slot, patch] of Object.entries(overrides || {})) {
    Object.assign(rows.find((row) => row.slot === slot), patch);
  }
  return rows;
}

function mailboxReply(rows, extra) {
  return okReply(Object.assign({ ok: true, configured: true, slots: rows }, extra));
}

function descendants(node, out) {
  out = out || [];
  for (const child of node.children) { out.push(child); descendants(child, out); }
  return out;
}

function buttonLabels(row) {
  return descendants(row).filter((n) => n.tagName === "button").map((n) => n.textContent);
}

function clickButton(root, label) {
  const button = descendants(root).find((n) => n.tagName === "button" && n.textContent === label);
  if (!button) throw new Error(`no button "${label}"`);
  return button.listeners.click[0]();
}

function mailboxPage(fetchStub, rows) {
  const t = load(fetchStub);
  t.holderFor("mailbox-by").value = "Dana";
  t.admin.mailboxes = { configured: true, slots: rows || slots() };
  t.renderMailboxes();
  return t;
}

check("the mailbox section stays hidden until onboarding is configured", () => {
  const t = load();
  t.admin.mailboxes = { configured: false, slots: [] };
  t.renderMailboxes();
  eq(t.holderFor("mailbox-section").hidden, true, "hidden");
  eq(t.holderFor("mailbox-list").children.length, 0, "no rows");
});

check("only active slots are shown; available slots collapse into a single connect row", () => {
  const t = mailboxPage(null, slots({
    a: { state: "connected", address: "emp@example.com", connected_at: "2026-11-01T09:00:00+00:00" },
    b: { state: "reauth_required", address: "b@example.com" },
    c: { state: "pending_connection", address: "c@example.com", invite_expires_at: "2026-11-10T09:00:00+00:00" },
    d: { state: "disabled", address: "d@example.com" },
    p: { state: "file" },
  }));
  const rows = t.holderFor("mailbox-list").children;
  // 4 active + 1 file + 1 "Connect" row (11 available slots collapsed)
  eq(rows.length, 6, "rows");
  eq(buttonLabels(rows[0]).join("|"), "Reconnect|Pause|Disconnect", "connected");
  eq(buttonLabels(rows[1]).join("|"), "Reconnect|Disconnect", "needs reconnecting");
  eq(buttonLabels(rows[2]).join("|"), "New link", "pending");
  eq(buttonLabels(rows[3]).join("|"), "Resume|Disconnect", "paused");
  eq(buttonLabels(rows[4]).length, 0, "account-file slot is read-only");
  eq(buttonLabels(rows[5]).join("|"), "Connect", "connect row has one button");
  eq(/emp@example.com/.test(rows[0].textContent) && /Connected/.test(rows[0].textContent), true, "address and state");
  eq(/Needs reconnecting/.test(rows[1].textContent), true, "reauth label");
  eq(/Set up from account files/.test(rows[4].textContent), true, "file label");
});

checkAsync("an action without a name never reaches the server", async () => {
  let posted = 0;
  const t = mailboxPage(() => { posted += 1; return mailboxReply(slots()); });
  t.holderFor("mailbox-by").value = "   ";
  const done = await t.mailboxAction("invite", "a", { address: "emp@example.com" });
  eq(done, null, "nothing sent");
  eq(posted, 0, "no fetch");
  eq(/Enter your name/.test(t.holderFor("admin-error").textContent), true, "the reason");
});

checkAsync("an invite posts slot, address and name, shows the link once, and never prints it in the table", async () => {
  const calls = [];
  const t = mailboxPage((url, init) => {
    calls.push({ url, body: JSON.parse(init.body) });
    return mailboxReply(
      slots({ a: { state: "pending_connection", address: "emp@example.com", invite_expires_at: "2026-11-10T09:00:00+00:00" } }),
      { link: LINK, expires_at: "2026-11-10T09:00:00+00:00" });
  });
  await t.mailboxAction("invite", "a", { address: "emp@example.com" });
  eq(calls[0].url, "/api/admin/mailboxes/invite", "route");
  eq(JSON.stringify(calls[0].body), JSON.stringify({ slot: "a", by: "Dana", address: "emp@example.com" }), "exact body");
  eq(t.holderFor("mailbox-link").hidden, false, "link box shown");
  eq(t.holderFor("mailbox-link-value").value, LINK, "the link");
  eq(/slot A/.test(t.holderFor("mailbox-link-slot").textContent), true, "which slot");
  eq(t.holderFor("mailbox-list").textContent.includes("SECRETSECRET"), false, "not in the table");
  eq(t.holderFor("admin-notice").textContent.includes("SECRETSECRET"), false, "not in the notice");
  t.hideLink();
  eq(t.holderFor("mailbox-link").hidden, true, "hidden again");
  eq(t.holderFor("mailbox-link-value").value, "", "and cleared");
});

checkAsync("any later action clears a link that was on screen", async () => {
  let call = 0;
  const t = mailboxPage(() => {
    call += 1;
    return call === 1 ? mailboxReply(slots(), { link: LINK, expires_at: null }) : mailboxReply(slots());
  });
  await t.mailboxAction("invite", "a", { address: "emp@example.com" });
  eq(t.holderFor("mailbox-link").hidden, false, "shown");
  await t.mailboxAction("disable", "a", {});
  eq(t.holderFor("mailbox-link").hidden, true, "gone");
  eq(t.admin.link, null, "not kept");
});

checkAsync("disconnect asks for a second click before anything is sent", async () => {
  const calls = [];
  const t = mailboxPage((url, init) => {
    calls.push(JSON.parse(init.body));
    return mailboxReply(slots(), { revoked_at_google: true });
  }, slots({ a: { state: "connected", address: "emp@example.com" } }));
  const row = () => t.holderFor("mailbox-list").children[0];
  clickButton(row(), "Disconnect");
  eq(calls.length, 0, "first click only asks");
  eq(buttonLabels(row()).includes("Confirm: disconnect slot a"), true, "confirmation offered");
  await clickButton(row(), "Confirm: disconnect slot a");
  eq(calls.length, 1, "now sent");
  eq(JSON.stringify(calls[0]), JSON.stringify({ slot: "a", by: "Dana" }), "body");
  eq(/access removed at Google/.test(t.holderFor("admin-notice").textContent), true, "says Google was told");
});

checkAsync("a disconnect Google could not confirm tells the admin what to do", async () => {
  const t = mailboxPage(() => mailboxReply(slots(), { revoked_at_google: false }));
  await t.mailboxAction("disconnect", "a", {});
  eq(/myaccount\.google\.com\/permissions/.test(t.holderFor("admin-notice").textContent), true, "the manual step");
});

checkAsync("a refusal shows the server's sentence and no link", async () => {
  const t = mailboxPage(() => Promise.resolve({
    ok: false, status: 409, json: () => Promise.resolve({ error: "Slot a is already connected; use reconnect instead." }),
  }));
  await t.mailboxAction("invite", "a", { address: "emp@example.com" });
  eq(t.holderFor("admin-error").textContent, "⚠ Slot a is already connected; use reconnect instead.", "sentence");
  eq(t.admin.link, null, "no link");
});

checkAsync("an expired admin session sends the mailbox table back to the sign-in too", async () => {
  const assigned = [];
  const t = load(
    () => Promise.resolve({ ok: false, status: 401, json: () => Promise.resolve({}) }),
    (url) => assigned.push(url),
  );
  t.holderFor("mailbox-by").value = "Dana";
  await t.mailboxAction("invite", "a", { address: "emp@example.com" });
  await t.loadMailboxes();
  eq(assigned.join(","), "/admin/login,/admin/login", "both redirected");
});

checkAsync("loading the table when onboarding is off leaves the section hidden", async () => {
  const t = load(() => okReply({ configured: false, slots: [] }));
  await t.loadMailboxes();
  eq(t.holderFor("mailbox-section").hidden, true, "hidden");
});

checkAsync("maintenance blocks admin and mailbox mutations before fetch", async () => {
  let calls = 0;
  const t = load(() => { calls += 1; throw new Error("unexpected fetch"); });
  t.document.body.dataset.maintenance = "true";
  await t.post("users/add", {});
  await t.mailboxAction("invite", "a", {});
  eq(calls, 0, "no mutation requests");
});

check("disconnected historical mailbox rows have no onboarding actions", () => {
  const t = load();
  t.admin.mailboxes = { configured: true, slots: [{ slot: "e", state: "historical",
    read_only: true, address: "mailbox@example.invalid", history_available: true,
    history_complete: true }] };
  t.renderMailboxes();
  const row = t.holderFor("mailbox-list").children[0];
  eq(/historical records available/.test(row.textContent), true, "saved data labelled");
  eq(/Gmail disconnected/.test(row.textContent), true, "connectivity separate");
  eq(row.children[2].children.length, 0, "no reconnect or send controls");
});

checkAsync("unavailable history does not look like an empty desk", async () => {
  const t = load(() => okReply({ requests: [], history_availability: { complete: false } }));
  await t.loadHandlers();
  const empty = t.holderFor("handlers-empty");
  eq(empty.hidden, false, "status visible");
  eq(empty.textContent, "Historical request data is unavailable or incomplete.", "history status");
});

checkAsync("requests nobody handled are grouped as Unassigned, and that pill filters to them", async () => {
  const t = load(() => okReply({ requests: [
    { request_id: "R-1", handled_by: "Asha", status: "Quoted" },
    { request_id: "R-2", handled_by: null, status: "Pending" },
    { request_id: "R-3", status: "Pending" },
  ], history_availability: { complete: true } }));
  await t.loadHandlers();
  const pills = t.holderFor("handler-pills").children;
  const labels = pills.map((p) => p.textContent);
  eq(labels.some((l) => /null/.test(l)), false, "no pill reads null");
  const unassigned = pills.find((p) => /^Unassigned/.test(p.textContent));
  eq(Boolean(unassigned) && /2/.test(unassigned.textContent), true, "two unassigned");
  unassigned.listeners.click.forEach((fn) => fn());
  const rows = t.holderFor("handlers-body").children;
  eq(rows.length, 2, "the pill shows the two unassigned requests");
  eq(rows[0].children[0].attrs["data-label"], "Request", "cells carry their column name");
});

function handlerRequests(count) {
  return Array.from({ length: count }, (_, i) => ({
    request_id: `R-${i + 1}`, account: "synthetic", subject: `Subject ${i + 1}`,
    status: i % 2 ? "Pending" : "Quoted", handled_by: i % 2 ? "Ravi" : "Asha",
  }));
}

function handlerPager(t) { return t.holderFor("handlers-pagination").children; }
function clickHandler(node) { node.listeners.click.forEach((fn) => fn()); }

checkAsync("handler pages cover empty, single, exact and partial page boundaries", async () => {
  for (const count of [0, 1, 10, 11, 20, 21]) {
    const t = load(() => okReply({ requests: handlerRequests(count) }));
    await t.loadHandlers();
    const [previous, indicator, next] = handlerPager(t);
    eq(t.holderFor("handlers-body").children.length, Math.min(10, count), `rows for ${count}`);
    eq(indicator.textContent, `${count ? 1 : 0}–${Math.min(10, count)} of ${count} · Page 1 of ${Math.max(1, Math.ceil(count / 10))}`, "range and total");
    eq(previous.disabled, true, "previous disabled on first page");
    eq(next.disabled, count <= 10, "next availability");
    eq(t.holderFor("handlers-empty").hidden, count !== 0, "empty message");
  }
});

checkAsync("handler navigation preserves details and makes no write requests", async () => {
  const requests = handlerRequests(23);
  const before = JSON.stringify(requests);
  const calls = [];
  const t = load((url, options) => { calls.push({ url, options }); return okReply({ requests }); });
  await t.loadHandlers();
  clickHandler(handlerPager(t)[0]); // a disabled control cannot move before page 1
  eq(t.holderFor("handlers-body").children[0].children[0].textContent, "R-1", "first page bound");
  clickHandler(handlerPager(t)[2]);
  eq(handlerPager(t)[1].textContent, "11–20 of 23 · Page 2 of 3", "middle page");
  eq(t.holderFor("handlers-body").children[0].children.map((c) => c.textContent).join("|"), "R-11|synthetic|Subject 11|Quoted|Asha", "all request details retained");
  clickHandler(handlerPager(t)[2]);
  eq(t.holderFor("handlers-body").children.length, 3, "partial final page");
  eq(handlerPager(t)[2].disabled, true, "next disabled on last page");
  clickHandler(handlerPager(t)[2]);
  eq(handlerPager(t)[1].textContent, "21–23 of 23 · Page 3 of 3", "last page bound");
  clickHandler(handlerPager(t)[0]);
  eq(handlerPager(t)[1].textContent, "11–20 of 23 · Page 2 of 3", "back navigation");
  eq(JSON.stringify(requests), before, "source statuses and assignments unchanged");
  eq(calls.length, 1, "navigation makes no extra requests or audit writes");
  eq(calls[0].url, "/api/admin/handlers", "only the read endpoint");
  eq(calls[0].options, undefined, "no POST options");
});

checkAsync("handler filters reset pagination and count only the selected operator", async () => {
  const requests = handlerRequests(25);
  requests.push({ request_id: "unassigned", status: "Pending", handled_by: null });
  const t = load(() => okReply({ requests }));
  await t.loadHandlers();
  const filter = (label) => clickHandler(t.holderFor("handler-pills").children.find((p) => p.textContent.startsWith(label)));
  clickHandler(handlerPager(t)[2]);
  filter("Asha");
  eq(handlerPager(t)[1].textContent, "1–10 of 13 · Page 1 of 2", "filter resets page and total");
  clickHandler(handlerPager(t)[2]);
  eq(handlerPager(t)[1].textContent, "11–13 of 13 · Page 2 of 2", "filtered final page");
  eq(t.holderFor("handlers-body").children.every((r) => r.children[4].textContent === "Asha"), true, "only selected operator");
  filter("Ravi");
  eq(handlerPager(t)[1].textContent, "1–10 of 12 · Page 1 of 2", "operator switch resets page");
  filter("Unassigned");
  eq(handlerPager(t)[1].textContent, "1–1 of 1 · Page 1 of 1", "unassigned total");
  filter("All");
  eq(handlerPager(t)[1].textContent, "1–10 of 26 · Page 1 of 3", "all filter restored at page 1");
});

checkAsync("an empty handler refresh clears stale rows and pagination", async () => {
  let requests = handlerRequests(11);
  const t = load(() => okReply({ requests }));
  await t.loadHandlers();
  clickHandler(handlerPager(t)[2]);
  requests = [];
  await t.loadHandlers();
  eq(t.holderFor("handlers-body").children.length, 0, "stale rows removed");
  eq(handlerPager(t)[1].textContent, "0–0 of 0 · Page 1 of 1", "empty total and page reset");
  eq(handlerPager(t)[0].disabled && handlerPager(t)[2].disabled, true, "both controls disabled");
});

(async () => {
  for (const [name, fn] of asyncChecks) {
    try { await fn(); console.log(`  ok   ${name}`); }
    catch (err) { failures += 1; console.log(`  FAIL ${name}\n       ${err.message}`); }
  }
  console.log(failures ? `\n  ${failures} failure(s)` : "\n  all passed");
  process.exit(failures ? 1 : 0);
})();

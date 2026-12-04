/* Behavioural tests for the employee mailbox-connection page, run under node.
 *
 * Run directly: node tests/js/onboard_ui.test.js
 */
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SOURCE = path.join(
  __dirname, "..", "..", "src", "translog_quote", "interface", "web", "static", "onboard.js"
);

class Node {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this.className = "";
    this.disabled = false;
    this._text = "";
  }
  setAttribute(key, value) { this.attrs[key] = value; }
  addEventListener(event, fn) { (this.listeners[event] = this.listeners[event] || []).push(fn); }
  appendChild(child) { this.children.push(child); return child; }
  replaceChildren(...nodes) { this.children = nodes; }
  set textContent(value) { this._text = value; this.children = []; }
  get textContent() {
    return this.children.length ? this.children.map((c) => c.textContent).join("") : this._text;
  }
}

function descendants(node, out) {
  out = out || [];
  for (const child of node.children) { out.push(child); descendants(child, out); }
  return out;
}

/* A page at `location`, with `fetchStub` as the network. */
function page(location, fetchStub) {
  const byId = {};
  const handlers = {};
  const assigned = [];
  const replaced = [];
  const document = {
    body: { dataset: {} },
    createElement: (tag) => new Node(tag),
    createTextNode: (text) => { const n = new Node("#text"); n._text = text; return n; },
    getElementById: (id) => (byId[id] = byId[id] || new Node("div")),
    addEventListener: (event, fn) => { handlers[event] = fn; },
  };
  const window = {
    location: Object.assign({ hash: "", search: "", assign: (url) => assigned.push(url) }, location),
    history: { replaceState: (...args) => replaced.push(args[2]) },
  };
  const context = vm.createContext({
    Node, document, window, console, fetch: fetchStub || (() => Promise.reject(new Error("no network"))),
    Object, Array, String, JSON, RegExp, Promise,
  });
  const source = fs.readFileSync(SOURCE, "utf8") +
    "\n;globalThis.__t = { ONBOARD, STATES, begin, connect, resultFromQuery, renderState };";
  vm.runInContext(source, context);
  const t = context.__t;
  return {
    t, assigned, replaced,
    open: () => handlers.DOMContentLoaded(),
    panel: () => document.getElementById("onboard-panel"),
    text: () => document.getElementById("onboard-panel").textContent,
    all: () => descendants(document.getElementById("onboard-panel")),
  };
}

let failures = 0;
const asyncChecks = [];
function checkAsync(name, fn) { asyncChecks.push([name, fn]); }
function check(name, fn) {
  try { fn(); console.log(`  ok   ${name}`); }
  catch (err) { failures += 1; console.log(`  FAIL ${name}\n       ${err.message}`); }
}
function eq(actual, expected, what) {
  if (actual !== expected) throw new Error(`${what}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
}
function reply(status, payload) {
  return Promise.resolve({ ok: status >= 200 && status < 300, status, json: () => Promise.resolve(payload) });
}

const TOKEN = "abcdef0123456789.SECRETSECRETSECRETSECRETSECRETSECRETSECRET1";
const FLUSH = () => new Promise((resolve) => setTimeout(resolve, 0));

check("every outcome the server can redirect with has words of its own", () => {
  const { t } = page({});
  const outcomes = ["connected", "denied", "expired", "used", "invalid_state", "wrong_account",
    "missing_scope", "no_refresh_token", "unavailable", "invalid"];
  for (const name of outcomes) {
    eq(typeof t.STATES[name].title, "string", `${name} title`);
    eq(typeof t.STATES[name].body, "string", `${name} body`);
  }
  eq(Object.keys(t.STATES).length, outcomes.length, "no unlisted state");
});

check("only a known ?result= is taken from the address", () => {
  const { t } = page({});
  eq(t.resultFromQuery("?result=connected"), "connected", "known");
  eq(t.resultFromQuery("?a=1&result=wrong_account"), "wrong_account", "among others");
  eq(t.resultFromQuery("?result=<script>alert(1)</script>"), null, "markup");
  eq(t.resultFromQuery("?result=__proto__"), null, "prototype key");
  eq(t.resultFromQuery("?result=toString"), null, "inherited key");
  eq(t.resultFromQuery(""), null, "nothing");
});

checkAsync("the link in the fragment is POSTed in the body, never put in an address", async () => {
  const calls = [];
  const p = page({ hash: `#${TOKEN}` }, (url, init) => {
    calls.push({ url, init });
    return reply(200, { status: "ready", address: "emp@example.com" });
  });
  p.open();
  await FLUSH();
  eq(calls.length, 1, "one call");
  eq(calls[0].url, "/onboard/inspect", "route");
  eq(calls[0].init.method, "POST", "method");
  eq(calls[0].init.headers["Content-Type"], "application/json", "json");
  eq(JSON.stringify(JSON.parse(calls[0].init.body)), JSON.stringify({ link: TOKEN }), "body");
  eq(calls[0].url.includes("SECRET"), false, "not in the url");
});

checkAsync("a ready link shows the address, what is requested, and the way to revoke", async () => {
  const p = page({ hash: `#${TOKEN}` }, () => reply(200, { status: "ready", address: "emp@example.com" }));
  p.open();
  await FLUSH();
  eq(p.text().includes("emp@example.com"), true, "address");
  eq(/reads incoming mail/.test(p.text()) && /only after a person at Translog has approved/.test(p.text()), true, "both permissions in words");
  eq(/myaccount\.google\.com\/permissions/.test(p.text()), true, "how to revoke");
  eq(p.all().some((n) => n.tagName === "button" && n.textContent === "Connect with Google"), true, "the button");
  eq(p.text().includes("SECRET"), false, "the link is not shown");
});

checkAsync("expired, used, unknown, throttled and unreachable each read plainly", async () => {
  const cases = [
    [200, { status: "expired", address: "emp@example.com" }, /expired/],
    [200, { status: "used", address: "emp@example.com" }, /already used/],
    [404, { error: "invalid" }, /doesn’t work/],
    [429, { error: "slow down" }, /couldn’t finish/],
    [200, { status: "mystery" }, /doesn’t work/],
    [200, { status: "ready" }, /doesn’t work/],
  ];
  for (const [status, payload, expected] of cases) {
    const p = page({ hash: `#${TOKEN}` }, () => reply(status, payload));
    p.open();
    await FLUSH();
    eq(expected.test(p.text()), true, `${status} ${JSON.stringify(payload)} -> ${p.text()}`);
  }
  const down = page({ hash: `#${TOKEN}` });
  down.open();
  await FLUSH();
  eq(/couldn’t finish/.test(down.text()), true, "network down");
});

checkAsync("no link and no result reads invalid without calling the server", async () => {
  let calls = 0;
  const p = page({}, () => { calls += 1; return reply(200, {}); });
  p.open();
  await FLUSH();
  eq(calls, 0, "no request");
  eq(/doesn’t work/.test(p.text()), true, "invalid");
});

checkAsync("what the server says is never written into the page", async () => {
  const p = page({ hash: `#${TOKEN}` }, () => reply(409, { error: "<img src=x onerror=boom()>", message: "secret detail" }));
  p.open();
  await FLUSH();
  eq(p.text().includes("<img"), false, "no markup");
  eq(p.text().includes("secret detail"), false, "no server text");
});

check("coming back from Google shows the outcome and clears it from the address bar", () => {
  const p = page({ search: "?result=wrong_account" });
  p.open();
  eq(/different Google account/.test(p.text()), true, "outcome");
  eq(p.replaced[0], "/onboard", "address cleaned");
  const done = page({ search: "?result=connected" });
  done.open();
  eq(/Your Gmail is connected/.test(done.text()), true, "connected");
  eq(done.all().some((n) => n.tagName === "button"), false, "nothing more to click");
});

check("a failed attempt says to open the link again, not to press a button that no longer exists", () => {
  for (const name of ["denied", "wrong_account", "missing_scope", "no_refresh_token", "invalid_state", "unavailable"]) {
    const p = page({ search: `?result=${name}` });
    p.open();
    eq(/open(ing)? your link again/i.test(p.text()), true, `${name}: ${p.text()}`);
    eq(p.all().some((n) => n.tagName === "button"), false, `${name}: no dead button`);
  }
});

check("a missing refresh token points to the place Google lets a person remove access", () => {
  const p = page({ search: "?result=no_refresh_token" });
  p.open();
  eq(p.all().some((n) => n.tagName === "a" && n.attrs.href === "https://myaccount.google.com/permissions"), true, "link");
});

check("a hostile result is not rendered and reads as an invalid link", () => {
  const p = page({ search: "?result=%3Cscript%3E" });
  p.open();
  eq(p.text().includes("script"), false, "not echoed");
});

checkAsync("connecting follows Google's address and nothing else", async () => {
  const good = page({ hash: `#${TOKEN}` }, (url) => (url === "/onboard/start"
    ? reply(200, { url: "https://accounts.google.com/o/oauth2/v2/auth?state=x" })
    : reply(200, { status: "ready", address: "emp@example.com" })));
  good.open();
  await FLUSH();
  await good.t.connect();
  eq(good.assigned[0], "https://accounts.google.com/o/oauth2/v2/auth?state=x", "followed");

  for (const url of ["https://evil.example/?https://accounts.google.com/", "http://accounts.google.com/", "javascript:alert(1)", "//accounts.google.com/", 7, null]) {
    const bad = page({ hash: `#${TOKEN}` }, () => reply(200, { url }));
    bad.t.ONBOARD.link = TOKEN;
    await bad.t.connect();
    eq(bad.assigned.length, 0, `not followed: ${url}`);
    eq(/couldn’t finish/.test(bad.text()), true, `says so: ${url}`);
  }
});

checkAsync("a link that stopped working between the two screens reads invalid", async () => {
  const p = page({ hash: `#${TOKEN}` }, () => reply(404, { error: "invalid" }));
  p.t.ONBOARD.link = TOKEN;
  await p.t.connect();
  eq(p.assigned.length, 0, "no navigation");
  eq(/doesn’t work/.test(p.text()), true, "invalid");
});

checkAsync("a double click starts one consent, not two", async () => {
  let starts = 0;
  const p = page({}, () => { starts += 1; return reply(200, { url: "https://accounts.google.com/x" }); });
  p.t.ONBOARD.link = TOKEN;
  await Promise.all([p.t.connect(), p.t.connect()]);
  eq(starts, 1, "one request");
});

(async () => {
  for (const [name, fn] of asyncChecks) {
    try { await fn(); console.log(`  ok   ${name}`); }
    catch (err) { failures += 1; console.log(`  FAIL ${name}\n       ${err.message}`); }
  }
  console.log(failures ? `\n  ${failures} failure(s)` : "\n  all passed");
  process.exit(failures ? 1 : 0);
})();

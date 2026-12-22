/* The M5-S3 shadow reviewer page's script, run under node.
 *
 * Pins what the page promises: customer-derived text can only ever land in a text node (the
 * stub throws on any HTML assignment), the page never polls, it sends only
 * {day, digest, verdict, basis} (never a name or a mailbox), it offers only the bases the
 * server listed, it shows fixed sentences for errors instead of the server's words, and it
 * goes to /login on a 401.
 *
 * Run directly: node tests/js/shadow_review_ui.test.js
 */
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const STATIC = path.join(
  __dirname, "..", "..", "src", "translog_quote", "interface", "web", "static"
);
const SOURCE = fs.readFileSync(path.join(STATIC, "shadow-review.js"), "utf8");
const HTML = fs.readFileSync(path.join(STATIC, "shadow-review.html"), "utf8");
const HOSTILE = '<img src=x onerror="window.pwned=1"><script>window.pwned=1</script>';

class El {
  constructor(tag, id) {
    this.tag = tag; this.id = id || ""; this._value = ""; this.hidden = false;
    this.className = ""; this.type = ""; this.children = []; this.listeners = {};
    this._text = "";
  }
  get textContent() {
    return this._text + this.children.map((c) => c.textContent).join("");
  }
  set textContent(v) { this._text = String(v); this.children = []; }
  set innerHTML(_v) { throw new Error("innerHTML was assigned"); }
  set outerHTML(_v) { throw new Error("outerHTML was assigned"); }
  // a <select> reports its first option until one is chosen, as a browser does
  get value() {
    return this._value || (this.tag === "select" && this.children.length ? this.children[0].value : "");
  }
  set value(v) { this._value = v; }
  get firstChild() { return this.children.length ? this.children[0] : null; }
  appendChild(c) {
    if (c.parent) c.parent.removeChild(c); // the DOM moves a node, it never copies it
    c.parent = this; this.children.push(c); return c;
  }
  removeChild(c) { this.children = this.children.filter((x) => x !== c); c.parent = null; return c; }
  addEventListener(event, fn) { this.listeners[event] = fn; }
  walk(visit) { visit(this); this.children.forEach((c) => c.walk(visit)); }
  find(tag) { const out = []; this.walk((n) => { if (n.tag === tag) out.push(n); }); return out; }
}

function load(fetchStub) {
  const ids = [...HTML.matchAll(/\bid="([^"]+)"/g)].map((m) => m[1]);
  const byId = {};
  for (const id of ids) byId[id] = new El("div", id);
  byId["sr-table"].tag = "table";
  const assigned = [];
  const timers = [];
  const document = {
    getElementById: (id) => byId[id] || null,
    createElement: (tag) => new El(tag),
  };
  const window = { location: { assign: (url) => assigned.push(url) } };
  const context = vm.createContext({
    document, window, fetch: fetchStub, JSON, console, Promise, encodeURIComponent,
    setInterval: () => { timers.push("interval"); }, setTimeout: () => { timers.push("timeout"); },
  });
  vm.runInContext(SOURCE, context);
  return { byId, assigned, timers, window };
}

const flush = () => new Promise((resolve) => setImmediate(resolve));
const reply = (status, data) => Promise.resolve({ status, json: () => Promise.resolve(data) });

function row(over) {
  return Object.assign({
    digest: "a".repeat(24), at: "2026-12-20T09:00:01+00:00", regex_intent: "uncertain",
    candidate_kind: "admit_rfq", candidate_rule: "I8", model_outcome: "ok", failure: "",
    disagrees: true, latency_ms: 120, model_calls: 1, prompt_tokens: 100,
    completion_tokens: 20, model_id: "m", rules_version: "r1", evidence_state: "not_persisted",
    request_id: null, bases: ["telemetry_only"], my_verdict: null, reason: null, evidence: [],
  }, over || {});
}
const CONFIG = { shadow_enabled: true, mailbox_shadowed: true, show_evidence: false, is_admin: false };
const page = (rows, extra) => Object.assign(
  { day: "20261220", rows: rows, next_cursor: null, config: CONFIG }, extra || {}
);

const results = [];
async function check(name, fn) {
  try { await fn(); results.push([true, name]); console.log("  ok   " + name); }
  catch (err) { results.push([false, name]); console.log("  FAIL " + name + "\n       " + err.message); }
}
function assert(cond, message) { if (!cond) throw new Error(message); }

(async () => {
  await check("the script never polls or schedules anything", async () => {
    const p = load(() => reply(200, page([row()])));
    await flush();
    assert(p.timers.length === 0, "a timer was set: " + p.timers);
    assert(!/setInterval|setTimeout|requestAnimationFrame/.test(SOURCE), "timer API in source");
  });

  await check("it loads the records once, same-origin, with GET and no body", async () => {
    const calls = [];
    load((url, init) => { calls.push([url, init]); return reply(200, page([])); });
    await flush();
    assert(calls.length === 1, "expected one request, got " + calls.length);
    assert(calls[0][0] === "/api/live/shadow/records", "unexpected url " + calls[0][0]);
    assert(calls[0][1].method === "GET" && calls[0][1].credentials === "same-origin", "bad init");
    assert(calls[0][1].body === undefined, "a GET carried a body");
  });

  await check("hostile record fields are shown as text and never become markup", async () => {
    const hostile = row({
      regex_intent: HOSTILE, candidate_kind: HOSTILE, candidate_rule: HOSTILE,
      model_outcome: HOSTILE, failure: HOSTILE, request_id: HOSTILE, reason: HOSTILE,
      evidence_state: "persisted", bases: [HOSTILE],
      evidence: [{ kind: HOSTILE, source: HOSTILE, span: HOSTILE }],
    });
    const p = load(() => reply(200, page([hostile])));
    await flush();
    const rows = p.byId["sr-rows"];
    assert(rows.children.length === 1, "row not rendered");
    assert(rows.textContent.includes(HOSTILE), "the text itself should be visible, as text");
    let tags = [];
    rows.walk((n) => tags.push(n.tag));
    assert(!tags.includes("img") && !tags.includes("script"), "markup element created: " + tags);
    assert(p.window.pwned === undefined, "script ran");
  });

  await check("an empty day shows the empty state and hides the table", async () => {
    const p = load(() => reply(200, page([])));
    await flush();
    assert(p.byId["sr-empty"].hidden === false && p.byId["sr-table"].hidden === true, "state");
    assert(p.byId["sr-more"].hidden === true, "load more shown with no cursor");
  });

  await check("shadow off or not running for this mailbox is announced, not an error", async () => {
    const off = load(() => reply(200, page([], { config: { ...CONFIG, shadow_enabled: false } })));
    await flush();
    assert(/off/i.test(off.byId["sr-banner"].textContent) && !off.byId["sr-banner"].hidden, "off");
    const idle = load(() => reply(200, page([], { config: { ...CONFIG, mailbox_shadowed: false } })));
    await flush();
    assert(/not running/i.test(idle.byId["sr-banner"].textContent), "not running");
    const fine = load(() => reply(200, page([])));
    await flush();
    assert(fine.byId["sr-banner"].hidden === true, "banner shown when all is well");
  });

  await check("only administrators are offered the all-mailbox summary", async () => {
    const op = load(() => reply(200, page([])));
    await flush();
    assert(op.byId["sr-summary-all"].hidden === true, "operator sees the admin button");
    const boss = load(() => reply(200, page([], { config: { ...CONFIG, is_admin: true } })));
    await flush();
    assert(boss.byId["sr-summary-all"].hidden === false, "admin does not");
  });

  await check("a verdict control offers exactly the bases the server listed", async () => {
    const plain = load(() => reply(200, page([row()])));
    await flush();
    const select = plain.byId["sr-rows"].find("select")[0];
    assert(select.children.map((o) => o.value).join() === "telemetry_only", "plain bases");
    const held = load(() => reply(200, page([row({ bases: ["telemetry_only", "original_message"] })])));
    await flush();
    const two = held.byId["sr-rows"].find("select")[0];
    assert(two.children.map((o) => o.value).join() === "telemetry_only,original_message", "held");
    assert(plain.byId["sr-rows"].find("button").length === 4, "four verdict buttons");
  });

  await check("submitting sends only day, digest, verdict and basis, as JSON", async () => {
    const calls = [];
    const stub = (url, init) => {
      calls.push([url, init]);
      return url.endsWith("/verdict") ? reply(201, { status: "recorded" }) : reply(200, page([row()]));
    };
    const p = load(stub);
    await flush();
    const button = p.byId["sr-rows"].find("button")[1];
    await button.listeners.click();
    await flush();
    const post = calls.find((c) => c[1].method === "POST");
    assert(post[0] === "/api/live/shadow/verdict", "bad url " + post[0]);
    assert(post[1].headers["Content-Type"] === "application/json", "bad content type");
    const body = JSON.parse(post[1].body);
    assert(Object.keys(body).sort().join() === "basis,day,digest,verdict", "fields: " + Object.keys(body));
    assert(body.verdict === "candidate_correct" && body.basis === "telemetry_only", "values");
    assert(body.day === "20261220" && body.digest === "a".repeat(24), "identity");
    assert(/You: AI was right/.test(p.byId["sr-rows"].textContent), "verdict not shown");
    assert(p.byId["sr-rows"].find("button").length === 0, "controls remain after a verdict");
  });

  await check("errors are fixed sentences chosen by status, never the server's words", async () => {
    const leak = "Traceback ZXQ-CANARY connection refused redis://secret";
    for (const [status, expect] of [[400, /not valid/], [403, /may not/], [404, /no longer/],
      [429, /Too many/], [503, /unavailable/], [500, /went wrong/]]) {
      const p = load(() => reply(status, { error: leak, message: leak }));
      await flush();
      const text = p.byId["sr-status"].textContent;
      assert(expect.test(text), status + " -> " + text);
      assert(!text.includes("ZXQ") && !text.includes("redis"), "server text leaked: " + text);
    }
    const down = load(() => Promise.reject(new Error(leak)));
    await flush();
    assert(!down.byId["sr-status"].textContent.includes("ZXQ"), "network error text leaked");
  });

  await check("a 401 goes to the sign-in page and shows nothing", async () => {
    const p = load(() => reply(401, { error: "unauthorized" }));
    await flush();
    assert(p.assigned.length === 1 && p.assigned[0] === "/login", "no redirect: " + p.assigned);
    assert(p.byId["sr-status"].textContent === "", "status shown on redirect");
  });

  await check("load more sends the cursor the server gave and appends without repeating", async () => {
    const urls = [];
    const first = row({ digest: "b".repeat(24) });
    const second = row({ digest: "c".repeat(24) });
    const stub = (url) => {
      urls.push(url);
      return urls.length === 1
        ? reply(200, page([first], { next_cursor: "1766221201000:" + "b".repeat(24) }))
        : reply(200, page([second]));
    };
    const p = load(stub);
    await flush();
    assert(p.byId["sr-more"].hidden === false, "no load-more button");
    await p.byId["sr-more"].listeners.click();
    await flush();
    assert(urls[1].includes("cursor=1766221201000%3A" + "b".repeat(24)), "cursor: " + urls[1]);
    assert(p.byId["sr-rows"].children.length === 2, "rows not appended");
    assert(p.byId["sr-more"].hidden === true, "load-more remained");
  });

  await check("the page carries the ids its script needs and no inline code", async () => {
    for (const id of ["sr-day", "sr-load", "sr-rows", "sr-table", "sr-empty", "sr-more",
      "sr-status", "sr-banner", "sr-summary", "sr-summary-all", "sr-summary-box"]) {
      assert(HTML.includes('id="' + id + '"'), "missing #" + id);
    }
    assert(!/<script>|\sstyle=|\sonclick=|javascript:/i.test(HTML), "inline code in the page");
  });

  const failed = results.filter((r) => !r[0]).length;
  console.log(`\n${results.length - failed}/${results.length} passed`);
  process.exit(failed ? 1 : 0);
})();

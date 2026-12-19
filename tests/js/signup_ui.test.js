/* The closed signup page's script, run under node.
 *
 * Registration is temporarily closed server-side (every POST /signup is a 403). This pins
 * that the page script still loads against the closed page, never navigates away as if
 * signup had worked, shows the server's words, and leaves the button usable.
 *
 * Run directly: node tests/js/signup_ui.test.js
 */
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const STATIC = path.join(
  __dirname, "..", "..", "src", "translog_quote", "interface", "web", "static"
);
const SOURCE = path.join(STATIC, "signup.js");
const HTML = fs.readFileSync(path.join(STATIC, "signup.html"), "utf8");

class El {
  constructor(id) { this.id = id; this.value = ""; this.hidden = false; this.disabled = false;
    this.textContent = ""; this.listeners = {}; }
  addEventListener(event, fn) { this.listeners[event] = fn; }
}

function load(fetchStub) {
  const ids = [...HTML.matchAll(/\bid="([^"]+)"/g)].map((m) => m[1]);
  const byId = {};
  for (const id of ids) byId[id] = new El(id);
  const assigned = [];
  const document = { getElementById: (id) => byId[id] || null };
  const window = { location: { assign: (url) => assigned.push(url) } };
  const context = vm.createContext({ document, window, fetch: fetchStub, JSON, console, Promise });
  vm.runInContext(fs.readFileSync(SOURCE, "utf8"), context);
  return { byId, assigned };
}

async function submit(page, passwords) {
  page.byId["signup-username"].value = "someone@example.com";
  page.byId["signup-password"].value = passwords[0];
  page.byId["signup-confirm"].value = passwords[1];
  await page.byId["signup-form"].listeners.submit({ preventDefault() {} });
}

const results = [];
async function check(name, fn) {
  try { await fn(); results.push([true, name]); console.log("  ok   " + name); }
  catch (err) { results.push([false, name]); console.log("  FAIL " + name + "\n       " + err.message); }
}
function assert(cond, message) { if (!cond) throw new Error(message); }

(async () => {
  await check("the page announces that registration is closed and hides the form", async () => {
    assert(/Registration is temporarily closed/.test(HTML), "closure notice missing");
    assert(/<form id="signup-form"[^>]*\bhidden\b/.test(HTML), "form is not hidden");
  });

  await check("the script loads against the closed page without throwing", async () => {
    load(() => Promise.reject(new Error("no network")));
  });

  await check("a 403 from the server is shown, never treated as success", async () => {
    const page = load(() => Promise.resolve({
      ok: false, status: 403, json: () => Promise.resolve({ error: "Registration is temporarily closed." }),
    }));
    await submit(page, ["a-long-enough-pass", "a-long-enough-pass"]);
    assert(page.assigned.length === 0, "navigated away after a refusal");
    assert(page.byId["signup-error"].hidden === false, "error not shown");
    assert(/temporarily closed/.test(page.byId["signup-error"].textContent), "server words not shown");
    assert(page.byId["signup-submit"].disabled === false, "button left disabled");
  });

  await check("mismatched passwords are caught before any request is made", async () => {
    let called = false;
    const page = load(() => { called = true; return Promise.reject(new Error("x")); });
    await submit(page, ["a-long-enough-pass", "something-else-long"]);
    assert(!called, "a request was sent");
    assert(/do not match/.test(page.byId["signup-error"].textContent), "mismatch not reported");
  });

  await check("a network failure is reported in words and the button is usable again", async () => {
    const page = load(() => Promise.reject(new Error("offline")));
    await submit(page, ["a-long-enough-pass", "a-long-enough-pass"]);
    assert(/did not respond/.test(page.byId["signup-error"].textContent), "no failure message");
    assert(page.byId["signup-submit"].disabled === false, "button left disabled");
  });

  const failed = results.filter((r) => !r[0]).length;
  console.log(`\n${results.length - failed}/${results.length} passed`);
  process.exit(failed ? 1 : 0);
})();

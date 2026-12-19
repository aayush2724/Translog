/* The admin console's password-reset control while reset is disabled, run under node.
 * Only `resetButton` is evaluated, with a stub element factory.
 * Run directly: node tests/js/admin_reset_ui.test.js
 */
"use strict";
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const SOURCE = fs.readFileSync(path.join(__dirname, "..", "..", "src", "translog_quote",
  "interface", "web", "static", "admin.js"), "utf8");

const match = SOURCE.match(/function resetButton\(\) \{[\s\S]*?\n\}\n/);
let failed = 0;
function check(name, fn) {
  try { fn(); console.log("  ok   " + name); } catch (e) { failed++; console.log("  FAIL " + name + "\n       " + e.message); }
}
function assert(c, m) { if (!c) throw new Error(m); }

check("resetButton is present in the console script", () => assert(match, "function not found"));
check("the control is disabled, says unavailable, and has no click flow", () => {
  const made = [];
  const el = (tag, attrs, ...kids) => {
    const n = { tag, attrs, kids, disabled: false, listeners: [], addEventListener(e) { this.listeners.push(e); } };
    made.push(n); return n;
  };
  const ctx = vm.createContext({ el });
  vm.runInContext(match[0] + "\nthis.out = resetButton();", ctx);
  const btn = ctx.out;
  assert(btn.disabled === true, "not disabled");
  assert(btn.kids[0] === "Reset unavailable", "label: " + btn.kids[0]);
  assert(/temporarily unavailable/.test(btn.attrs.title), "title missing");
  assert(btn.listeners.length === 0, "a click handler is still attached");
});
check("no confirm-reset flow or /signup hint remains in the script", () => {
  assert(!/Confirm reset/.test(SOURCE), "confirm flow remains");
  assert(!/visit \/signup/.test(SOURCE), "signup hint remains");
  assert(!/post\("users\/reset"/.test(SOURCE), "the script still calls users/reset");
});
process.exit(failed ? 1 : 0);

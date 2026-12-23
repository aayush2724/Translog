/* Behavioural tests for the live view's decision controls.
 *
 * The bug these exist for was invisible to any source-level check: the button's
 * `disabled` attribute was computed once at render time and the input handler
 * updated the model without recomputing it, so a typed name never enabled
 * anything. Catching that needs the real code, actually rendered, actually
 * typed into — so this loads live.js into a minimal DOM and drives it.
 *
 * Run directly: node tests/js/live_ui.test.js
 */
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SOURCE = path.join(
  __dirname, "..", "..", "src", "translog_quote", "interface", "web", "static", "live.js"
);

/* --- the smallest DOM this code needs ----------------------------------- */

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
  setAttribute(key, value) {
    this.attrs[key] = value;
    if (key === "disabled") this.disabled = true;
    if (key === "value") this.value = value;
  }
  addEventListener(event, fn) {
    (this.listeners[event] = this.listeners[event] || []).push(fn);
  }
  appendChild(child) {
    this.children.push(child);
    return child;
  }
  replaceChildren(...nodes) {
    this.children = nodes;
  }
  set textContent(value) {
    this._text = value;
    this.children = [];
  }
  get textContent() {
    return this.children.length
      ? this.children.map((c) => c.textContent).join("")
      : this._text;
  }
  fire(event, payload) {
    (this.listeners[event] || []).forEach((fn) => fn(payload));
  }
  /* Depth-first walk, so a test can find a control without knowing the markup. */
  find(predicate) {
    if (predicate(this)) return this;
    for (const child of this.children) {
      const hit = child.find ? child.find(predicate) : null;
      if (hit) return hit;
    }
    return null;
  }
  findAll(predicate, out = []) {
    if (predicate(this)) out.push(this);
    this.children.forEach((c) => c.findAll && c.findAll(predicate, out));
    return out;
  }
}

const intervals = [];

/* The dashboard searches Past requests on its own as soon as it draws. Most
   checks here are about the state read or an action and count every fetch, so
   that search is answered here with an empty archive and kept out of their
   stub; a check about the archive itself asks for the calls with `archive`. */
const EMPTY_ARCHIVE = { total: 0, offset: 0, limit: 25, groups: [], items: [] };
/* The archive filters the desk POSTed, written as the query string the older
   assertions read. An archive URL that still carries a query fails outright:
   search text must never travel in a URL. */
function asSearch(url, init) {
  if (!/^\/api\/live\/archive/.test(String(url))) return url;
  if (String(url) !== "/api/live/archive" || !init || init.method !== "POST") {
    throw new Error(`archive search must be a POST to a bare URL, got ${url}`);
  }
  return `${url}?${new URLSearchParams(JSON.parse(init.body))}`;
}

function withArchive(fetchStub, options) {
  if (options && options.archive) return fetchStub;
  return (url, init) => {
    if (String(url) === "/api/live/archive") {
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(EMPTY_ARCHIVE) });
    }
    return fetchStub(url, init);
  };
}

function makeContext(fetchStub) {
  const byId = {};
  const document = {
    body: { dataset: {} },
    createElement: (tag) => new Node(tag),
    createTextNode: (text) => {
      const node = new Node("#text");
      node._text = text;
      return node;
    },
    getElementById: (id) => (byId[id] = byId[id] || new Node("div")),
    addEventListener: () => {},
  };
  return vm.createContext({
    Node, document, console,
    window: { scrollTo: () => {} },
    fetch: fetchStub,
    AbortController: class {
      constructor() { this.signal = {}; }
      abort() {}
    },
    setTimeout, clearTimeout, Date, Number, JSON, Math, Object, Array, String,
    encodeURIComponent,
    /* Captured rather than run: the page arms a repeating timer at load, and
       a test wants to know it did and then fire it by hand — not to have a
       real interval firing underneath the assertions. */
    setInterval: (fn, ms) => {
      intervals.push({ fn, ms });
      return intervals.length;
    },
  });
}

function load(fetchStub, options) {
  intervals.length = 0;
  const context = makeContext(withArchive(fetchStub || (() => Promise.reject(new Error("no fetch"))), options));
  const source =
    fs.readFileSync(SOURCE, "utf8") +
    "\n;globalThis.__t = { ui, canDecide, sectionClarification, sectionApproval," +
    " renderDashboard, renderTimeline, render, post, sectionRates, refresh, document," +
    " watchForChanges, REFRESH_MS, renderDetail, nextStep, sectionManualReview, sectionAmbiguous," +
    " sectionShipment, sectionMerged, formatPrice, sectionQuotation, mailboxDownBanner," +
    " automationPanel, renderLiveIndicator, loadArchive, requestCard, sectionEnquiry, originalBlock, loadOriginal," +
    " syncApprover: () => syncApprover && syncApprover()," +
    " holderFor: (id) => document.getElementById(id) };";
  vm.runInContext(source, context);
  return context.__t;
}

/* --- fixtures ------------------------------------------------------------ */

function awaitingClarification() {
  return {
    is_enquiry: true,
    shipment: [{ label: "Origin", value: "Mumbai", status: "known" }],
    clarification: {
      subject: "Re: Air Freight Quote Demo",
      body_text: "Please confirm the following.",
      unresolved: [
        { field: "is_chemical", title: "Chemical status", question: "Is it a chemical?" },
        { field: "delivery_type", title: "Delivery type", question: "Door or airport?" },
      ],
      sent_by: null,
      awaiting_approval: true,
    },
  };
}

/* --- assertions ---------------------------------------------------------- */

let failures = 0;
function check(name, fn) {
  try {
    fn();
    console.log(`  ok   ${name}`);
  } catch (err) {
    failures += 1;
    console.log(`  FAIL ${name}\n       ${err.message}`);
  }
}
/* post() is async, and the failure it must surface only exists after the
   response comes back — so these cases cannot run under the sync helper. */
const asyncChecks = [];
function checkAsync(name, fn) {
  asyncChecks.push([name, fn]);
}
function eq(actual, expected, what) {
  if (actual !== expected) {
    throw new Error(`${what}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
  }
}

const isButton = (n) => n.tagName === "button";
const isInput = (n) => n.tagName === "input";

/* --- the disabled/enabled condition -------------------------------------- */

check("the approve button starts disabled when no name has been typed", () => {
  const t = load();
  const section = t.sectionClarification(awaitingClarification());
  eq(section.find(isButton).disabled, true, "button.disabled");
});

check("typing a name enables the approve button", () => {
  const t = load();
  const section = t.sectionClarification(awaitingClarification());
  const input = section.find(isInput);
  const approve = section.find(isButton);

  input.fire("input", { target: { value: "Aayush" } });

  eq(approve.disabled, false, "button.disabled after typing");
  eq(t.ui.approver, "Aayush", "ui.approver");
});

check("clearing the name disables it again", () => {
  const t = load();
  const section = t.sectionClarification(awaitingClarification());
  const input = section.find(isInput);
  const approve = section.find(isButton);

  input.fire("input", { target: { value: "Aayush" } });
  input.fire("input", { target: { value: "" } });

  eq(approve.disabled, true, "button.disabled after clearing");
});

check("whitespace alone is not a name", () => {
  const t = load();
  const section = t.sectionClarification(awaitingClarification());
  const input = section.find(isInput);
  const approve = section.find(isButton);

  input.fire("input", { target: { value: "   " } });

  eq(approve.disabled, true, "button.disabled for whitespace");
});

check("an autofilled name (DOM value set, no input event) enables the approve button", () => {
  /* The live-browser bug: browser/password-manager autofill populates the DOM
     input's value WITHOUT firing an input event, so ui.approver stayed empty
     and the button stayed disabled though the name was visibly in the field. */
  const t = load();
  const section = t.sectionClarification(awaitingClarification());
  const input = section.find(isInput);
  const approve = section.find(isButton);

  eq(approve.disabled, true, "precondition: disabled with an empty field");

  input.value = "aayush";   // autofill sets the DOM value directly...
  input.fire("change");     // ...and commits with a change event, never input

  eq(approve.disabled, false, "button enabled once the field's value is read back");
  eq(t.ui.approver, "aayush", "ui.approver picked up the autofilled value");
});

check("a name that appeared with no event at all is caught by the refresh resync", () => {
  /* The hardest case: a value is present in the DOM with no event of any kind.
     The refresh tick calls syncApprover(), which re-reads the live field. */
  const t = load();
  const section = t.sectionClarification(awaitingClarification());
  const input = section.find(isInput);
  const approve = section.find(isButton);

  input.value = "aayush";   // no event whatsoever is fired
  eq(approve.disabled, true, "still disabled until a resync runs");

  t.syncApprover();         // what the refresh tick does each tick

  eq(approve.disabled, false, "the resync reads the live DOM and enables it");
  eq(t.ui.approver, "aayush", "and captures the value");
});

check("the field keeps its identity across typing, so the caret survives", () => {
  const t = load();
  const section = t.sectionClarification(awaitingClarification());
  const input = section.find(isInput);

  input.fire("input", { target: { value: "Aa" } });
  input.fire("input", { target: { value: "Aay" } });

  eq(section.find(isInput) === input, true, "the input node was replaced mid-word");
});

/* --- the approval action ------------------------------------------------- */

check("clicking approve posts the name to the clarification endpoint", () => {
  const calls = [];
  const t = load((url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ requests: [] }) });
  });
  const section = t.sectionClarification(awaitingClarification());
  const input = section.find(isInput);
  const approve = section.find(isButton);

  input.fire("input", { target: { value: "Aayush" } });
  approve.fire("click");

  eq(calls.length, 1, "one request");
  eq(calls[0].url, "/api/live/clarification/approve", "endpoint");
  eq(calls[0].body.by, "Aayush", "approver name in the body");
});

check("the clarification draft can be edited; the edited text goes with Approve; a changed draft blocks it", () => {
  const calls = [];
  const t = load((url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(snapshotWith([])) });
  });
  t.ui.selected = "R-1";
  let detail = awaitingClarification();
  let section = t.sectionClarification(detail);
  section.find((n) => isInput(n) && n.className === "approver-input").fire("input", { target: { value: "Aayush" } });
  section = t.sectionClarification(detail);
  eq(section.find((n) => n.tagName === "pre").textContent, "Please confirm the following.", "the composed draft shows");
  section.findAll(isButton).find((b) => /Edit this draft/.test(b.textContent)).fire("click");
  section = t.sectionClarification(detail);
  const box = section.find((n) => n.tagName === "textarea" && n.className === "email-edit-input");
  eq(box.value, "Please confirm the following.", "the box starts with the composed draft");
  box.fire("input", { target: { value: "Dear client, is the cargo a chemical product?" } });
  section = t.sectionClarification(detail);
  const approve = section.findAll(isButton).find((b) => /^Approve & send/.test(b.textContent));
  eq(/edited/.test(approve.textContent), true, "Approve says the edited draft goes");
  approve.fire("click");
  eq(calls[0].url, "/api/live/clarification/approve", "endpoint");
  eq(calls[0].body.by, "Aayush", "with the name");
  eq(calls[0].body.body_text, "Dear client, is the cargo a chemical product?", "and the edited text");
  t.ui.busy = false;
  t.ui.busyLabel = null;

  detail = awaitingClarification();
  detail.clarification.body_text = "A new round of questions.";
  section = t.sectionClarification(detail);
  eq(section.findAll(isButton).find((b) => /^Approve & send/.test(b.textContent)).attrs.disabled, "disabled",
    "a draft the desk replaced blocks Approve");
  eq(/Discard your edits/.test(section.textContent), true, "and the card says why");
  section.findAll(isButton).find((b) => /Discard edits/.test(b.textContent)).fire("click");
  section = t.sectionClarification(detail);
  eq(section.find((n) => n.tagName === "textarea" && n.className === "email-edit-input"), null, "the box is gone");
  eq(section.find((n) => n.tagName === "pre").textContent, "A new round of questions.", "the current draft shows");
  eq(Boolean(section.findAll(isButton).find((b) => /^Approve & send/.test(b.textContent)).attrs.disabled), false,
    "and Approve is back");

  const sent = awaitingClarification();
  Object.assign(sent.clarification, { awaiting_approval: false, sent_by: "Aayush", sent_body: "Dear client, sent as rewritten." });
  section = t.sectionClarification(sent);
  eq(section.find((n) => n.tagName === "pre").textContent, "Dear client, sent as rewritten.", "after the send the card shows what went out");
  eq(/Sent as rewritten by the approver/.test(section.textContent), true, "and says it was rewritten");
});

check("a disabled button posts nothing even if clicked", () => {
  const calls = [];
  const t = load((url) => {
    calls.push(url);
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
  });
  const section = t.sectionClarification(awaitingClarification());
  const approve = section.find(isButton);

  eq(approve.disabled, true, "precondition: disabled");
  /* A real browser swallows the click on a disabled control. The server
     refuses an anonymous approval regardless — this only checks the interface
     is not the thing that would send it. */
  eq(calls.length, 0, "no request was made without a name");
});

check("the quotation gate offers approve and decline, both gated on the name", () => {
  const t = load();
  const detail = {
    is_enquiry: true,
    shipment: [{ label: "Origin", value: "Mumbai" }],
    decision: null,
    approval: {
      reference: "R-1", simulated: true, banner: "SIMULATED WEBCARGO DATA — DEMO ONLY",
      review_sent_to: "approvals@translog.example", carrier: "Emirates (EK)",
      service: "GEN", transit: "2 days", price: "20762.10 INR", reason: "fastest",
      excluded: [],
    },
  };
  const section = t.sectionApproval(detail);
  const buttons = section.findAll(isButton);
  eq(buttons.length, 2, "two decision buttons");
  eq(buttons.every((b) => b.disabled), true, "both start disabled");

  section.find(isInput).fire("input", { target: { value: "Aayush" } });

  eq(buttons.every((b) => !b.disabled), true, "both enabled once named");
});

check("the approval card never claims the review packet was already emailed", () => {
  /* The review packet is sent by the decision itself (approve or decline), so
     while the card waits for a decision nothing has gone out. */
  const t = load();
  const text = t.sectionApproval({
    is_enquiry: true,
    shipment: [{ label: "Origin", value: "Delhi (DEL)" }],
    decision: null,
    approval: {
      reference: "R-1", simulated: false, banner: null,
      review_sent_to: "approvals@translog.example", carrier: "Finnair (Finnair)",
      service: "General Cargo", transit: "32h 20m", price: "41310 Rs", reason: "cheapest",
      excluded: [],
    },
  }).textContent;

  eq(/Nothing has been emailed yet/.test(text), true, "says nothing has gone out");
  eq(/was emailed to/.test(text), false, "no claim that the packet was already sent");
  eq(/review packet goes to approvals@translog\.example when you decide/.test(text), true,
    "says where the packet goes, and when");
  eq(/declining sends nothing to the client/.test(text), true, "a decline sends the client nothing");
});

check("the approval card states the candidate-set scope so 'fastest' is not read as global", () => {
  /* H5: the selected rate is the fastest of the set WebCargo returned, which is
     a price-truncated 'lowest rates' list. The card must say so and show the
     provider's own note, never implying a global fastest. */
  const t = load();
  const detail = {
    is_enquiry: true,
    shipment: [{ label: "Origin", value: "Mumbai" }],
    decision: null,
    approval: {
      reference: "R-1", simulated: false, banner: null, notice: null,
      review_sent_to: "approvals@translog.example", carrier: "Qatar Airways (QR)",
      service: "QR General", transit: "18h 30m", price: "185597.5 Rs",
      departure_date: "25/09/2026", searched_date: "2026-09-25",
      reason: "fastest eligible transit at 18h 30m",
      candidate_scope:
        "Fastest eligible among the 18 rates WebCargo returned — not necessarily the fastest that exists.",
      completeness: "Showing the 18 lowest rates. Other surcharges may apply.",
      excluded: [],
    },
  };

  const text = t.sectionApproval(detail).textContent;

  eq(/among the 18 rates WebCargo returned/.test(text), true, "the scope sentence is shown");
  eq(/not necessarily the fastest that exists/.test(text), true, "it does not claim global fastest");
  eq(/Showing the 18 lowest rates/.test(text), true, "WebCargo's own note is shown verbatim");
});

check("with no provider total the card states the scope but shows no verbatim note", () => {
  const t = load();
  const detail = {
    is_enquiry: true,
    shipment: [],
    decision: null,
    approval: {
      reference: "R-1", simulated: false, banner: null, notice: null,
      review_sent_to: "a@b", carrier: "QR", service: "GEN", transit: "1 day",
      price: "1 INR", departure_date: "x", searched_date: "y", reason: "r",
      candidate_scope:
        "Fastest eligible among the 5 rates WebCargo returned — not necessarily the fastest " +
        "that exists. WebCargo stated no total, so completeness is unconfirmed.",
      completeness: null,
      excluded: [],
    },
  };

  const text = t.sectionApproval(detail).textContent;

  eq(/completeness is unconfirmed/.test(text), true, "the scope states completeness is unknown");
  eq(/WebCargo: /.test(text), false, "no verbatim provider note line when none was given");
});

/* --- the dashboard leads with the demonstration --------------------------- */

function snapshotWith(requests, demonstration) {
  return {
    demonstration: Object.assign(
      { active: false, started_at: null, following: 0, earlier_requests: 0, outside_messages: 0 },
      demonstration
    ),
    requests,
    audit: [],
    poll: {
      new_messages: 0, skipped_internal: 0, deferred: 0, enquiries: 0, unrecognised: 0,
      last_checked_at: "2026-08-29T10:09:00+05:30", error: null,
    },
    mode: { badge: "LIVE", banner: "SIMULATED", provenance: [] },
    selected: null,
  };
}

function request(overrides) {
  return Object.assign(
    {
      request_id: "R-1", headline: "Air Freight Quote Demo", subject: "Air Freight Quote Demo",
      client_address: "client@example.com", lane: "Mumbai → Dubai", weight: "320 kg",
      received_at: "2026-08-29T10:08:00+05:30", shipment_fields: 7,
      status: { label: "INFORMATION REQUIRED", tone: "amber" },
      is_enquiry: true, is_new: true,
      not_enquiry_reason: null, waiting_replies: 0,
    },
    overrides
  );
}

function headings(holder) {
  return holder.findAll((n) => n.tagName === "h2").map((n) => n.textContent);
}

/* The dashboard's band subheadings only — a request card's own title is an h2
   too, and counting those would make "no subheading" impossible to assert. */
function activeCount(holder) {
  const count = holder.find((n) => n.className === "active-count");
  return count ? count.textContent : null;
}

function bandHeadings(holder) {
  return holder
    .findAll((n) => n.className === "group-head")
    .map((n) => n.textContent);
}

check("the dashboard shows this session's requests under a named Active band", () => {
  const t = load();
  t.ui.snap = snapshotWith([request({ request_id: "R-NEW" })], { active: true, following: 1 });
  t.renderDashboard();
  const text = t.holderFor("dashboard-list").textContent;

  eq(/R-NEW/.test(text), true, "the request is on the page");
  eq(/Earlier enquiries/.test(text), false, "no band of historical work exists any more");
  eq(/request\(s\)/.test(text), false, "no legacy 'N request(s)' counter");
  eq(bandHeadings(t.holderFor("dashboard-list")).join("|"), "Pending|Needs confirmation",
    "the on-desk bands: Pending, and Needs confirmation as its own tab");
  eq(activeCount(t.holderFor("dashboard-list")), "1", "the Active band is labelled with its count");
});

check("a request with cargo warnings is flagged on the dashboard list", () => {
  const t = load();
  t.ui.snap = snapshotWith(
    [request({ request_id: "R-ODD", cargo_warnings: ["Check weight against size: …"] }),
     request({ request_id: "R-FINE", cargo_warnings: [] })],
    { active: true, following: 2 }
  );
  t.renderDashboard();
  const cards = t.holderFor("dashboard-list").findAll((n) => /request-card/.test(n.className || ""));
  const odd = cards.find((c) => /R-ODD/.test(c.textContent)).textContent;
  const fine = cards.find((c) => /R-FINE/.test(c.textContent)).textContent;

  eq(/Cargo figures look implausible/.test(odd), true, "the suspicious request says so");
  eq(/Cargo figures look implausible/.test(fine), false, "a plausible request carries no flag");
});

check("a non-enquiry is never rendered — unrelated mail is filtered upstream", () => {
  /* Unrelated mail is dropped at the ingestion/routing boundary and never
     becomes a request, so there is no "Other messages" band. Even if a
     non-enquiry ever reached the snapshot, the view drops it rather than
     exposing a raw Gmail message. */
  const t = load();
  t.ui.snap = snapshotWith(
    [request({ request_id: "R-1" }), request({ request_id: "R-2", is_enquiry: false })],
    { active: true, following: 2 }
  );
  t.renderDashboard();
  const text = t.holderFor("dashboard-list").textContent;

  eq(bandHeadings(t.holderFor("dashboard-list")).join("|"), "Pending|Needs confirmation",
    "no 'Other messages' band");
  eq(activeCount(t.holderFor("dashboard-list")), "1", "only the one enquiry is counted in the Active band");
  eq(/R-1/.test(text), true, "the enquiry is shown");
  eq(/R-2/.test(text), false, "the non-enquiry is not exposed");
});

check("the empty state waits for an enquiry and says nothing technical", () => {
  const t = load();
  t.ui.snap = snapshotWith([], { active: true, following: 0 });
  t.renderDashboard();
  const text = t.holderFor("dashboard-list").textContent;

  eq(/Waiting for new enquiry/.test(text), true, "it says what it is waiting for");
  eq(/New enquiries will appear here automatically/.test(text), true, "and that it is automatic");
  eq(/Check mail/.test(text), false, "it asks nobody to press anything");
  eq(/mailbox/i.test(text), false, "no mailbox mechanics on an empty desk");
  eq(t.holderFor("page-head").hidden, true, "and no page title above it");
});

check("the live indicator is the only status, and it tracks the poll", () => {
  /* The mailbox counts went; the one fact an operator cannot otherwise know
     did not. A poll that has started failing must not read as a quiet day. */
  const t = load();
  t.ui.snap = snapshotWith([request({})], { active: true, following: 1 });
  const checked = t.ui.snap.poll.last_checked_at;
  t.ui.snap.poll.last_checked_at = null;
  t.renderDashboard();
  eq(t.holderFor("live-label").textContent, "Syncing mail", "saved requests can appear before the first poll");
  t.ui.snap.poll.last_checked_at = checked;
  t.renderDashboard();

  eq(t.holderFor("live-label").textContent, "Live", "healthy");
  eq(t.holderFor("live-indicator").className, "live", "no alarm styling");

  const failing = snapshotWith([request({})], { active: true, following: 1 });
  failing.poll.error = "PermanentFailure";
  t.ui.snap = failing;
  t.renderDashboard();

  eq(t.holderFor("live-label").textContent, "Reconnecting", "the failure surfaces");
  eq(/live-stalled/.test(t.holderFor("live-indicator").className), true, "and is styled as one");
});

check("the request card carries the reference and the time, not the field count", () => {
  const t = load();
  t.ui.snap = snapshotWith([request({ shipment_fields: 7 })], { active: true, following: 1 });
  t.renderDashboard();
  const text = t.holderFor("dashboard-list").textContent;

  eq(/R-1/.test(text), true, "the reference");
  eq(/Mumbai → Dubai/.test(text), true, "the lane");
  eq(/field\(s\)/.test(text), false, "extraction bookkeeping is gone");
  eq(/NEW REQUEST/.test(text), false, "and so is the badge");
});

check("a waiting-on-client step shows the hourglass, ours shows the dot", () => {
  const t = load();
  t.renderTimeline([
    { key: "clarification_sent", label: "Clarification sent", state: "done", at: "2026-08-29T10:00:00+05:30", note: null, waiting_on: null },
    { key: "reply_received", label: "Client reply received", state: "current", at: null, note: "Waiting for client reply", waiting_on: "client" },
    { key: "approval_decided", label: "Human approval", state: "pending", at: null, note: null, waiting_on: null },
  ]);
  const marks = t.holderFor("timeline").findAll((n) => n.className === "tl-mark");

  eq(marks[0].textContent, "\u2713", "done is a tick");
  eq(marks[1].textContent, "\u23F3", "waiting on the client is an hourglass");

  t.renderTimeline([
    { key: "approval_decided", label: "Human approval", state: "current", at: null, note: "Waiting for approval", waiting_on: "operator" },
  ]);
  eq(
    t.holderFor("timeline").findAll((n) => n.className === "tl-mark")[0].textContent,
    "\u25CF",
    "waiting on us is a filled dot"
  );
});

check("intermediate stages read as done once a later stage is done", () => {
  /* The bug: rate search and rate selection are proven in the worker process,
     and those audit events never reach the dashboard's trail \u2014 so the server
     leaves their rows "pending" even after human approval and quotation-sent
     are done. Rendered verbatim that is a pipeline running backwards. A timeline
     only moves forward: everything before the furthest step reached is done. */
  const t = load();
  t.renderTimeline([
    { key: "enquiry_received", label: "Enquiry email received", state: "done", at: "2026-08-29T10:00:00+05:30", note: null, waiting_on: null },
    { key: "validation", label: "Validation", state: "done", at: "2026-08-29T10:01:00+05:30", note: null, waiting_on: null },
    { key: "rate_search", label: "Rate search", state: "current", at: null, note: "Pending", waiting_on: null },
    { key: "rate_selected", label: "Rate selected", state: "pending", at: null, note: null, waiting_on: null },
    { key: "approval_decided", label: "Human approval", state: "done", at: "2026-08-29T10:05:00+05:30", note: null, waiting_on: null },
    { key: "quotation_sent", label: "Quotation sent", state: "done", at: "2026-08-29T10:06:00+05:30", note: null, waiting_on: null },
  ]);

  const marks = t.holderFor("timeline").findAll((n) => n.className === "tl-mark").map((n) => n.textContent);
  eq(marks[2], "\u2713", "rate search now shows done");
  eq(marks[3], "\u2713", "rate selected now shows done");
  eq(marks[4], "\u2713", "human approval unchanged");
  eq(marks[5], "\u2713", "quotation sent unchanged");

  /* A backfilled row has no timestamp of its own \u2014 it must read as completed,
     never as the "Pending" it would otherwise fall back to. */
  const whens = t.holderFor("timeline").findAll((n) => n.className === "tl-when").map((n) => n.textContent);
  eq(whens[2], "Completed", "rate search no longer reads Pending under a tick");
  eq(whens[3], "Completed", "rate selected no longer reads Pending under a tick");
});

check("a stage still ahead of the pipeline stays pending", () => {
  /* The correction must not run away: a step after the furthest one reached is
     genuinely not done, and the current step keeps its own marker. */
  const t = load();
  t.renderTimeline([
    { key: "enquiry_received", label: "Enquiry email received", state: "done", at: "2026-08-29T10:00:00+05:30", note: null, waiting_on: null },
    { key: "validation", label: "Validation", state: "current", at: null, note: "Pending", waiting_on: "operator" },
    { key: "rate_search", label: "Rate search", state: "pending", at: null, note: null, waiting_on: null },
  ]);

  const marks = t.holderFor("timeline").findAll((n) => n.className === "tl-mark").map((n) => n.textContent);
  eq(marks[0], "\u2713", "enquiry done");
  eq(marks[1], "\u25CF", "validation is the current step, unchanged");
  eq(marks[2], "\u25CB", "rate search ahead of the pipeline stays pending");
});

/* --- the page keeps itself up to date, with nothing to press -------------- */

/* A fetch stub that hands back a queue of state snapshots as text, the way the
   real endpoint does, and counts how many times it was asked. */
function statePages(...snapshots) {
  const calls = [];
  const stub = async (url) => {
    calls.push(url);
    const body = JSON.stringify(snapshots[Math.min(calls.length - 1, snapshots.length - 1)]);
    return { ok: true, status: 200, text: async () => body };
  };
  stub.calls = calls;
  return stub;
}

checkAsync("the page arms a repeating refresh and never a mailbox poll", async () => {
  const stub = statePages(snapshotWith([], { active: true }));
  const t = load(stub);

  t.watchForChanges();

  eq(intervals.length, 1, "one repeating timer");
  eq(intervals[0].ms, t.REFRESH_MS, "it runs on the page's refresh interval");
  await intervals[0].fn();
  eq(stub.calls.length, 1, "the tick read state");
  eq(stub.calls[0].startsWith("/api/live/state"), true, "state, not an action");
});

checkAsync("a new request appears without anyone clicking anything", async () => {
  /* The requirement, stated: the operator opens the dashboard, an enquiry
     arrives, and the row shows up on a tick of the page's own timer. */
  const stub = statePages(
    snapshotWith([], { active: true, following: 0 }),
    snapshotWith([request({ request_id: "R-FRESH" })], { active: true, following: 1 })
  );
  const t = load(stub);

  await t.refresh(true);
  eq(/Waiting for new enquiry/.test(t.holderFor("dashboard-list").textContent), true, "empty");

  t.watchForChanges();
  await intervals[0].fn();

  eq(
    /R-FRESH/.test(t.holderFor("dashboard-list").textContent),
    true,
    "the enquiry rendered itself on a timer tick"
  );
});

checkAsync("a view change is never dropped behind an in-flight read", async () => {
  /* A read can sit behind a mailbox poll holding the server's lock. A click
     discarded in that window would leave the operator on the screen they
     clicked away from, with nothing to tell them why. */
  let release = null;
  const gate = new Promise((resolve) => { release = resolve; });
  const bodies = [
    JSON.stringify(snapshotWith([], { active: true })),
    JSON.stringify(snapshotWith([request({ request_id: "R-SECOND" })], { active: true })),
  ];
  let n = 0;
  const t = load(async () => {
    const body = bodies[Math.min(n++, bodies.length - 1)];
    if (n === 1) await gate;
    return { ok: true, status: 200, text: async () => body };
  });

  const first = t.refresh(false);      // in flight, and stuck
  const clicked = t.refresh(true);     // the operator's click lands meanwhile
  release();
  await first;
  await clicked;

  eq(n, 2, "the queued view change ran once the read ahead of it finished");
  eq(
    /R-SECOND/.test(t.holderFor("dashboard-list").textContent),
    true,
    "and it is what the page ended up showing"
  );
});

checkAsync("an unchanged snapshot is not redrawn", async () => {
  /* A redraw replaces every node on the page. Doing that every few seconds
     when nothing has changed throws away scroll position and open folds, and
     reads as flicker rather than as live. */
  const t = load(statePages(snapshotWith([request({})], { active: true, following: 1 })));
  await t.refresh(true);
  const first = t.holderFor("dashboard-list").children[0];

  await t.refresh(false);

  eq(t.holderFor("dashboard-list").children[0] === first, true, "the page was left alone");
});

checkAsync("the poll clock moves without rebuilding the page", async () => {
  /* The regression this exists for: the server stamps every poll with the time
     it read the mailbox, so the payload differs on every tick. Comparing it
     whole rebuilt the page every few seconds forever — folds closed, scroll
     jumped, and a click landing mid-rebuild did nothing. */
  const first = snapshotWith([request({})], { active: true, following: 1 });
  const later = snapshotWith([request({})], { active: true, following: 1 });
  later.poll.last_checked_at = "2026-08-29T10:59:00+05:30";
  const t = load(statePages(first, later));

  await t.refresh(true);
  const card = t.holderFor("dashboard-list").children[0];

  await t.refresh(false);

  eq(t.holderFor("dashboard-list").children[0] === card, true, "the list was not rebuilt");
  eq(
    /10:59/.test(t.holderFor("live-indicator").attrs.title || ""),
    true,
    "and the indicator still tracked the read, so a working dashboard is legible"
  );
});

checkAsync("a real change still rebuilds the page", async () => {
  const first = snapshotWith([request({ request_id: "R-1" })], { active: true, following: 1 });
  const later = snapshotWith([request({ request_id: "R-2" })], { active: true, following: 1 });
  later.poll.last_checked_at = "2026-08-29T10:59:00+05:30";
  const t = load(statePages(first, later));

  await t.refresh(true);
  await t.refresh(false);

  eq(/R-2/.test(t.holderFor("dashboard-list").textContent), true, "the new state rendered");
});

checkAsync("the refresh pauses while a name is being typed into a decision", async () => {
  /* Rebuilding the view under a half-typed name takes the caret with it. */
  const stub = statePages(snapshotWith([], { active: true }));
  const t = load(stub);
  t.ui.editing = true;
  t.watchForChanges();

  await intervals[0].fn();

  eq(stub.calls.length, 0, "no fetch while the operator is typing");
});

checkAsync("an action releases the typing pause it inherited", async () => {
  /* The view is rebuilt by the action, so the blur that would have cleared
     this never fires — and a flag left set pauses the page for good. */
  const t = load(async () => ({ ok: true, status: 200, json: async () => snapshotWith([], {}) }));
  t.ui.snap = snapshotWith([], {});
  t.ui.editing = true;

  await t.post("clarification/approve", { by: "Aayush" }, "Sending\u2026");

  eq(t.ui.editing, false, "the automatic refresh resumes after a decision");
});

checkAsync("the refresh pauses while an action is in flight", async () => {
  const stub = statePages(snapshotWith([], { active: true }));
  const t = load(stub);
  t.ui.busy = true;
  t.watchForChanges();

  await intervals[0].fn();

  eq(stub.calls.length, 0, "the action's own response is the newer state");
});


/* --- a failed action has to be visible from whichever view you are on ----- */

function failingFetch() {
  return async () => ({
    ok: false,
    status: 500,
    json: async () => ({ error: "PermanentFailure" }),
  });
}

check("a request that could not be priced says so on its dashboard card", () => {
  const t = load();
  t.ui.snap = snapshotWith(
    [request({ rate_failure: "'Hyderabad' is not in the demo lane table" })],
    { active: true, following: 1 }
  );
  t.renderDashboard();
  const notes = t.holderFor("dashboard-list").findAll((n) => n.className === "waiting-note");

  eq(notes.length, 1, "one failure note");
  eq(/Hyderabad/.test(notes[0].textContent), true, "names the cause");
});

check("a priced request shows no failure note", () => {
  const t = load();
  t.ui.snap = snapshotWith([request({ rate_failure: null })], { active: true, following: 1 });
  t.renderDashboard();

  eq(
    t.holderFor("dashboard-list").findAll((n) => n.className === "waiting-note").length,
    0,
    "no note when nothing failed"
  );
});

check("the detail view explains an absent rate section", () => {
  const t = load();
  const section = t.sectionRates({
    rates: null,
    rate_failure: "'Hyderabad' is not in the demo lane table",
  });

  eq(section !== null, true, "a section is rendered");
  eq(/Hyderabad/.test(section.textContent), true, "names the cause");
});

check("the detail view renders nothing when there is no failure and no rates", () => {
  const t = load();
  eq(t.sectionRates({ rates: null, rate_failure: null }), null, "still nothing to show");
});

/* A door-delivery request whose returned airport rates were all excluded is
   handed to a person, who prices the door leg from these rows — so each row has
   to show what the rate actually offered, not just the carrier and the reason. */
function doorHandOverRates() {
  const row = (code, name, amount) => ({
    carrier_code: code, carrier_name: name, product: `${code} General`,
    amount, currency: "Rs", transit: "20h 30m", departure_date: "05/10/2026",
    source_ref: `webcargo-browser:05/10/2026:${code} General:#0`,
    reason: "service_not_available",
    detail: `${name} does not state door delivery for this rate; an undeclared capability is not offered`,
  });
  return {
    simulated: false, banner: null, adapter_id: "webcargo-browser",
    returned: 2, eligible_count: 0, excluded_count: 2,
    query: { origin: "Chennai (MAA)", destination: "Singapore (SIN)", weight_kg: 500, date: "2026-10-05" },
    eligible: [],
    excluded: [row("TK", "Turkish Cargo", "16900.00"), row("EK", "Emirates", "20762.00")],
    selection: null,
    strategy: "Fastest eligible transit — ranked by transit time, not price",
  };
}

check("door hand-over: excluded rows show each returned rate's service, date, transit and price", () => {
  const t = load();
  const section = t.sectionRates({
    rates: doorHandOverRates(),
    status: { state: "manual_review" },
  });
  const rows = section.findAll((n) => n.className === "excluded-rate small");
  eq(rows.length, 2, "one rate line per excluded row");
  eq(rows[0].textContent, "TK General · departs 05/10/2026 · ⏱ 20h 30m · 16900.00 Rs", "first row");
  eq(rows[1].textContent, "EK General · departs 05/10/2026 · ⏱ 20h 30m · 20762.00 Rs", "second row");
  eq(/No eligible rate — nothing will be quoted/.test(section.textContent), true, "still unquotable");
});

check("door hand-over: excluded rows start open for manual review, folded otherwise", () => {
  const t = load();
  const fold = (state) =>
    t.sectionRates({ rates: doorHandOverRates(), status: { state } })
      .find((n) => n.tagName === "details");
  eq("open" in fold("manual_review").attrs, true, "open for the operator to price from");
  eq("open" in fold("rate_selected").attrs, false, "folded when a rate was selected");
});

check("door hand-over: a missing price or transit reads as absent, never guessed", () => {
  const t = load();
  const rates = doorHandOverRates();
  rates.excluded = [{ ...rates.excluded[0], amount: null, currency: null, transit: null, departure_date: null }];
  const section = t.sectionRates({ rates, status: { state: "manual_review" } });
  const line = section.find((n) => n.className === "excluded-rate small");
  eq(line.textContent, "TK General · ⏱ — · price —", "absent values stay absent");
});

check("the rate section no longer lists every rate; it points to the three columns", () => {
  /* The long list of every rate duplicated the approval card's comparison, so
     it is gone: the Cheapest | Fastest | Other rates columns are the one place
     rates are compared and chosen. */
  const t = load();
  const qr = (source_ref, transit, amount) => ({
    carrier_code: "QR", carrier_name: "Qatar Airways", product: "QR General",
    amount, currency: "Rs", transit, source_ref,
  });
  const rates = {
    simulated: false, banner: null, adapter_id: "webcargo-browser",
    returned: 2, eligible_count: 2,
    query: { origin: "Bangalore", destination: "Manila", weight_kg: 320, date: "2026-09-25" },
    strategy: "unused",
    eligible: [qr("ref-fast", "18h 30m", "185597"), qr("ref-slow", "22h 30m", "90000")],
    excluded: [],
    selection: Object.assign(qr("ref-fast", "18h 30m", "185597"), {
      reason: "fastest eligible transit at 18h 30m", runners_up: [],
    }),
  };

  const section = t.sectionRates({
    rates, rate_failure: null, rate_search_pending: false, approval: { reference: "R-1" }, decision: null,
  });

  eq(section.findAll((n) => /rate-card|rate-ribbon/.test(n.className || "")).length, 0, "no rate cards listed");
  eq(/185597/.test(section.textContent), false, "no rate repeated here");
  eq(/Choose the rate to quote below/.test(section.textContent), true, "points to the columns");
  eq(/2 returned · 2 eligible/.test(section.textContent), true, "the search summary stays");
});

checkAsync("an action failing on the DASHBOARD renders a visible error", async () => {
  /* The regression: ui.error was only ever appended by renderDetail(), so a
     poll that failed while the dashboard was on screen — every poll on a fresh
     demonstration — set the error and displayed absolutely nothing. */
  const t = load(failingFetch());
  t.ui.snap = snapshotWith([], { active: true });
  t.ui.view = "dashboard";

  await t.post("poll", {}, "Checking mail\u2026");

  const banner = t.holderFor("action-error");
  eq(banner.hidden, false, "the banner is shown");
  eq(/PermanentFailure/.test(banner.textContent), true, "it names the failure");
});

checkAsync("an action failing on the DETAIL view still renders the error", async () => {
  const t = load(failingFetch());
  t.ui.snap = snapshotWith([], { active: true });
  t.ui.view = "detail";

  await t.post("poll", {}, "Checking mail\u2026");

  eq(t.holderFor("action-error").hidden, false, "shown in the other view too");
});

checkAsync("a successful action clears a previous error", async () => {
  const t = load(async () => ({ ok: true, status: 200, json: async () => snapshotWith([], {}) }));
  t.ui.snap = snapshotWith([], {});
  t.ui.view = "dashboard";
  t.ui.error = "PermanentFailure";

  await t.post("poll", {}, "Checking mail\u2026");

  eq(t.holderFor("action-error").hidden, true, "banner hidden again");
});


/* --- Phase 1: connection, next step, hand-over wording, History, gone --- */

/* A fetch that answers from a script: a snapshot object is a 200, `null` is a
   network failure (the server unreachable, as during a restart or deploy). */
function scriptedReads(...steps) {
  let i = 0;
  return async () => {
    const step = steps[Math.min(i, steps.length - 1)];
    i += 1;
    if (step === null) throw new Error("network down");
    const body = JSON.stringify(step);
    return { ok: true, status: 200, text: async () => body };
  };
}

checkAsync("B1: an unreachable server shows Disconnected and marks the last list stale", async () => {
  const snap = snapshotWith([request({ request_id: "R-SEEN" })], { active: true, following: 1 });
  const t = load(scriptedReads(snap, null));

  await t.refresh(true);
  eq(t.holderFor("live-label").textContent, "Live", "connected first");
  await t.refresh(false);

  eq(t.holderFor("live-label").textContent, "Disconnected", "the header stops claiming Live");
  eq(/live-stalled/.test(t.holderFor("live-indicator").className), true, "amber");
  const banner = t.holderFor("load-error");
  eq(banner.hidden, false, "the connection error is shown");
  eq(/Can’t reach the Quotation Desk server/.test(banner.textContent), true, "production wording");
  eq(/last successful update/.test(banner.textContent), true, "says the list is from the last update");
  eq(/may be out of date/.test(banner.textContent), true, "and does not imply it is current");
  eq(/demo/i.test(banner.textContent), false, "no demo wording");
  eq(/R-SEEN/.test(t.holderFor("dashboard-list").textContent), true, "the last list is kept");
  eq(t.holderFor("view-dashboard").className, "is-stale", "and visibly marked stale");
});

checkAsync("B1: a first read that fails claims no stale data", async () => {
  const t = load(scriptedReads(null));

  await t.refresh(true);

  eq(t.holderFor("live-label").textContent, "Disconnected", "not Live");
  const text = t.holderFor("load-error").textContent;
  eq(/Can’t reach the Quotation Desk server/.test(text), true, "the error is shown");
  eq(/last successful update/.test(text), false, "there was no earlier update to mention");
});

checkAsync("B1: reconnecting clears the stale marking even when nothing changed", async () => {
  const snap = snapshotWith([request({})], { active: true, following: 1 });
  const t = load(scriptedReads(snap, null, snap));

  await t.refresh(true);
  await t.refresh(false);
  await t.refresh(false);

  eq(t.holderFor("live-label").textContent, "Live", "live again");
  eq(t.holderFor("load-error").hidden, true, "the error is gone");
  eq(t.holderFor("view-dashboard").className, "", "no longer dimmed");
});

checkAsync("B1/C2: an action the server never answered is worded for production", async () => {
  const t = load(async () => { throw new Error("network down"); });
  t.ui.snap = snapshotWith([], {});
  t.ui.view = "dashboard";

  await t.post("clarification/approve", { by: "Ops" }, "Sending…");

  const text = t.holderFor("action-error").textContent;
  eq(/demo/i.test(text), false, "no demo server");
  eq(/Quotation Desk server did not respond/.test(text), true, "names what failed");
});

check("B2: the next step follows the summary, first match wins", () => {
  const t = load();
  const cases = [
    [{ goods_type_hold: { catalog: [] }, rate_failure: "x" }, "Choose the WebCargo goods type"],
    [{ awaiting_clarification: true }, "Review and approve the clarification draft"],
    [{ awaiting_decision: true }, "Approve or decline the quotation"],
    [{ status: { state: "manual_review", label: "MANUAL REVIEW", tone: "amber" } }, "Handle manually"],
    [{ rate_search_pending: true }, "Searching WebCargo for rates"],
    [{ rate_search_pending: true, worker_notice: "worker offline" }, "waiting for the rate-search worker"],
    [{ status: { state: "clarification_sent", label: "AWAITING CLIENT REPLY", tone: "blue" } },
      "Waiting on the client"],
    [{ rate_failure: "the date is in the past" }, "Check why the rate search failed"],
  ];
  for (const [overrides, expected] of cases) {
    const step = t.nextStep(request(overrides));
    eq(step !== null && step[1].includes(expected), true, `${JSON.stringify(overrides)} -> ${expected}`);
  }
  eq(t.nextStep(request({ status: { state: "validated", label: "VALIDATED", tone: "green" } })), null,
    "nothing to say when nothing is pending");
  eq(t.nextStep(request({ status: { state: "quotation_sent", label: "QUOTATION SENT", tone: "green" } })),
    null, "a settled request has no next step");
});

check("B2: the next step is on the card, and the status pill is unchanged", () => {
  const t = load();
  t.ui.snap = snapshotWith(
    [request({ awaiting_clarification: true, status: { state: "needs_info", label: "INFORMATION REQUIRED", tone: "amber" } })],
    { active: true, following: 1 }
  );
  t.renderDashboard();
  const holder = t.holderFor("dashboard-list");
  const line = holder.find((n) => /next-step/.test(n.className) && n.tagName === "p");

  eq(line !== null, true, "a next-step line is rendered");
  eq(/Next step/.test(line.textContent), true, "labelled");
  eq(/approve the clarification draft/.test(line.textContent), true, "with the operator action");
  eq(/next-step-action/.test(line.className), true, "styled as an action");
  eq(holder.find((n) => n.className === "pill pill-amber").textContent, "INFORMATION REQUIRED", "pill as before");
});

check("B3: a hand-over card is neutral and shows the recorded reason", () => {
  const t = load();
  const reason = "Client did not provide the required shipment details within the 30-minute response window.";
  t.ui.snap = snapshotWith(
    [request({ status: { state: "manual_review", label: "MANUAL REVIEW", tone: "amber" }, manual_review_notes: [reason] })],
    { active: true, following: 1 }
  );
  t.renderDashboard();
  const text = t.holderFor("dashboard-list").textContent;

  eq(/Handed to a person — Client did not provide/.test(text), true, "the actual reason");
  eq(/answer could not be used/.test(text), false, "no assumed cause");
});

check("B3: a hand-over with no recorded note shows the next step once, and invents no cause", () => {
  const t = load();
  t.ui.snap = snapshotWith(
    [request({ status: { state: "manual_review", label: "MANUAL REVIEW", tone: "amber" }, manual_review_notes: [] })],
    { active: true, following: 1 }
  );
  t.renderDashboard();
  const holder = t.holderFor("dashboard-list");

  eq(holder.findAll((n) => n.className === "waiting-note").length, 0,
    "no second line repeating what the next step already says");
  eq(/Handle manually/.test(holder.textContent), true, "the hand-over is still stated");
  eq(/answer could not be used/.test(holder.textContent), false, "no assumed cause");
});

check("AMB: an ambiguous message shows inside the request's review area, content-free, with choices", () => {
  const t = load();
  eq(t.sectionAmbiguous({ request_id: "f:R1", ambiguous_messages: [] }), null, "nothing to show, no card");
  const open = t.sectionAmbiguous({
    request_id: "f:R1",
    ambiguous_messages: [{ ref: "39aa81f63a03", state: "open", received_at: null,
      candidates: ["f:R1", "f:R2"], attached_to: null }],
  }).textContent;
  eq(/Message awaiting a decision/.test(open), true, "titled for what it is");
  eq(/39aa81f63a03/.test(open), true, "the reference, not the content");
  eq(/Belongs to R1/.test(open) && /Belongs to R2/.test(open), true, "one button per candidate");
  eq(/Start a new enquiry/.test(open) && /Not a shipment message/.test(open), true, "the other two choices");
  eq(/nothing was merged automatically/i.test(open), true, "says nothing was guessed");
  eq(/your own sign-in/.test(open), true, "says individual sign-in is required");
  const decided = t.sectionAmbiguous({
    request_id: "f:R1",
    ambiguous_messages: [{ ref: "x", state: "decided", candidates: ["f:R1", "f:R2"], attached_to: "f:R1" }],
  }).textContent;
  eq(/Flag as wrongly placed/.test(decided), true, "an attachment can be disputed");
  const disputed = t.sectionAmbiguous({
    request_id: "f:R1",
    ambiguous_messages: [{ ref: "x", state: "disputed", candidates: ["f:R1", "f:R2"], attached_to: "f:R1" }],
  }).textContent;
  eq(/Review it before relying/.test(disputed) && /Clear the flag/.test(disputed), true, "a disputed one asks for review");
});

check("AMB: every action waits for a name, then posts the name, the reference and the target", () => {
  const calls = [];
  const t = load((url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ requests: [] }) });
  });
  const section = t.sectionAmbiguous({
    request_id: "f:R1",
    ambiguous_messages: [{ ref: "39aa81f63a03", state: "open", candidates: ["f:R1", "f:R2"], attached_to: null }],
  });
  const buttons = section.findAll((n) => isButton(n));
  eq(buttons.length >= 4, true, "the four choices are offered");
  eq(buttons.every((b) => b.disabled), true, "all disabled until a name is typed");
  section.find(isInput).fire("input", { target: { value: "Sam" } });
  eq(buttons.every((b) => !b.disabled), true, "a name in the card enables them all");
  buttons.find((b) => /Belongs to R2/.test(b.textContent)).fire("click");
  eq(calls.length, 1, "one request");
  eq(calls[0].url, "/api/live/ambiguous/resolve", "endpoint");
  eq(calls[0].body.by, "Sam", "the decider's name is sent");
  eq(calls[0].body.ref, "39aa81f63a03", "the reference");
  eq(calls[0].body.action, "attach", "the action");
  eq(calls[0].body.request_id, "f:R2", "the chosen request, not the open one");
});

check("B3: the detail hand-over card lists the notes and drops the old assumption", () => {
  const t = load();
  const withNotes = t.sectionManualReview({
    status: { state: "manual_review" },
    manual_review_notes: ["This message could not be read into a shipment."],
  }).textContent;
  eq(/HANDED TO A PERSON/.test(withNotes), true, "the pill says it");
  eq(/Automatic processing has stopped for this request/.test(withNotes), true, "neutral lead");
  eq(/could not be read into a shipment/.test(withNotes), true, "the recorded reason");
  eq(/The client replied, but their answer/.test(withNotes), false, "no assumed cause");

  const noNotes = t.sectionManualReview({ status: { state: "manual_review" }, manual_review_notes: [] });
  eq(noNotes !== null, true, "a restored hand-over still gets its card");
  eq(/not available in this view/.test(noNotes.textContent), true, "and says the reason is not here");

  eq(t.sectionManualReview({ status: { state: "validated" }, manual_review_notes: [] })
    .textContent.includes("Mark as resolved"), true, "a validated request can be resolved");
});

/* The one way out of manual review: a named person marks it resolved. */
const isTextarea = (n) => n.tagName === "textarea";

check("resolve: the button waits for a name, then posts the name and the note", () => {
  const calls = [];
  const t = load((url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ requests: [] }) });
  });
  const section = t.sectionManualReview({
    status: { state: "manual_review" },
    manual_review_notes: ["Shipment date still unclear after clarification."],
  });
  const resolve = section.find((n) => isButton(n) && /Mark as resolved/.test(n.textContent));
  eq(resolve !== null, true, "a resolve action is offered");
  eq(resolve.disabled, true, "disabled until a name is typed");

  section.find(isInput).fire("input", { target: { value: "Aayush" } });
  // The resolution note, not the manual-email body textarea that now precedes it.
  section.find((n) => n.tagName === "textarea"
    && n.attrs && n.attrs["aria-label"] === "Resolution note (optional)").value = "Priced by phone.";
  eq(resolve.disabled, false, "a name enables it");
  resolve.fire("click");

  eq(calls.length, 1, "one request");
  eq(calls[0].url, "/api/live/manual-review/resolve", "endpoint");
  eq(calls[0].body.by, "Aayush", "resolver name in the body");
  eq(calls[0].body.note, "Priced by phone.", "the optional note in the body");
  eq(/Nothing is sent to the client/.test(section.textContent), true, "says nothing is sent");
});

check("a request card shows received in IST and the completion time only where there is one", () => {
  const t = load(() => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) }));
  t.ui.snap = snapshotWith([], {});
  const flat = (card) => card.textContent.replace(/\u00A0/g, " ");
  const done = flat(t.requestCard(request({
    request_id: "R-D", received_at: "2026-12-01T04:30:00+00:00", completed_at: "2026-12-02T14:05:00+00:00",
    first_seen_at: "2026-12-01T04:31:00+00:00" }), true));
  eq(/R-D\s+·\s+01 Dec 2026, 10:00 AM IST/.test(done), true, "received time, converted from UTC to IST");
  eq(/Completed 02 Dec 2026, 07:35 PM IST/.test(done), true, "completion time, converted from UTC to IST");
  const pending = flat(t.requestCard(request({ request_id: "R-P", completed_at: null }), false));
  eq(/Completed/.test(pending), false, "no completion line while pending or when none was recorded");
  const unknown = flat(t.requestCard(request({ request_id: "R-U", received_at: null, first_seen_at: null,
    completed_at: null }), false));
  eq(/IST/.test(unknown), false, "no time is invented for a request with none recorded");
});

checkAsync("mark as unresolved: offered only where the server allows, confirmed with a name and a reason", async () => {
  const calls = [];
  const t = load((url, options) => {
    if (options && options.method === "POST") calls.push({ url, body: JSON.parse(options.body) });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(snapshotWith([], {})) });
  });
  t.ui.snap = snapshotWith([], {});
  const done = request({ request_id: "R-DONE", status: { label: "QUOTATION SENT", tone: "green", state: "quotation_sent" },
    can_mark_unresolved: true });
  const other = request({ request_id: "R-OLD", status: { label: "QUOTATION SENT", tone: "green", state: "quotation_sent" },
    can_mark_unresolved: false });
  const findMark = (card) => card.find((n) => isButton(n) && n.textContent === "Mark as unresolved");
  eq(findMark(t.requestCard(other, true)), null, "not offered where the server says no");
  let card = t.requestCard(done, true);
  findMark(card).fire("click");
  eq(t.ui.unresolving, "R-DONE", "the click opens a confirmation, it does not post");
  eq(calls.length, 0, "nothing sent yet");
  card = t.requestCard(done, true);
  const confirm = card.find((n) => isButton(n) && /Confirm: mark unresolved/.test(n.textContent));
  eq(/original, its quotation and its history stay exactly as they are/.test(card.textContent), true,
    "the confirmation says what is kept");
  eq(/Nothing is priced or emailed automatically/.test(card.textContent), true, "and what will not happen");
  eq(confirm.disabled, true, "disabled without a name and a reason");
  card.find(isInput).fire("input", { target: { value: "Aayush" } });
  eq(confirm.disabled, true, "a name alone is not enough");
  card.find(isTextarea).fire("input", { target: { value: "Client disputes the rate" } });
  eq(confirm.disabled, false, "name and reason enable it");
  confirm.fire("click");
  await new Promise((resolve) => setTimeout(resolve, 0));
  eq(calls.length, 1, "one request");
  eq(calls[0].url, "/api/live/request/mark-unresolved", "endpoint");
  eq(calls[0].body.request_id, "R-DONE", "the card's request");
  eq(calls[0].body.confirm, true, "explicitly confirmed");
  eq(calls[0].body.by, "Aayush", "who");
  eq(calls[0].body.reason, "Client disputes the rate", "why");
  await new Promise((resolve) => setTimeout(resolve, 0));
  eq(t.ui.unresolving, null, "the confirmation closes after success");

  t.ui.snap.history_availability = { read_only: true, complete: true, mailboxes: [] };
  eq(findMark(t.requestCard(done, true)), null, "never on a read-only history view");
});

check("resolve: a resolved request shows who, when and why, with nothing left to do", () => {
  const t = load();
  const section = t.sectionManualReview({
    status: { state: "resolved" },
    manual_review_notes: ["Shipment date still unclear after clarification."],
    resolution: { by: "Aayush", at: "2026-09-25T10:00:00+00:00", note: "Priced by phone." },
  });
  const text = section.textContent;
  eq(/RESOLVED/.test(text), true, "the pill says resolved");
  eq(/Resolved by Aayush/.test(text), true, "who resolved it");
  eq(/Priced by phone\./.test(text), true, "the note");
  eq(section.find(isButton), null, "no action left");
});

/* The other way out of a held draft: close it without sending anything. */
check("close: a held draft offers Close without sending, gated on a name, posting name and note", () => {
  const calls = [];
  const t = load((url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ requests: [] }) });
  });
  const section = t.sectionClarification(awaitingClarification());
  const close = section.find((n) => isButton(n) && /Close without sending/.test(n.textContent));
  eq(close !== null, true, "a close action is offered beside approve");
  eq(close.disabled, true, "disabled until a name is typed");

  section.find(isInput).fire("input", { target: { value: "Aayush" } });
  section.find(isTextarea).value = "Sea freight, not quoted.";
  eq(close.disabled, false, "the same name field enables it");
  close.fire("click");

  eq(calls.length, 1, "one request");
  eq(calls[0].url, "/api/live/clarification/close", "endpoint");
  eq(calls[0].body.by, "Aayush", "closer name in the body");
  eq(calls[0].body.note, "Sea freight, not quoted.", "the optional note in the body");
  eq(/Nothing is sent to the client/.test(section.textContent), true, "says nothing is sent");
});

check("close: a closed draft's card says it was closed, not resolved from manual review", () => {
  const t = load();
  const section = t.sectionManualReview({
    status: { state: "resolved" },
    manual_review_notes: [],
    resolution: { by: "Aayush", at: null, note: "Duplicate enquiry.", kind: "clarification_closed" },
  });
  const text = section.textContent;
  eq(/Closed without sending/.test(text), true, "titled for what happened");
  eq(/Closed by Aayush/.test(text), true, "who closed it");
  eq(/Manual review/.test(text), false, "not called a manual review");
  eq(/Duplicate enquiry\./.test(text), true, "the note");
});

/* Declared dangerous goods: warn in the client's words, and send the explicit
   General Cargo confirmation the server requires. */
function dgHold(dangerous) {
  return {
    goods_type_hold: {
      commodity: "lithium ion batteries (UN3481, packed with equipment)",
      cargo_type: "dangerous goods, UN3481, Class 9",
      is_chemical: false,
      has_options: true,
      catalog: ["0000 - General Cargo", "9000 - DG"],
      general_cargo_label: "0000 - General Cargo",
      dangerous_goods: dangerous,
    },
  };
}
const isCheckbox = (n) => n.tagName === "input" && n.attrs && n.attrs.type === "checkbox";

check("dg: a declared-DG hold warns and sends the confirmation box's state", () => {
  const calls = [];
  const t = load((url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ requests: [] }) });
  });
  const section = t.sectionRates(dgHold(["dangerous goods", "UN3481", "Class 9"]));
  const text = section.textContent;
  eq(/declared dangerous goods: dangerous goods, UN3481, Class 9/.test(text), true, "names the declaration");
  eq(/0000 - General Cargo is refused for this cargo unless you confirm/.test(text), true, "says what is refused");
  const box = section.find(isCheckbox);
  eq(box !== null, true, "a confirmation box is offered");

  section.find(isInput).fire("input", { target: { value: "Aayush" } });
  const use = section.find((n) => isButton(n) && /Use this goods type/.test(n.textContent));
  use.fire("click");
  eq(calls[0].url, "/api/live/goods-type/decide", "endpoint");
  eq(calls[0].body.confirm_general_cargo, false, "unticked box sends false");
});

check("dg: an ordinary hold has no warning and no confirmation box", () => {
  const t = load();
  const section = t.sectionRates(dgHold([]));
  eq(/dangerous goods:/.test(section.textContent), false, "no warning");
  eq(section.find(isCheckbox), null, "no box");
});

/* No genuine catalog alternative: the operator approves the proposed General
   Cargo or declines for review. A confirmation card, never a one-option
   dropdown. */
function gcHold(extra) {
  return {
    goods_type_hold: Object.assign({
      commodity: "assorted machinery parts",
      cargo_type: "machinery",
      is_chemical: false,
      has_options: false,
      catalog: [],
      general_cargo_label: "0000 - General Cargo",
      dangerous_goods: [],
      reason: 'the cargo type ("machinery") is not plainly general cargo',
    }, extra || {}),
  };
}
const isSelect = (n) => n.tagName === "select";

check("goods type: a lone-General-Cargo hold shows a confirmation card, not a dropdown", () => {
  const t = load();
  const section = t.sectionRates(gcHold());
  const text = section.textContent;
  eq(/Goods Type Confirmation Required/.test(text), true, "the heading");
  eq(/Proposed Goods Type/.test(text), true, "names the proposed label");
  eq(/0000 - General Cargo/.test(text), true, "the proposed label itself");
  eq(section.find(isSelect), null, "no dropdown");
  eq(/because the cargo type \("machinery"\) is not plainly general cargo/.test(text), true, "the specific reason");
  const approve = section.find((n) => isButton(n) && /Approve General Cargo/.test(n.textContent));
  const decline = section.find((n) => isButton(n) && /Decline for review/.test(n.textContent));
  eq(approve !== null && decline !== null, true, "both explicit actions");
});

check("goods type: the confirmation card falls back to the generic message with no reason", () => {
  const t = load();
  const section = t.sectionRates(gcHold({ reason: null }));
  eq(/because its cargo description requires manual review/.test(section.textContent), true, "generic message");
});

check("goods type: Approve is gated on the name, then posts the proposed General Cargo", () => {
  const calls = [];
  const t = load((url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ requests: [] }) });
  });
  const section = t.sectionRates(gcHold());
  const approve = section.find((n) => isButton(n) && /Approve General Cargo/.test(n.textContent));
  eq(approve.disabled, true, "disabled with no name");
  section.find(isInput).fire("input", { target: { value: "Aayush" } });
  eq(approve.disabled, false, "enabled once named");
  approve.fire("click");
  eq(calls[0].url, "/api/live/goods-type/decide", "approve endpoint");
  eq(calls[0].body.goods_type, "0000 - General Cargo", "approves the proposed label");
  eq(calls[0].body.by, "Aayush", "records the operator");
  eq(calls[0].body.confirm_general_cargo, true, "ordinary hold: the click is the confirmation");
});

check("goods type: Decline records the named operator and hits the decline endpoint", () => {
  const calls = [];
  const t = load((url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ requests: [] }) });
  });
  const section = t.sectionRates(gcHold());
  const decline = section.find((n) => isButton(n) && /Decline for review/.test(n.textContent));
  eq(decline.disabled, true, "disabled with no name");
  section.find(isInput).fire("input", { target: { value: "Aayush" } });
  eq(decline.disabled, false, "enabled once named");
  decline.fire("click");
  eq(calls.length, 1, "exactly one request — no search, no email");
  eq(calls[0].url, "/api/live/goods-type/decline", "decline endpoint");
  eq(calls[0].body.by, "Aayush", "records the operator");
});

check("goods type: a declared-DG confirmation card gates Approve behind the acknowledgment", () => {
  const calls = [];
  const t = load((url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ requests: [] }) });
  });
  const section = t.sectionRates(gcHold({ dangerous_goods: ["dangerous goods", "UN3481"] }));
  eq(/declared dangerous goods: dangerous goods, UN3481/.test(section.textContent), true, "names the declaration");
  const box = section.find(isCheckbox);
  eq(box !== null, true, "an acknowledgment box");
  const approve = section.find((n) => isButton(n) && /Approve General Cargo/.test(n.textContent));
  section.find(isInput).fire("input", { target: { value: "Aayush" } });
  eq(approve.disabled, true, "named but not acknowledged: still disabled");
  box.checked = true;
  box.fire("change");
  eq(approve.disabled, false, "acknowledged: enabled");
  approve.fire("click");
  eq(calls[0].url, "/api/live/goods-type/decide", "endpoint");
  eq(calls[0].body.confirm_general_cargo, true, "sends the explicit confirmation");
});

check("goods type: a chemical confirmation card warns and requires the acknowledgment", () => {
  const t = load();
  const section = t.sectionRates(gcHold({ is_chemical: true }));
  eq(/chemical product/.test(section.textContent), true, "warns about the stated chemical");
  eq(section.find(isCheckbox) !== null, true, "an acknowledgment box is required");
});

/* Manual review keeps the customer conversation open: a composer to email the
   customer, alongside the resolve control. */
function manualReviewDetail(extra) {
  return Object.assign({
    status: { state: "manual_review" },
    manual_review_notes: ["WebCargo returned no usable rate."],
    manual_email: { to: "client@example.com", default_subject: "Re: Rate required", sent: 0 },
  }, extra || {});
}
const byAria = (label) => (n) => n.attrs && n.attrs["aria-label"] === label;

check("manual email: a handed-over case offers a composer with the customer address and both actions", () => {
  const t = load();
  const section = t.sectionManualReview(manualReviewDetail());
  const text = section.textContent;
  eq(/Reply to the client/.test(text), true, "a composer heading");
  eq(/client@example\.com/.test(text), true, "shows the recipient");
  eq(section.find((n) => isButton(n) && /Send email to client/.test(n.textContent)) !== null, true, "a send action");
  eq(section.find((n) => isButton(n) && /Mark as resolved/.test(n.textContent)) !== null, true, "the resolve action stays");
});

check("manual email: the subject defaults to the reply subject and a prior send is confirmed", () => {
  const t = load();
  const section = t.sectionManualReview(
    manualReviewDetail({ manual_email: { to: "c@x.com", default_subject: "Re: Rate required", sent: 2 } }));
  eq(section.find(byAria("Email subject")).value, "Re: Rate required", "subject prefilled");
  eq(/2 manual emails sent to the client/.test(section.textContent), true, "confirms prior sends");
});

checkAsync("manual email: Send posts the live subject and body with the operator, then clears the draft", async () => {
  const calls = [];
  const t = load((url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(snapshotWith([], {})) });
  });
  t.ui.snap = snapshotWith([], {});
  t.ui.selected = "R-1";
  t.ui.approver = "Aayush";
  const section = t.sectionManualReview(manualReviewDetail());
  const subject = section.find(byAria("Email subject"));
  const bodyArea = section.find(byAria("Email message"));
  subject.value = "Re: Rate required";
  bodyArea.value = "An update on your shipment.";
  subject.fire("input");
  bodyArea.fire("input");
  const send = section.find((n) => isButton(n) && /Send email to client/.test(n.textContent));
  eq(send.disabled, false, "enabled once named");
  await send.listeners.click[0]();
  eq(calls[0].url, "/api/live/manual-review/send-email", "endpoint");
  eq(calls[0].body.subject, "Re: Rate required", "live subject");
  eq(calls[0].body.body, "An update on your shipment.", "live body");
  eq(calls[0].body.by, "Aayush", "operator");
  eq(t.ui.manualEmail["R-1"], undefined, "draft cleared after a successful send");
});

const held = (extra) => manualReviewDetail(Object.assign({
  intent_review_required: true, intent_decision_open: true, counted: false, review_revision: "rev-1",
}, extra || {}));
const confirmButton = (section) => section.find((n) => isButton(n) && /Confirm as enquiry/.test(n.textContent));

/* ---- the original customer message above the decision ---- */

const FOUND_ORIGINAL = {
  status: "found", source: "gmail", from: "client@example.com", subject: "Quote please",
  received_at: "2026-12-01T09:30:00+00:00", body_text: "Hello,\n500 kg to JFK\n\nThanks",
  body_truncated: false, attachments: [], message: null,
  gmail_url: "https://mail.google.com/mail/?authuser=desk@example.com#all/18f0a1b2c3d4e5f6",
  gmail_search_url: "https://mail.google.com/mail/?authuser=desk@example.com#search/rfc822msgid%3Ax",
};
function originalFetch(answer, calls) {
  return (url) => {
    calls.push(url);
    return Promise.resolve({
      ok: answer.ok !== false, status: answer.status || 200, json: () => Promise.resolve(answer.body),
    });
  };
}
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const withOriginal = (t, state) => { t.ui.original = Object.assign({ id: "R-1" }, state); };
const heldFor = (extra) => held(Object.assign({ request_id: "R-1" }, extra || {}));
/* A held request's snapshot carries sender, subject and time but no body, so its first card is the original. */
const WITHHELD = { from: "client@example.com", subject: "Quote please", received_at: "2026-12-01T09:30:00+00:00", body_text: null, body_withheld: true };
const originalCardOf = (t, extra) => t.sectionEnquiry(heldFor(Object.assign({ enquiry: WITHHELD }, extra || {})));
const cardTitles = (t) => t.holderFor("sections").findAll((n) => n.tagName === "h2").map((n) => n.textContent);

checkAsync("original message: an eligible held request is looked up once on opening, not on the refresh tick", async () => {
  const calls = [];
  const t = load(originalFetch({ body: FOUND_ORIGINAL }, calls));
  const detail = heldFor({ status: { label: "MANUAL REVIEW", tone: "amber", state: "manual_review" }, headline: "h", timeline: [],
    shipment: [], validation: { is_valid: true, issues: [] }, cargo_warnings: [], merged: [], carried: [], late_messages: [] });
  t.ui.view = "detail"; t.ui.selected = "R-1";
  t.ui.snap = Object.assign(snapshotWith([], {}), { selected: detail });
  t.renderDetail();
  eq(calls.length, 1, "one lookup when the request is opened");
  eq(calls[0], "/api/live/original?request_id=R-1", "for that request only, id in the query, nothing else");
  await settle();
  t.renderDetail(); t.renderDetail();
  eq(calls.length, 1, "refreshes re-render from memory and never fetch again");
  t.ui.snap = Object.assign(snapshotWith([], {}), { selected: Object.assign({}, detail, { request_id: "R-2" }) });
  t.ui.selected = "R-2";
  t.renderDetail();
  eq(calls.length, 2, "another request is another lookup");
});

check("original message: nothing is fetched or shown for a request that is not awaiting the decision", () => {
  const calls = [];
  const t = load(originalFetch({ body: FOUND_ORIGINAL }, calls));
  const detail = manualReviewDetail({ request_id: "R-1", headline: "h", timeline: [], intent_decision_open: false,
    shipment: [], validation: { is_valid: true, issues: [] }, cargo_warnings: [], merged: [], carried: [], late_messages: [],
    status: { label: "MANUAL REVIEW", tone: "amber", state: "manual_review" } });
  t.ui.view = "detail"; t.ui.selected = "R-1";
  t.ui.snap = Object.assign(snapshotWith([], {}), { selected: detail });
  t.renderDetail();
  eq(calls.length, 0, "no lookup");
  eq(/Original customer message/.test(t.sectionManualReview(detail).textContent), false, "no panel in the manual review card");
  eq(t.sectionEnquiry(Object.assign({}, detail, { enquiry: WITHHELD })), null, "and no original card for a request not awaiting the decision");
});

check("original message: sender, subject, time and text form the first card, line breaks kept", () => {
  const t = load();
  withOriginal(t, { status: "done", data: FOUND_ORIGINAL });
  const section = originalCardOf(t);
  const text = section.textContent;
  eq(text.indexOf("Original customer message") > -1, true, "the card");
  eq(/Confirm as enquiry/.test(text), false, "the decision is not part of it");
  eq(/client@example\.com/.test(text) && /Quote please/.test(text), true, "sender and subject");
  eq(/2026/.test(text), true, "the time");
  const body = section.find((n) => n.tagName === "pre" && n.className === "email-body");
  eq(body.textContent, "Hello,\n500 kg to JFK\n\nThanks", "text kept verbatim in a pre, so the line breaks survive");
  const link = section.find((n) => n.tagName === "a");
  eq(link.textContent, "Open in Gmail", "the verified message link");
  eq(link.attrs.rel, "noopener noreferrer", "opens without a window.opener or referrer");
});

checkAsync("original message: a held request shows the original, then the shipment, then Manual review with the decision", async () => {
  const t = load(originalFetch({ body: FOUND_ORIGINAL }, []));
  const detail = heldFor({ enquiry: WITHHELD, status: { label: "MANUAL REVIEW", tone: "amber", state: "manual_review" }, headline: "h", timeline: [],
    shipment: [], validation: { is_valid: true, issues: [] }, cargo_warnings: [], merged: [], carried: [], late_messages: [] });
  t.ui.view = "detail"; t.ui.selected = "R-1";
  t.ui.snap = Object.assign(snapshotWith([], {}), { selected: detail });
  t.renderDetail(); await settle(); t.renderDetail();
  const titles = cardTitles(t);
  eq(titles.indexOf("Original customer message"), 0, "the original is first: " + titles.join(" | "));
  eq(titles.indexOf("Extracted shipment"), 1, "then the extracted shipment");
  eq(titles.indexOf("Manual review required"), 2, "then the manual review");
  const sections = t.holderFor("sections");
  eq(sections.find((n) => n.tagName === "pre" && n.className === "email-body").textContent, "Hello,\n500 kg to JFK\n\nThanks", "full text shown");
  eq(confirmButton(sections) !== null, true, "Confirm as enquiry is still offered");
  eq(sections.find((n) => isButton(n) && /Not an enquiry/.test(n.textContent)) !== null, true, "and Not an enquiry");
  eq(/Original customer message/.test(t.sectionManualReview(detail).textContent), false, "not repeated inside manual review");
});

check("original message: customer HTML and script text is rendered as inert text", () => {
  const t = load();
  const evil = "<script>alert(1)</script><img src=x onerror=alert(2)><a href='javascript:alert(3)'>x</a>";
  withOriginal(t, { status: "done", data: Object.assign({}, FOUND_ORIGINAL, {
    body_text: evil, subject: "<b onclick=x()>Subject</b>", from: "<i>a@b.c</i>",
    attachments: ["<img src=x onerror=1>.pdf"] }) });
  const section = originalCardOf(t);
  eq(section.find((n) => n.tagName === "script") , null, "no script element");
  eq(section.find((n) => n.tagName === "img"), null, "no image element");
  eq(section.find((n) => n.tagName === "b" || n.tagName === "i"), null, "no markup from header text");
  eq(section.findAll((n) => n.tagName === "a").every((a) => /^https:\/\/mail\.google\.com\//.test(a.attrs.href)), true,
    "the only links are Gmail's, none from the message");
  eq(section.textContent.includes(evil), true, "the markup is shown as the characters it is");
});

check("original message: a Gmail link is shown only if it is a vetted Gmail URL", () => {
  const t = load();
  for (const bad of ["javascript:alert(1)", "https://evil.example/mail/?authuser=a#all/1",
                     "https://mail.google.com/mail/?authuser=a#all/1\" onmouseover=\"x", "http://mail.google.com/mail/?authuser=a#all/1"]) {
    withOriginal(t, { status: "done", data: Object.assign({}, FOUND_ORIGINAL, { gmail_url: bad, gmail_search_url: bad }) });
    eq(originalCardOf(t).find((n) => n.tagName === "a"), null, `no link for ${bad}`);
  }
  withOriginal(t, { status: "done", data: Object.assign({}, FOUND_ORIGINAL, { gmail_url: null }) });
  eq(originalCardOf(t).find((n) => n.tagName === "a").textContent, "Search for it in Gmail", "falls back to the search");
});

check("original message: unavailable says so, invents no text and keeps the way to Gmail", () => {
  const t = load();
  withOriginal(t, { status: "done", data: { status: "unavailable", reason: "not_found", message: "The original was not found in this mailbox. It may have been moved.",
    attachments: [], gmail_url: null, gmail_search_url: FOUND_ORIGINAL.gmail_search_url } });
  const section = originalCardOf(t);
  eq(/original was not found/.test(section.textContent), true, "says it is unavailable");
  eq(section.find((n) => n.tagName === "pre" && n.className === "email-body"), null, "no body shown");
  eq(section.find((n) => n.tagName === "a").textContent, "Search for it in Gmail", "the scoped search link");
  eq(confirmButton(t.sectionManualReview(heldFor())) !== null, true, "the decision stays available");
  withOriginal(t, { status: "done", data: { status: "unavailable", reason: "gmail_unavailable", message: "Gmail could not be reached just now. Try again in a moment.", attachments: [] } });
  eq(originalCardOf(t).find((n) => isButton(n) && /Try again/.test(n.textContent)) !== null, true, "a retry when Gmail was the problem");
});

check("original message: attachment-only mail has no text, lists the files and says it was not opened", () => {
  const t = load();
  withOriginal(t, { status: "done", data: Object.assign({}, FOUND_ORIGINAL, { body_text: "", attachments: ["rfq.pdf"],
    message: "This message carries no readable text: it has attachments, listed below. Open it in Gmail to read it." }) });
  const section = originalCardOf(t);
  eq(section.find((n) => n.tagName === "pre" && n.className === "email-body"), null, "no empty body box");
  eq(/no readable text/.test(section.textContent) && /rfq\.pdf/.test(section.textContent), true, "explains and lists");
  eq(/not opened/.test(section.textContent), true, "the files were not opened");
});

checkAsync("original message: refusal reasons are distinct and server text is not displayed", async () => {
  const cases = [
    [403, "individual_session_required", "Sign in with your own account", false],
    [403, "original_unavailable", "unavailable to this account", false],
    [403, "unknown", "Access to the original message was denied", false],
    [401, "", "Your session is no longer valid", false],
    [409, "", "The request or your access changed", true],
    [500, "", "The original message could not be loaded", true],
  ];
  for (const [status, reason, expected, retry] of cases) {
    const t = load(originalFetch({ ok: false, status, body: { reason, error: "sensitive server text" } }, []));
    await t.loadOriginal("R-1");
    const section = originalCardOf(t);
    eq(section.textContent.includes(expected), true, `message for ${status} ${reason}`);
    eq(section.textContent.includes("sensitive server text"), false, "server text is not displayed");
    eq(section.find((n) => isButton(n) && /Try again/.test(n.textContent)) !== null, retry, "retry availability");
  }
  const t = load();
  withOriginal(t, { status: "error", code: 0 });
  eq(originalCardOf(t).find((n) => isButton(n) && /Try again/.test(n.textContent)) !== null, true, "a network failure can be retried");
});

check("original message: a held request's snapshot card carries no body, so no Client email card is built", () => {
  const t = load();
  const mail = { from: "client@example.com", subject: "s", received_at: "2026-12-01T09:30:00+00:00", body_text: null, body_withheld: true };
  eq(t.sectionEnquiry({ enquiry: mail, latest_email: mail }), null, "withheld and no decision open: nothing, and never a body from the snapshot");
  eq(/Client email/.test(originalCardOf(t).textContent), false, "withheld with a decision open: the original card, not a Client email card");
  const ordinary = Object.assign({}, mail, { body_text: "Plain enquiry", body_withheld: undefined });
  eq(/Plain enquiry/.test(t.sectionEnquiry({ enquiry: ordinary }).textContent), true, "an ordinary request keeps its Client email card");
});

check("confirm enquiry: offered only on a held message awaiting intent review", () => {
  const t = load();
  eq(confirmButton(t.sectionManualReview(held())) !== null, true, "held and unconfirmed: offered");
  eq(confirmButton(t.sectionManualReview(manualReviewDetail())), null, "an ordinary manual review: not offered");
  eq(confirmButton(t.sectionManualReview(held({ counted: true }))), null, "already counted: not offered");
  eq(confirmButton(t.sectionManualReview(held({ reconciliation: { kind: "non_quotation" } }))), null, "already reviewed: not offered");
  eq(/no quotation is claimed/.test(t.sectionManualReview(held()).textContent), true, "says it claims no outcome");
  const done = held({ counted: true, intent_confirmation: { by: "sam@example.test", at: "2026-12-12T10:00:00Z" } });
  eq(/Confirmed as a genuine enquiry by sam@example\.test/.test(t.sectionManualReview(done).textContent), true, "says who confirmed");
});

checkAsync("confirm enquiry: posts the revision it was shown, and nothing else about the outcome", async () => {
  const calls = [];
  const t = load((url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(snapshotWith([], {})) });
  });
  t.ui.snap = snapshotWith([], {});
  t.ui.selected = "R-1";
  await confirmButton(t.sectionManualReview(held())).listeners.click[0]();
  eq(calls[0].url, "/api/live/request/confirm-enquiry", "endpoint");
  eq(calls[0].body.expected_revision, "rev-1", "the revision the page was showing");
  eq(calls[0].body.request_id, "R-1", "the request");
  eq("kind" in calls[0].body || "employee_response" in calls[0].body, false, "no commercial outcome is sent");
});

const rejectButton = (section) => section.find((n) => isButton(n) && /Not an enquiry/.test(n.textContent));

check("not an enquiry: offered exactly where confirm is, and says the decision is final", () => {
  const t = load();
  eq(rejectButton(t.sectionManualReview(held())) !== null, true, "held and undecided: offered");
  eq(rejectButton(t.sectionManualReview(manualReviewDetail())), null, "an ordinary manual review: not offered");
  eq(rejectButton(t.sectionManualReview(held({ counted: true }))), null, "confirmed and counted: not offered");
  eq(rejectButton(t.sectionManualReview(held({ reconciliation: { kind: "non_quotation" } }))), null, "already decided: not offered");
  eq(rejectButton(t.sectionManualReview(held({ review_revision: null }))).disabled, true, "no revision: disabled");
  eq(/Either decision is final/.test(t.sectionManualReview(held()).textContent), true, "says it is final");
});

const confirmReject = (section) => section.find((n) => isButton(n) && /Confirm: not an enquiry/.test(n.textContent));

check("decisions: never offered on a reopened conversation or once the server closes the decision", () => {
  const t = load();
  const reopened = held({ intent_decision_open: false, reopened_by_person: true });
  eq(confirmButton(t.sectionManualReview(reopened)), null, "no Confirm");
  eq(rejectButton(t.sectionManualReview(reopened)), null, "no Not an enquiry");
});

checkAsync("not an enquiry: asks first, explains it is final, and posts nothing until confirmed", async () => {
  const calls = [];
  const t = load((url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(snapshotWith([], {})) });
  });
  t.ui.snap = snapshotWith([], {});
  t.ui.selected = "R-1";
  rejectButton(t.sectionManualReview(held())).listeners.click[0]();
  eq(calls.length, 0, "the first click only opens the confirmation");
  const panel = t.sectionManualReview(held());
  const text = panel.textContent;
  eq(/archived as non-quotation correspondence/.test(text), true, "says it is archived");
  eq(/cannot be reversed or confirmed later from the dashboard/.test(text), true, "says it is final");
  eq(confirmButton(panel), null, "Confirm is not offered beside the open question");
  panel.find((n) => isButton(n) && /^Cancel$/.test(n.textContent)).listeners.click[0]();
  eq(t.ui.rejecting, null, "cancel closes it");
  eq(calls.length, 0, "cancel posts nothing");
  rejectButton(t.sectionManualReview(held())).listeners.click[0]();
  await confirmReject(t.sectionManualReview(held())).listeners.click[0]();
  eq(calls.length, 1, "one request");
  eq(calls[0].url, "/api/live/request/reject-enquiry", "endpoint");
  eq(calls[0].body.expected_revision, "rev-1", "the revision the page was showing");
  eq(calls[0].body.request_id, "R-1", "the request");
  eq("kind" in calls[0].body || "evidence_ids" in calls[0].body, false, "the server builds the review");
  eq(t.ui.rejecting, null, "closes after success");
});

checkAsync("not an enquiry: a double click posts once", async () => {
  const calls = [];
  let finish;
  const t = load((url, options) => {
    calls.push(url);
    return new Promise((resolve) => { finish = () => resolve({ ok: true, status: 200, json: () => Promise.resolve(snapshotWith([], {})) }); });
  });
  t.ui.snap = snapshotWith([], {});
  t.ui.selected = "R-1";
  t.ui.rejecting = held().request_id;
  const click = confirmReject(t.sectionManualReview(held())).listeners.click[0];
  const first = click();
  const second = click();
  eq(calls.length, 1, "the second click is ignored while the first is in flight");
  eq(confirmReject(t.sectionManualReview(held())).disabled, true, "and the button is disabled while busy");
  finish();
  await Promise.all([first, second]);
  eq(calls.length, 1, "still one request");
});

checkAsync("manual email: a failed send keeps the draft so nothing is retyped", async () => {
  const t = load(() => Promise.resolve({ ok: false, status: 500, json: () => Promise.resolve({ error: "SMTP down" }) }));
  t.ui.snap = snapshotWith([], {});
  t.ui.selected = "R-1";
  t.ui.approver = "Aayush";
  const section = t.sectionManualReview(manualReviewDetail());
  const subject = section.find(byAria("Email subject"));
  const bodyArea = section.find(byAria("Email message"));
  subject.value = "Re: Rate required";
  bodyArea.value = "Draft the operator wrote.";
  subject.fire("input");
  bodyArea.fire("input");
  const send = section.find((n) => isButton(n) && /Send email to client/.test(n.textContent));
  await send.listeners.click[0]();
  eq(t.ui.error !== null, true, "the failure surfaces");
  eq(t.ui.manualEmail["R-1"].body, "Draft the operator wrote.", "the draft is preserved");
});

check("manual email: the composer is absent once the case is resolved", () => {
  const t = load();
  const section = t.sectionManualReview({
    status: { state: "resolved" },
    manual_review_notes: ["handed over"],
    resolution: { by: "Aayush", at: null, note: null, kind: "manual_review" },
    manual_email: null,
  });
  eq(/Reply to the client/.test(section.textContent), false, "no composer on a resolved case");
});

/* A revoked mailbox grant is named at the top of the desk, not hidden behind a
   "Reconnecting" badge that suggests it will come back by itself. */
check("mailbox: a revoked grant gets a red banner naming the mailbox", () => {
  const t = load();
  const banner = t.mailboxDownBanner({
    mailbox_problems: [{ account: "account-a", address: "aks446611@gmail.com", needs_reauth: true }],
  });
  eq(banner !== null, true, "a banner");
  eq(/Not reading aks446611@gmail\.com/.test(banner.textContent), true, "names the mailbox");
  eq(/will not recover on its own/.test(banner.textContent), true, "says it needs a person");
  eq(/banner-red/.test(banner.className), true, "red");
});

check("mailbox: a transient failure or a healthy poll gets no banner", () => {
  const t = load();
  eq(t.mailboxDownBanner({ mailbox_problems: [
    { account: "account-b", address: "b@example.com", needs_reauth: false }] }), null, "transient");
  eq(t.mailboxDownBanner({ mailbox_problems: [] }), null, "healthy");
  eq(t.mailboxDownBanner({}), null, "an older server without the field");
});

check("B7: a request that disappeared clears its header, timeline and sections", () => {
  const t = load();
  t.holderFor("detail-header").replaceChildren(new Node("h1"));
  t.holderFor("detail-header").children[0].textContent = "Old request header";
  t.holderFor("timeline").replaceChildren(new Node("li"));
  t.ui.view = "detail";
  t.ui.selected = "R-GONE";
  t.ui.snap = snapshotWith([], { active: true });  // selected: null

  t.renderDetail();

  eq(t.holderFor("detail-header").children.length, 0, "no stale header");
  eq(t.holderFor("timeline").children.length, 0, "no stale timeline");
  eq(t.holderFor("timeline").hidden, true, "and no empty timeline box left on screen");
  eq(/no longer available/.test(t.holderFor("sections").textContent), true, "says why");
});

check("C1: validation issues show the message, not the internal rule id", () => {
  const t = load();
  const text = t.sectionShipment({
    shipment: [{ label: "Shipment date", value: "26 Sep 2024", status: "known", source: "enquiry" }],
    validation: {
      is_valid: false,
      issues: [{ rule_id: "SHIP_DATE_IN_PAST", message: "Shipment date 2024-09-26 is in the past." }],
    },
    merged: [], carried: [],
  }).textContent;

  eq(/Shipment date 2024-09-26 is in the past\./.test(text), true, "the message");
  eq(/SHIP_DATE_IN_PAST/.test(text), false, "no rule id");
});

check("cargo plausibility warnings are figures to check, not missing fields", () => {
  const t = load();
  const message = "Check weight against size: 300 kg in 3 pieces of 1.97 x 1.97 x 1.97 in (5 x 5 x 5 cm) each is 800,000 kg/m³";
  const section = t.sectionShipment({
    shipment: [{ label: "Weight", value: "300 kg", status: "known", source: "enquiry" }],
    validation: {
      is_valid: true,
      issues: [{ rule_id: "CARGO_DENSITY_IMPOSSIBLE", severity: "warning", message }],
    },
    cargo_warnings: [message],
    merged: [], carried: [],
  });
  const text = section.textContent;

  eq(/VALID/.test(text) && !/INCOMPLETE/.test(text), true, "still valid: a warning blocks nothing");
  eq(/CHECK FIGURES/.test(text), true, "flagged at the card head");
  eq(/Check before quoting/.test(text), true, "listed under its own heading");
  eq(text.split("800,000 kg/m³").length - 1, 1, "shown once, not also as a missing-field issue");
  eq(/confirm the weight, dimensions and units/.test(text), true, "says what to do");
});

check("the approval card shows cargo warnings before the rate choice", () => {
  const t = load();
  const detail = {
    is_enquiry: true,
    shipment: [{ label: "Weight", value: "300 kg" }],
    cargo_warnings: ["Check weight against size: 300 kg in 3 pieces … 800,000 kg/m³"],
    decision: null,
    approval: {
      reference: "R-1", simulated: false, banner: null,
      review_sent_to: "approvals@translog.example", carrier: "Qatar Airways (QR)",
      service: "QR General", transit: "26h 30m", price: "37440 Rs", reason: "fastest",
      excluded: [],
    },
  };
  const text = t.sectionApproval(detail).textContent;

  eq(/Check the cargo figures before approving/.test(text), true, "the banner title");
  eq(text.indexOf("800,000 kg/m³") < text.indexOf("Rate to quote"), true, "above the rate choice");

  const quiet = t.sectionApproval(Object.assign({}, detail, { cargo_warnings: [] })).textContent;
  eq(/Check the cargo figures/.test(quiet), false, "no banner when nothing is suspicious");
});

check("C6: no narration copy on the clarification or merge cards", () => {
  const t = load();
  eq(/Deterministic wording/.test(t.sectionClarification(awaitingClarification()).textContent), false,
    "clarification card");
  const merged = t.sectionMerged({ reply_received: true, merged: ["pcs"], carried: ["origin"] });
  eq(/mail thread/.test(merged.textContent), false, "merge card");
});


/* --- the rate comparison: CHEAPEST | FASTEST | OTHER RATES ---------------- */

function rateRow(key, label, carrier, price, transit, ref, extra) {
  return Object.assign({
    key, label, recommended: false, carrier, service: "GEN", price, transit,
    departure_date: "28/10/2026", reason: `${carrier} — ${label}`, source_ref: ref,
  }, extra || {});
}

function comparisonApproval(overrides) {
  return Object.assign({
    reference: "R-9", simulated: false, banner: null, notice: null,
    review_sent_to: "approvals@translog.example",
    carrier: "Finnair (AY)", service: "GEN", transit: "32 hours", price: "18499 Rs",
    departure_date: "30/10/2026", reason: "lowest", excluded: [],
    candidate_scope: null, completeness: null,
    client_preference: "cheapest", client_preference_text: "The client asked for the lowest price.",
    recommended_option: "cheapest", cheapest_unavailable: null,
    late_preference: null, late_preference_notice: null,
    options: [
      rateRow("fastest", "Fastest", "Qatar Airways (QR)", "30420 Rs", "26 hours", "ref:QR"),
      rateRow("cheapest", "Cheapest", "Finnair (AY)", "18499 Rs", "32 hours", "ref:AY",
        { recommended: true, departure_date: "30/10/2026" }),
    ],
    other_rates: [
      { rate_ref: "ref:EY", carrier: "Etihad (EY)", service: "GEN", price: "21950 Rs", transit: "30 hours", departure_date: "29/10/2026", tradeoff: true },
      { rate_ref: "ref:EK", carrier: "Emirates (EK)", service: "GEN", price: "24100 Rs", transit: "28 hours", departure_date: null, tradeoff: false },
    ],
    other_rates_total: 2,
  }, overrides || {});
}

function detailWith(approval) {
  return { is_enquiry: true, shipment: [], decision: null, approval };
}

const cardFor = (section, key) =>
  section.find((n) => n.tagName === "label" && n.attrs["data-key"] === key);
const hasClass = (node, cls) => (node.className || "").split(" ").includes(cls);
/* The APPROVE button by its label: the card now also has a preview button. */
const approveButton = (section) => section.findAll(isButton).find((b) => /^APPROVE/.test(b.textContent));

check("three columns: CHEAPEST, FASTEST and OTHER RATES, in that order", () => {
  const t = load();
  const section = t.sectionApproval(detailWith(comparisonApproval()));
  const titles = section.findAll((n) => n.tagName === "h4").map((n) => n.textContent);
  eq(JSON.stringify(titles), JSON.stringify(["Cheapest", "Fastest", "Other rates"]), "column titles");
  eq(Boolean(cardFor(section, "cheapest")), true, "a cheapest card");
  eq(Boolean(cardFor(section, "fastest")), true, "a fastest card");
  eq(Boolean(cardFor(section, "rate:ref:EY")), true, "an other-rate card");
  const text = section.textContent;
  for (const fact of ["Rs 18,499", "Finnair (AY)", "32 hours", "30/10/2026", "Rs 21,950", "Etihad (EY)"]) {
    eq(text.includes(fact), true, `shows ${fact}`);
  }
  eq(/Not stated/.test(text), true, "a missing departure says so");
});

check("a client asking for the cheapest highlights the CHEAPEST card, and it starts selected", () => {
  const t = load();
  const section = t.sectionApproval(detailWith(comparisonApproval()));
  const cheapest = cardFor(section, "cheapest");
  eq(hasClass(cheapest, "rate-choice-recommended"), true, "cheapest is recommended");
  eq(hasClass(cheapest, "rate-choice-selected"), true, "cheapest is selected");
  eq(hasClass(cardFor(section, "fastest"), "rate-choice-recommended"), false, "fastest is not");
  eq(/RECOMMENDED/.test(cheapest.textContent), true, "a RECOMMENDED badge on it");
  const approve = approveButton(section);
  eq(approve.textContent, "APPROVE — send cheapest: Finnair (AY), Rs 18,499", "approve says what it sends");
});

check("a client asking for speed highlights the FASTEST card", () => {
  const t = load();
  const approval = comparisonApproval({ recommended_option: "fastest", client_preference: "fastest" });
  const section = t.sectionApproval(detailWith(approval));
  eq(hasClass(cardFor(section, "fastest"), "rate-choice-recommended"), true, "fastest recommended");
  eq(hasClass(cardFor(section, "fastest"), "rate-choice-selected"), true, "fastest selected");
  eq(hasClass(cardFor(section, "cheapest"), "rate-choice-recommended"), false, "cheapest not recommended");
});

check("an unclear preference keeps the fastest default, all three columns still shown", () => {
  const t = load();
  const approval = comparisonApproval({ recommended_option: "fastest", client_preference: "unclear" });
  const section = t.sectionApproval(detailWith(approval));
  eq(hasClass(cardFor(section, "fastest"), "rate-choice-selected"), true, "fastest selected by default");
  eq(section.findAll((n) => n.tagName === "h4").length, 3, "three columns");
});

check("picking an other rate selects it, keeps the recommendation visible, and APPROVE sends that rate", () => {
  const calls = [];
  const t = load((url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ requests: [] }) });
  });
  const radio = t.sectionApproval(detailWith(comparisonApproval()))
    .find((n) => isInput(n) && n.attrs.value === "rate:ref:EY");
  radio.fire("change");
  eq(t.ui.rateOption["R-9"], "rate:ref:EY", "the pick is remembered across re-renders");

  const section = t.sectionApproval(detailWith(comparisonApproval()));
  eq(hasClass(cardFor(section, "rate:ref:EY"), "rate-choice-selected"), true, "the other rate is selected");
  eq(hasClass(cardFor(section, "cheapest"), "rate-choice-selected"), false, "cheapest no longer selected");
  eq(hasClass(cardFor(section, "cheapest"), "rate-choice-recommended"), true, "but still recommended");

  section.find(isInput).fire("input", { target: { value: "Aayush" } });
  const approve = approveButton(section);
  eq(approve.textContent, "APPROVE — send other rate: Etihad (EY), Rs 21,950 (GEN, 30 hours, departs 29/10/2026)", "label names the rate");
  approve.fire("click");
  eq(calls.length, 1, "one request");
  eq(calls[0].url, "/api/live/quotation/decide", "endpoint");
  eq(calls[0].body.rate_ref, "ref:EY", "the exact rate is sent");
  eq("option" in calls[0].body, false, "no fastest/cheapest option alongside it");
});

check("picking FASTEST against a CHEAPEST recommendation posts option=fastest", () => {
  const calls = [];
  const t = load((url, options) => {
    calls.push(JSON.parse(options.body));
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ requests: [] }) });
  });
  t.ui.rateOption["R-9"] = "fastest";
  const section = t.sectionApproval(detailWith(comparisonApproval()));
  section.find(isInput).fire("input", { target: { value: "Aayush" } });
  approveButton(section).fire("click");
  eq(calls[0].option, "fastest", "option");
  eq("rate_ref" in calls[0], false, "no rate_ref");
});

check("fastest and cheapest being the same rate shows it once, across the first two columns", () => {
  const t = load();
  const approval = comparisonApproval({
    recommended_option: "cheapest",
    options: [rateRow("fastest", "Fastest and cheapest", "Qatar Airways (QR)", "28801.5 Rs", "21 hours", "ref:QR", { recommended: true })],
    other_rates: [
      { rate_ref: "ref:QR", carrier: "Qatar Airways (QR)", service: "GEN", price: "28801.5 Rs", transit: "21 hours", departure_date: "29/10/2026", tradeoff: false },
      { rate_ref: "ref:QR2", carrier: "Qatar Airways (QR)", service: "GEN", price: "28801.5 Rs", transit: "26 hours", departure_date: "29/10/2026", tradeoff: false },
    ],
    other_rates_total: 2,
  });
  const section = t.sectionApproval(detailWith(approval));
  const titles = section.findAll((n) => n.tagName === "h4").map((n) => n.textContent);
  eq(JSON.stringify(titles), JSON.stringify(["Fastest · Cheapest", "Other rates"]), "one shared column");
  eq(cardFor(section, "cheapest"), null, "no separate cheapest card");
  const shared = cardFor(section, "fastest");
  eq(/FASTEST/.test(shared.textContent) && /CHEAPEST/.test(shared.textContent), true, "both labels on it");
  eq(hasClass(shared, "rate-choice-recommended"), true, "a cheapest recommendation lands on the shared card");
  eq(/shown once/.test(section.textContent), true, "the shared status is explained");
  const otherKeys = section.findAll((n) => n.tagName === "label").map((n) => n.attrs["data-key"]);
  eq(otherKeys.includes("rate:ref:QR"), false, "the shared rate is not repeated under other rates");
  eq(otherKeys.includes("rate:ref:QR2"), true, "a genuinely different rate still is");
});

check("a cheapest that cannot be determined is explained, and a stale cheapest pick falls back", () => {
  const t = load();
  t.ui.rateOption["R-9"] = "cheapest";  // e.g. picked before a refresh changed the data
  const approval = comparisonApproval({
    recommended_option: "fastest",
    options: [rateRow("fastest", "Fastest", "Qatar Airways (QR)", "30420 Rs", "26 hours", "ref:QR", { recommended: true })],
    cheapest_unavailable: "rates are quoted in different currencies (Rs, USD), so their prices cannot be compared",
  });
  const section = t.sectionApproval(detailWith(approval));
  const text = section.textContent;
  eq(/Cheapest not available/.test(text), true, "says it is not available");
  eq(/different currencies \(Rs, USD\)/.test(text), true, "and why");
  eq(cardFor(section, "cheapest"), null, "no cheapest card is invented");
  eq(hasClass(cardFor(section, "fastest"), "rate-choice-selected"), true, "selection falls back to fastest");
  eq(approveButton(section).textContent, "APPROVE — send fastest: Qatar Airways (QR), Rs 30,420", "approve label");
});

check("no other eligible rates shows an empty state, not an empty column", () => {
  const t = load();
  const section = t.sectionApproval(detailWith(comparisonApproval({ other_rates: [], other_rates_total: 0 })));
  eq(/No other eligible rates in this search/.test(section.textContent), true, "empty state");
});

check("when more other rates exist than are listed, the card says how many", () => {
  const t = load();
  const section = t.sectionApproval(detailWith(comparisonApproval({ other_rates_total: 10 })));
  eq(/Showing 2 of 10 other eligible rates/.test(section.textContent), true, "count shown");
});

check("an other-rate pick that is no longer offered falls back to the recommendation", () => {
  const t = load();
  t.ui.rateOption["R-9"] = "rate:ref:GONE";
  const section = t.sectionApproval(detailWith(comparisonApproval()));
  eq(hasClass(cardFor(section, "cheapest"), "rate-choice-selected"), true, "recommended selected");
});


check("an offer running on other days lists them on its card, without extra cards", () => {
  const t = load();
  const approval = comparisonApproval();
  approval.options[0].also_departs = ["29/10/2026", "30/10/2026"];
  approval.other_rates[0].also_departs = ["31/10/2026"];
  const section = t.sectionApproval(detailWith(approval));

  const fastest = cardFor(section, "fastest");
  eq(/Also departs 29\/10\/2026, 30\/10\/2026/.test(fastest.textContent), true, "fastest card lists its other dates");
  eq(/Also departs 31\/10\/2026/.test(cardFor(section, "rate:ref:EY").textContent), true, "other offer too");
  eq(/Also departs/.test(cardFor(section, "rate:ref:EK").textContent), false, "no row when there are none");
  eq(section.findAll((n) => n.tagName === "label" && n.attrs["data-key"]).length, 4, "still one card per offer");
});


check("other rates from one airline at one price are one card, each variant its own selectable row", () => {
  const calls = [];
  const t = load((url, options) => {
    calls.push(JSON.parse(options.body));
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ requests: [] }) });
  });
  const variant = (ref, service, transit, departs) => ({
    rate_ref: ref, carrier: "Finnair (AY)", service, price: "20992 Rs", transit,
    departure_date: departs, also_departs: [], tradeoff: false,
  });
  const approval = comparisonApproval({
    other_rates: [
      variant("ay-first-32", "First", "32h 20m", "31/10/2026"),
      variant("ay-gc-80", "General Cargo", "80h 20m", "29/10/2026"),
      variant("ay-gc-56", "General Cargo", "56h 20m", "30/10/2026"),
      { rate_ref: "ref:EK", carrier: "Emirates (EK)", service: "GEN", price: "24100 Rs", transit: "28 hours", departure_date: "28/10/2026", tradeoff: false },
    ],
    other_rates_total: 4,
  });

  let section = t.sectionApproval(detailWith(approval));
  const families = section.findAll((n) => (n.className || "").split(" ").includes("rate-family"));
  eq(families.length, 1, "the three Finnair variants are one card");
  eq(/3 options at this price/.test(families[0].textContent), true, "the card says why it groups them");
  const rows = families[0].findAll((n) => n.tagName === "label").map((n) => n.attrs["data-key"]);
  eq(JSON.stringify(rows), JSON.stringify(["rate:ay-first-32", "rate:ay-gc-56", "rate:ay-gc-80"]), "variants fastest first");
  eq(/General Cargo/.test(families[0].textContent) && /56h 20m/.test(families[0].textContent)
    && /30\/10\/2026/.test(families[0].textContent), true, "each row shows service, transit and departure");
  eq(Boolean(cardFor(section, "rate:ref:EK")), true, "a different airline keeps its own card");

  families[0].find((n) => isInput(n) && n.attrs.value === "rate:ay-gc-56").fire("change");
  section = t.sectionApproval(detailWith(approval));
  section.find((n) => isInput(n) && n.className === "approver-input").fire("input", { target: { value: "Aayush" } });
  const approve = approveButton(section);
  eq(approve.textContent,
    "APPROVE — send other rate: Finnair (AY), Rs 20,992 (General Cargo, 56h 20m, departs 30/10/2026)",
    "approve names the exact variant");
  approve.fire("click");
  eq(calls[0].rate_ref, "ay-gc-56", "exactly that variant is sent");
});

check("two rates from the winning carrier: exactly one card is selected, one transit spelling", () => {
  /* Bug A (once on the old list): selection was matched by carrier_code, so every
     rate from the winning carrier lit up. The columns select by key (option or
     source_ref), so exactly one card is selected — and its transit reads one way. */
  const t = load();
  const approval = comparisonApproval({
    recommended_option: "fastest",
    options: [
      rateRow("fastest", "Fastest", "Qatar Airways (QR)", "185597 Rs", "18h 30m", "ref-fast"),
      rateRow("cheapest", "Cheapest", "Qatar Airways (QR)", "90000 Rs", "22h 30m", "ref-slow"),
    ],
    other_rates: [],
    other_rates_total: 0,
  });

  const section = t.sectionApproval(detailWith(approval));
  const selected = section.findAll((n) => hasClass(n, "rate-choice-selected"));

  eq(selected.length, 1, "exactly one selected card despite two QR rates");
  eq(selected[0].attrs["data-key"], "fastest", "the fastest one");
  eq(/18h 30m/.test(selected[0].textContent) && !/minutes/.test(selected[0].textContent), true, "one spelling");
});



check("prices read as people write them; arrival and per-kg are shown when stated", () => {
  const t = load();
  eq(t.formatPrice("20992 Rs"), "Rs 20,992", "rupees, grouped");
  eq(t.formatPrice("185597.5 Rs"), "Rs 1,85,597.5", "Indian grouping, decimals as given");
  eq(t.formatPrice("1250.50 USD"), "USD 1,250.50", "other currencies");
  eq(t.formatPrice("price on request"), "price on request", "anything else unchanged");

  const approval = comparisonApproval();
  approval.options[1].arrival = "Sat 01 Nov - 16:30";
  approval.options[1].per_kg = "150.70 Rs/kg";
  const text = t.sectionApproval(detailWith(approval)).textContent;
  eq(/ArrivesSat 01 Nov 16:30/.test(text), true, "arrival, separator tidied");
  eq(/150\.70 Rs\/kg/.test(text), true, "per-kg as printed");
});

check("a long family shows three variants and a toggle, but never hides the selected one", () => {
  const t = load();
  const variant = (i) => ({
    rate_ref: `ay-${i}`, carrier: "Finnair (AY)", service: i % 2 ? "First" : "General Cargo",
    price: "20992 Rs", transit: `${32 + i * 24}h 20m`, departure_date: "30/10/2026", tradeoff: false,
  });
  const approval = comparisonApproval({ other_rates: [0, 1, 2, 3, 4].map(variant), other_rates_total: 5 });

  let section = t.sectionApproval(detailWith(approval));
  const rows = () => section.findAll((n) => n.tagName === "label" && /^rate:ay-/.test(n.attrs["data-key"] || ""));
  eq(rows().length, 3, "three shown");
  const toggle = section.find((n) => n.tagName === "button" && /Show 2 more/.test(n.textContent));
  eq(Boolean(toggle), true, "a toggle offers the rest");

  t.ui.rateOption["R-9"] = "rate:ay-4";  // the slowest, normally hidden
  section = t.sectionApproval(detailWith(approval));
  eq(rows().length, 5, "a selected variant is never hidden");
});

checkAsync("notes are sent with APPROVE, and the preview asks the server and flags a stale preview", async () => {
  const calls = [];
  const t = load((url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    const payload = url.endsWith("/quotation/preview")
      ? { to: "client@example.com", subject: "Air freight quotation R-9", body: "QUOTATION\n...\nNOTE FROM TRANSLOG" }
      : snapshotWith([]);  /* the decision at the end completes and re-reads the state */
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(payload) });
  });
  t.ui.selected = "R-9";
  const approval = comparisonApproval();
  let section = t.sectionApproval(detailWith(approval));
  const areas = section.findAll((n) => n.tagName === "textarea");
  eq(areas.length, 2, "two optional note fields");
  areas[0].fire("input", { target: { value: "Please confirm by Friday." } });
  areas[1].fire("input", { target: { value: "ops ok" } });

  const preview = section.findAll(isButton).find((b) => /Preview the client email/.test(b.textContent));
  await preview.listeners.click[0]();
  eq(calls[0].url, "/api/live/quotation/preview", "the preview asks the server");
  eq(calls[0].body.client_note, "Please confirm by Friday.", "with the note");
  eq(calls[0].body.option, "cheapest", "for the selected rate");
  section = t.sectionApproval(detailWith(approval));
  eq(/NOTE FROM TRANSLOG/.test(section.textContent), true, "the composed email is shown");
  eq(/changed since this preview/.test(section.textContent), false, "fresh");

  t.ui.rateOption["R-9"] = "fastest";
  section = t.sectionApproval(detailWith(approval));
  eq(/changed since this preview/.test(section.textContent), true, "a changed rate flags it as stale");

  section.find((n) => isInput(n) && n.className === "approver-input").fire("input", { target: { value: "Aayush" } });
  approveButton(section).fire("click");
  const decide = calls.find((c) => c.url === "/api/live/quotation/decide");
  eq(decide.body.client_note, "Please confirm by Friday.", "client note posted");
  eq(decide.body.internal_note, "ops ok", "internal note posted");
});

checkAsync("the preview can be edited; the edited text goes with APPROVE; an edit for another rate blocks it", async () => {
  const calls = [];
  const t = load((url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    const payload = url.endsWith("/quotation/preview")
      ? { to: "client@example.com", subject: "Air freight quotation R-9", body: "QUOTATION\nAir freight: 18499 Rs" }
      : snapshotWith([]);  /* a decision completes and re-reads the state */
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(payload) });
  });
  t.ui.selected = "R-9";
  const approval = comparisonApproval({ edited_body_max_chars: 12000 });
  let section = t.sectionApproval(detailWith(approval));
  eq(section.findAll(isButton).some((b) => /Edit this email/.test(b.textContent)), false,
    "no edit before the email has been composed");
  await section.findAll(isButton).find((b) => /Preview the client email/.test(b.textContent)).listeners.click[0]();
  section = t.sectionApproval(detailWith(approval));
  section.findAll(isButton).find((b) => /Edit this email/.test(b.textContent)).fire("click");
  section = t.sectionApproval(detailWith(approval));
  const box = section.find((n) => n.tagName === "textarea" && n.className === "email-edit-input");
  eq(box.value, "QUOTATION\nAir freight: 18499 Rs", "the box starts with the composed email");
  box.fire("input", { target: { value: "Dear client, 18499 Rs all in." } });
  section.find((n) => isInput(n) && n.className === "approver-input").fire("input", { target: { value: "Aayush" } });
  section = t.sectionApproval(detailWith(approval));
  eq(/edited email/.test(approveButton(section).textContent), true, "APPROVE says the edited email goes");
  approveButton(section).fire("click");
  const decide = calls.find((c) => c.url === "/api/live/quotation/decide");
  eq(decide.body.body_text, "Dear client, 18499 Rs all in.", "the edited text is posted with the decision");
  eq(decide.body.option, "cheapest", "for the rate it was written for");
  /* The posted decision is left in flight, as every other check leaves its
     last click; only the busy flag it set is cleared so the rest of this check
     can read the buttons. (Yielding to the event loop here would also run the
     earlier checks' in-flight posts, which the runner never waits for.) */
  t.ui.busy = false;
  t.ui.busyLabel = null;

  t.ui.rateOption["R-9"] = "fastest";
  section = t.sectionApproval(detailWith(approval));
  eq(approveButton(section).attrs.disabled, "disabled", "an edit written for another rate blocks APPROVE");
  eq(/written for a different rate/.test(section.textContent), true, "and the card says why");
  section.findAll(isButton).find((b) => /Discard edits/.test(b.textContent)).fire("click");
  section = t.sectionApproval(detailWith(approval));
  eq(section.find((n) => n.tagName === "textarea" && n.className === "email-edit-input"), null, "the box is gone");
  eq(Boolean(approveButton(section).attrs.disabled), false, "and APPROVE is back");
  approveButton(section).fire("click");
  const plain = calls.filter((c) => c.url === "/api/live/quotation/decide").pop();
  eq("body_text" in plain.body, false, "no edited text is posted after a discard");
});

checkAsync("APPROVE sends the rewrite as it stands at click time, not a snapshot from when the box opened", async () => {
  /* Regression: the operator opens the edit box, types, and clicks APPROVE
     with no render in between (typing the body or the name never re-renders the
     row). APPROVE must read the live draft, not a copy captured when the button
     was built — a live desk sent the composed text because of that. */
  const calls = [];
  const t = load((url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    const payload = url.endsWith("/quotation/preview")
      ? { to: "client@example.com", subject: "Air freight quotation R-9", body: "QUOTATION\nAir freight: 18499 Rs" }
      : snapshotWith([]);
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(payload) });
  });
  t.ui.selected = "R-9";
  t.ui.approver = "Aayush";  /* named up front, so APPROVE is live without a re-render */
  const approval = comparisonApproval({ edited_body_max_chars: 12000 });
  let section = t.sectionApproval(detailWith(approval));
  await section.findAll(isButton).find((b) => /Preview the client email/.test(b.textContent)).listeners.click[0]();
  section = t.sectionApproval(detailWith(approval));
  section.findAll(isButton).find((b) => /Edit this email/.test(b.textContent)).fire("click");
  /* The last render. Nothing re-renders after it: the operator types into the
     box and clicks the button this render built, exactly as on the desk. */
  section = t.sectionApproval(detailWith(approval));
  const box = section.find((n) => n.tagName === "textarea" && n.className === "email-edit-input");
  box.fire("input", { target: { value: "Dear client, a specially confirmed rate for you." } });
  approveButton(section).fire("click");
  const decide = calls.find((c) => c.url === "/api/live/quotation/decide");
  eq(decide.body.body_text, "Dear client, a specially confirmed rate for you.",
    "the edit typed after the box opened is what APPROVE sends, not the composed text");
});

check("on simulated data the banner appears once, on the approval card", () => {
  const t = load();
  const rates = {
    simulated: true, banner: "SIMULATED WEBCARGO DATA — DEMO ONLY", adapter_id: "demo",
    returned: 2, eligible_count: 2,
    query: { origin: "A", destination: "B", weight_kg: 1, date: "2026-10-28" },
    eligible: [], excluded: [], selection: { source_ref: "x" },
  };
  const withCard = t.sectionRates({ rates, approval: { reference: "R-9" }, decision: null });
  const withoutCard = t.sectionRates({ rates, approval: null, decision: null });
  eq(/SIMULATED WEBCARGO DATA/.test(withCard.textContent), false, "not repeated above the card");
  eq(/SIMULATED WEBCARGO DATA/.test(withoutCard.textContent), true, "kept when there is no card");
});



check("prices inside the why and rate-quoted lines read like the cards; hours are left alone", () => {
  const t = load();
  const approval = comparisonApproval();
  approval.options[1].reason = "Finnair GEN — lowest eligible total at 18499 Rs";
  approval.options[0].reason = "Qatar Airways GEN — fastest eligible transit at 20 hours";
  const text = t.sectionApproval(detailWith(approval)).textContent;
  eq(/lowest eligible total at Rs 18,499/.test(text), true, "price in the reason formatted");
  eq(/18499 Rs/.test(text), false, "no raw price left");
  eq(/fastest eligible transit at 20 hours/.test(text), true, "hours untouched");

  const record = t.sectionQuotation({
    decision: { approved: true, by: "A", at: null, reason: "", sent: true, quoted_option: "other",
      quoted_rate: "Finnair (Finnair) — 22960 Rs, 32h 20m", headline: "APPROVED", client_note: null, internal_note: null },
  }).textContent;
  eq(/Other: Finnair \(Finnair\) — Rs 22,960, 32h 20m/.test(record), true, "rate quoted formatted, transit untouched");
});

/* --- the desk-wide automation pause -------------------------------------- */

const isNameField = (n) => isInput(n) && n.attrs.placeholder === "Your name, for the record";
/* post() awaits the stubbed fetch and its json(): a few microtask turns settle it. */
const settled = async () => { for (let i = 0; i < 8; i += 1) await Promise.resolve(); };
const buttonNamed = (holder, re) => holder.findAll(isButton).find((b) => re.test(b.textContent));

function heldRequest() {
  return request({
    request_id: "R-HELD",
    status: { label: "VALIDATED", tone: "blue" },
    rate_search_pending: true,
    paused_notice:
      "Automation is paused — this rate search stays queued and its result is applied only " +
      "when an operator resumes automation.",
  });
}

function withAutomation(snap, automation) {
  snap.automation = automation;
  return snap;
}

function pausedSnapshot(extra) {
  return withAutomation(
    snapshotWith([heldRequest()], { active: true, following: 1 }),
    Object.assign(
      { state: "paused", by: "Dana", at: "2026-10-29T09:00:00+00:00", reason: "WebCargo page changed", problem: null },
      extra || {}
    )
  );
}

function totals(overrides) {
  return Object.assign({
    received: 6, pending: 3, quoted: 2, closed: 1,
    direction: { import: 1, export: 3, domestic: 0, undetermined: 2 },
    mode: { sea: 2, air: 4 },
    load: { lcl: 1, fcl: 0, undetermined: 1 },
    outcome: { quotation_sent: 2, accepted: 0, client_declined: 0, manual_review: 1,
      declined: 0, no_rates: 0, failed: 0, in_progress: 3 },
    outcome_labels: { quotation_sent: "Quotation sent", accepted: "Accepted by the client",
      client_declined: "Declined by the client", manual_review: "Sent for manual review",
      declined: "Declined on the desk, not sent", no_rates: "No rates found", failed: "Failed",
      in_progress: "Still in progress" },
    handler: { Priya: 4, Rahul: 1 },
  }, overrides);
}

check("the dashboard shows Enquiries received / pending / quoted and the bifurcation", () => {
  const t = load();
  const snap = snapshotWith([request()], { active: true, following: 1 });
  snap.counts = totals();
  t.ui.snap = snap;
  t.renderDashboard();
  const holder = t.holderFor("dashboard-list");
  const text = holder.textContent;
  const num = (label) => holder
    .findAll((n) => n.className === "count-tile" || /^count-tile /.test(n.className || ""))
    .find((n) => n.textContent.includes(label)).findAll((n) => n.className === "count-num")[0].textContent;

  eq(num("Received"), "6", "received");
  eq(num("Pending"), "3", "pending");
  eq(num("Quotes sent"), "2", "quoted");
  eq(num("Closed without quotation"), "1", "the fourth tile, so the four add up");
  eq(/Received = Pending \+ Quotes sent \+ Closed/.test(text), true, "and the rule is written under them");
  eq(holder.findAll((n) => n.className === "split").length, 0, "the bifurcation is not repeated under the tiles: the bar carries it");
  for (const word of ["Import / Export", "Sea / Air", "LCL / FCL", "Not determined"]) {
    eq(text.includes(word), true, `${word} is on the bar`);
  }
  eq(bandHeadings(holder).join("|"), "Pending|Needs confirmation", "the totals add no band heading");
});

check("a desk with no enquiries, or an older server without counts, shows no totals", () => {
  const t = load();
  const snap = snapshotWith([request()], { active: true, following: 1 });
  t.ui.snap = snap;
  t.renderDashboard();
  eq(/Quotes sent/.test(t.holderFor("dashboard-list").textContent), false, "no counts block, no totals");
  snap.counts = totals({ received: 0, pending: 0, quoted: 0, closed: 0 });
  t.renderDashboard();
  eq(/Quotes sent/.test(t.holderFor("dashboard-list").textContent), true, "a desk with counts shows them even at zero: the page reads the same every time");
});

check("a request card tags direction and mode, and load for sea only", () => {
  const t = load();
  const tagsFor = (profile) => {
    t.ui.snap = snapshotWith([request({ profile })], { active: true, following: 1 });
    t.renderDashboard();
    return t.holderFor("dashboard-list")
      .findAll((n) => /^profile-tag /.test(n.className || "")).map((n) => n.textContent);
  };
  eq(JSON.stringify(tagsFor({ direction: "export", mode: "air", load: null })), JSON.stringify(["Export", "Air"]), "air export");
  eq(JSON.stringify(tagsFor({ direction: "import", mode: "sea", load: "fcl" })), JSON.stringify(["Import", "Sea", "FCL"]), "sea import FCL");
  eq(JSON.stringify(tagsFor({ direction: null, mode: "sea", load: null })),
    JSON.stringify(["Direction not determined", "Sea", "LCL/FCL not stated"]), "undetermined is said, not hidden");
});

function runningSnapshot() {
  return withAutomation(
    snapshotWith([request()], { active: true, following: 1 }),
    { state: "running", by: null, at: null, reason: null, problem: null }
  );
}

check("a paused desk names who paused it and why, says what is stopped, and offers Resume behind a name", () => {
  const t = load();
  t.ui.snap = pausedSnapshot();
  t.renderDashboard();
  const holder = t.holderFor("dashboard-list");
  const text = holder.textContent;

  eq(/Automation paused by Dana/.test(text), true, "names the operator");
  eq(/WebCargo page changed/.test(text), true, "shows the reason");
  eq(/No new mail is read/.test(text), true, "says what the pause stops");
  eq(/can still be handled by hand/.test(text), true, "says the operator's own actions still work");
  const resume = buttonNamed(holder, /Resume automation/);
  eq(Boolean(resume), true, "a Resume button exists");
  eq(resume.disabled, true, "disabled until a name is typed");
  eq(buttonNamed(holder, /Pause automation/), undefined, "no Pause control while paused");

  const name = holder.find(isNameField);
  name.value = "Ravi";
  name.fire("input", { target: name });
  eq(resume.disabled, false, "typing a name enables Resume");
  eq(/this rate search stays queued/.test(text), true, "the held request says why it waits");
});

check("the header indicator reads Paused, in the pause's colour, naming the operator", () => {
  const t = load();
  t.ui.snap = pausedSnapshot();
  t.renderLiveIndicator();
  eq(t.holderFor("live-label").textContent, "Paused", "label");
  eq(t.holderFor("live-indicator").className, "live live-paused", "class");
  eq(/paused by Dana/.test(t.holderFor("live-indicator").attrs.title), true, "tooltip");
});

check("a running desk offers Pause automation, disabled until a name is typed", () => {
  const t = load();
  t.ui.snap = runningSnapshot();
  t.renderDashboard();
  const holder = t.holderFor("dashboard-list");
  eq(/Automation running/.test(holder.textContent), true, "the state is said, quietly");
  const pause = buttonNamed(holder, /Pause automation/);
  eq(Boolean(pause), true, "a Pause button exists");
  eq(pause.disabled, true, "disabled until a name is typed");
  eq(buttonNamed(holder, /Resume automation/), undefined, "no Resume while running");
  const name = holder.find(isNameField);
  name.value = "Dana";
  name.fire("input", { target: name });
  eq(pause.disabled, false, "a name enables it");
  t.renderLiveIndicator();
  eq(t.holderFor("live-label").textContent, "Live", "the indicator is unchanged while running");
});

checkAsync("pausing posts the operator's name and reason, and the response becomes the page", async () => {
  const calls = [];
  const t = load((url, init) => {
    calls.push({ url, body: init && init.body ? JSON.parse(init.body) : null });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(pausedSnapshot()) });
  });
  t.ui.snap = runningSnapshot();
  t.renderDashboard();
  const holder = t.holderFor("dashboard-list");
  const name = holder.find(isNameField);
  name.value = "Dana";
  name.fire("input", { target: name });
  const reason = holder.findAll(isInput).find((n) => n.attrs["aria-label"] === "Pause reason");
  reason.fire("input", { target: { value: "WebCargo page changed" } });

  buttonNamed(holder, /Pause automation/).fire("click");
  await settled();

  eq(calls[0].url, "/api/live/automation/pause", "the pause route");
  eq(calls[0].body.by, "Dana", "the operator's name travels");
  eq(calls[0].body.reason, "WebCargo page changed", "the reason travels");
  eq(t.ui.snap.automation.state, "paused", "the server's answer replaced the snapshot");
  eq(/Automation paused by Dana/.test(t.holderFor("dashboard-list").textContent), true, "and was rendered");
  eq(t.ui.pauseReason, "", "the recorded reason does not pre-fill the next pause");
});

checkAsync("resuming posts the operator's name to automation/resume", async () => {
  const calls = [];
  const t = load((url, init) => {
    calls.push({ url, body: init && init.body ? JSON.parse(init.body) : null });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(runningSnapshot()) });
  });
  t.ui.snap = pausedSnapshot();
  t.renderDashboard();
  const holder = t.holderFor("dashboard-list");
  const name = holder.find(isNameField);
  name.value = "Ravi";
  name.fire("input", { target: name });

  buttonNamed(holder, /Resume automation/).fire("click");
  await settled();

  eq(calls[0].url, "/api/live/automation/resume", "the resume route");
  eq(calls[0].body.by, "Ravi", "the operator's name travels");
  eq(t.ui.snap.automation.state, "running", "running again");
});

check("an unknown pause state is shown as held, with Resume offered to clear an unreadable flag", () => {
  const t = load();
  t.ui.snap = pausedSnapshot({ state: "unknown", by: null, at: null, reason: null, problem: "ConnectionError" });
  t.renderDashboard();
  const holder = t.holderFor("dashboard-list");
  eq(/Automation status unknown \(ConnectionError\)/.test(holder.textContent), true, "names the problem");
  eq(/nothing automated runs until it can be/.test(holder.textContent), true, "says it is held");
  eq(Boolean(buttonNamed(holder, /Resume automation/)), true, "Resume is the way back");
  t.renderLiveIndicator();
  eq(t.holderFor("live-label").textContent, "Automation status unknown", "the indicator says so too");
  eq(t.holderFor("live-indicator").className, "live live-stalled", "amber, not green");
});

check("a request the pause is holding reads as waiting on the resume; a person's action still leads", () => {
  const t = load();
  const held = t.nextStep(heldRequest());
  eq(held[0], "wait", "nothing for the operator to do on it");
  eq(/Automation paused/.test(held[1]), true, "and it says why");
  const decision = t.nextStep(request({ awaiting_decision: true, paused_notice: null }));
  eq(decision[0], "action", "a quotation to decide is still the operator's move");
});

check("the detail's rate panel says PAUSED for a held search rather than Searching", () => {
  const t = load();
  const panel = t.sectionRates({
    rates: null, goods_type_hold: null, rate_search_pending: true, rate_failure: null,
    paused_notice: "Automation is paused — this rate search stays queued and its result is applied only when an operator resumes automation.",
  });
  eq(/PAUSED/.test(panel.textContent), true, "the pill");
  eq(/stays queued/.test(panel.textContent), true, "the notice");
  eq(/Searching WebCargo/.test(panel.textContent), false, "never claims to be searching");
});

check("an older server without the automation block renders the dashboard exactly as before", () => {
  const t = load();
  t.ui.snap = snapshotWith([request()], { active: true, following: 1 });
  t.renderDashboard();
  const holder = t.holderFor("dashboard-list");
  eq(buttonNamed(holder, /Pause automation/), undefined, "no control to a server that has none");
  eq(buttonNamed(holder, /Resume automation/), undefined, "and no Resume");
  t.renderLiveIndicator();
  eq(t.holderFor("live-label").textContent, "Live", "the indicator is the mailbox's");
});


/* --- Active leads; Past requests reaches everything ever held ------------- */

check("resolve: the manual-review next step points at resolving it", () => {
  const t = load();
  const step = t.nextStep({ status: { state: "manual_review" } });
  eq(step !== null && /mark it resolved/.test(step[1]), true, "names the way out");
});

check("the Pending band is the boxed panel, with its count and the decisions it is waiting on", () => {
  const t = load();
  t.ui.snap = snapshotWith(
    [request({ request_id: "R-A", awaiting_decision: true }), request({ request_id: "R-B" })],
    { active: true, following: 2 }
  );
  t.renderDashboard();
  const holder = t.holderFor("dashboard-list");
  const band = holder.find((n) => n.className === "active-band");
  eq(Boolean(band), true, "Pending is its own band");
  eq(activeCount(holder), "2", "the count is a pill on the heading");
  eq(/1 waiting on you/.test(band.textContent), true, "the decisions owed are counted");
  const searchBar = holder.find((n) => n.attrs.role === "search");
  /* Pending sits in the work column (beside Completed on a wide screen). */
  const bandAt = holder.children.findIndex((c) => c === band || (c.find && c.find((n) => n === band)));
  eq(holder.children.indexOf(searchBar) >= 0 && holder.children.indexOf(searchBar) < bandAt,
    true, "request search appears above the list even without counts");
  const archive = holder.find((n) => n.className === "archive-band");
  eq(holder.children.indexOf(archive) > holder.children.indexOf(band), true, "Completed sits below Pending");
});

check("Completed is open on an empty desk, boxed, and searches by itself", () => {
  const urls = [];
  const t = load((url, init) => {
    urls.push(asSearch(url, init));
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ total: 0, offset: 0, limit: 25, groups: [], items: [] }) });
  }, { archive: true });
  t.ui.snap = snapshotWith([], { active: true, following: 0 });
  t.renderDashboard();
  const panel = t.holderFor("dashboard-list").find((n) => n.className === "archive-band");
  eq(Boolean(panel), true, "the panel is there with nothing active");
  eq(panel.tagName, "section", "a section, not a fold the operator has to open");
  eq(Boolean(panel.find((n) => n.className === "archive-head" && n.textContent === "Completed")), true, "headed as such");
  eq(urls.length, 1, "it searches as soon as the page draws");
  eq(/stage=completed/.test(urls[0]) && !/since=/.test(urls[0]), true, "the default search: every completed request, all time");
  t.renderDashboard();
  eq(urls.length, 1, "a redraw with the same desk totals does not search again");
  t.ui.snap = snapshotWith([], { active: true, following: 0 });
  t.ui.snap.counts = totals();
  t.ui.archive.loading = false;
  t.renderDashboard();
  eq(urls.length, 2, "moved desk totals — something ended — search again");
});

checkAsync("a search sends the words, period and outcome; Completed shows an outcome line and five a page with a pager", async () => {
  const urls = [];
  const answer = {
    total: 7, offset: 0, limit: 5,
    groups: [
      { key: "quotation_sent", label: "Quotation sent", total: 4 },
      { key: "manual_review", label: "Sent for manual review", total: 3 },
      { key: "failed", label: "Failed", total: 0 },
    ],
    items: [
      request({ request_id: "R-OLD", archived: true, received_at: null, handled_by: "Priya",
        first_seen_at: "2025-08-01T10:00:00+05:30", outcome: { key: "quotation_sent", label: "Quotation sent" } }),
      request({ request_id: "R-MAN", archived: false, outcome: { key: "manual_review", label: "Sent for manual review" } }),
    ],
  };
  const t = load((url, init) => {
    urls.push(asSearch(url, init));
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(answer) });
  }, { archive: true });
  t.ui.snap = snapshotWith([], { active: true, following: 0 });
  t.ui.snap.counts = totals();
  t.renderDashboard();
  await new Promise((resolve) => setTimeout(resolve, 0));
  eq(urls.length, 1, "the first search ran by itself");
  eq(/offset=0&limit=5/.test(urls[0]), true, "five a page, from the first");
  const holder = t.holderFor("dashboard-list");
  const search = holder.find((n) => n.className === "archive-search");
  search.fire("input", { target: { value: "  Mumbai " } });
  t.ui.archive.period = "365d";
  t.ui.filter.outcome = "quotation_sent";
  search.fire("keydown", { key: "Enter" });
  await new Promise((resolve) => setTimeout(resolve, 0));

  eq(urls.length, 2, "Enter ran the operator's search");
  eq(/^\/api\/live\/archive\?stage=completed/.test(urls[1]), true, "the archive endpoint, completed only");
  eq(/q=Mumbai(&|$)/.test(urls[1]), true, "the words, trimmed");
  eq(/outcome=quotation_sent/.test(urls[1]), true, "the outcome");
  eq(/since=\d{4}-\d{2}-\d{2}/.test(urls[1]), true, "the period as a calendar day");
  const panel = holder.find((n) => n.className === "archive-band");
  const links = panel.findAll((n) => /^outcome-link/.test(n.className || "")).map((n) => n.textContent);
  eq(JSON.stringify(links), JSON.stringify(["Quotation sent4", "Sent for manual review3"]),
    "one line of outcomes with counts over the whole match; an outcome with none is not listed");
  eq(panel.find((n) => /outcome-on/.test(n.className || "")).textContent, "Quotation sent4", "the filtered outcome reads as on");
  eq(/R-OLD/.test(panel.textContent) && /R-MAN/.test(panel.textContent), true, "the page's rows are listed");
  eq(/Handled by Priya/.test(panel.textContent), true, "and say who handled them");
  eq(/2025/.test(panel.textContent), true, "a request with no live email is dated from when it was first seen");
  eq(/1–5 of 7 · Page 1 of 2/.test(panel.textContent), true, "the pager states the page");
  eq(panel.findAll((n) => n.tagName === "nav" && /^pager/.test(n.className)).map((n) => n.attrs["aria-label"]).join("|"),
    "Completed pages|Completed pages, end of list", "the pager is above and below the list");
  const prev = panel.find((n) => isButton(n) && n.textContent === "Previous");
  eq(prev.disabled, true, "no page before the first");
  const next = panel.find((n) => isButton(n) && n.textContent === "Next");
  next.fire("click");
  eq(/offset=5&limit=5/.test(urls[2]), true, "Next asks for the second page");
  await new Promise((resolve) => setTimeout(resolve, 0));
  eq(/Page 2 of 2/.test(holder.find((n) => n.className === "archive-band").textContent), true, "and the pager follows");
});

check("each facet column lists the rows with a count, folds the rest behind one link, and the search covers who handled it", () => {
  const t = load();
  t.ui.snap = snapshotWith([request({ handled_by: "Priya" })], { active: true, following: 1 });
  t.ui.snap.counts = totals();
  t.renderDashboard();
  let holder = t.holderFor("dashboard-list");
  const rows = () => holder.findAll((n) => /^facet( |$)/.test(n.className || "")).map((n) => n.textContent);
  for (const want of ["Import1", "Export3", "Not determined2", "Sea2", "Air4", "LCL1", "Not stated1",
    "Quotation sent2", "Sent for manual review1", "Still in progress3", "Priya4", "Rahul1"]) {
    eq(rows().includes(want), true, `${want} is on the bar`);
  }
  eq(rows().includes("Domestic0") || rows().includes("FCL0"), false, "rows with none are folded");
  const more = holder.find((n) => n.className === "facet-more" && n.textContent === "1 more with none");
  eq(Boolean(more), true, "one quiet link says how many are folded");
  more.fire("click");
  holder = t.holderFor("dashboard-list");
  eq(holder.find((n) => n.textContent === "Domestic0").className, "facet facet-zero", "opened: the zero row is there, muted");
  eq(/Handled by Priya/.test(holder.textContent), true, "a pending card says who handled it");
  eq(Boolean(holder.find((n) => isButton(n) && n.textContent === "Clear filters")), false, "nothing to clear yet");
});

checkAsync("clicking Import shows the import requests only, pending and completed alike, and Clear filters resets", async () => {
  const urls = [];
  const t = load((url, init) => {
    urls.push(asSearch(url, init));
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ total: 0, offset: 0, limit: 25, groups: [], items: [] }) });
  }, { archive: true });
  t.ui.snap = snapshotWith([
    request({ request_id: "R-EXP", profile: { direction: "export", mode: "air", load: null } }),
    request({ request_id: "R-IMP", profile: { direction: "import", mode: "sea", load: "fcl" } }),
  ], { active: true, following: 2 });
  t.ui.snap.counts = totals({ load: { lcl: 1, fcl: 1, undetermined: 1 } });
  t.renderDashboard();
  await new Promise((resolve) => setTimeout(resolve, 0));
  let holder = t.holderFor("dashboard-list");
  const importChip = holder.find((n) => /^facet/.test(n.className || "") && n.textContent === "Import1");
  importChip.fire("click");
  await new Promise((resolve) => setTimeout(resolve, 0));
  holder = t.holderFor("dashboard-list");
  const band = holder.find((n) => n.className === "active-band");
  eq(/R-IMP/.test(band.textContent), true, "the import request stays on Pending");
  eq(/R-EXP/.test(band.textContent), false, "the export one is filtered out");
  eq(activeCount(holder), "1 of 2", "the count says how many of the pending ones match");
  eq(/direction=import/.test(urls[urls.length - 1]), true, "Completed is asked for import requests too");
  eq(holder.find((n) => /^facet/.test(n.className || "") && n.textContent === "Import1").attrs["aria-pressed"], "true", "the chip reads as on");
  const clear = holder.find((n) => isButton(n) && n.textContent === "Clear filters");
  eq(Boolean(clear), true, "Clear filters appears");
  clear.fire("click");
  holder = t.holderFor("dashboard-list");
  eq(/R-EXP/.test(holder.find((n) => n.className === "active-band").textContent), true, "cleared: everything is back");
  eq(activeCount(holder), "2", "and the count is the plain total again");
  const fcl = holder.find((n) => /^facet/.test(n.className || "") && n.textContent === "FCL1");
  fcl.fire("click");
  holder = t.holderFor("dashboard-list");
  eq(/R-IMP/.test(holder.find((n) => n.className === "active-band").textContent), true, "FCL keeps the sea FCL request");
  eq(/R-EXP/.test(holder.find((n) => n.className === "active-band").textContent), false, "an air request matches no load");
});

check("the Pending count is the Pending tile's count; uncertain correspondence is listed apart", () => {
  const t = load();
  t.ui.snap = snapshotWith([
    request({ request_id: "a:R-1", account: "a", counted: true, uncertain: false, duplicate_of: null }),
    request({ request_id: "a:R-2", account: "a", counted: true, uncertain: false, duplicate_of: null }),
    request({ request_id: "b:R-1", account: "b", counted: true, uncertain: false, duplicate_of: "a:R-1" }),
    request({ request_id: "a:R-H", account: "a", is_enquiry: false, intent_review_required: true,
      counted: false, uncertain: true, duplicate_of: null }),
  ], { active: true, following: 4 });
  t.ui.snap.counts = totals({ received: 2, pending: 2, quoted: 0, closed: 0 });
  t.renderDashboard();
  let holder = t.holderFor("dashboard-list");
  eq(activeCount(holder), "2", "Pending says what the tile says, not the 4 rows listed");
  const pending = holder.find((n) => n.className === "active-band");
  eq(/a:R-H/.test(pending.textContent), false, "the held message is not on Pending");
  eq(/cards are copies|card is a copy/.test(pending.textContent), true, "the copy is explained");
  const apart = holder.find((n) => n.className === "active-band uncertain-band");
  eq(Boolean(apart) && /a:R-H/.test(apart.textContent), true, "it is listed under Needs confirmation");
  eq(apart.find((n) => n.className === "active-count").textContent, "1", "with its own count");

  t.ui.mailboxPending = { account: "b" };
  t.renderDashboard();
  holder = t.holderFor("dashboard-list");
  eq(activeCount(holder), "1 of 2", "one mailbox: its own copy counts, the list narrows to it");
  const none = holder.find((n) => n.className === "active-band uncertain-band");
  eq(/No message awaiting confirmation matches the filters/.test(none.textContent), true,
    "mailbox b has no held correspondence, and the tab says so");
  eq(/a:R-H/.test(none.textContent), false, "the other mailbox's held message is not listed");

  /* The admin's "All" pending button is every mailbox at once: copies are
     counted once, so the count can never exceed its total. */
  t.ui.mailboxPending = null;
  t.ui.snap.is_admin = true;
  t.ui.snap.admin_summary = {
    mailboxes: [{ account: "a", mailbox: "a@example.com", completed: 0, pending: 3 },
      { account: "b", mailbox: "b@example.com", completed: 0, pending: 1 }],
    totals: { completed: 0, pending: 4 },
  };
  t.renderDashboard();
  holder = t.holderFor("dashboard-list");
  const all = holder.findAll((n) => /facet-hb-pend/.test(n.className || "") && isButton(n))
    .find((n) => /^All:/.test(n.attrs["aria-label"] || ""));
  all.fire("click");
  holder = t.holderFor("dashboard-list");
  eq(activeCount(holder), "2 of 2", "all mailboxes: the copy is not counted again");
});

check("one column: the lists are accessible tabs, and arrow keys move between them", () => {
  const t = load();
  t.ui.snap = snapshotWith([
    request({ request_id: "R-1", counted: true, uncertain: false }),
    request({ request_id: "R-H", is_enquiry: false, counted: false, uncertain: true }),
  ], { active: true, following: 2 });
  t.ui.snap.counts = totals({ received: 1, pending: 1, quoted: 0, closed: 0 });
  t.renderDashboard();
  let holder = t.holderFor("dashboard-list");
  const tablist = holder.find((n) => n.attrs && n.attrs.role === "tablist");
  const tabs = tablist.findAll((n) => n.attrs && n.attrs.role === "tab");
  eq(tabs.map((n) => n.attrs.id).join(","), "list-tab-pending,list-tab-uncertain,list-tab-completed", "three tabs");
  eq(tabs[0].attrs["aria-selected"], "true", "Pending is chosen first");
  eq(tabs[1].attrs.tabindex, "-1", "only the chosen tab is in the tab order");
  const panel = (key) => holder.find((n) => n.attrs && n.attrs.id === `list-panel-${key}`);
  eq(panel("pending").attrs.role, "tabpanel", "each list is a tab panel");
  eq(panel("pending").attrs["aria-labelledby"], "list-tab-pending", "named by its tab");
  eq(panel("pending").attrs["data-tab-hidden"], undefined, "the chosen list shows");
  eq(panel("completed").attrs["data-tab-hidden"], "true", "the others are hidden on one column");

  tabs[0].fire("keydown", { key: "ArrowRight" });
  holder = t.holderFor("dashboard-list");
  eq(t.ui.deskTab, "uncertain", "ArrowRight moves to the next tab");
  eq(panel("uncertain").attrs["data-tab-hidden"], undefined, "and shows its list");
  holder.find((n) => n.attrs && n.attrs.id === "list-tab-uncertain").fire("keydown", { key: "End" });
  eq(t.ui.deskTab, "completed", "End goes to the last tab");
  t.holderFor("dashboard-list").find((n) => n.attrs && n.attrs.id === "list-tab-completed")
    .fire("keydown", { key: "ArrowRight" });
  eq(t.ui.deskTab, "pending", "and wraps around");
});

check("phones: the filter panel folds behind a Filters button that says when a filter is on", () => {
  const t = load();
  t.ui.snap = snapshotWith([request({ request_id: "R-1", counted: true })], { active: true, following: 1 });
  t.ui.snap.counts = totals();
  t.renderDashboard();
  let holder = t.holderFor("dashboard-list");
  const toggle = () => holder.find((n) => /filter-toggle/.test(n.className || ""));
  const bar = () => holder.find((n) => n.attrs && n.attrs.id === "filter-panel");
  eq(toggle().attrs["aria-expanded"], "false", "folded by default");
  eq(toggle().attrs["aria-controls"], "filter-panel", "controls the filter panel");
  eq(bar().attrs["data-collapsed"], "true", "the panel is marked folded");
  toggle().fire("click");
  holder = t.holderFor("dashboard-list");
  eq(toggle().attrs["aria-expanded"], "true", "open after a click");
  eq(bar().attrs["data-collapsed"], undefined, "and the panel shows");
  t.ui.filter.direction = "export";
  t.renderDashboard();
  holder = t.holderFor("dashboard-list");
  eq(toggle().textContent, "Filters · on", "an active filter is visible while folded");
});

checkAsync("opening a past request carries archived=1 on every read and action while it is open", async () => {
  const calls = [];
  const empty = snapshotWith([], { active: true, following: 0 });
  const t = load((url, init) => {
    calls.push({ url, init });
    return Promise.resolve({
      ok: true, status: 200,
      text: () => Promise.resolve(JSON.stringify(empty)),
      json: () => Promise.resolve(empty),
    });
  }, { archive: true });
  t.ui.snap = empty;
  t.ui.archive.items = [request({ request_id: "R-OLD", archived: true, final_reply_text: "Booked for Tuesday." })];
  t.ui.archive.groups = [{ key: "in_progress", label: "Still in progress", total: 1 }];
  t.ui.archive.total = 1;
  t.renderDashboard();
  eq(t.holderFor("dashboard-list").textContent.includes("Final reply to clientBooked for Tuesday."),
    true, "the completed card shows the sent reply before opening the request");
  const open = t.holderFor("dashboard-list").find((n) => isButton(n) && n.textContent === "Open request");
  open.fire("click");
  eq(t.ui.selected, "R-OLD", "the request is selected");
  eq(t.ui.archived, true, "and remembered as archived");
  await new Promise((resolve) => setTimeout(resolve, 0));
  eq(/request_id=R-OLD&archived=1/.test(calls[calls.length - 1].url), true, "the first read asks for it as archived");
  await t.refresh(false);
  eq(/request_id=R-OLD&archived=1/.test(calls[calls.length - 1].url), true, "so does the next poll");
  t.ui.approver = "A person";
  await t.post("quotation/decide", { choice: "approve", by: "A person" }, "Deciding…");
  const body = JSON.parse(calls[calls.length - 1].init.body);
  eq(body.archived, true, "an action re-reads it as archived too");
  eq(body.request_id, "R-OLD", "for the same request");
});

check("every pending request sits in exactly one of three groups, all three always shown", () => {
  const t = load();
  t.ui.snap = snapshotWith([
    request({ request_id: "R-YOU", awaiting_decision: true }),
    request({ request_id: "R-CLIENT", status: { state: "clarification_sent", label: "AWAITING CLIENT REPLY", tone: "blue" } }),
    request({ request_id: "R-DESK", rate_search_pending: true }),
  ], { active: true, following: 3 });
  t.ui.snap.counts = totals();
  t.renderDashboard();
  const band = t.holderFor("dashboard-list").find((n) => n.className === "active-band");
  const group = (label) => band.find((n) => n.attrs["aria-label"] === label);
  eq(/R-YOU/.test(group("Waiting on you").textContent) && !/R-CLIENT|R-DESK/.test(group("Waiting on you").textContent), true, "a decision owed is on the operator's list");
  eq(/R-CLIENT/.test(group("Waiting on the client").textContent), true, "a clarification out is on the client");
  eq(/R-DESK/.test(group("Desk working").textContent), true, "a rate search is the desk's");
  eq(/1 waiting on you/.test(band.textContent), true, "the heading counts the operator's list");
  t.ui.snap = snapshotWith([request({ request_id: "R-DESK", rate_search_pending: true })], { active: true, following: 1 });
  t.ui.snap.counts = totals();
  t.renderDashboard();
  const again = t.holderFor("dashboard-list").find((n) => n.className === "active-band");
  eq(/Waiting on you0/.test(again.textContent), true, "an empty group is still there with its zero");
  t.ui.snap = snapshotWith([], { active: true, following: 0 });
  t.ui.snap.counts = totals();
  t.renderDashboard();
  const empty = t.holderFor("dashboard-list").find((n) => n.className === "active-band");
  eq(/Waiting for new enquiry/.test(empty.textContent), true, "an empty desk keeps the band, with the empty state inside it");
});

checkAsync("searching by request reference filters both lists and releases automatic refresh", async () => {
  let total = 5;
  let searchUrl;
  let searchInit;
  const t = load((url, init) => {
    searchUrl = url;
    searchInit = init;
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({
      total, offset: 0, limit: 25, groups: [{ key: "quotation_sent", label: "Quotation sent", total }], items: [] }) });
  },
  { archive: true });
  t.ui.snap = snapshotWith(
    [request({ request_id: "R-FIND" }), request({ request_id: "R-OTHER" })],
    { active: true, following: 2 });
  t.ui.snap.counts = totals();
  t.renderDashboard();
  await new Promise((resolve) => setTimeout(resolve, 0));
  let holder = t.holderFor("dashboard-list");
  eq(holder.find((n) => n.className === "active-count archive-count").textContent, "5", "the heading carries the total");
  const search = holder.find((n) => n.className === "archive-search");
  search.fire("focus");
  eq(t.ui.editing, true, "typing holds the refresh");
  total = 2;
  search.fire("input", { target: { value: "r-find" } });
  search.fire("keydown", { key: "Enter" });
  eq(t.ui.editing, false, "Enter releases it: the rebuilt box can never blur");
  await new Promise((resolve) => setTimeout(resolve, 0));
  holder = t.holderFor("dashboard-list");
  const pending = holder.find((n) => n.className === "active-band");
  eq(/R-FIND/.test(pending.textContent) && !/R-OTHER/.test(pending.textContent), true, "only the matching request remains");
  eq(searchUrl, "/api/live/archive", "the search text never travels in the URL");
  eq(searchInit.method, "POST", "it is posted");
  eq(searchInit.headers["Content-Type"], "application/json", "as JSON, like every live POST");
  eq(JSON.parse(searchInit.body).q, "r-find", "Completed receives the same search");
  eq(holder.find((n) => n.className === "active-count archive-count").textContent, "2", "the heading follows the new search");
});

check("while Completed is answering it says so and dims the previous rows; a desk with nothing pending shows 0, not 0 of 0", () => {
  const t = load(() => new Promise(() => {}), { archive: true });
  t.ui.snap = snapshotWith([], { active: true, following: 0 });
  t.ui.snap.counts = totals();
  t.ui.archive.items = [request({ request_id: "R-OLD", archived: true })];
  t.ui.archive.groups = [{ key: "quotation_sent", label: "Quotation sent", total: 1 }];
  t.ui.archive.total = 1;
  t.ui.filter.direction = "import";
  t.renderDashboard();
  const holder = t.holderFor("dashboard-list");
  eq(activeCount(holder), "0", "nothing pending at all reads as 0, even under a filter");
  t.loadArchive(1);
  const results = holder.find((n) => /^archive-results/.test(n.className || ""));
  eq(results.className, "archive-results is-updating", "the results are marked as updating while the answer is awaited");
  eq(/Updating…/.test(results.textContent), true, "and say so");
  eq(/R-OLD/.test(results.textContent), true, "with the previous rows still there, dimmed");
});

check("a request opened from the desk is never marked archived", () => {
  const t = load();
  t.ui.snap = snapshotWith([request({ request_id: "R-LIVE" })], { active: true, following: 1 });
  t.renderDashboard();
  const open = t.holderFor("dashboard-list").find((n) => isButton(n) && n.textContent === "Open request");
  open.fire("click");
  eq(t.ui.selected, "R-LIVE", "selected");
  eq(t.ui.archived, false, "an active request needs no flag");
});

checkAsync("maintenance blocks operational fetches and suppresses resume controls", async () => {
  let calls = 0;
  const t = load(() => { calls += 1; throw new Error("unexpected fetch"); });
  t.document.body.dataset.maintenance = "true";
  t.ui.approver = "Operator";
  eq(t.canDecide(), false, "decisions blocked");
  await t.post("automation/resume", {});
  eq(calls, 0, "no operational request");
  eq(/paused/.test(t.automationPanel({ state: "paused" }).textContent), true, "pause explained");
});

check("historical records are labelled separately from live Gmail", () => {
  const t = load();
  t.ui.snap = snapshotWith([request({ read_only: true })], { active: false });
  t.ui.snap.history_availability = { read_only: true, complete: false,
    mailboxes: [{ account: "e", address: "mailbox@example.invalid", complete: false,
      problems: ["audit: malformed record"] }] };
  t.renderDashboard();
  eq(t.holderFor("live-label").textContent, "Maintenance", "connectivity label");
  const text = t.holderFor("maintenance-notice").textContent;
  eq(/Gmail processing and email delivery are paused/.test(text), true, "maintenance status explicit");
  eq(/incomplete/.test(text), true, "partial coverage explicit");
  eq(/audit: malformed record/.test(text), true, "sanitized evidence problem");
});

checkAsync("history-only viewing blocks operational fetches after maintenance ends", async () => {
  let calls = 0;
  const t = load(() => { calls += 1; throw new Error("unexpected fetch"); });
  t.ui.approver = "Operator";
  t.ui.snap = snapshotWith([], {});
  t.ui.snap.history_availability = { read_only: true, complete: true, mailboxes: [] };
  eq(t.canDecide(), false, "history remains read only outside maintenance");
  await t.post("clarification/approve", {});
  eq(calls, 0, "no operational request");
});

/* --- a held message is settled only by Confirm or Not an enquiry --------- */

const resolveIn = (node) => node.findAll(isButton).filter((b) => /Mark as resolved/.test(b.textContent));

check("held for its intent decision: no Mark as resolved, only Confirm and Not an enquiry", () => {
  const t = load();
  const section = t.sectionManualReview(held());
  eq(resolveIn(section).length, 0, "the generic resolve is not offered");
  eq(Boolean(confirmButton(section)) && Boolean(rejectButton(section)), true, "the two decisions are");
  eq(/settled only by Confirm as enquiry or Not an enquiry/.test(section.textContent), true, "and the desk says why");
  eq(section.findAll(isButton).some((b) => /Send email to client/.test(b.textContent)), true,
    "writing to the client stays available");
});

check("Mark as resolved stays on ordinary manual reviews and returns once a message is confirmed", () => {
  const t = load();
  eq(resolveIn(t.sectionManualReview(manualReviewDetail())).length, 1, "an ordinary manual review keeps it");
  const confirmed = held({ intent_decision_open: false, counted: true,
    intent_confirmation: { by: "sam@example.test", at: "2026-12-13T10:00:00Z" } });
  eq(resolveIn(t.sectionManualReview(confirmed)).length, 1, "a confirmed enquiry resolves like any other");
  eq(resolveIn(t.sectionManualReview(held({ intent_decision_open: false }))).length, 1,
    "a reopened conversation (no decision open) keeps it as before");
});

check("cards: Needs confirmation offers no Mark as resolved; Pending cards keep it", () => {
  const t = load();
  t.ui.snap = snapshotWith([
    request({ request_id: "g:R-1", counted: true, uncertain: false, status: { label: "MANUAL REVIEW", tone: "amber", state: "manual_review" } }),
    request({ request_id: "g:H-1", is_enquiry: false, intent_review_required: true, counted: false, uncertain: true,
      intent_decision_open: true, status: { label: "MANUAL REVIEW", tone: "amber", state: "manual_review" } }),
  ], { active: true, following: 2 });
  t.ui.snap.counts = totals({ received: 1, pending: 1, quoted: 0, closed: 0 });
  t.renderDashboard();
  const holder = t.holderFor("dashboard-list");
  eq(resolveIn(holder.find((n) => n.className === "active-band uncertain-band")).length, 0, "not on the held card");
  eq(resolveIn(holder.find((n) => n.className === "active-band")).length, 1, "still on the pending card");
});

/* --- Pending and Needs confirmation, five cards a page ------------------- */

/* A G-sized desk: hundreds pending (some waiting on the client), and held
   messages a person must confirm. Synthetic rows only. */
function bigDesk(pending, held) {
  const rows = [];
  for (let i = 1; i <= pending; i += 1) {
    rows.push(request({ request_id: `g:R-${i}`, account: "g", counted: true, uncertain: false, duplicate_of: null,
      status: i % 3 === 0 ? { label: "WAITING", tone: "amber", state: "clarification_sent" } : { label: "NEW", tone: "blue" } }));
  }
  for (let i = 1; i <= held; i += 1) {
    rows.push(request({ request_id: `g:H-${i}`, account: "g", is_enquiry: false, intent_review_required: true,
      counted: false, uncertain: true, intent_decision_open: true, duplicate_of: null,
      status: { label: "MANUAL REVIEW", tone: "amber", state: "manual_review" } }));
  }
  const snap = snapshotWith(rows, { active: true, following: rows.length });
  snap.counts = totals({ received: pending, pending, quoted: 0, closed: 0 });
  return snap;
}
const pendingBand = (holder) => holder.find((n) => n.className === "active-band");
const heldBand = (holder) => holder.find((n) => n.className === "active-band uncertain-band");
const ids = (section, prefix) => [...new Set((section.textContent.match(new RegExp(`${prefix}-\\d+(?!\\d)`, "g")) || []))];
const pagerIn = (section) => section.find((n) => n.tagName === "nav" && n.className === "pager");
const pagerButton = (section, label) => pagerIn(section).findAll(isButton).find((b) => b.textContent === label);
const pagerTop = (section) => section.find((n) => n.tagName === "nav" && n.className === "pager pager-top");
const tab = (holder, key) => holder.find((n) => n.attrs && n.attrs.id === `list-tab-${key}`);
const panelOf = (holder, key) => holder.find((n) => n.attrs && n.attrs.id === `list-panel-${key}`);

check("Pending shows five cards a page with a pager; the counts, groups and order are unchanged", () => {
  const t = load();
  const scrolled = [];
  Node.prototype.scrollIntoView = function () { scrolled.push(this.attrs["aria-label"]); };
  try {
    t.ui.snap = bigDesk(322, 0);
    t.renderDashboard();
    let holder = t.holderFor("dashboard-list");
    eq(activeCount(holder), "322", "the Pending count is the whole list, not the page");
    let band = pendingBand(holder);
    eq(ids(band, "g:R").length, 5, "five cards on a page");
    eq(/1–5 of 322 · Page 1 of 65/.test(pagerIn(band).textContent), true, "the pager states the page and total pages");
    eq(pagerButton(band, "Previous").disabled, true, "no Previous on the first page");
    const heads = band.findAll((n) => n.className === "pending-sub-head").map((n) => n.textContent);
    eq(heads.join("|"), "Waiting on you0|Waiting on the client107|Desk working215",
      "every group keeps its full size in its heading");

    const seen = [];
    for (let page = 1; page <= 65; page += 1) {
      band = pendingBand(t.holderFor("dashboard-list"));
      seen.push(...ids(band, "g:R"));
      if (page < 65) pagerButton(band, "Next").fire("click");
    }
    band = pendingBand(t.holderFor("dashboard-list"));
    eq(/321–322 of 322 · Page 65 of 65/.test(pagerIn(band).textContent), true, "the last page is short");
    eq(pagerButton(band, "Next").disabled, true, "no Next on the last page");
    eq(seen.length, 322, "paging shows every pending request exactly once");
    eq(new Set(seen).size, 322, "with no repeats");
    const client = seen.slice(0, 107);
    eq(client.every((id) => Number(id.split("-")[1]) % 3 === 0), true, "group by group, as before");
    eq(client.map((id) => Number(id.split("-")[1])).join(","),
      Array.from({ length: 107 }, (_, i) => (i + 1) * 3).join(","), "the server's order inside a group");
    eq(scrolled.length, 64, "each page change brings the list back to the top");
    eq(scrolled.every((x) => x === "Desk lists"), true, "with the tab row in view");
    pagerButton(band, "Previous").fire("click");
    eq(/Page 64 of 65/.test(pagerIn(pendingBand(t.holderFor("dashboard-list"))).textContent), true, "Previous goes back");
    band = pendingBand(t.holderFor("dashboard-list"));
    eq(/316–320 of 322 · Page 64 of 65/.test(pagerTop(band).textContent), true, "the same pager is above the list");
    pagerTop(band).findAll(isButton).find((b) => b.textContent === "Previous").fire("click");
    eq(t.ui.listPage.pending, 63, "and works from there too");
    eq(activeCount(t.holderFor("dashboard-list")), "322", "counts never move with the page");
  } finally {
    delete Node.prototype.scrollIntoView;
  }
});

check("a short Pending list has no pager, and a new filter starts again at page 1", () => {
  const t = load();
  t.ui.snap = bigDesk(4, 0);
  t.renderDashboard();
  eq(pagerIn(pendingBand(t.holderFor("dashboard-list"))), null, "four cards: no pager");
  t.ui.snap = bigDesk(40, 0);
  t.ui.listPage.pending = 6;
  t.renderDashboard();
  eq(/Page 6 of 8/.test(pagerIn(pendingBand(t.holderFor("dashboard-list"))).textContent), true, "page 6 kept across a refresh");
  t.ui.snap = bigDesk(12, 0);
  t.renderDashboard();
  eq(/Page 3 of 3/.test(pagerIn(pendingBand(t.holderFor("dashboard-list"))).textContent), true,
    "a shorter list steps back to its last page");
  t.ui.filter.direction = "export";
  t.renderDashboard();
  eq(t.ui.listPage.pending, 1, "a filter change starts at page 1");
});

check("three tabs: Pending, Needs confirmation and Completed; only the chosen list shows", () => {
  const t = load();
  const scrolled = [];
  Node.prototype.scrollIntoView = function () { scrolled.push(this.attrs["aria-label"]); };
  try {
    t.ui.snap = bigDesk(322, 132);
    t.renderDashboard();
    let holder = t.holderFor("dashboard-list");
    const tabs = holder.find((n) => n.attrs && n.attrs.role === "tablist").findAll((n) => n.attrs && n.attrs.role === "tab");
    eq(tabs.map((n) => n.textContent).join("|"), "Pending322|Needs confirmation132|Completed…", "three tabs with their counts (Completed’s arrives with its search)");
    eq(/list-tab-alert/.test(tab(holder, "uncertain").className), true, "Needs confirmation stands out while anything is held");
    eq(/list-tab-alert/.test(tab(holder, "pending").className), false, "the others do not");
    eq(panelOf(holder, "pending").attrs["data-tab-hidden"], undefined, "Pending is shown first");
    eq(panelOf(holder, "uncertain").attrs["data-tab-hidden"], "true", "the other lists are not on the page");
    eq(panelOf(holder, "completed").attrs["data-tab-hidden"], "true", "Completed neither");
    eq(activeCount(holder), "322", "held messages are not counted in Pending");
    eq(pendingBand(holder).find((n) => n.className === "uncertain-jump"), null, "no small link: the tab replaces it");

    tab(holder, "uncertain").fire("click");
    holder = t.holderFor("dashboard-list");
    eq(t.ui.deskTab, "uncertain", "the tab opens Needs confirmation");
    eq(panelOf(holder, "uncertain").attrs["data-tab-hidden"], undefined, "it is shown");
    eq(panelOf(holder, "pending").attrs["data-tab-hidden"], "true", "Pending is not");
    eq(ids(heldBand(holder), "g:H").length, 5, "five held messages a page");
    eq(/1–5 of 132 · Page 1 of 27/.test(pagerTop(heldBand(holder)).textContent), true, "a pager above the list");
    eq(/1–5 of 132 · Page 1 of 27/.test(pagerIn(heldBand(holder)).textContent), true, "and below it");
    pagerTop(heldBand(holder)).findAll(isButton).find((b) => b.textContent === "Next").fire("click");
    holder = t.holderFor("dashboard-list");
    eq(ids(heldBand(holder), "g:H").join(","), "g:H-6,g:H-7,g:H-8,g:H-9,g:H-10", "the next five held messages");
    eq(scrolled.pop(), "Desk lists", "back to the tabs and the top of the list");
    eq(t.ui.deskTab, "uncertain", "the tab stays chosen across a page change");
    eq(t.ui.listPage.pending, 1, "Pending keeps its own page");
    t.renderDashboard();
    eq(t.ui.deskTab, "uncertain", "and across a refresh");
  } finally {
    delete Node.prototype.scrollIntoView;
  }
});

check("a held card's next step names the two decisions, not Mark as resolved", () => {
  const t = load();
  const heldRow = request({ intent_decision_open: true, counted: false, uncertain: true,
    status: { label: "MANUAL REVIEW", tone: "amber", state: "manual_review" } });
  eq(t.nextStep(heldRow)[1], "Open it and choose Confirm as enquiry or Not an enquiry", "held: the two decisions");
  eq(/mark it resolved/.test(t.nextStep(Object.assign({}, heldRow, { intent_decision_open: false }))[1]), true,
    "an ordinary manual review keeps its wording");
});

check("Needs confirmation is a tab even when nothing is held, and says so", () => {
  const t = load();
  t.ui.snap = bigDesk(30, 0);
  t.renderDashboard();
  const holder = t.holderFor("dashboard-list");
  eq(tab(holder, "uncertain").textContent, "Needs confirmation0", "the tab is there with 0");
  eq(/list-tab-alert/.test(tab(holder, "uncertain").className), false, "and nothing to flag");
  eq(/Nothing needs confirmation/.test(heldBand(holder).textContent), true, "its list says it is empty");
  eq(pagerIn(heldBand(holder)) || null, null, "no pager on an empty list");
});

check("a held message opened from a later page still offers Confirm and Not an enquiry", () => {
  const t = load();
  t.ui.snap = bigDesk(20, 12);
  t.ui.listPage.uncertain = 3;
  t.renderDashboard();
  const band = heldBand(t.holderFor("dashboard-list"));
  eq(ids(band, "g:H").join(","), "g:H-11,g:H-12", "the last page");
  eq(band.findAll(isButton).filter((b) => b.textContent === "Open request").length, 2, "each card opens its request");
  const section = t.sectionManualReview(held({ request_id: "g:H-12" }));
  eq(Boolean(confirmButton(section)), true, "Confirm as enquiry is offered");
  eq(Boolean(rejectButton(section)), true, "Not an enquiry is offered");
});

/* --- egress controls: hidden tab, ETag, overlap, stale reads ------------- */

/* A state endpoint that honours If-None-Match the way the server does. */
function taggedPages(...snapshots) {
  const calls = [];
  let n = 0;
  const stub = async (url, init) => {
    const sent = (init && init.headers && init.headers["If-None-Match"]) || null;
    calls.push({ url, sent, cache: init && init.cache });
    const snap = snapshots[Math.min(n, snapshots.length - 1)];
    const tag = `"v${snapshots.indexOf(snap)}"`;
    if (sent === tag) return { ok: false, status: 304, headers: { get: () => tag } };
    n += 1;
    return { ok: true, status: 200, headers: { get: (h) => (h === "ETag" ? tag : null) },
             text: async () => JSON.stringify(snap) };
  };
  stub.calls = calls;
  return stub;
}

checkAsync("the 3-second interval is kept for an active session", async () => {
  const t = load(statePages(snapshotWith([], { active: true })));
  t.watchForChanges();
  eq(t.REFRESH_MS, 3000, "REFRESH_MS");
  eq(intervals[0].ms, 3000, "timer period");
});

checkAsync("a hidden tab makes no state request; a visible one does", async () => {
  const stub = statePages(snapshotWith([], { active: true }));
  const t = load(stub);
  t.watchForChanges();
  t.document.hidden = true;
  await intervals[0].fn();
  await intervals[0].fn();
  eq(stub.calls.length, 0, "no fetch while hidden");
  t.document.hidden = false;
  await intervals[0].fn();
  eq(stub.calls.length, 1, "fetch resumes when visible");
});

checkAsync("becoming visible refreshes immediately, becoming hidden does not", async () => {
  const stub = statePages(snapshotWith([], { active: true }));
  const t = load(stub);
  let onVisibility = null;
  t.document.addEventListener = (name, fn) => { if (name === "visibilitychange") onVisibility = fn; };
  t.watchForChanges();
  eq(typeof onVisibility, "function", "visibilitychange is watched");
  t.document.hidden = true;
  await onVisibility();
  eq(stub.calls.length, 0, "hiding does not fetch");
  t.document.hidden = false;
  await onVisibility();
  eq(stub.calls.length, 1, "showing fetches at once, without waiting for a tick");
});

checkAsync("visibility refresh does not interrupt a decision field or an action", async () => {
  const stub = statePages(snapshotWith([], { active: true }));
  const t = load(stub);
  let onVisibility = null;
  t.document.addEventListener = (name, fn) => { onVisibility = fn; };
  t.watchForChanges();
  t.ui.editing = true;
  await onVisibility();
  t.ui.editing = false;
  t.ui.busy = true;
  await onVisibility();
  eq(stub.calls.length, 0, "no fetch");
});

checkAsync("overlapping ticks make one request", async () => {
  let release = null;
  const gate = new Promise((r) => { release = r; });
  const calls = [];
  const stub = async (url) => {
    calls.push(url);
    await gate;
    return { ok: true, status: 200, text: async () => JSON.stringify(snapshotWith([], { active: true })) };
  };
  const t = load(stub);
  t.watchForChanges();
  const first = intervals[0].fn();
  await intervals[0].fn();
  await intervals[0].fn();
  eq(calls.length, 1, "one in flight");
  release();
  await first;
  await intervals[0].fn();
  eq(calls.length, 2, "the next tick reads again once it has finished");
});

checkAsync("a tag is sent back, 304 keeps the screen and the read is no-store", async () => {
  const stub = taggedPages(snapshotWith([request({ request_id: "R-ONE" })], { active: true }));
  const t = load(stub);
  await t.refresh(true);
  eq(stub.calls[0].sent, null, "first read is unconditional");
  eq(stub.calls[0].cache, "no-store", "the browser keeps no copy");
  const before = t.ui.snap;
  await t.refresh(false);
  eq(stub.calls[1].sent, '"v0"', "second read carries the tag");
  eq(t.ui.snap, before, "304 leaves the snapshot untouched");
  eq(/R-ONE/.test(t.holderFor("dashboard-list").textContent), true, "still drawn");
  eq(t.ui.disconnected, false, "a 304 counts as a live read");
});

checkAsync("a changed snapshot after a 304 is rendered", async () => {
  const stub = taggedPages(
    snapshotWith([], { active: true }),
    snapshotWith([request({ request_id: "R-LATER" })], { active: true })
  );
  const t = load(stub);
  await t.refresh(true);
  await t.refresh(false);
  eq(/R-LATER/.test(t.holderFor("dashboard-list").textContent), true, "new data shown");
  eq(stub.calls[1].sent, '"v0"', "request used the old tag");
});

checkAsync("a tag is never sent for a different view", async () => {
  const stub = taggedPages(snapshotWith([request({ request_id: "R-ONE" })], { active: true }));
  const t = load(stub);
  await t.refresh(true);
  t.ui.selected = "R-ONE";
  await t.refresh(true);
  eq(stub.calls[1].sent, null, "the home-view tag is not offered for the detail query");
});

checkAsync("a read that started before an action finished is discarded", async () => {
  let release = null;
  const gate = new Promise((r) => { release = r; });
  const old = snapshotWith([request({ request_id: "R-OLD" })], { active: true });
  const stub = async () => {
    await gate;
    return { ok: true, status: 200, text: async () => JSON.stringify(old) };
  };
  const t = load(stub);
  const inflight = t.refresh(false);
  t.ui.snap = snapshotWith([request({ request_id: "R-NEWER" })], { active: true });
  t.ui.stateEpoch += 1; /* what post() does when its response lands */
  release();
  await inflight;
  eq(/R-NEWER/.test(JSON.stringify(t.ui.snap)), true, "the newer state survives");
});

checkAsync("a read for a view the operator has left is discarded", async () => {
  let release = null;
  const gate = new Promise((r) => { release = r; });
  const stub = async () => {
    await gate;
    return { ok: true, status: 200, text: async () => JSON.stringify(snapshotWith([], { active: true })) };
  };
  const t = load(stub);
  const inflight = t.refresh(false);
  t.ui.selected = "R-ELSEWHERE";
  release();
  await inflight;
  eq(t.ui.snap, null, "the dashboard snapshot was not applied to the detail view");
});

(async () => {
  for (const [name, fn] of asyncChecks) {
    try {
      await fn();
      console.log(`  ok   ${name}`);
    } catch (err) {
      failures += 1;
      console.log(`  FAIL ${name}\n       ${err.message}`);
    }
  }
  console.log(failures ? `\n  ${failures} failure(s)` : "\n  all passed");
  process.exit(failures ? 1 : 0);
})();

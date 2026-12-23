/* Translog Express — live view over the real Gmail workflow.
 *
 * Rendering rules, the same strict ones the scripted POC follows:
 *  - every node is built with createElement/textContent — no innerHTML, ever;
 *  - the only network calls are same-origin /api/live/state, /api/live/archive (POST)
 *    (a read-only search over every request the desk has ever held) and
 *    /api/live/<action>;
 *  - the browser holds presentation state only (which view is open, what the
 *    approver typed). Every business fact comes from the server snapshot.
 *
 * Nothing here decides anything. APPROVE and DECLINE post one explicit choice
 * and a name; the server-side QuotationStage is what sends or does not send.
 */
"use strict";

const ui = {
  /* The original customer message behind the open held request. In memory only: never written to
     browser storage or the URL, fetched once per open request (not on the refresh tick). */
  original: null,
  snap: null,
  snapKey: null,
  view: "dashboard",
  selected: null,
  approver: "",
  declineReason: "",
  /* The rate option ("fastest" / "cheapest") the operator picked on each
     approval card, by reference. Kept here because the card is rebuilt on every
     refresh; absent means the server's recommended option. */
  rateOption: {},
  /* Per card (by reference): the optional notes being written, the last email
     preview fetched, and which airline-and-price families are expanded. Kept on
     `ui` because every refresh rebuilds the card. */
  clientNote: {},
  internalNote: {},
  preview: {},
  /* The client email as the operator rewrote it in the preview, per card:
     { key: the rate it was written for, text }. Sent verbatim on APPROVE. */
  editedBody: {},
  /* A clarification draft as the operator rewrote it, per request:
     { key: the composed draft it was written over, text }. */
  editedDraft: {},
  /* A manual email the operator is composing on a manual-review case, per
     request: { subject, body }. Kept on `ui` so the auto-refresh and a failed
     send both rebuild the card without discarding the draft. */
  manualEmail: {},
  /* "Mark as unresolved": the completed card whose confirmation is open, and
     the reason being typed, kept here because every refresh rebuilds cards. */
  unresolving: null,
  rejecting: null,
  unresolveReason: "",
  /* Below the two-column width the desk shows one list at a time, chosen by
     tabs; and on a phone the filter panel folds behind a Filters button. */
  deskTab: "pending",
  /* The page each on-desk list is showing, five cards at a time like Completed.
     A view setting only: it reads the snapshot and changes nothing. `listKey`
     is what the lists were filtered by, so a new filter starts again at page 1. */
  listPage: { pending: 1, uncertain: 1 },
  listKey: null,
  listScroll: null,
  filtersOpen: false,
  expandedFamilies: {},
  busy: false,
  busyLabel: null,
  refreshing: false,
  stateEpoch: 0,
  etag: null,
  etagQuery: null,
  refreshAgain: false,
  editing: false,
  error: null,
  /* The last read of the desk server failed. What is on screen is then the last
     update that did arrive, and is shown as stale rather than as current. */
  disconnected: false,
  lastUpdatedAt: null,
  /* The reason typed into the Pause automation control. Kept here because the
     dashboard is rebuilt on every state change. */
  pauseReason: "",
  /* Whether the open request was reached from Past requests. Sent on every
     read and action while it is open: a settled request past its History
     window is only served with this flag, so one poll without it would clear
     the detail from under the reader. */
  archived: false,
  /* The Past requests panel: what was asked and what came back. On `ui`
     because the dashboard is rebuilt on every state change and the results
     must survive that, and a trip into a request and back. `groups` is the
     server's list of outcomes with a count each; `countsKey` is the desk
     totals the last search was run against, so a request that settles
     refreshes the list without the operator asking. */
  /* What the operator is filtering by: one value per group, or none. Shared
     by the Pending band and the Completed panel, so a click on Import shows
     the import requests in both, segregated as pending and completed. */
  filter: { bucket: null, direction: null, mode: null, load: null, outcome: null, handler: null, account: null },
  mailboxPending: null,
  /* Which facet columns show their zero rows too. */
  facetsOpen: {},
  archive: {
    /* `text` is being typed; `query` is what was last searched for. A refresh
       the desk triggers on its own re-runs `query`, never a half-typed word. */
    text: "", query: "", period: "all",
    items: [], groups: [], total: null, page: 1,
    loading: false, again: null, error: null, countsKey: null,
  },
};

/* The live approver field's re-sync, if a decision field is on screen. The
   refresh tick calls it so a name that reached the DOM with no input event —
   browser autofill, a password manager, any programmatic fill — is still read
   back into the model and stops leaving the decision button wrongly disabled. */
let syncApprover = null;

/* An action — approving a clarification, deciding a quotation — sends a real
   email, so it can legitimately take a while. Without a ceiling a stalled
   request leaves the page waiting forever with no way to tell that from slow. */
const POLL_TIMEOUT_MS = 180000;

/* How often the page asks the server what it knows. This is a read of state
   the server already holds — the mailbox itself is read by the server's own
   poller — so it is cheap, and it is the whole of "the dashboard updates by
   itself": a new enquiry, a finished extraction, a merged reply and a selected
   rate all arrive through it with nothing to click. */
const REFRESH_MS = 3000;

/* ------------------------------------------------------------- utilities */

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [key, value] of Object.entries(attrs)) {
      if (value == null) continue;
      if (key === "class") node.className = value;
      else if (key === "onClick") node.addEventListener("click", value);
      else if (key === "onInput") node.addEventListener("input", value);
      else if (key === "onFocus") node.addEventListener("focus", value);
      else if (key === "onBlur") node.addEventListener("blur", value);
      else if (key === "onChange") node.addEventListener("change", value);
      else if (key === "onKeydown") node.addEventListener("keydown", value);
      else node.setAttribute(key, value);
    }
  }
  const append = (child) => {
    if (child == null || child === false) return;
    if (Array.isArray(child)) child.forEach(append);
    else if (child instanceof Node) node.appendChild(child);
    else node.appendChild(document.createTextNode(String(child)));
  };
  children.forEach(append);
  return node;
}

/* Every time in this interface is shown in IST, because that is where the
   demonstration happens and a mixture of zones is the fastest way to make a
   real timestamp look wrong. The server sends ISO-8601 with an offset; the
   conversion is entirely here, so nothing on the backend depends on a zone. */
const IST = "Asia/Kolkata";

function fmtDate(iso) {
  if (!iso) return null;
  const when = new Date(iso);
  if (Number.isNaN(when.getTime())) return null;
  return when.toLocaleDateString("en-GB", {
    timeZone: IST, day: "2-digit", month: "short", year: "numeric",
  });
}

function fmtTime(iso) {
  if (!iso) return null;
  const when = new Date(iso);
  if (Number.isNaN(when.getTime())) return null;
  const clock = when.toLocaleTimeString("en-US", {
    timeZone: IST, hour: "2-digit", minute: "2-digit", hour12: true,
  });
  return `${clock} IST`;
}

/* "29 Aug 2026, 03:42 PM IST" — one line, for inline use. */
function fmtStamp(iso) {
  const date = fmtDate(iso);
  return date ? `${date}, ${fmtTime(iso)}` : null;
}

function pill(text, tone) {
  return el("span", { class: `pill pill-${tone}` }, text);
}

/* The Gmail mailbox a request arrived on — the "source account". Rendered only
   when the snapshot carries an `account`, which the server sets solely in
   multi-account mode: a single-account snapshot has no `account`, so the badge
   never appears and that view is unchanged. The identity comes from the session
   that owns the request (its namespaced id), never from anything the operator
   typed, so it cannot be spoofed from the page. */
function mailboxTag(account) {
  if (!account) return null;
  return el("span", { class: "mailbox-tag", title: `Source mailbox: ${account}` },
    el("span", { class: "mailbox-tag-key" }, "Mailbox"),
    el("span", { class: "mailbox-tag-id" }, account));
}

function card(headChildren, ...body) {
  return el(
    "article",
    { class: "card" },
    el("div", { class: "card-head" }, ...headChildren),
    el("div", { class: "card-body" }, ...body)
  );
}

function kv(rows) {
  return el(
    "dl",
    { class: "kv" },
    ...rows.flatMap(([label, value]) => [
      el("dt", null, label),
      el("dd", null, value == null || value === "" ? "—" : value),
    ])
  );
}

/* Whether a decision may be taken right now. One predicate, so the button's
   initial state and its state after every keystroke are decided by the same
   rule and cannot drift apart. */
function historicalReadOnly() {
  return Boolean(ui.snap && ((ui.snap.history_availability && ui.snap.history_availability.read_only)
    || (ui.snap.selected && ui.snap.selected.read_only)));
}

function canDecide() {
  return !historicalReadOnly() && document.body.dataset.maintenance !== "true" && !ui.busy && ui.approver.trim().length > 0;
}

/* The approver field, and the controls whose availability depends on it.

   Re-rendering on every keystroke would rebuild the input and throw the caret
   away mid-word, which is why the handler originally did not do it — but then
   nothing recomputed the buttons either, so a typed name never enabled
   anything and the button stayed disabled forever. Updating the dependent
   controls directly is what makes both true at once: the field keeps focus,
   and the buttons track what is actually in it. */
function approverField(...dependents) {
  let field;
  const applyDisabled = () => dependents.forEach((control) => {
    control.disabled = !canDecide();
  });
  /* Read the live DOM value back into the model. Typing arrives through
     `onInput` with the event's value, but a value can also reach the field with
     no input event at all — browser autofill, a password manager, any
     programmatic fill — which used to leave `ui.approver` empty and the button
     wrongly disabled even though the name was visibly in the field. `change`,
     `blur` and the refresh tick call this, so the model can never stay staler
     than the field the operator is looking at. */
  const resyncFromDom = () => {
    ui.approver = field.value;
    applyDisabled();
  };
  /* The auto-refresh rebuilds this view, and rebuilding an input the operator
     is typing into takes the caret with it. So the field says when it is in
     use and the refresh loop leaves the page alone until it is not. */
  field = el("input", {
    class: "approver-input",
    type: "text",
    value: ui.approver,
    placeholder: "Your name, for the record",
    /* Selecting the remembered name on focus means typing replaces it rather
       than appending to it (a live test recorded "Claude testClaude test"). */
    onFocus: (event) => {
      ui.editing = true;
      if (event && event.target && typeof event.target.select === "function") event.target.select();
    },
    onBlur: () => { ui.editing = false; resyncFromDom(); },
    onInput: (event) => {
      ui.approver = event.target.value;
      ui.editing = true;
      applyDisabled();
    },
  });
  field.addEventListener("change", resyncFromDom);
  syncApprover = resyncFromDom;
  applyDisabled();
  return field;
}

function button(label, kind, onClick, disabled) {
  return el("button", { class: `btn btn-${kind}`, type: "button", onClick, disabled: disabled ? "disabled" : null }, label);
}

/* The simulated-rate disclosure. Rendered wherever a simulated figure is,
   never once at the top of the page: an approver looking at a price must see
   it beside the price. */
function simBanner(rates) {
  if (!rates || !rates.simulated || !rates.banner) return null;
  return el(
    "p",
    { class: "sim-banner" },
    rates.banner,
    el("span", { class: "sub" }, "These figures were generated by a demo rate simulator. No rate provider was contacted and this is not a commercial offer.")
  );
}

/* ---------------------------------------------------------------- network */

/* Reads the server's state and redraws only when it actually differs.
 *
 * The comparison is not an optimisation. This runs every few seconds, and a
 * redraw replaces every node on the page: without it an open <details>, a
 * scroll position and any hover would be thrown away on a timer, and the
 * screen would read as flickering rather than as live. `force` is for the
 * moments where the same bytes must still be re-rendered — switching between
 * the dashboard and a request. */
async function refresh(force) {
  if (ui.refreshing) {
    /* One read at a time. A *forced* one is a view change rather than a poll,
       though, so it is queued instead of dropped: a read can sit behind a
       mailbox poll holding the server's lock for a long time, and a click
       discarded in that window would leave the operator looking at the screen
       they clicked away from with no way to tell why. */
    if (force) ui.refreshAgain = true;
    return;
  }
  ui.refreshing = true;
  try {
    await readAndRender(force);
  } finally {
    ui.refreshing = false;
  }
  if (ui.refreshAgain) {
    ui.refreshAgain = false;
    await refresh(true);
  }
}

/* What counts as "the state changed", with the liveness clock taken out of it.
 *
 * The server stamps every poll with the time it read the mailbox, so the raw
 * payload differs on every single tick — comparing it whole would rebuild the
 * page every few seconds forever, which is the thing the comparison exists to
 * prevent. It is not a cosmetic difference: a rebuild throws away open folds
 * and scroll position, and a click landing on a node that is being replaced
 * does nothing at all. */
function stateKey(snap) {
  return JSON.stringify({ ...snap, poll: { ...snap.poll, last_checked_at: null } });
}

function currentStateQuery() {
  const params = [];
  if (ui.selected) params.push(`request_id=${encodeURIComponent(ui.selected)}`);
  if (ui.selected && ui.archived) params.push("archived=1");
  return params.length ? `?${params.join("&")}` : "";
}

async function readAndRender(force) {
  const query = currentStateQuery();
  let text = null;
  /* A read is only applied if nothing newer has landed since it started: an
     action's own response (stateEpoch) or a different view (query) makes it
     stale, and a stale snapshot must never overwrite the fresher one. */
  const epoch = ui.stateEpoch;
  /* The tag belongs to one query on one page load, held in memory only. */
  const headers = ui.etag && ui.etagQuery === query ? { "If-None-Match": ui.etag } : {};
  try {
    const response = await fetch(`/api/live/state${query}`, { headers, cache: "no-store" });
    if (response.status === 401) {
      ui.etag = null;
      /* The session has expired or is absent. There is no browser popup any
         more — the desk sends the operator to its own sign-in page. */
      window.location.assign("/login");
      return;
    }
    if (response.status === 503) {
      const failure = await response.json();
      if (failure.mailbox_unavailable) {
        ui.snap = null;
        ui.etag = null;
        document.getElementById("loading-msg").hidden = true;
        document.getElementById("page-head").hidden = true;
        document.getElementById("dashboard-list").textContent = failure.error;
        document.getElementById("view-detail").hidden = true;
        document.getElementById("view-dashboard").hidden = false;
        document.getElementById("live-label").textContent = "Mailbox temporarily unavailable";
        return;
      }
    }
    if (response.status === 304 && ui.snap && ui.etagQuery === query) {
      /* Unchanged since the tag was issued: keep what is on screen. */
      if (epoch !== ui.stateEpoch) return;
      const wasDown = ui.disconnected;
      ui.disconnected = false;
      ui.lastUpdatedAt = new Date().toISOString();
      if (force || wasDown) render();
      else renderConnection();
      return;
    }
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    text = await response.text();
    const tag = response.headers && response.headers.get ? response.headers.get("ETag") : null;
    if (epoch === ui.stateEpoch) {
      ui.etag = tag;
      ui.etagQuery = tag ? query : null;
    }
  } catch (err) {
    /* The page could not reach the desk server — a restart, a deploy, a lost
       network. Nothing on screen is removed: it is marked as the last update
       that arrived, and the header stops claiming the desk is live. */
    ui.disconnected = true;
    renderConnection();
    return;
  }

  if (epoch !== ui.stateEpoch || currentStateQuery() !== query) {
    ui.etag = null;
    return;
  }
  const reconnected = ui.disconnected;
  ui.disconnected = false;
  ui.snap = JSON.parse(text);
  ui.lastUpdatedAt = new Date().toISOString();
  const key = stateKey(ui.snap);
  if (force || reconnected || key !== ui.snapKey) {
    ui.snapKey = key;
    render();
  } else {
    /* Nothing happened, so nothing is redrawn — but the indicator still has to
       track the mailbox, or a poll that started failing would go unreported
       until something else changed. Written straight into the header rather
       than through a render. */
    renderConnection();
  }
}

/* The loop that makes the page live. Two things pause it and neither can stop
   it: an action already in flight (its own response is the newer state), and
   an operator typing their name into a decision field. */
function watchForChanges() {
  /* The tick returns the refresh rather than firing and forgetting it, so a
     caller — a test, today — can wait for the redraw it caused instead of
     guessing how long one takes. */
  setInterval(() => {
    /* A hidden tab is not looking: no request, no egress. */
    if (document.hidden || ui.busy || ui.editing) return null;
    /* Catch a name that reached the field with no input event (autofill) even
       when nothing else changed and the view is therefore not rebuilt. */
    if (syncApprover && ui.view === "detail") syncApprover();
    return refresh(false);
  }, REFRESH_MS);
  /* Back in view: catch up now rather than waiting for the next tick. The
     overlap guard in refresh() drops it if a read is already in flight. */
  document.addEventListener("visibilitychange", () => {
    if (document.hidden || ui.busy || ui.editing) return null;
    return refresh(false);
  });
}

async function post(action, body, label, requestId = ui.selected) {
  if (document.body.dataset.maintenance === "true" || historicalReadOnly()) {
    ui.error = "Read-only records. Operational actions are paused.";
    render();
    return;
  }
  if (ui.busy) return;
  /* The click took the name; nobody is typing any more. Cleared here as well
     as on blur, because this view is about to be rebuilt — the field the blur
     would have come from will not exist, and a flag left set would pause the
     automatic refresh for the rest of the session. */
  ui.editing = false;
  ui.busy = true;
  ui.busyLabel = label || "Working…";
  ui.error = null;
  render();

  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), POLL_TIMEOUT_MS);
  try {
    const response = await fetch(`/api/live/${action}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...body, request_id: requestId, ...(ui.archived ? { archived: true } : {}) }),
      signal: abort.signal,
    });
    if (response.status === 401) {
      window.location.assign("/login");
      return;
    }
    const payload = await response.json();
    if (!response.ok) {
      ui.error = payload.error || `Action failed (HTTP ${response.status})`;
    } else {
      ui.snap = payload;
      ui.stateEpoch += 1;
      ui.etag = null;
      ui.error = null;
    }
  } catch (err) {
    ui.error =
      err && err.name === "AbortError"
        ? "The server took too long to answer. It may still be working — the page will show the result as soon as it does."
        : "The Quotation Desk server did not respond. Check the request before trying again — the action may or may not have gone through.";
  }
  clearTimeout(timer);
  ui.busy = false;
  ui.busyLabel = null;
  /* The action replaced the snapshot with its own response. Recorded as the
     new baseline so the next tick does not redraw over the result the operator
     is reading. */
  ui.snapKey = ui.snap ? stateKey(ui.snap) : null;
  render();
}

/* -------------------------------------------------------------- dashboard */

/* Whether the desk is watching the mailbox — the only status the page shows.
 *
 * Counts, poll timings and internal processing state are the machinery and
 * belong in the log, not on an operator's screen. What does belong is the one
 * fact they cannot otherwise know: that mail is being picked up. It turns
 * amber when the background poll is failing, so a dashboard that has silently
 * stopped receiving work does not look like a quiet morning. The time of the
 * last successful read is the tooltip — available when questioned, not text
 * on the page. */
function renderLiveIndicator() {
  const indicator = document.getElementById("live-indicator");
  if (ui.disconnected) {
    indicator.className = "live live-stalled";
    document.getElementById("live-label").textContent = "Disconnected";
    indicator.setAttribute("title", "The Quotation Desk server could not be reached. Retrying automatically.");
    return;
  }
  if (!ui.snap) return;
  if (document.body.dataset.maintenance === "true" || ui.snap.history_availability?.read_only) {
    indicator.className = "live live-stalled";
    document.getElementById("live-label").textContent = "Maintenance";
    indicator.setAttribute("title", "Saved Redis records. Gmail is disconnected; no new mail is being read.");
    return;
  }
  /* A paused desk is the one state that outranks the mailbox: nothing is being
     picked up by design, and the label must not read "Live". */
  const automation = ui.snap.automation;
  if (automation && automation.state !== "running") {
    const paused = automation.state === "paused";
    const when = fmtStamp(automation.at);
    indicator.className = paused ? "live live-paused" : "live live-stalled";
    document.getElementById("live-label").textContent =
      paused ? "Paused" : "Automation status unknown";
    indicator.setAttribute(
      "title",
      paused
        ? `Automation paused by ${automation.by || "an operator"}${when ? ` at ${when}` : ""}` +
          `${automation.reason ? `: ${automation.reason}` : ""}. Nothing automated runs until it is resumed.`
        : "The shared automation state could not be read; nothing automated runs until it can be."
    );
    return;
  }
  const poll = ui.snap.poll || {};
  const failing = Boolean(poll.error);
  const syncing = poll.last_checked_at === null;
  /* A revoked mailbox grant is not "reconnecting": it stays down until someone
     re-authorises it, so the label says so and names the mailbox. */
  const problems = poll.mailbox_problems || [];
  const revoked = problems.filter((p) => p.needs_reauth);
  const named = (list) => list.map((p) => p.address || p.account || "a mailbox").join(", ");
  /* Reading, but not keeping up: a backlog being worked through, or mail with
     no durable record holding the checkpoint back. Not a failure, and not "Live". */
  const slow = problems.filter((p) => p.health === "backlog" || p.health === "limited_progress");
  indicator.className = failing || (slow.length && !revoked.length) ? "live live-stalled" : "live";
  document.getElementById("live-label").textContent =
    revoked.length ? "Mailbox down" : failing ? "Reconnecting" : slow.length ? "Catching up" : syncing ? "Syncing mail" : "Live";
  const checked = fmtStamp(poll.last_checked_at);
  indicator.setAttribute(
    "title",
    revoked.length
      ? `Not reading ${named(revoked)}: Google revoked its access. It will not recover until it is re-authorised.`
      : failing
      ? `${problems.length ? named(problems) : "The mailbox"} could not be reached on the last attempt. Retrying automatically.`
      : slow.length
        ? `${named(slow)} is reading but not yet caught up. New mail is still being read.`
        : checked
        ? `Mailbox last checked ${checked}`
        : syncing ? "Showing saved requests while the mailbox syncs" : "Watching the mailbox"
  );
}

/* Whether what is on screen is current. When the last read failed, a banner at
   the top says so — with the time of the last update that did arrive — and
   both views are dimmed, so nobody acts on a request list that has stopped
   moving believing it is live. Cleared by the next read that succeeds. */
function renderConnection() {
  const banner = document.getElementById("load-error");
  const stale = ui.disconnected && Boolean(ui.snap);
  banner.hidden = !ui.disconnected;
  if (ui.disconnected) {
    const since = (fmtStamp(ui.lastUpdatedAt) || "").replace(/ /g, "\u00A0");
    banner.textContent = stale
      ? `⚠ Can’t reach the Quotation Desk server — retrying automatically. ` +
        `What is shown below is from the last successful update${since ? ` (${since})` : ""} and may be out of date.`
      : "⚠ Can’t reach the Quotation Desk server — retrying automatically.";
  } else {
    banner.textContent = "";
  }
  document.getElementById("view-dashboard").className = stale ? "is-stale" : "";
  document.getElementById("view-detail").className = stale ? "is-stale" : "";
  renderLiveIndicator();
}

/* Nothing has arrived yet. Deliberately almost empty: a dashboard with no work
   on it should look like a desk that is ready, not like a screen that failed
   to load. */
function emptyState() {
  return el("div", { class: "empty" },
    el("span", { class: "empty-icon", "aria-hidden": "true" }, "\u2709"),
    el("h1", { class: "empty-title" }, ui.snap?.history_availability?.read_only ? "No historical enquiries in this view" : "Waiting for new enquiry"),
    el("p", { class: "empty-sub" }, ui.snap?.history_availability?.read_only ? "Use Completed and the existing filters to review saved records." : "New enquiries will appear here automatically."));
}

function renderDashboard() {
  const snap = ui.snap;
  const holder = document.getElementById("dashboard-list");
  renderLiveIndicator();

  /* The page title is for a page with something on it. The empty state carries
     its own heading and reads better without a second one above it. */
  document.getElementById("page-head").hidden = !snap.requests.length;

  /* A mailbox that stopped being read is the one fault an empty or quiet desk
     hides, so it is said at the top of the page, not only in a tooltip. */
  const history = snap.history_availability;
  const coverage = snap.admin_summary?.history_availability || history;
  const maintenance = document.body.dataset.maintenance === "true" || Boolean(history?.read_only);
  const notice = document.getElementById("maintenance-notice");
  if (maintenance) {
    const incomplete = coverage && coverage.complete === false;
    notice.replaceChildren(el("div", { class: "banner banner-amber maintenance-banner", role: "status" },
      el("strong", null, "Maintenance mode"),
      el("span", null, "Historical records are available. Gmail processing and email delivery are paused."),
      incomplete ? el("span", { class: "maintenance-warning" },
        "Some history is unavailable or incomplete. Totals cover readable records only." +
        (coverage.mailboxes || []).filter((m) => m.complete === false).map((m) =>
          ` ${m.address || m.account}: ${(m.problems || []).join("; ")}.`).join("")) : null));
  } else {
    notice.replaceChildren();
  }
  const historyNotice = history && document.body.dataset.maintenance === "true" ? el("div", { class: "banner banner-amber", role: "status" },
    history.read_only ? "Historical records · Gmail disconnected" : "Stored history and live mailboxes",
    el("span", { class: "sub" },
      "Historical viewing does not read Gmail or process enquiries. " +
      (coverage.complete ? "All configured durable collections are available." :
        "Some history is unavailable or incomplete. Totals cover readable records only.") +
      (coverage.mailboxes || []).filter((m) => !m.complete).map((m) =>
        ` ${m.address || m.account}: ${(m.problems || []).join("; ")}.`).join(""))) : null;
  const mailboxDown = maintenance ? null : mailboxDownBanner(snap.poll);
  /* The system-wide pause: its status and the one control that changes it. First
     on the page in every case, because a paused desk looks exactly like a quiet
     one otherwise. */
  const automation = maintenance ? null : automationPanel(snap.automation);

  /* The desk's totals and their bifurcation, over every enquiry the desk holds
     (not only the ones listed below). Null on an older server or an empty desk. */
  const totals = deskCounts(snap.counts);
  /* The filters apply to both lists, with a received period for Completed. */
  const adminSummary = snap.is_admin ? snap.admin_summary : null;
  const bar = filterBar(snap.counts, adminSummary);

  /* Every request the desk has ever held, grouped by how it ended, filtered by
     the same bar. Always on the page, an empty desk included: that is exactly
     when somebody asks about an old one. It searches itself the first time and
     again whenever the desk's totals move, which is when something ended. */
  const archive = archivePanel();
  const countsKey = snap.counts ? JSON.stringify([snap.counts, adminSummary,
    (snap.history || []).map((r) => [r.request_id, r.has_final_reply])]) : null;
  const unanswered = ui.archive.total === null && !ui.archive.error;
  if (unanswered || countsKey !== ui.archive.countsKey) {
    ui.archive.countsKey = countsKey;
    loadArchive(ui.archive.page);
  }

  /* Only Translog quotation requests and replies to them reach here — unrelated
     mail is filtered out at the ingestion/routing boundary (see
     pipeline/inbound.py and clarification_loop.py) and never becomes a request,
     so there is no "Other messages" group to render. The `is_enquiry` filter is
     kept as a defensive belt: should anything non-enquiry ever slip through, it
     is dropped from the view rather than exposed as a raw Gmail message. */
  const enquiries = snap.requests.filter((r) => isCounted(r) || isUncertain(r));
  const shown = enquiries.filter(matchesFilter);
  const filtering = isFiltering();
  /* The Pending number counts what the Pending tile counts (the server's
     counts_as_enquiry, one copy per enquiry across mailboxes). Correspondence a
     person must confirm first is listed in its own group below and is not
     counted, so it can neither hide a possible enquiry nor inflate the tile. */
  const pendingRows = enquiries.filter(isCounted);
  const pendingShown = shown.filter(isCounted);
  const uncertainShown = shown.filter((r) => !isCounted(r));
  const pendingTotal = tallyPending(pendingRows, false);
  const oneMailbox = Boolean(ui.filter.account
    || (ui.mailboxPending && ui.mailboxPending.account !== ALL_MAILBOXES));
  const pendingCount = tallyPending(pendingShown, oneMailbox);
  const copies = pendingShown.length - pendingCount;

  /* Pending is the panel the page is for: boxed and headed as such, always
     there, its requests segregated by whose move it is. The backend sorts,
     newest received first, within each group. An empty desk shows the empty
     state inside the band, so the skeleton of the page never changes. */
  const attention = pendingShown.filter((r) => pendingGroup(r) === "you").length;
  const listKey = JSON.stringify([ui.filter, ui.mailboxPending, ui.archive.query]);
  if (ui.listKey !== null && listKey !== ui.listKey) ui.listPage = { pending: 1, uncertain: 1 };
  ui.listKey = listKey;
  const pendingOrdered = byPendingGroup(pendingShown);
  const pendingPage = pageOf("pending", pendingOrdered);
  let body;
  if (!pendingRows.length) body = [emptyState()];
  else if (!pendingShown.length) {
    body = [el("p", { class: "muted small" },
      "No pending request matches the filters. Completed ones that do are listed below.")];
  } else {
    body = [listPager("pending", "Pending pages", pendingPage, "top"),
      ...pendingGroups(pendingPage.rows, pendingShown),
      listPager("pending", "Pending pages", pendingPage, "bottom")];
  }
  const uncertainPage = pageOf("uncertain", uncertainShown);
  const pendingSection = el("section", { class: "active-band", "aria-label": "Pending requests" },
    el("div", { class: "active-head" },
      el("h2", { class: "group-head" }, "Pending"),
      el("span", { class: "active-count" },
        filtering && pendingRows.length ? `${pendingCount} of ${pendingTotal}` : String(pendingTotal)),
      attention
        ? el("span", { class: "active-attention" }, `${attention} waiting on you`)
        : null),
    copies
      ? el("p", { class: "muted small pending-copies" },
        `${copies} more ${copies === 1 ? "card is a copy" : "cards are copies"} of an enquiry `
        + "received by several mailboxes, counted once.")
      : null,
    ...body);
  /* Always a tab of its own, empty or not, so a person always knows where held
     messages are and how many there are. */
  const uncertainAll = enquiries.filter((r) => !isCounted(r)).length;
  const uncertainSection = el("section", { class: "active-band uncertain-band", "aria-label": "Needs confirmation" },
    el("div", { class: "active-head" },
      el("h2", { class: "group-head" }, "Needs confirmation"),
      el("span", { class: "active-count" },
        filtering && uncertainAll ? `${uncertainShown.length} of ${uncertainAll}` : String(uncertainShown.length))),
    el("p", { class: "muted small" },
      "Correspondence a person must confirm before it counts as an enquiry, such as "
      + "an attachment-only message, a reply whose original is missing, or a reopened "
      + "conversation. Not included in the totals above."),
    uncertainShown.length
      ? null
      : el("p", { class: "muted small" }, uncertainAll
        ? "No message awaiting confirmation matches the filters."
        : "Nothing needs confirmation."),
    listPager("uncertain", "Needs confirmation pages", uncertainPage, "top"),
    uncertainPage.rows.length ? el("div", { class: "request-list" }, ...uncertainPage.rows.map((r) => requestCard(r))) : null,
    listPager("uncertain", "Needs confirmation pages", uncertainPage, "bottom"));

  /* Three tabs at every width; only the chosen list is on the page. */
  const tabs = [
    { key: "pending", label: "Pending", count: pendingTotal, panel: pendingSection },
    { key: "uncertain", label: "Needs confirmation", count: uncertainShown.length, panel: uncertainSection,
      alert: uncertainShown.length > 0 },
    { key: "completed", label: "Completed", count: archiveCount(), panel: archive },
  ];
  if (!tabs.some((tab) => tab.key === ui.deskTab)) ui.deskTab = "pending";
  for (const tab of tabs) {
    tab.panel.setAttribute("id", `list-panel-${tab.key}`);
    tab.panel.setAttribute("role", "tabpanel");
    tab.panel.setAttribute("aria-labelledby", `list-tab-${tab.key}`);
    if (tab.key !== ui.deskTab) tab.panel.setAttribute("data-tab-hidden", "true");
  }

  const tabRow = deskTabs(tabs);
  holder.replaceChildren(...[
    historyNotice, automation, mailboxDown, requestSearch(), totals, filterToggle(bar), bar,
    adminPendingNotice(snap), tabRow,
    el("div", { class: "work-column" }, pendingSection, uncertainSection),
    archive,
  ].filter(Boolean));
  /* A page change, from the pager above or below the list, brings the tab row
     and the top of the list back into view. */
  deskTabsNode = tabRow;
  if (ui.listScroll === "pending" || ui.listScroll === "uncertain") {
    ui.listScroll = null;
    if (tabRow.scrollIntoView) tabRow.scrollIntoView({ block: "start" });
  }
  if (ui.focusTab) {
    const focused = document.getElementById(`list-tab-${ui.focusTab}`);
    ui.focusTab = null;
    if (focused && focused.focus) focused.focus();
  }
}

/* The desk's three lists as tabs, at every width: only the chosen one shows.
   A WAI-ARIA tab row: arrow keys, Home and End move between tabs. */
function deskTabs(tabs) {
  const choose = (key, focus) => {
    ui.deskTab = key;
    ui.focusTab = focus ? key : null;
    render();
  };
  return el("div", { class: "list-tabs", role: "tablist", "aria-label": "Desk lists" },
    ...tabs.map((tab, index) => {
      const selected = tab.key === ui.deskTab;
      const countNode = el("span", { class: "list-tab-count" }, String(tab.count));
      /* Completed's total arrives with the archive search, after this row. */
      if (tab.key === "completed") completedTabCountNode = countNode;
      return el("button", {
        type: "button", role: "tab", id: `list-tab-${tab.key}`,
        class: `list-tab list-tab-${tab.key}${selected ? " list-tab-on" : ""}${tab.alert ? " list-tab-alert" : ""}`,
        "aria-selected": String(selected), "aria-controls": `list-panel-${tab.key}`,
        tabindex: selected ? "0" : "-1",
        onClick: () => choose(tab.key, false),
        onKeydown: (event) => {
          const last = tabs.length - 1;
          const next = { ArrowRight: index === last ? 0 : index + 1, ArrowLeft: index === 0 ? last : index - 1,
            Home: 0, End: last }[event.key];
          if (next === undefined) return;
          if (event.preventDefault) event.preventDefault();
          choose(tabs[next].key, true);
        },
      }, tab.label, countNode);
    }));
}

/* On a phone the filter panel is folded behind this button (the stylesheet
   shows it only there); anything filtered says so on the button itself. */
function filterToggle(bar) {
  if (!bar) return null;
  bar.setAttribute("id", "filter-panel");
  if (!ui.filtersOpen) bar.setAttribute("data-collapsed", "true");
  return el("button", {
    type: "button", class: "btn btn-secondary filter-toggle",
    "aria-expanded": String(ui.filtersOpen), "aria-controls": "filter-panel",
    onClick: () => { ui.filtersOpen = !ui.filtersOpen; render(); },
  }, isFiltering() ? "Filters · on" : "Filters");
}

/* The server's two eligibility predicates, read from the row. Older payloads
   without them fall back to the same rule from the flags they do carry. */
function isCounted(row) {
  return row.counted ?? (row.is_enquiry && !row.intent_review_required);
}

function isUncertain(row) {
  return !isCounted(row) && (row.uncertain ?? (row.is_enquiry || row.intent_review_required));
}

/* One per enquiry, as the Pending tile counts: on the all-mailbox desk a copy
   of an enquiry counted in another mailbox is listed but not counted again.
   Within one mailbox every copy of that mailbox counts, as its own total does;
   the "of" total stays the tile's own (all mailboxes). A mailbox holds one copy of an
   email at most, so its count never exceeds that total. */
function tallyPending(rows, oneMailbox) {
  return rows.filter((r) => oneMailbox || !r.duplicate_of).length;
}

/* ------------------------------------------------------------- filter bar */

/* One bar, every list. The bar is five fixed columns, one per question the
   owner asks (direction, mode, load, outcome, who handled it), each a plain
   list of rows with the all-time count on the right. A row is one value; at
   most one row per column is on, columns combine. Every row is always there,
   zero included and muted, so the bar reads the same each time the page is
   opened. */
const DIRECTION_FACETS = [
  ["import", "Import"], ["export", "Export"], ["domestic", "Domestic"],
  ["undetermined", "Not determined"],
];
const MODE_FACETS = [["sea", "Sea"], ["air", "Air"]];
const LOAD_FACETS = [["lcl", "LCL"], ["fcl", "FCL"], ["undetermined", "Not stated"]];

function isFiltering() {
  const f = ui.filter;
  return Boolean(f.bucket || f.direction || f.mode || f.load || f.outcome || f.handler
    || f.account || ui.mailboxPending || ui.archive.query.trim());
}

/* The same fields the server searches (live_serialize._haystack), so one word
   finds the same requests in both bands. */
function haystack(row) {
  return [
    row.request_id, row.subject, row.client_address, row.headline, row.origin,
    row.destination, row.status && row.status.label, row.account, row.handled_by,
  ].filter(Boolean).join(" ").toLowerCase();
}

function matchesFilter(row) {
  const f = ui.filter;
  const p = row.profile || {};
  /* The totals tiles filter by bucket (pending/quoted/closed), the same
     taxonomy the tile numbers are counted in (server bucket_of), so the list a
     tile opens matches the number on it. */
  if (f.bucket && row.bucket !== f.bucket) return false;
  if (f.direction && (p.direction || "undetermined") !== f.direction) return false;
  if (f.mode && p.mode !== f.mode) return false;
  /* Load is a sea question: an air request matches no load, "not stated"
     included, exactly as the totals count it and the server filters it. */
  if (f.load && (p.mode !== "sea" || (p.load || "undetermined") !== f.load)) return false;
  if (f.outcome && ((row.outcome && row.outcome.key) || "in_progress") !== f.outcome) return false;
  if (f.handler && (row.handled_by || "").toLowerCase() !== f.handler.toLowerCase()) return false;
  if (f.account && row.account !== f.account) return false;
  /* A mailbox's pending number narrows the Pending list to that mailbox, so
     the number and the list beside it agree. */
  if (ui.mailboxPending && ui.mailboxPending.account !== ALL_MAILBOXES
    && row.account !== ui.mailboxPending.account) return false;
  const q = ui.archive.query.trim().toLowerCase();
  return !q || haystack(row).includes(q);
}

function applyFilter() {
  /* The search box is about to be rebuilt, so its blur will never arrive;
     a flag left set would hold the automatic refresh for the rest of the
     session (see watchForChanges). */
  ui.editing = false;
  render();
  loadArchive(1);
}

function facet(group, value, label, count) {
  const on = ui.filter[group] === value;
  return el("button", {
    type: "button",
    class: `facet${on ? " facet-on" : ""}${count ? "" : " facet-zero"}`,
    "aria-pressed": on ? "true" : "false",
    onClick: () => { ui.filter[group] = on ? null : value; applyFilter(); },
  }, el("span", { class: "facet-label" }, label), el("span", { class: "facet-count" }, String(count || 0)));
}

/* Rows with a count, then one quiet link for the rows with none, so a column
   is as long as the data and no longer. The link opens them in place; the
   choice survives a redraw. A row that is on is always shown. */
function facetGroup(title, group, pairs, counts) {
  const count = (value) => (counts || {})[value] || 0;
  const open = Boolean(ui.facetsOpen[group]);
  const shown = pairs.filter(([value]) => open || count(value) || ui.filter[group] === value);
  const hidden = pairs.length - shown.length;
  return el("div", { class: "facet-group", role: "group", "aria-label": title },
    el("h3", { class: "facet-title" }, title),
    ...shown.map(([value, label]) => facet(group, value, label, count(value))),
    hidden || open
      ? el("button", {
          type: "button", class: "facet-more",
          onClick: () => { ui.facetsOpen[group] = !open; render(); },
        }, open ? "Fewer" : `${hidden} more with none`)
      : null);
}

function requestSearch() {
  const a = ui.archive;
  const search = el("input", {
    id: "request-search", class: "archive-search", type: "search", value: a.text,
    placeholder: "Request reference, client email, subject or location",
    "aria-label": "Search requests",
    onFocus: () => { ui.editing = true; },
    onBlur: () => { ui.editing = false; },
    onInput: (event) => { a.text = event.target.value; },
    onKeydown: (event) => { if (event.key === "Enter") { a.query = a.text; applyFilter(); } },
  });
  const go = button("Search", "primary", () => { a.query = a.text; applyFilter(); });
  const clear = isFiltering()
    ? button("Clear filters", "secondary", () => {
        ui.filter = { bucket: null, direction: null, mode: null, load: null, outcome: null, handler: null, account: null };
        ui.mailboxPending = null;
        a.text = "";
        a.query = "";
        applyFilter();
      })
    : null;
  return el("section", { class: "request-search", role: "search", "aria-label": "Quotation requests" },
    el("label", { for: "request-search", class: "request-search-label" }, "Search requests"),
    el("div", { class: "request-search-controls" }, search, go, clear));
}

function filterBar(counts, adminSummary) {
  if (!counts) return null;
  const a = ui.archive;
  const period = el("select", {
    class: "archive-select", "aria-label": "Completed request period",
    onChange: (event) => { a.period = event.target.value; loadArchive(1); },
  }, ...ARCHIVE_PERIODS.map(([value, label]) =>
    el("option", { value, selected: value === a.period ? "" : null }, label)));
  const labels = counts.outcome_labels || {};
  const outcomePairs = Object.keys(labels).map((key) => [key, labels[key]]);
  /* One row per person who has handled an enquiry, by the name they signed
     with, so the owner reads the workload and can filter to one person. */
  const handlers = Object.keys(counts.handler || {}).sort().map((name) => [name, name]);
  const handlerGroup = adminSummary
    ? adminMailboxFacet(adminSummary)
    : (handlers.length ? facetGroup("Handled by", "handler", handlers, counts.handler) : null);
  return el("section", { class: "filter-bar", "aria-label": "Filters" },
    period,
    el("div", { class: "facets" },
      facetGroup("Import / Export", "direction", DIRECTION_FACETS, counts.direction),
      facetGroup("Sea / Air", "mode", MODE_FACETS, counts.mode),
      facetGroup("LCL / FCL", "load", LOAD_FACETS, counts.load),
      facetGroup("Outcome", "outcome", outcomePairs, counts.outcome),
      handlerGroup));
}

/* Every pending request is in exactly one of these, by whose move it is. The
   operator reads the first group as their to-do list; the other two say what
   the desk is waiting for. All three are always on the page, zero included. */
const PENDING_GROUPS = [
  ["you", "Waiting on you"], ["client", "Waiting on the client"], ["desk", "Desk working"],
];

function pendingGroup(row) {
  const step = nextStep(row);
  if ((step && step[0] === "action") || row.waiting_replies) return "you";
  const state = row.status && row.status.state;
  if (state === "clarification_sent") return "client";
  return "desk";
}

function groupRows(rows) {
  const by = { you: [], client: [], desk: [] };
  rows.forEach((row) => by[pendingGroup(row)].push(row));
  return by;
}

/* The list in the order it is read: group by group, the server's order inside
   each. A page is a slice of this, so paging never reorders anything. */
function byPendingGroup(rows) {
  const by = groupRows(rows);
  return PENDING_GROUPS.flatMap(([key]) => by[key]);
}

/* `rows` are this page's cards; `all` the whole list, whose sizes the group
   headings keep, so a heading reads the same on every page. */
function pendingGroups(rows, all) {
  const by = groupRows(rows);
  const total = groupRows(all || rows);
  return PENDING_GROUPS.map(([key, label]) =>
    el("section", { class: `pending-group pending-${key}${total[key].length ? "" : " pending-empty"}`, "aria-label": label },
      el("h3", { class: "pending-sub-head" }, label, el("span", { class: "outcome-count" }, String(total[key].length))),
      by[key].length ? el("div", { class: "request-list" }, ...by[key].map((r) => requestCard(r))) : null));
}

/* One page of an on-desk list, the page clamped when the list has shrunk (a
   decision took a card away, or a filter narrowed it). */
const LIST_PAGE_SIZE = 5;

function pageOf(key, rows) {
  const pages = Math.max(1, Math.ceil(rows.length / LIST_PAGE_SIZE));
  const page = Math.min(Math.max(1, ui.listPage[key] || 1), pages);
  ui.listPage[key] = page;
  return { rows: rows.slice((page - 1) * LIST_PAGE_SIZE, page * LIST_PAGE_SIZE), page, pages, total: rows.length };
}

function listPager(key, label, p, position) {
  if (p.total <= LIST_PAGE_SIZE) return null;
  const go = (page) => {
    ui.listPage[key] = page;
    ui.listScroll = key;
    render();
  };
  return pagerNav(position === "bottom" ? `${label}, end of list` : label, p.page, p.total, LIST_PAGE_SIZE,
    () => go(p.page - 1), () => go(p.page + 1), position);
}

/* The pager Completed and the on-desk lists share. */
function pagerNav(label, page, total, size, previous, next, position) {
  const pages = Math.max(1, Math.ceil(total / size));
  const first = (page - 1) * size + 1;
  const last = Math.min(total, page * size);
  return el("nav", { class: `pager${position === "top" ? " pager-top" : ""}`, "aria-label": label },
    button("Previous", "secondary", previous, page <= 1),
    el("span", { class: "pager-status muted small" }, `${first}–${last} of ${total} · Page ${page} of ${pages}`),
    button("Next", "secondary", next, page >= pages));
}

/* ------------------------------------------------------------ past requests */

/* Every request the desk has ever held stays on record: nothing is deleted by
   age, the History band is only a one-hour window on the desk. This panel is
   the way back to any of them — three months, a year — by reference, client,
   subject, place or status. Searching is a read; opening a result shows the
   request as it was settled, with nothing to act on. */
/* The period is when the enquiry was RECEIVED (first seen), which is what the
   server filters on; it is named so, not "completed in", so a request received
   in April and closed yesterday is not expected under "last 7 days". */
const ARCHIVE_PERIODS = [
  ["all", "Received: all time"], ["7d", "Received in the last 7 days"],
  ["30d", "Received in the last 30 days"], ["90d", "Received in the last 3 months"],
  ["365d", "Received in the last 12 months"],
];
const ARCHIVE_DAYS = { "7d": 7, "30d": 30, "90d": 90, "365d": 365 };

/* The first IST calendar day of a period, as the server takes it (YYYY-MM-DD),
   or null for all time. */
function archiveSince(period) {
  const days = ARCHIVE_DAYS[period];
  if (!days) return null;
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: IST, year: "numeric", month: "2-digit", day: "2-digit",
  }).format(new Date(Date.now() - days * 86400000));
}

let archiveResultsNode = null;
let archiveCountNode = null;

/* Completed is read five at a time, newest first, with a pager: the whole
   match is counted, one page of it is shown. Asking for a page while one is
   loading runs it after, not never; a page past the end (something left the
   list) steps back to the last one. */
const ARCHIVE_PAGE_SIZE = 5;

async function loadArchive(page) {
  const a = ui.archive;
  const wanted = Math.max(1, page || 1);
  if (a.loading) {
    a.again = wanted;
    return;
  }
  a.loading = true;
  a.error = null;
  renderArchiveResults();
  const f = ui.filter;
  // Filters travel in a POST body, never the URL: search text can name a
  // client, and URLs end up in access and edge logs.
  const query = {
    stage: "completed", offset: (wanted - 1) * ARCHIVE_PAGE_SIZE, limit: ARCHIVE_PAGE_SIZE,
  };
  for (const group of ["bucket", "direction", "mode", "load", "outcome", "handler", "account"]) {
    if (f[group]) query[group] = f[group];
  }
  const text = a.query.trim();
  if (text) query.q = text;
  const since = archiveSince(a.period);
  if (since) query.since = since;
  try {
    const response = await fetch("/api/live/archive", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(query),
    });
    if (response.status === 401) {
      window.location.assign("/login");
      return;
    }
    const payload = await response.json();
    if (!response.ok) {
      a.error = payload.error || `Search failed (HTTP ${response.status})`;
    } else {
      a.items = Array.isArray(payload.items) ? payload.items : [];
      a.groups = Array.isArray(payload.groups) ? payload.groups : [];
      a.total = typeof payload.total === "number" ? payload.total : a.items.length;
      a.page = wanted;
    }
  } catch (err) {
    a.error = "The Quotation Desk server did not respond. Try the search again.";
  }
  a.loading = false;
  if (a.again) {
    const next = a.again;
    a.again = null;
    await loadArchive(next);
    return;
  }
  const pages = Math.max(1, Math.ceil((a.total || 0) / ARCHIVE_PAGE_SIZE));
  if (!a.items.length && a.total > 0 && a.page > pages) {
    await loadArchive(pages);
    return;
  }
  renderArchiveResults();
}

/* How the matching requests ended, one line: each outcome with its count over
   the whole match. Clicking one is the Outcome filter, the same as the bar. */
function outcomeSummary() {
  const groups = ui.archive.groups.filter((group) => group.total);
  if (!groups.length) return null;
  return el("p", { class: "outcome-summary", role: "group", "aria-label": "By outcome" },
    ...groups.map((group) => {
      const on = ui.filter.outcome === group.key;
      return el("button", {
        type: "button", class: `outcome-link outcome-${group.key}${on ? " outcome-on" : ""}`,
        "aria-pressed": on ? "true" : "false",
        onClick: () => { ui.filter.outcome = on ? null : group.key; applyFilter(); },
      }, group.label, el("span", { class: "outcome-count" }, String(group.total)));
    }));
}

function pager(position) {
  const a = ui.archive;
  const go = (page) => {
    ui.listScroll = "completed";
    loadArchive(page);
  };
  return pagerNav(position === "bottom" ? "Completed pages, end of list" : "Completed pages",
    a.page, a.total, ARCHIVE_PAGE_SIZE, () => go(a.page - 1), () => go(a.page + 1), position);
}

function archiveResults() {
  const a = ui.archive;
  const nodes = [];
  if (a.error) nodes.push(el("p", { class: "banner banner-red", role: "alert" }, `⚠ ${a.error}`));
  /* Said while a load is in flight, with the rows dimmed underneath: an
     answer can wait a few seconds behind the mailbox poll, and a list that
     looks current while the filter above has already changed misleads. */
  if (a.loading) nodes.push(el("p", { class: "muted small archive-updating" }, a.items.length ? "Updating…" : "Searching…"));
  const summary = outcomeSummary();
  if (summary) nodes.push(summary);
  if (a.total > ARCHIVE_PAGE_SIZE) nodes.push(pager("top"));
  if (!a.loading && a.total === 0) {
    nodes.push(el("p", { class: "muted small" }, "No completed request matches. Try a wider period, fewer words or fewer filters."));
  }
  if (a.items.length) {
    nodes.push(el("div", { class: "request-list" }, ...a.items.map((r) => requestCard(r, r.archived))));
  }
  if (a.total > ARCHIVE_PAGE_SIZE) nodes.push(pager("bottom"));
  return nodes;
}

function archiveCount() {
  const total = ui.archive.total;
  return total === null ? "…" : String(total);
}

function renderArchiveResults() {
  if (archiveResultsNode) {
    archiveResultsNode.replaceChildren(...archiveResults());
    archiveResultsNode.className = `archive-results${ui.archive.loading ? " is-updating" : ""}`;
  }
  if (archiveCountNode) archiveCountNode.textContent = archiveCount();
  if (completedTabCountNode) completedTabCountNode.textContent = archiveCount();
  /* Completed's pages arrive from the server: back to the tabs once one has. */
  if (ui.listScroll === "completed" && !ui.archive.loading) {
    ui.listScroll = null;
    if (deskTabsNode && deskTabsNode.scrollIntoView) deskTabsNode.scrollIntoView({ block: "start" });
  }
}

let completedTabCountNode = null;
let deskTabsNode = null;

function archivePanel() {
  archiveResultsNode = el("div", { class: `archive-results${ui.archive.loading ? " is-updating" : ""}` }, ...archiveResults());
  archiveCountNode = el("span", { class: "active-count archive-count" }, archiveCount());
  return el("section", { class: "archive-band", "aria-label": "Completed requests" },
    el("div", { class: "active-head" },
      el("h2", { class: "archive-head" }, "Completed"),
      archiveCountNode),
    archiveResultsNode);
}

/* The owner's two views of the desk, read from the snapshot's `counts`.

   Stages: received = pending + quoted + closed, so the numbers always add up.
   Pending is anything still in play (including a request a person must handle);
   quoted is a quotation that reached the client; closed ended without one.
   Bifurcation: direction is relative to India; load is counted for sea only; a
   request that cannot be placed from reviewed data is "Not determined", never
   put in the nearest bucket. Counts cover every enquiry the desk holds, so they
   do not shrink when a settled request leaves the History list. */
function deskCounts(counts) {
  if (!counts) return null;
  /* Each tile is a filter: "Received" is the whole desk (no bucket), the other
     three select their bucket. Clicking the active bucket tile clears back to
     Received. applyFilter re-runs the list and the Completed search together,
     so the same click narrows both bands. */
  const tile = (key, label, value) => {
    const bucket = key === "received" ? null : key;
    const on = (ui.filter.bucket || null) === bucket;
    return el("button", {
      type: "button",
      class: `count-tile count-${key}${on ? " count-tile-on" : ""}`,
      "aria-pressed": on ? "true" : "false",
      onClick: () => { ui.filter.bucket = on && bucket ? null : bucket; applyFilter(); },
    },
      el("span", { class: "count-num" }, String(value)),
      el("span", { class: "count-label" }, label));
  };
  return el("section", { class: "totals-band", "aria-label": "Enquiry totals" },
    el("div", { class: "count-tiles" },
      tile("received", "Received", counts.received),
      tile("pending", "Pending", counts.pending),
      tile("quoted", "Quotes sent", counts.quoted),
      tile("closed", "Closed without quotation", counts.closed)),
    el("p", { class: "muted small count-note" },
      "Received = Pending + Quotes sent + Closed, over every enquiry the desk has ever held. "
      + "Select a tile to filter the lists."));
}

const ALL_MAILBOXES = Symbol("all mailboxes");

function adminMailboxFacet(summary) {
  const row = (account, label, { completed, pending }) => {
    const isAll = account === ALL_MAILBOXES;
    const doneOn = isAll
      ? !ui.filter.account && !ui.mailboxPending
      : account !== null && ui.filter.account === account;
    const pendingOn = ui.mailboxPending?.account === account;
    return el("div", { class: `facet-hb-row${isAll ? " facet-hb-total" : ""}` },
      el("span", { class: "facet-hb-name" }, label),
      el("button", {
        type: "button",
        class: `facet-hb-num facet-hb-done${doneOn ? " facet-hb-on" : ""}`,
        "aria-label": `${label}: ${completed} done`,
        "aria-pressed": String(doneOn),
        onClick: () => {
          ui.mailboxPending = null;
          ui.filter.account = isAll || doneOn ? null : account;
          applyFilter();
        },
      }, String(completed)),
      el("button", {
        type: "button",
        class: `facet-hb-num facet-hb-pend${pendingOn ? " facet-hb-on" : ""}`,
        "aria-label": `${label}: ${pending} pending`,
        "aria-pressed": String(pendingOn),
        onClick: () => {
          ui.filter.account = null;
          ui.mailboxPending = pendingOn ? null : { account };
          applyFilter();
        },
      }, String(pending)));
  };

  return el("div", { class: "facet-group facet-group-hb", role: "group", "aria-label": "Handled by" },
    el("h3", { class: "facet-title" }, "Handled by · all mailboxes"),
    el("div", { class: "facet-hb-row facet-hb-head" },
      el("span", { class: "facet-hb-name" }, ""),
      el("span", { class: "facet-hb-done" }, "Done"),
      el("span", { class: "facet-hb-pend" }, "Pending")),
    ...summary.mailboxes.map((entry) => row(entry.account, entry.mailbox || "Mailbox", entry)),
    row(ALL_MAILBOXES, "All", summary.totals));
}

function adminPendingNotice(snap) {
  if (!snap.is_admin || !ui.mailboxPending || !snap.admin_summary) return null;
  const { account } = ui.mailboxPending;
  const isAll = account === ALL_MAILBOXES;
  const entry = isAll
    ? snap.admin_summary.totals
    : snap.admin_summary.mailboxes.find((mailbox) => mailbox.account === account);
  if (!entry) return null;
  const label = isAll ? "All mailboxes" : entry.mailbox || "Mailbox";
  return el("section", { class: "hb-pending-notice", role: "status" },
    el("span", { class: "hb-pending-text" },
      el("strong", null, `${label}: ${entry.pending} pending`),
      " — still being worked across the mailboxes. They'll move to Completed here as each is finished."),
    button("Dismiss", "secondary", () => { ui.mailboxPending = null; render(); }));
}

const DIRECTION_LABEL = { import: "Import", export: "Export", domestic: "Domestic" };

/* Direction, mode and (sea only) load as small tags on a request card. */
function profileTags(profile) {
  if (!profile) return null;
  const tag = (text, kind) => el("span", { class: `profile-tag profile-${kind}` }, text);
  const tags = [
    tag(DIRECTION_LABEL[profile.direction] || "Direction not determined",
      profile.direction || "unknown"),
    tag(profile.mode === "sea" ? "Sea" : "Air", profile.mode === "sea" ? "sea" : "air"),
  ];
  if (profile.mode === "sea") {
    tags.push(tag(profile.load ? profile.load.toUpperCase() : "LCL/FCL not stated", "load"));
  }
  return el("p", { class: "profile-tags" }, ...tags);
}

/* The system-wide automation pause, as the operator sees and works it.

   Running: a quiet row with a name field, an optional reason and "Pause
   automation" — disabled until a name is typed, like every other control that
   does something. Paused: a red banner naming who paused it, when and why, what
   that stops, and "Resume automation" behind the same name field. Unknown (the
   shared state could not be read): an amber banner saying automation is held,
   with Resume offered because clearing an unreadable flag is the way back.
   Null on an older server that sends no automation block, so the page is
   unchanged there. The server enforces all of it; these are only the buttons. */
function automationPanel(automation) {
  if (document.body.dataset.maintenance === "true") {
    return el("p", { class: "banner banner-amber", role: "status" },
      "Automated processing and email delivery are paused. Existing records are read-only.");
  }
  if (!automation) return null;
  if (automation.state === "running") {
    const reason = el("input", {
      class: "reason-input",
      type: "text",
      value: ui.pauseReason,
      placeholder: "Reason (optional, for the record)",
      "aria-label": "Pause reason",
      onFocus: () => { ui.editing = true; },
      onBlur: () => { ui.editing = false; },
      onInput: (event) => { ui.pauseReason = event.target.value; },
    });
    const pause = button("Pause automation", "secondary", () =>
      post("automation/pause", { by: ui.approver, reason: ui.pauseReason }, "Pausing automation…"),
      !canDecide());
    const name = approverField(pause);
    return el("div", { class: "automation-controls", role: "group", "aria-label": "Automation" },
      el("span", { class: "automation-label" }, "Automation running"),
      name, reason, pause);
  }
  const paused = automation.state === "paused";
  /* The reason typed for THIS pause has been recorded by the server; it must
     not pre-fill — and silently re-record under — the next pause. */
  ui.pauseReason = "";
  const when = fmtStamp(automation.at);
  const headline = paused
    ? `⏸ Automation paused by ${automation.by || "an operator"}${when ? ` at ${when}` : ""}` +
      `${automation.reason ? ` — ${automation.reason}` : ""}`
    : `⚠ Automation status unknown${automation.problem ? ` (${automation.problem})` : ""} — automation is held`;
  const resume = button("Resume automation", "primary", () =>
    post("automation/resume", { by: ui.approver }, "Resuming automation…"), !canDecide());
  const name = approverField(resume);
  return el("div", { class: `banner ${paused ? "banner-red" : "banner-amber"} automation-panel`, role: "status" },
    el("p", { class: "automation-head" }, headline),
    el("p", { class: "sub" }, paused
      ? "No new mail is read, nothing is extracted, no rate search is queued or applied and no " +
        "automatic client email is sent until automation is resumed. Open cases below can still " +
        "be handled by hand — drafts, goods types, quotations and manual reviews all work."
      : "The shared pause flag could not be read, so nothing automated runs until it can be. " +
        "Check the Redis connection; if the flag itself is unreadable, resuming clears it."),
    el("div", { class: "automation-row" }, name, resume));
}

/* One banner for every mailbox whose Google access was revoked. Null when none
   is: a transient read failure is left to the header badge, which retries. */
function mailboxDownBanner(poll) {
  const revoked = ((poll && poll.mailbox_problems) || []).filter((p) => p.needs_reauth);
  if (!revoked.length) return null;
  const names = revoked.map((p) => p.address || p.account || "a mailbox").join(", ");
  return el("div", { class: "banner banner-red mailbox-down" },
    `⚠ Not reading ${names} — Google revoked its access`,
    el("span", { class: "sub" },
      "Enquiries sent to this mailbox are not reaching the desk, and it will not recover " +
      "on its own. It needs re-authorising by an administrator (Gmail consent for this " +
      "mailbox, then redeploy)."));
}

/* History, folded by default and kept the way the operator left it: the fold is
   rebuilt on every state change, so its open state lives in `ui`, not the DOM. */

/* The operator's next move on a request, from facts the summary already
   carries — first match wins, in this order. `action` is something the
   operator must do; `wait` is the desk or the client working, nothing to do.
   Status pills are untouched: this reads them, it does not replace them. */
function nextStep(request) {
  const state = request.status && request.status.state;
  if (request.goods_type_hold) return ["action", "Choose the WebCargo goods type"];
  if (request.awaiting_clarification) return ["action", "Review and approve the clarification draft"];
  if (request.awaiting_decision) return ["action", "Approve or decline the quotation"];
  if (request.intent_decision_open) return ["action", "Open it and choose Confirm as enquiry or Not an enquiry"];
  if (state === "manual_review") return ["action", "Handle manually — automatic processing has stopped; mark it resolved when done"];
  if (request.paused_notice) {
    return ["wait", "Automation paused — this request moves again when an operator resumes automation"];
  }
  if (request.rate_search_pending) {
    return request.worker_notice
      ? ["wait", "Rate search queued — waiting for the rate-search worker"]
      : ["wait", "Searching WebCargo for rates — nothing to do"];
  }
  if (state === "clarification_sent") return ["wait", "Waiting on the client’s reply"];
  if (request.rate_failure) return ["action", "Check why the rate search failed"];
  return null;
}

function nextStepLine(request) {
  const step = nextStep(request);
  if (!step) return null;
  const [kind, text] = step;
  return el("p", { class: `next-step next-step-${kind}` },
    el("span", { class: "next-step-key" }, "Next step"), text);
}

/* Why a request was handed to a person, in the words recorded when it happened.
   Neutral on purpose: a hand-over can come from an unusable answer, an
   extraction failure, a lapsed follow-up window or an unresolved place, and the
   note — not this sentence — says which. */
function manualReviewSummary(notes) {
  const more = notes.length > 1 ? ` (+${notes.length - 1} more)` : "";
  return `Handed to a person — ${notes[0]}${more}`;
}

function requestCard(request, archived) {
  /* Non-breaking inside the timestamp: on a narrow card the line may wrap
     between the reference and the time, never through "10:52 PM IST". A
     request restored from the store has no live email, so its first-seen
     time (the earliest audit entry) stands in; neither is ever invented. */
  const received = (fmtStamp(request.received_at || request.first_seen_at) || "")
    .replace(/ /g, "\u00A0") || null;
  /* The completion time, where there is one (never inferred), on its own
     line under the reference so a completed card reads received then done. */
  const completed = (fmtStamp(request.completed_at) || "").replace(/ /g, "\u00A0") || null;
  const muted = !request.is_enquiry;
  return el("article", { class: `card request-card${muted ? " request-muted" : ""}` },
    el("div", { class: "card-body" },
      el("div", { class: "request-row" },
        el("div", { class: "request-main" },
          /* The reference and the time it came in. The field count that used
             to sit here was extraction's own bookkeeping — true, and of no use
             to somebody quoting a shipment. */
          el("p", { class: "eyebrow" },
            [request.request_id, received].filter(Boolean).join("  ·  ")),
          completed
            ? el("p", { class: "muted small request-completed" }, `Completed ${completed}`)
            : null,
          el("h2", { class: "request-title" }, request.headline),
          request.lane ? el("p", { class: "route" }, request.lane) : null,
          profileTags(request.profile),
          el("p", { class: "muted small" },
            [request.weight, request.client_address].filter(Boolean).join(" · ")),
          request.handled_by
            ? el("p", { class: "muted small handled-by" }, `Handled by ${request.handled_by}`)
            : null),
        el("div", { class: "request-side" },
          mailboxTag(request.account),
          pill(request.status.label, request.status.tone),
          canMarkResolved(request) ? resolveButton(request.request_id) : null,
          canMarkUnresolved(request) && ui.unresolving !== request.request_id
            ? button("Mark as unresolved", "secondary", () => {
              ui.unresolving = request.request_id;
              ui.unresolveReason = "";
              render();
            }, ui.busy)
            : null,
          button("Open request", "primary", () => {
            ui.selected = request.request_id;
            ui.original = null;
            ui.archived = Boolean(archived);
            ui.view = "detail";
            window.scrollTo(0, 0);
            refresh(true);
          }))),
      ui.unresolving === request.request_id && canMarkUnresolved(request)
        ? unresolvePanel(request)
        : null,
      request.final_reply_text === "" ? el("p", { class: "muted small" },
        "Final reply has no readable message text.") : null,
      request.final_reply_text ? el("div", { class: "completed-reply" },
        el("h3", null, "Final reply to client"), el("p", null, request.final_reply_text)) : null,
      nextStepLine(request),
      request.waiting_replies
        ? el("p", { class: "waiting-note" },
            `${request.waiting_replies} client reply waiting — approve the clarification to merge it`)
        : null,
      request.late_messages
        ? el("p", { class: "waiting-note" },
            `Client wrote again after this request was settled (${request.late_messages}) — read it before quoting`)
        : null,
      request.rate_failure
        ? el("p", { class: "waiting-note" }, `Rate search could not run: ${request.rate_failure}`)
        : null,
      request.worker_notice
        ? el("p", { class: "waiting-note" }, request.worker_notice)
        : null,
      request.paused_notice
        ? el("p", { class: "waiting-note waiting-paused" }, request.paused_notice)
        : null,
      request.manual_review_notes && request.manual_review_notes.length
        ? el("p", { class: "waiting-note" }, manualReviewSummary(request.manual_review_notes))
        : null,
      request.cargo_warnings && request.cargo_warnings.length
        ? el("p", { class: "waiting-note" },
            "Cargo figures look implausible — check the weight, dimensions and units before quoting")
        : null,
      request.not_enquiry_reason
        ? el("p", { class: "not-enquiry" }, request.not_enquiry_reason)
        : null));
}

/* ----------------------------------------------------------------- detail */

const MARKS = { done: "\u2713", current: "\u25CF", pending: "\u25CB" };
/* An hourglass when the next move is the client's, a filled dot when it is
   ours. A single marker for both leaves the room unable to tell whose move
   it is, which is the one thing a presenter is narrating at that moment. */
const WAITING_ON_CLIENT = "\u23F3";

function markFor(step) {
  if (step.state === "current" && step.waiting_on === "client") return WAITING_ON_CLIENT;
  return MARKS[step.state];
}

/* A timeline only moves forward. Each row's state is derived server-side from
   the audit trail, but some stages prove themselves in the worker process —
   rate search and rate selection — and those events never reach the trail this
   view reads. That left their rows stuck on "pending" even after later rows,
   human approval and quotation sent, had completed: a pipeline that appeared to
   run backwards. So before rendering, every step ahead of which a later step is
   already done is shown as done too. Purely a display correction — it changes
   nothing the server decided, only refuses to show a completed run as unfinished
   in the middle. A step with no proof of its own carries no timestamp, so it is
   not given a plausible-looking one; it simply reads as completed. */
function timelineWithProgress(timeline) {
  let lastDone = -1;
  timeline.forEach((step, index) => {
    if (step.state === "done") lastDone = index;
  });
  return timeline.map((step, index) =>
    index < lastDone && step.state !== "done" ? { ...step, state: "done" } : step
  );
}

/* The timeline is the screen the presentation is narrated from. Every finished
   row shows the real moment it happened; a row with no timestamp is shown as
   not yet reached rather than given a plausible-looking one. */
function renderTimeline(timeline) {
  document.getElementById("timeline").replaceChildren(
    ...timelineWithProgress(timeline).map((step) =>
      el("li", { class: `tl tl-${step.state}` },
        el("span", { class: "tl-mark", "aria-hidden": "true" }, markFor(step)),
        el("span", { class: "tl-body" },
          el("span", { class: "tl-label" }, step.label),
          el("span", { class: "tl-when" },
            step.at
              ? fmtStamp(step.at)
              : step.state === "done"
                ? "Completed"
                : step.note || "Pending"))))
  );
}

/* The provenance pills these cards used to carry — "REAL GMAIL",
   "REAL GMAIL · CORRELATED" — were the same demo-plumbing disclosure as the
   capability strip, in a smaller font. What the operator needs from a client
   email is who sent it, when, and what it says. */
function emailCard(title, email) {
  if (!email) return null;
  return card(
    [el("h2", null, title)],
    kv([
      ["From", email.from],
      ["Subject", email.subject],
      ["Received", fmtStamp(email.received_at) || "—"],
    ]),
    email.body_withheld
      ? el("p", { class: "muted small" }, "The message text is shown with the decision on this request.")
      : el("pre", { class: "email-body" }, email.body_text)
  );
}

function sectionEnquiry(detail) {
  /* A held message's text is read only through the individually authorised "original message" card;
     the snapshot carries sender, subject and time but no body. */
  const mail = detail.enquiry || detail.latest_email;
  /* The extracted fields alone are not enough to judge whether it is a genuine request, so a held
     message shows its original first (sender, subject, time and text); null unless a decision is open. */
  if (mail && mail.body_withheld) return originalBlock(detail);
  return emailCard("Client email", mail);
}

function sectionReply(detail) {
  return emailCard("Client reply", detail.reply);
}

/* A client message that arrived after the request stopped taking answers —
   typically "sorry, the weight is 120 kg". It was not merged into the shipment,
   so it is shown in full with a plain warning instead of disappearing. */
function sectionLateMessages(detail) {
  const late = detail.late_messages || [];
  if (!late.length) return null;
  return [
    el("div", { class: "banner banner-amber" },
      "The client wrote again after this request was settled",
      el("span", { class: "sub" },
        "These messages were not merged into the shipment. If one changes a detail, " +
        "handle it before the quotation goes out.")),
    ...late.map((email) => emailCard("Later client message", email)),
  ];
}

function sectionMerged(detail) {
  if (!detail.reply_received || !detail.merged.length) return null;
  return card(
    [el("h2", null, "Merged shipment")],
    kv([
      ["Supplied by the reply", detail.merged.join(", ")],
      ["Carried from the enquiry", detail.carried.join(", ") || "—"],
    ])
  );
}

function sectionShipment(detail) {
  const rows = detail.shipment.map((row) =>
    el("tr", { class: `row-${row.status}` },
      el("th", { scope: "row" }, row.label),
      el("td", null, row.value || (row.status === "missing" ? "— missing" : row.status === "unknown" ? "— not stored" : "— not required")),
      el("td", null, row.source === "reply" ? pill("from reply", "blue") : null)));
  /* Warnings never make a shipment incomplete: they are listed apart, as
     figures to check, not as fields to ask the client for. */
  const validation = detail.validation || { issues: [], is_valid: null };
  const blocking = validation.issues.filter((issue) => issue.severity !== "warning");
  const warnings = detail.cargo_warnings || [];
  return card(
    [el("h2", null, "Extracted shipment"),
     pill(validation.is_valid === null ? "VALIDATION NOT STORED" : validation.is_valid ? "VALID" : "INCOMPLETE", validation.is_valid ? "green" : "amber"),
     warnings.length ? pill("CHECK FIGURES", "amber") : null],
    el("table", { class: "shipment-table" }, el("tbody", null, ...rows)),
    blocking.length
      ? el("ul", { class: "issue-list" },
          ...blocking.map((issue) => el("li", null, issue.message)))
      : null,
    cargoCheckBanner(warnings, "Check before quoting"),
    detail.merged.length ? el("p", { class: "small muted" }, `Supplied by the reply: ${detail.merged.join(", ")}. Carried from the enquiry: ${detail.carried.join(", ")}.`) : null
  );
}

/* The plausibility warnings as one amber banner, or nothing. They say what
   does not fit and what to check; the decision stays with the operator. */
function cargoCheckBanner(warnings, title) {
  if (!warnings || !warnings.length) return null;
  return el("div", { class: "banner banner-amber cargo-check" },
    el("strong", null, title),
    el("ul", { class: "issue-list" }, ...warnings.map((text) => el("li", null, text))),
    el("span", { class: "sub" },
      "Open the client's email and confirm the weight, dimensions and units. If they are right, quote as normal; if not, ask the client before approving."));
}

function sectionClarification(detail) {
  const clar = detail.clarification;
  if (!clar) return null;
  if (detail.read_only) return card([el("h2", null, "Persisted clarification draft"), pill("READ ONLY", "gray")],
    el("p", { class: "muted small" }, clar.subject),
    el("pre", { class: "email-body" }, clar.body_text),
    el("p", { class: "muted small" },
      detail.historical && detail.historical.draft_matches_request === false
        ? "Draft checkpoint differs from the current request. Preserved as evidence; not reconciled."
        : "Saved draft preview. The persisted request status and audit trail determine delivery history."));
  /* The operator's rewrite of the draft, if any. One written over a draft the
     desk has since replaced (a later round, a restart) is never sent: the
     questions in it would be the old ones. */
  const edit = clar.awaiting_approval ? ui.editedDraft[ui.selected] : null;
  const stale = Boolean(edit && edit.key !== clar.body_text);
  const children = [
    el("ul", { class: "issue-list" }, ...clar.unresolved.map((item) => el("li", null, `${item.title}: ${item.question}`))),
    edit ? draftEditPanel(clar, edit, stale)
      : el("pre", { class: "email-body" }, clar.sent_body || clar.body_text),
    !edit && clar.sent_body
      ? el("p", { class: "muted small" }, "Sent as rewritten by the approver, in place of the composed draft.")
      : null,
  ];
  if (clar.delivery_uncertain) {
    children.push(el("div", { class: "banner banner-amber" },
      "Clarification delivery needs verification",
      el("span", { class: "sub" },
        "Check the mailbox’s Sent folder and ask an administrator to reconcile this draft.")));
  } else if (clar.awaiting_approval && !detail.is_enquiry) {
    /* Extraction found no shipment in this message, so the "missing fields"
       are all of them and the draft would be a cargo questionnaire sent to
       whoever happened to email us. Offering the button here is how a
       newsletter gets a clarification; the operator can still read the draft. */
    children.push(
      el("div", { class: "banner banner-amber" },
        "Not sent — this message does not look like a quotation enquiry",
        el("span", { class: "sub" },
          "No shipment details were found in it, so no clarification is offered. " +
          "If this is genuinely an enquiry, reply to the client directly."))
    );
  } else if (clar.awaiting_approval) {
    if (detail.waiting_replies) {
      /* The client has already answered, and the answer cannot be merged until
         the question it answers has actually been sent. Saying so turns a
         request that looks idle into one that is plainly waiting on the
         operator rather than on the client. */
      children.push(
        el("div", { class: "banner banner-amber" },
          `${detail.waiting_replies} client reply waiting on this clarification`,
          el("span", { class: "sub" },
            "It cannot be merged until the clarification below has been approved and " +
            "sent. Approve it and the reply is picked up on the next mailbox check."))
      );
    }
    const approve = button(`Approve & send to client${edit && !stale ? " (edited)" : ""}`, "approve",
      () => post("clarification/approve",
        Object.assign({ by: ui.approver }, edit && !stale ? { body_text: edit.text } : {}),
        "Sending clarification…"),
      !canDecide() || stale);
    const editDraft = edit ? null : button("Edit this draft before sending", "secondary", () => {
      ui.editedDraft[ui.selected] = { key: clar.body_text, text: clar.body_text };
      render();
    }, false);
    /* The other way out: a draft that must not go out at all (a service we do
       not quote, a duplicate enquiry). Without it the only exit was Approve, so
       such a request sat in Active until someone mailed a pointless question. */
    const closeNote = el("textarea", {
      class: "resolution-input",
      rows: "2",
      placeholder: "Why it is closed (optional)",
      "aria-label": "Why it is closed (optional)",
      onFocus: () => { ui.editing = true; },
      onBlur: () => { ui.editing = false; },
    });
    const close = button("Close without sending", "decline",
      () => post("clarification/close", { by: ui.approver, note: closeNote.value || "" },
        "Closing request…"),
      !canDecide());
    children.push(
      el("div", { class: "decision-actions" }, approverField(approve, close), approve, editDraft),
      stale ? el("p", { class: "preview-stale" },
        "The draft changed since you started editing it. Discard your edits to see the current draft.") : null,
      el("p", { class: "action-note" }, "Sends a real email from the Translog mailbox. Nothing is sent until you click, and a name is required."),
      el("div", { class: "decision-actions" }, closeNote, close),
      el("p", { class: "action-note" }, "Closes the request and moves it to History. Nothing is sent to the client.")
    );
  } else if (clar.sent_by) {
    children.push(el("div", { class: "banner banner-green" }, "✓ Clarification sent to the client", el("span", { class: "sub" }, `Approved by ${clar.sent_by}.`)));
  }
  return card(
    [el("h2", null, "Clarification"), pill(clar.awaiting_approval ? "AWAITING YOUR APPROVAL" : "SENT", clar.awaiting_approval ? "amber" : "green")],
    ...children
  );
}

/* The clarification draft turned into a text box. What is typed is what the
   client receives, exactly — in place of the composed draft. */
function draftEditPanel(clar, edit, stale) {
  const max = clar.edited_body_max_chars || 12000;
  const counter = el("span", { class: "note-count muted small" }, `${edit.text.length}/${max}`);
  const area = el("textarea", {
    class: "email-edit-input",
    rows: "14",
    maxlength: String(max),
    "aria-label": "Clarification email, editable — sent exactly as written",
    onFocus: () => { ui.editing = true; },
    onBlur: () => { ui.editing = false; },
    onInput: (event) => {
      edit.text = event.target.value;
      counter.textContent = `${event.target.value.length}/${max}`;
    },
  });
  area.value = edit.text;
  return el("div", { class: "email-edit" },
    stale
      ? el("p", { class: "preview-stale" },
          "The desk rewrote this draft since you started editing (a new round, or a restart). " +
          "Discard your edits to see the current draft.")
      : el("p", { class: "muted small" },
          "Sent exactly as written below, in place of the composed draft. The recipient and subject " +
          "stay as shown, and the client's reply is still read against the questions listed above."),
    area, counter,
    el("div", { class: "preview-actions" },
      button("Discard edits — send the draft as composed", "secondary",
        () => { delete ui.editedDraft[ui.selected]; render(); }, false)));
}

function goodsTypeHoldCard(detail) {
  /* Held for an operator to pick a WebCargo Goods Type. The client's own cargo
     facts are shown beside the catalog picker so the operator judges by what
     the client said — the free-text commodity is the description, not a Goods
     Type. */
  const hold = detail.goods_type_hold;
  const chemical = hold.is_chemical === null ? "not stated" : (hold.is_chemical ? "yes" : "no");
  const facts = el("dl", { class: "kv" },
    el("dt", null, "Commodity"), el("dd", null, hold.commodity || "—"),
    el("dt", null, "Cargo type"), el("dd", null, hold.cargo_type || "—"),
    el("dt", null, "Chemical"), el("dd", null, chemical));
  if (!hold.has_options) {
    /* No genuine second option: the operator explicitly approves the proposed
       General Cargo classification, or declines the shipment for review. Never a
       one-option dropdown — this is a decision, not a selection. */
    const gc = hold.general_cargo_label || "0000 - General Cargo";
    const declared = hold.dangerous_goods || [];
    /* Declared dangerous goods, or a client-stated chemical, keeps the separate
       acknowledgment: the approval click alone must not pass that gate (the server
       enforces it in decide_goods_type). Ordinary holds need no extra tick. */
    const needsConfirm = declared.length > 0 || hold.is_chemical === true;
    const confirm = needsConfirm
      ? el("input", { type: "checkbox", class: "gt-confirm", "aria-label": "Acknowledge General Cargo" })
      : null;
    const approve = button("Approve General Cargo", "approve",
      () => post("goods-type/decide", {
        goods_type: gc,
        by: ui.approver,
        confirm_general_cargo: needsConfirm ? Boolean(confirm && confirm.checked) : true,
      }, "Recording approval…"),
      true);
    const decline = button("Decline for review", "decline",
      () => post("goods-type/decline", { by: ui.approver }, "Declining for review…"),
      !canDecide());
    /* Approve needs a name AND, for declared DG/chemical cargo, the acknowledgment
       ticked. A shim dependent lets the approver field recompute Approve through the
       same predicate on every keystroke, without a typed name alone re-enabling it. */
    const refreshApprove = () => {
      approve.disabled = !canDecide() || (needsConfirm && !(confirm && confirm.checked));
    };
    const approveGate = { set disabled(_v) { refreshApprove(); } };
    if (confirm) confirm.addEventListener("change", refreshApprove);
    const reason = hold.reason
      ? `Translog couldn't verify the appropriate Goods Type for this shipment because ${hold.reason}.`
      : "Translog couldn't verify the appropriate Goods Type for this shipment because its " +
        "cargo description requires manual review.";
    return card(
      [el("h2", null, "Goods Type Confirmation Required"), pill("HELD", "amber")],
      el("p", null, reason),
      el("p", null, "Proposed Goods Type: ", el("code", null, gc)),
      el("p", null,
        "Please review the shipment details and approve this classification to proceed, " +
        "or decline it for further review."),
      facts,
      declared.length
        ? el("div", { class: "banner banner-red" },
            `The client declared dangerous goods: ${declared.join(", ")}`,
            el("span", { class: "sub" },
              `${gc} is refused for this cargo unless you acknowledge below that it is correct.`))
        : hold.is_chemical === true
        ? el("div", { class: "banner banner-amber" },
            "The client stated this cargo is a chemical product",
            el("span", { class: "sub" },
              `${gc} may be the wrong product and price unless you acknowledge below that it is correct.`))
        : null,
      el("div", { class: "decision-actions" }, approverField(approveGate, decline), approve, decline),
      confirm
        ? el("label", { class: "action-note" }, confirm,
            ` I have reviewed the shipment details and confirm ${gc} is the correct classification.`)
        : null,
      el("p", { class: "action-note" },
        "Approving searches rates under this classification. Declining holds the shipment " +
        "for review and sends nothing. A name is required."));
  }
  const select = el("select", { class: "gt-select", "aria-label": "WebCargo Goods Type" },
    ...hold.catalog.map((label) => el("option", { value: label }, label)));
  /* The client declared this cargo dangerous goods. General Cargo is the wrong
     product and the wrong price for it, so the server refuses that pick unless
     this box is ticked — the warning says why, in the client's own words. */
  const declared = hold.dangerous_goods || [];
  // Picking General Cargo needs an explicit confirmation when the facts flag the
  // cargo as special: a dangerous-goods declaration, or a client-stated chemical.
  const needsConfirm = declared.length > 0 || hold.is_chemical === true;
  const confirm = needsConfirm
    ? el("input", { type: "checkbox", class: "gt-confirm", "aria-label": "Confirm General Cargo" })
    : null;
  const use = button("Use this goods type", "approve",
    () => post("goods-type/decide", {
      goods_type: select.value,
      by: ui.approver,
      confirm_general_cargo: Boolean(confirm && confirm.checked),
    }, "Recording goods type…"),
    !canDecide());
  return card(
    [el("h2", null, "Goods type — operator decision"), pill("HELD", "amber")],
    el("p", null,
      "WebCargo needs a Goods Type from its controlled list. Pick the entry that " +
      "matches this cargo — the client's free-text commodity is the description, " +
      "not the Goods Type."),
    facts,
    declared.length
      ? el("div", { class: "banner banner-red" },
          `The client declared dangerous goods: ${declared.join(", ")}`,
          el("span", { class: "sub" },
            `Pick a dangerous-goods Goods Type. ${hold.general_cargo_label || "General Cargo"} ` +
            "is refused for this cargo unless you confirm below that it is correct."))
      : hold.is_chemical === true
      ? el("div", { class: "banner banner-amber" },
          "The client stated this cargo is a chemical product",
          el("span", { class: "sub" },
            `${hold.general_cargo_label || "General Cargo"} may be the wrong product and price. ` +
            "Pick a suitable Goods Type, or confirm below that General Cargo is correct."))
      : null,
    el("div", { class: "decision-actions" }, approverField(use), select, use),
    confirm
      ? el("label", { class: "action-note" }, confirm,
          ` I have checked: ${hold.general_cargo_label || "General Cargo"} is correct for this cargo.`)
      : null,
    el("p", { class: "action-note" }, "Nothing is searched until you pick. A name is required."));
}

function sectionRates(detail) {
  const rates = detail.rates;
  if (!rates) {
    /* Held for an operator Goods Type pick — shown before the "searching"
       states, because until a Goods Type is chosen nothing is queued. */
    if (detail.goods_type_hold) {
      return goodsTypeHoldCard(detail);
    }
    /* Paused by an operator: whether the search is still to queue or already
       queued, nothing moves until automation is resumed — say so rather than
       "searching", or nothing at all. */
    if (detail.paused_notice) {
      return card(
        [el("h2", null, "Rate search & selection"), pill("PAUSED", "amber")],
        el("p", null, detail.paused_notice),
        el("p", { class: "muted small" }, "This panel updates once automation is resumed."));
    }
    /* A queued WebCargo search is in flight (browser mode). Shown so the panel
       reads as working rather than stalled while the worker runs the search. */
    if (detail.rate_search_pending) {
      /* If no worker is draining the queue, say so instead of implying the
         search is running — the server sends worker_notice only then. */
      if (detail.worker_notice) {
        return card(
          [el("h2", null, "Rate search & selection"), pill("QUEUED", "amber")],
          el("p", null, detail.worker_notice),
          el("p", { class: "muted small" },
            "The search is queued and will run once the worker is back. This " +
            "panel updates on the next mailbox check."));
      }
      return card(
        [el("h2", null, "Rate search & selection"), pill("SEARCHING", "blue")],
        el("p", null, "Searching WebCargo for live rates…"),
        el("p", { class: "muted small" },
          "The queued browser search is running. This panel updates on the " +
          "next mailbox check, when the result is ready."));
    }
    /* No rates and a reason why. Without this the detail view simply omits the
       section and the request reads as though nothing had been attempted. */
    if (!detail.rate_failure) return null;
    /* Only a transient queue error clears itself on the next poll. A place that
       could not be resolved is now turned into a client clarification and never
       reaches this view; anything else that lands here needs a look, so we no
       longer promise an automatic retry for it. */
    const transient =
      detail.rate_failure === "the rate-search queue is unavailable; retry shortly";
    return card(
      [el("h2", null, "Rate search & selection"), pill("NOT RUN", "amber")],
      el("p", null, `Rate search could not run: ${detail.rate_failure}`),
      el("p", { class: "muted small" },
        transient
          ? "Nothing was sent and nothing was approved. The next mailbox check retries this automatically."
          : "Nothing was sent and nothing was approved. This needs a look — it will not clear itself on the next check."));
  }
  const selection = rates.selection;
  const handedOver = Boolean(detail.status && detail.status.state === "manual_review");
  return card(
    [el("h2", null, "Rate search & selection"), pill(rates.simulated ? "SIMULATED" : "LIVE PROVIDER", rates.simulated ? "amber" : "green")],
    /* The SIMULATED banner is shown once, on the approval card where the
       decision is made; here the pill says it. Without an approval card (no
       eligible rate) the banner stays, as nothing else would say it. */
    detail.approval ? null : simBanner(rates),
    /* The search itself, presented as the search it is. */
    el("div", { class: "search-strip" },
      el("span", { class: "search-leg" },
        el("span", { class: "search-place" }, rates.query.origin),
        el("span", { class: "search-arrow", "aria-hidden": "true" }, "✈"),
        el("span", { class: "search-place" }, rates.query.destination)),
      el("span", { class: "search-meta" }, `${rates.query.weight_kg} kg`),
      el("span", { class: "search-meta" }, rates.query.date),
      el("span", { class: "search-meta muted" },
        `${rates.returned} returned · ${rates.eligible_count} eligible`)),
    /* No list of every rate here any more: the approval card's three columns
       (Cheapest | Fastest | Other rates) are the one place rates are compared
       and chosen, so the same rates are not listed twice. */
    selection
      ? el("p", { class: "strategy-note" },
          detail.approval && !detail.decision
            ? "Choose the rate to quote below: the cheapest, the fastest, or another eligible rate."
            : "The rate quoted is shown under Final quotation.")
      : el("p", { class: "muted" }, "No eligible rate — nothing will be quoted."),
    rates.excluded.length
      ? el("details", {
            class: "excluded-fold",
            /* Handed to a person with nothing eligible: the excluded rows are
               what the operator works from, so they start open. */
            open: handedOver ? "" : null,
          },
          el("summary", null,
            `${rates.excluded.length} rate(s) excluded — see why`),
          el("div", { class: "excluded-rows" },
            ...rates.excluded.map((row) =>
              el("div", { class: "excluded-row" },
                carrierAvatar(row.carrier_code, true),
                el("span", { class: "excluded-name" }, row.carrier_name),
                el("span", { class: `reason-chip reason-${row.reason}` }, row.reason.replace(/_/g, " ")),
                el("span", { class: "excluded-rate small" }, excludedRateFacts(row)),
                el("span", { class: "excluded-detail muted small" }, row.detail)))))
      : null
  );
}

/* A two-letter carrier mark, coloured stably from its code so the same
   carrier always wears the same colour. Decoration, never data. */
function carrierAvatar(code, dim) {
  const hue = ((code.charCodeAt(0) || 65) * 7 + (code.charCodeAt(1) || 65) * 13) % 6;
  return el("span", { class: `carrier-avatar hue-${hue}${dim ? " avatar-dim" : ""}`, "aria-hidden": "true" }, code);
}

/* What an excluded rate actually offered, from the fields the rate already
   carries: service, departure date tab, transit and price. A missing value is
   shown as absent, never guessed. */
function excludedRateFacts(row) {
  const price = row.amount ? `${row.amount}${row.currency ? ` ${row.currency}` : ""}` : "price —";
  return [
    row.product || null,
    row.departure_date ? `departs ${row.departure_date}` : null,
    `⏱ ${row.transit || "—"}`,
    price,
  ].filter(Boolean).join(" · ");
}

function resolveButton(requestId) {
  return button("Mark as resolved", "secondary", () => {
    const by = (ui.approver.trim() || window.prompt("Your name, for the record") || "").trim();
    if (by) {
      ui.approver = by;
      post("manual-review/resolve", { by }, "Marking as resolved…", requestId);
    }
  }, ui.busy);
}

/* Offered by the server only on a completed request that is the latest link of
   its conversation, with nothing of it still open, on a writable mailbox. */
function canMarkUnresolved(request) {
  return Boolean(request.can_mark_unresolved) && !historicalReadOnly()
    && document.body.dataset.maintenance !== "true";
}

/* The confirmation: who, why, and what will and will not happen. Nothing is
   sent until Confirm, which needs a name and a reason. */
function unresolvePanel(request) {
  const id = `unresolve-${request.request_id.replace(/[^A-Za-z0-9_-]/g, "-")}`;
  let confirmBtn;
  const ready = () => ui.approver.trim().length > 0 && ui.unresolveReason.trim().length > 0 && !ui.busy;
  const sync = () => { if (confirmBtn) confirmBtn.disabled = !ready(); };
  const name = el("input", {
    id: `${id}-by`, class: "approver-input", type: "text", autocomplete: "name",
    value: ui.approver,
    onInput: (event) => { ui.approver = event.target.value; sync(); },
    onFocus: () => { ui.editing = true; }, onBlur: () => { ui.editing = false; },
  });
  const reason = el("textarea", {
    id: `${id}-why`, class: "resolution-input", rows: "2", required: "",
    onInput: (event) => { ui.unresolveReason = event.target.value; sync(); },
    onFocus: () => { ui.editing = true; }, onBlur: () => { ui.editing = false; },
  });
  reason.value = ui.unresolveReason;
  confirmBtn = button("Confirm: mark unresolved", "approve", async () => {
    if (!ready()) return;
    await post("request/mark-unresolved",
      { by: ui.approver.trim(), reason: ui.unresolveReason.trim(), confirm: true },
      "Marking as unresolved…", request.request_id);
    if (!ui.error) {
      ui.unresolving = null;
      ui.unresolveReason = "";
      render();
    }
  }, !ready());
  return el("div", {
    class: "unresolve-panel", role: "group", "aria-labelledby": `${id}-title`,
  },
  el("h3", { id: `${id}-title` }, "Mark as unresolved?"),
  el("p", { class: "muted small" },
    `${request.request_id} reopens for a person as a new linked request on Pending. `
    + "The original, its quotation and its history stay exactly as they are. "
    + "Nothing is priced or emailed automatically."),
  el("label", { class: "note-label", for: `${id}-by` }, "Your name", name),
  el("label", { class: "note-label", for: `${id}-why` }, "Why is it unresolved?", reason),
  el("div", { class: "decision-actions" },
    confirmBtn,
    button("Cancel", "secondary", () => {
      ui.unresolving = null;
      ui.unresolveReason = "";
      ui.editing = false;
      render();
    })));
}

/* "Not an enquiry" is final: a second, explicit step says so before anything is posted. One
   click posts once — post() ignores clicks while a request is in flight, and the button is
   disabled while busy; the server still refuses any second decision. */
function rejectPanel(detail) {
  const id = `reject-${detail.request_id}`;
  const confirmBtn = button("Confirm: not an enquiry", "decline", async () => {
    if (ui.busy) return;
    await post("request/reject-enquiry", { by: ui.approver, expected_revision: detail.review_revision },
      "Recording…", detail.request_id);
    if (!ui.error) {
      ui.rejecting = null;
      render();
    }
  }, ui.busy || !detail.review_revision);
  return el("div", { class: "unresolve-panel", role: "group", "aria-labelledby": `${id}-title` },
    el("h3", { id: `${id}-title` }, "Mark as not an enquiry?"),
    el("p", { class: "muted small" },
      `${detail.request_id} is archived as non-quotation correspondence: it is not counted, it leaves ` +
      "Needs confirmation, and it cannot be reversed or confirmed later from the dashboard. " +
      "The message and its history are kept. Nothing is sent. Your name is recorded from your own sign-in."),
    el("div", { class: "decision-actions" },
      confirmBtn,
      button("Cancel", "secondary", () => {
        ui.rejecting = null;
        render();
      })));
}

/* A message held for its intent decision is settled only by Confirm as enquiry
   or Not an enquiry, never by the generic resolve; the server refuses it too. */
function canMarkResolved(request) {
  return !request.awaiting_decision && !request.intent_decision_open && request.status && [
    "received", "extracted", "needs_info", "clarification_sent", "validated",
    "rate_selected", "quotation_sent", "no_eligible_rate", "manual_review",
  ].includes(request.status.state);
}

function sectionAmbiguous(detail) {
  /* A message whose headers point at this request AND another. The system kept it
     and decided nothing; a named person chooses. Shown inside the request's own
     manual-review area, never as a new request and never counted in the totals. */
  const items = detail.ambiguous_messages || [];
  if (!items.length) return null;
  const short = (id) => (id || "").split(":").pop();
  const controls = [];
  const act = (label, run) => {
    const control = button(label, "secondary", run, !canDecide());
    controls.push(control);
    return control;
  };
  const rows = items.map((item) => {
    const when = item.received_at ? ` received ${fmtStamp(item.received_at)}` : "";
    const ref = el("code", null, item.ref);
    if (item.state === "decided") {
      const why = el("input", {
        class: "approver-input", type: "text", "aria-label": "What is wrong with this placement",
        placeholder: "What is wrong?",
        onFocus: () => { ui.editing = true; }, onBlur: () => { ui.editing = false; },
      });
      return el("div", { class: "ambiguous-item" },
        el("p", null, ref, ` — a person attached this message to ${short(item.attached_to)}.`),
        why,
        el("div", { class: "decision-actions" },
          act("Flag as wrongly placed", () => post("ambiguous/escalate", { by: ui.approver, ref: item.ref, note: why.value || "" },
              "Flagging…", detail.request_id))));
    }
    if (item.state === "disputed") {
      return el("div", { class: "ambiguous-item" },
        el("p", null, ref, ` — placed${item.attached_to ? " in " + short(item.attached_to) : ""}; ` +
          "flagged as wrongly placed. Review it before relying on this request."),
        el("div", { class: "decision-actions" },
          act("Clear the flag", () => post("ambiguous/escalate", { by: ui.approver, ref: item.ref, clear: true },
              "Clearing…", detail.request_id))));
    }
    const note = el("input", {
      class: "approver-input", type: "text", "aria-label": "Note (optional)",
      placeholder: "Note (optional)",
      onFocus: () => { ui.editing = true; }, onBlur: () => { ui.editing = false; },
    });
    const attach = (target) => act(`Belongs to ${short(target)}`, () => post("ambiguous/resolve",
        { by: ui.approver, ref: item.ref, action: "attach", note: note.value || "" },
        "Attaching…", target));
    return el("div", { class: "ambiguous-item" },
      el("p", null, ref, `${when}. Its headers match ${item.candidates.length} requests.`),
      note,
      el("div", { class: "decision-actions" },
        ...item.candidates.map(attach),
        act("Start a new enquiry", () => post("ambiguous/resolve",
            { by: ui.approver, ref: item.ref, action: "new_enquiry", note: note.value || "" },
            "Starting…", detail.request_id)),
        act("Not a shipment message", () => post("ambiguous/resolve",
            { by: ui.approver, ref: item.ref, action: "dismiss", note: note.value || "" },
            "Dismissing…", detail.request_id))));
  });
  const who = approverField(...controls);
  const anyOpen = items.some((item) => item.state === "open");
  const anyDisputed = items.some((item) => item.state === "disputed");
  const title = anyOpen ? "Message awaiting a decision"
    : anyDisputed ? "Placement under review" : "Message placed by a person";
  const tag = anyOpen ? pill("NEEDS A PERSON", "amber")
    : anyDisputed ? pill("DISPUTED", "amber") : pill("DECIDED", "gray");
  return card([el("h2", null, title), tag],
    el("p", null,
      "A client message could belong to more than one request, so nothing was merged " +
      "automatically. Nothing is sent."),
    el("p", { class: "muted small" },
      "Deciding needs your own sign-in, and only for your own mailbox; the shared " +
      "password is not enough. Your name is recorded from your sign-in."),
    el("div", { class: "decision-actions" }, who),
    ...rows);
}

/* ---- the original message behind a held request ----
   Read on demand, once per opened request, through GET /api/live/original: the server lets only an
   individually signed-in person of the owning mailbox read it, finds it in Gmail by its Message-ID and
   keeps it in a small in-memory cache. Everything below is inert text (el() appends text nodes). */
const GMAIL_LINK = /^https:\/\/mail\.google\.com\/mail\/\?authuser=[^#\s]+#(all|search)\/[A-Za-z0-9%_.-]+$/;

async function loadOriginal(requestId) {
  ui.original = { id: requestId, status: "loading" };
  let state;
  try {
    const response = await fetch(`/api/live/original?request_id=${encodeURIComponent(requestId)}`);
    const data = await response.json().catch(() => ({}));
    state = response.ok
      ? { id: requestId, status: "done", data }
      : { id: requestId, status: "error", code: response.status, reason: data.reason || "" };
  } catch (err) {
    state = { id: requestId, status: "error", code: 0, error: "" };
  }
  if (ui.original && ui.original.id === requestId) {
    ui.original = state;
    if (ui.view === "detail" && ui.selected === requestId && !ui.editing) render();
  }
}

function originalLinks(data) {
  const links = [];
  if (data.gmail_url && GMAIL_LINK.test(data.gmail_url)) links.push(["Open in Gmail", data.gmail_url]);
  else if (data.gmail_search_url && GMAIL_LINK.test(data.gmail_search_url)) links.push(["Search for it in Gmail", data.gmail_search_url]);
  if (!links.length) return null;
  return el("p", { class: "small" },
    ...links.map(([label, href]) => el("a", { href, target: "_blank", rel: "noopener noreferrer" }, label)));
}

function originalBlock(detail) {
  if (!detail.intent_decision_open) return null;
  const state = ui.original && ui.original.id === detail.request_id ? ui.original : null;
  /* A card of its own, the first thing on a held request (where an ordinary request shows its
     "Client email" card), so the message is read before the extracted fields and the decision. */
  const wrap = (...children) => el("article", { class: "card original-message", role: "region", "aria-label": "Original customer message" },
    el("div", { class: "card-head" }, el("h2", null, "Original customer message")),
    el("div", { class: "card-body" }, ...children));
  const retry = el("p", { class: "small" },
    button("Try again", "decline", () => { loadOriginal(detail.request_id); render(); }, false));
  if (!state || state.status === "loading") return wrap(el("p", { class: "muted small", role: "status" }, "Loading the original message…"));
  if (state.status === "error") {
    const message = state.code === 401 ? "Your session is no longer valid. Sign in again."
      : state.code === 403 && state.reason === "individual_session_required"
        ? "Sign in with your own account to read the original message."
      : state.code === 403 && state.reason === "original_unavailable"
        ? "The original message is unavailable to this account."
      : state.code === 403 ? "Access to the original message was denied."
      : state.code === 409 ? "The request or your access changed. Refresh and try again."
      : "The original message could not be loaded. Nothing was changed.";
    return wrap(
      el("p", { class: "banner banner-amber" },
        message),
      state.code === 401 || state.code === 403 ? null : retry);
  }
  const data = state.data;
  if (data.status !== "found") {
    return wrap(
      el("p", { class: "banner banner-amber" }, data.message || "The original message is unavailable."),
      el("p", { class: "muted small" }, "Decide only after reading it in the mailbox; the extracted fields alone do not show the whole message."),
      originalLinks(data),
      data.reason === "gmail_unavailable" || data.reason === "auth" ? retry : null);
  }
  return wrap(
    kv([["From", data.from], ["Subject", data.subject], ["Received", fmtStamp(data.received_at) || "—"]]),
    data.message ? el("p", { class: "muted small" }, data.message) : null,
    data.body_text ? el("pre", { class: "email-body" }, data.body_text) : null,
    data.body_truncated ? el("p", { class: "muted small" }, "The message is longer than this view; the rest is in Gmail.") : null,
    data.attachments && data.attachments.length
      ? el("div", null, el("p", { class: "muted small" }, "Attachments (names only; they were not opened):"),
          el("ul", { class: "issue-list" }, ...data.attachments.map((name) => el("li", null, name))))
      : null,
    originalLinks(data));
}

function sectionManualReview(detail) {
  /* Why a person has to take over, in the model's own words. Rendered only
     for a request that was actually escalated; an empty card would imply a
     problem where there is none. */
  const notes = detail.manual_review_notes || [];
  const state = detail.status && detail.status.state;
  const handedOver = state === "manual_review";
  const reasons = notes.length
    ? el("ul", { class: "issue-list" }, ...notes.map((note) => el("li", null, note)))
    : null;
  /* Settled by an operator: say who, when and why, and nothing else to do. */
  if (state === "resolved" && detail.resolution) {
    const resolution = detail.resolution;
    const closed = resolution.kind === "clarification_closed";
    return card(
      [el("h2", null, closed ? "Closed without sending" : "Manual review"), pill("RESOLVED", "gray")],
      el("p", null,
        `${closed ? "Closed" : "Resolved"} by ${resolution.by || "an operator"}` +
        (resolution.at ? ` at ${fmtStamp(resolution.at)}` : "") + "."),
      resolution.note ? el("p", { class: "resolution-note" }, resolution.note) : null,
      reasons);
  }
  if (!handedOver && canMarkResolved(detail)) {
    return card([el("h2", null, "Finish the case")], resolveButton(detail.request_id));
  }
  if (!notes.length && !handedOver) return null;
  const body = [
    el("p", null,
      "Automatic processing has stopped for this request; nothing further is " +
      "sent automatically until someone takes it over."),
    reasons
      || el("p", { class: "muted small" },
          "The reason was recorded when it was handed over and is not available in this view."),
  ];
  /* A message held for intent review: a signed-in person may confirm it is a genuine enquiry. That
     counts it as received and claims no outcome; it stays open. Only offered while it is unconfirmed. */
  if (detail.intent_confirmation) {
    const c = detail.intent_confirmation;
    body.push(el("p", { class: "muted small" },
      `Confirmed as a genuine enquiry by ${c.by} at ${fmtStamp(c.at)}. It is counted as received and still open.`));
  }
  /* Offered only where the server says a decision is still open: never on a reopened
     conversation (never a new enquiry) or after a confirmation or review. */
  if (detail.intent_decision_open && !detail.counted && !detail.reconciliation) {
    body.push(ui.rejecting === detail.request_id ? rejectPanel(detail) : el("div", { class: "decision-actions" },
      button("Confirm as enquiry", "approve",
        () => post("request/confirm-enquiry", { by: ui.approver, expected_revision: detail.review_revision },
          "Confirming…"),
        ui.busy || !detail.review_revision),
      button("Not an enquiry", "decline", () => {
        ui.rejecting = detail.request_id;
        render();
      }, ui.busy || !detail.review_revision),
      el("p", { class: "muted small" },
        "Confirm counts this message as a received enquiry; Not an enquiry closes it uncounted, " +
        "findable in Completed as non-quotation correspondence. Either decision is final. Nothing is sent and no quotation is claimed. " +
        "Your name is recorded from your own sign-in.")));
  }
  if (handedOver) {
    /* Manual review is a pause, not an abandonment: the operator can email the
       customer directly, in their own thread from the account's mailbox. Sending
       keeps the case open — it does not resolve it, approve a quotation, or
       restart rate search. A named person marks it resolved separately. */
    const info = detail.manual_email || {};
    const draft = ui.manualEmail[ui.selected] || { subject: info.default_subject || "", body: "" };
    const subject = el("input", {
      class: "approver-input", type: "text",
      "aria-label": "Email subject", placeholder: "Subject",
      onFocus: () => { ui.editing = true; }, onBlur: () => { ui.editing = false; },
    });
    const bodyArea = el("textarea", {
      class: "note-input", rows: "6",
      "aria-label": "Email message", placeholder: "Write your reply to the client…",
      onFocus: () => { ui.editing = true; }, onBlur: () => { ui.editing = false; },
    });
    subject.value = draft.subject;
    bodyArea.value = draft.body;
    /* Persist the draft on every keystroke so the refresh tick and a failed
       send both rebuild the composer with what the operator has typed. */
    const remember = () => {
      ui.editing = true;
      ui.manualEmail[ui.selected] = { subject: subject.value, body: bodyArea.value };
    };
    subject.addEventListener("input", remember);
    bodyArea.addEventListener("input", remember);
    /* Read subject/body at click time (not a render-time snapshot), and clear
       the draft only once the send has actually succeeded. */
    const sendEmail = button("Send email to client", "approve", async () => {
      await post("manual-review/send-email",
        { by: ui.approver, subject: subject.value, body: bodyArea.value },
        "Sending email…");
      if (!ui.error) { delete ui.manualEmail[ui.selected]; render(); }
    }, !canDecide());
    const note = el("textarea", {
      class: "resolution-input", rows: "2",
      placeholder: "Resolution note (optional)", "aria-label": "Resolution note (optional)",
      onFocus: () => { ui.editing = true; }, onBlur: () => { ui.editing = false; },
    });
    const resolvable = canMarkResolved(detail);
    const resolve = resolvable
      ? button("Mark as resolved", "secondary",
        () => post("manual-review/resolve", { by: ui.approver, note: note.value || "" },
          "Marking as resolved…"),
        !canDecide())
      : null;
    /* One shared name field gates both the send and the resolve. */
    body.push(
      el("div", { class: "decision-actions" }, approverField(...[sendEmail, resolve].filter(Boolean))),
      el("div", { class: "manual-email" },
        el("h3", null, "Reply to the client"),
        el("p", { class: "muted small" },
          "Sends a real email in the client's thread from the Translog mailbox. The case " +
          "stays open — sending does not resolve it, approve a quotation, or restart rate search."),
        el("dl", { class: "kv" },
          el("dt", null, "To"), el("dd", null, info.to || "— no client address on file —")),
        el("label", { class: "note-label" }, "Subject", subject),
        el("label", { class: "note-label" }, "Message", bodyArea),
        info.sent
          ? el("div", { class: "banner banner-green" },
              `✓ ${info.sent} manual email${info.sent === 1 ? "" : "s"} sent to the client so far`)
          : null,
        el("div", { class: "decision-actions" }, sendEmail),
        el("p", { class: "action-note" },
          "A name is required. A failed send keeps your draft; a repeat of the last send is blocked.")),
      resolvable
        ? el("div", { class: "manual-resolve" },
          el("h3", null, "Finish the case"),
          el("div", { class: "decision-actions" }, note, resolve),
          el("p", { class: "action-note" },
            "Moves the request to History. Nothing is sent to the client. A name is required."))
        : el("p", { class: "action-note manual-resolve-held" },
          "This message is settled only by Confirm as enquiry or Not an enquiry above. "
          + "Once it is confirmed it can be marked resolved like any other request."),
    );
  }
  return card(
    [el("h2", null, "Manual review required"), pill("HANDED TO A PERSON", "amber")],
    ...body
  );
}

function sectionApproval(detail) {
  const approval = detail.approval;
  if (!approval) return null;
  const decision = detail.decision;

  if (decision) {
    return card(
      [el("h2", null, "Human approval"), pill(decision.approved ? "APPROVED" : "DECLINED", decision.approved ? "green" : "gray")],
      el("div", { class: decision.approved ? "banner banner-green" : "banner banner-amber" },
        decision.headline,
        el("span", { class: "sub" },
          `Decided by ${decision.by}${decision.reason ? ` — ${decision.reason}` : ""}. ` +
          `Quotation email ${decision.sent ? "sent to the client." : "not sent."}`))
    );
  }

  return el("article", { class: "card approval-card" },
    el("div", { class: "card-head" },
      el("h2", null, "Approval required"),
      pill("NOTHING SENT YET", "amber")),
    el("div", { class: "card-body" },
      simBanner({ simulated: approval.simulated, banner: approval.banner }),
      /* Nothing has gone out yet: the review packet is sent by the decision
         itself (pipeline/quotation.py), for an approval and a decline alike. */
      el("p", { class: "card-sub" }, `Nothing has been emailed yet. Approving sends the quotation to the client; declining sends nothing to the client. Either way, the full review packet goes to ${approval.review_sent_to} when you decide.`),
      el("div", { class: "approval-grid" },
        el("div", null,
          el("h3", null, "Shipment"),
          kv(detail.shipment.filter((row) => row.value).map((row) => [row.label, row.value]))),
        el("div", null,
          el("h3", null, "Client preference"),
          el("p", { class: "preference-note" }, approval.client_preference_text),
          approval.late_preference_notice
            ? el("div", { class: "banner banner-amber late-preference" }, approval.late_preference_notice)
            : null)),
      cargoCheckBanner(detail.cargo_warnings, "Check the cargo figures before approving"),
      el("div", { class: "rate-choice-section" },
        el("h3", null, "Rate to quote"),
        rateComparison(approval),
        el("div", null,
          approval.candidate_scope
            ? el("p", { class: "scope-note" }, approval.candidate_scope)
            : null,
          approval.completeness
            ? el("p", { class: "scope-note scope-note-detail" }, `WebCargo: ${approval.completeness}`)
            : null,
          approval.excluded.length
            ? el("div", null,
                el("h3", null, "Excluded"),
                el("ul", { class: "issue-list" },
                  ...approval.excluded.map((row) => el("li", null, `${row.carrier_name} — ${row.detail}`))))
            : null)),
      approval.options && approval.options.length ? notesSection(approval) : null,
      decisionRow(approval),
      el("p", { class: "action-note" }, "A name is required for either choice. There is no default and no timeout: if nobody decides, nothing is sent."))
  );
}

function sectionQuotation(detail) {
  const decision = detail.decision;
  if (!decision) return null;
  return card(
    [el("h2", null, "Final quotation"),
     pill(decision.sent ? "SENT TO CLIENT" : "NOT SENT", decision.sent ? "green" : "gray")],
    kv([
      ["Outcome", decision.headline],
      ["Decided by", decision.by],
      ["Decided at", fmtStamp(decision.at) || "—"],
      ["Reason", decision.reason || "—"],
      ["Rate quoted", decision.quoted_rate
        ? `${decision.quoted_option ? `${decision.quoted_option[0].toUpperCase()}${decision.quoted_option.slice(1)}: ` : ""}${formatPricesIn(decision.quoted_rate)}`
        : "—"],
      ["Email to client", decision.sent ? "Sent" : "Not sent"],
      ["Note to client", decision.client_note || "—"],
      ["Internal note", decision.internal_note || "—"],
    ])
  );
}

/* --- choosing the rate to quote ----------------------------------------------
   Three columns built from the one search the request already has: CHEAPEST,
   FASTEST, and up to a handful of OTHER eligible rates. The server decides which
   rates belong where (all eligible, none repeated); `rateChoices` only arranges
   them and works out which one is recommended and which one is selected, so the
   drawing code below has no decisions in it. Choosing changes only what APPROVE
   sends; nothing is sent until a named person approves. */

/* A price as people read it: "Rs 20,992" (Indian digit grouping for rupees),
   "USD 1,250.50". Only the display changes — the figure and its decimals are
   the provider's; anything unrecognised is shown exactly as given. */
function formatPrice(text) {
  const m = /^\s*([0-9]+)(\.[0-9]+)?\s+([A-Za-z]{1,5})\s*$/.exec(text || "");
  if (!m) return text || "—";
  const rupees = /^(rs|inr)$/i.test(m[3]);
  const whole = Number(m[1]).toLocaleString(rupees ? "en-IN" : "en-US");
  return `${rupees ? "Rs" : m[3]} ${whole}${m[2] || ""}`;
}

/* Prices inside a sentence ("lowest eligible total at 23616 Rs", "Finnair —
   22960 Rs, 32h 20m") written the same way as the cards. Only an amount
   followed by Rs, INR or a three-letter currency code is touched — never
   "20 hours" or "26h 30m". Display only; email text is unchanged. */
function formatPricesIn(text) {
  return String(text || "").replace(/\b(\d+(?:\.\d+)?) (Rs|INR|[A-Z]{3})\b/g,
    (match, amount, currency) => formatPrice(`${amount} ${currency}`));
}

/* WebCargo's arrival as it printed it, minus the " - " separator. */
function arrivalText(rate) {
  return rate.arrival ? String(rate.arrival).replace(/\s+-\s+/, " ") : null;
}

/* When a rate departs, as the provider stated it: date and time of day. The
   time tells same-fare flights on one day apart (Qatar 03:45 vs 09:55); a part
   the provider did not state is left out, never guessed. */
function departsPlain(rate) {
  return [rate.departure_date, rate.departure_time].filter(Boolean).join(" ") || "not stated";
}

function departsText(rate) {
  return el("span", null,
    el("span", { class: "nowrap" }, rate.departure_date || "Not stated"),
    rate.departure_time ? [" ", el("strong", { class: "nowrap" }, rate.departure_time)] : null);
}

/* A selection key: "fastest", "cheapest", or "rate:<source_ref>" for an other rate. */
const RATE_KEY_PREFIX = "rate:";

function rateChoices(approval, picked) {
  const options = approval.options || [];
  const byKey = {};
  options.forEach((option) => { byKey[option.key] = option; });
  const shared = options.length === 1 && byKey.fastest && /cheapest/i.test(byKey.fastest.label || "");
  const optionRefs = new Set(options.map((option) => option.source_ref));
  /* Defensive: an other rate that repeats one of the two options is dropped, so
     no rate can appear in two columns even if the server ever sent one. */
  const others = (approval.other_rates || [])
    .filter((rate) => !optionRefs.has(rate.rate_ref))
    .map((rate) => Object.assign({ key: RATE_KEY_PREFIX + rate.rate_ref }, rate));

  const available = new Set(options.map((option) => option.key).concat(others.map((rate) => rate.key)));
  /* The recommendation, mapped onto what is actually on offer: a shared rate is
     "fastest"; a cheapest that could not be determined falls back to fastest. */
  let recommended = approval.recommended_option || "fastest";
  if (!available.has(recommended)) recommended = "fastest";
  const selected = picked && available.has(picked) ? picked : recommended;

  return {
    shared,
    fastest: byKey.fastest || null,
    cheapest: shared ? null : byKey.cheapest || null,
    cheapestUnavailable: !shared && !byKey.cheapest ? approval.cheapest_unavailable || null : null,
    others,
    othersTotal: approval.other_rates_total || others.length,
    recommended,
    selected,
  };
}

/* What APPROVE posts for a selection key: a named option, or one specific rate. */
function choiceBody(key) {
  return key && key.startsWith(RATE_KEY_PREFIX)
    ? { rate_ref: key.slice(RATE_KEY_PREFIX.length) }
    : { option: key };
}

/* What APPROVE says it will send — which column and which rate — so the
   operator reads the exact rate before clicking. */
function choiceLabel(choices) {
  const rate = choices.selected === "fastest" ? choices.fastest
    : choices.selected === "cheapest" ? choices.cheapest
    : choices.others.find((other) => other.key === choices.selected);
  const kind = choices.selected === "fastest" ? (choices.shared ? "fastest and cheapest" : "fastest")
    : choices.selected === "cheapest" ? "cheapest" : "other rate";
  if (!rate) return kind;
  /* An other rate can share its airline and price with several variants, so
     the label also names what makes this one different. */
  const variant = kind === "other rate"
    ? ` (${rate.service || "—"}, ${rate.transit || "—"}, departs ${departsPlain(rate)})`
    : "";
  return `${kind}: ${rate.carrier}, ${formatPrice(rate.price)}${variant}`;
}

/* The current choices for a card, from the operator's pick (kept on `ui`
   because the card is rebuilt on every refresh) and the server's data. */
function currentChoices(approval) {
  return rateChoices(approval, ui.rateOption[approval.reference]);
}

/* One rate as a selectable card. `badges` are the column's own label(s). */
function rateChoiceCard(approval, choices, key, rate, badges, extra) {
  const selected = choices.selected === key;
  const recommended = choices.recommended === key;
  const input = el("input", {
    type: "radio",
    name: `rate-choice-${approval.reference}`,
    value: key,
    "aria-label": `${badges.join(" and ")}: ${rate.carrier}, ${rate.price}`,
  });
  input.checked = selected;
  input.addEventListener("change", () => {
    ui.rateOption[approval.reference] = key;
    render();
  });
  return el("label", {
    class: `rate-choice${recommended ? " rate-choice-recommended" : ""}${selected ? " rate-choice-selected" : ""}`,
    "data-key": key,
  },
    el("div", { class: "rate-choice-head" },
      input,
      ...badges.map((badge) => el("span", { class: "rate-choice-label" }, badge)),
      recommended ? el("span", { class: "rate-choice-flag flag-recommended" }, "RECOMMENDED") : null,
      selected ? el("span", { class: "rate-choice-flag flag-selected" }, "SELECTED") : null),
    el("div", { class: "rate-choice-price" }, formatPrice(rate.price)),
    rate.per_kg ? el("div", { class: "rate-choice-perkg muted small" }, rate.per_kg) : null,
    el("dl", { class: "rate-choice-facts" },
      el("dt", null, "Airline"), el("dd", null, rate.carrier),
      el("dt", null, "Transit"), el("dd", null, rate.transit || "—"),
      el("dt", null, "Departs"), el("dd", null, departsText(rate)),
      arrivalText(rate) ? el("dt", null, "Arrives") : null,
      arrivalText(rate) ? el("dd", null, arrivalText(rate)) : null,
      el("dt", null, "Service"), el("dd", null, rate.service || "—")),
    /* The same offer on other days: one card, its other dates listed here.
       Selecting the card quotes the departure shown above. */
    (rate.also_departs || []).length
      ? el("p", { class: "rate-choice-also muted small" }, "Also departs ",
          ...rate.also_departs.map((day, i) => [i ? ", " : "", el("span", { class: "nowrap" }, day)]))
      : null,
    extra || null);
}

/* Other rates from the same airline at the same price, as one family. WebCargo
   offers the same fare several ways — another service ("First" vs "General
   Cargo") or another departure date with a longer connection — and as separate
   cards they read as one result repeated. Grouped, the card states the airline
   and price once and lists each variant by exactly what differs. Families keep
   the server's order (trade-offs first, then by price); variants within one are
   fastest first. Departure *time* is not available, so it is never shown. */
/* How many cards (airline-and-price families) the Other rates column shows. */
const OTHER_RATE_CARDS = 6;

function otherRateFamilies(others) {
  const families = [];
  const byFare = {};
  others.forEach((rate) => {
    const fare = `${rate.carrier}|${rate.price}`;
    if (!byFare[fare]) {
      byFare[fare] = { carrier: rate.carrier, price: rate.price, variants: [] };
      families.push(byFare[fare]);
    }
    byFare[fare].variants.push(rate);
  });
  const minutes = (transit) => {
    const m = /^(?:(\d+)h)?\s*(?:(\d+)m)?/.exec(transit || "");
    return m && (m[1] || m[2]) ? Number(m[1] || 0) * 60 + Number(m[2] || 0) : Number.MAX_SAFE_INTEGER;
  };
  families.forEach((family) => family.variants.sort((a, b) => minutes(a.transit) - minutes(b.transit)));
  return families;
}

/* One airline-and-price family: the shared facts once, then one selectable row
   per variant showing its service, transit and departure. Selecting a row quotes
   exactly that rate (its own rate_ref), as a single card would. */
function rateFamilyCard(approval, choices, family) {
  const selectedHere = family.variants.some((rate) => rate.key === choices.selected);
  return el("div", { class: `rate-family${selectedHere ? " rate-family-selected" : ""}` },
    el("div", { class: "rate-choice-head" },
      el("span", { class: "rate-choice-label" }, "OTHER"),
      selectedHere ? el("span", { class: "rate-choice-flag flag-selected" }, "SELECTED") : null),
    el("div", { class: "rate-choice-price" }, formatPrice(family.price)),
    family.variants[0].per_kg
      ? el("div", { class: "rate-choice-perkg muted small" }, family.variants[0].per_kg)
      : null,
    el("div", { class: "rate-family-airline" }, family.carrier),
    el("p", { class: "rate-family-note muted small" },
      `${family.variants.length} options at this price — they differ by service, transit or departure date.`),
    el("div", { class: "rate-variants" },
      ...shownVariants(approval, choices, family).map((rate) => {
        const selected = choices.selected === rate.key;
        const input = el("input", {
          type: "radio",
          name: `rate-choice-${approval.reference}`,
          value: rate.key,
          "aria-label": `${rate.carrier}, ${rate.price}, ${rate.service}, ${rate.transit}, departs ${departsPlain(rate)}`,
        });
        input.checked = selected;
        input.addEventListener("change", () => {
          ui.rateOption[approval.reference] = rate.key;
          render();
        });
        return el("label", { class: `rate-variant${selected ? " rate-variant-selected" : ""}`, "data-key": rate.key },
          input,
          el("span", { class: "rate-variant-facts" },
            el("span", { class: "rate-variant-service" }, rate.service || "—"),
            el("span", { class: "rate-variant-detail" }, `⏱ ${rate.transit || "—"}`),
            el("span", { class: "rate-variant-detail" },
              "departs ", departsText(rate)),
            arrivalText(rate)
              ? el("span", { class: "rate-variant-detail muted" }, `arrives ${arrivalText(rate)}`)
              : null,
            (rate.also_departs || []).length
              ? el("span", { class: "rate-variant-also muted small" }, `also ${rate.also_departs.join(", ")}`)
              : null),
          rate.tradeoff ? el("span", { class: "rate-choice-label" }, "TRADE-OFF") : null);
      })),
    variantToggle(approval, choices, family));
}

/* How many variants a family shows before "Show N more". */
const VARIANTS_SHOWN = 3;

function familyKey(approval, family) {
  return `${approval.reference}|${family.carrier}|${family.price}`;
}

/* The variants on screen: the first few, all when expanded, and always all when
   the selected rate is one of the hidden ones (a selection is never hidden). */
function shownVariants(approval, choices, family) {
  const all = family.variants;
  const selectedAt = all.findIndex((rate) => rate.key === choices.selected);
  if (ui.expandedFamilies[familyKey(approval, family)] || selectedAt >= VARIANTS_SHOWN) return all;
  return all.slice(0, VARIANTS_SHOWN);
}

function variantToggle(approval, choices, family) {
  const hidden = family.variants.length - shownVariants(approval, choices, family).length;
  const key = familyKey(approval, family);
  if (hidden <= 0 && !ui.expandedFamilies[key]) return null;
  return el("button", {
    type: "button",
    class: "variant-toggle",
    onClick: () => { ui.expandedFamilies[key] = !ui.expandedFamilies[key]; render(); },
  }, hidden > 0 ? `Show ${hidden} more` : "Show fewer");
}

/* --- notes and the client email preview -------------------------------------
   Two optional notes, written by the approving person: one to the client, sent
   in the quotation after the figures exactly as typed; one internal, for the
   approver email and the audit only. The preview asks the server to compose the
   client email with the same code that sends it, and changes nothing. */

function noteField(approval, store, label, hint) {
  const max = approval.note_max_chars || 1000;
  const counter = el("span", { class: "note-count muted small" },
    `${(store[approval.reference] || "").length}/${max}`);
  const area = el("textarea", {
    class: "note-input",
    rows: "3",
    maxlength: String(max),
    placeholder: hint,
    "aria-label": label,
    onFocus: () => { ui.editing = true; },
    onBlur: () => { ui.editing = false; },
    onInput: (event) => {
      store[approval.reference] = event.target.value;
      counter.textContent = `${event.target.value.length}/${max}`;
    },
  });
  area.value = store[approval.reference] || "";
  return el("label", { class: "note-field" }, el("span", { class: "note-label" }, label), area, counter);
}

function notesSection(approval) {
  return el("div", { class: "notes-section" },
    el("h3", null, "Notes (optional)"),
    noteField(approval, ui.clientNote, "Note to the client — sent with the quotation, after the figures",
      "e.g. Space is limited on this departure; please confirm by Friday."),
    noteField(approval, ui.internalNote, "Internal note — approver email and audit only, never sent",
      "e.g. Client prefers Finnair; checked with ops."),
    previewPanel(approval));
}

async function fetchPreview(approval) {
  const choices = currentChoices(approval);
  const note = ui.clientNote[approval.reference] || "";
  const entry = { key: choices.selected, note, loading: true };
  ui.preview[approval.reference] = entry;
  render();
  try {
    const response = await fetch("/api/live/quotation/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(Object.assign(
        { request_id: ui.selected, client_note: note }, choiceBody(choices.selected))),
    });
    if (response.status === 401) { window.location.assign("/login"); return; }
    const payload = await response.json();
    Object.assign(entry, payload.error ? { error: payload.error } : payload, { loading: false });
  } catch (err) {
    Object.assign(entry, { error: "The preview could not be loaded.", loading: false });
  }
  render();
}

function previewPanel(approval) {
  const entry = ui.preview[approval.reference];
  const edit = ui.editedBody[approval.reference];
  const show = button(entry ? "Refresh the client email preview" : "Preview the client email", "secondary",
    () => fetchPreview(approval), false);
  if (!entry && !edit) return el("div", { class: "preview-panel" }, show);
  const stale = entry && !entry.loading && !entry.error
    && (entry.key !== currentChoices(approval).selected
      || entry.note !== (ui.clientNote[approval.reference] || ""));
  return el("div", { class: "preview-panel" },
    el("div", { class: "preview-actions" }, show,
      entry ? button("Hide preview", "secondary", () => { delete ui.preview[approval.reference]; render(); }, false) : null),
    entry && entry.loading ? el("p", { class: "muted small" }, "Composing the email…")
      : entry && entry.error ? el("p", { class: "preview-error" }, entry.error)
      : el("div", { class: "email-preview" },
          stale && !edit ? el("p", { class: "preview-stale" },
            "The rate or the note changed since this preview — refresh it to see what will be sent.") : null,
          entry ? el("p", { class: "email-preview-head small" }, `To: ${entry.to}`) : null,
          entry ? el("p", { class: "email-preview-head small" }, `Subject: ${entry.subject}`) : null,
          edit ? editPanel(approval, edit)
            : el("pre", { class: "email-preview-body" }, entry.body),
          !edit && !stale ? button("Edit this email before sending", "secondary", () => {
              ui.editedBody[approval.reference] = { key: entry.key, text: entry.body };
              render();
            }, false) : null));
}

/* The edited client email for a card: what the operator rewrote, and whether
   it was written for the rate now selected. An edit for another rate is never
   sent — the figures in it would be wrong. */
function editedBodyFor(approval) {
  const edit = approval ? ui.editedBody[approval.reference] : null;
  if (!edit) return null;
  return { text: edit.text, stale: edit.key !== currentChoices(approval).selected };
}

/* The preview turned into a text box. What is typed here is what the client
   receives, exactly — instead of the composed text, not in addition to it. */
function editPanel(approval, edit) {
  const max = approval.edited_body_max_chars || 12000;
  const counter = el("span", { class: "note-count muted small" }, `${edit.text.length}/${max}`);
  const area = el("textarea", {
    class: "email-edit-input",
    rows: "18",
    maxlength: String(max),
    "aria-label": "Client email, editable — sent exactly as written",
    onFocus: () => { ui.editing = true; },
    onBlur: () => { ui.editing = false; },
    onInput: (event) => {
      edit.text = event.target.value;
      counter.textContent = `${event.target.value.length}/${max}`;
    },
  });
  area.value = edit.text;
  const forAnotherRate = edit.key !== currentChoices(approval).selected;
  return el("div", { class: "email-edit" },
    forAnotherRate
      ? el("p", { class: "preview-stale" },
          "This edited email was written for a different rate, so it will not be sent. " +
          "Discard it, or select that rate again.")
      : el("p", { class: "muted small" },
          "Sent exactly as written below, in place of the standard text. The note to the client " +
          "above is not added to it; the recipient and subject stay as shown."),
    area, counter,
    el("div", { class: "preview-actions" },
      button("Discard edits — send the standard text", "secondary",
        () => { delete ui.editedBody[approval.reference]; render(); }, false)));
}

/* The three columns. A rate that is both fastest and cheapest is shown once,
   across the first two columns, never twice. */
function rateComparison(approval) {
  const options = approval.options || [];
  if (!options.length) {
    /* A card built before options existed: the single recommended rate. */
    return kv([
      ["Reference", approval.reference],
      ["Carrier", approval.carrier],
      ["Service", approval.service],
      ["Departs", approval.departure_date],
      ["Transit", approval.transit],
      ["Price", approval.price],
      ["Why", approval.reason],
    ]);
  }
  const choices = currentChoices(approval);
  const why = (rate) => (rate.reason ? el("p", { class: "rate-choice-why muted small" }, formatPricesIn(rate.reason)) : null);

  const column = (title, cls, ...body) =>
    el("section", { class: `rate-col ${cls}`, "aria-label": title }, el("h4", { class: "rate-col-title" }, title), ...body);

  const firstTwo = choices.shared
    ? [column("Fastest · Cheapest", "rate-col-shared",
        rateChoiceCard(approval, choices, "fastest", choices.fastest, ["FASTEST", "CHEAPEST"], why(choices.fastest)),
        el("p", { class: "muted small" }, "The fastest eligible rate is also the cheapest, so it is shown once."))]
    : [
        column("Cheapest", "rate-col-cheapest",
          choices.cheapest
            ? rateChoiceCard(approval, choices, "cheapest", choices.cheapest, ["CHEAPEST"], why(choices.cheapest))
            : el("div", { class: "rate-col-empty" },
                el("strong", null, "Cheapest not available"),
                el("p", { class: "muted small" },
                  choices.cheapestUnavailable
                    ? `${choices.cheapestUnavailable[0].toUpperCase()}${choices.cheapestUnavailable.slice(1)}.`
                    : "The cheapest rate could not be determined."))),
        column("Fastest", "rate-col-fastest",
          rateChoiceCard(approval, choices, "fastest", choices.fastest, ["FASTEST"], why(choices.fastest))),
      ];

  const families = otherRateFamilies(choices.others).slice(0, OTHER_RATE_CARDS);
  const shownRates = families.reduce((n, family) => n + family.variants.length, 0);
  const more = choices.othersTotal > shownRates
    ? el("p", { class: "muted small" }, `Showing ${shownRates} of ${choices.othersTotal} other eligible rates.`)
    : null;
  const others = column("Other rates", "rate-col-others",
    choices.others.length
      ? el("div", { class: "rate-col-list" },
          ...families.map((family) =>
            family.variants.length === 1
              ? rateChoiceCard(approval, choices, family.variants[0].key, family.variants[0],
                  [family.variants[0].tradeoff ? "TRADE-OFF" : "OTHER"])
              : rateFamilyCard(approval, choices, family)))
      : el("div", { class: "rate-col-empty" },
          el("p", { class: "muted small" }, "No other eligible rates in this search.")),
    more);

  return el("div", { class: "rate-compare" },
    el("div", { class: "rate-compare-grid", role: "radiogroup", "aria-label": "Rate to quote" },
      ...firstTwo, others));
}

/* The quotation gate's controls. Both buttons track the approver field, and
   neither is reachable without a name — the same rule the server enforces, so
   the interface never offers something the backend would refuse. APPROVE
   carries exactly the selected rate (a named option, or one specific rate), so
   the quotation is built from the rate on screen. */
function decisionRow(approval) {
  const hasOptions = Boolean(approval && (approval.options || []).length);
  const choices = hasOptions ? currentChoices(approval) : null;
  /* An email the operator rewrote goes with the decision; one written for a
     rate no longer selected blocks APPROVE instead of being sent with the
     wrong figures. */
  const edit = editedBodyFor(approval);
  const blocked = Boolean(edit && edit.stale);
  const label = (choices ? `APPROVE — send ${choiceLabel(choices)}` : "APPROVE — send quotation")
    + (edit && !edit.stale ? " (edited email)" : "");
  const approve = button(label, "approve",
    () => {
      /* Read the rewrite at click time, not render time. Typing in the edit
         box mutates the stored draft without re-rendering this row, so a
         snapshot taken when the button was built would miss every edit made
         after the panel opened — APPROVE would send the composed text the box
         started with. (The clarification gate reads its live draft the same
         way.) */
      const live = editedBodyFor(approval);
      post("quotation/decide",
        Object.assign(
          { decision: "approve", by: ui.approver },
          choices ? choiceBody(choices.selected) : {},
          approval ? {
            client_note: ui.clientNote[approval.reference] || "",
            internal_note: ui.internalNote[approval.reference] || "",
          } : {},
          live && !live.stale ? { body_text: live.text } : {}),
        "Sending quotation…");
    },
    !canDecide() || blocked);
  const decline = button("DECLINE — send nothing", "decline",
    () => post("quotation/decide", { decision: "decline", by: ui.approver, reason: ui.declineReason }, "Recording decline…"),
    !canDecide());
  return el("div", { class: "decision-actions" },
    approverField(approve, decline), approve, decline,
    blocked ? el("p", { class: "preview-stale" },
      "The edited email above was written for a different rate. Discard it or select that rate to approve.") : null);
}

function renderDetail() {
  const detail = ui.snap.selected;
  if (!detail) {
    /* The open request is not in the latest snapshot. Everything that described
       it goes — header, timeline, sections — so nothing stale is left looking
       current; only the notice and the way back remain. */
    document.getElementById("detail-header").replaceChildren();
    const timeline = document.getElementById("timeline");
    timeline.replaceChildren();
    timeline.hidden = true;
    document.getElementById("sections").replaceChildren(
      el("div", { class: "card empty-state" },
        el("p", null, "This request is no longer available."),
        el("p", { class: "muted small" },
          "It is not in the latest update from the desk. Go back to all requests to see where things stand."))
    );
    return;
  }

  document.getElementById("detail-header").replaceChildren(
    el("div", { class: "card-head" },
      el("div", null,
        el("p", { class: "eyebrow" }, `Request ${detail.request_id}`),
        el("h1", null, detail.headline),
        el("p", { class: "muted small" },
          [detail.subject, detail.client_address].filter(Boolean).join(" · "))),
      el("div", { class: "detail-head-side" },
        mailboxTag(detail.account),
        pill(detail.status.label, detail.status.tone)))
  );
  document.getElementById("timeline").hidden = false;
  renderTimeline(detail.timeline);
  /* Once per opened request, never on the refresh tick: an eligible held message is looked up when a
     reviewer opens it. Opening another request, or going back, drops what was read. */
  if (detail.intent_decision_open && !detail.historical && (!ui.original || ui.original.id !== detail.request_id)) {
    loadOriginal(detail.request_id);
  }

  const sections = [
    detail.historical ? el("div", { class: "banner banner-amber", role: "status" },
      detail.historical.notice,
      el("span", { class: "sub" }, detail.historical.missing.join(" "))) : null,
    sectionEnquiry(detail),
    sectionShipment(detail),
    sectionClarification(detail),
    sectionReply(detail),
    sectionMerged(detail),
    ...(sectionLateMessages(detail) || []),
    sectionManualReview(detail),
    sectionAmbiguous(detail),
    sectionRates(detail),
    sectionApproval(detail),
    sectionQuotation(detail),
  ].filter(Boolean);

  document.getElementById("sections").replaceChildren(...sections);
}

/* ----------------------------------------------------------------- render */

function render() {
  if (!ui.snap) return;
  document.getElementById("loading-msg").hidden = true;
  const dashboard = document.getElementById("view-dashboard");
  const detail = document.getElementById("view-detail");
  dashboard.hidden = ui.view !== "dashboard";
  detail.hidden = ui.view !== "detail";
  if (ui.view === "dashboard") renderDashboard();
  else renderDetail();

  const banner = document.getElementById("busy-banner");
  banner.hidden = !ui.busy;
  banner.textContent = ui.busy ? `${ui.busyLabel} this can take up to a minute.` : "";

  /* Set here rather than inside a view renderer. It used to be appended by
     renderDetail() alone, so an action that failed while the dashboard was on
     screen — which is every action on a fresh demonstration — set ui.error and
     displayed nothing at all. */
  const failure = document.getElementById("action-error");
  failure.hidden = !ui.error;
  failure.textContent = ui.error ? `⚠ ${ui.error}` : "";
  renderConnection();
}

document.addEventListener("DOMContentLoaded", () => {
  document.getElementById("btn-back").addEventListener("click", () => {
    ui.view = "dashboard";
    ui.selected = null;
    ui.original = null;
    ui.archived = false;
    refresh(true);
  });

  document.getElementById("sign-out").addEventListener("click", async () => {
    await fetch("/logout", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    window.location.assign("/login");
  });

  /* Draw whatever the server already knows, then keep watching. Reading the
     mailbox is not this page's job and never was a person's: the server polls
     it on its own timer, so an enquiry sent while nobody was looking is
     already processed by the time the dashboard is opened. */
  refresh(true);
  watchForChanges();
});

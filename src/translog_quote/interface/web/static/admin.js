/* Translog Express — admin console.
 *
 * Two forms, one route. Same rules as the desk: every node is built with
 * createElement/textContent, never innerHTML; the only network calls are
 * same-origin /api/admin/* and /admin/logout; nothing here decides anything —
 * the server checks the current admin secret, validates the new value and
 * records who made the change. No secret is ever logged or shown.
 */
"use strict";

const admin = { state: null, busy: false };

const MESSAGES = {
  dashboard: "Quotation desk password changed; every operator must sign in again.",
  admin: "Admin secret changed; your own session was renewed.",
};

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [key, value] of Object.entries(attrs)) {
      if (value == null) continue;
      if (key === "class") node.className = value;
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

function fmtStamp(iso) {
  if (!iso) return null;
  const when = new Date(iso);
  if (Number.isNaN(when.getTime())) return null;
  return when.toLocaleString("en-GB", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" }) + " IST";
}

function showError(message) {
  const banner = document.getElementById("admin-error");
  banner.hidden = !message;
  banner.textContent = message ? `⚠ ${message}` : "";
}

function showNotice(message) {
  const banner = document.getElementById("admin-notice");
  banner.hidden = !message;
  banner.textContent = message || "";
}

async function load() {
  const response = await fetch("/api/admin/state");
  if (response.status === 401 || response.status === 503) {
    window.location.assign("/admin/login");
    return;
  }
  admin.state = await response.json();
  render();
}

/* One admin action. The server answers with the whole state again, so the
   page never has to guess what changed. */
async function post(action, body, successMessage) {
  if (document.body.dataset.maintenance === "true") {
    showError("Read-only maintenance. Administrative changes are paused.");
    return null;
  }
  if (admin.busy) return null;
  admin.busy = true;
  showError(null);
  showNotice(null);
  try {
    const response = await fetch(`/api/admin/${action}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (response.status === 401) {
      window.location.assign("/admin/login");
      return null;
    }
    const payload = await response.json();
    if (!response.ok) {
      showError(payload.error || `Action failed (HTTP ${response.status})`);
      return null;
    }
    admin.state = payload.state || payload;
    showNotice(successMessage);
    render();
    return payload;
  } catch (err) {
    showError("The desk server could not be reached; the change may or may not have gone through.");
    return null;
  } finally {
    admin.busy = false;
  }
}

function describeSecret(record) {
  if (!record || !record.configured) return { text: "Not configured", cls: "secret-missing" };
  if (record.source === "admin") return { text: "Changed in this console", cls: "secret-rotated" };
  return { text: "Set from the environment", cls: "secret-env" };
}

function renderSecrets() {
  const secrets = (admin.state && admin.state.secrets) || {};
  // Only the admin console secret is rotated here now; the desk password is no
  // longer a thing an operator types (each signs in with their own password),
  // so its card was removed. The audit still names historical desk rotations.
  for (const [kind, id] of [["admin", "admin-secret-status"]]) {
    const info = describeSecret(secrets[kind]);
    document.getElementById(id).replaceChildren(
      el("span", null, "Status"),
      el("span", { class: `secret-pill ${info.cls}` }, info.text));
  }
}

function auditLine(entry) {
  const detail = entry.detail || {};
  let what;
  if (entry.event === "admin_secret_rotated") {
    what = detail.kind === "admin" ? "Admin secret changed" : "Quotation desk password changed";
  } else {
    const rest = Object.entries(detail).filter(([key]) => key !== "by").map(([key, value]) => `${key}=${value}`);
    what = [entry.event, ...rest].join(" ");
  }
  return el("li", null,
    el("span", { class: "when" }, fmtStamp(entry.at) || entry.at),
    el("span", { class: "what" }, what),
    detail.by ? el("span", { class: "who" }, `by ${detail.by}`) : null);
}

function renderAudit() {
  const list = document.getElementById("audit-list");
  const items = ((admin.state && admin.state.audit) || []).slice().reverse().map(auditLine);
  list.replaceChildren(...(items.length ? items : [el("li", { class: "muted" }, "Nothing changed here yet.")]));
}

function render() {
  if (!admin.state) return;
  renderSecrets();
  renderAudit();
}

/* ---- Employee mailboxes -------------------------------------------------
   The server owns every decision (slot rules, who may connect, what a link
   is); this only shows its table and sends the five actions. The one-time
   link lives in memory for as long as it is on screen and is never stored. */

const SLOT_LABELS = {
  available: { text: "Available", cls: "secret-env" },
  pending_connection: { text: "Waiting for the employee", cls: "secret-env" },
  connected: { text: "Connected", cls: "secret-rotated" },
  reauth_required: { text: "Needs reconnecting", cls: "secret-missing" },
  disabled: { text: "Paused", cls: "secret-env" },
  error: { text: "Needs attention", cls: "secret-missing" },
  file: { text: "Set up from account files", cls: "secret-env" },
};

admin.mailboxes = { configured: false, slots: [] };
admin.link = null;
admin.confirming = null;

function slotDetail(row) {
  if (row.state === "historical") return `${row.address || "Mailbox"} · Gmail disconnected · ${row.history_available ? (row.history_complete ? "historical records available" : "historical records incomplete") : "history unavailable"}`;
  if (row.state === "connected") {
    const when = fmtStamp(row.connected_at);
    return [row.address, when ? `connected ${when}` : null].filter(Boolean).join(" · ");
  }
  if (row.state === "pending_connection") {
    const until = fmtStamp(row.invite_expires_at);
    return [row.address, until ? `link valid until ${until}` : null].filter(Boolean).join(" · ");
  }
  return row.address || "";
}

function actionButton(label, onClick, cls) {
  const button = el("button", { class: `btn ${cls || ""}`.trim(), type: "button" }, label);
  button.addEventListener("click", onClick);
  return button;
}

function disconnectButton(row) {
  if (admin.confirming === row.slot) {
    return actionButton(`Confirm: disconnect slot ${row.slot}`, () => mailboxAction("disconnect", row.slot, {}), "btn-danger");
  }
  return actionButton("Disconnect", () => { admin.confirming = row.slot; renderMailboxes(); });
}

function slotActions(row) {
  if (row.reconnect_only) {
    const action = ["available", "pending_connection"].includes(row.state) ? "invite" : "reauth";
    return [actionButton("Create reconnection link", () => mailboxAction(action, row.slot, { address: row.address }))];
  }
  if (document.body.dataset.maintenance === "true" || row.read_only || row.state === "historical") return [];
  if (row.state === "file") return [];
  if (row.state === "available") {
    const input = el("input", { type: "email", placeholder: "employee@gmail.com", autocomplete: "off", "aria-label": `Gmail address for slot ${row.slot}` });
    return [input, actionButton("Create link", () => mailboxAction("invite", row.slot, { address: input.value }), "btn-primary")];
  }
  if (row.state === "pending_connection") {
    return [actionButton("New link", () => mailboxAction("invite", row.slot, { address: row.address }))];
  }
  if (row.state === "disabled") {
    return [actionButton("Resume", () => mailboxAction("enable", row.slot, {})), disconnectButton(row)];
  }
  const reconnect = actionButton("Reconnect", () => mailboxAction("reauth", row.slot, { address: row.address }));
  if (row.state === "connected") {
    return [reconnect, actionButton("Pause", () => mailboxAction("disable", row.slot, {})), disconnectButton(row)];
  }
  return [reconnect, disconnectButton(row)];
}

function slotRow(row) {
  const label = row.state === "historical" ? { text: "Historical · read only", cls: "secret-env" } : SLOT_LABELS[row.state] || { text: row.state, cls: "secret-env" };
  return el("li", { class: "mailbox-row" },
    el("span", { class: "mailbox-slot" }, row.slot.toUpperCase()),
    el("span", { class: "mailbox-main" },
      el("span", { class: `secret-pill ${label.cls}` }, label.text),
      el("span", { class: "mailbox-detail" }, slotDetail(row))),
    el("span", { class: "mailbox-actions" }, slotActions(row)));
}

function renderMailboxLink() {
  const box = document.getElementById("mailbox-link");
  box.hidden = !admin.link;
  if (!admin.link) {
    document.getElementById("mailbox-link-value").value = "";
    return;
  }
  document.getElementById("mailbox-link-slot").textContent = `slot ${admin.link.slot.toUpperCase()}`;
  document.getElementById("mailbox-link-value").value = admin.link.url;
  const until = fmtStamp(admin.link.expires_at);
  document.getElementById("mailbox-link-expiry").textContent = until
    ? `Valid until ${until}. It works once, for the address you entered only.`
    : "It works once, for the address you entered only.";
}

function connectRow() {
  if (document.body.dataset.maintenance === "true") return null;
  const available = admin.mailboxes.slots.filter((s) => s.state === "available");
  if (available.length === 0) return null;
  const input = el("input", { type: "email", placeholder: "employee@gmail.com", autocomplete: "off", "aria-label": "Gmail address for new slot" });
  const select = el("select", { "aria-label": "Slot" },
    ...available.map((s) => el("option", { value: s.slot }, s.slot.toUpperCase())));
  const btn = actionButton("Connect", () => {
    const slot = select.value;
    mailboxAction("invite", slot, { address: input.value });
  }, "btn-primary");
  return el("li", { class: "mailbox-row mailbox-connect-row" },
    el("span", { class: "mailbox-slot" }, "+"),
    el("span", { class: "mailbox-main" }, el("span", { class: "mailbox-detail" }, "Connect a new mailbox")),
    el("span", { class: "mailbox-actions" }, input, select, btn));
}

function renderMailboxes() {
  const section = document.getElementById("mailbox-section");
  section.hidden = !admin.mailboxes.configured;
  if (!admin.mailboxes.configured) return;
  const active = admin.mailboxes.slots.filter((s) => s.reconnect_only || s.state !== "available");
  const rows = active.map(slotRow);
  const addRow = connectRow();
  if (addRow) rows.push(addRow);
  document.getElementById("mailbox-list").replaceChildren(...rows);
  renderMailboxLink();
}

async function loadMailboxes() {
  const response = await fetch("/api/admin/mailboxes");
  if (response.status === 401 || response.status === 503) {
    window.location.assign("/admin/login");
    return;
  }
  const payload = await response.json();
  admin.mailboxes = { configured: !!payload.configured, slots: payload.slots || [] };
  renderMailboxes();
}

const MAILBOX_NOTICES = {
  invite: (slot) => `Link created for slot ${slot.toUpperCase()}. Send it to the employee — it will not be shown again.`,
  reauth: (slot) => `Reconnect link created for slot ${slot.toUpperCase()}. Send it to the employee — it will not be shown again.`,
  disable: (slot) => `Slot ${slot.toUpperCase()} is paused: no new mail is read from it.`,
  enable: (slot) => `Slot ${slot.toUpperCase()} is running again.`,
  disconnect: (slot, payload) => (payload.revoked_at_google
    ? `Slot ${slot.toUpperCase()} disconnected and Translog’s access removed at Google.`
    : `Slot ${slot.toUpperCase()} disconnected here, but Google could not be reached: ask the employee to remove Translog at myaccount.google.com/permissions.`),
};

async function mailboxAction(action, slot, extra) {
  const reconnect = ["invite", "reauth"].includes(action) && admin.mailboxes.slots.some((row) => row.slot === slot && row.reconnect_only);
  if (document.body.dataset.maintenance === "true" && !reconnect) {
    showError("Read-only maintenance. Administrative changes are paused.");
    return null;
  }
  const by = (document.getElementById("mailbox-by").value || "").trim();
  if (!by) {
    showNotice(null);
    showError("Enter your name first; it is kept in the record.");
    return null;
  }
  if (admin.busy) return null;
  admin.busy = true;
  admin.link = null;
  admin.confirming = null;
  showError(null);
  showNotice(null);
  try {
    const response = await fetch(`/api/admin/mailboxes/${action}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(Object.assign({ slot, by }, extra)),
    });
    if (response.status === 401) {
      window.location.assign("/admin/login");
      return null;
    }
    const payload = await response.json();
    if (!response.ok) {
      showError(payload.error || `Action failed (HTTP ${response.status})`);
      renderMailboxes();
      return null;
    }
    admin.mailboxes = { configured: !!payload.configured, slots: payload.slots || [] };
    if (typeof payload.link === "string") {
      admin.link = { slot, url: payload.link, expires_at: payload.expires_at };
    }
    showNotice(MAILBOX_NOTICES[action](slot, payload));
    renderMailboxes();
    return payload;
  } catch (err) {
    showError("The desk server could not be reached; the change may or may not have gone through.");
    return null;
  } finally {
    admin.busy = false;
  }
}

async function copyLink() {
  const input = document.getElementById("mailbox-link-value");
  try {
    await navigator.clipboard.writeText(input.value);
    showNotice("Link copied.");
  } catch (err) {
    if (typeof input.select === "function") input.select();
    showNotice("Select the link and copy it.");
  }
}

function hideLink() {
  admin.link = null;
  renderMailboxLink();
}

function formValues(form) {
  const values = {};
  for (const field of form.querySelectorAll("input")) values[field.name] = field.value;
  return values;
}

/* One rotation. The confirmation is checked here so a typo never reaches the
   server; everything else — the current admin secret, the length, the
   difference from the values in use — is the server's call. The confirmation
   itself is never sent. */
async function submitRotation(kind, values) {
  if ((values.new || "") !== (values.confirm || "")) {
    showNotice(null);
    showError("The new value and its confirmation do not match.");
    return null;
  }
  return post("secrets/rotate", { kind, current: values.current, new: values.new, by: values.by }, MESSAGES[kind]);
}

function wireRotationForm(formId, kind) {
  const form = document.getElementById(formId);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = form.querySelector("button[type=submit]");
    if (button) button.disabled = true;
    try {
      const done = await submitRotation(kind, formValues(form));
      if (done) form.reset();
    } finally {
      if (button) button.disabled = false;
    }
  });
}

const HANDLER_PAGE_SIZE = 10;
const handlers = { all: [], activeFilter: null, page: 1 };

function filterHandlers(value) {
  handlers.activeFilter = value;
  handlers.page = 1;
  renderHandlerPills();
  renderHandlerRows();
}

function renderHandlerPills() {
  const container = document.getElementById("handler-pills");
  /* "" is the unassigned group. Object keys are strings, so a null key would
     come back as the text "null": shown as a name, and matching no row. */
  const counts = {};
  for (const r of handlers.all) {
    const key = r.handled_by || "";
    counts[key] = (counts[key] || 0) + 1;
  }
  const keys = Object.keys(counts).sort((a, b) => {
    if (a === "") return 1;
    if (b === "") return -1;
    return a.localeCompare(b);
  });

  const pills = [];
  const allActive = handlers.activeFilter === null;
  const allPill = el("button", {
    class: `handler-pill${allActive ? " handler-pill-active" : ""}`,
    type: "button",
    "aria-pressed": String(allActive),
  }, "All · ", el("span", { class: "handler-pill-count" }, String(handlers.all.length)));
  allPill.addEventListener("click", () => filterHandlers(null));
  pills.push(allPill);

  for (const key of keys) {
    const label = key === "" ? "Unassigned" : key;
    const active = handlers.activeFilter === key;
    const pill = el("button", {
      class: `handler-pill${active ? " handler-pill-active" : ""}`,
      type: "button",
      "aria-pressed": String(active),
    }, label, " · ", el("span", { class: "handler-pill-count" }, String(counts[key])));
    pill.addEventListener("click", () => filterHandlers(key));
    pills.push(pill);
  }
  container.replaceChildren(...pills);
}

function renderHandlerRows() {
  const tbody = document.getElementById("handlers-body");
  const empty = document.getElementById("handlers-empty");
  const visible = handlers.activeFilter === null
    ? handlers.all
    : handlers.all.filter((r) => (r.handled_by || "") === handlers.activeFilter);
  const pages = Math.max(1, Math.ceil(visible.length / HANDLER_PAGE_SIZE));
  handlers.page = Math.min(Math.max(1, handlers.page), pages);
  const start = (handlers.page - 1) * HANDLER_PAGE_SIZE;
  const previous = actionButton("Previous", () => {
    if (handlers.page <= 1) return;
    handlers.page -= 1;
    renderHandlerRows();
  });
  previous.disabled = handlers.page <= 1;
  const next = actionButton("Next", () => {
    if (handlers.page >= pages) return;
    handlers.page += 1;
    renderHandlerRows();
  });
  next.disabled = handlers.page >= pages;
  document.getElementById("handlers-pagination").replaceChildren(
    previous,
    el("span", { class: "muted", "aria-live": "polite" },
      `${visible.length ? start + 1 : 0}–${Math.min(start + HANDLER_PAGE_SIZE, visible.length)} of ${visible.length} · Page ${handlers.page} of ${pages}`),
    next);
  if (visible.length === 0) {
    tbody.replaceChildren();
    empty.hidden = false;
    return;
  }
  empty.hidden = true;
  tbody.replaceChildren(...visible.slice(start, start + HANDLER_PAGE_SIZE).map((r) =>
    el("tr", null,
      el("td", { class: "handlers-id", "data-label": "Request" }, r.request_id || "—"),
      el("td", { "data-label": "Account" }, r.account || "—"),
      el("td", { class: "handlers-subject", "data-label": "Subject" }, r.subject || "(no subject)"),
      el("td", { "data-label": "Status" }, r.status || "—"),
      el("td", { "data-label": "Handled by" }, r.handled_by || el("span", { class: "muted" }, "—"))
    )
  ));
}

function renderHandlers(requests, availability) {
  document.getElementById("handlers-empty").textContent = availability?.complete === false
    ? "Historical request data is unavailable or incomplete."
    : "No requests yet.";
  handlers.all = requests || [];
  handlers.activeFilter = null;
  handlers.page = 1;
  if (handlers.all.length === 0) {
    document.getElementById("handler-pills").replaceChildren();
    renderHandlerRows();
    return;
  }
  document.getElementById("handlers-empty").hidden = true;
  renderHandlerPills();
  renderHandlerRows();
}

async function loadHandlers() {
  const response = await fetch("/api/admin/handlers");
  if (response.status === 401 || response.status === 503) {
    window.location.assign("/admin/login");
    return;
  }
  if (!response.ok) return;
  const payload = await response.json();
  renderHandlers(payload.requests || [], payload.history_availability);
}

/* ---- Operator access -------------------------------------------------------
   Shows who can sign in and their mailbox scope. Admin can add a new operator
   (email + slot) here; the person still has to visit /signup to set a password.
   Static entries (from TRANSLOG_USERS) are shown read-only. */

admin.roster = { configured: false, entries: [] };
admin.confirmingReset = null;

async function resetPassword(email) {
  const payload = await post("users/reset", { username: email },
    `${email} password cleared — they can now visit /signup to set a new one.`);
  admin.confirmingReset = null;
  if (payload) await loadRoster();
}

function resetButton(email) {
  if (document.body.dataset.maintenance === "true") return null;
  if (admin.confirmingReset === email) {
    const btn = el("button", { class: "btn btn-danger", type: "button" }, "Confirm reset");
    btn.addEventListener("click", () => resetPassword(email));
    const cancel = el("button", { class: "btn", type: "button", style: "margin-left:0.4rem" }, "Cancel");
    cancel.addEventListener("click", () => { admin.confirmingReset = null; renderRoster(); });
    return el("span", null, btn, cancel);
  }
  const btn = el("button", { class: "btn", type: "button" }, "Reset password");
  btn.addEventListener("click", () => { admin.confirmingReset = email; renderRoster(); });
  return btn;
}

function rosterEntryRow(entry) {
  const sourcePill = entry.source === "static"
    ? el("span", { class: "secret-pill secret-env", title: "Set in TRANSLOG_USERS on Railway" }, "static")
    : el("span", { class: "secret-pill secret-rotated" }, "added here");
  return el("tr", null,
    el("td", { "data-label": "Email" }, entry.email),
    el("td", { "data-label": "Mailbox slot" }, entry.slot),
    el("td", { "data-label": "Source" }, sourcePill),
    el("td", { "data-label": "Password" }, resetButton(entry.email)));
}

function renderRoster() {
  const section = document.getElementById("roster-section");
  if (!section) return;
  const tbody = document.getElementById("roster-body");
  const empty = document.getElementById("roster-empty");
  const entries = admin.roster.entries || [];
  if (entries.length === 0) {
    tbody.replaceChildren();
    empty.hidden = false;
  } else {
    empty.hidden = true;
    tbody.replaceChildren(...entries.map(rosterEntryRow));
  }
}

async function loadRoster() {
  const response = await fetch("/api/admin/users");
  if (response.status === 401 || response.status === 503) {
    window.location.assign("/admin/login");
    return;
  }
  if (!response.ok) return;
  const payload = await response.json();
  admin.roster = { configured: !!payload.configured, entries: payload.entries || [] };
  renderRoster();
}

async function submitAddOperator(form) {
  const values = formValues(form);
  if (!values.by || !values.by.trim()) {
    showError("Enter your name for the record.");
    return;
  }
  if (!values.email || !values.email.trim()) {
    showError("Enter the operator email address.");
    return;
  }
  const email = values.email.trim().toLowerCase();
  const payload = await post("users/add", { email, by: values.by.trim() }, null);
  if (payload && payload.ok) {
    showNotice(`${email} added (${payload.slot}) — they can now visit /signup.`);
    form.reset();
    await loadRoster();
  }
}

document.addEventListener("DOMContentLoaded", () => {
  const maintenance = document.body.dataset.maintenance === "true";
  if (maintenance) {
    document.getElementById("admin-secret-form").hidden = true;
    document.getElementById("roster-add-form").hidden = true;
  } else {
    wireRotationForm("admin-secret-form", "admin");
  }
  document.getElementById("admin-logout").addEventListener("click", async () => {
    await fetch("/admin/logout", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    window.location.assign("/admin/login");
  });
  document.getElementById("mailbox-link-copy").addEventListener("click", copyLink);
  document.getElementById("mailbox-link-hide").addEventListener("click", hideLink);
  const rosterForm = document.getElementById("roster-add-form");
  if (rosterForm && !maintenance) {
    rosterForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const button = rosterForm.querySelector("button[type=submit]");
      if (button) button.disabled = true;
      try {
        await submitAddOperator(rosterForm);
      } finally {
        if (button) button.disabled = false;
      }
    });
  }
  load();
  loadMailboxes().catch(() => {});
  loadHandlers().catch(() => {});
  loadRoster().catch(() => {});
});

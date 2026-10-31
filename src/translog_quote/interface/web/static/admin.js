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
  for (const [kind, id] of [["dashboard", "dashboard-secret-status"], ["admin", "admin-secret-status"]]) {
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

document.addEventListener("DOMContentLoaded", () => {
  wireRotationForm("dashboard-secret-form", "dashboard");
  wireRotationForm("admin-secret-form", "admin");
  document.getElementById("admin-logout").addEventListener("click", async () => {
    await fetch("/admin/logout", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    window.location.assign("/admin/login");
  });
  load();
});

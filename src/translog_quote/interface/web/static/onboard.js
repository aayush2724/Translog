/* Translog Express — employee mailbox connection.
 *
 * The link is the credential and lives in the URL fragment, which the browser
 * never sends to a server: this script reads it and POSTs it in a JSON body.
 * Google's redirect back arrives as /onboard?result=<outcome>, a closed set
 * named in STATES; anything else reads as "invalid". Every node is built with
 * createElement and text nodes, never parsed markup, and nothing here is stored.
 */
"use strict";

const ONBOARD = { link: "", address: "", busy: false };

const GOOGLE_ORIGIN = "https://accounts.google.com/";
const PERMISSIONS_URL = "https://myaccount.google.com/permissions";

/* Each state: a heading and a sentence for a person, and whether trying again
   from the same link is worth offering. Nothing here comes from the server. */
const STATES = {
  invalid: { title: "This link doesn’t work", body: "It may have been mistyped or replaced by a newer one. Ask the person who sent it for a fresh link.", tone: "bad" },
  expired: { title: "This link has expired", body: "Links stop working after a few days. Ask for a new one and use it within the time given.", tone: "bad" },
  used: { title: "This link was already used", body: "A mailbox has already been connected with it. If that wasn’t you, tell the person who sent it.", tone: "bad" },
  connected: { title: "Your Gmail is connected", body: "You’re done — you can close this page. Translog will read quote enquiries sent to this mailbox and send replies only after a person has approved them.", tone: "good" },
  denied: { title: "Nothing was connected", body: "Google was told no, or the window was closed before finishing. Open your link again to retry, if it hasn’t expired.", tone: "bad", retry: true },
  wrong_account: { title: "That was a different Google account", body: "The link is for one specific address. Nothing was connected. Open your link again and choose the right account when Google asks.", tone: "bad", retry: true },
  missing_scope: { title: "Both permissions are needed", body: "Translog needs to read and to send mail from this mailbox. Nothing was connected. Open your link again and leave both boxes ticked on Google’s screen.", tone: "bad", retry: true },
  no_refresh_token: { title: "Google didn’t finish the connection", body: "Google gave no lasting access this time. Remove “Translog” at the link below, then open your link again.", tone: "bad", retry: true, permissions: true },
  invalid_state: { title: "That attempt can’t be completed", body: "The sign-in was started in a different browser, or took too long. Open your link again on this device and start over.", tone: "bad", retry: true },
  unavailable: { title: "We couldn’t finish just now", body: "Something on our side didn’t respond. Nothing was connected. Please try again in a few minutes by opening your link again.", tone: "bad", retry: true },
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

function panel() {
  return document.getElementById("onboard-panel");
}

function permissionsNote() {
  return el("p", { class: "onboard-note" },
    "You can remove Translog’s access at any time at ",
    el("a", { href: PERMISSIONS_URL, rel: "noopener noreferrer" }, "myaccount.google.com/permissions"),
    ".");
}

function renderChecking() {
  panel().replaceChildren(
    el("h1", { id: "onboard-title", class: "login-title" }, "Checking your link…"),
    el("p", { class: "login-lead" }, "One moment."));
}

function reconnectOnly() {
  return document.body.dataset.reconnectOnly === "true";
}

function renderReady() {
  const button = el("button", { id: "onboard-connect", class: "onboard-action", type: "button" }, "Connect with Google");
  button.addEventListener("click", connect);
  panel().replaceChildren(
    el("h1", { id: "onboard-title", class: "login-title" }, "Connect your Gmail"),
    el("p", { class: "login-lead" }, "Translog Express will handle quote enquiries sent to this mailbox:"),
    el("p", { class: "onboard-address" }, ONBOARD.address),
    el("ul", { class: "onboard-permissions" },
      el("li", null, reconnectOnly() ? "Google will ask for read-only Gmail access." : "It reads incoming mail in this mailbox to find quote enquiries."),
      el("li", null, reconnectOnly() ? "Polling and customer email delivery remain paused after you connect." : "It sends replies from this mailbox — quotes and questions to the client — only after a person at Translog has approved them."),
      el("li", null, "Sign in with exactly the account shown above.")),
    button,
    permissionsNote());
}

function renderState(key) {
  let state = Object.prototype.hasOwnProperty.call(STATES, key) ? STATES[key] : STATES.invalid;
  if (reconnectOnly() && key === "connected") {
    state = { title: "Gmail authorization saved", body: "You can close this page. Polling and customer email delivery remain paused.", tone: "good" };
  } else if (reconnectOnly() && key === "missing_scope") {
    state = { title: "Read-only access required", body: "This connection accepts only read-only Gmail access. Contact your admin for help.", tone: "bad" };
  }
  const good = state.tone === "good";
  const children = [
    el("h1", { id: "onboard-title", class: "login-title" }, state.title),
    el("p", { class: `onboard-status ${good ? "is-good" : "is-bad"}`, role: good ? "status" : "alert" }, state.body),
  ];
  if (state.permissions || good) children.push(permissionsNote());
  panel().replaceChildren(...children);
}

/* POST a JSON body to an onboarding route and report how it went. A server
   message is never shown: the page's words are its own. */
async function call(path, body) {
  const response = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  let payload = {};
  try { payload = await response.json(); } catch (err) { payload = {}; }
  return { status: response.status, ok: response.ok, payload };
}

/* Check the link and show the right first screen. */
async function begin() {
  if (!ONBOARD.link) { renderState("invalid"); return; }
  renderChecking();
  try {
    const reply = await call("/onboard/inspect", { link: ONBOARD.link });
    if (reply.status === 429) { renderState("unavailable"); return; }
    if (!reply.ok) { renderState("invalid"); return; }
    const status = reply.payload.status;
    if (status === "expired" || status === "used") { renderState(status); return; }
    if (status !== "ready" || typeof reply.payload.address !== "string") { renderState("invalid"); return; }
    ONBOARD.address = reply.payload.address;
    renderReady();
  } catch (err) {
    renderState("unavailable");
  }
}

/* Start consent. The server returns Google's URL (a form post is blocked by
   the page's policy); it is followed only if it really is Google's. */
async function connect() {
  if (ONBOARD.busy) return;
  ONBOARD.busy = true;
  const button = document.getElementById("onboard-connect");
  if (button) { button.disabled = true; button.textContent = "Opening Google…"; }
  try {
    const reply = await call("/onboard/start", { link: ONBOARD.link });
    const url = reply.payload && reply.payload.url;
    if (reply.ok && typeof url === "string" && url.startsWith(GOOGLE_ORIGIN)) {
      window.location.assign(url);
      return;
    }
    renderState(reply.status === 404 ? "invalid" : "unavailable");
  } catch (err) {
    renderState("unavailable");
  } finally {
    ONBOARD.busy = false;
  }
}

/* The outcome of Google's round trip, from ?result= — only if it names a known
   state — and then removed from the address bar. */
function resultFromQuery(search) {
  const match = /(?:^|[?&])result=([a-z_]+)(?:&|$)/.exec(search || "");
  return match && Object.prototype.hasOwnProperty.call(STATES, match[1]) ? match[1] : null;
}

function start() {
  ONBOARD.link = (window.location.hash || "").replace(/^#/, "");
  const result = resultFromQuery(window.location.search);
  if (result) {
    try { window.history.replaceState(null, "", "/onboard"); } catch (err) { /* cosmetic */ }
    renderState(result);
    return;
  }
  begin();
}

document.addEventListener("DOMContentLoaded", start);

"use strict";

/* Signup behaviour. The CSP forbids inline script, so this lives in its own
   file served from the same origin. It checks the two passwords match, then
   POSTs the operator's email and chosen password as JSON (the server's
   cross-site guard requires application/json). The server checks the email is
   on the roster and not already claimed, stores the password hashed, sets the
   HttpOnly session cookie, and this navigates to the desk. It never stores the
   password nor reads the cookie; that is the server's. */

(function () {
  const form = document.getElementById("signup-form");
  const errorEl = document.getElementById("signup-error");
  const button = document.getElementById("signup-submit");

  function showError(message) {
    errorEl.textContent = message;
    errorEl.hidden = false;
  }

  form.addEventListener("submit", async function (event) {
    event.preventDefault();
    errorEl.hidden = true;

    const username = document.getElementById("signup-username").value;
    const password = document.getElementById("signup-password").value;
    const confirm = document.getElementById("signup-confirm").value;

    if (password !== confirm) {
      showError("The two passwords do not match.");
      return;
    }
    if (password.trim().length < 12) {
      showError("Choose a password of at least 12 characters.");
      return;
    }

    button.disabled = true;
    try {
      const response = await fetch("/signup", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, password }),
      });
      if (response.ok) {
        /* The server has set the session cookie; go to the desk. */
        window.location.assign("/");
        return;
      }
      const payload = await response.json().catch(() => ({}));
      showError(payload.error || "Signup failed. Please try again.");
    } catch (err) {
      showError("The server did not respond. Please try again.");
    }
    button.disabled = false;
  });

  const forgotLink = document.getElementById("forgot-link");
  const forgotInfo = document.getElementById("forgot-info");
  if (forgotLink && forgotInfo) {
    forgotLink.addEventListener("click", function (event) {
      event.preventDefault();
      forgotInfo.hidden = !forgotInfo.hidden;
    });
  }
})();

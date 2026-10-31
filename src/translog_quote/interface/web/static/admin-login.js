/* Admin sign-in: one POST, then the console. No secret is ever logged. */
"use strict";

document.addEventListener("DOMContentLoaded", () => {
  const form = document.getElementById("admin-login-form");
  const error = document.getElementById("admin-login-error");
  const submit = document.getElementById("admin-login-submit");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    error.hidden = true;
    submit.disabled = true;
    const password = document.getElementById("admin-login-password").value;
    try {
      const response = await fetch("/admin/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password }),
      });
      if (response.ok) {
        window.location.assign("/admin");
        return;
      }
      let message = `Sign-in failed (HTTP ${response.status}).`;
      try {
        const payload = await response.json();
        if (payload && payload.error) message = payload.error;
        if (payload && payload.retry_after_seconds) {
          message += ` Try again in ${payload.retry_after_seconds} seconds.`;
        }
      } catch (err) { /* a non-JSON refusal keeps the generic message */ }
      error.textContent = message;
      error.hidden = false;
    } catch (err) {
      error.textContent = "The desk server could not be reached.";
      error.hidden = false;
    } finally {
      submit.disabled = false;
    }
  });
});

# Known issue: shared dashboard-token sessions ignore the shared-login switch

Status: the shared-session half is **fixed on branch `security/shared-session-disabled`**
(shared sessions are refused while `TRANSLOG_DISABLE_SHARED_LOGIN` is set), pending
owner-approved deployment. The signing-key half below is **open**; see
the design proposal on branch `docs/session-signing-proposal` (`docs/security/session-signing-key-proposal.md`).

## What was verified

Synthetic fixtures against production SHA `697b9e5` (the test harness, never
production):

- `/login` with the shared dashboard password mints an all-accounts cookie that carries
  no person (`"<expiry>.<hmac>"`). Its lifetime is **12 hours**: `_SESSION_TTL_SECONDS =
  12 * 3600`, measured at 43,200 s on a freshly minted cookie. (An earlier version of
  this note, and a code comment, said "about a day"; both were wrong.)
- With `TRANSLOG_DISABLE_SHARED_LOGIN=true`, a new shared sign-in is refused (401), but
  that is the only thing the switch does. A shared cookie issued before the switch was
  turned on still works, and so does one minted offline by anyone who holds the
  signing key (the dashboard token). Either one: reads every mailbox's state and
  archive (200) and runs `poll`, `automation/pause` and `automation/resume` (200). It is
  refused only for actions that need an individual (confirm or reject an enquiry, the
  original message, ambiguous decisions): 403.
- A cookie signed with a different key, a tampered expiry or an expired cookie is
  refused (401). Rotating the dashboard token signs every session out.

## Production exposure (before the fix is deployed)

Production has the switch on. A cookie issued before it was turned on expires within
12 hours of issue, so the live exposure is any holder of the dashboard token, not stale
cookies.

## Related and larger: the token is the signing key for every desk session

The same key signs per-user cookies (`"<expiry>.<email>.<hmac>"`). Anyone who knows the
dashboard token can mint a cookie for any email on the roster, an administrator
included, with no password and without ever signing in; the synthetic test accepted
one (200, `is_admin: true`). The roster check added in the session-revocation release
still applies (the email must be on the roster), and the shared-session fix does not
change this. The mitigation is a long random dashboard token, rotated (already a
separate task); the structural fix is to sign sessions with a key that is not also a
sign-in password.

## The minimal fix (applied on the branch above)

In `DemoRequestHandler._authenticated()`, for a session with no embedded username
return `not _shared_login_disabled()` instead of `True`. Individual operator sessions
and the admin console's own cookie are unaffected. It is a runtime switch, not a
revocation record: turning the flag off again makes still-unexpired shared cookies valid
again. Tests: unauthorized reads, `poll`, pause, resume, request actions, forged,
tampered, expired and missing cookies, 304 versus 401, and unchanged individual and
administrator sessions.

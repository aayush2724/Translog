# Known issue: the shared dashboard-token session outlives its switches

Status: open, **not changed** by the egress / session-revocation release.

`/login` with the shared dashboard password mints an all-accounts session cookie
that carries no person (`"<expiry>.<hmac>"`). Such a cookie:

- is valid until it expires (about a day) and is not tied to the roster, so removing
  operators does not affect it;
- keeps working after `TRANSLOG_DISABLE_SHARED_LOGIN` is switched on (that switch only
  stops new shared sign-ins from being minted);
- reads every mailbox's state and archive and can run `poll`, `automation/pause` and
  `automation/resume` (it is refused only for actions that need an individual:
  confirm or reject an enquiry, the original message, ambiguous decisions).

Sending stays off in production. Today's lever is rotating the dashboard token (which
signs every session, operators included, out); the production token is already on the
separate rotation task.

Suggested fix, separate review: treat a shared session as unauthenticated whenever
`_shared_login_disabled()` is true, and/or embed a session epoch that a rotation or an
admin action bumps.

# Hosted Gmail onboarding

An admin issues a single-use link for one of the 16 mailbox slots (a..p); the employee opens it on their
own device, signs in to Google and consents; the slot becomes usable without a redeploy. The original
file-based onboarding (`deploy/onboard-account.sh`, `pack-secret-files.sh`, `TRANSLOG_SECRET_FILES_TGZ_B64`)
is untouched and keeps working. Hosted mailboxes are an overlay: on a slot conflict the file account wins.

## Verification levels used in this document

| Level | Meaning |
|---|---|
| **Local** | Implemented and covered by automated tests with a mocked Google. |
| **Real Google** | Verified against real Google OAuth. **Nothing is at this level yet.** |
| **Staging** | Verified on a non-production deployment. **Nothing is at this level yet.** |
| **Production** | Verified on the live service. **Nothing is at this level yet.** |
| **Untested** | Described, not exercised anywhere. |

Passing tests is not production readiness. "Documented by Google" means Google's published rules as last
read on 2026-11-07; re-check them in the Cloud console before relying on them.

## Decision record (supersedes the admin-only part of the 2026-11-07 proposal)

- **Token store: AES-256-GCM encrypted files on the `translog-web` volume** (`credentials/` under the
  state directory), key in a new sealed variable. Chosen by the user over shared Redis, a manual
  variable-packing flow, and the Railway API. Redis is not used for tokens.
- **Access: a public single-use link now**, with the app in Testing mode and each address pre-added as a
  Google Test user. This replaces "the connect page behind the admin secret, after verification".
- **Honest limits.** The key sits in Railway beside the volume, so against a Railway-account compromise
  this is *not* stronger than `TRANSLOG_SECRET_FILES_TGZ_B64` today; it protects against a volume, backup
  or disk leak. The gain is operational: no redeploy per mailbox. Deleting a file on an overlay filesystem
  is not secure erasure, so the real control on disconnect is revoking the token at Google.

## How it works (Local)

1. Admin (`/admin`, existing admin secret) picks a free slot and types the employee's address. The server
   refuses duplicates and a taken slot, and returns the link **once**: `https://<domain>/onboard#<secret>`.
   Only a hash of the secret is stored. The address is mandatory on every invite.
2. The employee opens the link. The secret is in the URL fragment, so it never reaches server or edge
   logs; the page script POSTs it to `/onboard/inspect` and `/onboard/start`.
3. `/onboard/start` creates server-side state, sets a short-lived `SameSite=Lax` cookie (Path `/onboard`,
   10 minutes) binding the browser, and returns Google's authorization URL (PKCE S256,
   `access_type=offline`, `prompt=consent`, `include_granted_scopes=false`, `login_hint`). One consent
   covers `gmail.readonly` and `gmail.send`. No `openid` or `email` scope is requested.
4. `/onboard/callback` consumes the state atomically, checks the cookie, exchanges the code, requires both
   scopes and a refresh token, and verifies the mailbox with the Gmail profile call. The browser is then
   redirected to `/onboard?result=<one of a closed set>`: `connected`, `denied`, `expired`, `used`,
   `invalid_state`, `wrong_account`, `missing_scope`, `no_refresh_token`, `unavailable`.
5. The slot is saved, audited, and queued for the running poller. It joins at the next poll; mail is read
   only from the moment of connection.

Slot states in the admin table: available, pending connection, connected, reauthorization required,
disabled, error, and "file" (served by a file account, managed outside this page).

**Gmail address matching.** Identity is the address Gmail's profile call returns, compared lower-cased and
exactly with the invited address. Gmail treats dots and `+tags` as the same mailbox and `googlemail.com` as
`gmail.com`, so an invite typed as `first.last@gmail.com` can come back as `firstlast@gmail.com` and be
refused as `wrong_account`. That fails closed. Type the address exactly as Google reports it.

## Revoke policy (Local)

Google's revoke semantics are ambiguous: revoking one token may remove the app's whole grant for that user.
So a token is revoked at Google **only when the account is identified and no other slot or file account
uses it**:

| Path | Revoke? |
|---|---|
| Wrong account, nobody else uses that address | Yes |
| Wrong account that is live on another slot, or served by a file account | No |
| Missing scope / no refresh token, address unknown or in use elsewhere | No |
| Lost the single-use race (`used`) | No (the winner is storing a grant for the same address) |
| Profile lookup failed, storage failed, invite replaced mid-consent | Only if the address is known and unused elsewhere |
| Any stored credential unreadable | No revoke at all (cannot rule out sharing) |
| Reconnect (reauth) | The replaced token is never revoked |
| Disconnect | Only if no other slot or file account uses that address |

A refusal that is not revoked leaves an unused grant at Google under the employee's account. We do not hold
it, so it is harmless to us; the employee can remove it under their Google account's third-party access.
The audit entry records `revoked=True/False`.

## Admin actions (Local)

`POST /api/admin/mailboxes/{invite,reauth,disable,enable,disconnect}` and `GET /api/admin/mailboxes`,
all behind the admin cookie, JSON-only, Host-allowlisted, each audited with the operator's name
(`onboard_invited`, `onboard_connected`, `onboard_denied`, `onboard_expired`, `mailbox_reconnect_required`,
`mailbox_disconnected`, `mailbox_disabled`, `mailbox_enabled`). Details carry the kind only, never a token.

- **Disable** stops polling the slot but keeps its session, so approvals already pending still route.
- **Disconnect** revokes at Google (see the policy above), deletes the stored credential, clears the
  slot's paused flag so the next person is not silently paused, and burns any link still outstanding for
  the slot so it cannot reconnect the slot afterwards. If Google does not confirm the revoke the file is
  still deleted and the audit entry records `revoked=false`; revoke by hand under the Google account's
  third-party access. Nothing retries an unconfirmed revoke.
- **Handing a slot to a different address** (disconnect, then a new invite): the running service builds a
  fresh session for the new mailbox at the next poll, replaces the old one and closes its connections.
  Saved requests, the audit trail and the demonstration state of a hosted slot are stored under the slot
  **plus a hash of the address**, so the new person starts empty and never sees the previous person's
  threads; the previous person's data stays in place under its own key (it is neither deleted nor
  reachable from the new session). Requests the old session held only in memory are dropped. Until the
  swap, a token provider bound to the old address refuses the new person's credential, so nothing is read
  or sent from the wrong mailbox in between. Reconnecting the **same** address keeps the session and its
  history. File accounts keep their old state keys.

## Environment variables

| Variable | Purpose | Status |
|---|---|---|
| `TRANSLOG_TOKEN_ENCRYPTION_KEY` | `<version>:<base64url of 32 random bytes>`, e.g. `1:...`. **Sealed** on `translog-web`. Read from the environment, never from settings. Missing = hosted onboarding off. Malformed = startup refused with a message. | Pending manual action |
| `TRANSLOG_TOKEN_ENCRYPTION_KEY_PREVIOUS` | Optional old key, for decrypting while rotating. | Pending manual action |
| `TRANSLOG_ONBOARDING__PUBLIC_BASE_URL` | HTTPS origin only, e.g. `https://translog-web-production.up.railway.app`. The redirect URI is built from this, never from a request header. | Pending manual action |
| `TRANSLOG_ONBOARDING__GOOGLE_CLIENT_ID` | Client id of a **Web application** OAuth client. | Pending manual action (Google Cloud) |
| `TRANSLOG_ONBOARDING__GOOGLE_CLIENT_SECRET` | Its secret. Sealed. Read at refresh time, so rotating it does not break stored mailboxes. | Pending manual action (Google Cloud) |
| `TRANSLOG_ONBOARDING__INVITE_TTL_HOURS` | Link lifetime, default 72, max 336. Single use regardless. | Optional |
| `TRANSLOG_ONBOARDING__CREDENTIALS_DIR` | Recommended: `/var/lib/translog/credentials`. Default is `credentials/` under the state dir. | Optional |

Hosted slots apply only when the multi-account directory (`gmail.accounts_dir`) is set, as on Railway today.
With any of the public URL, client id, client secret or key missing, the `/onboard` routes answer 503 and
nothing else changes. Only the web service touches Gmail, so the worker needs none of these. Generate a key
with `python -c "from translog_quote.adapters.credentials import new_key; print(new_key(1))"`.

## Google Cloud setup guide

Do the first test with a **dedicated test Gmail account**, never a real employee's mailbox.

1. In the existing project create an OAuth client of type **Web application** (the Desktop client used by
   the CLI cannot register an HTTPS redirect).
2. Authorized redirect URI, exactly: `https://<domain>/onboard/callback` (same origin as
   `TRANSLOG_ONBOARDING__PUBLIC_BASE_URL`; no trailing slash, no query).
3. Consent screen, scopes: `https://www.googleapis.com/auth/gmail.readonly` and
   `https://www.googleapis.com/auth/gmail.send`.
4. **Testing mode:** add every invited address under *Test users* **before** sending its link, or consent
   fails at Google. Cap 100 test users.
5. Copy the client id and secret into the Railway variables above (a person does this; this branch changes
   no live variable).

### Testing-mode limits that matter in operation

- **Refresh tokens for a Testing-mode app are documented by Google to expire after 7 days.** Every hosted
  mailbox then needs a reconnect each week until the app is verified and published. This is an operational
  cost, not a bug: the slot shows *Reauthorization required* and the reconnect flow below applies.
- Our own history is inconsistent with that: slot b's file-based token reportedly survived about 14 days.
  That is unexplained. Do not rely on either; observe a real hosted token's lifetime in Test A below.
- Other documented causes of `invalid_grant`: the employee removed the app's access, a password change
  (Gmail scopes), a token unused for six months, and more than 100 refresh tokens issued to one account
  for this client (the oldest stops working).

### Leaving Testing (not started)

- Documented by Google: `gmail.readonly` is a **restricted** scope and `gmail.send` a **sensitive** scope.
  A restricted scope needs Google's OAuth verification and normally an independent security assessment
  (CASA); a sensitive scope needs verification without the assessment. Both need a public privacy policy
  and terms on a domain you control, an app homepage, and a demo video of the consent flow. None of these
  exist yet. Whether the assessment can be avoided is for Google to say; do not assume it can.
- Until then the realistic production mode is Testing: at most 100 pre-listed addresses and weekly
  reconnects. Whether that is acceptable for the client is a business decision, not a code one.

## Railway deployment checklist (Pending manual action; nothing here was changed by this work)

1. Merge the branch only when the user decides to. Deploys follow `main` and auto-deploy both services.
2. On `translog-web` only: add the variables above; seal the key and the client secret. Generate the key
   once and keep a copy somewhere safe: losing it makes every stored credential unreadable (slots then
   read as needing reconnection and each employee must consent again).
3. Confirm the volume is mounted at `/var/lib/translog` and keep a single replica. Credentials live only on
   that volume; losing it means re-consent for every hosted mailbox.
4. Deploy; open `/admin`; the Mailboxes section should show 16 slots, existing file slots as "file".
5. Run the integration tests below, in order, before any real employee is invited.
6. Rollback: unset `TRANSLOG_TOKEN_ENCRYPTION_KEY` (hosted slots stop being read; file accounts are
   unaffected) or revert the deploy. Stored credential files remain on the volume.
7. If the domain changes, update the Cloud console redirect URI and `PUBLIC_BASE_URL` together, or every
   consent fails with `redirect_uri_mismatch`.

## Integration test plan (none of these has been run)

All use a dedicated test Gmail account added as a Test user, on a staging or personal deployment first.
Fill in the Result column only after a test has actually been performed.

| Test | Steps | Pass when | Result |
|---|---|---|---|
| **A. Happy path** | Invite the test address on a free slot; open the link on another device; consent to both scopes. Send an enquiry to the mailbox and approve the reply. | Slot shows *Connected*; the mail is polled; the reply leaves from the connected mailbox; no secret in logs. Note the token's age when it first fails. | Not run |
| **B. Wrong account** | Invite address X; sign in to Google as address Y. | `wrong_account`; nothing stored; Y's grant revoked only if Y is not connected elsewhere. | Not run |
| **C. Denied / partial consent** | Cancel at Google; separately, untick a permission. | `denied` and `missing_scope`; the same link can be retried while unexpired; slot not connected. | Not run |
| **D. Revocation and reconnect** | Remove the app under the test account's Google access; wait for a poll; then use *Reconnect*. | Slot shows *Reauthorization required*; other mailboxes keep polling; a send on that slot reports the refusal; reconnect restores it without a restart. | Not run |
| **E. Disconnect and reuse** | Disconnect the slot; invite a different test address on it; connect it. | Old grant revoked; credential gone; the new mailbox is polled (not the old one) and starts with no threads; paused flag cleared. | Not run |

Also worth one manual look: a dotted or `+tag` form of the test address, to confirm the fail-closed
`wrong_account` result described above.

## Reconnection and `invalid_grant` (Local)

Read-side and send-side refusals both surface as `GmailAuthorizationRevoked`, the slot shows
**Reauthorization required**, and the poller keeps running for every other mailbox. The read side learns on
the next poll; the send side learns when a send fails, and records it on the slot.

1. Admin clicks *Reconnect* on the slot: a new single-use link is issued for the same address.
2. The employee signs in to the same Google account and consents again.
3. The new credential replaces the old one; the refusals are cleared without rebuilding the session and
   the next refresh uses the new token. Pending approvals are unaffected.

If it keeps failing: the address is not a Test user; the employee consented with a different account
(`wrong_account`); they unticked a permission (`missing_scope`); Google returned no refresh token
(`no_refresh_token`; remove the app under the Google account's third-party access, retry); or the account
passed 100 refresh tokens for this client.

### Backoff, and how often a grant needs renewing

A revoked grant never recovers by retrying, so the multi-mailbox poll does **not** ask Google again at the
normal 2-minute cadence. After a `GmailAuthorizationRevoked` it skips that mailbox and probes again after
10 minutes, doubling to a 2-hour cap; a successful poll or *Reconnect* clears it at once. Every other
mailbox keeps polling on its own schedule and budget. The desk shows the mailbox as *Mailbox down* until a
person reconnects it. Only a new consent fixes this, so it is the only case that asks a human.

Observed 2026-12-09: slot f's `operations_since` was 2026-12-02 08:46:10 and Google first refused its
refresh at 08:46:21 on 2026-12-09, seven days to the minute. That matches Google's documented 7-day
refresh-token life for an OAuth app in **Testing** mode (above). Expect each hosted mailbox to need a
reconnect roughly weekly until the consent screen is published/verified (a Google Cloud decision for the
owner, not a code change). Reconnecting restarts that clock.

### Checkpoints are separate from workflow completion

The Gmail discovery checkpoint (watermark) only has to prove that every message it passed is **durably
accounted for**. It no longer waits for a person:

- A saved clarification draft carries its own thread (with the enquiry) and is restored at startup, so it
  does not hold the checkpoint however long approval takes.
- A client reply that arrives behind an unsent draft is written to a per-mailbox **held-reply ledger**
  (`translog:store:<account>:held-replies`, one `GET` at startup and one `SET` when it changes, no expiry)
  *before* the checkpoint may pass it. When its request stops waiting, the reply is fetched again by Gmail
  id and applied once; the entry is dropped only after that. An unreadable ledger fails closed.
- Mail with no durable record (an extraction outage, an unsaved draft, a failed ledger write) still holds
  the checkpoint, exactly as before.

Mailbox health on the desk: *Live*, *Catching up* (reading a backlog, or something unrecorded is holding
the checkpoint back), *Reconnecting* (a failing poll) and *Mailbox down* (authorisation needed).

## Failure handling (Local)

| Situation | Behaviour |
|---|---|
| Credential file missing or unreadable at start | That slot is left out and logged; the service starts; the desk shows it as needing a reconnect. |
| Wrong or missing encryption key | Treated as revoked for that slot (`GmailAuthorizationRevoked`); no crash; no revoke is attempted. |
| Stored credential belongs to a different address than the running session | Treated as revoked for that session until the replacement session takes over at the next poll. |
| Read grant revoked | Slot flagged for reconnect; other mailboxes unaffected. |
| Send grant revoked | The send fails with `GmailAuthorizationRevoked`; the slot is flagged for reconnect. |
| Disabled or disconnected slot | Not polled. A disabled hosted session is kept so pending approvals still route. |
| File and hosted credentials together | Coexist; a file account wins a slot conflict; the disabled list never stops a file account. |
| Redis unreachable after start | The poller keeps the last disabled list it read. |
| **Restart during a Redis outage** | **Fail closed:** hosted slots are not polled until the disabled list has been read successfully once in the process (file accounts are unaffected). A paused mailbox is never silently re-enabled; hosted mailboxes resume when Redis returns. The desk shows no sign that polling is being held back. |
| Onboarding file store (non-Redis, local use only) unreadable | Reads treat it as empty; **writes refuse** rather than overwrite it, so used-invite markers are not erased. A malformed used-marker reads as used and a malformed pending entry is dropped. |

## Security considerations

- Public surface is `/onboard*` only. An unknown or forged link is a uniform 404 (it proves nothing); a
  genuine link that is expired or used gets a plain status page. A per-IP limiter applies to failed link
  tries; POSTs need JSON content type and an allowed Host; no redirect target comes from input.
- All responses, including the OAuth redirect, carry `frame-ancestors 'none'` and `X-Frame-Options: DENY`
  (the desk is not embedded anywhere; no iframe use was found in this repo or the portfolio), `no-store`
  caching and `no-referrer`. These restrict framing only and do not affect top-level redirects to Google.
  The server drops a connection that sends nothing for 30 seconds; that is a per-read timeout, so a client
  that keeps trickling bytes can still hold a thread.
- Query strings are redacted from request logs written by this server, so the OAuth `code` and `state`
  never reach them; the link secret never leaves the fragment. A test scans captured logs for all three.
  **Not verified:** Railway's own edge or proxy request logs.
- Records hold the refresh token, granted scopes, address and timestamps; the account id is bound as AAD,
  so a record copied to another slot will not decrypt. Writes are atomic, mode 0600.
- Tokens are not written to logs, errors or the audit log. Covered by tests
  (`test_onboarding_log_redaction.py`); the browser side is by design only, not tested end to end.
- **Disable is not an emergency stop:** use *Disconnect*, or the system-wide automation pause.
- **Residual risks, all known and accepted for now:**
  - The invite replacement check is repeated just before the claim, which narrows but does not remove the
    race: a consent already past that point can still complete against a link the admin just replaced. The
    address check still limits it to the intended Google account.
  - The duplicate-address check at invite time is not atomic: two simultaneous admin requests could place
    one address on two slots. Disconnect refuses to revoke a grant another slot uses, which limits the
    damage.
  - A consent state value is consumed before the browser cookie is compared, so someone who learns a state
    value can burn it (the legitimate employee just retries).
  - A valid link can open consents without a rate limit (each pending state expires after 10 minutes).
  - The link stays in the employee's address bar and browser history until used.
  - The limiter keys on the last `X-Forwarded-For` hop. Whether Railway appends the real client address
    there is not verified; behind a shared edge address, ten bad tries could lock out everyone.
  - Reconnect accepts any address that passes the duplicate check, so a slot can be re-pointed to a
    different mailbox; the audit records `reauth=true` but not the address.
  - The audit `by` name is free text behind one shared admin secret, so it is not proof of who acted.
  - The success page text can be spoofed with a crafted `?result=connected` URL; it is cosmetic only.
  - Anyone holding a live link and signed in to the *intended* Google account can connect it. Treat the
    link like a password until used; the TTL is 72 hours.
  - A disconnected slot's session keeps polling, and failing, until the next restart or reconnect.
  - The `reset_state` demo tool only knows file accounts, so a hosted slot's saved state (kept under
    `<slot>-<address hash>`) is never cleared by it.
  - A new hosted mailbox's first mail cutoff is its connection time (not the desk-wide
    `TRANSLOG_DEMO__OPERATIONS_SINCE`), so it never reads the employee's older inbox; a test covers it.
  - A request an operator started on a slot's previous person is not carried to the next person; it stays
    under the old key and needs a manual look if it mattered.

## Automated tests

Run from the repository root, exactly as before: `pytest -q`, `ruff check .`, `mypy src`, `git diff --check`
and `node tests/js/<file>.test.js` for each file in `tests/js`. `mypy .` still fails by design.
New in this work: `test_onboarding_service.py`, `test_onboarding_routes.py`, `test_onboarding_store.py`,
`test_onboarding_log_redaction.py`, `test_gmail_web_oauth.py`, `test_gmail_token_provider.py`,
`test_encrypted_credential_store.py`, `test_hosted_accounts.py`, `test_onboard_ui_js.py` and
`tests/js/onboard_ui.test.js`.

## Production readiness

**Completed (Local):** encrypted store; invite, consent and callback flow with mocked Google; wrong-account,
denied, missing-scope, no-refresh-token and replay handling; revoke policy; fail-closed outage behaviour;
session replacement and state isolation on reassignment; admin actions and audit; log redaction; framing
and socket-timeout hardening; file and hosted accounts together.

**Pending manual action:** create the Web OAuth client and redirect URI; add Test users; set the Railway
variables; run Tests A–E; observe a real token's lifetime; confirm Railway's edge logs and
`X-Forwarded-For` behaviour; take a copy of the encryption key.

**Blocked:** leaving Testing mode. It needs Google verification (restricted `gmail.readonly`, probably with
a third-party assessment), a public privacy policy, terms and a demo video, none of which exist. Until then
every hosted mailbox is limited to 100 listed addresses and a weekly reconnect.

## Not built (future)

Email to the owner with a reconnect link when a token is revoked; retrying an unconfirmed revoke;
migrating existing file accounts to the hosted store (optional, per slot, reversible); external KMS for the
key; Workspace domain-wide delegation (only for owners with a Workspace domain, not plain `@gmail.com`); a
Redis-backed credential store behind the same port; a desk signal when polling is held back; a public
privacy policy and terms.

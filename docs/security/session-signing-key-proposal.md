# Proposal: a separate session-signing secret and trusted cookie issuance

Status: **design only, not implemented.** Written against production SHA `697b9e5`
and the minimal fix `security/shared-session-disabled` (`ff1db74`).

## 1. The finding, independently assessed

Every desk cookie is `HMAC-SHA256(key, payload)`, and the key is the dashboard
credential's `key` (`admin.py:_credential_from`):

| Where the dashboard password lives | Signing key | Knowing the password is enough to forge a cookie? |
|---|---|---|
| environment (`TRANSLOG_DASHBOARD_TOKEN`) | the token itself | **Yes**, offline, no sign-in |
| rotated in the admin console | the stored scrypt hash | No (the hash is not the password) |

Which row production is in is shown by the admin console ("source": `env` or
`admin`); it was **not** checked here (it needs an admin session; Redis is off-limits).

When the key is the token:

- Anyone holding it can mint `"<expiry>.<email>.<hmac>"` for any roster email, an
  administrator included, with no password and without signing in (verified on the
  synthetic desk: 200, `is_admin: true`). The roster check added by session
  revocation still requires the email to be on the roster, which is not secret.
- It can also be recovered **offline from one observed cookie**; the sign-in rate
  limiter does not apply. Synthetic demo: a 4-character token fell in 1.5 s on one
  Python thread (about 360 k guesses/s). Assuming a GPU class rate of 1e10 guesses/s
  (an assumption, not measured here): 8 random lowercase/digit characters fall in
  seconds; 10 random alphanumerics in about 2.7 years; 12 in about 10,000 years;
  16 or more is out of reach. The startup check only *warns* below 20 characters.
- Where the token travels widens who can forge: the Railway variable (readable by
  project members), any operator machine's `.env.worker` (the healthcheck reads it),
  and anyone it was ever pasted to.
- Blast radius of a forged session: read that operator's mailbox state, act as that
  person on every human gate (the audit names the real person), run `poll` and the
  desk-wide pause/resume. With sending off today nothing leaves the building; if
  sending were ever enabled, an approval would be a real email. A forged *desk* admin
  does not reach the admin console: it has its own cookie and key (verified: an admin
  console cookie is refused on the desk and the reverse).
- Severity: **high when the key is an env token** that is short, reused, or has been
  exposed; **low when it is a long random value that has stayed secret**; **not
  exploitable when the password was rotated in the console**.

Root cause: one value is simultaneously a password (shared recovery login), a signing
key, and an ops-tooling credential. Possession of a *password* must not be enough to
*issue* a session.

## 2. Design

### 2.1 A dedicated signing key
- `TRANSLOG_SESSION_SIGNING_KEY`: at least 32 random bytes (43+ base64url characters),
  generated offline, never typed by a person, never a sign-in password. It lives only
  in the web service's environment: not on the worker, not in `.env.worker`, not in the
  preview, not in any tool.
- Startup fails closed when authentication is on and the key is missing, short, or
  equal to the dashboard token, the admin secret or the healthcheck token (the same
  distinctness rule `ops_summary.configured_token` already applies). Today a missing or
  short token only warns.
- Optional `TRANSLOG_SESSION_SIGNING_KEY_PREVIOUS` is verify-only, for a rolling key
  change without signing everyone out. Cookies carry a key id (`kid` = first 8 hex of
  `sha256(key)`), so the right key is picked without trying both.

### 2.2 Cookie v2, with purpose separation
```
v2.<kid>.<role>.<expiry>.<iat>.<b64url(username)>.<b64url(hmac)>
hmac = HMAC-SHA256( HKDF(key, info="translog/<role>-session/v2"),
                    "translog-session-v2|" + role + "|" + expiry + "|" + iat + "|" + username )
role in { "user", "shared", "admin" }
```
- Domain separation: a `user` cookie can never validate as `shared` or `admin`, and the
  admin console's cookie uses its own derived sub-key, so no cookie crosses roles.
- Usernames are base64url encoded, so the parser no longer relies on splitting on `.`
  (email addresses contain dots).
- Verification is unchanged in spirit: constant-time compare, expiry check, then the
  existing per-request roster check (a removed operator is still 401 at once).
- 12-hour desk lifetime and 2-hour admin lifetime are kept.

### 2.3 Trusted issuance
A cookie is minted only inside the web process, and only after a server-side check:
- **Operator**: email on the roster **and** password verified against the scrypt hash in
  the user store (as today).
- **Shared recovery**: dashboard password verified **and** `TRANSLOG_DISABLE_SHARED_LOGIN`
  not set (as today, plus the minimal fix on the verify side).
- **Admin console**: admin secret verified (as today).

The dashboard password and admin secret stop being keys at all; knowing them can open
the matching sign-in route (rate-limited) and nothing more. The signing key is the only
thing that can create a cookie without a sign-in.

### 2.4 Revocation
- Stateless expiry plus the per-request roster check, as today.
- Optional phase 2: a single "not before" epoch (`min_iat`) in the existing admin store,
  cached for the same 30-60 s as the dashboard credential (one Redis read per window,
  not per request, since Redis is billed per command). An admin-console action
  "sign everyone out" raises it, so sessions can be revoked without a redeploy or a key
  change. Cookies already carry `iat` for this.

### 2.5 Behaviour that changes
- Rotating the dashboard password (console or env) **no longer signs sessions out**, since
  it no longer signs anything. Today's tested behaviour ("rotating the dashboard password
  signs operators out") is replaced by: rotate the signing key, or raise the epoch.
- Rotating the admin secret keeps the rotating admin signed in (as today).

## 3. Migration effects

| Area | Effect |
|---|---|
| Active operator sessions | All v1 cookies are invalid at deploy. Operators see a 401, are sent to `/login`, and sign in again with their own email and password (no data migration, passwords already in the user store). At most one re-login per operator, within 12 h of the deploy. |
| Admin console | The admin cookie format changes; admins sign in again with the admin secret (2 h lifetime anyway). Admin secret and its rotation behaviour are unchanged. |
| Shared recovery login | Unchanged and still disabled in production by the switch. |
| Operator login / signup | Same routes, same password rules and rate limits; only the cookie format differs. |
| Worker, Gmail, Redis data, queue | None. The worker never sees the key. |
| Healthcheck | `_authed_state` signs in with the shared password and already fails with the switch on; use the `--ops` bearer path (unaffected). Remove the dashboard token from `.env.worker` once nothing else needs it. |
| Hosted staging preview | `preview_guard` forbids any `TRANSLOG_*` variable outside a small allow-list, so `TRANSLOG_SESSION_SIGNING_KEY` must be added to that allow-list and set on the staging service (a staging variable change, owner-approved). The preview's reviewer password stays the preview token. |
| `intake-predeploy-guard.py` | Pins the `TRANSLOG_*` variable set in disconnected-intake mode; it is not wired into `web.railway.json` today. If it is re-enabled, the new variable must be allowed. |
| Tests | 7 test files (about 18 call sites) mint cookies directly with the dashboard token (`_mint_session`, `_mint_user_session`); the rest go through the sign-in routes. They move to a shared fixture that sets the signing key. |
| Rollback | Redeploying the previous SHA brings back v1 cookies (everyone signs in again) and ignores the extra variable. |

Dual-accept (honouring v1 cookies for up to 12 h) is possible but **not recommended**: it
keeps the forging path alive for the whole window. A hard cut costs each operator one
login.

## 4. Test plan (for the implementation branch)
- v1 cookies, and cookies signed with the dashboard token or admin secret, are refused
  on every protected route, with and without `If-None-Match`.
- A cookie minted with the token for any roster email, administrator included, is 401.
- Cross-role: `user` cookie as `admin`/`shared`, admin cookie on the desk, each 401.
- Tampered role, expiry, iat, kid or username; truncated, empty and expired cookies.
- Key changes: previous key verifies, then expires; unknown `kid` is 401.
- Startup refuses a missing, short or reused key (parameterised).
- Operators, administrators, roster removal, mailbox rescope, ETag/304 and gzip paths are
  unchanged on the new cookie.

## 5. Open questions for the owner
1. Is production's dashboard password `env` or `admin` sourced? (admin console, read-only.)
2. Is a hard cut at an off-hours deploy acceptable?
3. Is the "sign everyone out" epoch (phase 2) wanted now or later?

## 6. Design review (fail-closed startup, hard cut, trusted issuance, compatibility)

Reviewed against `697b9e5`/`ff1db74`. The design in sections 2-3 stands; the review adds
these requirements and corrections.

**Fail-closed startup**
- Today only a *missing* token on a public bind refuses to start; a short one logs a
  warning (`_MIN_TOKEN_CHARS`). The new key must refuse in both cases on any non-loopback
  bind: missing, under 32 bytes, or equal to the dashboard token, admin secret or
  healthcheck token (extend `ops_summary.configured_token`'s distinctness rule to the key).
- **Correction to the draft:** `_authenticated()` returns `True` when no dashboard
  credential exists (`credential is None`). That "open when unconfigured" branch must be
  keyed on the signing key and allowed on loopback only, or a public process with the key
  unset would serve unauthenticated.
- Length and distinctness can be checked; entropy cannot. The runbook must say how to
  generate it (`python3 -c "import secrets; print(secrets.token_urlsafe(48))"`).
- The key lives on `translog-web` only. Anyone who can read Railway variables can read
  it, as they can read the Redis and Gmail secrets today; the gain is that it is never
  typed, shared, or held by operator tooling, not that it is hidden from project admins.

**Hard cut**
- All v1 cookies fail verification at deploy, with no dual-accept window. Each operator
  signs in once; pending requests and decisions are untouched (they live in Redis, not
  in the cookie).
- `/login` and the page already redirect a 401 to sign-in; the live page clears its
  ETag on 401 (egress work), so no stale 304 can survive the cut.
- Rollback to a v1 SHA restores v1 verification and ignores the extra variable.

**Trusted issuance** (every minting site, so none is missed)
`_mint_user_session`: `_verify_operator` (roster entry with a slot, then password hash)
and `_do_signup`; `_mint_session`: shared sign-in (password, switch off) and the admin
console. After the change `_mint_*` takes the signing key from one function and nothing
else can reach it; tests assert there is no other caller.
- Adjacent, pre-existing and out of scope: `_do_signup` lets the first claimant of a
  roster email that has no password yet set it. Roster emails are not secret, so an
  unclaimed account can be taken by anyone who can reach `/signup`. Worth a separate look.

**Compatibility**
- `Settings` uses `extra="ignore"` for the environment: loading with an unknown
  `TRANSLOG_*` variable present was verified; a new variable cannot break startup.
- `preview_guard.ALLOWED` must add the key for the hosted preview (staging change).
- `deploy/railway/intake-predeploy-guard.py` pins a digest of all `TRANSLOG_*` settings.
  Nothing in `deploy/` or `.github/` references it, but if a Railway dashboard predeploy
  command does, adding the variable fails that guard: **owner to check the dashboard**.
- The admin console cookie moves to a derived sub-key (not the admin secret itself), so a
  leaked admin secret also stops being a forging key.
- Admin-console "rotate dashboard password" currently signs everyone out; that tested
  behaviour changes (section 2.5), so the console needs its own "sign out everyone" action
  (the epoch) before the dashboard password stops being the revocation lever.

**Verdict:** sound to implement as a separate, reviewed branch. Not required for the
minimal fix, and not a substitute for rotating a weak or exposed token now.

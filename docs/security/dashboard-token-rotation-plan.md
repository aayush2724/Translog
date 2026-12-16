# Plan: rotate `TRANSLOG_DASHBOARD_TOKEN`

Status: **plan only; nothing has been rotated.** Owner-run; no step here is automated.

## 0. First, find out what actually signs production's cookies
Open the admin console (`/admin`, admin secret) and read the "source" of the dashboard
secret. It never shows a value or a hash.

- **`admin`** (rotated in the console earlier): the cookie key is the *stored hash*. Knowing
  the password does not allow forging, so this rotation is lower priority, and changing the
  environment variable would do **nothing** (the stored record overrides it). Use the
  console route (A below).
- **`env`**: the key is the variable itself. Rotate it (B below).

## 1. Prepare (no production change)
1. Generate the new value on a trusted machine, not in a chat or a shell history file:
   `python3 -c "import secrets; print(secrets.token_urlsafe(48))"` (64 characters, about
   288 bits). Store it in the password manager and the platform's sealed variable store.
2. List every consumer of the old value and plan to update each:
   - Railway `translog-web` variable `TRANSLOG_DASHBOARD_TOKEN`.
   - `.env.worker` (or any file) used by `python -m translog_quote.ops.healthcheck`. Prefer
     the `--ops` bearer path (separate token), which does not need the dashboard value.
   - Anything else that ever held it (password managers, notes, old laptops): treat as
     exposed and delete.
3. Confirm the minimal fix `security/shared-session-disabled` is deployed first, so shared
   cookies are already refused and the rotation is the only remaining step.
4. Choose an off-hours window, announce one forced re-login to operators.

## 2. What the rotation does to sessions
| Session type | Effect |
|---|---|
| Per-user desk cookies (operators and desk admins) | Invalid immediately after the key changes. 401, redirect to `/login`, operators sign in again with their own passwords (unchanged). No data loss; pending decisions stay pending. |
| Shared dashboard-token cookies | Invalid (already refused with the switch on). |
| Admin console cookie | Unaffected (own key), unless the new value equals the admin secret, which the console refuses. |
| Operator passwords, roster, user store | Unchanged. |
| Worker, Gmail, Redis data | Untouched. |

Timing: path A takes effect at once in the serving process (the credential cache is dropped
on rotation; its 30 s bound only matters for a change made outside that process); path B
takes effect when the redeployed process starts.

## 3. Rotate
**A. Console path (source `admin`)**: admin console -> rotate "dashboard" with the current admin
secret and the new value. The old sessions die with the old hash. No deploy.

**B. Environment path (source `env`)**: set `TRANSLOG_DASHBOARD_TOKEN` on `translog-web` to the
new value and redeploy that one service (owner-approved). The healthcheck and any tool
using the old value must be updated at the same time.

## 4. Verify (owner or a named reviewer)
1. `/health` and `/health/ready` are 200; an unauthenticated state read is 401.
2. An operator signs in with their own email and password and the desk loads; the 3 s
   refresh shows 304s.
3. A cookie signed with the **old** token is refused: from a trusted machine, with the old
   value held locally, mint `<expiry>.<hmac>` (or a per-user one) and request
   `/api/live/state`; expect 401 and no data.
4. The admin console still signs in with the admin secret.
5. Logs show no 5xx and the mailbox poller still reports every ~91 s.

## 5. Rollback
Operators never use the dashboard token to sign in, so a rotation is very unlikely to break
the desk; what can break is tooling that still holds the old value (the healthcheck). Fix
that forward. If a real rollback is needed: path B, set the variable back and redeploy;
path A, rotate again (the console accepts any value that differs from the secrets in use).
Either way every session is invalidated once more, and the old value is a known-exposed
key again, so retire it immediately after.

## 6. After the separate signing key ships
Rotating the dashboard password will no longer sign anyone out (see
`session-signing-key-proposal.md`); use the signing-key rotation or the "sign everyone out"
epoch instead.

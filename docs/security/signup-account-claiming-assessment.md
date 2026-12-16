# Assessment: `/signup` account claiming

Baseline `697b9e5` (the `/signup` code is byte-identical in `ff1db74`). Code review plus
synthetic fixtures only (`example.com` emails, a temporary state directory). No production
system, account, credential, Redis key or Railway setting was touched.
Evidence: 7 probe tests, all passing, i.e. every finding below reproduces. The file is kept
out of the repo because it asserts the vulnerable behaviour:
`/tmp/claude-1000/s/236076599414/scratchpad/test_signup_claiming_probe.py`.

## Verdict
**Yes, confirmed.** For any roster email that has no stored password, `POST /signup`
registers it for the first caller, with no proof of owning the email, no invite and no
secret, and signs that caller in as that person. Registered accounts are not takeable
through `/signup` in normal operation, with two narrow exceptions (Q3).

## Answers

**Q1. Is knowing an active roster email enough to register the account?**
Yes, if no password is stored for it. The handler checks only: same-origin/JSON, the email
has a mailbox slot on the roster, and `store.password(email) is None`. There is no email
verification and no secret. Roster emails are not secret (colleagues' addresses; the 403
vs 409 vs 400 responses below also confirm them). Reachability: the desk is on a public
Railway domain; the Host allowlist stops cross-origin browsers, not a direct request.

**Q2. Can an unregistered operator or administrator identity be claimed?** Yes, both.
- Operator: the claimant gets that operator's session: their mailbox slot's enquiries,
  extracted shipments and rates, the original-message viewer, and every individual-only
  action. `by` is overwritten from the session, so the audit trail names the real person.
  Verified: shared token gets 403 on `request/confirm-enquiry`; the claimed session reaches
  the handler (409).
- Administrator: admin is `role: "admin"` in the env roster. An unclaimed admin email
  claimed through `/signup` returns `is_admin: true` (all-accounts view, handler column).
  The admin **console** is a separate cookie, key and secret and is not reached (verified
  in earlier work). The real owner is then locked out: their own signup returns 409 and their
  login 401 until an admin resets it.
- Persistence: the attacker's password remains valid until an admin reset.

**Q3. Are registered accounts protected?** Mostly.
- Normal case: signup on a registered email returns 409; the original password still works
  and the attacker's does not (tested).
- **Exception A, read-failure fail-open.** `RedisUserStore.password()` returns `None` on
  *any* read error ("a read never raises"), and signup reads "None" as "unclaimed", then
  `hset`s over the existing hash. If the read fails (Redis blip) while the write succeeds,
  a registered account is overwritten and the attacker is signed in (modelled and tested
  with a store whose read fails). Requires an infrastructure fault plus attacker timing;
  low likelihood, but it turns a transient fault into account takeover.
- **Exception B, TOCTOU.** Check-then-set is two commands (`hget`, then `hset`, not
  `HSETNX`). Two concurrent claims of one unclaimed email both get 200 and the later write
  wins (tested). It lets an attacker overwrite the real person's first registration if
  they land inside the gap.
- Takeover of a registered account by other means (guessing the password, forging a cookie
  with a known signing key) is covered by the sign-in limiter and the signing-key work.

**Q4. Do all signup and reset paths enforce identity verification?** No.
- `/signup`: none (above).
- Admin reset (`users/reset`, admin-gated): authorised, but it only deletes the hash. That
  **reopens the same unauthenticated claim** for anyone, not just the operator, and it
  leaves the account's existing cookies valid for up to 12 h (tested), so a reset does not
  evict a compromised session. It also accepts any email.
- No self-service password-reset flow exists (good: nothing to abuse); the only reset is the
  admin one.
- Detection and abuse limits: a successful claim writes **no log line and no audit event**
  and clears the limiter; 409 and 400 answers never count as failures, so probing a known
  roster email is unlimited (60/60 calls unthrottled in the test), while only off-roster
  guesses reach the 429. The code comment claims the endpoint "never confirms which
  addresses exist"; it does: 403 = not on roster, 409 = registered, 400 (short password) =
  on roster and unclaimed. That last answer lets an attacker find unclaimed accounts without
  claiming them.
- Other identity paths: `/login` (password hash, per-IP limiter), shared login (switch,
  `ff1db74`), admin console (admin secret). Hosted Gmail onboarding uses a one-time link
  shown once to an admin: the right pattern, just not used for operator accounts.

## Exploitability, impact, priority
- **Exploitability:** trivial when the preconditions hold: one unauthenticated request. The
  preconditions are network reach to the desk (true), a roster email (not secret), and the
  account being unclaimed (**unknown, production state not read**).
- **Impact:** high for an operator account (customer enquiry and quote data for that mailbox;
  approve/decline and confirm actions recorded as that person; lock-out of the real
  owner); higher for an unclaimed admin (all mailboxes). Mitigated today: outbound sending is
  off, so nothing is emailed to a customer; the admin console is not reachable this way.
- **Priority: P1.** It needs no secret, unlike the signing-key forgery, so on exploitability
  it ranks at or above it, but it is bounded to accounts that are still unclaimed, which an
  owner can close in minutes (below). Fix it before the signing-key work and before any
  roster addition goes live.

## Immediate, no-code mitigation (owner)
1. Find out who is unclaimed. The console's roster list does not show password status; the
   only current oracle is the unsafe one above. Do not probe production with `/signup`.
   Instead ask each named person whether they have signed in before, or have the owner
   review the user store through an approved operations path.
2. Have every unclaimed roster operator, **Arayna, AMD Sales and Ajay Shukla included if
   they are not yet registered**, register now, in one session while they are on the line.
   The first claim closes the window.
3. Do not add roster entries or run `users/reset` until the fix below is live, except while
   the person is ready to register immediately.

## Minimal remediation (preserves onboarding)
Three small changes, in one reviewed branch, no new secret and no change for registered
operators:

1. **Admin-issued one-time setup code (closes Q1-Q2, Q4).**
   - New admin-gated route `users/invite` takes an email on the roster and returns a
     random single-use code **once** (same pattern as the mailbox invite link). Store only
     its hash, bound to that email, with an expiry (48 h). A reset also issues a code.
   - `/signup` requires `username`, `password`, `code`. It verifies the code in constant
     time, consumes it atomically, then sets the password. Wrong, missing, expired or reused
     code, off-roster email, and already-registered email all return the same 403 and all
     count as limiter failures, which removes the 403/409/400 oracle.
   - The admin passes the code to the person over a channel they already trust (call,
     chat). The system sends no email, so this works with outbound sending off.
2. **Atomic claim (closes Q3 exceptions A and B).** `set_password_if_absent` (Redis
   `HSETNX`; file store under its lock) returning whether it won; signup uses it and returns
   409 otherwise. A failed read can then no longer overwrite, and two claims cannot both win.
3. **Evidence and reset hygiene.** Audit and log every claim and every invite or reset (who,
   email, never the code or password). On reset or invite, also stop honouring the
   account's older cookies: v1 cookies embed their expiry and the lifetime is fixed, so
   issue time is `expiry - 12 h`; keep a per-user "not before" (a new field with a default,
   so old records load) and reject earlier cookies. Add `has_password` to the admin roster
   list so the owner can see unclaimed accounts without probing.

Compatibility: registered operators change nothing (login untouched); the three named
people each get one code from the admin and sign up as today; roster, scope, admin role, the
admin console and the shared-login switch are unaffected. A roster email with a stored
password and no code still logs in normally.

## Proposed tests (add with the fix)
- Signup with no code, a wrong code, another email's code, an expired code and a reused code
  are each refused with the identical response, count against the limiter, and write nothing.
- A valid code registers that email once, signs in the right person, and is single-use.
- An unregistered operator and an unregistered admin cannot be claimed without a code; the
  claimed admin gets `is_admin` only through a coded signup.
- Registered email: signup (with or without a code) never changes the hash.
- Store read failure during signup does not overwrite (atomic write refuses); a failed
  write returns 503 and consumes nothing.
- Two concurrent coded claims: exactly one 200.
- Reset: old cookies are refused afterwards, the email cannot be claimed without a new code,
  and the reset is audited. Roster removal still wins over everything.
- Response and timing parity: off-roster, registered and unclaimed emails are
  indistinguishable to an unauthenticated caller.
- Audit: a claim, an invite and a reset each write one event with no secret material.
- Regression: operator login, shared-login switch, admin console and the signing-key tests
  unchanged; `extra="forbid"` models accept old payloads (defaults on new fields).

## Rollout order
1. Owner confirms (or forces) registration of every unclaimed operator now.
2. Implement the three changes on a branch from `ff1db74` (or the then-current baseline);
   regression and container CI; synthetic smoke.
3. Deploy with the shared-session fix, web only, owner-approved. Registered operators are
   not signed out.
4. Then the signing-key work.

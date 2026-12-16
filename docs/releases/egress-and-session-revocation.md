# Release record: /api/live/state egress + roster session revocation

Web-only. Gmail polling, the worker, WebCargo, Redis data, Railway variables and
outbound sending are untouched. Production sending stays off
(`TRANSLOG_GMAIL__SEND_ENABLED=false`); no setting, maintenance flag or
automation-pause behaviour changes.

- Production baseline and immediate rollback target:
  `aabbb029c0c643a3986495c09840b79a69f043da` (web deployment `566f47ae`).
  Its commit message reads "UNVALIDATED: static review only"; this release
  validates only its own changes.
- Integrates two reviewed changes onto that baseline, each cherry-picked once
  (`git log -x` trailers name the source commits): the egress work
  (`2e918e5` lineage) and session revocation (`60bfcd2`). The duplicate mypy
  annotation fix (identical on both branches) is applied once.

## 1. Egress: `/api/live/state`

- gzip when accepted and at least 1 KiB (level 6); strong ETag over the exact
  per-session response bytes, encoding-specific; `If-None-Match` handled with weak
  comparison; 304 carries `ETag`, `Cache-Control: no-store`,
  `Vary: Accept-Encoding, Cookie` and every standard security header.
- The tag is computed only after authentication, roster check and mailbox scope,
  so it is scoped by construction. The page keeps the tag in memory only.
- Page: no polling while the tab is hidden, immediate refresh on becoming
  visible, the 3 s interval kept, one read in flight, stale reads discarded after
  an action or a view change.
- Freshness: production polls every 90 s (`TRANSLOG_DEMO__POLL_INTERVAL_SECONDS`,
  observed about 91 s); `poll.last_checked_at` is in the body and the tag, so a new
  poll always reaches the page. A 304 saves bytes, not server CPU.
- gzip level benchmark (synthetic 3.6 MB, median of 5): level 1 about 632 KB / 7 ms,
  level 3 about 459 KB / 19 ms, level 6 about 332 KB / 37 ms (realistic mix). Level 6
  kept: roughly 65x cheaper overall at list prices (verify against the bill).

## 2. Session revocation

A per-user cookie is stateless and used to outlive removal from the roster, so a
removed operator kept every action that names no request (`poll`,
`automation/pause`, `automation/resume`) until the cookie expired (about a day).
Every request now re-checks the cookie's operator against the CURRENT roster (same
bar as sign-in: present, with a mailbox slot). A removed operator gets 401 on every
protected route, with or without a previously valid `If-None-Match`.

- `TRANSLOG_USERS` is re-read each request: removal applies on the next request
  after the process has the new value (an env change is a redeploy).
- The dynamic roster store is cached for at most 30 s (one store read per window,
  not per request, since Redis is billed per command), so a removal made there
  applies within that window. Inside it a removed dynamic operator's valid tag can
  still match; after it, the same tag is 401. There is no in-app removal route.
- A failed dynamic-store read reads as empty and fails closed for dynamic
  operators; a malformed `TRANSLOG_USERS` signs everyone out (previously: an empty
  desk but live poll/pause).
- Unchanged: mailbox scope, administrator role, sign-in, the admin console's own
  cookie, and the shared dashboard-token session (see the known issue below).

## Known issue, not fixed here

`docs/known-issues/shared-session-stale-cookie.md`.

## Release-process exception (not a passing gate)

The PR-only `trusted-ancestry-gate` **failed** on the earlier draft PR #49 (closed,
not merged): "head does not merge cleanly into main". The conflict is in
`src/translog_quote/adapters/email/gmail.py` and pre-exists these changes: the
production baseline `aabbb029` conflicts with `main` in the same file. The owner
decided not to rebase or merge into `main`; this integration branch also targets
no PR. What was run instead: `scripts/ci/verify_clean_ancestry.sh` (baseline is an
ancestor, no forbidden object reachable), regression and container validation on
the exact integrated SHA, and GitGuardian on the earlier PR head (pass). The gate
remains red for this lineage until `main` is reconciled.

## Validation

- Tests: unit and HTTP suites, JS UI suite, the egress contract
  (`tests/unit/test_live_state_egress.py`), revocation
  (`tests/unit/test_roster_session_revocation.py`, every one of the 17 actions plus
  reads) and the cross-feature file
  (`tests/unit/test_live_state_roster_integration.py`: 401 versus 304, removed
  operators, mailbox changes, the 30 s window, shared sessions).
- Synthetic smoke: `scripts/perf/live_state_smoke.py` against any synthetic desk
  (`python -m translog_quote.ops.preview_desk serve` with `TRANSLOG_PREVIEW=true`);
  it refuses a non-loopback host unless `--allow-host` matches and never prints bodies.
  The hosted preview cannot exercise roster removal (its guard forbids
  `TRANSLOG_USERS`), which is covered by the HTTP tests and the local live-socket run.

## Rollback (rebuild-based), target `aabbb029`

The older deployments are REMOVED, so a rollback is a rebuild, not an instant
revert. Owner approval is required, as for any deploy.

1. The build inputs (`deploy/`, `pyproject.toml`, `uv.lock`, `.dockerignore`) are
   identical between `aabbb029` and this release, so the rebuild uses the same
   Dockerfile, constraints and `web.railway.json`; a local build of
   `Dockerfile.web` at `aabbb029` succeeded. No variable or service setting changes.
2. Deploy `aabbb029c0c643a3986495c09840b79a69f043da` to `translog-web` only, by the
   route used for the current deployment. Never touch `translog-worker`.
3. Verify: `/health/ready`; `python -m translog_quote.ops.healthcheck --url <desk>
   --env-file .env.worker`; logs show `Poll N done` about every 91 s;
   `TRANSLOG_GMAIL__SEND_ENABLED` still `false`; the worker still `368ebd59` on
   `1b2bfc0`.
4. Compatibility: no stored state, queue or Redis format changes. A tab open across
   a rollback keeps the new page script; the old server ignores `If-None-Match` and
   answers 200 without an ETag, and the page then stores no tag. Rolling back also
   restores the old roster behaviour (removed operators keep their cookie).

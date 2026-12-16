# Release record: /api/live/state egress optimisation

Web-only change. Gmail polling, the worker, WebCargo, Redis data, Railway
variables and outbound sending are untouched.

- Production baseline: `aabbb029c0c643a3986495c09840b79a69f043da` (web deployment `566f47ae`).
- Code change: gzip, scoped ETag/304, hidden-tab pause, stale-read discard
  (`server.py`, `static/live.js`). Gzip level 6 is kept (see benchmark).
- Immediate rollback target: `aabbb029c0c643a3986495c09840b79a69f043da` itself
  (the current production deployment `566f47ae`, image digest recorded by Railway).
  The older `2117d90c` (deployment `c93542f7`, REMOVED) is a fallback only.
  The baseline commit message says "UNVALIDATED: static review only"; this release
  adds no validation of the baseline, only of its own change.

## Release-process exception (not a passing gate)

The PR-only `trusted-ancestry-gate` **failed** on draft PR #49 (closed, not
merged): "head does not merge cleanly into main". The conflict is in
`src/translog_quote/adapters/email/gmail.py`, and it pre-exists this change:
the production baseline `aabbb029` conflicts with `main` in the same file. The
owner decided not to rebase or merge into `main`. What did pass for the exact
head: GitGuardian, `clean-ancestry` in both workflows (baseline is an ancestor,
no forbidden object reachable), regression and container validation.

## Benchmark: gzip level 1 vs 3 vs 6 (synthetic, median of 5)

| payload | size | L1 bytes / ms | L3 bytes / ms | L6 bytes / ms |
|---|---|---|---|---|
| repeated JSON | 3.6 MB | 589 KB / 6.9 | 426 KB / 18.5 | 301 KB / 34.6 |
| realistic mix | 3.6 MB | 632 KB / 7.1 | 459 KB / 19.3 | 332 KB / 37.1 |
| random hex (worst case) | 3.6 MB | 1077 KB / 12.8 | 733 KB / 25.6 | 651 KB / 35.4 |

Level 1 is about 5x cheaper in CPU but sends about 1.9x the bytes. At list
prices (egress about $0.05/GB, CPU about $20 per vCPU-month; verify against the
current bill) one realistic 3.6 MB response costs about $2e-7 more CPU at level 6
and about $1.5e-5 more egress at level 1, so level 6 is roughly 65x cheaper
overall. Compression only runs on a 200, which is about 1 request in 30 at the
production cadence. Decision: keep level 6, no code change.

## Freshness

Production polls the mailbox every 90 s (`TRANSLOG_DEMO__POLL_INTERVAL_SECONDS`,
observed ~91 s between polls). `poll.last_checked_at` is part of the body and the
ETag, so a new poll always reaches the page, and in between about 29 of 30 three
second ticks can be 304s if nothing else changed. A 304 saves bytes, not server
CPU: the snapshot is still built and hashed.

## Synthetic smoke test (no production credentials)

`scripts/perf/live_state_smoke.py` measures compressed size, 304 behaviour,
headers and latency against any synthetic desk, and server CPU with `--pid` on
the same machine. It refuses a non-loopback host unless `--allow-host` matches,
and never prints bodies. The synthetic live desk is
`python -m translog_quote.ops.preview_desk serve` (needs `TRANSLOG_PREVIEW=true`
and a throwaway `TRANSLOG_DASHBOARD_TOKEN`; reviewer login is
`reviewer@preview.invalid` with that token). Local result, 42 KB snapshot,
200 requests per loop: gzip 3.76 KB (11.3x, -91.2%), 304 = 443 B of headers
(-99.0%); server CPU per request 304 2.55 ms, 200 gzip 3.55 ms, 200 identity
2.60 ms; all checks passed. For the hosted preview, run it with
`TRANSLOG_SMOKE_COOKIE` and `--allow-host`, and read CPU from the platform
metrics over the same window.

## Roster-removal finding (pre-existing, unchanged by this release)

Synthetic fixtures (`tests/unit/test_roster_removal_scope.py`), run on both the
baseline `aabbb029` and this release with identical results. An operator removed
from `TRANSLOG_USERS` keeps a validly signed cookie until it expires (about a
day); sessions are not checked against the roster.
- Resolves to no mailbox (`_UNRESOLVED_SLOT`): `/api/live/state` and the archive
  return empty scope; `original` and `quotation/preview` return 403; all 17
  actions return 403 when they name a request of the former mailbox or of
  another one (34 of 34 combinations). A stale ETag never validates (scope changes the body).
- **Not slot-scoped, so still allowed (200):** `poll`, `automation/pause` and
  `automation/resume`, which name no request. These are desk-wide controls open to
  any signed-in operator by design, so a removed operator keeps them until the
  cookie expires, and the `by` name is free text. Sending stays off in production.
- Not caused or worsened by the egress change (same outcome on the baseline).
  Suggested separate fix: treat a username absent from the full roster as
  unauthenticated in `_authenticated()`. Not made here: it changes sign-in behaviour
  and needs its own review.

## Rollback (rebuild-based)

Target: `aabbb029c0c643a3986495c09840b79a69f043da`, on `translog-web` only. The old
deployments are REMOVED, so there is no instant revert: a rollback is a rebuild of
that commit. Owner approval is required, as for any deploy.

1. Build inputs are identical between `aabbb029` and this release
   (`deploy/`, `pyproject.toml`, `uv.lock`, `.dockerignore`: empty diff), so the
   build uses the same Dockerfile, constraints and `web.railway.json`. A local
   build of `Dockerfile.web` at `aabbb029` was run to prove it rebuilds.
2. Deploy that exact commit to `translog-web` by the route the owner used for the
   current deployment. No variable or service-setting change is needed. Never
   touch `translog-worker`.
3. Verify: `/health/ready`; `python -m translog_quote.ops.healthcheck --url <desk> --env-file .env.worker`;
   logs show `Poll N done` about every 91 s; `TRANSLOG_GMAIL__SEND_ENABLED` still
   `false`; the worker deployment still `368ebd59` on `1b2bfc0`.
4. Compatibility: no stored state, queue or Redis format changes, so no data step.
   A tab open across the rollback keeps the new page script; it sends
   `If-None-Match`, the old server ignores it and answers 200 without an ETag, and
   the page stores no tag.

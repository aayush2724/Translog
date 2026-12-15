# Release record: /api/live/state egress optimisation

Web-only change. Gmail polling, the worker, WebCargo, Redis data, Railway
variables and outbound sending are untouched.

- Production baseline: `aabbb029c0c643a3986495c09840b79a69f043da` (web deployment `566f47ae`).
- Code change: gzip, scoped ETag/304, hidden-tab pause, stale-read discard
  (`server.py`, `static/live.js`). Gzip level 6 is kept (see benchmark).
- Previous production deployment, for rollback: `2117d90c132728c1d5549def99c4313f70b79ba2`
  (Railway deployment `c93542f7`, status REMOVED). It exists on GitHub and is an
  ancestor of the baseline (2 commits behind).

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

## Rollback (rebuild-based)

The old deployments are REMOVED, so there is no instant revert: a rollback is a
rebuild of the previous commit on the web service only. Owner approval is
required for it, as for any deploy.

1. Confirm the target: `git cat-file -t 2117d90c132728c1d5549def99c4313f70b79ba2`
   (`commit`) and `git merge-base --is-ancestor 2117d90 aabbb029`.
2. Deploy that exact commit to **translog-web only** by the same route the owner
   used for the current deployment. Never touch `translog-worker`.
3. Verify: `/health/ready`; `python -m translog_quote.ops.healthcheck --url <desk> --env-file .env.worker`;
   logs show `Poll N done` roughly every 91 s; `TRANSLOG_GMAIL__SEND_ENABLED` is
   still `false`; the worker deployment is still `368ebd59` on `1b2bfc0`.
4. Compatibility: the change adds no stored state and no queue or Redis format,
   so a rollback needs no data step. A tab open across the rollback keeps the
   new page script; it sends `If-None-Match` and the old server ignores it and
   answers 200 without an ETag, which the page handles (no tag is stored).

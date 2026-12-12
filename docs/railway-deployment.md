# Deploying Translog on Railway

Production runs two Railway services from this repository.

- **`translog-web`** serves the quotation desk, polls Gmail, and calls OpenRouter
  for extraction. It stores durable request state, audit events and mailbox
  watermarks in Upstash Redis, and submits WebCargo jobs to the queue.
- **`translog-worker`** takes jobs from that queue and runs them in a signed-in
  WebCargo browser. Its Railway volume holds the Chromium profile.

Use this guide for routine releases, checks, and recovery. The original
[Render and Fedora cutover](railway-migration-history.md) is kept as history.

```
translog-web  (Railway, Dockerfile.web, volume /var/lib/translog)
  interface.web --live, MODE=browser ──enqueue RateSearchJobRequest──▶ Upstash Redis (TLS, DB 0, queue "rate-search")
          ▲                                                                   │
          └───────────────── poll fetch_job_status ◀──────────────────────────┤
                                                                              ▼
translog-worker (Railway, Dockerfile.worker, volume /data)        RQ SimpleWorker + single-worker lock
  Xvfb :99 → headed Chromium on /data/webcargo-profile ───────▶ WebCargo (authenticated session)
```

Run one browser worker per queue. The Redis lock
`translog:rate-search:browser-worker` prevents two workers from taking over the
same queue.

## Release and rollback

1. Run the [local checks](../CONTRIBUTING.md#verify-changes). Review which service
   the change affects and confirm its source revision in Railway.
2. **Preview first (dashboard changes).** Preview the exact commit with the
   [staging preview](staging-preview.md) and let CI pass on it. The owner approves that
   exact SHA before any production deploy; a different SHA needs a new preview and
   approval. Promotion deploys that SHA's code only: preview variables, the preview
   token and its synthetic data never move to production, and production variables
   are never edited by a promotion.
3. In the Railway production environment, deploy that approved commit to the
   affected service. Auto-deploy is disabled, so nothing deploys by itself.
4. Check [deployment verification](#verification-checklist). In particular, a
   successful `/health` response confirms the web process is up. Use mailbox
   poll logs and the worker logs to check the two integrations separately.
5. If the release fails, use the affected service's Railway deployment history
   to restore a known working revision. Keep the Redis database and mounted
   volumes in place. If rolling back the worker, make sure the current worker
   stops before starting a replacement on the same queue.

### What you may see just after a web deploy

The dashboard can show saved requests with **Syncing mail** while Gmail is
still being checked. Ordinary unsent clarification drafts are rebuilt from
mail, so the count can be lower during startup. A Gmail quota error can delay
that mailbox's catch-up. Check the web logs for completed polls and mailbox
errors before deciding that a request is missing.

## Files

| file | role |
|---|---|
| `deploy/railway/Dockerfile.web` | Python web image and dependencies; see the Dockerfile for the current pins |
| `deploy/railway/Dockerfile.worker` | Playwright's `python:v1.62.0-noble` image (Chromium + Xvfb preinstalled) + `pip install -c constraints.txt '.[worker]'` + x11vnc/noVNC for login mode |
| `deploy/railway/constraints.txt` | pins `playwright==1.62.0` to the base image's browser build |
| `deploy/railway/web-entrypoint.sh` | materialises the secret files, stages `account-*.json`, drops to user `translog`, starts the server |
| `deploy/railway/worker-entrypoint.sh` | Xvfb, the worker as a signal-forwarded child, exit-code contract (78 parks, others wait out the lock TTL), login mode |
| `deploy/railway/web.railway.json` | the web service's settings as a reviewable record (healthcheck `/health`, one replica). **Not attachable**: Railway deprecated Config-as-code and services created after 2026-08-28 cannot opt in, so these values are entered in the dashboard (see Services) |
| `deploy/railway/worker.railway.json` | the worker's settings as a record (no healthcheck, draining 200 s, 50 retries, one replica); same note |
| `deploy/railway/pack-secret-files.sh` | packs the Secret Files into one variable (`TRANSLOG_SECRET_FILES_TGZ_B64`) |
| `deploy/railway/pack-browser-profile.sh` | packs the authenticated profile for a one-time volume import |
| `.dockerignore` | keeps `.secrets/`, `.browser/`, `.env*`, `docs/ai/` and client data out of every image |
| `tests/unit/test_railway_config.py` | pins the invariants above against the settings defaults |

## Services

| | `translog-web` | `translog-worker` |
|---|---|---|
| Project | `invigorating-education` | same project |
| Source | GitHub `aayush2724/Translog`, `main` | same repository; confirm the branch and deploy trigger in Railway |
| Build (Settings → Build → Builder) | **Dockerfile**, path `deploy/railway/Dockerfile.web` | **Dockerfile**, path `deploy/railway/Dockerfile.worker` |
| Deploy settings (Settings → Deploy) | Healthcheck path `/health`, timeout 300; restart On Failure, 10 retries | no healthcheck; restart On Failure, **50** retries |
| Draining / overlap | variable `RAILWAY_DEPLOYMENT_DRAINING_SECONDS=30` | variables `RAILWAY_DEPLOYMENT_DRAINING_SECONDS=200`, `RAILWAY_DEPLOYMENT_OVERLAP_SECONDS=0` |
| Effective start command (from the image; `startCommand` deliberately unset) | `translog-web-entrypoint python -m translog_quote.interface.web --live` | `translog-worker-entrypoint` → `Xvfb :99` + `python -m translog_quote.interface.worker` |
| Volume (service → Settings → Volume) | mount `/var/lib/translog` | mount `/data` |
| Public domain | yes: Generate Domain with target port **8765**, and set `PORT=8765` | none normally; during login mode a domain with target port **8080** and `PORT=8080` |
| Healthcheck | `GET /health` (liveness only, never `/health/ready`) | none (no HTTP port) |
| Replicas | 1 | 1 |
| Region | same for both; Southeast Asia (Singapore) is the nearest to Upstash (AWS Mumbai) and WebCargo's Indian endpoint | same |

**Config-as-code is gone for new services.** Railway's settings page now says
"Config as Code is deprecated. Existing config files keep working until
2026-12-01. Starting 2026-08-28, services that have never used Config as Code
cannot opt in." The replacement, Infrastructure as Code in
`.railway/railway.ts`, is applied only through the CLI (`railway config
plan` / `apply`). Until that is adopted, every setting above lives in the
dashboard; the two JSON files stay in the repo as the reviewed record and are
pinned by the guard test.

The web volume holds staged mailbox configuration and local state files.
With the Redis backend, saved requests, audit events, and polling watermarks
are in Upstash. The worker volume keeps the browser profile across deploys.

## Variables (values omitted)

Use the production service's approved configuration as the source of truth
for existing values. The table describes the purpose of the settings.
Keep credential values in Railway or the approved secret store.

**`translog-web`**

| variable | note |
|---|---|
| `HOST` | `0.0.0.0` (already set in the image; harmless to repeat) |
| `TRANSLOG_ALLOWED_HOSTS` | the service's public domain, e.g. `translog-web-production.up.railway.app`; set after generating the domain, then redeploy |
| `TRANSLOG_DASHBOARD_TOKEN` | the dashboard access key — **operator enters** |
| `TRANSLOG_OPENROUTER__API_KEY` | **operator enters** |
| `TRANSLOG_OPENROUTER__MODEL` | optional model override |
| `TRANSLOG_GMAIL__TEST_ADDRESS`, `TRANSLOG_GMAIL__SENDER_ADDRESS`, `TRANSLOG_GMAIL__APPROVER_ADDRESS` | configured mailbox and approver addresses |
| `TRANSLOG_GMAIL__SEND_ENABLED` | `true` |
| `TRANSLOG_GMAIL__TOKEN_PATH`, `TRANSLOG_GMAIL__SEND_TOKEN_PATH` | `/etc/secrets/gmail_token.json`, `/etc/secrets/gmail_send_token.json` (single-account mode only) |
| `TRANSLOG_GMAIL__QUERY` | `in:inbox -subject:"[TRANSLOG INTERNAL]"` |
| `TRANSLOG_GMAIL__MAX_RESULTS` | `5` |
| `TRANSLOG_GMAIL__ACCOUNTS_DIR` | `/var/lib/translog/accounts-config` |
| `TRANSLOG_QUEUE__REDIS_URL` | the Upstash `rediss://…/0` URL, identical on both services — **operator enters** |
| `TRANSLOG_WEBCARGO__MODE` | `browser` |
| `TRANSLOG_GOODS_TYPE__GENERAL_CARGO_LABEL`, `TRANSLOG_GOODS_TYPE__CATALOG`, `TRANSLOG_GOODS_TYPE__SPECIAL_HANDLING` | configured WebCargo goods-type labels and handling policy |
| `TRANSLOG_DEMO__STATE_DIR` | `/var/lib/translog/state` |
| `TRANSLOG_DEMO__STARTUP_MODE` | `operations` |
| `TRANSLOG_DEMO__OPERATIONS_SINCE` | initial mailbox cutoff, used until a watermark exists |
| `TRANSLOG_DEMO__DURABLE_BACKEND` | `redis` |
| `TRANSLOG_SECRET_FILES_TGZ_B64` | packed OAuth files and account configuration; see below |
| `TRANSLOG_ADMIN_TOKEN` | optional — the admin console's secret (20+ random characters). Unset = no console (`/admin` answers 503). With it set, `/admin` can change the dashboard password and this secret from a page; changed values are stored hashed in Redis and override the environment values until the stored hash is deleted |
| `TRANSLOG_LOG_LEVEL` | optional |
| `PORT` | `8765` — set it explicitly and use the same number as the domain's target port; Railway's proxy and healthcheck both go to `PORT` and its injection is not guaranteed |

**`translog-worker`**

| variable | note |
|---|---|
| `TRANSLOG_QUEUE__REDIS_URL` | the same Upstash URL as the web service |
| `TRANSLOG_WEBCARGO__BASE_URL` | the authorised WebCargo app URL |
| `TRANSLOG_WEBCARGO__MODE` | `browser` (already in the image) |
| `TRANSLOG_WEBCARGO__USER_DATA_DIR` | `/data/webcargo-profile` (already in the image) |
| `TRANSLOG_LOG_LEVEL` | optional |
| `TRANSLOG_WEBCARGO__STARTUP_UNREACHABLE_MAX_WAIT_SECONDS` | optional, default 120 |
| `TRANSLOG_WEBCARGO__KEEPALIVE_INTERVAL_SECONDS` | optional, default 1800: after this long idle the worker loads the WebCargo search page once on its session; `0` turns it off |
| `TRANSLOG_WORKER_LOGIN` | login mode only: `1` while an operator signs in, then REMOVE |
| `TRANSLOG_VNC_PASSWORD` | login mode only: the noVNC password, then REMOVE |
| `PORT` | login mode only: `8080`, the temporary domain's target port |

The worker never needs Gmail, OpenRouter or goods-type variables; the job
carries the goods-type label.

**Not deployed: the rate-search API service** (`python -m translog_quote.interface.api`).
Neither service runs it; the dashboard enqueues directly. Should it ever be run,
it refuses to start without `TRANSLOG_API_TOKEN`, and every `/api` request must
send `Authorization: Bearer <that token>`; with no token configured the routes
answer 503. Do not set the variable on the Railway services — nothing there
needs it.

### Secret files (web)

The web entrypoint unpacks the credential bundle into `/etc/secrets` on
startup. It stages the account configuration for the web process. See the
[account templates](../deploy/accounts.example/) and
[mailbox onboarding guide](gmail-onboarding.md) before adding or rotating
credentials.

```bash
deploy/railway/pack-secret-files.sh            # .secrets/render-accounts + .secrets/accounts
# -> .secrets/railway/secret-files.b64 (0600). Never printed. Then either:
railway variable set "TRANSLOG_SECRET_FILES_TGZ_B64=$(cat .secrets/railway/secret-files.b64)"
# or paste the file's content into the variable in the dashboard (Raw Editor).
```

Mark `TRANSLOG_SECRET_FILES_TGZ_B64`, `TRANSLOG_QUEUE__REDIS_URL`,
`TRANSLOG_DASHBOARD_TOKEN`, `TRANSLOG_OPENROUTER__API_KEY` and (in login mode)
`TRANSLOG_VNC_PASSWORD` as **sealed** variables if your Railway plan offers
"Seal" on a variable: a sealed value can be used by the service but never
read back in the dashboard or the CLI, which is the right shape for a
credential blob. Keep the pack script's output file as your own copy.

To re-mint one token (an `invalid_grant` revocation): run the consent for that
slot (`deploy/onboard-account.sh <slot> <mailbox> --reauth`), re-run the pack
script, update the variable, redeploy. Nothing else changes.

## Runbooks

**Session expired (worker exits 78, dashboard says "worker needs sign-in").**
The container parks itself (logs `PARKED` every 10 min; Railway does not
restart it). Set `TRANSLOG_WORKER_LOGIN=1` + `TRANSLOG_VNC_PASSWORD`, generate a
domain, redeploy, sign in via noVNC, deliver the Enter from a `railway ssh`
shell, remove the variables and the domain, redeploy. Queued jobs wait meanwhile.

How you hear about it: the dashboard emails the approver address once per
outage ("Translog: the WebCargo worker needs a sign-in"), and again after 24 h
if it is still unresolved. A worker that is simply absent for over 15 minutes
gets the same kind of email ("…is offline"); a normal redeploy's gap does not.
WebCargo ended an idle session after ~34 h on 2026-10-19, so the worker now
loads the search page itself every `TRANSLOG_WEBCARGO__KEEPALIVE_INTERVAL_SECONDS`
(30 min) while idle; it logs `idle; queued a WebCargo keep-alive`. If that
page is the login page the worker parks at once (no client search is lost),
and the email above goes out.

**Build fails at `pip install` (hash mismatch, JSONDecodeError, timeout).**
Both Dockerfiles retry the whole install up to three times, 15 s apart, because
Railway's builder has twice received a download cut short (2026-10-17, -19); the
log shows `pip install failed (attempt N of 3)`. A build that still fails after
three attempts is a real problem (a bad pin, PyPI down): read the error. When
re-deploying after a failed build, use **Deploy latest commit** (or
`railway redeploy --service <name> --from-source`) — Redeploy on the previous
successful deployment rebuilds *that* deployment's older commit.

**"The WebCargo worker is offline" email.** The worker process is not running —
not a sign-in problem (that email says "needs a sign-in"). If RQ's job loop
ends without anyone asking it to stop — it swallows *any* error, e.g. Upstash
answering the blocking dequeue with `ResponseError: caller gone` (2026-10-19,
21 minutes down) — the worker exits **70** (logged "the job loop ended without
a stop request"), the entrypoint waits out the lock TTL, and Railway restarts
it on its own; the WebCargo session survives. If the email still arrives,
check the latest deploy logs and use **Deploy latest commit** (a plain
Redeploy of the stopped deployment also works when it is already on the latest
commit). No login mode is needed for this email.

**Graceful stops.** Railway sends SIGTERM; the entrypoint forwards it to the
Python worker, RQ finishes or requeues the current job, closes Chromium and
releases the lock within `drainingSeconds` (200). A redeploy of the worker
therefore takes the old one down cleanly before the new one starts (volume
services never overlap). If Railway ever SIGKILLs mid-job (draining expired),
the job stays `processing` until its 600 s `job_timeout` — the documented POC
limitation, unchanged.

**Session gone after a clean redeploy (2026-10-15).** WebCargo's auth cookie
is a session cookie and Chromium drops those after a clean shutdown unless the
profile says "continue where you left off"; the worker now writes that
preference before every launch (`ensure_session_cookies_restored`). The first
deploy carrying the fix needs one more login-mode sign-in, because the
session established before the fix was discarded at the previous restart.

**Chromium left a stale lock** (`SingletonLock` after a hard kill): the
entrypoint removes it on every start.

**Job loop stalled (exit 69).** The worker's watchdog ends the process when
RQ's job loop has made no progress for about 13 minutes: one job's timeout,
plus one dequeue window, plus slack. Until 2026-11-09, a wedged loop kept its
lease alive through the heartbeat thread for 43 hours, and the desk read online
the whole time. Now the lease lapses, the desk reads offline, and the approver
gets the offline email after the grace period. The entrypoint handles 69 like
75 below. If the WebCargo session died along with the loop, the restart parks
at 78. The healthcheck's "5 rq worker" (lock held with no live RQ worker) and
"4 oldest queued" catch the same state from outside. rq and redis are pinned
in `deploy/railway/constraints.txt` for both images; never let them float.

**Upstash blip / WebCargo unreachable at start.** The worker exits 75 (or 1);
the entrypoint waits 130 s so the lease lapses, exits, and Railway restarts the
service (`restartPolicyMaxRetries` 50 ≈ two hours of continuous failure).
After the 50th failure Railway leaves the service **crashed** until you click
Redeploy — unlike systemd's unlimited `Restart=always`. The dashboard's
worker indicator shows it; a Railway Slack/email alert on "crashed" is worth
enabling. `lock lapsed, re-acquired` warnings are expected after broker
blips, as on Fedora.

**Pause all automation (operator, from the dashboard).** Type your name (and a
reason) in the "Automation running" row at the top of the desk and press *Pause
automation*. From that moment every web instance stops reading mail, extracting,
drafting, queueing searches, applying results and sending the automatic client
notices; the worker finishes the job it is on, returns any job it then pops
to the head of the queue unexecuted, and holds (its log says `holding, no job
will start`; `rq info` shows it suspended — an idle worker with an empty queue
shows this only once the next job arrives); nothing queued is lost. The header reads **Paused** and a red banner names who paused it, when and
why. Open cases can still be worked by hand — approving or closing a draft,
picking a goods type, deciding a quotation, emailing or resolving a manual
review all work. *Resume automation* (name required) starts everything again:
mail that arrived meanwhile is read once, finished searches are applied once.
The flag is `translog:automation:paused` in the shared Redis (no TTL; absent =
running) and every pause/resume is appended to `translog:automation:audit`;
`python -m translog_quote.ops.healthcheck` reports it as "5 automation". If the
dashboard shows **Automation status unknown**, Redis could not be read: nothing
automated runs until it can; if the flag itself is unreadable, *Resume* clears it.

**Admin console (`/admin`).** Sign in with `TRANSLOG_ADMIN_TOKEN`. The
console can rotate the shared dashboard recovery credential and the admin
secret. Either change needs the
current admin secret, a new value of 20+ characters (typed twice) and the name
of the person making it. A change signs everyone out of what it protects — a
desk password change signs every operator out; an admin secret change signs
every other admin session out and renews the caller's own. Changed values are
stored as salted hashes in the Redis hash `translog:admin:secrets` and take
precedence over the environment variables; every change is listed on the page
and appended to `translog:admin:audit` (who, which, when — never the value).
For mailbox and operator management, see the
[Gmail onboarding guide](gmail-onboarding.md).

## Verification checklist

Local, before pushing:
- Run the [contributor checks](../CONTRIBUTING.md#verify-changes).
- If the image or entrypoint changed, build and smoke-test the affected image.
- `docker build -f deploy/railway/Dockerfile.web -t translog-web:local .` and
  `… Dockerfile.worker -t translog-worker:local .`.
- Worker image smoke: headed Chromium launches on Xvfb inside the container as
  the unprivileged user and reports a non-headless user agent; `x11vnc`,
  `websockify` and `/usr/share/novnc/vnc.html` are present; `setpriv` works.
- Web image smoke: the entrypoint materialises a synthetic secret tarball,
  stages `account-*.json`, drops privileges, and `/health` answers.

On Railway (needs the real variables; cannot be proven locally):
- `/health` 200 and `/health/ready` reports `mode: browser`, `redis: ok`.
- Web logs: secret files materialised, accounts staged, enabled mailboxes polled
  (watermarks advance in Upstash: `translog:store:<account>:watermark`).
- Worker logs: RQ registered, listening on `rate-search`, no `needs sign-in`.
- After a worker release, confirm it comes back authenticated in normal mode
  and acquires the queue lock.
- For an end-to-end smoke test, use a designated test mailbox. Watch its
  enquiry reach the approval gate, then decline it to close the test without
  sending a quotation.

## Known gaps and decisions

- Login mode exposes noVNC on a public Railway domain, protected by the VNC
  password over HTTPS, for the minutes a sign-in takes; remove the domain and
  the variables afterwards. The alternative (Railway TCP proxy to port 5900
  with a VNC client) works the same way and is equally temporary.
- `railway ssh` is how the "press Enter" reaches the `--login` prompt (the
  prompt reads a FIFO). Without the CLI, the profile-import route avoids the
  prompt entirely.
- The web server stops on SIGTERM without a warm phase; a poll
  in flight is cut and repeated on the next start — the watermark is designed
  to stay behind mail that has not been durably handled.
- Variable size: the packed secret files for two mailboxes are a few KB; the
  sixteen-mailbox fleet is ~15 KB base64. If the dashboard ever rejects the
  value, split the inputs across two pack runs and two variables and extend
  the entrypoint loop — not needed today.
- `railway volume files upload` is taken from Railway's volumes guide; the
  CLI reference page lists only `download`. If your CLI lacks `upload`, use
  `railway volume browse /` (TUI upload) or login mode.
- `PORT`: Railway's healthcheck and proxy use the `PORT` variable, and the
  docs do not promise to inject it, so both services set it explicitly and the
  domain's target port must match.
- Restart counting: after `restartPolicyMaxRetries` consecutive failures the
  service stays crashed until a manual Redeploy; systemd's unlimited restarts
  have no exact equivalent here.

## Clarification drafts and rollback

Pending drafts use the mailbox-scoped Redis hashes
`translog:store:<state-id>:clarification-drafts` and
`translog:store:<state-id>:clarification-claims`. Existing request, thread and
watermark records keep their previous formats. The Gmail cutoff stays behind
unapproved draft inputs so an older web release can replay them. On upgrade,
the web service restores a saved draft directly and preserves its request ID
and approval requirement.

Before rolling back, quiesce the web service and check the claim hash for each
mailbox. Resolve outstanding claims before routing operators to the older
release. An outstanding claim means a clarification action started and lacks
a recorded outcome. A timeout or restart can leave it uncertain whether Gmail
accepted the message. Check the mailbox’s Sent folder and the request’s audit
trail before an administrator reconciles the outcome. The older release
cannot enforce a claim. Keep the draft and claim hashes through rollback so
the newer release can recover pending work and recognise decisions committed
by the older release.

## Conversation engine and the rollback fence

The conversation outcome engine (plan M3) is **off**. `conversation.mode`
accepts only `off`, and in that mode the web service neither reads nor writes
any `translog:store:<state-id>:ci:*` key. Until an approved change turns the
engine on, rolling back the web service needs no step beyond
[Release and rollback](#release-and-rollback). Keep the `ci:*` keys in place
during a rollback, because older releases ignore them.

Once the engine has run in `shadow`, `suggest` or `auto` mode, a rollback to a
release that does not understand `ci:*` follows the fence (plan §13.7), in this
order:

1. **Pause automation** from the desk and confirm the pause shows on the
   maintenance dashboard. Every release checks the flag, and it fails closed.
2. **Record the fence** while the newer release's code is still at hand, for
   each mailbox:

   ```bash
   python -m translog_quote.interface.conversation_fence record --account <state-id> --by "<name>"          # dry run
   python -m translog_quote.interface.conversation_fence record --account <state-id> --by "<name>" --write
   ```

   This writes `ci:meta`: the fence time, who recorded it, the audit length and
   every request's revision. Nothing else changes.
3. **Deploy the older SHA** with `TRANSLOG_DEMO__MAINTENANCE_READ_ONLY=true`.
4. **Confirm sending is disabled** on both services.

While the fence stands, no automatic conversation decision is applied, even if
a newer release starts. `shadow` and `suggest` keep running.

**Lifting the fence** happens only on the newer release, and only by a named
person:

```bash
python -m translog_quote.interface.conversation_fence status --account <state-id>       # read-only report
python -m translog_quote.interface.conversation_fence lift --account <state-id> --by "<name>" --note "<why>" --write
```

- `status` lists the requests that changed while fenced and the `ci:*`
  integrity report.
- `lift` re-derives each changed request's business status from its workflow
  state. Each re-derivation is recorded as a decision by the named person.
  Suggestions made before the fence can no longer be confirmed.
- `lift` then writes a checkpoint. Automatic decisions stay refused until the
  integrity report is clean.
- Lift the automation pause only after reading that report.

**Without a fence.** On start, the newer release compares the store with the
last checkpoint. If an older release ran without a fence, the requests it
changed are reported (`older_writer`) and automatic decisions are refused. The
same happens when no checkpoint exists, for example after a crash. Acknowledge
with the same `lift` command. A false alarm blocks only automatic decisions.

Never run `record` or `lift` against production without the owner's approval
for that rollback. Rehearse the procedure in staging before the engine is
first enabled.

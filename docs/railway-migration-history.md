# Railway migration history

Historical cutover notes for the move from Render and a Fedora worker. For routine releases and rollback, use the [current Railway runbook](railway-deployment.md).

## Deployment steps

In this order. Nothing touches Render or the Fedora worker until step 4, and
each step says how to undo it.

0. **Get the files to GitHub without touching Render.** Render auto-deploys
   `main`, so the Railway work lives on the `railway-deployment` branch
   (pushed 2026-10-15 as 940ab36). Both Railway services track that branch;
   merge to `main` after the cut-over and switch the services to `main` then.
1. **Railway account and project.** Hobby plan (Free caps a service at 0.5 GB
   RAM, Trial at 1 GB; headed Chromium peaks near 1 GB). Create an empty
   project and set its region (Southeast Asia is nearest to Upstash in AWS
   Mumbai). Account → Usage: set a usage alert (and a hard limit if offered)
   around $20/month. Keep "App Sleeping" off on both services.
2. **Service `translog-web`** (it builds immediately on creation; the first
   deploy fails for lack of variables, which is fine and holds no state):
   New → GitHub repo → `Translog`, branch `railway-deployment`. Settings →
   Build → Builder **Dockerfile**, path `deploy/railway/Dockerfile.web`;
   Deploy → Healthcheck path `/health`; Scale → region. Canvas → Add → Volume
   → attach, mount `/var/lib/translog`. Networking → Generate Domain, target
   port 8765. Source → Auto deploys → Disable.
   Variables → the web table above, `PORT=8765`, `TRANSLOG_ALLOWED_HOSTS` =
   the generated domain, `TRANSLOG_SECRET_FILES_TGZ_B64` from the pack script.
   Do not apply/deploy yet.
3. **Hand the mailboxes over, then deploy the web service.** Two dashboards
   polling the same mailboxes would create duplicate requests, so: in Render,
   Settings → **Suspend** `translog-demo` (mail simply waits in the inboxes;
   the watermark in Upstash means nothing is skipped). Then in Railway apply
   the staged variables / click Deploy. Verify: `GET /health` →
   `{"status":"ok"}`; `GET /health/ready` → `{"status":"ready","mode":"browser","redis":"ok"}`;
   logs show `materialised N secret file(s)` and `staged 2 account file(s)`;
   sign in; the desk shows the requests restored from Upstash; within a
   minute both watermarks advance (`translog:store:<account>:watermark`).
   **Undo:** Resume the Render service and remove the Railway deployment.
4. **Stop the Fedora worker:** `systemctl --user disable --now translog-webcargo-worker`,
   wait 130 s for its lease to lapse. From here until step 7 rate searches
   queue up (the dashboard says "Searching WebCargo…"); that is expected.
   **Undo:** `systemctl --user enable --now translog-webcargo-worker`.
5. **Service `translog-worker`.** New service from the same repo and branch.
   Settings → Build → Builder **Dockerfile**, path
   `deploy/railway/Dockerfile.worker`; Deploy → Restart policy On Failure,
   50 retries, no healthcheck; Scale → region. Canvas → Add → Volume →
   `/data`. No domain. Variables → the worker table. Source → Auto deploys →
   Disable. It deploys, finds no profile,
   exits 78 and parks. That is the expected first state.
6. **Bring the session over** — try the cheap route first:
   - *Profile import.* On the laptop: `deploy/railway/pack-browser-profile.sh`
     → `.secrets/railway/webcargo-profile.tar` (a credential: it holds the
     session cookies). Link the CLI (`railway login`, `railway link`,
     `railway service` → translog-worker) and upload to the volume root:
     `railway volume files upload .secrets/railway/webcargo-profile.tar /webcargo-profile.tar`
     (documented in Railway's volumes guide; confirm with `railway volume --help`).
     Redeploy the worker: the entrypoint imports the tarball because no
     profile exists yet. Logs must show `Worker … started with PID`,
     `*** Listening on rate-search...` and no `needs sign-in`.
   - *Login mode* (if it exits 78 again): Variables → `TRANSLOG_WORKER_LOGIN=1`,
     `TRANSLOG_VNC_PASSWORD=<strong>`, `PORT=8080`; Networking → Generate
     Domain with target port 8080; redeploy. Open
     `https://<worker-domain>/vnc.html`, enter the password, sign in to
     WebCargo in the visible Chromium (MFA/CAPTCHA included) until the Search
     & Book form shows. Then `railway ssh -s translog-worker` and run
     `echo > /home/translog/translog-login.fifo` in that shell. The log prints
     "Authenticated…" and the same process starts serving jobs. Remove the
     three variables and the domain, redeploy; the profile on `/data` now
     carries the session.
7. **Prove the session survives a redeploy** before trusting it: Redeploy the
   worker once more and confirm it comes back authenticated (no login mode).
8. **End-to-end check without a real client:** send one enquiry from the test
   client mailbox (your personal test address) to the account-b mailbox, watch
   the dashboard reach "Searching WebCargo…" then "awaiting approval", and
   **decline** it (declining sends nothing). Run
   `python -m translog_quote.ops.healthcheck --url https://<web-domain> --env-file .env.worker`
   from the laptop.
9. **Cut over for good:** merge `railway-deployment` into `main`, push, switch
   both Railway services to `main`. Leave Render suspended (not deleted) for a
   week as the rollback, then delete it.
10. **Rollback at any point:** resume Render, remove/stop the Railway worker
    deployment, start the Fedora unit. State is in Upstash, so either side
    resumes where the other stopped; the only thing that cannot be shared is
    the lock, hence "stop one worker before starting the other".

## Migration-era sizing and cost estimates

**Verified rates** (Railway pricing page, 2026-10-15): Hobby $5/month
including $5 of usage; RAM $10 per GB-month ($0.000231 per GB-minute); CPU
$20 per vCPU-month; volumes $0.15 per GB-month, billed on used space; egress
$0.05 per GB; Free plan 0.5 GB and Trial 1 GB RAM per service; usage is
billed on actual consumption, not allocation. Taxes on an Indian card are
**not verified**.

**Estimates** (the inputs are measurements on the Fedora worker, not Railway
meters): worker peak RSS 0.73–1.0 GB and near-idle CPU; dashboard a few
hundred MB. Railway meters the container's memory, which can read higher
than RSS when Chromium's on-disk cache sits in the page cache.

| | RAM | CPU | storage | USD / month |
|---|---|---|---|---|
| `translog-worker` | 0.8–1.3 GB × $10 | 0.03–0.08 vCPU × $20 | <1 GB × $0.15 | 9–15 |
| `translog-web` | 0.2–0.4 GB × $10 | 0.02–0.05 vCPU × $20 | ~0 | 2.5–5 |
| egress | | | <2 GB × $0.05 | ~0.1 |
| **bill** | | | | **≈ $12–20 / month** |

The Hobby fee is not added on top: Railway bills `max($5, usage)`, so the $5
is absorbed once usage exceeds it. At ₹95 per USD that is roughly
₹1,150–1,900 a month before any tax. The number to watch is the worker's
metered memory in the first week; if Railway reports well above 1 GB, trim
Chromium's cache by excluding more of the profile (or move the cache off the
volume) rather than paying for it. Today's equivalent spend is Render
Starter ($7 plus disk) — it goes away once the Render service is deleted.

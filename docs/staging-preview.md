# Staging preview

One Railway environment, `staging`, with one web service, `translog-preview`. It serves the scripted
scenario on synthetic data with the in-memory store. It has no Redis, worker, volume, Gmail, WebCargo
or model access, and auto-deploy is off. Production is never touched.

**Local preview** (before pushing): `.venv/bin/python -m translog_quote.interface.web` and open
`http://127.0.0.1:8765`.

**Hosted preview** (tooling in `translog-ops`, which holds the Railway token and the recorded IDs):

```bash
python3 preview_ctl.py deploy <40-char-sha>   # start or update the preview at that exact commit
python3 preview_ctl.py status
python3 preview_ctl.py stop                   # stop it; nothing runs, nothing is billed
```

Open `https://translog-preview-staging.up.railway.app` and sign in with the preview token (kept in
`translog-ops/preview-token.txt`, never the production token). Each command first checks that the target
is the recorded environment named `staging` in this project, and not a production service.

**Isolation.** The service has only `TRANSLOG_PREVIEW`, `TRANSLOG_DASHBOARD_TOKEN`,
`TRANSLOG_ALLOWED_HOSTS` and `HOST`. With `TRANSLOG_PREVIEW=true`, `preview_guard.py` refuses to start on
live mode, any other `TRANSLOG_*` setting, Redis/Google/OpenRouter/WebCargo variables, an environment not
named `staging`, or a public bind without a 16+ character token.

**Standard workflow.** Every dashboard change is previewed here before production.

**Promotion.** Preview the exact commit, let CI pass on it, then deploy that same SHA to production only
with the owner's explicit approval, through the existing web-only procedure. Staging never promotes itself.

**Cost.** About $3.50 a month always on; a few cents a month used on demand. The service is capped at
0.5 GB and 0.5 vCPU.

# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

An air-freight quotation desk that runs in production. A client emails a monitored Gmail mailbox. The desk extracts the shipment with an LLM, validates it deterministically, drafts clarifications, searches real WebCargo rates through a browser worker, and recommends one rate. A named person must approve every outbound mail.

The LLM's only job is to turn email into structured fields. Those fields may include typed, evidence-cited observations about what a message says: a claim plus the cited message id and a verbatim span, which deterministic code validates independently (`docs/conversation-intelligence-plan.md` §6). Validation, goods type, filtering, ranking, approval and sending are all deterministic code or explicit human action. So are admitting, excluding, linking or merging, completing and reopening a conversation. Never move one of those decisions into a model call. The model never has the authority to admit, exclude, merge, complete, reopen or send.

## Commands

Python 3.12+, venv at `.venv` (`uv pip install -e ".[dev]"`; extras: `api`, `worker`, `gmail`, `eval`).

```bash
pytest -q                                   # full suite; no credentials, model, mailbox or browser needed
pytest -q tests/unit/test_admin_console.py  # one file
pytest -q tests/unit/test_admin_console.py::test_name   # one test
pytest -m live                              # opt-in OpenRouter call (needs TRANSLOG_OPENROUTER__API_KEY)
node tests/js/live_ui.test.js               # desk UI tests (also run from pytest when node exists)
ruff check .
.venv/bin/python -m mypy                    # strict; packages come from pyproject ([tool.mypy])
git diff --check
ruff format <changed files>                 # format only the files you touched, never the whole tree
```

Run locally:

```bash
.venv/bin/python -m translog_quote.interface.web          # desk on a scripted scenario, simulated rates
.venv/bin/python -m translog_quote.interface.web --live   # desk against real Gmail (what production runs)
.venv/bin/python -m translog_quote.interface.demo rates   # terminal demos: rates, gmail-test, gmail-quote, reset-state …
.venv/bin/python -m translog_quote.interface.worker [--login]   # WebCargo browser worker
.venv/bin/python -m translog_quote.ops.healthcheck --url <desk url> --env-file .env.worker
```

## Architecture

The code is a modular monolith in `src/translog_quote/`. A strict layering rule holds, and `tests/architecture/test_layering.py` fails the build on a violation:

```
interface (L4) -> pipeline (L3) -> domain (L2) -> ports (L1)
adapters  (L0) -> ports  (implements; every port is a typing.Protocol)
bootstrap      -> everything (the ONLY module allowed to name a concrete adapter)
```

- `domain/` is pure. It imports only `domain`, `ports`, pydantic and the stdlib.
- A new integration is an adapter behind an existing port, plus wiring in `bootstrap.py`.
- Imports of optional dependencies (redis, rq, playwright, fastapi, pypdf, google-auth) must stay lazy. A core install must still import every module, and `tests/architecture/test_imports.py` checks this.

**Two processes in production (Railway, `deploy/railway/`), joined by one Redis (Upstash):**

- `translog-web` runs `interface/web` (`--live`). It polls every mailbox (`live_poller.py`, `multi_account_session.py`), runs extraction, validation and the clarification loop, serves the desk (`server.py` + `static/live.js`), and enqueues rate searches.
- `translog-worker` runs `interface/worker`. It is an RQ `SimpleWorker` that owns one long-lived Playwright Chromium with a signed-in WebCargo session (`adapters/webcargo/browser/`).
  - It never automates the login. `--login` lets a person sign in once, then the same process serves the queue.
  - Without a live session it refuses loudly.
- `interface/jobs/` is the queue contract between the two:
  - job request/result models (frozen; `extra="forbid"`)
  - enqueue/fetch functions
  - the system-wide automation pause flag. It fails closed and is checked at poll, enqueue and job start.
- Redis usage is billed per command. Web-side queue calls share one client (`shared_redis`), and tests reset it in `conftest.py`. Watch the command count when adding polling or Redis calls.

**Request flow:**

1. scope check (non-enquiry ignored; sea freight goes to a person)
2. LLM extraction (`adapters/extraction`, OpenRouter)
3. canonical shipment (`domain/shipment`: unit conversion, merge across replies, conflicts never overwrite)
4. `validate_shipment` (`domain/validation`)
5. one of two branches:
   - clarification drafted and held at the human gate
   - valid shipment: goods type (`domain/goods_type.py`), then a rate-search job, then the rate pipeline, then the review packet, then the human gate, then the quotation email
6. replies are correlated only through In-Reply-To/References (`domain/conversation/correlation.py`). Correlation refuses to guess.

**Rate pipeline:** these are four separate stages, each tested for the one property it must preserve:

- `RateMapper` changes shape, never membership.
- `FilterChain` changes membership, never order. Every exclusion keeps its reason.
- `RateSelector` changes order, never membership.
- The selection policy is data (`domain/rates/strategy.py`, `FASTEST_ELIGIBLE`: fastest, then price, then carrier_code).

**Human gates are enforced by types:**

- `Quotation` requires an `Approved`, so a send without approval does not type-check under `mypy --strict`.
- Decisions are refused twice over: an in-process ledger, plus the persisted request state.
- Audit events (`pipeline/audit.py`) are emitted only after the side effect succeeds.

**Other wiring:**

- **State.** Redis (`interface/web/redis_state.py`) in production, atomic JSON files locally (`adapters/store/`).
- **Config.** `config/settings.py` uses pydantic-settings with the env prefix `TRANSLOG_` and `__` for nesting (e.g. `TRANSLOG_QUEUE__REDIS_URL`); see `.env.example`. Nothing has a hardcoded credential default, and a test checks this.
- **Desk access.**
  - `TRANSLOG_DASHBOARD_TOKEN` signs in to the desk.
  - `/admin` (`TRANSLOG_ADMIN_TOKEN`) changes only the desk password and the admin secret.
  - Hosted Gmail onboarding (`interface/web/onboarding*.py`) seals per-mailbox credentials with AES-GCM.

Deeper references:
- `docs/architecture.md`: state machine, failure boundaries, mock strategy
- `docs/railway-deployment.md`
- `docs/webcargo-operator-auth.md`
- `docs/extraction-contract.md`

## Repo-specific rules

- **Preview first.** Preview every dashboard change on the staging preview (`docs/staging-preview.md`) at its exact commit before asking the owner to approve a production deploy of that SHA. Starting the hosted preview needs the owner's approval, and a preview never holds production credentials or data.

- **Handover notes.** `docs/ai/` is git-ignored. Read `docs/ai/HANDOVER.md` first. Keep `HANDOVER.md`, `DECISIONS.md` and `FLOW.md` current when behaviour changes. In-progress feature plans live in `docs/ai/features/`.
- **Client data stays out of git.** This covers real client correspondence: `testcases.zip`, `evaluation/client_cases/`, `evaluation/reports/`, ground truth, and WebCargo quote PDFs. Test fixtures must be synthetic.
- **WebCargo selectors come only from the inspected live UI, never guessed.** The browser code must never click Save, Search & Book, or anything that books.
- **The desk's Approve and Decline belong to a person.** Tests and live checks never press them on production.
- **Rules for new fields.**
  - Add a default to every new field on a persisted or queued model, so old payloads still load.
  - Watch the strict `extra="forbid"` models.
- **Deploys.** Automatic deployment is **disabled** on both Railway services (`translog-web`, `translog-worker`); the owner verified this in the Railway dashboard on 2026-12-09. A push or merge to `main` does not deploy. Each deploy is a deliberate, owner-approved action on one service. Never enable auto-deploy, redeploy or change Railway settings without the owner's explicit instruction. GitHub deployment records (`railway-app[bot]`) show what was deployed, not whether it was automatic.

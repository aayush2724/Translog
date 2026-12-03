# Contributing to Translog

Start with the [README quickstart](README.md#quickstart). The local scripted
desk runs on fixtures and simulated rates. It is the easiest way to learn the
approval screens without connecting mailboxes or signing in to WebCargo.
Run it on loopback and leave out `--live`. The live command starts mailbox
polling, and live approvals can send email.

## Follow one request

All paths below are relative to the repository root.

| Step | Where to start |
|---|---|
| Read Gmail and skip mail outside the desk's scope | [Gmail adapter](src/translog_quote/adapters/email/gmail.py), [mailbox poller](src/translog_quote/interface/web/live_poller.py), [live session](src/translog_quote/interface/web/live_session.py) |
| Match the message to a conversation or create a request | [Inbound router](src/translog_quote/pipeline/inbound.py), [conversation rules](src/translog_quote/domain/conversation/) |
| Extract shipment fields, merge them, and validate | [Clarification workflow](src/translog_quote/pipeline/clarification_loop.py), [extraction adapters](src/translog_quote/adapters/extraction/), [validation rules](src/translog_quote/domain/validation/validator.py) |
| Draft a clarification and wait for approval | [Clarification workflow](src/translog_quote/pipeline/clarification_loop.py), [allowed request transitions](src/translog_quote/domain/workflow/state.py) |
| Submit a WebCargo search and collect the result | [Live session](src/translog_quote/interface/web/live_session.py), [Redis queue](src/translog_quote/interface/jobs/queue.py), [worker jobs](src/translog_quote/interface/worker/jobs.py) |
| Filter rates and prepare the quotation for approval | [Rate search pipeline](src/translog_quote/pipeline/rate_search.py), [rate strategies](src/translog_quote/domain/rates/strategy.py), [quotation pipeline](src/translog_quote/pipeline/quotation.py) |
| Render and act on a request in the operator desk | [HTTP routes](src/translog_quote/interface/web/server.py), [dashboard JSON](src/translog_quote/interface/web/live_serialize.py), [dashboard JavaScript](src/translog_quote/interface/web/static/live.js) |

The model extracts fields. The domain owns shipment rules and workflow
transitions. The pipeline coordinates those rules with the ports, adapters
perform I/O, and [bootstrap](src/translog_quote/bootstrap.py) wires them
together. Keep the approval steps explicit when changing clarification or
quotation flows.

## Understand restarts

Production runs [two Railway services](docs/railway-deployment.md) with a
shared Redis backend. The web service polls Gmail and handles the operator
desk. The worker owns the WebCargo browser and consumes rate-search jobs.
Each mailbox has its own request store, audit trail, and polling watermark.

The web service can show saved requests while the first mailbox poll is
running. Ordinary unsent clarification drafts are held in memory and rebuilt
from Gmail after a restart. This can temporarily reduce the visible totals.
The polling watermark is designed to stay behind uncommitted mail so it can
be read again. Rate results and approval packets can also be rebuilt from a
saved validated shipment. Start with
[`LiveSession._restore`](src/translog_quote/interface/web/live_session.py)
and [the store commit helpers](src/translog_quote/bootstrap.py) when changing
what the desk remembers.

## Verify changes

From the repository root, after the quickstart install:

```bash
.venv/bin/python -m pytest -m 'not live'
.venv/bin/python -m ruff check .
.venv/bin/python -m mypy
git diff --check
```

Install Node to include the dashboard JavaScript tests. Run
`node tests/js/live_ui.test.js` to check the dashboard directly.
Format changed Python files with `.venv/bin/python -m ruff format <paths>`.

| If you change… | Start with… |
|---|---|
| Message routing, clarification, or deduplication | [Inbound router tests](tests/unit/test_inbound_router.py) |
| Shipment validation | [Validation tests](tests/unit/test_validation.py) and [shipment rules](docs/shipment-rules.md) |
| Dashboard state or startup | [Web tests](tests/unit/test_web_live.py) and [polling tests](tests/unit/test_live_autopoll.py) |
| Worker startup, retries, or session health | [Worker reliability tests](tests/unit/test_worker_reliability.py) |
| Dependencies between layers | [Import layering tests](tests/architecture/test_layering.py) |

Production access is unnecessary for these checks. Use the documented
[test mailbox setup](docs/gmail-test-setup.md) for a live integration check.

# Translog Cargo Quotation Desk

An AI-assisted air-freight quotation desk, **running live**. A client emails a
shipment request to a monitored mailbox; the desk reads it, asks for anything
missing, searches real WebCargo rates, recommends one, and stops so a person
can approve before any quotation reaches the client.

> **Status: in operation.** Two client mailboxes are read by the dashboard
> service, rates come from a real signed-in WebCargo session driven by a
> separate browser worker, and both run on Railway
> ([`docs/railway-deployment.md`](docs/railway-deployment.md)). Every message to
> a client — a clarification or a quotation — waits for a named person.
>
> Still absent, and not faked: **client ACCEPT / REJECT** handling and pricing
> of a **door-delivery leg** (handed to a person). **Sea freight** is out of
> scope and handed to a person. See [What is not implemented](#what-is-not-implemented).
>
> 2,391 tests; none needs a credential, a model or a mailbox.

---

## What this is

Two human roles, and only two.

**The client** communicates by email alone — no account, no portal, no
authentication, and no contact with WebCargo.

**The operator** works the desk: the internal person who sees the extracted
shipment, what is missing, clarification status, the WebCargo results and the
recommended rate — and explicitly approves every clarification and every
quotation before it is sent.

The dashboard is the operator's console. It is protected by a dashboard token
(`TRANSLOG_DASHBOARD_TOKEN`), and a deployed hostname has to be declared in
`TRANSLOG_ALLOWED_HOSTS` before the server accepts a state-changing request from
it. No client ever sees it.

The AI has exactly one job: turning unstructured email into structured fields. It
does not decide whether a shipment is valid, pick a goods type, choose an
airline, rank rates, approve quotations, send anything, or book cargo. Those are
deterministic application logic or explicit human action.

## The workflow

```
Client email  (real Gmail, per-mailbox read-only credential, polled)
    ↓
scope check — not an enquiry (no shipment detail): ignored
            — sea freight (FCL, container, port to port…): to a person
    ↓
LLM extraction  (OpenRouter)
    ↓
Canonical shipment — units converted (lb → kg, cm/mm → in), dates resolved
    ↓
Deterministic validation
    │
    ├── incomplete / ambiguous place / past date / conflicting values
    │       ↓
    │   clarification drafted   — deterministic wording, no model
    │       ↓
    │   ┌──────────────────────────────────────────────┐
    │   │  HUMAN GATE — approve, or close without send │
    │   └──────────────────────────────────────────────┘
    │       ↓
    │   clarification sent  (real Gmail, per-mailbox send-only credential)
    │       ↓
    │   client reply → RFC In-Reply-To / References correlation
    │       ↓
    │   extraction + merge + re-validation   (one reminder for a non-answer,
    │                                          then a person)
    └── valid
            ↓
       Goods Type — General Cargo by rule, otherwise held for the operator
                    (declared dangerous goods need explicit confirmation)
            ↓
       rate search job  → Redis queue → browser worker → real WebCargo
            ↓
       eligibility filtering (every exclusion keeps its reason)
            ↓
       recommended rate (fastest eligible; operator may pick cheapest or any
       eligible rate)          — no eligible rate: "unable to quote" notice
            ↓                  — door delivery: to a person for the door leg
       ┌───────────────────────────────────┐
       │  HUMAN GATE — approve or decline  │
       └───────────────────────────────────┘
            ↓
       quotation sent to the client  (only on approval)
            ↓
       client ACCEPT / REJECT      — not implemented
```

### The two human gates

Neither can be bypassed, and neither has a default or a timeout.

**Clarification.** A draft is held at `NEEDS_INFO`. Releasing it requires a
named person, and the `CLARIFICATION_SENT` audit event is emitted only after the
mail sink has accepted the message. The operator may instead close the request
without sending anything.

**Quotation.** `ApprovalPort` is modelled as a *halt*, not a callback and not a
timeout (BR-11). `Quotation` requires an `Approved` as a mandatory field, so
under `mypy --strict` a `Rejected` cannot reach the send path — "send without
approval" is not a code path waiting to be tested, it is a call that does not
type-check. Verified:

```
Argument 2 to "build_quotation" has incompatible type "Rejected"; expected "Approved"
```

A decision is refused twice over if repeated: an in-memory ledger within a
process, and the persisted request state across processes.

## What is implemented today

Everything in this list exists, is typed, and is covered by tests.

| Implemented | Where |
|---|---|
| Modular monolith, five layers, enforced by an import-layering test | `src/translog_quote/`, `tests/architecture/` |
| Domain models — shipment, email, conversation, rates, quotation, decision, workflow | `domain/` |
| Request state machine — transition table and enforcement | `domain/workflow/`, `pipeline/state_machine.py` |
| Shipment normalization, unit conversion, merging across replies, conflict detection | `domain/shipment/` |
| Deterministic validation, all eleven business rules | `domain/validation/validator.py` |
| Extraction contract — four-state fields, evidence, ambiguity, injection boundary | `domain/extraction/` |
| OpenRouter extraction adapter, bounded retries | `adapters/extraction/` |
| **Scope** — non-enquiries ignored; sea-freight enquiries handed to a person | `pipeline/clarification_loop.py`, `domain/scope.py` |
| **Clarification loop** — draft, hold, release or close; one reminder for a non-answer | `pipeline/clarification_loop.py` |
| **Place resolution** — an unresolvable city is asked about in the same draft | `adapters/routing/` |
| **RFC header correlation** — In-Reply-To then References, refuses to guess | `domain/conversation/correlation.py` |
| **Gmail, many mailboxes** — one read-only and one send-only grant per mailbox; a revoked grant shows a red banner | `adapters/email/`, `interface/web/multi_account_session.py` |
| **Goods Type** — General Cargo by rule, otherwise an operator pick; declared DG guarded | `domain/goods_type.py` |
| **WebCargo browser worker** — real rate search on a signed-in session, keep-alive, parks for sign-in | `adapters/webcargo/browser/`, `interface/worker/` |
| **Job queue** — rate searches handed to the worker over Redis | `interface/jobs/` |
| **Rate pipeline** — map, filter with reasons, rank, select one | `domain/rates/`, `pipeline/rate_search.py` |
| **Quotation composition** — client copy and internal review packet, deterministic | `domain/quotation/compose.py` |
| **Approval gates** — browser-recorded named decision | `adapters/approval/` |
| **Durable state** — Redis (production) or atomic JSON files (local) | `adapters/store/` |
| **Audit trail** — append-only, persisted, drives the activity timeline | `pipeline/audit.py`, `interface/web/audit_log.py` |
| **Operator dashboard** — live desk, token sign-in, worker and mailbox health | `interface/web/` |
| **Railway deployment** — web and worker images, entrypoints, sign-in (login) mode | `deploy/railway/` |
| Simulated rate provider and terminal demos — local, credential-free | `adapters/webcargo/demo.py`, `interface/demo/` |

## What is not implemented

Nothing in this list is stubbed, faked, or partially wired.

| Not implemented | Why / what happens instead |
|---|---|
| **Client ACCEPT / REJECT handling** | `ClientIntent` and the state edges exist; `read_client_intent` raises rather than guessing |
| **Door-delivery leg pricing** | WebCargo prices airport to airport; a door request goes to a person with the airport rates attached |
| **Sea / ocean freight** | Out of scope for an air desk; handed to a person with nothing drafted or searched |
| **WebCargo API** | No published contract. The API adapter refuses; production uses the browser worker |
| Frontend authentication beyond the dashboard token, client portal, booking | Out of scope |

## Running it

### In production

Two Railway services — `translog-web` (dashboard + mailbox polling) and
`translog-worker` (WebCargo browser) — sharing one Redis. Variables, secret
bundle, volumes, the WebCargo sign-in on a container, and rollback:
**[`docs/railway-deployment.md`](docs/railway-deployment.md)**. Onboarding a
mailbox: `deploy/onboard-account.sh`.

### Locally, without any credentials

```bash
.venv/bin/python -m translog_quote.interface.web          # browser, scripted scenario
.venv/bin/python -m translog_quote.interface.demo rates   # terminal, rate pipeline
```

These run the real merge, validation, clarification wording, filtering,
selection and approval gate over a fictional enquiry with **simulated** rates,
which carry `SIMULATED WEBCARGO DATA — DEMO ONLY` everywhere they are shown.
No API key and no mailbox.

### Locally, against real Gmail

Setup: **[`docs/gmail-test-setup.md`](docs/gmail-test-setup.md)**.

```bash
.venv/bin/python -m translog_quote.interface.demo gmail-auth        # grant gmail.readonly
.venv/bin/python -m translog_quote.interface.demo gmail-auth-send   # grant gmail.send
.venv/bin/python -m translog_quote.interface.web --live             # browser
```

| Command | What it does |
|---|---|
| `gmail-test` | Read one real message, extract, validate. Sends nothing |
| `gmail-process` | One real enquiry into the clarification loop, stopping at the gate |
| `gmail-thread` | A real reply, correlated and merged. Sends nothing |
| `gmail-quote` | The whole flow, including both gates and real sending |
| `reset-state` | Clear local state. Touches no mailbox and no credential |

The mailbox is read on a timer (`TRANSLOG_DEMO__POLL_INTERVAL_SECONDS`, default
10); there is nothing to press to make the workflow run. A poll skips anything
already handled before calling the model. `TRANSLOG_DEMO__STARTUP_MODE` chooses
`demonstration` (ignore mail older than the process) or `operations` (resume
from the stored watermark).

## Validation

Deterministic, pure, and **never uses a language model**. `validate_shipment()`
takes a `ShipmentRecord` and returns a `ValidationResult` without mutating its
input; calling it twice on an unchanged record returns an equal result. It reports
*every* applicable failure in one pass — it never stops at the first — because a
later phase turns one result into one batched clarification message.

`ValidationResult` carries a tuple of `ValidationIssue`, each with:

| Field | Meaning |
|---|---|
| `rule_id` | stable machine-readable identifier (`ValidationRuleId`) |
| `field` | which shipment field the issue concerns (`FieldName`) |
| `severity` | `MISSING`, `INVALID`, or `WARNING` (`ValidationSeverity`) |
| `message` | human-readable explanation |

with derived views: `is_valid`, `missing_fields`, `invalid_fields`, `warnings`.

`WARNING` is declared and supported by the result type, but **no current rule
produces one** — it exists so a future non-blocking rule needs no redesign. A
result carrying only warnings is still `is_valid`.

### The eleven business rules

Nine unconditional:

| # | Business rule | Rule identifier(s) in code |
|---|---|---|
| 1 | Origin required | `ORIGIN_REQUIRED` |
| 2 | Destination required | `DESTINATION_REQUIRED` |
| 3 | Weight required, and must be a positive number | `WEIGHT_REQUIRED`, `WEIGHT_INVALID` |
| 4 | Dimensions required | `DIMENSIONS_REQUIRED` |
| 5 | Commodity required | `COMMODITY_REQUIRED` |
| 6 | Cargo type required | `CARGO_TYPE_REQUIRED` |
| 7 | Chemical status required | `CHEMICAL_STATUS_REQUIRED` |
| 8 | Pieces required, and must be a positive count | `PCS_REQUIRED`, `PCS_INVALID` |
| 9 | Delivery type required | `DELIVERY_TYPE_REQUIRED` |

Two conditional:

| # | Condition | Then required | Rule identifier |
|---|---|---|---|
| 10 | `is_chemical = true` | MSDS information | `MSDS_REQUIRED_FOR_CHEMICAL` |
| 11 | `delivery_type = DOOR` | delivery address | `ADDRESS_REQUIRED_FOR_DOOR` |

Eleven business rules, **thirteen** rule identifiers: weight and pieces each have a
separate identifier for their `INVALID` case, so "absent" and "present but
nonsensical" are distinguishable by a caller without parsing a message string.

Two notes on exact semantics as implemented:

- **MSDS means "known", not "true".** `is_chemical = true` with
  `msds_attached = false` is **valid** — the client answered the question. Only
  `msds_attached = None` (never asked) triggers rule 10.
- **There is no `DIMENSIONS_INVALID`.** `CargoDimensions` enforces positive
  length, width and height at construction, so a non-positive dimension cannot
  exist inside a `ShipmentRecord`; it is rejected at the type boundary, and the
  validator only ever sees "present" or "absent".

## Merge behaviour

`merge_shipment(existing, incoming)` folds a new extraction into an existing
record and returns a `MergeResult` — the updated `record`, plus `changed`,
`unchanged` and `conflicts`. Three rules, applied independently per field:

| Existing | Incoming | Result |
|---|---|---|
| missing | present | fill the value → reported in `changed` |
| present | identical | retain the value → reported in `unchanged` |
| present | **different** | **conflict** → reported in `conflicts`; the record is not modified |

A fourth case follows from the first three: if the incoming extraction says
nothing about a field, the existing value carries over untouched and nothing is
reported for it.

**A conflict never silently overwrites.** `FieldConflict` records the `field`,
the `existing_value` and the `new_value`, and the merged record keeps the
existing value unchanged. Retaining is not deciding — the merge makes no claim
that the older value is correct, only that it will not discard data on its own.

**The current implementation does not decide which conflicting value is right.**
Conflict resolution is a future policy/workflow responsibility, and no resolution
policy has been specified or invented.

## Email fixtures

Deterministic test data — **not Gmail integration, and not any mailbox
integration.** `FixtureEmailSource` reads plain-text `.eml`-style files from disk
and returns `RawEmail` values. It speaks no mail protocol and has no network
dependency.

| Scenario | Directory | Demonstrates |
|---|---|---|
| A | `a_complete_request/` | One email with every required field present, both conditionals satisfied |
| B / C | `b_incomplete_then_clarified/` | Two messages, one thread: an incomplete request, then a clarification reply supplying the missing fields |
| D | `d_conflicting_reply/` | Two messages, one thread: 500 kg, then a reply stating 700 kg. Unresolved by design |
| E | `e_chemical_shipment/` | Chemical cargo with MSDS explicitly stated |
| F | `f_door_delivery/` | Door delivery with an address present |

Fixture-assigned request IDs (`R-DEMO-A` … `R-DEMO-F`) are **test/demo identifiers,
not production correlation output.** No correlation policy has been implemented;
`EmailFixtureScenario.thread` groups messages from fixture metadata. What the
fixture layer does guarantee is that the underlying data is *correlatable* — each
reply's `in_reply_to` and `references` correctly chain to its parent, which is
what a real policy will depend on once it exists.

Detail: [`fixtures/emails/README.md`](fixtures/emails/README.md).

### The `RawEmail` contract

`RawEmail` carries exactly: `message_id`, `from_address`, `subject`, `body_text`,
`received_at`, `in_reply_to`, `references`.

It has **no `thread_id` field and no recipient field**, deliberately. Thread
identity is not stamped onto a message; it is derived by correlating `in_reply_to`
and `references`, which is why a stamped `thread_id` would defeat the mechanism.
Thread identity lives on `Thread.request_id` instead. Fixture files do carry a
`To:` header for realism, which the parser reads and discards.

## Current architecture

A **modular monolith** — one process, one deployable. Not microservices. Module
boundaries here are compile-time and review-time boundaries enforced by import
rules, not network hops.

```
interface  ->  pipeline  ->  domain  ->  ports
adapters   ->  ports        (implements)
bootstrap  ->  everything   (the only module naming a concrete adapter)
```

| Layer | Package | Holds |
|---|---|---|
| L4 | `interface/` | the operator dashboard, the WebCargo worker, the job queue, CLI entry points and terminal demos |
| L3 | `pipeline/` | orchestration, state machine, audit |
| L2 | `domain/` | shipment, validation, clarification, conversation, rates, quotation, decision, workflow — **pure** |
| L1 | `ports/` | interfaces only |
| L0 | `adapters/` | concrete implementations |

`domain` imports nothing but `domain`, `ports`, pydantic and the standard library.
That rule is enforced by `tests/architecture/test_layering.py`, which fails the
build on a violation.

The rate pipeline is four separate stages, deliberately never one function:

```
raw payload --RateMapper--> Rate[] --FilterChain--> FilterOutcome --RateSelector--> Selection
```

Mapping changes shape but never membership; filtering changes membership but never
order and never scores; selection changes order but never membership. Each is a
separate component so each can be tested for the property it must preserve.

Nothing on a `Rate` reveals which adapter produced it, so selection cannot
branch on provenance — there is no field it could branch on. Provenance travels
beside the rates (`is_simulated`) purely so the presentation layer can disclose
it.

Full detail, including the state machine, failure boundaries and mock strategy:
**[`docs/architecture.md`](docs/architecture.md)**.

## Rate selection requirement

The current stakeholder requirement, superseding the older reference document's
cheapest-wins example:

1. **Filter for eligibility** — hard rules only, no scoring.
2. **Select the fastest eligible transit time.**
3. **Use total price as the tie-breaker** where transit times are equal.
4. **Apply `carrier_code` as a final deterministic tie-breaker** — not a business
   rule, only a guarantee that two identical offers always produce the same winner.

Encoded as data in `domain/rates/strategy.py` (`FASTEST_ELIGIBLE`), so switching
the business to cheapest-wins is a reordering of keys rather than a code change.

This ordering can produce a counter-intuitive result: the winner may be the
*most expensive* survivor, because filtering runs before ranking and the
cheapest option can be excluded by a hard rule. The operator may still choose
the cheapest eligible rate, or any eligible rate, at the approval gate. Every exclusion carries its
reason, and the review packet shows them — silence there would be
indistinguishable from a bug.

## Unresolved business questions

These block specific future phases. None blocks work that is already done, and
none has been resolved by guessing.

| Question | Status | Blocks |
|---|---|---|
| **WebCargo API transit-time source.** The browser worker reads transit from the search results; the API adapter has no verified source and does not invent one. | Resolved for the browser worker | API adapter only |
| **`RateQuery.date` — where the search date comes from.** No approved document establishes a rule for its origin. Rather than defaulting to today, tomorrow, next available, shipment date or quote date, `build_query` takes it as a required argument with no default: the caller states it and is accountable for it. | Unresolved; **not blocking** — stated, never invented | Production |
| **Carrier eligibility rules and their input data.** The one documented restriction concerns liquid products, but nothing maps a commodity to its physical form. `cargo_is_liquid` is therefore a required argument that is never derived from a commodity name. | Unresolved | Real adapter |
| **Does client rejection loop back to selection?** Built as terminal; the loop edge is specified but not wired. | Unresolved | Client ACCEPT / REJECT |

## Installing

Requires Python 3.12 or newer.

```bash
uv venv
uv pip install -e ".[dev]"
```

Or with plain pip:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

Gmail needs one extra package, and only for the one-time OAuth consent
step — the runtime adapters need nothing beyond `httpx`:

```bash
.venv/bin/pip install -e ".[gmail]"
```

Configuration is optional — the project loads and its tests pass with nothing set:

```bash
cp .env.example .env    # then fill in only what you need
```

Secrets come from the environment and are never committed.

## Running tests

```bash
.venv/bin/python -m pytest
```

2,391 tests, with nothing configured. No model is called, no mailbox is
contacted and no browser is launched unless credentials are explicitly set.

The suite covers:

- **Architecture** — every module imports; configuration loads with no
  environment and no `.env`; no credential has a hardcoded default; every port
  is a `typing.Protocol`; the layering rule holds; only `bootstrap` names an
  adapter
- **Workflow** — the transition table is complete and enforced
- **Shipment** — normalization, merging, conflict detection, and the reference
  clarification and conflict scenarios end to end
- **Validation** — all eleven rules, both conditionals in passing and failing
  form, multi-failure reporting, determinism
- **Extraction** — contract invariants, malformed model output, the four
  absence states, eight worked examples, the prompt-injection boundary
- **Adapters** — request shape, retries and status handling against a mock HTTP
  server, credential hygiene, header-injection refusal on outbound mail, and
  that a failed send is never recorded as delivered
- **Correlation** — header-chain matching, and the refusal to guess when a
  message could belong to two requests
- **Gates** — no approval without a named person; a decline never sends; a
  quotation cannot be sent twice within a process *or* across processes; a gate
  consulted with no decision recorded raises rather than defaulting
- **Persistence** — state survives separate invocations; a corrupt state file
  fails loudly rather than reading as "nothing has happened"
- **Presentation** — simulated rates are labelled everywhere they appear
  including the client's email; no credential appears in any browser snapshot;
  the static surface is a closed whitelist; the timeline never invents a
  timestamp for a stage that has not happened
- **Automatic ingestion** — mail that predates the process is never read; a new
  enquiry and its reply are processed with no action from anybody; an old reply
  cannot reopen an old request; repeated polls extract nothing twice and send
  nothing twice; a failing poll is recorded and the polling survives it; and the
  page carries no control that reads the mailbox

The browser UI has its own suite, run under node, which loads the shipped
`live.js` into a minimal DOM and drives the real controls:

```bash
node tests/js/live_ui.test.js
```

It is wired into pytest and skipped where node is unavailable.

A live extraction against OpenRouter is opt-in and skipped by default:

```bash
TRANSLOG_OPENROUTER__API_KEY=sk-or-... .venv/bin/python -m pytest -m live
```

Type checking, linting, and formatting:

```bash
.venv/bin/python -m mypy
.venv/bin/python -m ruff check .
.venv/bin/python -m ruff format --check .
```

## Roadmap

| Phase | Scope | Status |
|---|---|---|
| **1** | Architecture, domain contracts, ports, configuration | ✅ **COMPLETE** |
| **2** | Shipment normalization, merging, conflict detection, validation | ✅ **COMPLETE** |
| **3** | Email fixtures, conversation data, deterministic fixture source | ✅ **COMPLETE** |
| **4** | Qwen 3.7 Flash extraction contract | ✅ **COMPLETE** |
| **5** | Qwen 3.7 Flash + OpenRouter adapter | ✅ **COMPLETE** |
| **6** | Extraction → shipment → validation pipeline, clarification decision loop | ✅ **COMPLETE** |
| **7** | Email/thread correlation and clarification reply handling | ✅ **COMPLETE** |
| **8** | Simulated rate provider (local, credential-free) | ✅ **COMPLETE** |
| **9** | Rate normalization and eligibility filtering | ✅ **COMPLETE** |
| **10** | Fastest eligible rate selection | ✅ **COMPLETE** |
| **10.3–10.5** | Real Gmail inbound, reply correlation over a live mailbox | ✅ **COMPLETE** |
| **11** | Quotation-maker approval, outbound Gmail, quotation sending | ✅ **COMPLETE** |
| **11.5** | Durable state, browser UI, demonstration scoping | ✅ **COMPLETE** |
| **11.6** | Automatic mailbox ingestion, startup cutoff, operator console | ✅ **COMPLETE** |
| **—** | Real WebCargo rates via a browser worker, Redis job queue | ✅ **COMPLETE** |
| **—** | Many mailboxes, Goods Type, unit conversion, DG guard, sea-freight scope | ✅ **COMPLETE** |
| **—** | Railway deployment (web + worker) | ✅ **LIVE** |
| **12** | Client ACCEPT / REJECT workflow | Planned |
| — | WebCargo API adapter | Blocked on a published API contract |

New integrations arrive as an adapter behind an existing port plus one line in
`bootstrap`. No domain change is required for any of them.

## Documentation

| | |
|---|---|
| [`docs/architecture.md`](docs/architecture.md) | Module boundaries, dependency rules, data flow, state transitions, failure boundaries, mock strategy, extension points |
| [`docs/gmail-test-setup.md`](docs/gmail-test-setup.md) | Both OAuth grants per mailbox and running against real Gmail locally |
| [`docs/webcargo-operator-auth.md`](docs/webcargo-operator-auth.md) | Signing the WebCargo worker in, and keeping the session |
| [`docs/discovery/`](docs/discovery/) | What was verified about the Freightos and WebCargo APIs, and why the API adapter stays a refusal |
| [`docs/extraction-contract.md`](docs/extraction-contract.md) | What a model may report, field semantics, missing/negative/ambiguous behaviour, error handling, the injection boundary, worked examples |
| [`fixtures/emails/README.md`](fixtures/emails/README.md) | Fixture format, scenarios, and what the fixture layer does not do |
| [`docs/railway-deployment.md`](docs/railway-deployment.md) | Running the dashboard and the WebCargo browser worker as two Railway services: images, variables, volumes, the WebCargo sign-in on a container, cut-over and rollback |
| [`docs/reference/`](docs/reference/) | Frozen source documents and a note on what is deliberately not committed |

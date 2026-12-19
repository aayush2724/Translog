"""Offline replay of one conversation case through the current implementation.

What runs is production code, reached through ``bootstrap``:

- the per-message Gmail intake step (``GmailEmailSource._ingest``): parsing,
  quarantine of unreadable mail, internal-mail and own-outbound skips, and the
  Sent-anchor recovery from the conversation's thread
- ``InboundRouter`` with ``HeaderChainCorrelation`` and the real
  ``ClarificationWorkflow`` over an in-memory store
- ``GmailEmailSource.review_conversation``, the employee-response review

What is scripted: the extraction model (each fixture message carries the
fields the model is assumed to return) and the clock. Nothing is sent, because
the workflow's sink is the outbox sink, which delivers nothing. The transport
serves synthetic payloads and refuses every other path.

What is *not* modelled is reported with each result: list paging, the
watermark, the per-poll GET budget, the cap of four conversation reviews per
poll (every eligible request is reviewed here, which is an upper bound on
today's coverage), rate search, and the live session's draft persistence.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Any

from translog_quote import bootstrap
from translog_quote.config import Settings
from translog_quote.domain.conversation.employee_response import (
    blocks_automatic_delivery,
    review_eligible,
)
from translog_quote.domain.extraction import ExtractedValue, ExtractionResult
from translog_quote.domain.goods_type import decide_goods_type
from translog_quote.domain.quotation.compose import INTERNAL_SUBJECT_PREFIX
from translog_quote.domain.shipment import CargoDimensions, DeliveryType
from translog_quote.domain.workflow import TRANSITIONS, RequestState
from translog_quote.errors import IllegalTransition
from translog_quote.evaluation.conversation.gmail_payload import OfflineGmailTransport

if TYPE_CHECKING:
    from translog_quote.domain.decision import ClientIntent
    from translog_quote.domain.email import InboundFacts, RawEmail
    from translog_quote.evaluation.conversation.schema import ConversationCase

#: Bump when what the replay drives, or how it reads the result, changes.
HARNESS_VERSION = "1.3.0"
"""1.3.0 (M3): optional ``engine`` run. After the unchanged 1.2.0 replay, the
conversation outcome engine analyses every request in ``shadow`` mode over the
same offline mailbox (anchor thread plus the bounded Sent-side search, which the
offline transport now answers in exactly one query shape), with deterministic
readings only: no model, no scripted observations. Its proposals are reported
per request (``CaseRun.outcomes``) and never change the replayed workflow.
Without ``engine`` the run is identical to 1.2.0.

1.2.0 (M2-A): the Gmail facts side channel (attachments, auto-submitted) is
passed to the router; the employee-response review uses the shared domain
predicate ``review_eligible``, which no longer skips a request with a rate job;
a linked successor is reported as ``reopened`` with its original."""
_SHIPMENT_FIELDS = (
    "origin",
    "destination",
    "weight_kg",
    "dimensions_in",
    "commodity",
    "cargo_type",
    "is_chemical",
    "msds_attached",
    "pcs",
    "delivery_type",
    "delivery_address",
)
"""Mirrors ``live_session.py`` ``_RECORD_FIELDS`` (``ship_date`` is not counted)."""
_INTENT_HOLD_NOTE = "Quotation intent or original conversation requires review"

NOT_MODELLED = (
    "Gmail list paging and watermark",
    "per-poll GET budget",
    "four-reviews-per-poll cap and the per-revision review cache (every eligible "
    "request is reviewed once, after all mail; the live session holds rate search "
    "for a request not yet reviewed, so the cap delays rather than skips)",
    "Gmail thread lookup by original (the anchor's fixture thread is used)",
    "rate search, approval and outbound delivery",
    "live-session draft persistence and restart (covered by live-session tests)",
    "uncertain clarification or quotation delivery (live-session request state; "
    "covered by live-session tests, not by this harness)",
    "the approval-time conversation recheck (covered by live-session tests)",
)


def _stated(value: Any, kind: type[Any]) -> Any:
    return ExtractedValue[kind].stated(value)  # type: ignore[valid-type]


def extraction_from_stub(stub: dict[str, Any]) -> ExtractionResult:
    """The scripted model output for one message. Unknown keys fail loudly."""
    fields: dict[str, Any] = {}
    for name, value in stub.items():
        if name in {"origin", "destination", "commodity", "cargo_type", "delivery_address"}:
            fields[name] = _stated(str(value), str)
        elif name == "weight_kg":
            fields[name] = _stated(float(value), float)
        elif name == "pcs":
            fields[name] = _stated(int(value), int)
        elif name in {"is_chemical", "msds_attached"}:
            fields[name] = _stated(bool(value), bool)
        elif name == "ship_date":
            fields[name] = _stated(date.fromisoformat(str(value)), date)
        elif name == "delivery_type":
            fields[name] = _stated(DeliveryType(value), DeliveryType)
        elif name == "dimensions_in":
            fields[name] = _stated(CargoDimensions(**value), CargoDimensions)
        else:
            raise ValueError(f"unknown extraction stub field {name!r}")
    return ExtractionResult(**fields)


class FixtureExtractor:
    """Returns the current message's scripted extraction. Never calls a model."""

    def __init__(self) -> None:
        self.current = ExtractionResult()
        self.calls = 0

    def extract_shipment(
        self, text: str, *, asked_about: tuple[str, ...] = (), subject: str | None = None
    ) -> ExtractionResult:
        self.calls += 1
        return self.current

    def read_client_intent(self, text: str) -> ClientIntent:
        raise NotImplementedError("client intent is not implemented in the baseline")


@dataclass
class InboundResult:
    key: str
    outcome: str
    """quarantined | skipped | review | exclude | followup | followup_hidden | new_rfq
    | reopened | already_processed"""
    request_id: str | None = None
    reason: str = ""
    reopened_from: str | None = None
    """For ``reopened``: the settled request the linked successor was opened from."""


@dataclass
class RequestResult:
    request_id: str
    state: str
    review_note: str | None
    notes: tuple[str, ...]
    reviewed: bool = False
    rate_job: bool = False
    enquiry_like: bool = True


@dataclass
class OutcomeResult:
    """The outcome engine's shadow proposal for one request (harness 1.3.0)."""

    request_id: str
    status: str
    owner: str
    level: str
    from_status: str
    current_quote: str | None = None
    conflicting_quotes: bool = False
    reasons: tuple[str, ...] = ()
    candidates: tuple[str, ...] = ()
    skipped: str = ""
    commit: str = ""


@dataclass
class CaseRun:
    case_id: str
    rate_search_active: bool = True
    inbound: dict[str, InboundResult] = field(default_factory=dict)
    requests: dict[str, RequestResult] = field(default_factory=dict)
    outcomes: dict[str, OutcomeResult] | None = None
    """Set only by an ``engine`` run; ``None`` means the engine did not run."""
    transport_calls: int = 0
    extraction_calls: int = 0


def request_id_for(message_id: str) -> str:
    """The replay's request-id scheme: one request per first-contact message."""
    return f"R-{message_id}"


def _settings() -> Settings:
    # model_validate bypasses environment and .env sources, so a replay is the
    # same on every machine.
    return Settings.model_validate({})


def replay_case(
    case: ConversationCase,
    *,
    rate_search_active: bool = True,
    engine: bool = False,
    intent_decider: Any = None,
) -> CaseRun:
    """Replay one case.

    ``rate_search_active`` models the live session's rate-search gate. With it
    on (automation running), a VALIDATED request whose goods type the
    General Cargo rule decides is enqueued for a rate search. Since M2-A the
    employee-response review does not depend on it (G17): both variants review
    every request the shared predicate admits.
    """
    run = CaseRun(case_id=case.case_id, rate_search_active=rate_search_active)
    transport = OfflineGmailTransport(case)
    store = bootstrap.build_memory_store()
    extractor = FixtureExtractor()
    clock = bootstrap.build_fixed_clock(case.messages[0].at)
    router: Any = bootstrap.build_inbound_router(
        _settings(),
        new_request_id=lambda email: request_id_for(email.message_id),
        store=store,
        extractor=extractor,
        clock=clock,
        intent_decider=intent_decider,
    )
    company = frozenset(d.casefold() for d in case.mailbox.company_domains)

    def is_internal(email: RawEmail) -> bool:
        # Mirrors interface/web/live_session.py `_is_internal` (the evaluation
        # layer may not import the interface layer).
        domain = email.from_address.rpartition("@")[2].strip().casefold()
        return email.subject.strip().startswith(INTERNAL_SUBJECT_PREFIX) or bool(
            domain and domain in company
        )

    source: Any = bootstrap.build_offline_gmail_reader(
        transport,
        mailbox_address=case.mailbox.address,
        employee_review_addresses=case.mailbox.employee_registry,
        is_internal=is_internal,
        seen=router.already_processed,
    )
    stubs = {m.message_id: extraction_from_stub(m.extraction) for m in case.messages}

    for message in case.messages:
        if "INBOX" in message.labels:
            emails: list[RawEmail] = []
            before = dict(source.last_skips)
            source._ingest(message.gmail_id, emails, skip_seen=True)
            if not emails:
                after = dict(source.last_skips)
                reasons = sorted(r for r in after if after[r] != before.get(r, 0))
                outcome = "quarantined" if "quarantined" in reasons else "skipped"
                run.inbound[message.key] = InboundResult(
                    message.key, outcome, None, ",".join(reasons)
                )
            else:
                email = emails[0]
                run.inbound[message.key] = _route(
                    router,
                    store,
                    extractor,
                    stubs,
                    email,
                    message.key,
                    source.facts_for(email.message_id),
                )
        for action in case.desk_actions:
            if action.after == message.key:
                _apply_resolve(case, store, action.enquiry)

    threads = tuple(store.all_threads())
    for thread in threads:
        stored = store.get_request(thread.request_id)
        if stored is None or not thread.message_ids:
            continue
        anchor_id = thread.message_ids[0]
        anchor = next((m for m in case.messages if m.message_id == anchor_id), None)
        anchor_result = next(
            (r for r in run.inbound.values() if r.request_id == thread.request_id), None
        )
        enquiry_like = (
            sum(getattr(stored.record, f) is not None for f in _SHIPMENT_FIELDS) > 0
            and not any(_INTENT_HOLD_NOTE in n for n in stored.manual_review_notes)
            and not (anchor_result is not None and anchor_result.reason == "intent hold")
        )
        reviewed = anchor is not None and review_eligible(
            stored.state,
            looks_like_an_enquiry=enquiry_like,
            reconciled=False,
            failure_notice_sent=stored.failure_notice_sent_at is not None,
        )
        note = None
        if reviewed and anchor is not None:
            note = source.review_conversation(
                anchor.thread,
                original=anchor_id,
                client=stored.client_address,
                request_id=thread.request_id,
                threads=threads,
            )
        job = (
            rate_search_active
            and stored.state is RequestState.VALIDATED
            and (
                decide_goods_type(
                    commodity=stored.record.commodity or "",
                    cargo_type=stored.record.cargo_type,
                    is_chemical=stored.record.is_chemical,
                    general_cargo_label=_settings().goods_type.general_cargo_label,
                    special_handling=_settings().goods_type.special_handling,
                ).goods_type
                is not None
            )
            # The live poll reviews before the rate pass, and a blocking review
            # note (or a review still pending) holds the search (G17).
            and not blocks_automatic_delivery((note,) if note else ())
        )
        run.requests[thread.request_id] = RequestResult(
            request_id=thread.request_id,
            state=stored.state.value,
            review_note=note,
            notes=tuple(stored.manual_review_notes),
            reviewed=reviewed,
            rate_job=job,
            enquiry_like=enquiry_like,
        )
    if engine:
        run.outcomes = _run_engine(case, store, source, clock, threads)
    run.transport_calls = len(transport.calls)
    run.extraction_calls = extractor.calls
    return run


def _run_engine(
    case: ConversationCase, store: Any, source: Any, clock: Any, threads: tuple[Any, ...]
) -> dict[str, OutcomeResult]:
    """The outcome engine in shadow mode over the replayed store (1.3.0)."""
    analyzer: Any = bootstrap.build_conversation_analyzer(
        store=store,
        source=source,
        clock=clock,
        mode="shadow",
        account_id=case.mailbox.account,
        employees=case.mailbox.employee_registry,
        company_domains=case.mailbox.company_domains,
    )
    results: dict[str, OutcomeResult] = {}
    for thread in threads:
        if not thread.message_ids:
            continue
        anchor = next((m for m in case.messages if m.message_id == thread.message_ids[0]), None)
        if anchor is None:
            continue
        analysis, outcome = analyzer.run(thread.request_id, thread_id=anchor.thread)
        proposal = analysis.proposal if analysis is not None else None
        if proposal is None:
            results[thread.request_id] = OutcomeResult(
                thread.request_id,
                status="",
                owner="",
                level="none",
                from_status="",
                skipped=analysis.skipped if analysis is not None else "off",
            )
            continue
        results[thread.request_id] = OutcomeResult(
            request_id=thread.request_id,
            status=proposal.to_status.value,
            owner=proposal.owner,
            level=proposal.level,
            from_status=proposal.from_status.value,
            current_quote=proposal.current_quote_message_id,
            conflicting_quotes=proposal.conflicting_quotes,
            reasons=proposal.reasons,
            candidates=tuple(c.value for c in proposal.candidates),
            commit=outcome.result if outcome is not None else "",
        )
    return results


def _route(
    router: Any,
    router_store: Any,
    extractor: FixtureExtractor,
    stubs: dict[str, ExtractionResult],
    email: RawEmail,
    key: str,
    facts: InboundFacts,
) -> InboundResult:
    if router.already_processed(email.message_id):
        return InboundResult(key, "already_processed")
    extractor.current = stubs.get(email.message_id, ExtractionResult())
    try:
        routed = router.route(email, facts=facts)
    except IllegalTransition:
        # Production defers this message on the request holding an unsent
        # clarification draft and lists it in that request's waiting replies
        # (interface/web/live_session.py, the `blocking` branch of the poll).
        # It stays visible on that request for a person.
        held = bootstrap.build_correlation_policy().correlate(
            email, tuple(router_store.all_threads())
        )
        return InboundResult(
            key, "deferred", held if isinstance(held, str) else None, "held by unsent draft"
        )
    if routed.reopened_from is not None:
        return InboundResult(
            key, "reopened", routed.request_id, routed.reason, reopened_from=routed.reopened_from
        )
    if routed.was_refused and routed.needs_manual_review:
        return InboundResult(key, "review", None, routed.reason)
    if routed.ignored:
        outcome = "followup_hidden" if routed.is_reply else "exclude"
        return InboundResult(key, outcome, routed.request_id, routed.reason)
    notes = tuple(getattr(routed.outcome, "escalation_notes", ()) or ())
    if any(_INTENT_HOLD_NOTE in note for note in notes):
        return InboundResult(key, "review", routed.request_id, "intent hold")
    outcome = "followup" if routed.is_reply else "new_rfq"
    return InboundResult(key, outcome, routed.request_id, routed.reason)


def _apply_resolve(case: ConversationCase, store: Any, enquiry_key: str) -> None:
    """An operator marks the enquiry resolved, along a legal edge only."""
    enquiry = next(e for e in case.expected.enquiries if e.key == enquiry_key)
    anchor = next(m for m in case.messages if m.key == enquiry.anchor)
    request = store.get_request(request_id_for(anchor.message_id))
    if request is None:
        return
    if RequestState.RESOLVED not in TRANSITIONS[request.state]:
        raise ValueError(f"{case.case_id}: cannot resolve from {request.state.value}")
    store.save_request(
        request.model_copy(
            update={
                "state": RequestState.RESOLVED,
                "resolved_by": "fixture operator",
                "resolution_note": "replayed desk action",
            }
        )
    )

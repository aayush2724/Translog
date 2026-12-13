"""The conversation outcome engine (plan §9): events, rules, evidence policy and
outstanding action. Deterministic and pure.

Input: a reconstructed conversation (§7.2), the desk's own facts (§9.1), the
current business status (a ``ci:status`` row, or the legacy derivation) and
any *validated* model observations (§6.5). Output: an :class:`OutcomeProposal`
that says which business status the evidence supports, who owes the next
action, at which automation level, and why. Nothing is written here; the
pipeline commits a proposal through the store's decision protocol (§11.4).

How the proposal is built:

1. **Readings.** Lexical readings (:mod:`.lexical`) of every message after the
   anchor, plus validated model readings. Roles are facts (§7.1).
2. **Events** (§9.2) from readings, checked against R1–R8 (§6.6). A reading
   that fails a relevance or meaning check becomes a *review* event with its
   reason code; it never silently disappears and never acts.
3. **Walk** (§9.3): starting from the current status, every event after the
   status's ``since`` is applied in time order through the §10.2 matrix. Only
   legal cells move the status. R-VIS-1 overrides for customer messages on a
   closed enquiry.
4. **Evidence policy** (§9.4): each applied step has a level. A step whose
   evidence is below the §9.4 minimum to *suggest* is not applied; it becomes a
   review (NEEDS_REVIEW, owner us) with the candidate status recorded. Before
   M6 nothing is automatic.
5. **Owner** (§9.5), computed separately, never changing the status by itself.
   No timer and no inactivity rule exists (Q2).

Abstention: whenever the evidence is insufficient, contradictory, conditional,
unauthorised, unchained, about another shipment, or the history is incomplete,
the proposal is NEEDS_REVIEW (visibility only) or holds the status, with the
reasons listed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Literal

from translog_quote.domain.conversation import relevance
from translog_quote.domain.conversation.employee_response import marks_revision, price_set
from translog_quote.domain.conversation.lexical import (
    LEXICON_VERSION,
    NO_QUOTE_RESPONSE,
    UNVERIFIED_DECISION,
    UNVERIFIED_PRICE,
    Reading,
    read_message,
)
from translog_quote.domain.conversation.matrix import (
    MATRIX_VERSION,
    Cell,
    Column,
    Level,
    cell,
)
from translog_quote.domain.conversation.observation import (
    CheckedObservation,
    MessageView,
    ObservationKind,
    Polarity,
    Role,
    Validity,
)
from translog_quote.domain.conversation.rules import EvidenceClass
from translog_quote.domain.conversation.status import (
    CLOSED_STATUSES,
    BusinessStatus,
    ConversationStatus,
    Owner,
    derive_legacy_status,
)
from translog_quote.domain.conversation.successor import is_acknowledgement_only
from translog_quote.domain.workflow import RequestState

if TYPE_CHECKING:
    from datetime import datetime

    from translog_quote.domain.conversation.reconstruction import (
        ConversationMessage,
        ReconstructedConversation,
    )

OUTCOME_RULES_VERSION = "m3-outcome-1"
#: Everything that changes what the engine proposes (§18.5).
RULES_FINGERPRINT = f"{OUTCOME_RULES_VERSION}+{MATRIX_VERSION}+{LEXICON_VERSION}"

_EMPLOYEE = frozenset({Role.VERIFIED_EMPLOYEE, Role.DESK_SYSTEM})


class EventKind(StrEnum):
    DESK_QUOTED = "desk_quoted"
    EMPLOYEE_QUOTED = "employee_quoted"
    EMPLOYEE_CLARIFIED = "employee_clarified"
    CUSTOMER_ACCEPTED = "customer_accepted"
    CUSTOMER_DECLINED = "customer_declined"
    CUSTOMER_CANCELLED = "customer_cancelled"
    REVISION_REQUESTED = "revision_requested"
    EXECUTION_SIGNAL = "execution_signal"
    NO_QUOTE_RESPONSE = "no_quote_response"
    CUSTOMER_REPLY = "customer_reply"
    ACKNOWLEDGEMENT = "acknowledgement"
    PROMISE = "promise_to_revert"
    EMPLOYEE_REPLY = "employee_reply"
    #: Evidence that needs a person: the reason says why.
    REVIEW = "review"
    #: Recorded on the decision, never moves the status.
    ANNOTATION = "annotation"


_COLUMN: dict[EventKind, Column] = {
    EventKind.DESK_QUOTED: Column.QUOTE_DESK,
    EventKind.EMPLOYEE_QUOTED: Column.QUOTE_EMPLOYEE,
    EventKind.EMPLOYEE_CLARIFIED: Column.CLARIFICATION,
    EventKind.CUSTOMER_ACCEPTED: Column.ACCEPTED,
    EventKind.CUSTOMER_DECLINED: Column.DECLINED,
    EventKind.CUSTOMER_CANCELLED: Column.CANCELLED,
    EventKind.REVISION_REQUESTED: Column.REVISION,
    EventKind.EXECUTION_SIGNAL: Column.EXECUTION,
    EventKind.NO_QUOTE_RESPONSE: Column.NO_QUOTE,
    EventKind.CUSTOMER_REPLY: Column.CUSTOMER_REPLY,
}

#: Target -> (minimum class to suggest, minimum class for auto eligibility)
#: (§9.4). ``E3-text`` ranks with E1 for suggesting and never acts.
_RANK = {
    EvidenceClass.E3: 3,
    EvidenceClass.E2: 2,
    EvidenceClass.E1: 1,
    EvidenceClass.E3_TEXT: 1,
    EvidenceClass.NONE: 0,
}
EVIDENCE_POLICY: dict[tuple[BusinessStatus, str], tuple[EvidenceClass, EvidenceClass]] = {
    (BusinessStatus.QUOTED, "desk"): (EvidenceClass.E3, EvidenceClass.E3),
    (BusinessStatus.QUOTED, "employee"): (EvidenceClass.E1, EvidenceClass.E2),
    (BusinessStatus.ACCEPTED, "customer"): (EvidenceClass.E2, EvidenceClass.E2),
    (BusinessStatus.DECLINED, "customer"): (EvidenceClass.E2, EvidenceClass.E2),
    (BusinessStatus.CANCELLED, "customer"): (EvidenceClass.E2, EvidenceClass.E2),
    (BusinessStatus.CLOSED_WITHOUT_QUOTATION, "desk"): (EvidenceClass.E3, EvidenceClass.E3),
    (BusinessStatus.CLOSED_WITHOUT_QUOTATION, "employee"): (EvidenceClass.E2, EvidenceClass.E2),
    (BusinessStatus.AWAITING_CUSTOMER, "desk"): (EvidenceClass.E3, EvidenceClass.E3),
    (BusinessStatus.AWAITING_CUSTOMER, "employee"): (EvidenceClass.E1, EvidenceClass.E2),
}


@dataclass(frozen=True, slots=True)
class DeskFacts:
    """The desk's own deterministic facts about the request (§9.1)."""

    state: RequestState
    #: An audit ``quotation_sent`` exists for the request.
    quotation_sent_audit: bool = False
    #: An audit ``no_rates_notice_sent`` exists (desk CLOSED_NO_RATES).
    no_rates_notice_audit: bool = False
    clarification_sent_audit: bool = False
    #: ``clarification_delivery_uncertain``, an unconfirmed delivery intent, or
    #: a desk send whose Sent copy cannot be found (§9.7).
    delivery_uncertain: bool = False
    lane: tuple[str | None, str | None] = (None, None)
    settled_at: datetime | None = None
    legacy_reconciliation: str | None = None
    notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Event:
    kind: EventKind
    message_id: str
    at: datetime | None
    actor: Literal["desk", "employee", "customer", "other"]
    evidence: EvidenceClass = EvidenceClass.NONE
    span: str = ""
    source: str = "lexical"
    reasons: tuple[str, ...] = ()
    #: For a customer decision: the quotation message it binds to (R4).
    bound_quote: str | None = None
    #: For REVIEW events: the status the evidence would otherwise support.
    candidate: BusinessStatus | None = None
    #: Q13 conditions (R4, R6, R7) all hold for an acceptance.
    q13: bool = False


@dataclass(frozen=True, slots=True)
class Step:
    event: Event
    column: Column | None
    from_status: BusinessStatus
    to_status: BusinessStatus
    level: Literal["suggest", "visibility", "auto_eligible", "none", "refused"]
    note: str = ""


@dataclass(frozen=True, slots=True)
class OutcomeProposal:
    request_id: str
    from_status: BusinessStatus
    from_owner: Owner
    to_status: BusinessStatus
    owner: Owner
    owner_reason: str
    level: Literal["none", "visibility", "suggest", "auto_eligible"]
    steps: tuple[Step, ...]
    events: tuple[Event, ...]
    reasons: tuple[str, ...]
    evidence: EvidenceClass
    category: str | None
    history_complete: bool
    conflicting_quotes: bool = False
    delivery_unverified: bool = False
    current_quote_message_id: str | None = None
    employee_quoted: bool = False
    #: Terminal outcomes the evidence points to but that are held for a person.
    candidates: tuple[BusinessStatus, ...] = ()
    flags: tuple[str, ...] = field(default_factory=tuple)

    @property
    def abstained(self) -> bool:
        return self.to_status is BusinessStatus.NEEDS_REVIEW

    @property
    def changed(self) -> bool:
        return (self.to_status, self.owner) != (self.from_status, self.from_owner)


def reading_from_checked(checked: CheckedObservation) -> Reading:
    """A validated model observation as a reading (dropped ones never reach here)."""
    observation = checked.observation
    return Reading(
        kind=observation.kind.value,
        message_id=observation.message_id,
        span=observation.span,
        source="model",
        polarity=observation.polarity,
        amount=observation.amount,
        review_only=checked.validity is not Validity.VALID,
        reasons=checked.reasons,
    )


def _evidence(readings: list[Reading], kind: str) -> tuple[EvidenceClass, Reading] | None:
    """The best evidence class among readings of one kind in one message.

    E2: a valid model reading, affirmed by the model and the V5 detector, with a
    lexical cue of its family in the span (R5) or, for a quotation, a validated
    amount (V6). E1: a valid model reading without that support. E3-text: a
    lexical reading alone."""
    model = [r for r in readings if r.kind == kind and r.source == "model" and not r.review_only]
    lexical = [r for r in readings if r.kind == kind and r.source == "lexical"]
    for reading in model:
        supported = (
            reading.amount is not None
            if kind == ObservationKind.QUOTE_GIVEN
            else relevance.r5_meaning(kind, reading.span) is None
        )
        affirmed = reading.polarity is Polarity.AFFIRMED and "V5_polarity_disagrees" not in (
            reading.reasons
        )
        if supported and affirmed:
            return EvidenceClass.E2, reading
    if model:
        return EvidenceClass.E1, model[0]
    usable = [r for r in lexical if not r.review_only and r.polarity is Polarity.AFFIRMED]
    if usable:
        return EvidenceClass.E3_TEXT, usable[0]
    return None


def _review_only(readings: list[Reading], kind: str) -> Reading | None:
    for reading in readings:
        if reading.kind == kind and (
            reading.review_only or reading.polarity is not Polarity.AFFIRMED
        ):
            return reading
    return None


def current_status(
    row: ConversationStatus | None, desk: DeskFacts
) -> tuple[BusinessStatus, Owner, bool, datetime | None]:
    """(status, owner, pinned, since). ``since`` bounds which events are new."""
    if row is not None:
        # The row already accounts for every event up to ``analysed_through``;
        # replaying them would read the customer's own acceptance as a reply
        # after the close it caused.
        return row.status, row.owner, row.pinned_by_human, row.analysed_through
    status, owner = derive_legacy_status(desk.state, desk.legacy_reconciliation, desk.notes)
    since = desk.settled_at if status in CLOSED_STATUSES else None
    return status, owner, False, since


def _actor(role: Role) -> Literal["desk", "employee", "customer", "other"]:
    if role is Role.DESK_SYSTEM:
        return "desk"
    if role is Role.VERIFIED_EMPLOYEE:
        return "employee"
    if role is Role.CUSTOMER:
        return "customer"
    return "other"


def _is_quote_target(message: ConversationMessage, client: str) -> bool:
    return relevance.r3_addressee(message, ObservationKind.QUOTE_GIVEN, client) is None


def derive_events(
    conversation: ReconstructedConversation,
    desk: DeskFacts,
    model_readings: tuple[Reading, ...] = (),
) -> tuple[tuple[Event, ...], dict[str, object]]:
    """§9.2 events in time order, plus conversation-level facts."""
    events: list[Event] = []
    quotes: list[ConversationMessage] = []
    quote_prices: dict[str, frozenset[tuple[str, str]]] = {}
    conflicting = False
    client = conversation.client_address
    by_message: dict[str, list[Reading]] = {}
    for reading in model_readings:
        by_message.setdefault(reading.message_id.strip("<>").casefold(), []).append(reading)

    # Desk facts (E3). The legacy derivation already reflects most of them; an
    # event is raised only for the states that prove a desk send.
    if desk.state is RequestState.QUOTATION_SENT:
        if desk.quotation_sent_audit and not desk.delivery_uncertain:
            events.append(
                Event(EventKind.DESK_QUOTED, "", None, "desk", EvidenceClass.E3, source="desk")
            )
        else:
            events.append(
                Event(
                    EventKind.ANNOTATION,
                    "",
                    None,
                    "desk",
                    source="desk",
                    reasons=("delivery_unverified",),
                )
            )
    if desk.state is RequestState.CLOSED_NO_RATES and desk.no_rates_notice_audit:
        events.append(
            Event(EventKind.NO_QUOTE_RESPONSE, "", None, "desk", EvidenceClass.E3, source="desk")
        )

    accepted_seen = False
    for message in conversation.messages:
        if message.is_anchor:
            continue
        key = message.message_id.strip("<>").casefold()
        readings = list(read_message(_as_view(message))) + by_message.get(key, [])
        kinds = {r.kind for r in readings if not r.review_only}
        actor = _actor(message.role)
        at = message.sent_at
        mid = message.message_id

        if message.role in _EMPLOYEE:
            quote = _evidence(readings, ObservationKind.QUOTE_GIVEN)
            if quote is not None:
                cls, reading = quote
                reasons: list[str] = []
                if not _is_quote_target(message, client):
                    reasons.append("R3_quote_not_to_customer")
                if (r2 := relevance.r2_shipment(reading.span, desk.lane)) is not None:
                    reasons.append(r2)
                if reasons:
                    events.append(
                        Event(
                            EventKind.REVIEW,
                            mid,
                            at,
                            actor,
                            cls,
                            reading.span,
                            reading.source,
                            tuple(reasons),
                            candidate=BusinessStatus.QUOTED,
                        )
                    )
                    continue
                prices = price_set(message.current_text)
                superseding = any(
                    p.strip("<>").casefold()
                    in {q.message_id.strip("<>").casefold() for q in quotes}
                    for p in (message.in_reply_to or "", *message.references)
                    if p
                )
                if (
                    quotes
                    and prices != quote_prices[quotes[-1].message_id]
                    and not (marks_revision(message.current_text) or superseding)
                ):
                    # §9.7 conflicting quotes: never pick one. Tightened in M3
                    # from "QUOTED with a flag" to a review, because the
                    # evidence contradicts itself.
                    conflicting = True
                quotes.append(message)
                quote_prices[message.message_id] = prices
                if conflicting:
                    events.append(
                        Event(
                            EventKind.REVIEW,
                            mid,
                            at,
                            "employee",
                            cls,
                            reading.span,
                            reading.source,
                            ("conflicting_quotes",),
                            candidate=BusinessStatus.QUOTED,
                        )
                    )
                    continue
                # A desk-sent message with a price (for example a manual email
                # through the desk) is a person's quotation; the desk's own
                # E3 quotation comes from the workflow facts above.
                events.append(
                    Event(
                        EventKind.EMPLOYEE_QUOTED,
                        mid,
                        at,
                        "employee",
                        cls,
                        reading.span,
                        reading.source,
                    )
                )
                continue
            no_quote = _evidence(readings, NO_QUOTE_RESPONSE)
            if no_quote is not None and _is_quote_target(message, client):
                cls, reading = no_quote
                events.append(
                    Event(
                        EventKind.NO_QUOTE_RESPONSE,
                        mid,
                        at,
                        actor,
                        cls,
                        reading.span,
                        reading.source,
                    )
                )
                continue
            clarify = _evidence(readings, ObservationKind.CLARIFICATION_ASKED)
            if clarify is not None and _is_quote_target(message, client):
                cls, reading = clarify
                events.append(
                    Event(
                        EventKind.EMPLOYEE_CLARIFIED,
                        mid,
                        at,
                        actor,
                        cls,
                        reading.span,
                        reading.source,
                    )
                )
                continue
            if ObservationKind.PROMISE_TO_REVERT in kinds:
                events.append(Event(EventKind.PROMISE, mid, at, actor))
            else:
                events.append(Event(EventKind.EMPLOYEE_REPLY, mid, at, actor))
            continue

        if message.role is Role.CUSTOMER:
            if (r8 := relevance.r8_unique_meaning(kinds)) is not None:
                events.append(Event(EventKind.REVIEW, mid, at, actor, reasons=(r8,)))
                continue
            decision = _customer_decision(message, readings, quotes, conversation, desk)
            if decision is not None:
                if decision.kind is EventKind.CUSTOMER_ACCEPTED:
                    accepted_seen = True
                if conflicting and decision.kind is EventKind.CUSTOMER_ACCEPTED:
                    decision = Event(
                        EventKind.REVIEW,
                        mid,
                        at,
                        actor,
                        decision.evidence,
                        decision.span,
                        decision.source,
                        ("acceptance_with_conflicting_quotes",),
                        candidate=BusinessStatus.ACCEPTED,
                    )
                events.append(decision)
                continue
            revision = _evidence(readings, ObservationKind.REVISION_REQUESTED)
            if revision is not None and quotes:
                cls, reading = revision
                events.append(
                    Event(
                        EventKind.REVISION_REQUESTED,
                        mid,
                        at,
                        actor,
                        cls,
                        reading.span,
                        reading.source,
                    )
                )
                continue
            execution = _evidence(readings, ObservationKind.BOOKING_OR_EXECUTION) or _evidence(
                readings, ObservationKind.COMPLETION_SIGNAL
            )
            if execution is not None:
                cls, reading = execution
                kind = EventKind.ANNOTATION if accepted_seen else EventKind.EXECUTION_SIGNAL
                events.append(
                    Event(
                        kind,
                        mid,
                        at,
                        actor,
                        cls,
                        reading.span,
                        reading.source,
                        ("execution_outside_lifecycle",) if accepted_seen else (),
                    )
                )
                continue
            if is_acknowledgement_only(message.current_text) or kinds == {
                ObservationKind.ACKNOWLEDGEMENT
            }:
                events.append(Event(EventKind.ACKNOWLEDGEMENT, mid, at, actor))
                continue
            events.append(Event(EventKind.CUSTOMER_REPLY, mid, at, actor, EvidenceClass.E3))
            continue

        # Unverified internal, unknown, automated: never evidence for an
        # outcome, never silently dropped (§7.1, §9.7 unauthorised acceptance).
        for reading in readings:
            if reading.kind == UNVERIFIED_DECISION:
                events.append(
                    Event(
                        EventKind.REVIEW,
                        mid,
                        at,
                        actor,
                        reasons=("R7_unauthorised_participant",),
                        span=reading.span,
                    )
                )
                break
            if reading.kind == UNVERIFIED_PRICE:
                events.append(
                    Event(
                        EventKind.ANNOTATION,
                        mid,
                        at,
                        actor,
                        span=reading.span,
                        reasons=("unverified_price",),
                    )
                )
                break
    facts: dict[str, object] = {
        "conflicting_quotes": conflicting,
        # With conflicting quotes no single quotation is current (§9.7).
        "current_quote": quotes[-1].message_id if quotes and not conflicting else None,
        "quotes": tuple(q.message_id for q in quotes),
    }
    return tuple(events), facts


def _as_view(message: ConversationMessage) -> MessageView:
    return MessageView(
        message_id=message.message_id,
        role=message.role,
        direction=message.direction,
        sent_at=message.sent_at,
        current_text=message.current_text,
    )


def _customer_decision(
    message: ConversationMessage,
    readings: list[Reading],
    quotes: list[ConversationMessage],
    conversation: ReconstructedConversation,
    desk: DeskFacts,
) -> Event | None:
    """Acceptance, decline or cancellation, with Q13 (R4, R6, R7) applied."""
    mid, at = message.message_id, message.sent_at
    for kind, event_kind, target in (
        (ObservationKind.QUOTE_ACCEPTED, EventKind.CUSTOMER_ACCEPTED, BusinessStatus.ACCEPTED),
        (ObservationKind.QUOTE_DECLINED, EventKind.CUSTOMER_DECLINED, BusinessStatus.DECLINED),
        (ObservationKind.REQUEST_CANCELLED, EventKind.CUSTOMER_CANCELLED, BusinessStatus.CANCELLED),
    ):
        found = _evidence(readings, kind)
        if found is None:
            doubtful = _review_only(readings, kind)
            if doubtful is not None and kind is ObservationKind.QUOTE_ACCEPTED:
                return Event(
                    EventKind.REVIEW,
                    mid,
                    at,
                    "customer",
                    span=doubtful.span,
                    source=doubtful.source,
                    reasons=("acceptance_negated_or_doubtful",),
                    candidate=target,
                )
            continue
        cls, reading = found
        reasons: list[str] = []
        if (r7 := relevance.r7_authority(message)) is not None:
            reasons.append(r7)
        if (r2 := relevance.r2_shipment(reading.span, desk.lane)) is not None:
            reasons.append(r2)
        bound = None
        has_desk_quote = desk.state is RequestState.QUOTATION_SENT and desk.quotation_sent_audit
        if kind is not ObservationKind.REQUEST_CANCELLED and (quotes or has_desk_quote):
            chained = relevance.r4_bound_quote(message, tuple(quotes), conversation)
            if chained is not None:
                bound = chained.message_id
                if chained is not quotes[-1]:
                    reasons.append("R4_binds_superseded_quote")
            elif not has_desk_quote:
                reasons.append("R4_unchained")
        if kind is ObservationKind.QUOTE_ACCEPTED:
            if (r6 := relevance.r6_conditional(message.current_text)) is not None:
                reasons.append(r6)
            if not quotes and not has_desk_quote:
                # No known quotation: the matrix routes this to review.
                return Event(event_kind, mid, at, "customer", cls, reading.span, reading.source)
        if reasons:
            return Event(
                EventKind.REVIEW,
                mid,
                at,
                "customer",
                cls,
                reading.span,
                reading.source,
                tuple(reasons),
                bound_quote=bound,
                candidate=target,
            )
        return Event(
            event_kind,
            mid,
            at,
            "customer",
            cls,
            reading.span,
            reading.source,
            bound_quote=bound,
            q13=kind is ObservationKind.QUOTE_ACCEPTED,
        )
    return None


_LEVEL: dict[Level, Literal["suggest", "visibility", "auto_eligible"]] = {
    Level.A: "auto_eligible",
    Level.SA: "auto_eligible",
    Level.S: "suggest",
    Level.V: "visibility",
}
_REVIEW_CELL = Cell(BusinessStatus.NEEDS_REVIEW, Level.V, "us", "review")


def _cell_for(status: BusinessStatus, event: Event) -> tuple[Column | None, Cell]:
    """The matrix cell an event meets in ``status``. R-VIS-1 overrides every
    per-event cell for a customer message on a closed enquiry (§10.5)."""
    if event.actor == "customer" and status in CLOSED_STATUSES:
        after_close = cell(status, Column.AFTER_CLOSE)
        if after_close.to is not None:
            return Column.AFTER_CLOSE, after_close
    if event.kind is EventKind.REVIEW:
        if status is BusinessStatus.LINKED:
            return None, Cell(None, Level.NA, None, "routes to the canonical enquiry")
        return None, _REVIEW_CELL
    column = _COLUMN[event.kind]
    return column, cell(status, column)


def propose(
    conversation: ReconstructedConversation,
    desk: DeskFacts,
    row: ConversationStatus | None = None,
    model_observations: tuple[CheckedObservation, ...] = (),
) -> OutcomeProposal:
    """The engine. Pure: the same inputs always give the same proposal."""
    model_readings = tuple(
        reading_from_checked(c) for c in model_observations if c.validity is not Validity.DROPPED
    )
    start, start_owner, pinned, since = current_status(row, desk)
    events, facts = derive_events(conversation, desk, model_readings)
    history_complete = conversation.completeness.history_complete
    status, owner, owner_reason = start, start_owner, ""
    steps: list[Step] = []
    reasons: list[str] = []
    candidates: list[BusinessStatus] = []
    flags: list[str] = []
    last_ours: datetime | None = None
    promise_open = False
    employee_quoted = False
    category: str | None = None
    weakest = EvidenceClass.E3

    for event in events:
        if since is not None and event.at is not None and event.at <= since:
            continue
        if event.actor in ("employee", "desk") and event.at is not None:
            last_ours = event.at
            promise_open = event.kind is EventKind.PROMISE
        if event.kind is EventKind.ANNOTATION:
            flags.extend(event.reasons)
            continue
        if event.kind in (EventKind.PROMISE, EventKind.EMPLOYEE_REPLY):
            continue
        if event.kind is EventKind.ACKNOWLEDGEMENT:
            if status in CLOSED_STATUSES:
                flags.append("acknowledgement_after_close")
            continue
        if event.kind is EventKind.REVIEW:
            reasons.extend(event.reasons)
            if event.candidate is not None:
                candidates.append(event.candidate)

        before = status
        column, target = _cell_for(status, event)
        if target.level in (Level.NA, Level.F, Level.H):
            steps.append(Step(event, column, before, before, "refused", target.level.value))
            continue
        if target.to is None:
            steps.append(Step(event, column, before, before, "none", target.note))
            if target.note == "suggestion" and event.kind is EventKind.EMPLOYEE_QUOTED:
                candidates.append(BusinessStatus.QUOTED)
            continue
        level = _LEVEL[target.level]
        # M-1: a pinned status moves automatically only towards visibility.
        if pinned and level != "visibility":
            steps.append(Step(event, column, before, before, "refused", "pinned_by_human"))
            continue
        if level != "visibility":
            policy = EVIDENCE_POLICY.get((target.to, event.actor))
            if policy is not None and _RANK[event.evidence] < _RANK[policy[0]]:
                # §9.4: below the minimum to suggest, held for a person.
                candidates.append(target.to)
                reasons.append(f"evidence_below_suggest:{target.to.value}")
                status, owner, owner_reason = BusinessStatus.NEEDS_REVIEW, "us", "review"
                steps.append(Step(event, column, before, status, "visibility", "held for review"))
                continue
            if level == "auto_eligible" and (
                policy is None
                or event.evidence is EvidenceClass.E3_TEXT
                or _RANK[event.evidence] < _RANK[policy[1]]
                or (not history_complete and target.to in CLOSED_STATUSES)
                or (target.to is BusinessStatus.ACCEPTED and not event.q13)
            ):
                level = "suggest"
        if target.to is BusinessStatus.NEEDS_REVIEW and column is not None:
            reasons.append(target.note or column.value)
        status = target.to
        owner = target.owner or owner
        owner_reason = event.kind.value
        category = event.kind.value
        if _RANK[event.evidence] < _RANK[weakest]:
            weakest = event.evidence
        if event.kind is EventKind.EMPLOYEE_QUOTED:
            employee_quoted = True
        steps.append(Step(event, column, before, status, level, target.note))

    # §9.3 rule 1 and §7.3: incomplete history never supports a terminal
    # status on its own; the proposal says so.
    if not history_complete:
        flags.append("history_incomplete")
        if status in CLOSED_STATUSES:
            reasons.append("history_incomplete")
    conflicting = bool(facts["conflicting_quotes"])
    if conflicting:
        flags.append("conflicting_quotes")
    delivery_unverified = "delivery_unverified" in flags or desk.delivery_uncertain

    owner, owner_reason = _owner(
        status,
        owner,
        owner_reason,
        promise_open=promise_open and last_ours is not None,
        conflicting=conflicting,
        delivery_unverified=delivery_unverified,
        history_complete=history_complete,
        sent_visible=conversation.completeness.sent_side_visible,
    )

    moved = [s for s in steps if s.to_status is not s.from_status]
    if (status, owner) == (start, start_owner):
        overall: Literal["none", "visibility", "suggest", "auto_eligible"] = "none"
    elif status is BusinessStatus.NEEDS_REVIEW or (
        moved and all(s.level == "visibility" for s in moved)
    ):
        overall = "visibility"
    elif not moved:
        overall = "visibility" if owner == "us" else "suggest"
    elif all(s.level == "auto_eligible" for s in moved):
        overall = "auto_eligible"
    else:
        overall = "suggest"
    return OutcomeProposal(
        request_id=conversation.request_id,
        from_status=start,
        from_owner=start_owner,
        to_status=status,
        owner=owner,
        owner_reason=owner_reason,
        level=overall,
        steps=tuple(steps),
        events=events,
        reasons=tuple(dict.fromkeys(reasons)),
        evidence=weakest if moved else EvidenceClass.NONE,
        category=category,
        history_complete=history_complete,
        conflicting_quotes=conflicting,
        delivery_unverified=delivery_unverified,
        current_quote_message_id=facts["current_quote"],  # type: ignore[arg-type]
        employee_quoted=employee_quoted,
        candidates=tuple(dict.fromkeys(candidates)),
        flags=tuple(dict.fromkeys(flags)),
    )


def _owner(
    status: BusinessStatus,
    owner: Owner,
    reason: str,
    *,
    promise_open: bool,
    conflicting: bool,
    delivery_unverified: bool,
    history_complete: bool,
    sent_visible: bool,
) -> tuple[Owner, str]:
    """§9.5. Never changes the status; no timer, no inactivity rule (Q2)."""
    if status in (BusinessStatus.NEEDS_REVIEW, BusinessStatus.OPEN, BusinessStatus.NEW):
        if status is BusinessStatus.OPEN and not history_complete and not sent_visible:
            return "unknown", "response_may_exist_outside_mailbox"
        if promise_open:
            return "us", "promise_to_revert"
        return "us", reason or "rfq_admitted"
    if status in CLOSED_STATUSES and status is not BusinessStatus.ACCEPTED:
        return "none", reason
    if conflicting:
        return "us", "conflicting_quotes"
    if delivery_unverified:
        return "us", "delivery_unverified"
    if promise_open:
        return "us", "promise_to_revert"
    if status is BusinessStatus.ACCEPTED:
        if owner == "us":
            return "us", "quotation_action_outstanding"
        return "none", "commercially_completed"
    return "customer", reason

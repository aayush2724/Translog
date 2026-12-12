"""The live session, serialised for the browser.

Pure functions over domain types and session facts: no I/O, no `Settings`, no
mutation. Credentials have no path into a snapshot because no function here can
see one — the same rule `serialize` follows for the scripted POC, and the
reason the "no credential in any snapshot" test can be written at all.

Field rendering is imported from `serialize` and `formatting` rather than
rewritten, so the live view and the scripted view cannot drift apart on how a
weight or a transit time is spelled.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple
from zoneinfo import ZoneInfo

from translog_quote import bootstrap
from translog_quote.config import WebCargoMode
from translog_quote.domain.conversation.successor import (
    REOPENABLE_STATES,
    is_marked_unresolved,
    is_reopen_successor,
    parse_successor,
    root_of,
)
from translog_quote.domain.goods_type import dangerous_goods_declared
from translog_quote.domain.quotation import (
    EDITED_BODY_MAX_CHARS,
    NOTE_MAX_CHARS,
    SIMULATED_RATE_NOTICE,
)
from translog_quote.domain.rates import RateStrategy, rate_options
from translog_quote.domain.rates.offers import offer_for, other_offers
from translog_quote.domain.shipment_profile import ShipmentProfile, profile_of
from translog_quote.domain.workflow import RequestState
from translog_quote.interface.demo.formatting import FIELD_LABELS, render_transit
from translog_quote.interface.demo.poc_demo import FIELD_TITLES
from translog_quote.interface.web.historical import HistoricalMailbox, HistoricalView
from translog_quote.interface.web.serialize import (
    _render_value as render_value,
)
from translog_quote.interface.web.serialize import (
    email_json,
    validation_json,
)
from translog_quote.pipeline.audit import AuditEventType
from translog_quote.pipeline.inbound import is_shipment_status

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from translog_quote.domain.quotation import ReviewPacket
    from translog_quote.domain.rates import Rate, RateOptions, RatePreference, Selection
    from translog_quote.interface.jobs.automation import AutomationStatus
    from translog_quote.interface.web.live_session import LiveRequest, LiveSession
    from translog_quote.interface.web.multi_account_session import MultiAccountSession
    from translog_quote.pipeline import RateSearchOutcome
    from translog_quote.pipeline.audit import AuditEvent

Json = dict[str, object]

_FASTEST = RateStrategy.FASTEST

#: The disclosure the interface must never render a simulated rate without.
#: Imported from the domain rather than retyped, so the browser cannot end up
#: showing a softer wording than the client's own quotation email carries.
SIMULATED_BANNER = "SIMULATED WEBCARGO DATA — DEMO ONLY"

#: The audit event a message's arrival is recorded under. Named because the
#: timeline has to treat it specially: it is the one event that can legitimately
#: repeat for a single message.
EMAIL_RECEIVED = "email_received"

#: The activity timeline: one row per stage, the audit event that proves it
#: happened, and which occurrence of that event to read.
#:
#: Timestamps are looked up, never generated. A stage with no matching event is
#: reported as not yet reached rather than given a plausible time — a timeline
#: that invents its own history is worse than one with gaps in it, because a
#: reader cannot tell the two apart.
#: Each row is (key, label once done, audit event, which occurrence, label
#: while not yet done). The fifth element exists because a few stages describe
#: an *outcome*, and reading that outcome back before it has happened states
#: something untrue: a row saying "Clarification sent" above a note saying
#: "Waiting for a person to approve and send" contradicts itself, and the half
#: a presenter reads aloud is the wrong half. `None` means the stage reads the
#: same either way.
TIMELINE: tuple[tuple[str, str, str, int, str | None], ...] = (
    ("enquiry_received", "Enquiry email received", "email_received", 0, None),
    ("extraction", "AI extraction", "extraction_called", 0, None),
    ("validation", "Validation", "validated", 0, None),
    (
        "clarification_sent",
        "Clarification sent",
        "clarification_sent",
        0,
        "Clarification awaiting approval",
    ),
    ("reply_received", "Client reply received", "email_received", 1, None),
    ("rate_search", "Rate search", "rates_fetched", 0, None),
    ("rate_selected", "Rate selected", "rate_selected", 0, None),
    ("approval_decided", "Human approval", "approval_decided", 0, None),
    ("quotation_sent", "Quotation sent", "quotation_sent", 0, None),
)

#: The audit events that prove a request entered the clarification loop, and
#: the timeline steps that exist only inside it.
_CLARIFICATION_EVENTS = frozenset(
    {
        AuditEventType.CLARIFICATION_DRAFTED,
        AuditEventType.CLARIFICATION_APPROVED,
        AuditEventType.CLARIFICATION_SENT,
    }
)
_CLARIFICATION_STEPS = frozenset({"clarification_sent", "reply_received"})

#: What the interface says about the step a request is currently sitting on.
#: Only ever attached to the *current* step, so a pending step further down
#: reads as pending rather than as something being waited for.
_WAITING_NOTES: dict[str, str] = {
    "clarification_sent": "Waiting for a person to approve and send",
    "reply_received": "Waiting for client reply",
    "approval_decided": "Waiting for approval",
}

#: Who a waiting step is waiting on. The interface marks the two differently,
#: because "we are blocked on you" and "we are blocked on the client" are the
#: two facts a presenter is actually narrating, and a single marker for both
#: leaves the room unable to tell whose move it is.
_WAITING_ON: dict[str, str] = {
    "clarification_sent": "operator",
    "reply_received": "client",
    "approval_decided": "operator",
}

_STATUS_LABELS: dict[RequestState, tuple[str, str]] = {
    RequestState.RECEIVED: ("RECEIVED", "gray"),
    RequestState.EXTRACTED: ("EXTRACTED", "blue"),
    RequestState.NEEDS_INFO: ("INFORMATION REQUIRED", "amber"),
    RequestState.CLARIFICATION_SENT: ("AWAITING CLIENT REPLY", "blue"),
    RequestState.VALIDATED: ("VALIDATED", "green"),
    RequestState.RATE_SELECTED: ("AWAITING APPROVAL", "amber"),
    RequestState.PENDING_APPROVAL: ("AWAITING APPROVAL", "amber"),
    RequestState.QUOTATION_SENT: ("QUOTATION SENT", "green"),
    RequestState.MAKER_REJECTED: ("DECLINED — NOT SENT", "gray"),
    RequestState.NO_ELIGIBLE_RATE: ("NO ELIGIBLE RATE", "gray"),
    RequestState.CLOSED_NO_RATES: ("NO RATES — CLIENT NOTIFIED", "gray"),
    RequestState.MANUAL_REVIEW: ("MANUAL REVIEW", "amber"),
    RequestState.FAILED: ("FAILED", "gray"),
    RequestState.ACCEPTED: ("ACCEPTED", "green"),
    RequestState.DECLINED: ("CLIENT DECLINED", "gray"),
    RequestState.RESOLVED: ("RESOLVED", "gray"),
}


def status_json(request: LiveRequest) -> Json:
    if request.reconciliation is not None:
        labels = {
            "non_quotation": "Excluded: non-quotation correspondence",
            "followup": "Follow-up linked to original enquiry",
            "manual_quotation": "Quoted by employee — awaiting customer",
            "completed": "Completed by employee",
        }
        return {
            "state": request.state.value,
            "label": labels[request.reconciliation.kind],
            "tone": "gray",
        }
    label, tone = _STATUS_LABELS.get(request.state, (request.state.value.upper(), "gray"))
    return {"state": request.state.value, "label": label, "tone": tone}


def shipment_json(request: LiveRequest) -> list[Json]:
    """Every canonical field with its value and why it is empty when it is.

    Status comes from the record and the deterministic validator, never from an
    extraction: "known" means the canonical record holds a value and "missing"
    means a rule demands one. Nothing inferred is presented as confirmed.
    """
    missing = set(request.validation.missing_fields)
    rows: list[Json] = []
    for name, label in FIELD_LABELS:
        value = getattr(request.record, name)
        if value is not None:
            status = "known"
        elif any(field.value == name for field in missing):
            status = "missing"
        else:
            status = "not_required"
        rows.append(
            {
                "field": name,
                "label": FIELD_TITLES.get(name, label),
                "value": render_value(name, value),
                "status": status,
                "source": "reply" if name in request.merged_fields else None,
            }
        )
    return rows


def _rate_json(rate: Rate) -> Json:
    return {
        "carrier_code": rate.carrier_code,
        "carrier_name": rate.carrier_name,
        "product": rate.product,
        "amount": str(rate.total_amount) if rate.total_amount is not None else None,
        "currency": rate.currency,
        "transit": render_transit(rate.transit),
        # The adapter's own per-rate identity, so the browser can mark exactly
        # the selected card. Matching on carrier_code alone flagged every rate
        # from the winning carrier as SELECTED; source_ref is unique per rate.
        "source_ref": rate.source_ref,
    }


def rates_json(outcome: RateSearchOutcome) -> Json:
    """The whole rate pipeline, including what it threw away and why.

    Exclusions are carried deliberately: the approver has to see *why* a
    carrier is absent, and silence there is indistinguishable from a bug.
    """
    selection = outcome.selection
    # The cheapest eligible rate, from the same eligible set, so the board can
    # mark it beside the fastest. Null when it is the fastest rate too, or when
    # prices cannot be compared (see `rate_options`).
    options = rate_options(outcome.filtered.eligible)
    cheapest_ref = (
        options.cheapest.rate.source_ref
        if options is not None and options.cheapest is not None and not options.same_rate
        else None
    )
    return {
        "simulated": outcome.uses_mock_data,
        "banner": SIMULATED_BANNER if outcome.uses_mock_data else None,
        "adapter_id": outcome.adapter_id,
        "returned": outcome.returned,
        "eligible_count": len(outcome.filtered.eligible),
        "excluded_count": len(outcome.filtered.excluded),
        "query": {
            # The place as the client stated it, unless a resolver supplied a
            # real identifier. Renamed from "origin_iata": the value is no
            # longer always an airport code, and a key that says it is would
            # be the same lie the lane table used to tell.
            "origin": outcome.query.origin.display,
            "destination": outcome.query.destination.display,
            "weight_kg": outcome.query.weight_kg,
            "date": outcome.query.date.isoformat(),
        },
        "eligible": [_rate_json(rate) for rate in outcome.filtered.eligible],
        # Excluded rows carry the rate itself, not just the carrier: an operator
        # handed a request whose returned rates were all excluded (e.g. a door
        # delivery WebCargo cannot confirm) prices it from these rows. Only
        # fields the rate already holds — WebCargo's route and times are not on
        # the rate and are not invented here.
        "excluded": [
            {
                **_rate_json(excluded.rate),
                "departure_date": excluded.rate.departure_date_label or None,
                "reason": excluded.reason.value,
                "detail": excluded.detail,
            }
            for excluded in outcome.filtered.excluded
        ],
        "selection": None
        if selection is None
        else {
            **_rate_json(selection.rate),
            "reason": selection.reason,
            "runners_up": [_rate_json(rate) for rate in selection.runners_up],
        },
        "cheapest_ref": cheapest_ref,
        "fastest_is_cheapest": bool(options is not None and options.same_rate),
        "strategy": "Fastest eligible transit leads; the cheapest eligible rate is marked "
        "beside it. The operator chooses which one to quote.",
    }


def _candidate_scope(
    *, returned: int, simulated: bool, completeness: str | None, lead: str = "Fastest"
) -> str:
    """One accurate sentence about how wide the "fastest eligible" search was.

    Never claims the selected rate is globally fastest: it is the fastest of the
    candidates the provider returned, which for WebCargo is a price-truncated
    "lowest rates" set. A simulated run says so plainly; a real run reports the
    returned count and, when the provider stated no total, says completeness is
    unconfirmed rather than implying it. Nothing here is invented — the count is
    the count, and the absence of a provider total is reported as an absence.
    """
    plural = "" if returned == 1 else "s"
    if simulated:
        return (
            f"{lead} eligible among {returned} simulated rate{plural} — "
            "demonstration data, not a live WebCargo result."
        )
    scope = (
        f"{lead} eligible among the {returned} rate{plural} WebCargo returned — "
        f"not necessarily the {lead.lower()} that exists."
    )
    if not completeness:
        scope += " WebCargo stated no total, so completeness is unconfirmed."
    return scope


#: How the client's own wording is described on the approval card.
_PREFERENCE_WORDING: dict[str, str] = {
    "fastest": "The client asked for speed (e.g. fastest / urgent).",
    "cheapest": "The client asked for the lowest price (e.g. cheapest / best price).",
    "unclear": "The client mentioned both speed and price; choose the option that fits.",
}
_NO_PREFERENCE = "The client did not state a speed or price preference."


def _option_json(
    key: str, label: str, selection: Selection, outcome: RateSearchOutcome, *, recommended: bool
) -> Json:
    """One option on the approval card, from fields the rate already holds,
    plus the other dates the same offer departs (listed on this card, never as
    separate "other rates")."""
    rate = selection.rate
    offer = offer_for(rate, outcome.filtered.eligible)
    return {
        "key": key,
        "label": label,
        "recommended": recommended,
        "carrier": f"{rate.carrier_name} ({rate.carrier_code})",
        "service": rate.product,
        "transit": render_transit(rate.transit),
        "price": f"{rate.total_amount} {rate.currency}",
        "departure_date": rate.departure_date_label or outcome.query.date.isoformat(),
        "departure_time": rate.departure_time_label or None,
        "arrival": rate.arrival_label or None,
        "per_kg": rate.rate_per_kg_label or None,
        "reason": selection.reason,
        "source_ref": rate.source_ref,
        "also_departs": list(offer.also_departs),
    }


def options_json(
    options: RateOptions | None,
    outcome: RateSearchOutcome,
    *,
    recommended: RateStrategy,
) -> list[Json]:
    """The rate options an operator chooses between: one when the fastest rate is
    also the cheapest (or the cheapest cannot be determined), else two."""
    if options is None:
        return []
    fastest_key, cheapest_key = "fastest", "cheapest"
    if options.cheapest is None or options.same_rate:
        label = "Fastest and cheapest" if options.same_rate else "Fastest"
        return [_option_json(fastest_key, label, options.fastest, outcome, recommended=True)]
    return [
        _option_json(
            fastest_key,
            "Fastest",
            options.fastest,
            outcome,
            recommended=recommended.value == fastest_key,
        ),
        _option_json(
            cheapest_key,
            "Cheapest",
            options.cheapest,
            outcome,
            recommended=recommended.value == cheapest_key,
        ),
    ]


def _late_notice(late: RatePreference | None, recommended_key: str) -> str | None:
    """What a preference stated after the card was built means for the operator.

    Never changes the preselected option — it tells the person, who decides."""
    if late is None:
        return None
    wording = {
        "fastest": "now asks for speed (fastest)",
        "cheapest": "now asks for the lowest price (cheapest)",
        "unclear": "mentions both speed and price",
    }[late.value]
    head = f"The client wrote after these rates were shown and {wording}."
    if late.value == recommended_key:
        return f"{head} That matches the preselected option."
    return (
        f"{head} The preselected option ({recommended_key}) was not changed — "
        "check the client's latest message and choose the option to quote."
    )


def _other_rates_json(options: RateOptions | None, outcome: RateSearchOutcome) -> Json:
    """The "Other rates" column: one card per distinct offer (see
    `domain.rates.offers`), its other departure dates listed on the card."""
    listed, total = other_offers(options, outcome.filtered.eligible)
    return {
        "other_rates": [
            {
                "rate_ref": offer.rate.source_ref,
                "carrier": f"{offer.rate.carrier_name} ({offer.rate.carrier_code})",
                "service": offer.rate.product,
                "transit": render_transit(offer.rate.transit),
                "price": f"{offer.rate.total_amount} {offer.rate.currency}",
                "departure_date": offer.rate.departure_date_label or None,
                "departure_time": offer.rate.departure_time_label or None,
                "arrival": offer.rate.arrival_label or None,
                "per_kg": offer.rate.rate_per_kg_label or None,
                "also_departs": list(offer.also_departs),
                "tradeoff": offer.tradeoff,
            }
            for offer in listed
        ],
        "other_rates_total": total,
    }


def approval_json(
    packet: ReviewPacket,
    outcome: RateSearchOutcome,
    *,
    approver: str,
    options: RateOptions | None = None,
    preference: RatePreference | None = None,
    recommended: RateStrategy | None = None,
    late_preference: RatePreference | None = None,
) -> Json:
    """Everything the approval card must show before anyone may click.

    The simulated-rate warning is part of the payload rather than a frontend
    decoration: an approver deciding on invented numbers must be told so by the
    same system that produced them.

    The top-level carrier/price fields describe the packet's current selection
    (the recommended option); ``options`` lists what the operator may choose
    between, and whichever they pick is what the quotation is built from.
    """
    rate = packet.selection.rate
    recommended_key = recommended.value if recommended is not None else "fastest"
    return {
        "reference": packet.request_id,
        "simulated": outcome.uses_mock_data,
        "banner": SIMULATED_BANNER if outcome.uses_mock_data else None,
        "notice": SIMULATED_RATE_NOTICE if outcome.uses_mock_data else None,
        "review_sent_to": approver,
        "carrier": f"{rate.carrier_name} ({rate.carrier_code})",
        "service": rate.product,
        "transit": render_transit(rate.transit),
        "price": f"{rate.total_amount} {rate.currency}",
        # The day this rate departs. The search aggregates every returned date
        # tab (AMB-8: all-dates candidate set), so the winner may leave on a
        # different day than the searched shipment date — the provider's own
        # date label is shown when it gave one, falling back to the searched
        # date. Never reformatted, never guessed.
        "departure_date": rate.departure_date_label or outcome.query.date.isoformat(),
        "searched_date": outcome.query.date.isoformat(),
        "reason": packet.selection.reason,
        # The scope of the optimisation, so "fastest" is never read as global.
        # `candidate_scope` is the plain-language sentence the card shows;
        # `completeness` is the provider's own verbatim note, or null when none
        # was given (which the sentence then states outright).
        "candidate_scope": _candidate_scope(
            returned=outcome.returned,
            simulated=outcome.uses_mock_data,
            completeness=outcome.completeness,
            lead="Cheapest" if recommended_key == "cheapest" else "Fastest",
        ),
        "options": options_json(
            options,
            outcome,
            recommended=recommended if recommended is not None else _FASTEST,
        ),
        "recommended_option": recommended_key,
        "client_preference": preference.value if preference is not None else None,
        # After a late message, `preference` is what the card was built on, and
        # the line says so; the late notice below says what changed since.
        "client_preference_text": ("In the enquiry: " if late_preference is not None else "")
        + _PREFERENCE_WORDING.get(
            preference.value if preference is not None else "", _NO_PREFERENCE
        ),
        "cheapest_unavailable": options.cheapest_unavailable if options is not None else None,
        "late_preference": late_preference.value if late_preference is not None else None,
        "note_max_chars": NOTE_MAX_CHARS,
        "edited_body_max_chars": EDITED_BODY_MAX_CHARS,
        **_other_rates_json(options, outcome),
        "late_preference_notice": _late_notice(late_preference, recommended_key),
        "completeness": outcome.completeness,
        "excluded": [
            {
                "carrier_name": excluded.rate.carrier_name,
                "reason": excluded.reason.value,
                "detail": excluded.detail,
            }
            for excluded in packet.rates.excluded
        ],
    }


def decision_json(request: LiveRequest) -> Json | None:
    """What the person decided, and what followed from it.

    `sent` is reported as observed rather than inferred from the state: "the
    state says QUOTATION_SENT" and "the sink accepted a message" are two
    different claims, and a demonstration is entitled to show both.
    """
    if request.decision is None:
        return None
    approved = request.state is RequestState.QUOTATION_SENT
    return {
        "approved": approved,
        "by": request.decision.by,
        "at": request.decision.at.isoformat(),
        "reason": getattr(request.decision, "reason", ""),
        "sent": request.quotation_sent,
        # Which option was quoted and the rate it carried, so the record says
        # what the client was actually sent. Null on a decline.
        "quoted_option": request.quoted_option.value if request.quoted_option else None,
        # What the approving person wrote, as sent / as kept internally.
        "client_note": request.packet.client_note if request.packet and approved else None,
        "internal_note": request.packet.internal_note if request.packet and approved else None,
        # The email as rewritten by the approver, when they did; null otherwise.
        "edited_body": (
            (request.packet.edited_body or None) if request.packet and approved else None
        ),
        "quoted_rate": None
        if not request.quotation_sent or request.packet is None
        else (
            f"{request.packet.selection.rate.carrier_name} "
            f"({request.packet.selection.rate.carrier_code}) — "
            f"{request.packet.selection.rate.total_amount} "
            f"{request.packet.selection.rate.currency}, "
            f"{render_transit(request.packet.selection.rate.transit)}"
        ),
        "headline": "APPROVED — quotation sent to the client"
        if approved
        else "DECLINED — quotation not sent",
    }


def _occurrence(events: list[AuditEvent], name: str, index: int) -> AuditEvent | None:
    """The nth event of a type, or None. How a stage learns when it happened."""
    if name == EMAIL_RECEIVED:
        return _nth_distinct_email(events, index)
    matching = [event for event in events if event.event.value == name]
    return matching[index] if len(matching) > index else None


def _nth_distinct_email(events: list[AuditEvent], index: int) -> AuditEvent | None:
    """The nth distinct *message*, in arrival order — not the nth event.

    Older releases re-ingested enquiries that still had an unsent clarification
    draft at restart. The audit can therefore carry the same Message-ID more
    than once. Only a different message can advance the reply row.
    """
    first_seen: dict[str, AuditEvent] = {}
    for event in events:
        if event.event.value != EMAIL_RECEIVED:
            continue
        message_id = event.detail.get("message_id")
        if isinstance(message_id, str) and message_id not in first_seen:
            first_seen[message_id] = event
    ordered = list(first_seen.values())
    return ordered[index] if len(ordered) > index else None


def timeline_json(request: LiveRequest, events: list[AuditEvent]) -> list[Json]:
    """The activity timeline for one request, from its own audit trail.

    Every completed row carries the real moment its event was recorded. The two
    stages that correspond to an actual email — the enquiry and the reply —
    prefer the message's own ``Date`` header over the moment we processed it,
    because "when the client wrote" is the fact a presenter is describing.

    Nothing here is hardcoded as complete: a row is done because an event for
    it exists, and the first row that is not done is the one the request is
    sitting on.
    """
    mine = [event for event in events if event.request_id == request.request_id]
    emails = {"enquiry_received": request.enquiry, "reply_received": request.reply}

    # Whether this request ever entered the clarification loop. A complete
    # enquiry never does, and its timeline must not carry the two steps that
    # belong to that loop: rendered as pending they read as things still owed
    # — "Clarification awaiting approval", "Client reply received" — which
    # invents a human action nobody needs to take. Evidence, not inference:
    # a clarification event in the audit trail, a draft currently held, the
    # NEEDS_INFO state itself, or a merged reply (which only the loop produces).
    saw_clarification = (
        request.clarification is not None
        or request.state is RequestState.NEEDS_INFO
        or request.reply_received
        or any(event.event in _CLARIFICATION_EVENTS for event in mine)
    )

    rows: list[Json] = []
    current_marked = False
    for key, label, event_name, index, pending_label in TIMELINE:
        if key in _CLARIFICATION_STEPS and not saw_clarification:
            continue
        event = _occurrence(mine, event_name, index)
        email = emails.get(key)
        at = email.received_at if email is not None else (event.at if event else None)

        done = at is not None
        current = not done and not current_marked
        if current:
            current_marked = True

        rows.append(
            {
                "key": key,
                # The done label is only used once the audit event proving the
                # stage happened actually exists. For the clarification that
                # event is emitted after the sink accepted the message, so the
                # row cannot read "sent" until something really was.
                "label": label if done else (pending_label or label),
                "state": "done" if done else "current" if current else "pending",
                "at": at.isoformat() if at is not None else None,
                "note": _WAITING_NOTES.get(key, "Pending") if current else None,
                "waiting_on": _WAITING_ON.get(key) if current else None,
            }
        )

    if request.awaiting_clarification_approval and not any(
        row["key"] == "clarification_sent" and row["state"] == "current" for row in rows
    ):
        # A second or later clarification round, and the template has no row
        # for one: it carries a single clarification row and a single reply
        # row, both pinned to the first occurrence. Once round one has been
        # sent and answered, both read as done and the next template row —
        # rate search — inherits "current". The screen then reports the system
        # as pricing the shipment while it is in fact parked on a person, which
        # is the one thing a desk must never state backwards.
        #
        # Only the marker moves. Unlike manual review the later rows are not
        # dropped, because they will still happen: this request resumes the
        # moment the draft is approved and the client answers.
        for row in rows:
            if row["state"] == "current":
                row["state"] = "pending"
                row["note"] = None
                row["waiting_on"] = None
        after_last_done = max(
            (index for index, row in enumerate(rows) if row["state"] == "done"), default=-1
        )
        rows.insert(
            after_last_done + 1,
            {
                "key": "clarification_pending",
                "label": "Clarification awaiting approval",
                "state": "current",
                "at": None,
                "note": _WAITING_NOTES["clarification_sent"],
                "waiting_on": _WAITING_ON["clarification_sent"],
            },
        )

    if request.state is RequestState.MANUAL_REVIEW:
        # Automated processing has stopped, and the timeline must say so.
        # Without this, the first not-yet-done template row rendered as the
        # current step — a manual-review request read "Rate search — Pending",
        # which is a promise the workflow will not keep. The rows that already
        # happened stay; the ones that will not happen automatically are
        # replaced by the one true statement about where the request is.
        rows = [row for row in rows if row["state"] == "done"]
        rows.append(
            {
                "key": "manual_review",
                "label": "Manual review",
                "state": "current",
                "at": None,
                "note": "Handed to a person — automated processing has stopped",
                "waiting_on": "operator",
            }
        )

    if request.state is RequestState.RESOLVED:
        # Handed to a person, then settled by them. Ends on who resolved it,
        # the same way the manual-review block ends on the hand-over.
        rows = [row for row in rows if row["state"] == "done"]
        rows.append(
            {
                "key": "manual_review",
                "label": "Manual review",
                "state": "done",
                "at": None,
                "note": "Handed to a person",
                "waiting_on": None,
            }
        )
        rows.append(
            {
                "key": "resolved",
                "label": "Resolved",
                "state": "done",
                "at": request.resolved_at.isoformat() if request.resolved_at else None,
                "note": f"Resolved by {request.resolved_by}"
                if request.resolved_by
                else "Resolved by an operator",
                "waiting_on": None,
            }
        )

    if request.state in (RequestState.CLOSED_NO_RATES, RequestState.NO_ELIGIBLE_RATE):
        # The search ran and found no usable rate. Same failure mode the manual-
        # review block fixes: without this the first not-done row rendered as
        # "Rate search — Pending" (or "Rate selected — Pending"), reading as
        # stuck when the request is in fact done. Drop the rows that will not
        # happen and end on the true, terminal outcome.
        notified = request.state is RequestState.CLOSED_NO_RATES
        rows = [row for row in rows if row["state"] == "done"]
        rows.append(
            {
                "key": "no_rates",
                "label": "No eligible rate — client notified"
                if notified
                else "No eligible rate found",
                "state": "done" if notified else "current",
                "at": None,
                "note": None
                if notified
                else "No rate could be sourced; a client could not be notified — needs a look",
                "waiting_on": None if notified else "operator",
            }
        )
    if stage_of(request) == "completed":
        # A declined or failed request: nothing further will happen, so the
        # first step still owed becomes the end — how the request actually
        # ended, at the moment it settled — and the steps after it are dropped
        # rather than left reading as pending. The endings written above
        # (resolved, no rates) are already complete and are left alone.
        for index, row in enumerate(rows):
            if row["state"] != "done":
                ended = _settled_at(request)
                row.update(
                    {
                        "key": "ended",
                        "label": outcome_of(request)[1],
                        "state": "done",
                        "at": ended.isoformat() if ended is not None else None,
                        "note": None,
                        "waiting_on": None,
                    }
                )
                del rows[index + 1 :]
                break
    return rows


def audit_json(events: list[AuditEvent]) -> list[Json]:
    """The activity timeline.

    The pipeline's own audit trail, not a second narration written for the
    screen — so what the operator explains to the room is the same evidence the
    system recorded. Details carry field names, counts, carrier codes and
    approver names; never a body, an address, or a credential.
    """
    return [
        {
            "event": event.event.value,
            "request_id": event.request_id,
            "at": event.at.isoformat(),
            "detail": {key: str(value) for key, value in sorted(event.detail.items())},
        }
        for event in events
    ]


def _headline(request: LiveRequest) -> str:
    """What to call this request on a card.

    The email's own subject, with any reply prefix and the lane suffix trimmed
    so a card reads as a title rather than as a mail header. Falls back to the
    request id, which is always present — a card must never be blank.
    """
    subject = request.subject.strip()
    while subject.lower().startswith("re:"):
        subject = subject[3:].strip()
    head, separator, _ = subject.partition(" - ")
    headline = head if separator else subject
    if headline:
        return headline
    # No subject: the lane names the request better than its reference does;
    # the reference stays on the line above. Only with no lane either does the
    # card say so, with the short id so it stays identifiable.
    record = getattr(request, "record", None)
    lane = " → ".join(
        part
        for part in (getattr(record, "origin", None), getattr(record, "destination", None))
        if part
    )
    return lane or f"(no subject) · {request.request_id.split(':')[-1]}"


#: States a demonstration request is still "new" in: nothing has been sent for
#: it yet, so the presenter has not acted on it. Once a clarification goes out
#: the request is under way and the badge would be describing the past.
_UNTOUCHED = frozenset({RequestState.RECEIVED, RequestState.EXTRACTED, RequestState.NEEDS_INFO})

#: The audit reason recorded when a first-contact enquiry for sea freight is
#: handed to a person (pipeline/clarification_loop.py). The one place the
#: desk records that an enquiry was sea, and which loading terms it used.
_SEA_REASON = "out_of_scope_sea_freight"

#: Quote-stage states: a quotation reached the client (it may since have been
#: accepted or declined by them).
_QUOTED = frozenset({RequestState.QUOTATION_SENT, RequestState.ACCEPTED, RequestState.DECLINED})
_airport_code = bootstrap.build_airport_code_lookup()


def freight_by_request(events: Iterable[AuditEvent]) -> dict[str, str]:
    """request_id -> "sea" or "domestic" for the enquiries the desk handed to a
    person for that reason (audit, never notes: K-5). Everything else is air."""
    found: dict[str, str] = {}
    for event in events:
        if event.event is AuditEventType.MANUAL_REVIEW_ESCALATED:
            reason = event.detail.get("reason")
            if reason == _SEA_REASON:
                found[event.request_id] = "sea"
            elif reason == "domestic_lane":
                found[event.request_id] = "domestic"
    return found


def request_facts(request: LiveRequest, *, account_id: str, freight: str) -> Any:
    """The business projection's input for one desk request (§15.1)."""
    from translog_quote.domain.conversation.business_view import RequestFacts

    return RequestFacts(
        request_id=request.request_id,
        account_id=account_id,
        state=request.state,
        legacy_reconciliation=request.reconciliation.kind if request.reconciliation else None,
        notes=tuple(request.manual_review_notes),
        received_at=request.enquiry.received_at if request.enquiry else None,
        freight=freight,  # type: ignore[arg-type]
    )


def _engine_sessions(session: Any, account_filter: str | None = None) -> list[Any]:
    owners = getattr(session, "sessions", None)
    sessions = (
        [s for a, s in owners.items() if account_filter is None or a == account_filter]
        if isinstance(owners, dict)
        else [session]
    )
    return [s for s in sessions if callable(getattr(s, "conversation_rows", None))]


def sync_conversation(session: Any) -> bool:
    """Give each request its engine status row, in memory, so the desk's own
    rules (counts, Pending/Completed, outcome, archive) use the validated
    outcome. Returns whether any engine is on. With every engine off nothing
    is read or changed, and every rule stays the legacy one."""
    on = False
    for owner in _engine_sessions(session):
        rows = owner.conversation_rows()
        if rows is None:
            continue
        on = True
        for rid, request in owner.requests.items():
            request.conversation = rows.get(rid)
    return on


def business_block(
    session: Any, *, selected: str | None = None, account_filter: str | None = None
) -> Json | None:
    """What the request details need about conversation outcomes, or ``None``
    when no session's engine is on (nothing read; the snapshot gains no key).

    Deliberately small (revised M4 direction, 2026-12-09): no extra tiles or
    lists (the existing desk counts already use the engine's status). Per
    request only the status, the row version and what Mark as unresolved and
    a pending suggestion need; the full decision timeline only for the
    request that is open. Decisions come from each session's cached read."""
    from translog_quote.domain.conversation.status import CLOSED_STATUSES

    statuses: dict[str, Json] = {}
    timeline: list[Json] = []
    on = False
    for owner in _engine_sessions(session, account_filter):
        rows = owner.conversation_rows()
        if rows is None:
            continue
        on = True
        decisions = owner.conversation_decisions()
        by_id = {d.decision_id: d for d in decisions}
        superseded = {d.supersedes for d in decisions if d.supersedes}
        open_suggestion: dict[str, Any] = {}
        for d in decisions:
            if d.level == "suggest" and d.decision_id not in superseded:
                open_suggestion[d.request_id] = d
        for rid, row in rows.items():
            last = by_id.get(row.last_decision_id) if row.last_decision_id else None
            suggestion = open_suggestion.get(rid)
            if suggestion is not None and suggestion.decision_id == row.last_decision_id:
                suggestion = None
            statuses[rid] = {
                "status": row.status.value,
                "owner": row.owner,
                "version": row.version,
                "last_decision_id": row.last_decision_id,
                # A closing decision Mark as unresolved reverses (§12.3).
                "closure": (
                    row.last_decision_id
                    if last is not None
                    and row.status in CLOSED_STATUSES
                    and last.category != "reverse"
                    else None
                ),
                "suggestion": _decision_json(suggestion) if suggestion is not None else None,
            }
        if selected is not None and selected in rows:
            timeline = [
                _decision_json(d)
                for d in sorted(
                    (d for d in decisions if d.request_id == selected),
                    key=lambda d: (d.at.isoformat() if d.at else "", d.decision_id),
                )
            ]
    if not on:
        return None
    return {"statuses": statuses, "selected_decisions": timeline}


def _decision_json(decision: Any) -> Json:
    """One decision on the timeline. Evidence spans are text for ``textContent``
    only (§15.5); the facts shown are attribution, never message text."""
    facts = decision.facts or {}
    return {
        "decision_id": decision.decision_id,
        "level": decision.level,
        "from": decision.from_status.value if decision.from_status else None,
        "to": decision.to_status.value,
        "owner": decision.owner,
        "category": decision.category,
        "by": decision.by,
        "at": decision.at.isoformat() if decision.at else None,
        "note": decision.note,
        "supersedes": decision.supersedes,
        "workflow_effect": decision.workflow_effect.value if decision.workflow_effect else None,
        "actor_role": facts.get("actor_role"),
        "cross_mailbox": bool(facts.get("cross_mailbox", False)),
        "evidence": [
            {"message_id": ref.message_id, "kind": ref.kind, "span": ref.span}
            for ref in decision.evidence
        ],
    }


def sea_markers_by_request(events: Iterable[AuditEvent]) -> dict[str, tuple[str, ...]]:
    """request_id -> the sea terms the desk recorded when it handed that enquiry
    over, in one pass over the audit. A request with no such event is air."""
    found: dict[str, tuple[str, ...]] = {}
    for event in events:
        if event.event is AuditEventType.MANUAL_REVIEW_ESCALATED and (
            event.detail.get("reason") == _SEA_REASON
        ):
            found[event.request_id] = tuple(str(m) for m in event.detail.get("markers", ()))
    return found


def shipment_profile(
    request: LiveRequest, sea_markers: Mapping[str, tuple[str, ...]]
) -> ShipmentProfile:
    """Direction, mode and load for one request, from reviewed data only."""
    return profile_of(
        origin=request.record.origin,
        destination=request.record.destination,
        sea_markers=sea_markers.get(request.request_id, ()),
        code_of=_airport_code,
    )


_DIRECTIONS = ("import", "export", "domestic", "undetermined")
_LOADS = ("lcl", "fcl", "undetermined")


def empty_desk_counts() -> Json:
    return {
        "received": 0,
        "pending": 0,
        "quoted": 0,
        "closed": 0,
        "direction": dict.fromkeys(_DIRECTIONS, 0),
        "mode": {"sea": 0, "air": 0},
        "load": dict.fromkeys(_LOADS, 0),
        # How every enquiry ended, all-time, so the page's filter chips carry
        # a count before any search is run. Labels travel with the keys so the
        # page never has its own copy of the owner's words.
        "outcome": dict.fromkeys(OUTCOME_LABELS, 0),
        "outcome_labels": dict(OUTCOME_LABELS),
        # Enquiries per person who handled them, by the name they signed with.
        "handler": {},
    }


#: Engine statuses that are never a counted enquiry: excluded correspondence
#: and a follow-up linked to its canonical enquiry (automatic duplicates).
_ENGINE_NOT_COUNTED = frozenset({"EXCLUDED", "LINKED"})
#: Engine statuses that mean a quotation was delivered. ACCEPTED is the
#: commercial outcome after delivery and stays distinct (its own outcome).
_ENGINE_QUOTED = frozenset({"QUOTED", "AWAITING_CUSTOMER", "ACCEPTED"})
_ENGINE_OUTCOME = {
    "QUOTED": "quotation_sent",
    "AWAITING_CUSTOMER": "quotation_sent",
    "ACCEPTED": "accepted",
    "DECLINED": "client_declined",
    "EXCLUDED": "non_quotation",
    "LINKED": "followup",
}


def _engine_status(request: LiveRequest) -> tuple[str, str] | None:
    row = getattr(request, "conversation", None)
    return None if row is None else (row.status.value, row.owner)


def counts_as_enquiry(request: LiveRequest) -> bool:
    engine = _engine_status(request)
    if engine is not None:
        # Evidence-validated classification (engine on only). A restored
        # request counts again; a legacy review is superseded by its decision.
        return engine[0] not in _ENGINE_NOT_COUNTED and not is_reopen_successor(request.request_id)
    if is_reopen_successor(request.request_id):
        # A reopened conversation is the same business as its original, which
        # already counts (M2-A, G5). Listed for a person, never counted twice.
        return False
    review = request.reconciliation
    if review is not None and review.kind in {"non_quotation", "followup"}:
        return False
    # A person confirmed a held message is a genuine enquiry: it counts, whatever its state.
    if getattr(request, "intent_confirmation", None) is not None:
        return True
    if review is None and any(
        "Quotation intent or original conversation requires review" in n
        for n in getattr(request, "manual_review_notes", ())
    ):
        return False
    return request.looks_like_an_enquiry or request.state is RequestState.RESOLVED


_INTENT_REVIEW = "Quotation intent or original conversation requires review"
_COUNTING_EXCLUSIONS = frozenset({"non_quotation", "followup"})


class DeskChains(NamedTuple):
    """Counting facts for one mailbox's requests, computed once per render.

    ``counted``: the ids the desk totals count. ``reopened``: originals a
    person marked unresolved (their chain is counted at its latest
    person-reopened link instead). ``markable``: settled requests a person may
    mark unresolved now."""

    counted: frozenset[str]
    reopened: frozenset[str]
    markable: frozenset[str]


def desk_chains(requests: Iterable[LiveRequest]) -> DeskChains:
    """The one counting rule, chains included. Pure; reads no store.

    A request counts by :func:`counts_as_enquiry`, except inside a chain a
    person reopened from the desk ("Mark as unresolved"): that enquiry is
    counted once, at its latest person-reopened successor, and its original
    (and earlier links) are not counted again. The original is kept, unaltered,
    and still listed in Completed. A successor the customer's reply opened stays
    uncounted, listed under "Needs confirmation" (M2-A).

    A settled request may be marked unresolved when it is the latest link of its
    chain, in a reopenable state, and no link of its chain is still open."""
    rows = list(requests)
    person: dict[str, tuple[int, str]] = {}
    latest: dict[str, tuple[int, str]] = {}
    open_roots: set[str] = set()
    for r in rows:
        root = root_of(r.request_id)
        parsed = parse_successor(r.request_id)
        n = parsed[1] if parsed else 0
        if root not in latest or n > latest[root][0]:
            latest[root] = (n, r.request_id)
        if not (r.is_settled or r.history):
            open_roots.add(root)
        # A reopen a review later excluded (not a quotation, a follow-up) no
        # longer carries the chain: an earlier one, or the original, counts
        # again, so a review can never make the enquiry vanish from Received.
        excluded = r.reconciliation is not None and r.reconciliation.kind in _COUNTING_EXCLUSIONS
        if (
            parsed
            and not excluded
            and is_marked_unresolved(r.manual_review_notes)
            and (root not in person or n > person[root][0])
        ):
            person[root] = (n, r.request_id)
    carriers = {rid for _, rid in person.values()}
    counted: set[str] = set()
    markable: set[str] = set()
    for r in rows:
        rid = r.request_id
        root = root_of(rid)
        if rid in carriers or (root not in person and counts_as_enquiry(r)):
            counted.add(rid)
        if (
            latest[root][1] == rid
            and root not in open_roots
            and r.state in REOPENABLE_STATES
            and not is_shipment_status(r.subject)
        ):
            markable.add(rid)
    return DeskChains(frozenset(counted), frozenset(person), frozenset(markable))


def uncertain_correspondence(request: LiveRequest, counted: bool | None = None) -> bool:
    """Listed for a person but not counted.

    Exactly the rows the Pending list showed that the totals do not count:
    correspondence whose quotation intent or original conversation a person
    must confirm (an attachment-only message, a reply whose original is
    missing, a reopened conversation), and anything that reads as an enquiry
    but was reviewed as not one while still open. Shown in its own group, so
    nothing that used to be listed is hidden and none of it inflates the
    totals. Defined as the complement so the two groups can never overlap or
    leave a gap."""
    if counted is None:
        counted = counts_as_enquiry(request)
    return not counted and (
        request.looks_like_an_enquiry
        or any(_INTENT_REVIEW in n for n in request.manual_review_notes)
    )


def counted_representatives(
    owners: Iterable[tuple[str | None, LiveSession | HistoricalMailbox]],
    chains: Mapping[str, DeskChains] | Mapping[str | None, DeskChains] | None = None,
) -> dict[str, tuple[str | None, str]]:
    """The one request each counted enquiry is counted as, by base id.

    The same client email delivered to several mailboxes is one enquiry. Its
    representative is the first *counted* copy in owner order, so a copy that is
    not itself an enquiry (an intent hold, an unrelated message) can never take
    the place of a genuine one. The desk totals and the Pending list count use
    this one map, so the Pending tile and the Pending list cannot disagree. The
    archive and the per-mailbox totals keep every mailbox's copy, by design.

    Keyed by the chain's root, so a reopened enquiry is still one enquiry
    across mailboxes; a copy a person reopened wins over an untouched copy, so
    marking it unresolved moves the desk's one count to Pending."""
    chosen: dict[str, tuple[str | None, str]] = {}
    for account, sess in owners:
        known = chains.get(account) if chains is not None else None  # type: ignore[arg-type]
        chain = known or desk_chains(sess.requests.values())
        for request in sess.requests.values():
            rid = request.request_id
            if not _on_desk(sess, request) or rid not in chain.counted:
                continue
            key = desk_key(rid)
            if key not in chosen or (
                is_reopen_successor(rid) and not is_reopen_successor(chosen[key][1])
            ):
                chosen[key] = (account, rid)
    return chosen


def desk_key(request_id: str) -> str:
    """One enquiry's identity across mailboxes and reopenings."""
    return base_request_id(root_of(request_id))


def _on_desk(sess: LiveSession | HistoricalMailbox, request: LiveRequest) -> bool:
    if is_shipment_status(request.subject):
        return False
    return sess.operations_mode or sess.in_demonstration(request.request_id)


def add_to_desk_counts(
    counts: Json,
    request: LiveRequest,
    sea_markers: Mapping[str, tuple[str, ...]],
    handled: Mapping[str, str] | None = None,
    *,
    counted: bool | None = None,
) -> None:
    """Count one request into the desk totals. Only enquiries count, so the three
    stages and every bifurcation add up to ``received``. Load is counted for sea
    only. Called for every request the desk holds, not just those still listed,
    so a settled request does not drop out of "quoted" when it leaves History.
    ``counted`` is the caller's :func:`desk_chains` answer; omitted, the
    request's own rule applies."""
    if not (counts_as_enquiry(request) if counted is None else counted):
        return
    profile = shipment_profile(request, sea_markers)
    counts["received"] += 1  # type: ignore[operator]
    counts[bucket_of(request)] += 1  # type: ignore[operator]  # pending | quoted | closed
    counts["outcome"][outcome_of(request)[0]] += 1  # type: ignore[index]
    counts["direction"][profile.direction or "undetermined"] += 1  # type: ignore[index]
    counts["mode"][profile.mode] += 1  # type: ignore[index]
    if profile.mode == "sea":
        counts["load"][profile.load or "undetermined"] += 1  # type: ignore[index]
    handler = handled.get(request.request_id) if handled else None
    if handler:
        by_handler = counts["handler"]
        by_handler[handler] = by_handler.get(handler, 0) + 1  # type: ignore[attr-defined, index]


def stage_of(request: LiveRequest) -> str:
    """Pending or completed: the one rule the Pending band, the tiles, the
    filter bar and the archive share. A request is pending exactly while it
    is on the Pending band — not settled, not restored already terminal — so
    a request in manual review is pending (a person owes it a decision) and
    the same request never shows in both bands."""
    engine = _engine_status(request)
    if engine is not None:
        from translog_quote.domain.conversation.business_view import tile_of
        from translog_quote.domain.conversation.status import BusinessStatus

        # Ours to act on is Pending (R-VIS-3); everything else, a delivered
        # quotation awaiting the customer included, is Completed, as the desk
        # already files a sent quotation.
        tile = tile_of(BusinessStatus(engine[0]), engine[1])  # type: ignore[arg-type]
        return "pending" if tile == "needs_action" else "completed"
    return "completed" if request.is_settled or request.history else "pending"


def bucket_of(request: LiveRequest) -> str:
    """The desk-totals bucket a request falls in: ``pending``, ``quoted`` or
    ``closed``. The ONE rule the tiles count by (``add_to_desk_counts``) and the
    tile filter matches on, so a tile's number and the list it opens can never
    disagree. Pending takes precedence: a request still on the Pending band is
    pending even if its state is otherwise a quoted one."""
    if stage_of(request) == "pending":
        return "pending"
    engine = _engine_status(request)
    if engine is not None and engine[0] in _ENGINE_QUOTED:
        return "quoted"
    if engine is not None and engine[0] == "CLOSED_WITHOUT_QUOTATION":
        return "closed"
    if request.reconciliation is not None and (
        request.reconciliation.kind == "manual_quotation" or request.reconciliation.manually_quoted
    ):
        return "quoted"
    return "quoted" if request.state in _QUOTED else "closed"


def base_request_id(request_id: str) -> str:
    """A request's account-independent identity: the part after the ``account:``
    prefix a multi-account session adds (``account-b:R-GMAIL-1a2b`` → ``R-GMAIL-1a2b``).

    The same client email sent to several Translog mailboxes yields one request
    per slot, each prefixed with its own account but all sharing this base id
    (it is derived from the email's Message-ID). It lets the all-accounts desk
    totals count that one enquiry once, even though every slot keeps its own
    card. An id with no prefix is returned unchanged."""
    return request_id.split(":", 1)[-1]


#: The desk's operators read dates in IST, so a calendar day asked of the
#: archive ("since 1 August") is an IST day. Display conversion is the page's
#: (live.js); this is the one server-side place a day boundary is drawn.
DESK_TIMEZONE = ZoneInfo("Asia/Kolkata")

#: How a request ended, in the order the owner reads the past: the groups the
#: archive is segregated into. A request still in play is the last group, so
#: a search by reference finds it here as well as on the Active list.
OUTCOMES: tuple[tuple[str, str, frozenset[RequestState]], ...] = (
    ("quotation_sent", "Quotation sent", frozenset({RequestState.QUOTATION_SENT})),
    ("accepted", "Accepted by the client", frozenset({RequestState.ACCEPTED})),
    ("client_declined", "Declined by the client", frozenset({RequestState.DECLINED})),
    (
        "manual_review",
        "Sent for manual review",
        frozenset({RequestState.MANUAL_REVIEW, RequestState.RESOLVED}),
    ),
    ("declined", "Declined on the desk, not sent", frozenset({RequestState.MAKER_REJECTED})),
    (
        "no_rates",
        "No rates found",
        frozenset({RequestState.CLOSED_NO_RATES, RequestState.NO_ELIGIBLE_RATE}),
    ),
    ("failed", "Failed", frozenset({RequestState.FAILED})),
)
_IN_PROGRESS = ("in_progress", "Still in progress")
OUTCOME_LABELS: dict[str, str] = {key: label for key, label, _ in OUTCOMES} | {
    _IN_PROGRESS[0]: _IN_PROGRESS[1]
}
OUTCOME_LABELS.update(
    {
        "non_quotation": "Non-quotation correspondence",
        "followup": "Associated follow-up",
        "manual_quotation": "Quotation sent by employee",
        "completed": "Completed by employee",
    }
)
#: What the archive can be asked for: a stage (the page's Completed panel asks
#: for "completed", so it never repeats the Pending band), one outcome, and
#: one value of each bifurcation — or all of any of them.
ARCHIVE_STAGES: frozenset[str] = frozenset({"all", "pending", "completed"})
#: The desk-totals buckets the archive can be filtered by — the taxonomy the
#: totals tiles count in (``bucket_of``), distinct from ``ARCHIVE_STAGES``.
ARCHIVE_BUCKETS: frozenset[str] = frozenset({"all", "pending", "quoted", "closed"})
ARCHIVE_OUTCOMES: frozenset[str] = frozenset(OUTCOME_LABELS) | {"all"}
ARCHIVE_DIRECTIONS: frozenset[str] = frozenset(_DIRECTIONS) | {"all"}
ARCHIVE_MODES: frozenset[str] = frozenset({"all", "sea", "air"})
ARCHIVE_LOADS: frozenset[str] = frozenset(_LOADS) | {"all"}

ARCHIVE_PAGE = 25


def outcome_of(request: LiveRequest) -> tuple[str, str]:
    engine = _engine_status(request)
    if engine is not None and engine[0] in _ENGINE_OUTCOME:
        key = _ENGINE_OUTCOME[engine[0]]
        return key, OUTCOME_LABELS[key]
    if request.reconciliation is not None:
        kind = request.reconciliation.kind
        return kind, OUTCOME_LABELS[kind]
    for key, label, states in OUTCOMES:
        if request.state in states:
            return key, label
    return _IN_PROGRESS


ARCHIVE_PAGE_MAX = 100
ARCHIVE_TEXT_MAX = 200


@dataclass(frozen=True)
class ArchiveQuery:
    """One archive search: plain substrings and day bounds, never a pattern."""

    text: str = ""
    since: datetime | None = None
    until: datetime | None = None
    stage: str = "all"
    bucket: str = "all"
    outcome: str = "all"
    direction: str = "all"
    mode: str = "all"
    load: str = "all"
    handler: str = ""
    offset: int = 0
    limit: int = ARCHIVE_PAGE
    account: str = ""

    def _wants(
        self,
        stage: str,
        bucket: str,
        outcome: str,
        profile: ShipmentProfile,
        handled_by: str | None,
    ) -> bool:
        if self.stage != "all" and stage != self.stage:
            return False
        if self.bucket != "all" and bucket != self.bucket:
            return False
        if self.handler and (handled_by or "").casefold() != self.handler.casefold():
            return False
        if self.outcome != "all" and outcome != self.outcome:
            return False
        if self.direction != "all" and (profile.direction or "undetermined") != self.direction:
            return False
        if self.mode != "all" and profile.mode != self.mode:
            return False
        # Load is a sea question: an air request matches no load, "not stated"
        # included, exactly as the desk totals count it.
        return self.load == "all" or (
            profile.mode == "sea" and (profile.load or "undetermined") == self.load
        )


def _haystack(request: LiveRequest, account: str | None, handled_by: str | None) -> str:
    parts = (
        request.request_id,
        request.subject,
        request.client_address,
        _headline(request),
        request.record.origin,
        request.record.destination,
        status_json(request)["label"],
        account,
        handled_by,
    )
    return " ".join(str(part) for part in parts if part).casefold()


def archive(
    session: LiveSession | HistoricalMailbox | MultiAccountSession | HistoricalView,
    query: ArchiveQuery,
    *,
    show_handler: bool = True,
    account_filter: str | None = None,
) -> Json:
    """Every enquiry the desk holds, however old, filtered and paged.

    Reads the same requests the snapshot reads: in operations mode that is the
    whole durable store, which nothing ever deletes; a demonstration shows only
    what it follows. The audit is read once per mailbox for the first-seen
    dates. A request with no recorded date is listed under "all time" and found
    by text, but is never placed inside a date range it may not belong to.
    Filtering and ordering use cheap fields; a full row is built for the page
    slice only. Read-only.
    """
    from translog_quote.interface.web.multi_account_session import MultiAccountSession

    mark_pipeline_accepted(session)
    owners: list[tuple[str | None, LiveSession | HistoricalMailbox]]
    if isinstance(session, (MultiAccountSession, HistoricalView)):
        owners = [
            (acc_id, sess)
            for acc_id, sess in session.sessions.items()
            if account_filter is None or acc_id == account_filter
        ]
    else:
        owners = [(None, session)]
    sync_conversation(session)
    text = query.text.casefold().strip()
    first_seen_of = {account: first_seen_by_request(sess.audit.events) for account, sess in owners}
    markers = {account: sea_markers_by_request(sess.audit.events) for account, sess in owners}
    handled_of = {account: handled_by_request(sess.audit.events) for account, sess in owners}
    found: list[
        tuple[datetime | None, str | None, LiveSession | HistoricalMailbox, LiveRequest]
    ] = []
    per_outcome = dict.fromkeys(OUTCOME_LABELS, 0)
    chains_of = {account: desk_chains(sess.requests.values()) for account, sess in owners}
    for account, sess in owners:
        if query.account and account != query.account:
            continue
        first_seen = first_seen_of[account]
        chain = chains_of[account]
        for request in sess.requests.values():
            if is_shipment_status(request.subject):
                continue
            if not sess.operations_mode and not sess.in_demonstration(request.request_id):
                continue
            if (
                request.request_id not in chain.counted
                and not is_reopen_successor(request.request_id)
                # An original a person reopened keeps its quotation evidence
                # findable in Completed, though its chain counts elsewhere.
                and root_of(request.request_id) not in chain.reopened
                and query.outcome not in {"non_quotation", "followup"}
                and text != request.request_id.casefold()
            ):
                continue
            outcome = outcome_of(request)[0]
            profile = shipment_profile(request, markers[account])
            handled_by = handled_of[account].get(request.request_id)
            if not query._wants(
                stage_of(request), bucket_of(request), outcome, profile, handled_by
            ):
                continue
            seen = _first_seen(sess, request, first_seen)
            if query.since is not None and (seen is None or seen < query.since):
                continue
            if query.until is not None and (seen is None or seen >= query.until):
                continue
            if text and text not in _haystack(request, account, handled_by):
                continue
            sort_at = (_settled_at(request) or seen) if query.stage == "completed" else seen
            found.append((sort_at, account, sess, request))
            per_outcome[outcome] += 1
    found.sort(key=lambda item: item[0] or _OLDEST_ACTIVITY, reverse=True)
    page = found[query.offset : query.offset + query.limit]
    rows: list[Json] = []
    for _, account, sess, request in page:
        row = request_summary(
            sess,
            request,
            markers[account],
            first_seen_of[account],
            handled_of[account],
            show_handler=show_handler,
            chains=chains_of[account],
        )
        if account is not None:
            row["account"] = account
        # Opening a settled row needs the archived flag: past its History
        # window the ordinary snapshot has no card for it.
        row["archived"] = request.is_settled or request.history
        if row["archived"]:
            row["final_reply_text"] = request.final_reply_text
        rows.append(row)
    return {
        "total": len(found),
        "offset": query.offset,
        "limit": query.limit,
        "query": {
            "text": query.text,
            "since": query.since.isoformat() if query.since else None,
            "until": query.until.isoformat() if query.until else None,
            "stage": query.stage,
            "outcome": query.outcome,
            "direction": query.direction,
            "mode": query.mode,
            "load": query.load,
            "handler": query.handler,
        },
        # How the matching requests ended, every group and its count over the
        # whole match (not only this page), in the order the desk shows them.
        "groups": [
            {"key": key, "label": label, "total": per_outcome[key]}
            for key, label in OUTCOME_LABELS.items()
        ],
        "items": rows,
    }


def handlers_report(
    session: LiveSession | HistoricalMailbox | MultiAccountSession | HistoricalView,
) -> Json:
    """All requests with their handled_by info, for the admin console.

    Returns every enquiry across all accounts, with the person who last acted
    on it. Used by /api/admin/handlers — not part of the per-user snapshot.
    """
    from translog_quote.interface.web.multi_account_session import MultiAccountSession

    mark_pipeline_accepted(session)
    owners: list[tuple[str | None, LiveSession | HistoricalMailbox]]
    if isinstance(session, (MultiAccountSession, HistoricalView)):
        owners = list(session.sessions.items())
    else:
        owners = [(None, session)]
    rows = []
    for account_id, sess in owners:
        handled = handled_by_request(sess.audit.events)
        for request in sess.requests.values():
            if not request.looks_like_an_enquiry and request.state is not RequestState.RESOLVED:
                continue
            rows.append(
                {
                    "request_id": request.request_id,
                    "account": account_id,
                    "subject": request.subject,
                    "client": request.client_address,
                    "status": status_json(request)["label"],
                    "handled_by": handled.get(request.request_id),
                }
            )
    rows.sort(key=lambda r: str(r.get("request_id") or ""))
    return {"requests": rows}


def admin_mailboxes_summary(
    session: LiveSession | HistoricalMailbox | MultiAccountSession | HistoricalView,
) -> Json:
    """Count the archive's enquiries by owning mailbox and desk stage."""
    from translog_quote.interface.web.multi_account_session import MultiAccountSession

    mark_pipeline_accepted(session)
    owners: list[tuple[str | None, LiveSession | HistoricalMailbox]]
    if isinstance(session, (MultiAccountSession, HistoricalView)):
        owners = sorted(session.sessions.items())
    else:
        owners = [(None, session)]
    mailboxes: list[Json] = []
    total_completed = 0
    total_pending = 0
    for account_id, sess in owners:
        completed = 0
        pending = 0
        chain = desk_chains(sess.requests.values())
        for request in sess.requests.values():
            if is_shipment_status(request.subject):
                continue
            if not sess.operations_mode and not sess.in_demonstration(request.request_id):
                continue
            if request.request_id not in chain.counted:
                continue
            if stage_of(request) == "completed":
                completed += 1
            else:
                pending += 1
        mailboxes.append(
            {
                "account": account_id,
                "mailbox": sess.mailbox_address or account_id,
                "completed": completed,
                "pending": pending,
            }
        )
        total_completed += completed
        total_pending += pending
    return {
        "mailboxes": mailboxes,
        "totals": {"completed": total_completed, "pending": total_pending},
    }


def _paused_notice(session: LiveSession | HistoricalMailbox, request: LiveRequest) -> str | None:
    """While automation is paused, say so on a request whose next step is the
    desk's own — a search still to queue, or a queued search whose result is
    not applied until the resume. A request waiting on a person (a draft, a
    goods type, a decision, a manual review) carries no note: those actions
    are unaffected. ``None`` while automation runs."""
    if session.automation_status.allows_automation:
        return None
    waits_on_the_desk = (
        request.state is RequestState.VALIDATED
        and request.rates is None
        and request.rate_failure is None
        and not request.awaiting_goods_type
    )
    if not waits_on_the_desk:
        return None
    if request.rate_search_pending:
        return (
            "Automation is paused — this rate search stays queued and its result is "
            "applied only when an operator resumes automation."
        )
    return (
        "Automation is paused — the rate search for this request is queued only when "
        "an operator resumes automation."
    )


def automation_json(status: AutomationStatus) -> Json:
    """The desk-wide pause as the page shows it: the state, and who paused it,
    when and why. ``problem`` names why the state is unknown (a class name)."""
    pause = status.pause
    return {
        "state": status.state,
        "by": pause.by if pause else None,
        "at": pause.at.isoformat() if pause else None,
        "reason": pause.reason if pause else None,
        "problem": status.problem,
    }


def _ambiguous_messages(session: object, request: LiveRequest) -> list[Json]:
    """Messages whose headers place them in this request *and* another, waiting for
    a person. Content-free (a short reference, a time, the candidate ids). They are
    shown beside the request in manual review and are never counted as requests."""
    lookup = getattr(session, "ambiguous_for", None)
    if not callable(lookup):
        return []
    return [dict(item) for item in lookup(request.request_id)]


def _worker_notice(session: LiveSession | HistoricalMailbox, request: LiveRequest) -> str | None:
    """A note for a *pending* browser search when the worker is not running.

    Only for a request whose search is queued (`rate_search_pending`), and only
    for the states that warrant a claim: `offline` (no worker draining the
    queue) and `needs_login` (a worker stopped, awaiting operator sign-in).
    `online` needs no note and `unknown` must never claim 'offline', so both add
    nothing. The liveness is the value cached on the last poll — no Redis here."""
    from translog_quote.interface.jobs import WORKER_NEEDS_LOGIN, WORKER_OFFLINE

    if not request.rate_search_pending:
        return None
    if session.worker_status == WORKER_OFFLINE:
        return "Rate-search worker offline — searches are queued, not running."
    if session.worker_status == WORKER_NEEDS_LOGIN:
        return (
            "Rate-search worker needs sign-in — searches are queued until an "
            "operator re-authenticates."
        )
    return None


def _sent_clarification_text(
    session: LiveSession | HistoricalMailbox, request: LiveRequest
) -> str | None:
    """The clarification as the approver rewrote it before sending, or ``None``
    when the composed draft went out as drafted.

    Read from the audit, which is durable and the only place the rewrite is
    kept in full, and only when the rewrite belongs to the draft now on the
    card: a draft composed after the last rewrite (a later round, a restart's
    re-derivation) is a different message, so the rewrite is not shown over it.
    """
    edited = drafted = None
    for event in session.audit.events:
        if event.request_id != request.request_id:
            continue
        if event.event is AuditEventType.CLARIFICATION_EDITED:
            edited = event
        elif event.event is AuditEventType.CLARIFICATION_DRAFTED:
            drafted = event
    if edited is None or (drafted is not None and drafted.at > edited.at):
        return None
    body = edited.detail.get("body") if isinstance(edited.detail, dict) else None
    return body if isinstance(body, str) and body else None


def _goods_type_hold(session: LiveSession | HistoricalMailbox, request: LiveRequest) -> Json | None:
    """When a request is held for an operator Goods Type pick: the client's own
    cargo facts to judge by (commodity, cargo type, chemical status) and the
    catalog to pick from — or a note that the catalog is not configured."""
    if not request.awaiting_goods_type:
        return None
    options = session.goods_type_hold_options()
    return {
        "commodity": request.record.commodity,
        "cargo_type": request.record.cargo_type,
        "is_chemical": request.record.is_chemical,
        "msds": _msds_note(request.record.msds_attached),
        # The client's own words declaring dangerous goods, if any. General Cargo
        # is refused for such cargo unless the operator confirms it explicitly.
        "dangerous_goods": list(
            dangerous_goods_declared(request.record.commodity, request.record.cargo_type)
        ),
        "general_cargo_label": session.general_cargo_label,
        # A concise, reliable reason the shipment is held — a specific one from the
        # holding rule when available, a catalog-limitation note when nothing
        # suitable is configured, else null (the card shows its generic message).
        # Never a guess about the commodity.
        "reason": session.goods_type_hold_reason(request),
        # The labels the operator may pick — non-empty ONLY when there is a
        # genuine choice (several approved options). Empty means "no approved
        # suitable Goods Type configured": the desk shows a review status, never
        # a one-item picker that would only confirm General Cargo.
        "catalog": options,
        "has_options": bool(options),
    }


def _msds_note(msds_attached: bool | None) -> str | None:
    """The MSDS status in words for the operator judging a Goods Type hold.

    ``False`` means the client said no MSDS came with the enquiry (whether the
    model said so as ``STATED False`` or as a ``DENIED`` fix 1 carried to
    ``False``). That covers both "there is none" and "available on request", so
    it reads "not attached", never "not available" — the operator sees there is
    no MSDS on file, not a claim the client never made."""
    if msds_attached is True:
        return "attached"
    if msds_attached is False:
        return "not attached (client stated)"
    return None


def first_seen_by_request(events: Iterable[AuditEvent]) -> dict[str, datetime]:
    """request_id -> its earliest audit event, in one pass over the trail."""
    seen: dict[str, datetime] = {}
    for event in events:
        earliest = seen.get(event.request_id)
        if earliest is None or event.at < earliest:
            seen[event.request_id] = event.at
    return seen


def accepted_by_request(events: Iterable[AuditEvent]) -> frozenset[str]:
    """Requests the pipeline took as enquiries: stated shipment content was
    merged into their record. Unreadable mail and attachment-only holds never
    reach that step, so they are not in this set. One pass over the trail."""
    return frozenset(e.request_id for e in events if e.event is AuditEventType.RECORD_MERGED)


def mark_pipeline_accepted(session: Any) -> None:
    """Give each request its ``pipeline_accepted`` fact from its own mailbox's
    audit, so the totals, the Pending list and the archive share one rule."""
    owners = getattr(session, "sessions", None)
    for owner in owners.values() if isinstance(owners, dict) else [session]:
        accepted = accepted_by_request(owner.audit.events)
        for request in owner.requests.values():
            request.pipeline_accepted = request.request_id in accepted


def handled_by_request(events: Iterable[AuditEvent]) -> dict[str, str]:
    """request_id -> the person named in its latest operator action, in one
    pass. The desk records a ``by`` on every action a named person takes (a
    decision, a draft approved or closed, a goods type, a manual email, a
    resolution) and on nothing automatic, so the last ``by`` is who handled
    it. ``None`` for a request nobody has touched."""
    handled: dict[str, str] = {}
    for event in events:
        by = event.detail.get("by")
        if isinstance(by, str) and by.strip():
            handled[event.request_id] = by.strip()
    return handled


def _handled_by(
    session: LiveSession | HistoricalMailbox,
    request: LiveRequest,
    handled: Mapping[str, str] | None = None,
) -> str | None:
    if handled is None:
        handled = handled_by_request(
            event for event in session.audit.events if event.request_id == request.request_id
        )
    return handled.get(request.request_id)


def _first_seen(
    session: LiveSession | HistoricalMailbox,
    request: LiveRequest,
    first_seen: Mapping[str, datetime] | None = None,
) -> datetime | None:
    """The earliest time this request is known to have been seen: the live
    enquiry's receipt time, or — for a request restored from the store, which
    carries no enquiry email — the earliest persisted audit event for it.
    ``None`` when neither exists; a date is never guessed.

    A reopened successor was received when its original was: reopening (by a
    customer reply or by a person) does not move an enquiry to a new day in
    the received-date filters."""
    root = root_of(request.request_id)
    if root != request.request_id and (original := session.requests.get(root)) is not None:
        return _first_seen(session, original, first_seen)
    if request.enquiry is not None:
        return request.enquiry.received_at
    if first_seen is None:
        first_seen = first_seen_by_request(
            event for event in session.audit.events if event.request_id == request.request_id
        )
    return first_seen.get(request.request_id)


def _first_seen_at(
    session: LiveSession | HistoricalMailbox,
    request: LiveRequest,
    first_seen: Mapping[str, datetime] | None = None,
) -> str | None:
    seen = _first_seen(session, request, first_seen)
    return seen.isoformat() if seen is not None else None


def _chain_flags(
    session: LiveSession | HistoricalMailbox, request: LiveRequest, chains: DeskChains | None
) -> Json:
    """The row's counting flags from the one rule (:func:`desk_chains`)."""
    chain = chains or desk_chains(session.requests.values())
    counted = request.request_id in chain.counted
    # A read-only historical mailbox shows the button nowhere: nothing there
    # may be changed.
    writable = not isinstance(session, HistoricalMailbox)
    return {
        "counted": counted,
        "uncertain": uncertain_correspondence(request, counted),
        "can_mark_unresolved": writable and request.request_id in chain.markable,
        "reopened_by_person": is_reopen_successor(request.request_id)
        and is_marked_unresolved(request.manual_review_notes),
    }


def request_summary(
    session: LiveSession | HistoricalMailbox,
    request: LiveRequest,
    sea_markers: Mapping[str, tuple[str, ...]] | None = None,
    first_seen: Mapping[str, datetime] | None = None,
    handled: Mapping[str, str] | None = None,
    *,
    show_handler: bool = True,
    chains: DeskChains | None = None,
) -> Json:
    """One dashboard row.

    Carries enough to be useful before extraction has filled anything in: the
    subject and the received time come from the email itself, so a request that
    is still being processed reads as a real enquiry rather than as an empty
    row of dashes.

    Every row is a request of the current demonstration — the snapshot passes
    nothing else — so there is no longer a flag saying which ones are.
    """
    received = request.enquiry.received_at if request.enquiry else None
    fields = request.shipment_field_count
    if sea_markers is None:
        sea_markers = sea_markers_by_request(session.audit.events)
    return {
        "request_id": request.request_id,
        "read_only": isinstance(session, HistoricalMailbox),
        "data_source": "historical" if isinstance(session, HistoricalMailbox) else "live",
        # Import/Export, Sea/Air, LCL/FCL — decided from reviewed data only;
        # None means not determined, never a guess (domain/shipment_profile.py).
        "profile": shipment_profile(request, sea_markers).as_json(),
        "is_new": request.state in _UNTOUCHED,
        "headline": _headline(request),
        # What the pipeline's own extraction found, reported so the operator
        # can see *why* a message is grouped where it is rather than trusting
        # the grouping. Nothing is hidden — an unrecognised message is still
        # listed, still openable, and still explains itself.
        "is_enquiry": request.looks_like_an_enquiry,
        "reopened_from": (parse_successor(request.request_id) or (None,))[0],
        "intent_review_required": any(
            "Quotation intent or original conversation requires review" in n
            for n in request.manual_review_notes
        ),
        # The desk's two eligibility predicates, so the page never re-derives
        # them: `counted` rows are what the totals count (per mailbox), and
        # `uncertain` rows are listed in their own group, never counted.
        **_chain_flags(session, request, chains),
        "intent_confirmation": request.intent_confirmation.model_dump(mode="json")
        if request.intent_confirmation
        else None,
        "reconciliation": request.reconciliation.model_dump(
            mode="json", exclude={"employee_response"}
        )
        if request.reconciliation
        else None,
        "shipment_fields": fields,
        "not_enquiry_reason": None
        if fields
        else (
            "No shipment details found. Extraction returned no origin, "
            "destination, weight, commodity or dimensions, so this message did "
            "not state a shipment."
        ),
        "subject": request.subject or None,
        "client_address": request.client_address,
        "origin": request.record.origin,
        "destination": request.record.destination,
        "lane": " → ".join(
            part for part in (request.record.origin, request.record.destination) if part
        )
        or None,
        "weight": render_value("weight_kg", request.record.weight_kg),
        "received_at": received.isoformat() if received else None,
        # When the desk first saw this request. Unlike ``received_at`` (the live
        # enquiry email, absent on a request restored from the store) this falls
        # back to the earliest audit event, so a restored request still has an
        # age the operations healthcheck can measure staleness against.
        "first_seen_at": _first_seen_at(session, request, first_seen),
        # When it was completed (UTC), or null while it is pending or when no
        # completion time was recorded. Never inferred from another field.
        "completed_at": (done.isoformat() if (done := _settled_at(request)) else None),
        "status": status_json(request),
        "has_final_reply": request.is_settled and request.final_reply_text is not None,
        "stage": stage_of(request),
        # The desk-totals bucket (pending/quoted/closed) this request counts in,
        # so a click on a totals tile filters the list by exactly what the tile
        # counted. See ``bucket_of``.
        "bucket": bucket_of(request),
        "outcome": dict(zip(("key", "label"), outcome_of(request), strict=True)),
        "handled_by": _handled_by(session, request, handled) if show_handler else None,
        "awaiting_clarification": request.awaiting_clarification_approval,
        # Why this request has no rates, when it has none. Reported rather
        # than hidden: a request stuck before pricing looks idle otherwise.
        "rate_failure": request.rate_failure,
        # A queued WebCargo search is in flight (browser mode): the panel shows
        # "Searching…" rather than an empty rate section that reads as a stall.
        "rate_search_pending": request.rate_search_pending,
        # When that search is queued but no worker is draining it, say so instead
        # of leaving the request "pending" forever. None unless it applies.
        "worker_notice": _worker_notice(session, request),
        # Automation is paused and this request's next step was the desk's own.
        # None while automation runs, or when a person's action is what is next.
        "paused_notice": _paused_notice(session, request),
        # Held for an operator to pick a WebCargo Goods Type. None unless it applies.
        "goods_type_hold": _goods_type_hold(session, request),
        "manual_review_notes": list(request.manual_review_notes),
        "ambiguous_messages": _ambiguous_messages(session, request),
        # Weight/size combinations a person should check against the client's
        # email before quoting. Warnings only: they never block the request.
        "cargo_warnings": cargo_warnings(request),
        "waiting_replies": len(request.waiting_replies),
        "late_messages": len(request.late_messages),
        "awaiting_decision": request.awaiting_quotation_decision,
        "settled": request.is_settled,
    }


def cargo_warnings(request: LiveRequest) -> list[str]:
    """The plausibility warnings on this request's shipment, as the operator reads them."""
    return [issue.message for issue in request.validation.warnings]


def _manual_email(session: LiveSession | HistoricalMailbox, request: LiveRequest) -> Json | None:
    """The manual-email composer's context, present only while a case is in
    manual review: the customer address to reply to, a default reply subject, and
    how many manual emails have already gone (so the card can confirm sends). The
    recipient is the request's own client address — the operator views it, never
    edits it — so a manual reply cannot be misdirected."""
    if request.state is not RequestState.MANUAL_REVIEW:
        return None
    subject = (request.subject or "").strip()
    if not subject:
        default_subject = "Re: your enquiry"
    elif subject[:3].casefold() == "re:":
        default_subject = subject
    else:
        default_subject = f"Re: {subject}"
    sent = sum(
        1
        for event in session.audit.events
        if event.request_id == request.request_id
        and event.event is AuditEventType.MANUAL_EMAIL_SENT
    )
    return {
        "to": request.client_address or None,
        "default_subject": default_subject,
        "sent": sent,
    }


def request_detail(session: LiveSession | HistoricalMailbox, request: LiveRequest) -> Json:
    """One request, in full — the screen a presentation is driven from."""
    clarification = request.clarification
    revision = getattr(session, "reconciliation_revision", None)
    result: Json = {
        "review_revision": revision(request.request_id) if callable(revision) else None,
        "request_id": request.request_id,
        "headline": _headline(request),
        "subject": request.subject or None,
        "is_enquiry": request.looks_like_an_enquiry,
        "reopened_from": (parse_successor(request.request_id) or (None,))[0],
        "intent_review_required": any(
            "Quotation intent or original conversation requires review" in n
            for n in request.manual_review_notes
        ),
        # The desk's two eligibility predicates, so the page never re-derives
        # them: `counted` rows are what the totals count (per mailbox), and
        # `uncertain` rows are listed in their own group, never counted.
        **_chain_flags(session, request, None),
        "intent_confirmation": request.intent_confirmation.model_dump(mode="json")
        if request.intent_confirmation
        else None,
        "reconciliation": request.reconciliation.model_dump(
            mode="json", exclude={"employee_response"}
        )
        if request.reconciliation
        else None,
        "shipment_fields": request.shipment_field_count,
        "timeline": timeline_json(request, session.audit.events),
        "reply": email_json(request.reply) if request.reply else None,
        "client_address": request.client_address,
        "status": status_json(request),
        "enquiry": email_json(request.enquiry) if request.enquiry else None,
        "latest_email": email_json(request.latest_email) if request.latest_email else None,
        "reply_received": request.reply_received,
        "merged": [FIELD_TITLES.get(f, f) for f in request.merged_fields],
        "carried": [FIELD_TITLES.get(f, f) for f in request.carried_fields],
        "shipment": shipment_json(request),
        "rate_failure": request.rate_failure,
        "rate_search_pending": request.rate_search_pending,
        "worker_notice": _worker_notice(session, request),
        "paused_notice": _paused_notice(session, request),
        "goods_type_hold": _goods_type_hold(session, request),
        "manual_email": _manual_email(session, request),
        "manual_review_notes": list(request.manual_review_notes),
        "ambiguous_messages": _ambiguous_messages(session, request),
        "resolution": None
        if request.state is not RequestState.RESOLVED
        else {
            "by": request.resolved_by,
            "at": request.resolved_at.isoformat() if request.resolved_at else None,
            "note": request.resolution_note,
            # Which hand settled it: a clarification closed without sending, or a
            # manual review marked done. Read from the request's own audit, so the
            # card is titled for what actually happened.
            "kind": "clarification_closed"
            if any(
                event.request_id == request.request_id
                and event.event is AuditEventType.CLARIFICATION_CLOSED
                for event in session.audit.events
            )
            else "manual_review",
        },
        "validation": validation_json(request.validation),
        "cargo_warnings": cargo_warnings(request),
        "clarification": None
        if clarification is None
        else {
            "subject": clarification.subject,
            "body_text": clarification.body_text,
            "unresolved": [
                {
                    "field": item.field.value,
                    "title": FIELD_TITLES.get(item.field.value, item.field.value),
                    "question": item.question,
                }
                for item in clarification.unresolved
            ],
            "sent_by": request.clarification_sent_by,
            # The draft as the approver rewrote it before sending (after the
            # send only); null when the composed draft went out as shown.
            "sent_body": _sent_clarification_text(session, request),
            "edited_body_max_chars": EDITED_BODY_MAX_CHARS,
            "awaiting_approval": request.awaiting_clarification_approval,
            "delivery_uncertain": request.clarification_delivery_uncertain,
        },
        "clarification_sent_by": request.clarification_sent_by,
        # A reply is already here and cannot be processed until a person sends
        # the clarification it answers. Reported so the operator sees why a
        # request that looks idle is actually waiting on them, rather than on
        # the client.
        "waiting_replies": len(request.waiting_replies),
        # Client messages after the request stopped taking answers: not merged,
        # so the operator reads them (often a correction) before quoting.
        "late_messages": [email_json(m) for m in request.late_messages],
        "rates": rates_json(request.rates) if request.rates is not None else None,
        "approval": None
        if request.packet is None or request.rates is None
        else approval_json(
            request.packet,
            request.rates,
            approver=session.approver_address,
            options=request.rate_options,
            # Once a late preference arrives, show the one the card was built on;
            # the late one is reported separately as a notice.
            preference=request.preference_at_selection
            if request.late_preference is not None
            else request.rate_preference,
            recommended=request.recommended_option,
            late_preference=request.late_preference,
        ),
        "awaiting_decision": request.awaiting_quotation_decision,
        "decision": decision_json(request),
    }

    if isinstance(session, HistoricalMailbox):
        stored = session.stored
        result.update(
            read_only=True,
            data_source="historical",
            validation={"is_valid": None, "issues": [], "available": False},
            cargo_warnings=[],
            awaiting_decision=False,
            # No current validation was run; missing fields cannot be labelled
            # "not required" by the empty validation placeholder.
            shipment=[
                {**row, "status": "known" if row["value"] is not None else "unknown"}
                for row in shipment_json(request)
            ],
            historical={
                "notice": "Stored historical evidence. Gmail disconnected; actions disabled.",
                "missing": [
                    "Validation result and rate offers were not durably stored.",
                    "Email bodies and subject are available only in persisted draft snapshots.",
                    "Missing drafts are not regenerated.",
                ],
                "draft_present": request.request_id in stored.drafts,
                "draft_matches_request": (
                    stored.drafts[request.request_id].request
                    == session.persisted_requests[request.request_id]
                )
                if request.request_id in stored.drafts
                else None,
                "delivery_claim_present": request.request_id in stored.claims,
                "persisted_request": session.persisted_requests[request.request_id].model_dump(
                    mode="json"
                ),
            },
        )
    return result


#: A floor for a request that carries no live email (one restored from the store
#: on startup), so it sorts to the end of the newest-first active list rather than
#: breaking the comparison against tz-aware email timestamps.
_OLDEST_ACTIVITY = datetime.min.replace(tzinfo=UTC)


def _activity_at(request: LiveRequest) -> datetime:
    """When this request last did something — the key the active list sorts on.

    The most recent email the desk holds for it (a reply lifts it above an older,
    untouched enquiry), then its enquiry, and finally the floor for a restored
    request with no live email. This is display ordering only; it reads state,
    changes none."""
    for email in (request.latest_email, request.reply, request.enquiry):
        if email is not None:
            return email.received_at
    return _OLDEST_ACTIVITY


def _received_key(
    session: LiveSession | HistoricalMailbox,
    request: LiveRequest,
    first_seen: Mapping[str, datetime] | None,
) -> tuple[datetime, str]:
    """The Pending order: when the enquiry arrived (UTC), newest first. A request
    with no known time sorts last; no date is invented. The id breaks ties so the
    order is stable across refreshes."""
    return (_first_seen(session, request, first_seen) or _OLDEST_ACTIVITY, request.request_id)


def _completed_key(
    session: LiveSession | HistoricalMailbox,
    request: LiveRequest,
    first_seen: Mapping[str, datetime] | None,
) -> tuple[datetime, str]:
    """The Completed order: when it was completed (UTC), newest first; the
    received time stands in only when no completion time was recorded."""
    return (
        _settled_at(request) or _first_seen(session, request, first_seen) or _OLDEST_ACTIVITY,
        request.request_id,
    )


#: How long a settled request stays under History before it leaves the desk.
#: Measured from the instant it settled (`LiveRequest.settled_at`, persisted),
#: not from when the page last drew it, so a restart neither resets the window
#: nor resurrects last week's work. One hour is long enough for the operator
#: who approved a quotation to re-read the confirmation and for a colleague to
#: see what just went out; after that the request is finished business and the
#: desk should lead with live work. A display window only: the durable store
#: and the audit trail keep every request forever, and a late client reply
#: still correlates to it there.
HISTORY_RETENTION = timedelta(hours=1)


def _settled_at(request: LiveRequest) -> datetime | None:
    """The instant this request settled, or None if the desk never recorded it.

    ``settled_at`` is the stamp every settling transition writes today; the
    fallback to ``resolved_at`` covers a manual-review request resolved by a
    build that persisted only that — same instant, older field name."""
    return request.settled_at or request.resolved_at


def _in_history_window(request: LiveRequest, now: datetime) -> bool:
    """Whether a settled request is still young enough to show under History.

    Only meaningful for a settled (or restored-terminal) request; an active one
    is never asked. A settle time the desk never recorded means the request
    settled before this build — long ago by any reasonable reading — so it is
    treated as outside the window rather than shown for an hour after every
    restart. The boundary is exclusive: at exactly the retention it is gone."""
    settled = _settled_at(request)
    return settled is not None and now - settled < HISTORY_RETENTION


def _rate_mode(mode: WebCargoMode | None) -> tuple[str | None, str]:
    if mode is WebCargoMode.BROWSER:
        return None, "WebCargo browser worker configured"
    if mode is None:
        return None, "Rate search unavailable in this view"
    return SIMULATED_BANNER, f"{SIMULATED_BANNER} — no provider is contacted"


def snapshot(
    session: LiveSession | HistoricalMailbox | MultiAccountSession | HistoricalView,
    *,
    selected: str | None = None,
    now: datetime | None = None,
    include_archived: bool = False,
    show_handler: bool = True,
    account_filter: str | None = None,
) -> Json:
    """Everything the browser may know, in one shape (see :func:`_snapshot`).
    With the conversation engine on, a ``business`` block is added (§15.2);
    with it off the payload is exactly what it was before M4."""
    on = sync_conversation(session)
    payload = _snapshot(
        session,
        selected=selected,
        now=now,
        include_archived=include_archived,
        show_handler=show_handler,
        account_filter=account_filter,
    )
    business = (
        business_block(session, selected=selected, account_filter=account_filter) if on else None
    )
    if business is not None:
        payload["business"] = business
    return payload


def _snapshot(
    session: LiveSession | HistoricalMailbox | MultiAccountSession | HistoricalView,
    *,
    selected: str | None = None,
    now: datetime | None = None,
    include_archived: bool = False,
    show_handler: bool = True,
    account_filter: str | None = None,
) -> Json:
    """Everything the browser may know, in one shape.

    A :class:`MultiAccountSession` is rendered by :func:`_multi_snapshot`, which
    walks the owning session of each request so per-account approver,
    demonstration and audit are correct, and tags every row with its account.

    Only the requests this demonstration is following, and only the ones still
    in play. Not a display filter: the session drops out-of-focus work when a
    demonstration starts and never restores it, and a settled request is one
    nothing further can happen to — the quotation went out or the gate declined
    it, and neither the poll nor the rate pass will touch it again. Anything
    removed here remains in the durable store and the audit trail, correlatable
    and unaltered.

    `selected` is deliberately looked up against every request the session
    holds rather than against this list. Approving a quotation settles it, and
    an operator reading the confirmation of what they just sent must not have
    it disappear from under them; it leaves the *desk*, not the record. Once
    its History window (`HISTORY_RETENTION`) has passed it is gone from here
    too — `selected` answers None, and the page clears a card that no longer
    exists on the desk — while the store and the audit trail keep it.

    `now` is the instant the History window is measured against; it defaults
    to the session's own clock and exists so a test can look an hour ahead
    without a movable clock.

    `include_archived` is the one relaxation of the window: a request opened
    from the archive is served in full however long ago it settled. The desk
    lists are untouched by it, and nothing on a settled request can be acted
    on, so it widens what can be read, not what can be done.
    """
    from translog_quote.interface.web.multi_account_session import MultiAccountSession

    mark_pipeline_accepted(session)
    if isinstance(session, (MultiAccountSession, HistoricalView)):
        return _multi_snapshot(
            session,
            selected=selected,
            now=now,
            include_archived=include_archived,
            show_handler=show_handler,
            account_filter=account_filter,
        )
    at = now or session.now()

    # Operations mode follows the store, not the demonstration's request_ids
    # (a past restart may have reset them): every restored request is in view,
    # terminal ones as history. Demonstration mode keeps the focuses filter.
    if session.operations_mode:
        followed = list(session.requests.values())
    else:
        followed = [r for r in session.requests.values() if session.in_demonstration(r.request_id)]
    followed = [r for r in followed if not is_shipment_status(r.subject)]
    # Two groups only: Active (anything still in play, any age) and History
    # (terminal/completed — a quotation sent, a decline, a no-rates close, or a
    # request restored from the store already terminal). A live-settled request
    # therefore moves into History rather than vanishing at once. Active leads
    # with the newest activity and has no age cutoff. History has one: a settled
    # request is shown for HISTORY_RETENTION after it settled, then leaves the
    # desk (the store keeps it) so the fold stops growing without bound.
    first_seen = first_seen_by_request(session.audit.events)
    active = sorted(
        (r for r in followed if not r.is_settled and not r.history),
        key=lambda r: _received_key(session, r, first_seen),
        reverse=True,
    )
    history = sorted(
        (r for r in followed if (r.is_settled or r.history) and _in_history_window(r, at)),
        key=lambda r: _completed_key(session, r, first_seen),
        reverse=True,
    )
    chosen = session.requests.get(selected) if selected else None
    if chosen is not None and (chosen.is_settled or chosen.history) and not include_archived:
        # Off the desk means off the detail pane too, so the page cannot keep
        # showing a request that has no card anywhere.
        chosen = chosen if _in_history_window(chosen, at) else None
    demonstration = session.demonstration
    sea_markers = sea_markers_by_request(session.audit.events)
    handled = handled_by_request(session.audit.events)
    counts = empty_desk_counts()
    chains = desk_chains(session.requests.values())
    for request in followed:
        add_to_desk_counts(
            counts, request, sea_markers, handled, counted=request.request_id in chains.counted
        )
    if not show_handler:
        counts["handler"] = {}
    rate_banner, rate_note = _rate_mode(
        None if isinstance(session, HistoricalMailbox) else session.webcargo_mode
    )
    return {
        "counts": counts,
        "demonstration": {
            "active": demonstration.is_active,
            "startup_mode": "operations" if session.operations_mode else "demonstration",
            "started_at": demonstration.started_at.isoformat()
            if demonstration.started_at
            else None,
            "last_poll_watermark": demonstration.last_poll_watermark.isoformat()
            if demonstration.last_poll_watermark
            else None,
            "following": len(active),
            "history": len(history),
            "outside_messages": session.outside_demonstration,
        },
        "mode": {
            "badge": "LIVE — REAL GMAIL",
            "banner": rate_banner,
            "notes": {
                "inbound": "Real Gmail, read-only credential",
                "outbound": "Real Gmail, separate send-only credential",
                "extraction": "Live model call",
                "validation": "Real — deterministic business rules",
                "rates": rate_note,
                "approval": "Human — explicit, named, no default and no timeout",
            },
            "approver_address": session.approver_address,
        },
        # The desk-wide pause, from the value cached on the last poll (or the
        # last pause/resume) — the render path never reads shared state.
        "automation": automation_json(session.automation_status),
        "requests": [
            request_summary(
                session,
                request,
                sea_markers,
                first_seen,
                handled,
                show_handler=show_handler,
                chains=chains,
            )
            for request in active
        ],
        # Terminal requests, restored from the store. Sent to the browser but
        # hidden behind a filter by default, so the desk leads with live work
        # while a settled request stays inspectable rather than gone.
        "history": [
            request_summary(
                session,
                request,
                sea_markers,
                first_seen,
                handled,
                show_handler=show_handler,
                chains=chains,
            )
            for request in history
        ],
        "selected": None if chosen is None else request_detail(session, chosen),
        "audit": audit_json(session.audit.events),
        "poll": {
            "new_messages": session.last_poll_new,
            "skipped_internal": session.skipped_internal,
            "deferred": session.blocked_messages,
            "enquiries": sum(1 for request in active if request.looks_like_an_enquiry),
            "unrecognised": sum(1 for request in active if not request.looks_like_an_enquiry),
            # The mailbox is read by a background thread now, so the page has
            # no click to infer liveness from. These two are how a dashboard
            # that has not moved tells "nothing arrived" from "nothing is
            # running", and the error is a class name — never provider detail.
            "last_checked_at": session.last_poll_at.isoformat() if session.last_poll_at else None,
            "error": session.last_poll_error,
            "mailbox_problems": [_mailbox_problem(None, session)]
            if _has_mailbox_problem(session)
            else [],
        },
    }


#: Poll errors that never clear by retrying: the mailbox's stored Google grant
#: was refused, and only a new consent brings it back.
_REAUTH_ERRORS = frozenset({"GmailAuthorizationRevoked"})


#: Health states worth showing: everything except a mailbox that is reading and
#: keeping up. ``backlog`` and ``limited_progress`` are not failures, but a desk
#: that says "Live" while a mailbox is not keeping up is the misleading
#: indicator this exists to remove.
_NOTABLE_HEALTH = frozenset({"auth_required", "polling_failed", "backlog", "limited_progress"})


def _health_of(session: LiveSession | HistoricalMailbox) -> str | None:
    return getattr(session, "mailbox_health", None)


def _has_mailbox_problem(session: LiveSession | HistoricalMailbox) -> bool:
    return (
        bool(session.last_poll_error)
        or session.send_authorization_revoked
        or _health_of(session) in _NOTABLE_HEALTH
    )


def _mailbox_problem(account: str | None, session: LiveSession | HistoricalMailbox) -> Json:
    """One mailbox whose last poll or last send failed: which, and whether a
    person must re-authorise it (it will not come back by itself) or it is
    retrying. A revoked SEND grant counts even while the read side polls fine."""
    return {
        "account": account,
        "address": session.mailbox_address,
        "needs_reauth": session.last_poll_error in _REAUTH_ERRORS
        or session.send_authorization_revoked,
        # One of: healthy, auth_required, polling_failed, backlog, limited_progress.
        "health": _health_of(session),
    }


def _multi_snapshot(
    session: MultiAccountSession | HistoricalView,
    *,
    selected: str | None = None,
    now: datetime | None = None,
    include_archived: bool = False,
    show_handler: bool = True,
    account_filter: str | None = None,
) -> Json:
    """The unified snapshot across every account's session.

    Each request is rendered by its OWNING session, so its approver,
    demonstration membership and audit timeline are that account's, and each row
    is tagged with its ``account``. The top-level blocks aggregate across
    accounts; the audit is the merged, time-ordered trail. The History window
    is measured against each owning session's clock (or `now`), the same clock
    that stamped the settle."""
    active_pairs: list[tuple[tuple[datetime, str], Json]] = []
    history_pairs: list[tuple[tuple[datetime, str], Json]] = []
    counts = empty_desk_counts()
    # The same client email delivered to several mailboxes is ONE enquiry for the
    # totals, though every slot keeps its own card below. Count each base id once,
    # the first owning session in iteration order winning — deterministic, and it
    # keeps ``received = pending + quoted + closed`` (one representative, one
    # bucket). On a single-account (slot-filtered) view base ids are already
    # unique, so this never changes that view's totals.
    in_scope = [
        (account_id, sess)
        for account_id, sess in session.sessions.items()
        if account_filter is None or account_id == account_filter
    ]
    chains_of = {account_id: desk_chains(sess.requests.values()) for account_id, sess in in_scope}
    representatives = counted_representatives(in_scope, chains_of)
    for account_id, sess in in_scope:
        chains = chains_of[account_id]
        at = now or sess.now()
        sea_markers = sea_markers_by_request(sess.audit.events)
        first_seen = first_seen_by_request(sess.audit.events)
        handled = handled_by_request(sess.audit.events)
        if sess.operations_mode:
            followed = list(sess.requests.values())
        else:
            followed = [r for r in sess.requests.values() if sess.in_demonstration(r.request_id)]
        for request in followed:
            if is_shipment_status(request.subject):
                continue
            representative = representatives.get(desk_key(request.request_id))
            duplicate_of = None
            if representative == (account_id, request.request_id):
                add_to_desk_counts(counts, request, sea_markers, handled, counted=True)
            elif representative is not None and request.request_id in chains.counted:
                # Another mailbox's copy of an enquiry counted once, there.
                duplicate_of = representative[1]
            # Two groups only: History is terminal/completed (settled, or restored
            # already terminal) and only while inside its HISTORY_RETENTION
            # window; Active is everything else, any age. A live-settled request
            # moves to History rather than vanishing at once, and leaves the desk
            # an hour later (the store keeps it).
            if request.history or request.is_settled:
                if not _in_history_window(request, at):
                    continue
                row = request_summary(
                    sess,
                    request,
                    sea_markers,
                    first_seen,
                    handled,
                    show_handler=show_handler,
                    chains=chains,
                )
                row["account"] = account_id
                row["duplicate_of"] = duplicate_of
                history_pairs.append((_completed_key(sess, request, first_seen), row))
            else:
                row = request_summary(
                    sess,
                    request,
                    sea_markers,
                    first_seen,
                    handled,
                    show_handler=show_handler,
                    chains=chains,
                )
                row["account"] = account_id
                row["duplicate_of"] = duplicate_of
                active_pairs.append((_received_key(sess, request, first_seen), row))
    # Newest received first (Pending) and newest completed first (Completed),
    # across all accounts.
    active_rows = [row for _, row in sorted(active_pairs, key=lambda pair: pair[0], reverse=True)]
    history_rows = [row for _, row in sorted(history_pairs, key=lambda pair: pair[0], reverse=True)]
    if not show_handler:
        counts["handler"] = {}

    chosen_detail: Json | None = None
    if selected:
        for account_id, sess in session.sessions.items():
            if account_filter is not None and account_id != account_filter:
                continue
            chosen = sess.requests.get(selected)
            if chosen is not None:
                # Same rule as the single-account path: past its History window a
                # settled request has no card, so it has no detail pane either.
                settled = chosen.is_settled or chosen.history
                if (
                    settled
                    and not include_archived
                    and not _in_history_window(chosen, now or sess.now())
                ):
                    break
                chosen_detail = request_detail(sess, chosen)
                chosen_detail["account"] = account_id
                break

    _visible_sessions = [
        s
        for acc_id, s in session.sessions.items()
        if account_filter is None or acc_id == account_filter
    ]
    started_ats = [
        s.demonstration.started_at
        for s in _visible_sessions
        if s.demonstration.started_at is not None
    ]
    watermarks = [
        s.demonstration.last_poll_watermark
        for s in _visible_sessions
        if s.demonstration.last_poll_watermark is not None
    ]
    started_at = min(started_ats) if started_ats else None
    watermark = min(watermarks) if watermarks else None
    poll_error = next(
        (s.last_poll_error for s in _visible_sessions if s.last_poll_error),
        session.last_poll_error,
    )
    configured_mode = next(
        (s.webcargo_mode for s in _visible_sessions if not isinstance(s, HistoricalMailbox)), None
    )
    rate_banner, rate_note = _rate_mode(configured_mode)

    return {
        "counts": counts,
        "demonstration": {
            "active": any(s.demonstration.is_active for s in _visible_sessions),
            "startup_mode": "operations" if session.operations_mode else "demonstration",
            "started_at": started_at.isoformat() if started_at else None,
            "last_poll_watermark": watermark.isoformat() if watermark else None,
            "following": len(active_rows),
            "history": len(history_rows),
            "outside_messages": session.outside_demonstration,
        },
        "mode": {
            "badge": "LIVE — REAL GMAIL",
            "banner": rate_banner,
            "notes": {
                "inbound": "Real Gmail, read-only credential",
                "outbound": "Real Gmail, separate send-only credential",
                "extraction": "Live model call",
                "validation": "Real — deterministic business rules",
                "rates": rate_note,
                "approval": "Human — explicit, named, no default and no timeout",
            },
            "approver_address": session.approver_address,
        },
        "automation": automation_json(session.automation_status),
        "requests": active_rows,
        "history": history_rows,
        "selected": chosen_detail,
        "audit": audit_json(
            sorted(
                [event for owner in _visible_sessions for event in owner.audit.events],
                key=lambda event: event.at,
            )
        ),
        "poll": {
            "new_messages": session.last_poll_new,
            "skipped_internal": session.skipped_internal,
            "deferred": session.blocked_messages,
            "enquiries": sum(1 for row in active_rows if row["is_enquiry"]),
            "unrecognised": sum(1 for row in active_rows if not row["is_enquiry"]),
            "last_checked_at": session.last_poll_at.isoformat() if session.last_poll_at else None,
            "error": poll_error,
            # Every account whose last poll failed, by mailbox, so the desk sees
            # WHICH inbox is not being read and whether it needs re-authorising.
            "mailbox_problems": [
                _mailbox_problem(account_id, sess)
                for account_id, sess in session.sessions.items()
                if (account_filter is None or account_id == account_filter)
                and _has_mailbox_problem(sess)
            ],
        },
    }

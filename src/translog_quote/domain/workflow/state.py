"""States and the transition table.

The table is data, and it is the authority on what may happen. Code that disagrees
with it is wrong. Enforcement lives in `pipeline.state_machine`; the vocabulary
lives here because states are domain language, not orchestration detail.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import (
    BaseModel,
    ConfigDict,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    TypeAdapter,
    model_serializer,
    model_validator,
)

from translog_quote.domain.rates.preference import RatePreference
from translog_quote.domain.shipment import FieldConflict, ShipmentRecord


class RequestState(StrEnum):
    """Thirteen states (docs/architecture.md §10). Six are terminal.

    ``NO_ELIGIBLE_RATE`` is no longer terminal: a search that finds nothing now
    notifies the client and closes at ``CLOSED_NO_RATES``. The intermediate
    state persists only in the rare case a notice could not be sent (no client
    address), where it is a request a person should look at, not a dead end.
    """

    RECEIVED = "received"
    EXTRACTED = "extracted"
    NEEDS_INFO = "needs_info"
    CLARIFICATION_SENT = "clarification_sent"
    VALIDATED = "validated"
    RATE_SELECTED = "rate_selected"
    PENDING_APPROVAL = "pending_approval"
    QUOTATION_SENT = "quotation_sent"
    NO_ELIGIBLE_RATE = "no_eligible_rate"

    # Terminal
    ACCEPTED = "accepted"
    DECLINED = "declined"
    CLOSED_NO_RATES = "closed_no_rates"
    MAKER_REJECTED = "maker_rejected"
    FAILED = "failed"
    MANUAL_REVIEW = "manual_review"
    # A request an operator has settled by hand: a manual review marked done, or
    # a clarification draft closed without sending. Either way it has a defined
    # end rather than sitting in the Active list forever. Sends nothing.
    RESOLVED = "resolved"


TERMINAL_STATES: frozenset[RequestState] = frozenset(
    {
        RequestState.ACCEPTED,
        RequestState.DECLINED,
        RequestState.CLOSED_NO_RATES,
        RequestState.MAKER_REJECTED,
        RequestState.FAILED,
        RequestState.MANUAL_REVIEW,
        RequestState.RESOLVED,
    }
)


TRANSITIONS: dict[RequestState, frozenset[RequestState]] = {
    RequestState.RECEIVED: frozenset(
        {
            RequestState.EXTRACTED,
            RequestState.RESOLVED,
            RequestState.FAILED,
            # A first-contact enquiry whose extraction cannot be read into the
            # contract at all (malformed model output, or an impossible value the
            # contract rejects) has no shipment to advance and nothing to ask. It
            # is handed to a person rather than allowed to crash the poll and be
            # re-fetched forever — the poison-message dead end this edge closes.
            RequestState.MANUAL_REVIEW,
        }
    ),
    RequestState.EXTRACTED: frozenset(
        {
            RequestState.VALIDATED,
            RequestState.RESOLVED,
            RequestState.NEEDS_INFO,
            RequestState.FAILED,
            # A required field the client has explicitly *denied* leaves nothing
            # to ask and nothing the record can take. There is no automated way
            # forward, so it is handed to a person rather than parked silently at
            # EXTRACTED (the ``is_stuck`` dead-end this edge closes).
            RequestState.MANUAL_REVIEW,
        }
    ),
    # Ordinary actions can only send or close a held draft. The state machine
    # has a separate guard for verified unsolicited customer replies.
    RequestState.NEEDS_INFO: frozenset({RequestState.CLARIFICATION_SENT, RequestState.RESOLVED}),
    # The one loop in scope. A request may traverse it any number of times while
    # information is still missing.
    RequestState.CLARIFICATION_SENT: frozenset(
        {RequestState.EXTRACTED, RequestState.MANUAL_REVIEW, RequestState.RESOLVED}
    ),
    RequestState.VALIDATED: frozenset(
        {
            RequestState.RATE_SELECTED,
            RequestState.RESOLVED,
            RequestState.NO_ELIGIBLE_RATE,
            RequestState.FAILED,
            # A stated place that cannot be resolved to an airport without
            # guessing is only discovered after validation, in the rate-search
            # step — so a validated request can still need a client clarification.
            RequestState.NEEDS_INFO,
            # ...and if that location clarification is asked the maximum number of
            # times without ever resolving to an airport, the request is handed to
            # a person from here (the cap now bites at the re-draft, not on the
            # reply), so a validated-but-unresolvable place is not asked forever.
            RequestState.MANUAL_REVIEW,
        }
    ),
    RequestState.RATE_SELECTED: frozenset({RequestState.PENDING_APPROVAL, RequestState.RESOLVED}),
    # No automatic exit. No timer, no default, no retry escalation. Both
    # transitions out require an explicit ApprovalDecision (BR-11).
    RequestState.PENDING_APPROVAL: frozenset(
        {RequestState.QUOTATION_SENT, RequestState.MAKER_REJECTED}
    ),
    RequestState.QUOTATION_SENT: frozenset(
        {
            RequestState.ACCEPTED,
            RequestState.DECLINED,
            RequestState.MANUAL_REVIEW,
            RequestState.RESOLVED,
        }
    ),
    # DECLINED is terminal pending AMB-4. If the specification's next-best loop is
    # confirmed, it becomes one edge DECLINED -> RATE_SELECTED with an exclusion
    # set and a repeat cap. Nothing else changes.
    # A search that found nothing usable is not a dead end: the client is sent a
    # "no rates" notice and the request closes at CLOSED_NO_RATES. The only exit.
    RequestState.NO_ELIGIBLE_RATE: frozenset({RequestState.CLOSED_NO_RATES, RequestState.RESOLVED}),
    RequestState.ACCEPTED: frozenset(),
    RequestState.DECLINED: frozenset(),
    RequestState.CLOSED_NO_RATES: frozenset(),
    RequestState.MAKER_REJECTED: frozenset(),
    RequestState.FAILED: frozenset(),
    # A person took the request over; the one exit is that person marking it
    # resolved. No automatic edge, no timer — an operator action only.
    RequestState.MANUAL_REVIEW: frozenset({RequestState.RESOLVED}),
    RequestState.RESOLVED: frozenset(),
}


# The previous production release rejects unknown request keys. Store the
# conflict envelope in its existing review-notes field, including when a
# request is nested in a draft. The rollback release must run in read-only
# maintenance: it can read the envelope but cannot apply its workflow rules.
_CONFLICT_NOTE_PREFIX = "Shipment conflict hold (v1): "
_CONFLICTS = TypeAdapter(tuple[FieldConflict, ...])


class QuotationRequest(BaseModel):
    """One request travelling through the workflow."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: str
    state: RequestState
    record: ShipmentRecord
    client_address: str
    unresolved_conflicts: tuple[FieldConflict, ...] = ()

    operator_goods_type: str | None = None
    """An operator's chosen WebCargo Goods Type label, persisted so a restart
    applies it without asking again. Optional with a ``None`` default so a
    request written before this field existed loads unchanged."""
    operator_goods_type_fingerprint: str | None = None
    """The fingerprint of (commodity, cargo_type, is_chemical) the pick was made
    against; the pick is discarded if the record later changes. Optional/``None``
    for the same backward-load reason."""
    operator_goods_type_by: str | None = None
    """The operator who picked, persisted so the enqueue audit still names them
    after a restart. Optional/``None`` for the same backward-load reason."""

    failure_notice_sent_at: datetime | None = None
    """When the single client-facing "we could not process your enquiry" notice
    was sent, after a message whose extraction violated the contract (malformed
    or impossible values) was handed to a person.

    ``None`` until one is sent; set once and never reset, so exactly one failure
    notice ever leaves for a given request even if further malformed messages
    correlate to it or the process restarts. Persisted here — not in a
    process-local set — so the dedup survives a web/worker/dashboard restart.
    Optional with a ``None`` default so a request written before this field
    existed loads unchanged."""

    clarification_followup_sent_at: datetime | None = None
    """When the single "we'll hold your request open for 30 minutes" follow-up
    was auto-sent, after a client reply to a clarification that answered nothing.

    ``None`` means no follow-up is outstanding: either none was ever sent, or the
    request has since made progress (the field is reset on any advancing turn).
    Set *only* while the request is ``CLARIFICATION_SENT`` and waiting; the
    30-minute deadline is ``this + FOLLOWUP_WINDOW``. Persisted here — not in a
    process-local timer — so the deadline survives a web/worker/dashboard restart
    and the poll sweep can escalate an expired window on any process that resumes
    the request. Optional with a ``None`` default so a request written before this
    field existed loads unchanged."""

    asked_about: tuple[str, ...] = ()
    """What the last clarification sent to the client asked about, one line per
    field: the field's label and, where there was one, the client's own earlier
    wording ("Dimensions: Dimensions given without a unit: 50 x 40 x 30").

    Given to the extraction with the client's next reply, so a short answer —
    "cm", "yes", "5 November 2026" — is read against the question it answers
    instead of as an email that states nothing. Our example values are never
    included, so an example cannot be read back as an answer. Empty by default
    so a request written before this field existed loads unchanged."""

    resolved_by: str | None = None
    """The operator who marked a manual-review request resolved. Persisted with
    ``resolved_at`` and ``resolution_note`` so the History entry still says who
    settled it, when, and why after a restart. ``None`` until resolved, so a
    request written before these fields existed loads unchanged."""
    resolved_at: datetime | None = None
    final_reply_text: str | None = None
    resolution_note: str | None = None

    rate_preference: RatePreference | None = None
    """The client's stated priority (speed or price) as last read from their
    own words, so the option the dashboard recommends survives a restart. Only
    a recommendation — the operator chooses the rate. ``None`` when nothing was
    stated, and for a request written before this field existed."""

    manual_review_notes: tuple[str, ...] = ()
    """Why the request was handed to a person, as shown to the operator —
    persisted so an Active ``MANUAL_REVIEW`` request still explains itself after
    a restart. Written today only by the rate-search hand-over (rates returned but
    none eligible, e.g. "Port/airport rates available, door leg needs manual
    pricing."). Empty by default so a request written before this field existed
    loads unchanged."""

    settled_at: datetime | None = None
    """When the request reached a settled state — the quotation went out, the
    gate declined it, the no-rates notice closed it, or a person resolved it.

    Persisted so the dashboard's History window (a settled request is shown for
    a fixed time after it settles, then leaves the desk) survives a restart:
    a request settled five minutes before a deploy still gets its remaining
    minutes, and one settled last week does not come back for an hour. Nothing
    reads this to decide workflow — it is display evidence only. ``None`` for a
    request written before this field existed, which the dashboard treats as
    settled long ago (hidden). Set once, never reset."""

    @model_serializer(mode="wrap")
    def _serialize_request(
        self, serialize: SerializerFunctionWrapHandler, info: SerializationInfo
    ) -> dict[str, object]:
        data: dict[str, object] = serialize(self)
        if info.mode == "json":
            data.pop("unresolved_conflicts", None)
            if self.unresolved_conflicts:
                payload = _CONFLICTS.dump_json(self.unresolved_conflicts).decode()
                data["manual_review_notes"] = [
                    *self.manual_review_notes,
                    _CONFLICT_NOTE_PREFIX + payload,
                ]
        return data

    @model_validator(mode="before")
    @classmethod
    def _restore_conflicts(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        notes = data.get("manual_review_notes")
        if not isinstance(notes, (list, tuple)):
            return data
        envelopes = [
            note
            for note in notes
            if isinstance(note, str) and note.startswith(_CONFLICT_NOTE_PREFIX)
        ]
        if not envelopes:
            return data
        if len(envelopes) != 1 or "unresolved_conflicts" in data:
            raise ValueError("Conflicting persisted shipment conflict envelopes")
        conflicts = _CONFLICTS.validate_json(envelopes[0][len(_CONFLICT_NOTE_PREFIX) :])
        if not conflicts:
            raise ValueError("Empty persisted shipment conflict envelope")
        return {
            **data,
            "manual_review_notes": tuple(note for note in notes if note != envelopes[0]),
            "unresolved_conflicts": conflicts,
        }

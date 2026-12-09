"""Business status, separate from the workflow's ``RequestState`` (plan §10.1).

``RequestState`` says what the *pipeline* still has to do. Business status says
where the *commercial conversation* stands: whether we owe the customer
something, whether a price reached them, whether they accepted. A request can be
workflow ``RESOLVED`` and business ``QUOTED`` (owner = customer) at once.

Business status lives only in ``ci:status`` (plan §13.2), never on a persisted
workflow model (S-1). A request with no ``ci:status`` row gets its status from
:func:`derive_legacy_status`, so the desk and the KPIs read one vocabulary
before any analysis has run and after a purge (§13.6).
"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 (pydantic resolves it at runtime)
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from translog_quote.domain.workflow import RequestState

#: Version of the ``ci:status`` row. A reader that sees a higher version treats
#: the row as absent and derives the status from legacy facts (S-5).
STATUS_SCHEMA_VERSION = 1

Owner = Literal["us", "customer", "none", "unknown"]


class BusinessStatus(StrEnum):
    NEW = "NEW"
    OPEN = "OPEN"
    AWAITING_CUSTOMER = "AWAITING_CUSTOMER"
    QUOTED = "QUOTED"
    ACCEPTED = "ACCEPTED"
    DECLINED = "DECLINED"
    CANCELLED = "CANCELLED"
    CLOSED_WITHOUT_QUOTATION = "CLOSED_WITHOUT_QUOTATION"
    EXCLUDED = "EXCLUDED"
    LINKED = "LINKED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    CLOSED_UNSPECIFIED = "CLOSED_UNSPECIFIED"


#: Statuses closed for the desk (§10.1). A customer message on one of these is
#: R-VIS-1 (§10.5).
CLOSED_STATUSES: frozenset[BusinessStatus] = frozenset(
    {
        BusinessStatus.ACCEPTED,
        BusinessStatus.DECLINED,
        BusinessStatus.CANCELLED,
        BusinessStatus.CLOSED_WITHOUT_QUOTATION,
        BusinessStatus.EXCLUDED,
        BusinessStatus.LINKED,
        BusinessStatus.CLOSED_UNSPECIFIED,
    }
)

#: Closed statuses that are "Lost" in the KPI sense (Q1). Closed Without
#: Quotation is deliberately not Lost.
LOST_STATUSES: frozenset[BusinessStatus] = frozenset(
    {BusinessStatus.DECLINED, BusinessStatus.CANCELLED}
)

#: Every status a rule may propose. CLOSED_UNSPECIFIED is legacy-only (§10.1).
RULE_TARGETS: frozenset[BusinessStatus] = frozenset(BusinessStatus) - {
    BusinessStatus.CLOSED_UNSPECIFIED
}


class ConversationStatus(BaseModel):
    """One ``ci:status`` row (plan §10.1 orthogonal attributes, §13.2).

    Frozen, ``extra="forbid"`` and every field defaulted (S-6), so an older row
    still loads after a field is added.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = STATUS_SCHEMA_VERSION
    request_id: str = ""
    status: BusinessStatus = BusinessStatus.NEW
    owner: Owner = "unknown"
    #: Short fixed code (§9.5), never free text from an email.
    owner_reason: str = ""
    history_complete: bool = True
    out_of_scope_mode: Literal["sea", "domestic"] | None = None
    multi_shipment: bool = False
    pinned_by_human: bool = False
    conflicting_quotes: bool = False
    delivery_unverified: bool = False
    successor_request_id: str | None = None
    split_from: str | None = None
    canonical_request_id: str | None = None
    #: The current verified quotation message (§9.7 "several versions").
    current_quote_message_id: str | None = None
    count_identity: str = ""
    last_decision_id: str | None = None
    analysed_revision: str | None = None
    #: The newest message time this row already accounts for. Events at or
    #: before it are history, never re-applied to the stored status.
    analysed_through: datetime | None = None
    #: How many messages the request's thread held when it was analysed. A
    #: restarted desk skips the mailbox read while the thread is unchanged
    #: (G14, §11.7); the Sent-side check still runs on its interval.
    analysed_message_count: int | None = None
    #: Monotonic; every committed change adds one (§11.4).
    version: int = 0


def load_status(raw: str | bytes | None) -> ConversationStatus | None:
    """Parse a ``ci:status`` value. A row from a newer schema, or one that no
    longer validates, is treated as absent (S-5): the caller falls back to
    legacy derivation and shows the request for review. It never raises."""
    if raw is None:
        return None
    try:
        import json

        data: Any = json.loads(raw)
        if not isinstance(data, dict) or int(data.get("schema_version", 0)) > STATUS_SCHEMA_VERSION:
            return None
        return ConversationStatus.model_validate(data)
    except (ValueError, TypeError, ValidationError):
        return None


#: The intent-hold phrase M2-A writes on visible holds and successors.
_INTENT_HOLD_NOTE = "Quotation intent or original conversation requires review"

_STATE_STATUS: dict[RequestState, tuple[BusinessStatus, Owner]] = {
    RequestState.RECEIVED: (BusinessStatus.OPEN, "us"),
    RequestState.EXTRACTED: (BusinessStatus.OPEN, "us"),
    RequestState.VALIDATED: (BusinessStatus.OPEN, "us"),
    RequestState.RATE_SELECTED: (BusinessStatus.OPEN, "us"),
    RequestState.PENDING_APPROVAL: (BusinessStatus.OPEN, "us"),
    RequestState.NO_ELIGIBLE_RATE: (BusinessStatus.OPEN, "us"),
    RequestState.NEEDS_INFO: (BusinessStatus.OPEN, "us"),
    RequestState.CLARIFICATION_SENT: (BusinessStatus.AWAITING_CUSTOMER, "customer"),
    RequestState.QUOTATION_SENT: (BusinessStatus.QUOTED, "customer"),
    RequestState.ACCEPTED: (BusinessStatus.ACCEPTED, "none"),
    RequestState.DECLINED: (BusinessStatus.DECLINED, "none"),
    RequestState.CLOSED_NO_RATES: (BusinessStatus.CLOSED_WITHOUT_QUOTATION, "none"),
    RequestState.MAKER_REJECTED: (BusinessStatus.NEEDS_REVIEW, "us"),
    RequestState.FAILED: (BusinessStatus.NEEDS_REVIEW, "us"),
    RequestState.RESOLVED: (BusinessStatus.CLOSED_UNSPECIFIED, "none"),
}

_LEGACY_KIND_STATUS: dict[str, tuple[BusinessStatus, Owner]] = {
    "non_quotation": (BusinessStatus.EXCLUDED, "none"),
    "followup": (BusinessStatus.LINKED, "none"),
    "manual_quotation": (BusinessStatus.QUOTED, "customer"),
    # The legacy kind does not prove a customer acceptance (§10.1).
    "completed": (BusinessStatus.CLOSED_UNSPECIFIED, "none"),
}


def derive_legacy_status(
    state: RequestState,
    legacy_reconciliation: str | None = None,
    notes: tuple[str, ...] | list[str] = (),
) -> tuple[BusinessStatus, Owner]:
    """The §10.1 legacy derivation table.

    This is the **only** function allowed to read ``manual_review_notes`` text
    for status (K-5): an M2-A intent hold in ``MANUAL_REVIEW`` is NEEDS_REVIEW,
    any other manual hand-over is OPEN. Once a ``ci:status`` row exists, notes
    are never read for status.
    """
    if legacy_reconciliation is not None and legacy_reconciliation in _LEGACY_KIND_STATUS:
        return _LEGACY_KIND_STATUS[legacy_reconciliation]
    if state is RequestState.MANUAL_REVIEW:
        if any(_INTENT_HOLD_NOTE in note for note in notes):
            return BusinessStatus.NEEDS_REVIEW, "us"
        return BusinessStatus.OPEN, "us"
    return _STATE_STATUS[state]


def rate_result_applies(state: RequestState, business: BusinessStatus | None = None) -> bool:
    """§11.9: a rate-search result is applied only to a request still in
    ``VALIDATED`` whose business status (when the engine has one) is not
    closed. Otherwise it arrived late: it is recorded, never applied."""
    return state is RequestState.VALIDATED and (business is None or business not in CLOSED_STATUSES)

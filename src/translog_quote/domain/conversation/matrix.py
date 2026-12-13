"""The transition matrices as data (plan §10.2, §10.3) and the gates (§10.4).

Nothing here decides *what happened* in a conversation; :mod:`.outcome` does.
This module says which business-status moves are legal from which status, at
what automation level, and which workflow (``RequestState``) edge, if any, may
accompany them. Tests are generated from these tables, every forbidden cell
included (``test_transition_matrix.py``).

Levels (§10.2 legend):

* ``A``: automatic once the category ceiling is ``auto`` and §9.4 evidence is
  met. Before M6 it is treated as ``S``.
* ``SA``: the table's "S→A": a suggestion until M6 promotes the category.
* ``S``: suggestion. Recorded; the status does not change.
* ``V``: automatic in the visibility-increasing direction only.
* ``H``: a named person only. ``NONE``: no change, annotation only.
* ``F``: forbidden. ``NA``: the event cannot occur in that status.

M3 addition (recorded in the plan's "M3 as implemented"): a ``NO_QUOTE``
column, because §9.2 defines ``no_quote_response`` and §9.4 gives
CLOSED_WITHOUT_QUOTATION its evidence classes, but the §10.2 table has no
column for it.
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from enum import StrEnum

from translog_quote.domain.conversation.status import BusinessStatus, Owner
from translog_quote.domain.workflow import TRANSITIONS, RequestState

MATRIX_VERSION = "m3-matrix-1"


class Level(StrEnum):
    A = "A"
    SA = "SA"
    S = "S"
    V = "V"
    H = "H"
    NONE = "-"
    F = "F"
    NA = "n/a"


class Column(StrEnum):
    RFQ = "rfq_evidence"
    EXCLUSION = "exclusion_evidence"
    CLARIFICATION = "clarification_asked"
    CUSTOMER_REPLY = "customer_reply"
    QUOTE_DESK = "quote_desk"
    QUOTE_EMPLOYEE = "quote_employee"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    CANCELLED = "cancelled"
    REVISION = "revision_requested"
    EXECUTION = "execution_signal"
    NO_QUOTE = "no_quote_response"
    AFTER_CLOSE = "customer_after_close"
    HUMAN = "human_override"
    REOPEN = "reopen"


@dataclass(frozen=True, slots=True)
class Cell:
    to: BusinessStatus | None = None
    level: Level = Level.NONE
    owner: Owner | None = None
    note: str = ""


B = BusinessStatus
_H = Cell(None, Level.H, None, "any status, by a named person")
_NA = Cell(None, Level.NA)
_NONE = Cell(None, Level.NONE)
_NEW_ENQUIRY = Cell(None, Level.NONE, None, "new enquiry if another shipment (I4)")


def _closed_row() -> dict[Column, Cell]:
    review = Cell(B.NEEDS_REVIEW, Level.V, "us", "customer_after_close")
    return {
        Column.RFQ: _NEW_ENQUIRY,
        Column.EXCLUSION: _NONE,
        Column.CLARIFICATION: _NONE,
        Column.CUSTOMER_REPLY: review,
        Column.QUOTE_DESK: _NONE,
        Column.QUOTE_EMPLOYEE: _NONE,
        Column.ACCEPTED: review,
        Column.DECLINED: _NONE,
        Column.CANCELLED: _NONE,
        Column.REVISION: review,
        Column.EXECUTION: _NONE,
        Column.NO_QUOTE: _NONE,
        Column.AFTER_CLOSE: Cell(
            B.NEEDS_REVIEW, Level.V, "us", "R-VIS-1; an acknowledgement only is annotated"
        ),
        Column.HUMAN: _H,
        Column.REOPEN: Cell(B.OPEN, Level.H, "us", "successor when the workflow is terminal"),
    }


#: §10.2, row by row. A missing (status, column) pair is a defect: the
#: completeness test fails on it.
MATRIX: dict[BusinessStatus, dict[Column, Cell]] = {
    B.NEW: {
        Column.RFQ: Cell(B.OPEN, Level.A, "us"),
        Column.EXCLUSION: Cell(B.EXCLUDED, Level.A, "none", "category ceiling"),
        Column.CLARIFICATION: Cell(B.AWAITING_CUSTOMER, Level.A, "customer"),
        Column.CUSTOMER_REPLY: _NONE,
        Column.QUOTE_DESK: Cell(B.QUOTED, Level.A, "customer"),
        Column.QUOTE_EMPLOYEE: Cell(B.QUOTED, Level.SA, "customer"),
        Column.ACCEPTED: Cell(B.NEEDS_REVIEW, Level.V, "us", "no known quote"),
        Column.DECLINED: Cell(B.NEEDS_REVIEW, Level.V, "us"),
        Column.CANCELLED: Cell(B.CANCELLED, Level.S, "none"),
        Column.REVISION: Cell(B.OPEN, Level.A, "us"),
        Column.EXECUTION: Cell(B.NEEDS_REVIEW, Level.V, "us"),
        Column.NO_QUOTE: Cell(B.CLOSED_WITHOUT_QUOTATION, Level.SA, "none"),
        Column.AFTER_CLOSE: _NA,
        Column.HUMAN: _H,
        Column.REOPEN: _NA,
    },
    B.OPEN: {
        Column.RFQ: _NEW_ENQUIRY,
        Column.EXCLUSION: Cell(B.NEEDS_REVIEW, Level.S, "us", "never excluded once admitted"),
        Column.CLARIFICATION: Cell(B.AWAITING_CUSTOMER, Level.A, "customer"),
        Column.CUSTOMER_REPLY: _NONE,
        Column.QUOTE_DESK: Cell(B.QUOTED, Level.A, "customer"),
        Column.QUOTE_EMPLOYEE: Cell(B.QUOTED, Level.SA, "customer"),
        Column.ACCEPTED: Cell(B.NEEDS_REVIEW, Level.V, "us", "no known quote"),
        Column.DECLINED: Cell(B.DECLINED, Level.S, "none"),
        Column.CANCELLED: Cell(B.CANCELLED, Level.SA, "none"),
        Column.REVISION: _NONE,
        Column.EXECUTION: Cell(B.NEEDS_REVIEW, Level.V, "us", "booking before any quote"),
        Column.NO_QUOTE: Cell(B.CLOSED_WITHOUT_QUOTATION, Level.SA, "none"),
        Column.AFTER_CLOSE: _NA,
        Column.HUMAN: _H,
        Column.REOPEN: _NA,
    },
    B.AWAITING_CUSTOMER: {
        Column.RFQ: _NONE,
        Column.EXCLUSION: Cell(B.NEEDS_REVIEW, Level.S, "us"),
        Column.CLARIFICATION: _NONE,
        Column.CUSTOMER_REPLY: Cell(B.OPEN, Level.V, "us"),
        Column.QUOTE_DESK: Cell(B.QUOTED, Level.A, "customer"),
        Column.QUOTE_EMPLOYEE: Cell(B.QUOTED, Level.SA, "customer"),
        Column.ACCEPTED: Cell(B.NEEDS_REVIEW, Level.V, "us", "no known quote"),
        Column.DECLINED: Cell(B.DECLINED, Level.S, "none"),
        Column.CANCELLED: Cell(B.CANCELLED, Level.SA, "none"),
        Column.REVISION: Cell(B.OPEN, Level.V, "us"),
        Column.EXECUTION: Cell(B.NEEDS_REVIEW, Level.V, "us"),
        Column.NO_QUOTE: Cell(B.CLOSED_WITHOUT_QUOTATION, Level.SA, "none"),
        Column.AFTER_CLOSE: _NA,
        Column.HUMAN: _H,
        Column.REOPEN: _NA,
    },
    B.QUOTED: {
        Column.RFQ: _NEW_ENQUIRY,
        Column.EXCLUSION: Cell(
            None, Level.NONE, None, "booking after a quote is an outcome signal"
        ),
        Column.CLARIFICATION: _NONE,
        Column.CUSTOMER_REPLY: Cell(B.OPEN, Level.V, "us"),
        Column.QUOTE_DESK: Cell(None, Level.NONE, None, "re-quote"),
        Column.QUOTE_EMPLOYEE: Cell(None, Level.NONE, None, "re-quote"),
        Column.ACCEPTED: Cell(B.ACCEPTED, Level.SA, "none", "only under Q13"),
        Column.DECLINED: Cell(B.DECLINED, Level.SA, "none"),
        Column.CANCELLED: Cell(B.CANCELLED, Level.SA, "none"),
        Column.REVISION: Cell(B.OPEN, Level.V, "us"),
        Column.EXECUTION: Cell(B.NEEDS_REVIEW, Level.V, "us", "execution without acceptance"),
        Column.NO_QUOTE: Cell(B.NEEDS_REVIEW, Level.S, "us", "no-rates after a quote"),
        Column.AFTER_CLOSE: _NA,
        Column.HUMAN: _H,
        Column.REOPEN: _NA,
    },
    B.ACCEPTED: {
        Column.RFQ: _NEW_ENQUIRY,
        Column.EXCLUSION: _NONE,
        Column.CLARIFICATION: _NONE,
        Column.CUSTOMER_REPLY: Cell(B.ACCEPTED, Level.V, "us"),
        Column.QUOTE_DESK: _NONE,
        Column.QUOTE_EMPLOYEE: _NONE,
        Column.ACCEPTED: _NONE,
        Column.DECLINED: Cell(B.NEEDS_REVIEW, Level.V, "us"),
        Column.CANCELLED: Cell(B.NEEDS_REVIEW, Level.V, "us"),
        Column.REVISION: Cell(B.OPEN, Level.V, "us"),
        Column.EXECUTION: Cell(None, Level.NONE, None, "annotation only"),
        Column.NO_QUOTE: Cell(B.NEEDS_REVIEW, Level.S, "us", "no-rates after acceptance"),
        Column.AFTER_CLOSE: Cell(B.ACCEPTED, Level.V, "us", "see the customer-reply cell"),
        Column.HUMAN: _H,
        Column.REOPEN: Cell(B.OPEN, Level.H, "us"),
    },
    B.DECLINED: _closed_row(),
    B.CANCELLED: _closed_row(),
    B.CLOSED_WITHOUT_QUOTATION: _closed_row(),
    B.CLOSED_UNSPECIFIED: _closed_row(),
    B.EXCLUDED: {
        Column.RFQ: Cell(B.NEEDS_REVIEW, Level.V, "us", "E1; OPEN V with E2"),
        Column.EXCLUSION: _NONE,
        Column.CLARIFICATION: _NA,
        Column.CUSTOMER_REPLY: Cell(B.NEEDS_REVIEW, Level.V, "us"),
        Column.QUOTE_DESK: Cell(B.NEEDS_REVIEW, Level.V, "us"),
        Column.QUOTE_EMPLOYEE: Cell(B.NEEDS_REVIEW, Level.V, "us"),
        Column.ACCEPTED: Cell(B.NEEDS_REVIEW, Level.V, "us"),
        Column.DECLINED: _NONE,
        Column.CANCELLED: _NONE,
        Column.REVISION: Cell(B.NEEDS_REVIEW, Level.V, "us"),
        Column.EXECUTION: _NONE,
        Column.NO_QUOTE: _NONE,
        Column.AFTER_CLOSE: Cell(None, Level.NONE, None, "re-run intent"),
        Column.HUMAN: Cell(None, Level.H, None, "restore to NEW or OPEN"),
        Column.REOPEN: _NA,
    },
    B.LINKED: {
        **dict.fromkeys(Column, Cell(None, Level.NA, None, "routes to the canonical enquiry")),
        Column.HUMAN: Cell(B.NEW, Level.H, None, "unlink"),
    },
    B.NEEDS_REVIEW: {
        Column.RFQ: Cell(None, Level.NONE, None, "suggestion updated"),
        Column.EXCLUSION: Cell(None, Level.NONE, None, "suggestion updated"),
        Column.CLARIFICATION: Cell(None, Level.NONE, None, "suggestion updated"),
        Column.CUSTOMER_REPLY: _NONE,
        Column.QUOTE_DESK: Cell(B.QUOTED, Level.A, "customer", "E3 only"),
        Column.QUOTE_EMPLOYEE: Cell(None, Level.NONE, None, "suggestion"),
        Column.ACCEPTED: Cell(None, Level.NONE, None, "suggestion"),
        Column.DECLINED: _NONE,
        Column.CANCELLED: _NONE,
        Column.REVISION: _NONE,
        Column.EXECUTION: _NONE,
        Column.NO_QUOTE: Cell(None, Level.NONE, None, "suggestion"),
        Column.AFTER_CLOSE: _NONE,
        Column.HUMAN: _H,
        Column.REOPEN: _NA,
    },
}


def cell(status: BusinessStatus, column: Column) -> Cell:
    return MATRIX[status][column]


# --- §10.3: workflow effects -------------------------------------------------

#: Business targets that mean "closed, or handled outside the desk" (§10.3).
CLOSING_TARGETS: frozenset[BusinessStatus] = frozenset(
    {
        B.ACCEPTED,
        B.DECLINED,
        B.CANCELLED,
        B.CLOSED_WITHOUT_QUOTATION,
        B.EXCLUDED,
        B.LINKED,
    }
)

#: Workflow states from which a closing or employee-QUOTED decision may move the
#: request to RESOLVED, with the conditions §10.3 attaches (checked as gates).
_RESOLVABLE: frozenset[RequestState] = frozenset(
    {
        RequestState.RECEIVED,
        RequestState.EXTRACTED,
        RequestState.NEEDS_INFO,
        RequestState.CLARIFICATION_SENT,
        RequestState.VALIDATED,
        RequestState.NO_ELIGIBLE_RATE,
        RequestState.MANUAL_REVIEW,
    }
)
#: An approval packet is being built or decided: banner only, never an exit.
FORBIDDEN_WORKFLOW: frozenset[RequestState] = frozenset(
    {RequestState.RATE_SELECTED, RequestState.PENDING_APPROVAL}
)


def workflow_effect(
    state: RequestState, target: BusinessStatus, *, employee_quoted: bool
) -> RequestState | None:
    """The §10.3 effect allowed for a decision, before gates. ``None`` means the
    business status changes alone. Every effect returned is an existing legal
    edge (asserted by the matrix test against ``TRANSITIONS``)."""
    if state in FORBIDDEN_WORKFLOW:
        return None
    if state is RequestState.QUOTATION_SENT:
        return {
            B.ACCEPTED: RequestState.ACCEPTED,
            B.DECLINED: RequestState.DECLINED,
            B.CANCELLED: RequestState.RESOLVED,
        }.get(target)
    if state in _RESOLVABLE and (
        target in CLOSING_TARGETS or (target is B.QUOTED and employee_quoted)
    ):
        effect = RequestState.RESOLVED
        assert effect in TRANSITIONS[state]
        return effect
    return None


# --- §10.4: overriding gates -------------------------------------------------


@dataclass(frozen=True, slots=True)
class Gates:
    """Any gate true means no automatic workflow effect, and the business status
    is limited to S or V (§10.4). Each is read from its source of truth."""

    pause: bool = False
    maintenance: bool = False
    approval: bool = False
    delivery: bool = False
    rate_job: bool = False
    conflict: bool = False
    stale: bool = False
    history: bool = False
    mode: bool = True
    ownership: bool = False
    #: §13.7: an unlifted rollback fence, or an older writer nobody has
    #: acknowledged. Blocks automatic decisions only; shadow and suggest run.
    fence: bool = False

    def closed(self) -> tuple[str, ...]:
        """The names of the gates that are set, in table order."""
        return tuple(f"G-{f.name.upper()}" for f in fields(self) if getattr(self, f.name))

    def clear(self) -> bool:
        return not self.closed()

"""What a language model may report about a conversation (plan §6.1, §6.2).

An :class:`Observation` is a structured field read from an email, exactly as
``weight_kg`` is: a claim, the message it is about, and a verbatim span of that
message's current text. It carries no decision. Whether a message is admitted,
linked, excluded or completed is decided by :mod:`.rules`, deterministically,
after :mod:`.evidence` has checked every span (CLAUDE.md, plan §6.4).

Roles are given to the model as facts (:mod:`.roles`); it is never asked who
wrote a message. Every field is defaulted and every model is frozen with
``extra="forbid"``, so a model reply with an unknown key fails the contract
instead of being half-read.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

#: Version of the observation schema and the prompt that asks for it. Any change
#: to the prompt text, the schema or the delimiters bumps it (plan §18.5).
OBSERVATION_PROMPT_VERSION = "m2b-observe-1"


class Role(StrEnum):
    """Who wrote a message, assigned from adapter facts only (plan §7.1)."""

    DESK_SYSTEM = "desk_system"
    VERIFIED_EMPLOYEE = "verified_employee"
    UNVERIFIED_INTERNAL = "unverified_internal"
    AUTOMATED = "automated"
    SUPPLIER = "supplier"
    CUSTOMER = "customer"
    UNKNOWN = "unknown"


class ObservationKind(StrEnum):
    RFQ_REQUEST = "rfq_request"
    RFQ_DETAILS = "rfq_details"
    NEW_SHIPMENT_IN_THREAD = "new_shipment_in_thread"
    QUOTE_GIVEN = "quote_given"
    CLARIFICATION_ASKED = "clarification_asked"
    QUOTE_ACCEPTED = "quote_accepted"
    QUOTE_DECLINED = "quote_declined"
    REQUEST_CANCELLED = "request_cancelled"
    REVISION_REQUESTED = "revision_requested"
    BOOKING_OR_EXECUTION = "booking_or_execution"
    COMPLETION_SIGNAL = "completion_signal"
    SUPPLIER_OFFER = "supplier_offer"
    SUPPLIER_REQUEST = "supplier_request"
    MARKETING_OR_NOTICE = "marketing_or_notice"
    ACKNOWLEDGEMENT = "acknowledgement"
    PROMISE_TO_REVERT = "promise_to_revert"
    QUESTION_TO_US = "question_to_us"
    OTHER = "other"


#: A customer asking us for a price: the kinds that block every exclusion.
RFQ_KINDS = frozenset(
    {
        ObservationKind.RFQ_REQUEST,
        ObservationKind.RFQ_DETAILS,
        ObservationKind.NEW_SHIPMENT_IN_THREAD,
    }
)


class Polarity(StrEnum):
    AFFIRMED = "affirmed"
    NEGATED = "negated"
    HYPOTHETICAL = "hypothetical"
    REPORTED = "reported"


class Observation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: ObservationKind = ObservationKind.OTHER
    polarity: Polarity = Polarity.AFFIRMED
    message_id: str = ""
    span: str = ""
    shipment_ref: int | None = None
    lane: tuple[str, str] | None = None
    amount: tuple[str, str] | None = None
    #: Recorded, never used to decide anything (plan §1.3, §18.1).
    model_confidence: float | None = None


class ObservationSet(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    observations: tuple[Observation, ...] = ()
    language: str | None = None
    prompt_version: str = OBSERVATION_PROMPT_VERSION
    model_id: str = ""
    provider: str | None = None


class MessageView(BaseModel):
    """One message as the model sees it. ``current_text`` has quoted history
    removed (:func:`.text.current_text`); ``context_text``, when present, is
    shown to the model as context that may not be cited."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: str = ""
    role: Role = Role.UNKNOWN
    direction: str = "inbound"
    sent_at: datetime | None = None
    current_text: str = ""
    context_text: str = ""
    attachment_names: tuple[str, ...] = ()
    attachment_kinds: tuple[str, ...] = ()
    #: :func:`.text.current_text` found no cut-off in a long body (§8.2).
    split_uncertain: bool = False


class ConversationView(BaseModel):
    """An ordered conversation within one mailbox (plan §6.1, §16: never more
    than one reconstructed conversation, so nothing leaks across customers)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    messages: tuple[MessageView, ...] = ()
    focus_message_ids: tuple[str, ...] = ()
    anchor_message_id: str | None = None
    #: Messages after this instant may not be cited (V7).
    cutoff: datetime | None = None

    def message(self, message_id: str) -> MessageView | None:
        wanted = normalise_message_id(message_id)
        for view in self.messages:
            if normalise_message_id(view.message_id) == wanted:
                return view
        return None


class Validity(StrEnum):
    VALID = "valid"
    REVIEW_ONLY = "review_only"
    DROPPED = "dropped"


class CheckedObservation(BaseModel):
    """An observation after deterministic validation (plan §6.5)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    observation: Observation = Field(default_factory=Observation)
    validity: Validity = Validity.DROPPED
    reasons: tuple[str, ...] = ()
    #: The role of the cited message's author, from the view (never the model).
    author_role: Role = Role.UNKNOWN


def normalise_message_id(message_id: str) -> str:
    return message_id.strip().strip("<>").strip().casefold()

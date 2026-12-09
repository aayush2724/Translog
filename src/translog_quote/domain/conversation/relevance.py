"""Contextual relevance and meaning checks R1–R8 (plan §6.6).

An excerpt that exists in a message is necessary but not sufficient. These pure
functions decide whether a reading is *about this enquiry*, *addressed the
right way*, *in the right order*, *unconditional*, *from an authorised
participant* and *unambiguous*. Each failure is a fixed reason code. A reading
that fails any check can support at most a suggestion or a review, never an
automatic decision.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from translog_quote.domain.conversation.lexical import corroborates, is_conditional
from translog_quote.domain.conversation.observation import ObservationKind, Role

if TYPE_CHECKING:
    from translog_quote.domain.conversation.reconstruction import (
        ConversationMessage,
        ReconstructedConversation,
    )

_IATA_PAIR = re.compile(r"\b([A-Z]{3})\s*(?:-|–|/|to|>|→)\s*([A-Z]{3})\b")
_CUSTOMER_DECISIONS = frozenset(
    {
        ObservationKind.QUOTE_ACCEPTED,
        ObservationKind.QUOTE_DECLINED,
        ObservationKind.REQUEST_CANCELLED,
    }
)


def _address(value: str) -> str:
    match = re.search(r"<([^<>]+)>", value)
    return (match.group(1) if match else value).strip().casefold()


def r1_conversation(message_id: str, conversation: ReconstructedConversation) -> str | None:
    """R1: the cited message belongs to this enquiry (the reconstructor admits
    only the anchor and messages ``correlate_headers`` places here)."""
    return None if conversation.message(message_id) is not None else "R1_not_in_conversation"


def _codes(value: str | None) -> str | None:
    if not value:
        return None
    match = re.search(r"\b([A-Z]{3})\b", value)
    return match.group(1) if match else None


def r2_shipment(span: str, lane: tuple[str | None, str | None]) -> str | None:
    """R2: a lane named in the span must not contradict the enquiry's lane.

    Only an explicit airport pair (``BOM-FRA``, ``DEL to LHR``) is compared, and
    only when the enquiry's own codes are known. Anything less is no evidence
    either way."""
    origin, destination = (_codes(lane[0]), _codes(lane[1]))
    if origin is None or destination is None:
        return None
    for match in _IATA_PAIR.finditer(span):
        pair = (match.group(1), match.group(2))
        if pair != (origin, destination):
            return "R2_lane_contradicts_enquiry"
    return None


def r3_addressee(message: ConversationMessage, kind: str, client: str) -> str | None:
    """R3: a quotation is addressed to the enquiry's customer; a customer
    decision is sent by the customer (role, assigned from facts, §7.1)."""
    if kind == ObservationKind.QUOTE_GIVEN and _address(client) not in {
        _address(r) for r in message.recipients
    }:
        return "R3_quote_not_to_customer"
    if kind in _CUSTOMER_DECISIONS and message.role is not Role.CUSTOMER:
        return "R3_decision_not_from_customer"
    return None


def r4_bound_quote(
    message: ConversationMessage,
    quotes: tuple[ConversationMessage, ...],
    conversation: ReconstructedConversation,
) -> ConversationMessage | None:
    """R4: the quotation a customer decision chains to.

    The decision must name (In-Reply-To or References) the quote message or a
    later message of the same enquiry. It binds to the **latest quote at or
    before** the latest message it names. ``None`` means unchained: REVIEW."""
    named = [
        m
        for m in conversation.messages
        if m.sent_at is not None
        and any(m.message_id.strip("<>").casefold() == p for p in message.parents())
    ]
    if not named:
        return None
    latest_named = max(named, key=lambda m: m.sent_at)  # type: ignore[arg-type,return-value]
    earlier = [
        q
        for q in quotes
        if q.sent_at is not None
        and latest_named.sent_at is not None
        and q.sent_at <= latest_named.sent_at
    ]
    return max(earlier, key=lambda q: q.sent_at) if earlier else None  # type: ignore[arg-type,return-value]


def r5_meaning(kind: str, span: str) -> str | None:
    """R5: the span holds a cue from the kind's lexicon family."""
    return None if corroborates(kind, span) else "R5_no_lexical_cue"


def r6_conditional(current_text: str) -> str | None:
    """R6: a conditional marker or an open pricing question in the message."""
    return "R6_conditional" if is_conditional(current_text) else None


def r7_authority(message: ConversationMessage) -> str | None:
    """R7: the enquiry's customer or a registry-verified alias (role CUSTOMER).
    An unknown colleague of the customer gets a suggestion only."""
    return None if message.role is Role.CUSTOMER else "R7_unauthorised_participant"


def r8_unique_meaning(kinds: set[str]) -> str | None:
    """R8: one message must not carry two incompatible customer decisions."""
    decisions = kinds & {k.value for k in _CUSTOMER_DECISIONS}
    if len(decisions) > 1:
        return "R8_conflicting_meanings"
    if ObservationKind.QUOTE_ACCEPTED in kinds and ObservationKind.REVISION_REQUESTED in kinds:
        return "R8_conflicting_meanings"
    return None

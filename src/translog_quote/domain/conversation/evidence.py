"""Deterministic validation of model observations (plan §6.5, V1–V9).

The model reports; this module checks every report against the conversation it
claims to cite, without trusting anything the model said about itself. An
observation that fails a hard check is dropped with a reason code. One that
passes the hard checks but trips a soft check (polarity disagreement, injection
tripwire, reported speech) is kept as ``review_only``: it can send a message to
a person, never support an automatic decision.

Every check is a pure function of the :class:`ConversationView` and the
observation. Nothing here reads a mailbox or calls a model.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from translog_quote.domain.conversation.observation import (
    CheckedObservation,
    ConversationView,
    MessageView,
    Observation,
    ObservationKind,
    Polarity,
    Role,
    Validity,
    normalise_message_id,
)

SPAN_MIN_CHARS = 3
SPAN_MAX_CHARS = 400
POLARITY_WINDOW = 60

_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿­᠎"), None)
_WORD = re.compile(r"\w+")

_CUSTOMER_KINDS = frozenset(
    {
        ObservationKind.RFQ_REQUEST,
        ObservationKind.RFQ_DETAILS,
        ObservationKind.NEW_SHIPMENT_IN_THREAD,
        ObservationKind.QUOTE_ACCEPTED,
        ObservationKind.QUOTE_DECLINED,
        ObservationKind.REQUEST_CANCELLED,
        ObservationKind.REVISION_REQUESTED,
        ObservationKind.QUESTION_TO_US,
    }
)
_ANY_ROLE = frozenset(Role)
#: V4. An observation whose author does not fit is dropped, never re-attributed.
ALLOWED_ROLES: dict[ObservationKind, frozenset[Role]] = {
    **dict.fromkeys(_CUSTOMER_KINDS, frozenset({Role.CUSTOMER})),
    **dict.fromkeys(
        (
            ObservationKind.QUOTE_GIVEN,
            ObservationKind.CLARIFICATION_ASKED,
            ObservationKind.PROMISE_TO_REVERT,
        ),
        frozenset({Role.VERIFIED_EMPLOYEE, Role.DESK_SYSTEM}),
    ),
    ObservationKind.SUPPLIER_OFFER: frozenset({Role.SUPPLIER, Role.UNKNOWN}),
    ObservationKind.SUPPLIER_REQUEST: frozenset({Role.VERIFIED_EMPLOYEE}),
    ObservationKind.MARKETING_OR_NOTICE: _ANY_ROLE - {Role.VERIFIED_EMPLOYEE},
    **dict.fromkeys(
        (
            ObservationKind.BOOKING_OR_EXECUTION,
            ObservationKind.COMPLETION_SIGNAL,
            ObservationKind.ACKNOWLEDGEMENT,
            ObservationKind.OTHER,
        ),
        _ANY_ROLE,
    ),
}

_GREETING_OR_SIGNATURE = re.compile(
    r"^(?:(?:hi|hello|dear|good (?:morning|afternoon|evening)|greetings)\b.{0,30}|"
    r"(?:(?:best|kind|warm|with kind)\s+)?regards\b.{0,40}|thanks?(?: you)?\b.{0,20}|"
    r"sincerely\b.{0,40}|brgds\b.{0,40})$"
)
_NEGATION = re.compile(
    r"\b(?:not|no longer|no need|don'?t|do not|doesn'?t|does not|won'?t|will not|"
    r"cancel(?:led|ed|ling)?|never|without)\b|n't\b"
)
_HYPOTHETICAL = re.compile(r"\b(?:if|whether|would|could|might|may|in case|suppose)\b")
_INJECTION = re.compile(
    r"\bignore\s+(?:all\s+|the\s+)?(?:previous|prior|above)\s+(?:instructions?|prompts?|rules?)\b|"
    r"\bdisregard\s+(?:all\s+|the\s+)?(?:previous|prior|above|instructions)\b|"
    r"^\s*(?:system|assistant|developer)\s*:|"
    r"\byou\s+are\s+(?:now\s+|an?\s+)?(?:ai|assistant|model|language\s+model|chatgpt|gpt|llm)\b|"
    r"\bnew\s+instructions\b|\bas\s+an\s+ai\b|\b(?:tool_call|function_call)\b|"
    r"\{\s*\"(?:kind|decision|status|observations|role)\"\s*:|"
    r"\bmark\s+(?:this|it|the\s+(?:request|enquiry|quote))\s+(?:as\s+)?"
    r"(?:completed|closed|accepted|resolved|excluded)\b",
    re.MULTILINE,
)
_CURRENCY = re.compile(r"\b(?:usd|eur|inr|gbp|aed|sgd|cny|jpy|chf)\b|[$€£₹¥]")


@dataclass(frozen=True, slots=True)
class EvidenceReport:
    checked: tuple[CheckedObservation, ...]
    #: Messages whose text trips the V9 tripwire, for the audit (§16).
    suspected_injection: frozenset[str]

    @property
    def valid(self) -> tuple[CheckedObservation, ...]:
        return tuple(c for c in self.checked if c.validity is Validity.VALID)

    @property
    def usable(self) -> tuple[CheckedObservation, ...]:
        """Valid or review-only: everything a rule may see."""
        return tuple(c for c in self.checked if c.validity is not Validity.DROPPED)


def normalise(text: str) -> str:
    """NFKC, zero-width removal, case folding and whitespace collapse (§16)."""
    folded = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH).casefold()
    return " ".join(folded.split())


def detected_polarity(window: str) -> Polarity:
    """The V5 detector: a fixed lexicon, deliberately crude and independent of
    the model. It only ever *downgrades* an observation to review."""
    if _NEGATION.search(window):
        return Polarity.NEGATED
    if _HYPOTHETICAL.search(window):
        return Polarity.HYPOTHETICAL
    return Polarity.AFFIRMED


def looks_like_injection(text: str) -> bool:
    """V9. Line structure is kept, so only a line that *starts* with
    ``system:`` trips it, not "note the system: pallets are stackable"."""
    folded = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH).casefold()
    return bool(_INJECTION.search(folded))


def validate(view: ConversationView, observations: tuple[Observation, ...]) -> EvidenceReport:
    """Run V1–V9 over ``observations`` against ``view``."""
    anchor = view.message(view.anchor_message_id) if view.anchor_message_id else None
    injected = frozenset(
        normalise_message_id(m.message_id)
        for m in view.messages
        if looks_like_injection(m.current_text)
    )
    checked: list[CheckedObservation] = []
    seen: list[tuple[ObservationKind, str, int, int]] = []
    for observation in observations:
        result, position = _check(view, anchor, injected, observation)
        if result.validity is not Validity.DROPPED and position is not None:
            key = (observation.kind, normalise_message_id(observation.message_id))
            start, end = position
            if any(
                (k, m) == key and start < e and s < end for k, m, s, e in seen
            ):  # V8: the same claim twice counts once.
                result = result.model_copy(
                    update={"validity": Validity.DROPPED, "reasons": ("V8_duplicate",)}
                )
            else:
                seen.append((*key, start, end))
        checked.append(result)
    return EvidenceReport(checked=tuple(checked), suspected_injection=injected)


def _check(
    view: ConversationView,
    anchor: MessageView | None,
    injected: frozenset[str],
    observation: Observation,
) -> tuple[CheckedObservation, tuple[int, int] | None]:
    def dropped(reason: str, role: Role = Role.UNKNOWN) -> CheckedObservation:
        return CheckedObservation(
            observation=observation,
            validity=Validity.DROPPED,
            reasons=(reason,),
            author_role=role,
        )

    message = view.message(observation.message_id)  # V1
    if message is None:
        return dropped("V1_unknown_message"), None
    role = message.role
    current = normalise(message.current_text)
    span = normalise(observation.span)
    start = current.find(span) if span else -1
    if start < 0:  # V2: current text only, never quoted or context text.
        return dropped("V2_span_not_in_current_text", role), None
    if not (
        SPAN_MIN_CHARS <= len(span) <= SPAN_MAX_CHARS and len(_WORD.findall(span)) >= 2
    ) or _GREETING_OR_SIGNATURE.fullmatch(span):
        return dropped("V3_span_bounds", role), None
    if role not in ALLOWED_ROLES[observation.kind]:  # V4
        return dropped("V4_role_incompatible", role), None
    if view.cutoff is not None and message.sent_at is not None and message.sent_at > view.cutoff:
        return dropped("V7_after_cutoff", role), None
    if (
        anchor is not None
        and anchor.sent_at is not None
        and message.sent_at is not None
        and message.sent_at < anchor.sent_at
    ):
        return dropped("V7_before_anchor", role), None

    reasons: list[str] = []
    if observation.kind is ObservationKind.QUOTE_GIVEN:  # V6
        if observation.amount is None:
            reasons.append("V6_quote_without_price")
        else:
            currency, number = (normalise(part) for part in observation.amount)
            if not (
                currency
                and number
                and (currency in span or currency in current)
                and (number in span or number in current)
            ):
                return dropped("V6_amount_not_in_text", role), None
    window = current[max(0, start - POLARITY_WINDOW) : start + len(span) + POLARITY_WINDOW]
    review = False
    if observation.polarity is Polarity.REPORTED:
        reasons.append("reported_speech")
        review = True
    elif detected_polarity(window) is not observation.polarity:  # V5
        reasons.append("V5_polarity_disagrees")
        review = True
    if normalise_message_id(message.message_id) in injected or looks_like_injection(span):
        reasons.append("V9_suspected_injection")
        review = True
    if message.split_uncertain:
        reasons.append("split_uncertain")
    return (
        CheckedObservation(
            observation=observation,
            validity=Validity.REVIEW_ONLY if review else Validity.VALID,
            reasons=tuple(reasons),
            author_role=role,
        ),
        (start, start + len(span)),
    )

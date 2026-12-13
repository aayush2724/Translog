"""Deterministic readings of a conversation's current text (plan §6.6 R5, §9.2).

These are the outcome engine's case-agnostic, model-free readings: fixed
lexicons, the same family of detectors the legacy employee-response review uses
(:mod:`.employee_response`), applied to each message's *current* text only
(quoted history removed, §8.2). They serve two purposes:

* **R5 lexical corroboration** of a model observation (§6.6): a validated model
  observation is E2 only when a cue from its kind's lexicon is in the span.
* **The engine's own evidence when no model runs** (mode ``off``, the M3
  evaluation): a lexical reading is evidence class ``E3-text``. Like every
  regex reading in this programme, it may *suggest*, never act on its own
  (:mod:`.outcome_policy`).

A reading carries a verbatim span of the message's current text, so the same
span rules as a model observation apply (V2/V3 by construction). A message that
trips the V9 injection tripwire yields review-only readings. Who wrote a message
is never read from text: the role is an input fact (§7.1).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from translog_quote.domain.conversation.employee_response import first_price, reads_as_quote
from translog_quote.domain.conversation.evidence import (
    POLARITY_WINDOW,
    SPAN_MAX_CHARS,
    detected_polarity,
    looks_like_injection,
)
from translog_quote.domain.conversation.observation import (
    MessageView,
    ObservationKind,
    Polarity,
    Role,
)
from translog_quote.domain.conversation.successor import is_acknowledgement_only

#: Version of the lexicons below. Any change bumps it (plan §18.5).
LEXICON_VERSION = "m3-lexicon-1"

#: Reading kinds that are not observation kinds. The observation schema is
#: frozen at ``m2b-observe-1``; these are deterministic facts only.
NO_QUOTE_RESPONSE = "no_quote_response"
UNVERIFIED_PRICE = "unverified_price"
UNVERIFIED_DECISION = "unverified_decision"

_EMPLOYEE = frozenset({Role.VERIFIED_EMPLOYEE, Role.DESK_SYSTEM})

#: R5 lexicon families, keyed by the observation kind they corroborate.
ACCEPT_CUE = re.compile(
    r"\b(?:we\s+(?:hereby\s+)?(?:accept|approve)|(?:quote|quotation|rates?|offer)\s+(?:is\s+)?"
    r"(?:accepted|approved)|go\s+ahead|please\s+(?:proceed|book|go\s+ahead)|"
    r"kindly\s+(?:proceed|book)|(?:we\s+)?confirm(?:ed)?\s+(?:the\s+|your\s+)?"
    r"(?:booking|quotation|quote|rates?|offer))\b",
    re.I,
)
DECLINE_CUE = re.compile(
    r"\b(?:(?:do|can)\s*not|don'?t|cannot|can'?t|won'?t|will\s+not)\s+"
    r"(?:accept|proceed|go\s+ahead|approve)\b|\bdeclin(?:e|ed|ing)\b|\breject(?:ed)?\b|"
    r"\btoo\s+(?:high|expensive|costly)\b|\bnot\s+(?:acceptable|competitive)\b|"
    r"\b(?:awarded|gave|given|placed)\s+(?:it|the\s+(?:job|shipment|business|order))\s+"
    r"(?:to\s+)?(?:another|other|a\s+different)\b|"
    r"\b(?:went|go|going)\s+with\s+(?:another|a\s+different)\b|"
    r"\bchose\s+(?:another|a\s+different)\b",
    re.I,
)
CANCEL_CUE = re.compile(
    r"\bcancel(?:l?ed|l?ing)?\s+(?:the|this|our|my)\s+(?:request|enquiry|inquiry|shipment|order)\b|"
    r"\b(?:request|enquiry|inquiry|shipment|order)\s+(?:is\s+|has\s+been\s+)?"
    r"(?:cancel(?:l?ed)|withdrawn|not\s+happening)\b|"
    r"\bno\s+longer\s+(?:need|required|requires|going\s+ahead)\b|"
    r"\bwithdraw\s+(?:the|this|our)\s+(?:request|enquiry|inquiry)\b",
    re.I,
)
REVISION_CUE = re.compile(
    r"\b(?:better|revised|lower|best|reduced|improved)\s+(?:rates?|price|pricing|quotation|quote|"
    r"offer)\b|\bsend\s+(?:the|your|a)\s+(?:rates?|quote|quotation)\s+again\b|"
    r"\bre-?quote\b|\b(?:include|add|including)\s+(?:the\s+)?(?:insurance|pick\s*-?up|customs|"
    r"clearance|door\s+delivery)\b|\bcan\s+you\s+(?:reduce|improve|do\s+better|match|revise)\b",
    re.I,
)
EXECUTION_CUE = re.compile(
    r"\b(?:arrange\s+(?:the\s+)?(?:pick\s*-?up|collection)|pick\s*-?up\s+(?:from|at|on)|"
    r"air\s*way\s*bill|awb\b|booking\s+(?:confirmation|number|details)|flight\s+details|"
    r"shipping\s+documents?|commercial\s+invoice|packing\s+list|please\s+book)\b",
    re.I,
)
COMPLETION_CUE = re.compile(
    r"\b(?:has\s+been\s+delivered|was\s+delivered|proof\s+of\s+delivery|pod\s+attached|"
    r"payment\s+(?:done|made|sent|transferred|released)|invoice\s+(?:is\s+)?paid)\b",
    re.I,
)
PROMISE_CUE = re.compile(
    r"\b(?:we\s+will|we'll|will)\s+(?:revert|check\s+and\s+(?:revert|come\s+back)|get\s+back|"
    r"come\s+back|update\s+you|share\s+(?:the\s+)?(?:rates?|quote|quotation))\b|"
    r"\brevert\s+(?:shortly|soon|asap)\b",
    re.I,
)
CLARIFY_CUE = re.compile(
    r"\b(?:please|kindly|pls)\s+(?:confirm|clarify|share|provide|advise|send)\b", re.I
)
NO_QUOTE_CUE = re.compile(
    r"\b(?:unable|not\s+able)\s+to\s+(?:quote|offer|provide\s+(?:a\s+|any\s+)?"
    r"(?:rates?|quote|quotation))\b|"
    r"\bno\s+(?:rates?|space|capacity|uplift)\s+(?:is\s+|are\s+)?(?:available|on\s+offer)\b|"
    r"\b(?:cannot|can'?t|can\s+not)\s+(?:quote|offer\s+(?:rates?|a\s+rate|a\s+quote))\b|"
    r"\bregret\b[^.\n]{0,40}\b(?:unable|cannot|can'?t)\b",
    re.I,
)
QUESTION_CUE = re.compile(
    r"\?|^\s*(?:can|could|would|is|are|do|does|what|when|how|why|which)\b", re.I | re.M
)
#: R6. Words that make an acceptance depend on something still open (Q13).
CONDITION_CUE = re.compile(
    r"\b(?:provided|subject\s+to|on\s+condition|conditional|as\s+long\s+as|only\s+if|if|"
    r"unless|once\s+you|after\s+you\s+confirm|but|however|except|assuming|pending|"
    r"best\s+price|can\s+you\s+reduce)\b|\?",
    re.I,
)

#: Lexicon family per corroborated kind (R5).
LEXICON: dict[str, re.Pattern[str]] = {
    ObservationKind.QUOTE_ACCEPTED: ACCEPT_CUE,
    ObservationKind.QUOTE_DECLINED: DECLINE_CUE,
    ObservationKind.REQUEST_CANCELLED: CANCEL_CUE,
    ObservationKind.REVISION_REQUESTED: REVISION_CUE,
    ObservationKind.BOOKING_OR_EXECUTION: EXECUTION_CUE,
    ObservationKind.COMPLETION_SIGNAL: COMPLETION_CUE,
    ObservationKind.PROMISE_TO_REVERT: PROMISE_CUE,
    ObservationKind.CLARIFICATION_ASKED: CLARIFY_CUE,
    NO_QUOTE_RESPONSE: NO_QUOTE_CUE,
}

_SENTENCE = re.compile(r"[^.!?\n]+[.!?]?")


@dataclass(frozen=True, slots=True)
class Reading:
    """One piece of evidence about one message, from a model or a lexicon.

    ``kind`` is an :class:`ObservationKind` value or one of the module-level
    reading kinds above. ``review_only`` readings may raise review, never
    support a status change.
    """

    kind: str
    message_id: str
    span: str
    source: Literal["model", "lexical"] = "lexical"
    polarity: Polarity = Polarity.AFFIRMED
    amount: tuple[str, str] | None = None
    review_only: bool = False
    reasons: tuple[str, ...] = ()


def sentence_around(text: str, start: int, end: int) -> str:
    """The sentence (or line) of ``text`` holding ``text[start:end]``, bounded to
    the V3 span limits. Always a verbatim slice of ``text``."""
    for match in _SENTENCE.finditer(text):
        if match.start() <= start < match.end():
            sentence = match.group().strip()
            break
    else:
        sentence = text[start:end]
    if len(sentence.split()) < 2:
        sentence = text[max(0, start - 40) : end + 40].strip()
    if len(sentence) > SPAN_MAX_CHARS:
        centre = text[start:end]
        sentence = centre if len(centre) <= SPAN_MAX_CHARS else centre[:SPAN_MAX_CHARS]
    return sentence


def cue_polarity(text: str, start: int, end: int) -> Polarity:
    """The V5 detector on the window around a cue, with the cue itself masked:
    a cancellation cue is not a negation of itself."""
    masked = text[:start] + " " * (end - start) + text[end:]
    window = masked[max(0, start - POLARITY_WINDOW) : end + POLARITY_WINDOW]
    return detected_polarity(window.casefold())


def is_conditional(text: str) -> bool:
    """R6 on a whole current text."""
    return bool(CONDITION_CUE.search(text))


def _reading(
    kind: str,
    view: MessageView,
    match: re.Match[str],
    *,
    injected: bool,
    amount: tuple[str, str] | None = None,
    review_only: bool = False,
) -> Reading:
    text = view.current_text
    polarity = cue_polarity(text, match.start(), match.end())
    reasons: tuple[str, ...] = ("V9_suspected_injection",) if injected else ()
    return Reading(
        kind=kind,
        message_id=view.message_id,
        span=sentence_around(text, match.start(), match.end()),
        polarity=polarity,
        amount=amount,
        review_only=injected or review_only,
        reasons=reasons,
    )


def read_message(view: MessageView) -> tuple[Reading, ...]:
    """Every lexical reading of one message, by its (fact-assigned) role."""
    text = view.current_text
    if not text.strip():
        return ()
    injected = looks_like_injection(text)
    out: list[Reading] = []

    def add(kind: str, pattern: re.Pattern[str]) -> bool:
        match = pattern.search(text)
        if match is None:
            return False
        out.append(_reading(kind, view, match, injected=injected))
        return True

    if view.role in _EMPLOYEE:
        if reads_as_quote(text):
            price = first_price(text)
            assert price is not None  # reads_as_quote requires a price
            match = re.search(re.escape(price[1]), text)
            span_match = match or re.search(r"\S+\s+\S+", text)
            if span_match is not None:
                out.append(
                    _reading(
                        ObservationKind.QUOTE_GIVEN,
                        view,
                        span_match,
                        injected=injected,
                        amount=price,
                    )
                )
        elif not add(NO_QUOTE_RESPONSE, NO_QUOTE_CUE):
            add(ObservationKind.CLARIFICATION_ASKED, CLARIFY_CUE)
        add(ObservationKind.PROMISE_TO_REVERT, PROMISE_CUE)
        if not out and is_acknowledgement_only(text):
            out.append(
                Reading(ObservationKind.ACKNOWLEDGEMENT, view.message_id, text.strip()[:400])
            )
        return tuple(out)

    if view.role is Role.CUSTOMER:
        add(ObservationKind.QUOTE_ACCEPTED, ACCEPT_CUE)
        add(ObservationKind.QUOTE_DECLINED, DECLINE_CUE)
        add(ObservationKind.REQUEST_CANCELLED, CANCEL_CUE)
        add(ObservationKind.REVISION_REQUESTED, REVISION_CUE)
        add(ObservationKind.BOOKING_OR_EXECUTION, EXECUTION_CUE)
        add(ObservationKind.COMPLETION_SIGNAL, COMPLETION_CUE)
        add(ObservationKind.QUESTION_TO_US, QUESTION_CUE)
        if not out and is_acknowledgement_only(text):
            out.append(
                Reading(ObservationKind.ACKNOWLEDGEMENT, view.message_id, text.strip()[:400])
            )
        return tuple(out)

    # Unverified internal, unknown and automated authors: never evidence of a
    # quotation or a customer decision, but never ignorable either (§7.1).
    if view.role in (Role.UNVERIFIED_INTERNAL, Role.UNKNOWN) and reads_as_quote(text):
        price = first_price(text)
        match = re.search(re.escape(price[1]), text) if price else None
        if match is not None:
            out.append(_reading(UNVERIFIED_PRICE, view, match, injected=injected, review_only=True))
    if view.role is Role.UNKNOWN:
        for pattern in (ACCEPT_CUE, DECLINE_CUE, CANCEL_CUE):
            match = pattern.search(text)
            if match is not None:
                out.append(
                    _reading(UNVERIFIED_DECISION, view, match, injected=injected, review_only=True)
                )
                break
    return tuple(out)


def corroborates(kind: str, span: str) -> bool:
    """R5: the span holds a cue from the kind's lexicon family. Kinds without a
    family (a quotation, whose corroboration is V6) are not corroborated here."""
    pattern = LEXICON.get(kind)
    return bool(pattern and pattern.search(span))

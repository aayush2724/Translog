"""Review suggestions from a mailbox-owned conversation. These never settle requests.

Every note begins with ``REVIEW_PREFIX`` and is shown to a person. The note
families that block automatic pricing and delivery (``blocks_automatic_delivery``)
are the ones that say an employee may already have priced the enquiry, or that
the customer has already answered a price. Nothing here completes, excludes or
sends anything.
"""

from __future__ import annotations

import re

from translog_quote.domain.conversation.intent import MailIntent, current_message, quotation_intent
from translog_quote.domain.workflow import RequestState

REVIEW_PREFIX = "Employee conversation review: "

#: The note families that mean "an employee may already have priced this, or the
#: customer has answered a price". Each blocks rate search, clarification
#: approval and quotation approval until a person has looked (G17).
_BLOCKING = ("quotation", "customer")

#: States in which an enquiry can still be priced, asked about or quoted, so an
#: employee's own reply in the conversation matters. Since M2-A this includes
#: the pricing and approval states (G17): the review no longer waits for the
#: rate search or the quotation decision to finish.
REVIEW_STATES: frozenset[RequestState] = frozenset(
    {
        RequestState.RECEIVED,
        RequestState.EXTRACTED,
        RequestState.VALIDATED,
        RequestState.MANUAL_REVIEW,
        RequestState.NEEDS_INFO,
        RequestState.CLARIFICATION_SENT,
        RequestState.RATE_SELECTED,
        RequestState.PENDING_APPROVAL,
        RequestState.NO_ELIGIBLE_RATE,
    }
)


def review_eligible(
    state: RequestState,
    *,
    looks_like_an_enquiry: bool,
    reconciled: bool,
    failure_notice_sent: bool,
) -> bool:
    """Whether the employee-response review should read this conversation.

    The one predicate production and the evaluation replay share. It does not
    depend on the rate-search job, the quotation decision or the automation
    pause: an employee can answer a customer at any of those moments.
    """
    return (
        state in REVIEW_STATES
        and looks_like_an_enquiry
        and not reconciled
        and not failure_notice_sent
    )


def blocks_automatic_delivery(notes: tuple[str, ...]) -> bool:
    """True while a review note says an employee may already have handled the
    pricing, or the customer has answered a price."""
    return any(note.startswith(tuple(REVIEW_PREFIX + b for b in _BLOCKING)) for note in notes)


def prior_quotation_needs_review(notes: tuple[str, ...]) -> bool:
    return blocks_automatic_delivery(notes)


_PRICE = re.compile(r"\b(USD|EUR|INR|GBP|HKD|AED)\s*([0-9][0-9,]*(?:\.[0-9]+)?)", re.I)
_QUOTE_WORDS = re.compile(r"\b(?:quotation|rates?|freight|charges|offer)\b", re.I)
_REVISED = re.compile(r"\b(?:revised|updated|amended|corrected|new|reduced|improved)\b", re.I)
_ACCEPT = re.compile(
    r"\b(?:we (?:have )?(?:accept(?:ed)?|approve(?:d)?) your (?:quote|quotation|rates?)"
    r"|please proceed (?:with (?:the )?)?(?:booking|shipment))\b",
    re.I,
)
#: Words that make an acceptance depend on something still open (Q13).
_CONDITION = re.compile(
    r"\b(?:provided|subject to|on condition|conditional|as long as|only if|if you can|"
    r"if the|once you|but|however|except|assuming|pending)\b|\?",
    re.I,
)
_DECLINE = re.compile(
    r"\b(?:(?:do|can)\s*not|don't|cannot|can't|won't|will not)\s+"
    r"(?:accept|proceed|go ahead|approve)\b|\b(?:declin(?:e|ed|ing)|reject(?:ed)?|"
    r"too (?:high|expensive|costly)|not (?:acceptable|competitive)|"
    r"(?:cancel|cancelled|canceled)\b)",
    re.I,
)
_REPRICE = re.compile(r"\b(?:better|revised|lower)\s+(?:rates?|price|quotation)\b", re.I)


def _prices(text: str) -> frozenset[tuple[str, str]]:
    return frozenset((m[1].upper(), m[2].replace(",", "")) for m in _PRICE.finditer(text))


def _is_quote(text: str) -> bool:
    return (
        bool(_QUOTE_WORDS.search(text))
        and bool(_PRICE.search(text))
        and quotation_intent("", text) is not MailIntent.QUOTATION
    )


def review_response(messages: list[tuple[bool, str]]) -> str | None:
    """One suggestion for a conversation, oldest message first.

    ``messages`` pairs "written by a verified employee" with the message text.
    Only the current text of each message is read: quoted history is ignored,
    so a price the customer quoted back is never mistaken for our quotation.
    """
    result = None
    quoted = False
    prices: frozenset[tuple[str, str]] = frozenset()
    conflict = False
    for employee, body in messages:
        text = current_message(body)
        if employee:
            if _is_quote(text):
                these = _prices(text)
                if quoted and these != prices and not _REVISED.search(text):
                    conflict = True
                revised = quoted and these != prices and bool(_REVISED.search(text))
                quoted = True
                prices = these
                if conflict:
                    result = (
                        "quotations conflict: different prices were sent without saying "
                        "which one replaces the other. Confirm the current quotation with "
                        "the colleagues involved before anything else is sent."
                    )
                elif revised:
                    result = (
                        "quotation found; a later revised quotation replaces an earlier one. "
                        "Verify the current terms and customer decision."
                    )
                else:
                    result = "quotation found. Verify terms and customer decision."
            elif (
                not quoted
                and re.search(
                    r"\b(?:please|kindly|pls)\s+(?:confirm|clarify|share|provide)\b", text, re.I
                )
                and quotation_intent("", text) is not MailIntent.OPERATIONAL
            ):
                result = "clarification may already have been requested. Review before drafting."
            elif result is None and quotation_intent("", text) is MailIntent.OPERATIONAL:
                result = "operational update found. Confirm whether it affects an open quotation."
            elif result is None and re.search(
                r"\b(?:well noted|noted with thanks|we will (?:revert|check))\b", text, re.I
            ):
                result = "acknowledgement found. No quotation or completion established."
            elif result is None:
                result = (
                    "response found. Verify whether it is an acknowledgement, "
                    "operational update or other action."
                )
        elif quoted and not conflict:
            if _DECLINE.search(text):
                result = (
                    "quotation found; the customer appears to decline or object. "
                    "Review before closing or re-quoting."
                )
            elif quotation_intent("", text) is MailIntent.QUOTATION or _REPRICE.search(text):
                result = "customer requested further pricing. Review the existing quotation."
            elif _ACCEPT.search(text) and _CONDITION.search(text):
                result = (
                    "quotation found; the customer's acceptance is conditional or asks a "
                    "question. Resolve the condition before treating it as accepted."
                )
            elif _ACCEPT.search(text):
                result = (
                    "customer appears to accept pricing. Review quotation completion "
                    "separately from shipment execution."
                )
    return REVIEW_PREFIX + result if result else None


def unverified_colleague_note() -> str:
    """A colleague address wrote a price to the customer, but its authentication
    is missing or failed. It may be a real colleague or a forgery, so it is
    uncertainty, not evidence: it blocks automatic delivery until a person checks."""
    return (
        REVIEW_PREFIX + "quotation-like message from a colleague address that failed or "
        "lacked authentication. Confirm with the colleague before relying on it or quoting."
    )


def incomplete_history_note() -> str:
    return (
        REVIEW_PREFIX + "conversation history incomplete: the original enquiry is not in "
        "its Gmail conversation, so earlier replies could not be checked."
    )


def is_quote_text(body: str) -> bool:
    """Whether a message's current text reads as a priced quotation."""
    return _is_quote(current_message(body))


def reads_as_quote(current: str) -> bool:
    """:func:`is_quote_text` for text whose quoted history is already removed."""
    return _is_quote(current)


def first_price(current: str) -> tuple[str, str] | None:
    """The first ``(currency, number)`` the quotation detector reads, as written."""
    match = _PRICE.search(current)
    return (match[1].upper(), match[2]) if match else None


def price_set(current: str) -> frozenset[tuple[str, str]]:
    """Every price the quotation detector reads, normalised for comparison."""
    return _prices(current)


def marks_revision(current: str) -> bool:
    """The text says it revises an earlier quotation."""
    return bool(_REVISED.search(current))

"""Review suggestions from a mailbox-owned conversation. These never settle requests."""

import re

from translog_quote.domain.conversation.intent import MailIntent, current_message, quotation_intent

REVIEW_PREFIX = "Employee conversation review: "


def prior_quotation_needs_review(notes: tuple[str, ...]) -> bool:
    return any(
        note.startswith((REVIEW_PREFIX + "quotation", REVIEW_PREFIX + "customer")) for note in notes
    )


def review_response(messages: list[tuple[bool, str]]) -> str | None:
    result = None
    quoted = False
    for employee, body in messages:
        text = current_message(body)
        if employee:
            if (
                re.search(r"\b(?:quotation|rates?|freight|charges|offer)\b", text, re.I)
                and re.search(r"\b(?:USD|EUR|INR|GBP|HKD|AED)\s*\d", text, re.I)
                and (quotation_intent("", text) is not MailIntent.QUOTATION)
            ):
                quoted = True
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
        elif quoted:
            if quotation_intent("", text) is MailIntent.QUOTATION or re.search(
                r"\b(?:better|revised|lower)\s+(?:rates?|price|quotation)\b", text, re.I
            ):
                result = "customer requested further pricing. Review the existing quotation."
            elif re.search(
                r"\b(?:we (?:have )?(?:accept(?:ed)?|approve(?:d)?) your (?:quote|quotation|rates?)"
                r"|please proceed (?:with (?:the )?)?(?:booking|shipment))\b",
                text,
                re.I,
            ):
                result = (
                    "customer appears to accept pricing. Review quotation completion "
                    "separately from shipment execution."
                )
    return REVIEW_PREFIX + result if result else None

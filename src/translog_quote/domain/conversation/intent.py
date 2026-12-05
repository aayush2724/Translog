"""Conservative quotation intent from the customer's current words.

Quoted correspondence provides context but cannot turn a pickup instruction
into a new request for rates.
"""

from __future__ import annotations

import re
from enum import StrEnum


class MailIntent(StrEnum):
    QUOTATION = "quotation"
    OPERATIONAL = "operational"
    UNCERTAIN = "uncertain"


def current_message(text: str) -> str:
    lines: list[str] = []
    for line in text.splitlines():
        if re.match(
            r"^\s*(?:>|from:|sent:|on\b.*wrote:|"
            r"-+\s*(?:original|forwarded) message|begin forwarded message:)",
            line,
            re.IGNORECASE,
        ):
            break
        if re.fullmatch(
            r"\s*(?:(?:(?:best|warm|kind|with kind|thanks &|thanks and)\s+)?"
            r"regards|sincerely|brgds)[,.!…\s]*",
            line,
            re.IGNORECASE,
        ):
            break
        lines.append(line)
    return "\n".join(lines)


def requests_new_quotation(body: str) -> bool:
    return bool(
        re.search(
            r"\b(?:new|another|separate|different)\s+"
            r"(?:shipment\s+)?(?:enquiry|inquiry|rfq|quotation|quote|rate request)\b|"
            r"\b(?:new|another|separate|different)\s+shipment\b",
            current_message(body),
            re.IGNORECASE,
        )
    )


def quotation_intent(subject: str, body: str) -> MailIntent:
    text = current_message(body)
    # An explicit request in current text wins over operational words elsewhere.
    if re.search(
        r"^\s*rfq\b|\b(?:need|request|require)\s+(?:a\s+)?(?:quote|quotation)\b|"
        r"\b(?:rates?|freight)\s+(?:required|request|please)\b|"
        r"\b(?:please|kindly|pls|plz)\s+(?!(?:find|see|note|refer)\b)(?:\w+\s+){0,3}"
        r"(?:rates?|quotation|quote|freight)\b|"
        r"\b(?:share|provide|advise|send|awaiting)\s+(?:your\s+|the\s+)?"
        r"(?:best\s+)?(?:rates?|quotation|quote)\b|"
        r"\bplease\s+(?:update|advise|provide)\s+(?:your\s+)?best\s+offer\b|"
        r"\barrange\s+to\s+quote\b|"
        r"\b(?:inform|advise|provide|share)\s+(?:us\s+)?(?:the\s+)?"
        r"(?:total\s+)?(?:lump\s+sum\s+)?cost\b|"
        r"\b(?:match|improve)\s+(?:our|the|this|your)\s+(?:target|indication|rate|price)\b",
        text,
        re.IGNORECASE,
    ):
        return MailIntent.QUOTATION
    if re.search(
        r"\b(?:please|kindly|pls)\s+(?:arrange\s+)?"
        r"(?:pick[ -]?up|release|book|cart|dispatch|collect)\b|"
        r"\b(?:booking (?:is )?confirmed|shipment (?:is )?in transit|"
        r"tracking update|release (?:the )?(?:cargo|awb|shipment)|"
        r"share (?:the )?(?:documents|kyc|ad code)|acknowledg(?:ed|ement|ements|ment|ments))\b|"
        r"\b(?:please|pls|kindly)\s+(?:find|note)\s+"
        r"(?:(?:our|the|below|following|updated|best)\s+){0,3}(?:rates?|quotation)\b|"
        r"\b(?:regret (?:unable|cannot)|unable to accept|not acceptable|"
        r"(?:we )?(?:can )?offer (?:inr|usd|eur)|we offer (?:our )?rates|"
        r"rate will be|(?:find (?:our |the )?|our |updated )(?:rates|quotation) (?:below|attached)|"
        r"customer confirmation awaited|"
        r"advise shipment status|go ahead and handover|"
        r"interline invoice|process (?:the )?payment|"
        r"attached (?:the )?(?:invoice|d\.?o\.?|debit note)|"
        r"new air freight service)\b|"
        r"^\s*(?:acknowledgments?|acknowledgements?)\b",
        text,
        re.IGNORECASE,
    ):
        return MailIntent.OPERATIONAL
    if re.fullmatch(r"\s*(?:noted|thanks|thank you)[.!\s]*", text, re.IGNORECASE):
        return MailIntent.OPERATIONAL
    # A reply subject is inherited and cannot establish fresh quotation intent.
    if not re.match(r"^\s*(?:re|fw|fwd)\s*:", subject, re.IGNORECASE) and re.search(
        r"\b(?:quotation|quote|rfq|rates? request|rates? required|rates? please|"
        r"freight rate|(?:air\s+)?freight (?:enquiry|inquiry))\b",
        subject,
        re.IGNORECASE,
    ):
        return MailIntent.QUOTATION
    return MailIntent.UNCERTAIN

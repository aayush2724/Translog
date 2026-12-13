"""One customer message as a reviewer reads it: a view, never a record.

Built on demand by a read-only lookup and held only in a small in-memory cache.
It is never stored, audited or counted; the desk keeps no copy of an email body.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from urllib.parse import quote

#: Why a lookup produced no message. Fixed codes: the desk words each one itself, and no
#: customer text or Gmail error detail ever reaches a reason.
UnavailableReason = Literal[
    "no_message_id",  # the request holds no RFC Message-ID the lookup can search for safely
    "not_found",  # Gmail has no such message in this mailbox (or it is not the same one)
    "ambiguous",  # more than one message matched: refused rather than guessed
    "unreadable",  # the message has no readable text and no attachments
    "mailbox_mismatch",  # the authorised Gmail account is not this mailbox
    "auth",  # Gmail refused the mailbox's credentials
    "gmail_unavailable",  # Gmail could not be reached or answered with an error
    "unsupported",  # this mailbox source cannot look a message up
]

#: An RFC 5322 Message-ID narrowed to characters that are inert inside a Gmail search term.
#: Anything else is not searched for: an unusual id is reported unavailable, never quoted in.
_SAFE_MESSAGE_ID = re.compile(r"^<[A-Za-z0-9!#$%&*+/=?^_`~.@-]{1,300}>$")

BODY_LIMIT_CHARS = 50_000

_GMAIL_ID = re.compile(r"^[A-Za-z0-9_-]+$")


def is_searchable_message_id(message_id: str) -> bool:
    return bool(_SAFE_MESSAGE_ID.fullmatch(message_id))


def gmail_search_url(mailbox_address: str, message_id: str) -> str | None:
    """A Gmail search for one Message-ID, opened as this mailbox. None for an id not vetted above.

    It reveals nothing and works only for someone already signed in to that mailbox."""
    if not mailbox_address or not is_searchable_message_id(message_id):
        return None
    term = quote(f"rfc822msgid:{message_id[1:-1]}", safe="")
    return (
        f"https://mail.google.com/mail/?authuser={quote(mailbox_address, safe='@')}#search/{term}"
    )


def gmail_message_url(mailbox_address: str, gmail_id: str) -> str | None:
    """A direct link to one message of this mailbox. Built only from the id Gmail itself returned
    for the lookup of this mailbox, and only if it is a plain Gmail id."""
    if not mailbox_address or not _GMAIL_ID.fullmatch(gmail_id):
        return None
    return (
        f"https://mail.google.com/mail/?authuser={quote(mailbox_address, safe='@')}#all/{gmail_id}"
    )


@dataclass(frozen=True, slots=True)
class OriginalMessage:
    found: bool
    reason: UnavailableReason | None = None
    from_address: str = ""
    subject: str = ""
    received_at: datetime | None = None
    body_text: str = ""
    body_truncated: bool = False
    attachments: tuple[str, ...] = ()
    gmail_url: str | None = None
    gmail_search_url: str | None = None

    @classmethod
    def unavailable(
        cls, reason: UnavailableReason, *, search_url: str | None = None
    ) -> "OriginalMessage":
        return cls(found=False, reason=reason, gmail_search_url=search_url)

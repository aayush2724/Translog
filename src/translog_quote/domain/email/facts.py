"""Facts a mail adapter observed about one inbound message, beside ``RawEmail``.

``RawEmail`` is persisted inside draft snapshots under ``extra="forbid"``, and the
rollback reader (c10d3b2) loads those snapshots, so it cannot gain a field
(plan §13, G7). What the adapter saw that the message model cannot carry
travels here instead: it is handed to the router for one routing decision and
is never stored.

Nothing here is interpreted by a model, and nothing is executed. An attachment
is described, and at most a bounded amount of *plain text* is decoded from it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

AttachmentStatus = Literal["read", "unsupported", "too_large", "unreadable", "not_fetched"]

#: Control, format and bidirectional characters that could disguise a file name
#: on the desk (for example a right-to-left override hiding ``.exe``).
_UNSAFE = re.compile(r"[\x00-\x1f\x7f-\x9f​-‏‪-‮⁦-⁩﻿]")
_NAME_MAX = 80


def safe_filename(name: str) -> str:
    """A file name fit to show a person: no control or bidi characters, bounded."""
    cleaned = _UNSAFE.sub("", name).strip() or "unnamed attachment"
    return cleaned if len(cleaned) <= _NAME_MAX else cleaned[: _NAME_MAX - 1] + "…"


def safe_header_text(value: str, limit: int = 200) -> str:
    """Sender-controlled header text (a Message-ID, an In-Reply-To) fit to store
    in a note and show a person: no control or bidi characters, bounded."""
    cleaned = _UNSAFE.sub("", value).strip()
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "…"


@dataclass(frozen=True, slots=True)
class AttachmentInfo:
    name: str
    mime: str
    size: int
    status: AttachmentStatus
    text: str = ""
    """Decoded plain text, bounded by the adapter. Empty unless ``status == "read"``."""

    def describe(self) -> str:
        kb = max(1, round(self.size / 1024)) if self.size else 0
        size = f", {kb} KB" if kb else ""
        reason = {
            "read": "text read",
            "unsupported": "not read: this file type is not inspected automatically",
            "too_large": "not read: larger than the inspection limit",
            "unreadable": "not read: the content could not be decoded",
            "not_fetched": "not read: over the per-message inspection limit",
        }[self.status]
        return f"{safe_filename(self.name)} ({safe_header_text(self.mime, 60)}{size}; {reason})"


@dataclass(frozen=True, slots=True)
class InboundFacts:
    attachments: tuple[AttachmentInfo, ...] = ()
    """Files the sender attached. Inline images (signature logos, pictures in
    the body) are not attachments and are not listed."""
    auto_submitted: bool = False
    """The message says it was generated automatically (RFC 3834
    ``Auto-Submitted``, ``X-Autoreply``, ``Precedence: auto_reply``): an
    out-of-office or other robot reply, not a person writing."""
    # Identity facts for the candidate intent engine (M2-B, plan §7.1). Read
    # from headers the adapter already fetched; never stored, never used by
    # the default (mode ``off``) routing.
    labels: tuple[str, ...] = ()
    """Gmail labels of the message in *this* mailbox's account."""
    authentication_results: str = ""
    """The first ``Authentication-Results`` header (Gmail's own), or ``""``."""
    desk_header: bool = False
    """The message carries the desk's ``x-translog-request-id`` header."""

    @property
    def has_attachments(self) -> bool:
        return bool(self.attachments)

    @property
    def unread_attachments(self) -> tuple[AttachmentInfo, ...]:
        return tuple(a for a in self.attachments if a.status != "read")

    def describe_attachments(self) -> str:
        return "; ".join(a.describe() for a in self.attachments)


NO_FACTS = InboundFacts()

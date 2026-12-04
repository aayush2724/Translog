"""Inbound and outbound message types."""

from __future__ import annotations

import ipaddress
import re
from datetime import datetime
from email.errors import HeaderParseError
from email.headerregistry import Address

from pydantic import BaseModel, ConfigDict, field_validator

_DOMAIN_LABEL = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def validate_email_address(value: str) -> str:
    """Return a bare, syntactically valid mailbox address or raise ValueError.

    HeaderRegistry enforces addr-spec structure; the checks here add mailbox,
    domain-label, and length limits without a new runtime dependency.
    """
    candidate = value.strip()
    if not candidate or len(candidate.encode("utf-8")) > 254:
        raise ValueError("Invalid mailbox address")
    try:
        parsed = Address(addr_spec=candidate)
    except (HeaderParseError, TypeError, ValueError):
        raise ValueError("Invalid mailbox address") from None
    local = parsed.username
    domain = parsed.domain
    if not local or not domain or len(local.encode("utf-8")) > 64:
        raise ValueError("Invalid mailbox address")
    if domain.startswith("[") and domain.endswith("]"):
        literal = domain[1:-1]
        if literal.lower().startswith("ipv6:"):
            literal = literal[5:]
        try:
            ipaddress.ip_address(literal)
        except ValueError:
            raise ValueError("Invalid mailbox address") from None
        ascii_domain = domain
    else:
        try:
            ascii_domain = domain.encode("idna").decode("ascii")
        except UnicodeError:
            raise ValueError("Invalid mailbox address") from None
        if len(ascii_domain) > 253 or any(
            not _DOMAIN_LABEL.fullmatch(label) or len(label) > 63
            for label in ascii_domain.split(".")
        ):
            raise ValueError("Invalid mailbox address")
    if len(local.encode("utf-8")) + 1 + len(ascii_domain.encode("ascii")) > 254:
        raise ValueError("Invalid mailbox address")
    return parsed.addr_spec


class RawEmail(BaseModel):
    """One inbound message, as received. Understood as mail, not as cargo.

    ``in_reply_to`` and ``references`` are RFC 5322 headers and carry the thread
    correlation this system relies on (AMB-11). Subject matching alone would be
    unsafe here: in the reference thread the subject accumulated four concatenated
    titles across three days.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: str
    from_address: str
    subject: str
    body_text: str
    received_at: datetime
    in_reply_to: str | None = None
    references: tuple[str, ...] = ()


class OutboundMessage(BaseModel):
    """One message we send — a clarification or a quotation.

    Composed deterministically from templates. Outbound copy is customer-facing and
    must be reviewable, diffable and identical across runs, so no model writes it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: str | None = None
    to_address: str
    subject: str
    body_text: str
    html_body: str | None = None
    """An optional HTML rendering of the same message, sent as a
    ``multipart/alternative`` beside ``body_text``. ``None`` sends plain text
    only, exactly as before. The plain ``body_text`` is always present as the
    fallback a text-only client shows, so the two must say the same thing."""
    in_reply_to: str | None = None

    @field_validator("to_address")
    @classmethod
    def valid_recipient(cls, value: str) -> str:
        return validate_email_address(value)

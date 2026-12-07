"""Deterministic redaction for conversation cases (plan §17.2).

Built for the authorised real-data workflow (§17.6) and, until that exists,
tested only on synthetic cases. It runs locally and needs no network.

Identifiers are replaced by keyed pseudonyms: HMAC-SHA256 under a secret the
operator holds outside the repository. The same address maps to the same
pseudonym everywhere in a dataset, so thread structure, sender roles and the
employee registry survive. Domains are pseudonymised separately from local
parts, so "same organisation" is still visible. The mailbox's own domain is kept
as the fixed ``translog.example``, because roles depend on it.

Kept, because labels depend on them: freight terms, airport codes, weights,
dimensions and prices. Removed: e-mail addresses, Message-IDs, phone numbers,
URLs, air waybill numbers, attachment file names and every name in the
caller-supplied list. Person names cannot be found reliably by pattern, so the
operator supplies them (for example from signatures and the address book), and
``residual_findings`` plus the 10% human spot-check catch what remains.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from typing import TYPE_CHECKING

from translog_quote.evaluation.conversation.schema import ConversationCase

if TYPE_CHECKING:
    from collections.abc import Iterable

REDACTION_VERSION = "1.0.0"

_EMAIL = re.compile(r"(?<![\w.+-])([\w.+-]+)@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
_MESSAGE_ID = re.compile(r"<([^<>@\s]+)@([^<>\s]+)>")
_PHONE = re.compile(r"(?<!\w)\+?\d[\d ()./-]{7,}\d(?!\w)")
_URL = re.compile(r"\bhttps?://\S+|\bwww\.\S+", re.IGNORECASE)
_AWB = re.compile(r"\b\d{3}[- ]?\d{8}\b")


class Redactor:
    def __init__(self, secret: bytes, *, mailbox_domain: str, names: Iterable[str] = ()) -> None:
        if len(secret) < 16:
            raise ValueError("the redaction secret must be at least 16 bytes")
        self._secret = secret
        self._mailbox_domain = mailbox_domain.casefold()
        ordered = sorted({n.strip() for n in names if n.strip()}, key=len, reverse=True)
        self._names = (
            re.compile("|".join(rf"\b{re.escape(n)}\b" for n in ordered), re.IGNORECASE)
            if ordered
            else None
        )

    def _token(self, kind: str, value: str) -> str:
        digest = hmac.new(self._secret, f"{kind}:{value.casefold()}".encode(), hashlib.sha256)
        return digest.hexdigest()[:10]

    def domain(self, domain: str) -> str:
        if domain.casefold() == self._mailbox_domain:
            return "translog.example"
        return f"org-{self._token('domain', domain)}.example"

    def address(self, address: str) -> str:
        local, _, domain = address.strip().rpartition("@")
        if not local:
            return f"party-{self._token('bare', address)}@unknown.example"
        return f"p-{self._token('local', address)}@{self.domain(domain)}"

    def message_id(self, value: str) -> str:
        if not value.startswith("<"):
            return value  # a fixture key, not an identifier
        return f"<m-{self._token('mid', value)}@redacted.example>"

    def text(self, text: str) -> str:
        text = _MESSAGE_ID.sub(lambda m: self.message_id(m.group(0)), text)
        text = _URL.sub("[url]", text)
        text = _EMAIL.sub(lambda m: self.address(m.group(0)), text)
        text = _AWB.sub("[awb]", text)
        text = _PHONE.sub(_phone, text)
        if self._names is not None:
            text = self._names.sub("[name]", text)
        return text

    def case(self, case: ConversationCase) -> ConversationCase:
        """A redacted copy. Expected outcomes, timing, Gmail labels and structure are unchanged."""
        messages = []
        for index, m in enumerate(case.messages):
            messages.append(
                m.model_copy(
                    update={
                        "message_id": self.message_id(m.message_id),
                        "sender": self.address(m.sender),
                        "to": tuple(self.address(a) for a in m.to),
                        "cc": tuple(self.address(a) for a in m.cc),
                        "subject": self.text(m.subject),
                        "body": self.text(m.body),
                        "in_reply_to": None
                        if m.in_reply_to is None
                        else self.message_id(m.in_reply_to),
                        "references": tuple(self.message_id(r) for r in m.references),
                        "authentication_results": tuple(
                            self._auth(a) for a in m.authentication_results
                        ),
                        "attachments": tuple(
                            a.model_copy(
                                update={"name": f"attachment-{index}-{n}{_suffix(a.name)}"}
                            )
                            for n, a in enumerate(m.attachments)
                        ),
                    }
                )
            )
        mailbox = case.mailbox.model_copy(
            update={
                "address": self.address(case.mailbox.address),
                "employee_registry": {
                    self.address(k): self.domain(v)
                    for k, v in case.mailbox.employee_registry.items()
                },
                "company_domains": tuple(self.domain(d) for d in case.mailbox.company_domains),
            }
        )
        redacted = case.model_copy(update={"messages": tuple(messages), "mailbox": mailbox})
        # Re-validate: redaction must not break a single cross-reference.
        return ConversationCase.model_validate(redacted.model_dump(by_alias=True))

    def _auth(self, header: str) -> str:
        return re.sub(
            r"(header\.(?:from|i)=@?)([A-Za-z0-9.-]+)",
            lambda m: m.group(1) + self.domain(m.group(2)),
            header,
        )


def _phone(match: re.Match[str]) -> str:
    """A phone number has at least nine digits; a date such as 2026-09-10 has eight."""
    digits = sum(ch.isdigit() for ch in match.group(0))
    return "[phone]" if digits >= 9 else match.group(0)


def _suffix(name: str) -> str:
    dot = name.rfind(".")
    suffix = name[dot:] if dot > 0 else ""
    return suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,5}", suffix) else ""


def residual_findings(case: ConversationCase, *, allowed_domains: Iterable[str]) -> list[str]:
    """Anything in a redacted case that still looks like personal data."""
    allowed = {d.casefold() for d in allowed_domains}
    findings = []
    for m in case.messages:
        for where, value in (("subject", m.subject), ("body", m.body)):
            for match in _EMAIL.finditer(value):
                if match.group(2).casefold() not in allowed and not match.group(2).endswith(
                    ".example"
                ):
                    findings.append(f"{case.case_id}/{m.key} {where}: address")
            if any(_phone(p) != p.group(0) for p in _PHONE.finditer(value)):
                findings.append(f"{case.case_id}/{m.key} {where}: phone-like number")
            if _URL.search(value):
                findings.append(f"{case.case_id}/{m.key} {where}: url")
    return findings

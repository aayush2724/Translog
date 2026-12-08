"""M2-B: deterministic roles (plan §7.1) and the §7.4 authentication cases.

The domain check must agree with the Gmail adapter's ``_verified_employee_inbox``
on every header set, because mode ``off`` still uses the adapter's copy.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from translog_quote.adapters.email.gmail import GmailEmailSource, _header_map
from translog_quote.domain.conversation.observation import Role
from translog_quote.domain.conversation.roles import (
    IdentityRegistry,
    MessageFacts,
    assign_role,
    verified_inbox,
)

COLLEAGUE = "ravi@forwarder.test"
REGISTRY = IdentityRegistry(
    employees={COLLEAGUE: "forwarder.test"},
    company_domains=frozenset({"forwarder.test"}),
    automated_senders=frozenset({"alerts@carrier.test"}),
)
GOOD_DMARC = "mx.google.com; dkim=fail; spf=pass; dmarc=pass (p=NONE) header.from=forwarder.test"
GOOD_DKIM = "mx.google.com; dkim=pass header.i=@forwarder.test header.s=g1; dmarc=fail"
FORGED = "mx.google.com; dkim=pass header.i=@forwarder.test; dmarc=pass header.from=forwarder.test"


def _headers(
    sender: str, *authentication: str, extra: dict[str, str] | None = None
) -> list[dict[str, str]]:
    rows = [{"name": "From", "value": sender}]
    rows += [{"name": "Authentication-Results", "value": a} for a in authentication]
    rows += [{"name": k, "value": v} for k, v in (extra or {}).items()]
    return rows


SPOOF_CASES: list[tuple[str, list[dict[str, str]], tuple[str, ...], bool]] = [
    ("dmarc pass", _headers(COLLEAGUE, GOOD_DMARC), ("INBOX",), True),
    ("dkim pass at signer", _headers(COLLEAGUE, GOOD_DKIM), ("INBOX",), True),
    # Forged From: the address is the colleague's but Gmail saw a failure.
    (
        "forged from",
        _headers(
            COLLEAGUE, "mx.google.com; dkim=none; spf=fail; dmarc=fail header.from=forwarder.test"
        ),
        ("INBOX",),
        False,
    ),
    # The sender's own copy sits *below* Gmail's: the first one wins.
    (
        "duplicated header, forgery lower",
        _headers(COLLEAGUE, "mx.google.com; dmarc=fail header.from=forwarder.test", FORGED),
        ("INBOX",),
        False,
    ),
    (
        "forgery not from gmail",
        _headers(COLLEAGUE, "evil.test; " + FORGED.removeprefix("mx.google.com; ")),
        ("INBOX",),
        False,
    ),
    (
        "dmarc fail",
        _headers(COLLEAGUE, "mx.google.com; dmarc=fail header.from=forwarder.test"),
        ("INBOX",),
        False,
    ),
    (
        "spf only",
        _headers(COLLEAGUE, "mx.google.com; spf=pass smtp.mailfrom=forwarder.test"),
        ("INBOX",),
        False,
    ),
    ("missing header", _headers(COLLEAGUE), ("INBOX",), False),
    (
        "dmarc for another domain",
        _headers(COLLEAGUE, "mx.google.com; dmarc=pass header.from=other.test"),
        ("INBOX",),
        False,
    ),
    ("unregistered colleague", _headers("anna@forwarder.test", GOOD_DMARC), ("INBOX",), False),
    ("not in inbox", _headers(COLLEAGUE, GOOD_DMARC), ("CATEGORY_UPDATES",), False),
]


@pytest.mark.parametrize(
    ("name", "headers", "labels", "verified"), SPOOF_CASES, ids=[c[0] for c in SPOOF_CASES]
)
def test_domain_and_adapter_checks_agree_on_every_header_set(
    name: str, headers: list[dict[str, str]], labels: tuple[str, ...], verified: bool
) -> None:
    mapped = _header_map({"headers": headers})
    sender = mapped["from"]
    adapter: Any = SimpleNamespace(_employee_review_addresses=REGISTRY.employees)
    by_adapter = GmailEmailSource._verified_employee_inbox(adapter, sender, mapped, list(labels))
    by_domain = verified_inbox(
        sender, mapped.get("authentication-results", ""), labels, REGISTRY.employees
    )
    assert by_adapter is by_domain is verified, name


def _role(sender: str, **facts: Any) -> Role:
    return assign_role(MessageFacts(sender=sender, **facts), REGISTRY)


def test_a_forged_from_on_inbound_mail_is_only_unverified_internal() -> None:
    assert _role(COLLEAGUE, labels=("INBOX",), authentication_results="") is (
        Role.UNVERIFIED_INTERNAL
    )


def test_a_body_claim_of_identity_changes_nothing() -> None:
    # Roles take no body at all: there is nowhere to put "this is Ravi from sales".
    assert "body" not in MessageFacts.__dataclass_fields__
    assert _role("Ravi from sales <x@customer.test>") is Role.CUSTOMER


def test_role_order() -> None:
    assert _role("desk@forwarder.test", labels=("SENT",), desk_header=True) is Role.DESK_SYSTEM
    assert _role("desk@forwarder.test", labels=("SENT",), in_sent_ledger=True) is Role.DESK_SYSTEM
    # A desk header on inbound mail is ignored (§7.4 point 3).
    assert _role("x@customer.test", labels=("INBOX",), desk_header=True) is Role.CUSTOMER
    assert _role("anyone@forwarder.test", labels=("SENT",)) is Role.VERIFIED_EMPLOYEE
    assert (
        _role(f"Ravi <{COLLEAGUE}>", labels=("INBOX",), authentication_results=GOOD_DMARC)
        is Role.VERIFIED_EMPLOYEE
    )
    assert _role("noreply@carrier.test", automated=True) is Role.AUTOMATED
    assert _role("alerts@carrier.test") is Role.AUTOMATED
    # An unverified internal address is never treated as automated or customer.
    assert _role("ops@forwarder.test", automated=True) is Role.UNVERIFIED_INTERNAL


def test_on_a_linked_enquiry_a_stranger_is_unknown() -> None:
    def role(sender: str, copied: frozenset[str] = frozenset()) -> Role:
        return assign_role(
            MessageFacts(sender=sender),
            REGISTRY,
            enquiry_client="Buyer <buyer@customer.test>",
            anchor_copied=copied,
        )

    assert role("BUYER@customer.test") is Role.CUSTOMER
    assert role("boss@customer.test", frozenset({"boss@customer.test"})) is Role.CUSTOMER
    assert role("boss@customer.test") is Role.UNKNOWN
    # Copied in, but from another organisation.
    assert role("agent@other.test", frozenset({"agent@other.test"})) is Role.UNKNOWN


def test_gmail_facts_carry_labels_and_only_the_first_authentication_header() -> None:
    source: Any = SimpleNamespace(_budget_spent=lambda: False)
    full = {
        "labelIds": ["INBOX", "UNREAD"],
        "payload": {
            "headers": _headers(
                COLLEAGUE,
                "mx.google.com; dmarc=fail",
                FORGED,
                extra={"X-Translog-Request-Id": "R-1"},
            ),
            "parts": [],
        },
    }
    facts = GmailEmailSource._inbound_facts(source, "g1", full)
    assert facts.labels == ("INBOX", "UNREAD")
    assert facts.authentication_results == "mx.google.com; dmarc=fail"
    assert facts.desk_header

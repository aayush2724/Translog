"""Who wrote a message, from adapter facts only (plan §7.1, §7.4).

Never from the body, a display name or a signature: "this is Ravi from sales"
proves nothing. The facts are what the mail adapter read from headers it
already fetched: the From address, the labels in *this* mailbox's account, the
first ``Authentication-Results`` header (Gmail prepends its own, and the
adapter keeps the first occurrence, so a sender-written copy lower down cannot
win), the desk's own request header and the delivery ledger.

:func:`verified_inbox` is the same check as the Gmail adapter's
``_verified_employee_inbox``; a test feeds both the same headers. The adapter's
copy is left in place because every mode-``off`` path still uses it.

``supplier`` is a role a counterparty takes *within one conversation* (Q6). It
needs a correlated rate request from a verified employee, which only the
conversation reconstructor (M3) can see, so :func:`assign_role` never returns
it: an external sender is ``customer`` or ``unknown`` here, and a supplier
offer from one of them fails V4 and cannot support an exclusion. That is the
conservative direction.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from translog_quote.domain.conversation.observation import Role


@dataclass(frozen=True, slots=True)
class IdentityRegistry:
    """Configured identities, never inferred (plan §7.1)."""

    #: Registered colleague address -> the DKIM signer domain for it.
    employees: dict[str, str] = field(default_factory=dict)
    company_domains: frozenset[str] = frozenset()
    #: Reviewed automated senders (configured data): addresses or ``@domain``.
    automated_senders: frozenset[str] = frozenset()
    #: Counterparty address or ``@domain`` -> organisation id (Q6): one
    #: organisation's addresses are the same counterparty. Never a fixed role.
    aliases: dict[str, str] = field(default_factory=dict)

    def organisation_of(self, address: str) -> str | None:
        address = address.casefold()
        return self.aliases.get(address) or self.aliases.get("@" + address.rpartition("@")[2])


@dataclass(frozen=True, slots=True)
class MessageFacts:
    sender: str
    labels: tuple[str, ...] = ()
    #: The *first* ``Authentication-Results`` header, or ``""``.
    authentication_results: str = ""
    #: The message carries the desk's ``x-translog-request-id`` header.
    desk_header: bool = False
    #: The Gmail id is in the desk's ``sent_by_us`` delivery ledger.
    in_sent_ledger: bool = False
    #: The existing automated-sender or shipment-status checks matched.
    automated: bool = False


def _address(sender: str) -> str:
    match = re.search(r"<([^<>]+)>", sender)
    return (match.group(1) if match else sender).strip().casefold()


def verified_inbox(
    sender: str, authentication: str, labels: tuple[str, ...], employees: dict[str, str]
) -> bool:
    """An INBOX copy from a registered colleague that Gmail authenticated:
    ``mx.google.com`` first, then DMARC pass for the From domain or DKIM pass
    at the registered signer. SPF alone, ARC and ``Received`` are not trusted."""
    if "INBOX" not in labels or sender not in employees:
        return False
    if not authentication.casefold().startswith("mx.google.com;"):
        return False
    domain = re.escape(sender.rpartition("@")[2])
    signer = re.escape(employees[sender])
    return bool(
        re.search(rf"\bdmarc=pass\b[^;]*\bheader\.from={domain}(?:[;\s]|$)", authentication, re.I)
        or re.search(
            rf"\bdkim=pass\b[^;]*\bheader\.i=[^@;\s]*@{signer}(?:[;\s]|$)", authentication, re.I
        )
    )


def assign_role(
    facts: MessageFacts,
    registry: IdentityRegistry,
    *,
    enquiry_client: str | None = None,
    anchor_copied: frozenset[str] = frozenset(),
) -> Role:
    """The §7.1 order. ``enquiry_client`` and ``anchor_copied`` are given for a
    message linked to an enquiry: another external address is then
    ``unknown`` unless the anchor copied it or it shares the client's domain."""
    sender = _address(facts.sender)
    sent_here = "SENT" in facts.labels
    if sent_here and (facts.desk_header or facts.in_sent_ledger):
        # A desk header on inbound mail is ignored (§7.4 point 3).
        return Role.DESK_SYSTEM
    if sent_here or verified_inbox(
        sender, facts.authentication_results, facts.labels, registry.employees
    ):
        return Role.VERIFIED_EMPLOYEE
    domain = sender.rpartition("@")[2]
    if domain in registry.company_domains:
        return Role.UNVERIFIED_INTERNAL
    if (
        facts.automated
        or sender in registry.automated_senders
        or "@" + domain in registry.automated_senders
    ):
        return Role.AUTOMATED
    if enquiry_client is None:
        return Role.CUSTOMER
    client = _address(enquiry_client)
    organisation = registry.organisation_of(sender)
    if organisation is not None and organisation == registry.organisation_of(client):
        # A registered alias of the client's own organisation (Q6).
        return Role.CUSTOMER
    if sender == client or (
        sender in {_address(a) for a in anchor_copied} and domain == client.rpartition("@")[2]
    ):
        return Role.CUSTOMER
    return Role.UNKNOWN

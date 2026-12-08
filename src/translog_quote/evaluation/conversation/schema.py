"""Versioned schema for labelled conversation evaluation cases.

One case is one mailbox conversation: every message (Inbox and Sent) in time
order, the deterministic facts a Gmail read supplies (labels, authentication
results, attachments), a stub of what the extraction model would return for
each customer message, and the **expected outcomes**.

Labels say who wrote them (``Provenance.label_source``). Synthetic cases are
labelled by construction by their author. That is *not* independent human
review, and the reports say so. Real-data cases may only enter with
``kind = "authorized_redacted"`` after the company authorisation and labelling
workflow in ``docs/conversation-intelligence-plan.md`` §17.6.

Every model is frozen with ``extra="forbid"``, so a typo in a fixture fails
loudly instead of silently dropping a label.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

#: Bump on any incompatible change to these models. Loaders refuse other versions.
DATASET_SCHEMA_VERSION = 1

BusinessStatus = Literal[
    "NEW",
    "OPEN",
    "AWAITING_CUSTOMER",
    "QUOTED",
    "ACCEPTED",
    "DECLINED",
    "CANCELLED",
    "CLOSED_WITHOUT_QUOTATION",
    "EXCLUDED",
    "LINKED",
    "NEEDS_REVIEW",
]
Owner = Literal["us", "customer", "none", "unknown"]
Freight = Literal["air", "sea", "domestic"]
ExclusionCategory = Literal[
    "automated",
    "carrier_status",
    "supplier_offer",
    "supplier_response",
    "operational",
    "marketing",
    "internal",
    "acknowledgement_only",
]
Intake = Literal["new_rfq", "new_rfq_in_thread", "followup", "exclude", "review"]
"""What should happen to one inbound message at intake.

``review`` means a person deciding is the *correct* outcome (for example
headers that place a reply in two enquiries). Abstaining there is not an error.
"""


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)


class Provenance(_Frozen):
    kind: Literal["synthetic", "authorized_redacted"]
    author: str = Field(min_length=1)
    label_source: Literal["author_specified_synthetic", "human_single", "human_double_adjudicated"]
    defect_refs: tuple[str, ...] = ()
    """Gap ids (G1…G14 in the plan) or production-defect ids this case guards."""
    notes: str = ""

    @model_validator(mode="after")
    def _synthetic_is_never_human_review(self) -> Provenance:
        if self.kind == "synthetic" and self.label_source != "author_specified_synthetic":
            raise ValueError("A synthetic case cannot claim human labelling")
        if self.kind == "authorized_redacted" and self.label_source == "author_specified_synthetic":
            raise ValueError("A real-data case needs recorded human labels")
        return self


class Attachment(_Frozen):
    name: str
    mime: str
    size: int = 0
    readable: bool = True
    content: str | None = None
    """Additive (M2-A, development fixtures): text the offline transport serves
    for this attachment. ``None`` serves nothing, as for every locked case."""


class Mailbox(_Frozen):
    account: str = Field(pattern=r"^[a-p]$")
    address: str
    employee_registry: dict[str, str] = {}
    """Verified colleague address -> expected DKIM signing domain (§7.4)."""
    company_domains: tuple[str, ...] = ()


class FixtureMessage(_Frozen):
    key: str = Field(pattern=r"^[a-z0-9_]+$")
    message_id: str = Field(pattern=r"^<[^<>\s]+>$")
    gmail_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    thread: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    at: datetime
    sender: str = Field(alias="from")
    to: tuple[str, ...] = ()
    cc: tuple[str, ...] = ()
    subject: str = ""
    body: str = ""
    body_kind: Literal["plain", "html", "none"] = "plain"
    in_reply_to: str | None = None
    """A message *key* in this case, or a literal ``<id>`` outside the mailbox."""
    references: tuple[str, ...] = ()
    labels: tuple[str, ...] = ("INBOX",)
    authentication_results: tuple[str, ...] = ()
    """In header order: the first entry is the topmost header."""
    attachments: tuple[Attachment, ...] = ()
    extra_headers: dict[str, str] = {}
    """Additive (M2-A, development fixtures): further headers, for example
    ``Auto-Submitted``. Empty in every locked case."""
    extraction: dict[str, Any] = {}
    """What the extraction model is scripted to return for this message."""


class DeskAction(_Frozen):
    after: str
    action: Literal["resolve"]
    enquiry: str


class ExpectedMessage(_Frozen):
    key: str
    intake: Intake
    enquiry: str | None = None
    category: ExclusionCategory | None = None

    @model_validator(mode="after")
    def _shape(self) -> ExpectedMessage:
        needs_enquiry = self.intake in {"new_rfq", "new_rfq_in_thread", "followup"}
        if needs_enquiry != (self.enquiry is not None):
            raise ValueError(f"{self.key}: enquiry must be set exactly for {self.intake}")
        if (self.intake == "exclude") != (self.category is not None):
            raise ValueError(f"{self.key}: category must be set exactly for exclude")
        return self


class ExpectedEnquiry(_Frozen):
    key: str
    anchor: str
    is_rfq: bool = True
    freight: Freight = "air"
    final_status: BusinessStatus
    owner: Owner
    employee_quote: str | None = None
    """Key of the verified employee message that delivered a quotation."""
    customer_decision: Literal["accepted", "declined", "cancelled", "conditional", "none"] = "none"
    reopen_message: str | None = None
    """Key of a customer message that must make a closed enquiry visible again."""
    new_business: bool = True


class Expected(_Frozen):
    enquiries: tuple[ExpectedEnquiry, ...] = ()
    inbound: tuple[ExpectedMessage, ...] = ()


class ConversationCase(_Frozen):
    schema_version: int
    case_id: str = Field(pattern=r"^[A-Z]+-[0-9]{3}$")
    title: str
    split: Literal["regression", "adversarial", "dev", "test"]
    counterparty_group: str
    provenance: Provenance
    mailbox: Mailbox
    messages: tuple[FixtureMessage, ...]
    desk_actions: tuple[DeskAction, ...] = ()
    expected: Expected

    @model_validator(mode="after")
    def _consistent(self) -> ConversationCase:
        if self.schema_version != DATASET_SCHEMA_VERSION:
            raise ValueError(f"schema_version {self.schema_version} is not supported")
        keys = [m.key for m in self.messages]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate message keys")
        ids = [m.message_id for m in self.messages]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate Message-IDs")
        known = set(keys)
        for message in self.messages:
            for ref in (message.in_reply_to, *message.references):
                if ref is not None and not ref.startswith("<") and ref not in known:
                    raise ValueError(f"{message.key}: unknown reference {ref}")
        if [m.at for m in self.messages] != sorted(m.at for m in self.messages):
            raise ValueError("messages must be in time order")
        enquiries = {e.key for e in self.expected.enquiries}
        for e in self.expected.enquiries:
            for ref in (e.anchor, e.employee_quote, e.reopen_message):
                if ref is not None and ref not in known:
                    raise ValueError(f"enquiry {e.key}: unknown message {ref}")
        for m in self.expected.inbound:
            if m.key not in known:
                raise ValueError(f"expected inbound {m.key} is not a message")
            if m.enquiry is not None and m.enquiry not in enquiries:
                raise ValueError(f"expected inbound {m.key}: unknown enquiry {m.enquiry}")
        for action in self.desk_actions:
            if action.after not in known or action.enquiry not in enquiries:
                raise ValueError("desk action refers to an unknown message or enquiry")
        return self

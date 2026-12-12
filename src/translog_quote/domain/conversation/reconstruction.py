"""A reconstructed conversation: the outcome engine's view of one enquiry
(plan §7.2, §7.3).

The pipeline's ``ConversationReconstructor`` builds this from mailbox facts:
the anchor's provider thread **and** our own Sent messages in other provider
threads that chain to the enquiry by RFC headers (cross-thread association,
G18). Membership is decided by ``HeaderChainCorrelation`` only; a provider
thread id, a subject or a sender is never enough. Roles are assigned from
adapter facts (§7.1). Bodies are reduced to their current text (§8.2).

Nothing here is stored as a workflow model (S-1). Only digests and per-message
facts without bodies may be persisted, under ``ci:*``.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from translog_quote.domain.conversation.observation import (
    ConversationView,
    MessageView,
    Role,
    normalise_message_id,
)


class ConversationMessage(BaseModel):
    """One message of a reconstructed conversation. No body beyond the current
    text, which is never persisted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: str = ""
    gmail_id: str = ""
    provider_thread: str = ""
    role: Role = Role.UNKNOWN
    direction: str = "inbound"
    sender: str = ""
    recipients: tuple[str, ...] = ()
    sent_at: datetime | None = None
    in_reply_to: str | None = None
    references: tuple[str, ...] = ()
    current_text: str = ""
    attachment_names: tuple[str, ...] = ()
    attachment_kinds: tuple[str, ...] = ()
    attachment_unreadable: bool = False
    split_uncertain: bool = False
    is_anchor: bool = False
    #: Reached through our Sent side in another provider thread (G18).
    cross_thread: bool = False

    def content_sha256(self) -> str:
        payload = json.dumps(
            [self.current_text, list(self.attachment_names), list(self.attachment_kinds)],
            ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode()).hexdigest()

    def parents(self) -> tuple[str, ...]:
        """Normalised ids this message names as parent or ancestor."""
        ids = (self.in_reply_to, *self.references) if self.in_reply_to else self.references
        return tuple(normalise_message_id(i) for i in ids if i)


class Completeness(BaseModel):
    """§7.3 missing-history facts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    anchor_found: bool = False
    references_unresolved: tuple[str, ...] = ()
    truncated: bool = False
    sent_side_visible: bool = False
    #: A customer quotes our domain's message we have no Sent copy of.
    quoted_employee_without_sent: bool = False

    @property
    def history_complete(self) -> bool:
        return (
            self.anchor_found
            and not self.references_unresolved
            and not self.truncated
            and not self.quoted_employee_without_sent
        )


class ReconstructedConversation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: str = ""
    account_id: str = ""
    anchor_message_id: str = ""
    client_address: str = ""
    #: Time order, anchor first. Only messages that correlate to this request.
    messages: tuple[ConversationMessage, ...] = ()
    completeness: Completeness = Field(default_factory=Completeness)
    #: Provider-thread messages that correlate elsewhere or nowhere (§7.2.3).
    foreign_in_provider_thread: int = 0
    #: Messages whose headers place them in more than one request: review.
    ambiguous: tuple[str, ...] = ()
    #: Read facts for the next probe (§14.2); not part of the analysis key.
    provider_history_id: str = ""
    sent_after: int | None = None
    sent_ids: tuple[str, ...] = ()

    def message(self, message_id: str) -> ConversationMessage | None:
        wanted = normalise_message_id(message_id)
        for message in self.messages:
            if normalise_message_id(message.message_id) == wanted:
                return message
        return None

    def view(self, *, max_messages: int = 12) -> ConversationView:
        """The model's view (§6.1): roles as facts, current text only."""
        chosen = self.messages[-max_messages:]
        return ConversationView(
            messages=tuple(
                MessageView(
                    message_id=m.message_id,
                    role=m.role,
                    direction=m.direction,
                    sent_at=m.sent_at,
                    current_text=m.current_text,
                    attachment_names=m.attachment_names,
                    attachment_kinds=m.attachment_kinds,
                    split_uncertain=m.split_uncertain,
                )
                for m in chosen
            ),
            focus_message_ids=tuple(m.message_id for m in chosen if not m.is_anchor),
            anchor_message_id=self.anchor_message_id or None,
        )

    def messages_digest(self) -> str:
        """The message component of the conversation revision (§11.2)."""
        rows = [
            [normalise_message_id(m.message_id), m.content_sha256(), m.role.value]
            for m in self.messages
        ]
        payload = json.dumps(
            {"rows": rows, "complete": self.completeness.model_dump(mode="json")},
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode()).hexdigest()


class MailboxMessage(BaseModel):
    """What a read-only mailbox fetch knows about one message, before any
    correlation or role decision. Produced by the mail adapter; never stored."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: str = ""
    gmail_id: str = ""
    provider_thread: str = ""
    labels: tuple[str, ...] = ()
    sender: str = ""
    to: tuple[str, ...] = ()
    cc: tuple[str, ...] = ()
    sent_at: datetime | None = None
    in_reply_to: str | None = None
    references: tuple[str, ...] = ()
    #: The *first* ``Authentication-Results`` header (§7.4).
    authentication_results: str = ""
    desk_header: bool = False
    in_sent_ledger: bool = False
    body_text: str = ""
    body_unreadable: bool = False
    attachment_names: tuple[str, ...] = ()
    attachment_kinds: tuple[str, ...] = ()
    attachment_unreadable: bool = False
    #: Text of an attached quotation PDF, only with the off-by-default
    #: ``pdf_quote_text`` flag (M4). Evidence text, never a decision.
    attachment_text: str = ""


class MailboxConversation(BaseModel):
    """The anchor's provider thread plus our own Sent messages elsewhere that may
    chain to it. Correlation has not been applied yet."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    messages: tuple[MailboxMessage, ...] = ()
    anchor_thread: str = ""
    #: A fetch was budget-limited, paged out or returned 404 (§7.3).
    truncated: bool = False
    #: The anchor thread's Gmail ``historyId`` at this read (§14.2).
    history_id: str = ""
    #: The Sent search's ``after:`` (seconds) and the ids it listed, so a
    #: later probe can repeat exactly that search.
    sent_after: int | None = None
    sent_ids: tuple[str, ...] = ()


class ConversationProbe(BaseModel):
    """The cheap check before a full read (§14.2): the anchor thread's
    ``historyId`` (``format=minimal``) and the ids the Sent search lists.
    Two Gmail calls, no message bodies."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    history_id: str = ""
    sent_ids: tuple[str, ...] = ()
    truncated: bool = False


class HistoryChanges(BaseModel):
    """One read of the mailbox change feed (``users.history.list``, §14.2).
    A prototype for the M4 decision: nothing in the desk calls it yet."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    history_id: str = ""
    #: Gmail ids of messages added since the cursor, Sent and Inbox.
    added: tuple[str, ...] = ()
    #: Paging stopped at the bound: the caller falls back to per-thread checks.
    truncated: bool = False

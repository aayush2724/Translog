"""Read-only mailbox access for conversation reconstruction (plan §7.2, §14.2).

``gmail.readonly`` only. An implementation reads the enquiry's provider thread
and, within a bounded budget, our own Sent messages addressed to the customer
after the anchor in *other* provider threads, so a quotation sent with a new
subject is still found (G18). It never decides membership: the pipeline's
reconstructor applies header correlation.
"""

from __future__ import annotations

from typing import Protocol

from translog_quote.domain.conversation.reconstruction import (
    ConversationProbe,
    HistoryChanges,
    MailboxConversation,
)


class ConversationSource(Protocol):
    def conversation_messages(
        self, thread_id: str, *, anchor: str, client: str, budget: int
    ) -> MailboxConversation: ...


class ConversationProbeSource(Protocol):
    """Optional (§14.2): the cheap "has it moved?" check before a full read."""

    def conversation_probe(
        self, thread_id: str, *, client: str, after: int, budget: int
    ) -> ConversationProbe: ...


class MailboxChangeFeed(Protocol):
    """Optional prototype (§14.2, decided in M4): ``users.history.list``."""

    def history_changes(self, start_history_id: str) -> HistoryChanges | None: ...

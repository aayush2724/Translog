"""Persistence, as a dependency.

The demo stores requests in memory and writes JSON snapshots so a run leaves an
inspectable trail. Durable persistence is a later adapter behind this same port.
"""

from __future__ import annotations

from typing import Protocol

from translog_quote.domain.clarification.pending import DraftSnapshot
from translog_quote.domain.conversation import Thread
from translog_quote.domain.workflow import QuotationRequest


class StorePort(Protocol):
    def get_request(self, request_id: str) -> QuotationRequest | None: ...

    def save_request(self, request: QuotationRequest) -> None: ...

    def all_requests(self) -> tuple[QuotationRequest, ...]: ...

    def all_threads(self) -> tuple[Thread, ...]: ...

    def save_thread(self, thread: Thread) -> None: ...


class DraftStorePort(StorePort, Protocol):
    """Mailbox-local restart state for work awaiting human approval."""

    def claim_delivery(self, intent: str, evidence: str) -> str | None:
        """Atomically insert evidence. Return None to the winner, otherwise the prior record."""
        ...

    def confirm_delivery(self, intent: str, evidence: str) -> None: ...

    def all_drafts(self) -> tuple[DraftSnapshot, ...]: ...

    def save_draft(self, snapshot: DraftSnapshot) -> None: ...

    def claim_draft(self, snapshot: DraftSnapshot) -> bool: ...

    def draft_claimed(self, request_id: str) -> bool: ...

    def release_draft(self, request_id: str) -> None: ...

    def finish_draft(self, request: QuotationRequest, thread: Thread | None) -> None: ...

"""In-memory StorePort. Enough for a demo, and honest about being no more.

No file, no database, no durability. A process restart loses everything, which
is correct for a demonstration and would be a defect anywhere else.
"""

from __future__ import annotations

from threading import Lock
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from translog_quote.domain.clarification.pending import DraftSnapshot
    from translog_quote.domain.conversation import Thread
    from translog_quote.domain.workflow import QuotationRequest


class InMemoryStore:
    """A dict behind the port. Deterministic iteration order."""

    def __init__(self) -> None:
        self._requests: dict[str, QuotationRequest] = {}
        self._drafts: dict[str, DraftSnapshot] = {}
        self._delivery_lock = Lock()
        self._delivery: dict[str, str] = {}
        self._claims: set[str] = set()
        self._threads: dict[str, Thread] = {}

    def get_request(self, request_id: str) -> QuotationRequest | None:
        return self._requests.get(request_id)

    def save_request(self, request: QuotationRequest) -> None:
        self._requests[request.request_id] = request

    def all_requests(self) -> tuple[QuotationRequest, ...]:
        return tuple(self._requests[k] for k in sorted(self._requests))

    def all_threads(self) -> tuple[Thread, ...]:
        return tuple(self._threads[k] for k in sorted(self._threads))

    def save_thread(self, thread: Thread) -> None:
        self._threads[thread.request_id] = thread

    def claim_delivery(self, intent: str, evidence: str) -> str | None:
        with self._delivery_lock:
            previous = self._delivery.get(intent)
            self._delivery.setdefault(intent, evidence)
            return previous

    def confirm_delivery(self, intent: str, evidence: str) -> None:
        with self._delivery_lock:
            self._delivery[intent] = evidence

    def all_drafts(self) -> tuple[DraftSnapshot, ...]:
        return tuple(self._drafts.values())

    def save_draft(self, snapshot: DraftSnapshot) -> None:
        self._drafts.setdefault(snapshot.request.request_id, snapshot)

    def claim_draft(self, snapshot: DraftSnapshot) -> bool:
        request_id = snapshot.request.request_id
        if self._drafts.get(request_id) != snapshot or request_id in self._claims:
            return False
        self._claims.add(request_id)
        return True

    def draft_claimed(self, request_id: str) -> bool:
        return request_id in self._claims

    def release_draft(self, request_id: str) -> None:
        self._claims.discard(request_id)

    def finish_draft(self, request: QuotationRequest, thread: Thread | None) -> None:
        self.save_request(request)
        if thread is not None:
            self.save_thread(thread)
        self._drafts.pop(request.request_id, None)
        self.release_draft(request.request_id)

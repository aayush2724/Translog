"""In-memory StorePort. Enough for a demo, and honest about being no more.

No file, no database, no durability. A process restart loses everything, which
is correct for a demonstration and would be a defect anywhere else.
"""

from __future__ import annotations

from threading import Lock
from typing import TYPE_CHECKING, Any

from translog_quote.adapters.store.conversation_local import LocalConversationLedger

if TYPE_CHECKING:
    from translog_quote.domain.clarification.pending import DraftSnapshot
    from translog_quote.domain.conversation import Thread
    from translog_quote.domain.conversation.decision import (
        CommitOutcome,
        DecisionCommit,
        DecisionRecord,
    )
    from translog_quote.domain.conversation.status import ConversationStatus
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
        self._ci = LocalConversationLedger()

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

    # ------------------------------------------- ConversationStorePort (ci) --

    def ci_status(self, request_id: str) -> ConversationStatus | None:
        return self._ci.ci_status(request_id)

    def ci_all_status(self) -> dict[str, ConversationStatus]:
        return self._ci.ci_all_status()

    def ci_decisions(self, request_id: str | None = None) -> tuple[DecisionRecord, ...]:
        return self._ci.ci_decisions(request_id)

    def ci_shadow(self, request_id: str) -> DecisionRecord | None:
        return self._ci.ci_shadow(request_id)

    def ci_all_shadow(self) -> dict[str, DecisionRecord]:
        return self._ci.ci_all_shadow()

    def ci_reviews(self) -> dict[str, str]:
        return self._ci.ci_reviews()

    def set_ci_review(self, field: str, raw: str) -> None:
        self._ci.set_ci_review(field, raw)

    def ci_intent_shadow(self) -> dict[str, str]:
        return self._ci.ci_intent_shadow()

    def set_ci_intent_shadow(self, field: str, raw: str) -> None:
        self._ci.set_ci_intent_shadow(field, raw)

    def ci_intent_baselines(self) -> dict[str, str]:
        return self._ci.ci_intent_baselines()

    def add_ci_intent_baseline(self, version: str, raw: str, expected_current: str | None) -> None:
        self._ci.add_ci_intent_baseline(version, raw, expected_current)

    def ci_dump(self) -> dict[str, dict[str, str]]:
        return self._ci.ci_dump()

    def ci_messages(self, message_ids: tuple[str, ...]) -> dict[str, str]:
        return self._ci.ci_messages(message_ids)

    def set_ci_messages(self, records: dict[str, str]) -> None:
        self._ci.set_ci_messages(records)

    def ci_observation(self, key: str) -> str | None:
        return self._ci.ci_observation(key)

    def set_ci_observation(self, key: str, raw: str) -> None:
        self._ci.set_ci_observation(key, raw)

    def ci_observation_keys(self) -> dict[str, str]:
        return self._ci.ci_observation_keys()

    def delete_ci_observations(self, keys: tuple[str, ...]) -> int:
        return self._ci.delete_ci_observations(keys)

    def ci_archive(self, decision_id: str) -> dict[str, Any] | None:
        return self._ci.ci_archive(decision_id)

    def ci_meta(self) -> dict[str, Any] | None:
        return self._ci.ci_meta()

    def set_ci_meta(self, meta: dict[str, Any]) -> None:
        self._ci.set_ci_meta(meta)

    def request_revision(self, request_id: str) -> str:
        return self._ci.request_revision(self, request_id)

    def commit_decision(self, commit: DecisionCommit) -> CommitOutcome:
        with self._delivery_lock:
            delivery = dict(self._delivery)

        def drop_draft(request_id: str) -> None:
            self._drafts.pop(request_id, None)

        return self._ci.commit(self, commit, delivery=delivery, drop_draft=drop_draft)

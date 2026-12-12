"""Conversation-intelligence storage, as a dependency (plan §11, §13.2).

Every key lives under ``translog:store:<account>:ci:*`` (S-3), which neither the
rollback reader nor ``RedisHistoryReader`` reads. Nothing here is called while
the engine's mode is ``off`` (§13.4): zero ``ci:*`` reads and writes.
"""

from __future__ import annotations

from typing import Any, Protocol

from translog_quote.domain.conversation.decision import (
    CommitOutcome,
    DecisionCommit,
    DecisionRecord,
)
from translog_quote.domain.conversation.status import ConversationStatus


class ConversationStorePort(Protocol):
    def ci_status(self, request_id: str) -> ConversationStatus | None: ...

    def ci_all_status(self) -> dict[str, ConversationStatus]:
        """One read of every row (restart rebuild, §11.7)."""
        ...

    def ci_decisions(self, request_id: str | None = None) -> tuple[DecisionRecord, ...]: ...

    def ci_shadow(self, request_id: str) -> DecisionRecord | None: ...

    def ci_all_shadow(self) -> dict[str, DecisionRecord]:
        """One read of every latest shadow record (shadow-mode restart, §11.7)."""
        ...

    def ci_reviews(self) -> dict[str, str]:
        """Every shadow review (``ShadowReview`` JSON by ``decision|reviewer``),
        one read at startup. Apart from every business record."""
        ...

    def set_ci_review(self, field: str, raw: str) -> None:
        """Write one review; touches no other key."""
        ...

    def ci_intent_shadow(self) -> dict[str, str]:
        """Every intent-shadow record (``IntentShadowRecord`` JSON by message id)."""
        ...

    def set_ci_intent_shadow(self, field: str, raw: str) -> None:
        """Write one intent-shadow record; touches no other key (one HSET)."""
        ...

    def ci_intent_baselines(self) -> dict[str, str]:
        """Every baseline version (``DriftBaseline`` JSON by version) and the
        ``current`` pointer."""
        ...

    def add_ci_intent_baseline(self, version: str, raw: str, expected_current: str | None) -> None:
        """Append ``version`` and make it current, atomically, only if the
        current pointer is ``expected_current`` and ``version`` is new. Raises
        ``IllegalTransition`` otherwise; nothing is ever overwritten."""
        ...

    def ci_archive(self, decision_id: str) -> dict[str, Any] | None: ...

    def ci_messages(self, message_ids: tuple[str, ...]) -> dict[str, str]:
        """Stored ``MessageRecord`` JSON for those ids (§13.2; no bodies)."""
        ...

    def set_ci_messages(self, records: dict[str, str]) -> None: ...

    def ci_observation(self, key: str) -> str | None:
        """A cached observation entry (``ObservationEntry`` JSON), §14.4."""
        ...

    def set_ci_observation(self, key: str, raw: str) -> None: ...

    def ci_observation_keys(self) -> dict[str, str]:
        """Every cached entry, for retention (§14.5)."""
        ...

    def delete_ci_observations(self, keys: tuple[str, ...]) -> int: ...

    def ci_dump(self) -> dict[str, dict[str, str]]:
        """The raw ``status``, ``decisions``, ``shadow`` and ``archive``
        collections, for the read-only integrity check."""
        ...

    def ci_meta(self) -> dict[str, Any] | None: ...

    def set_ci_meta(self, meta: dict[str, Any]) -> None: ...

    def request_revision(self, request_id: str) -> str:
        """``review_revision`` of the stored request, thread and draft."""
        ...

    def commit_decision(self, commit: DecisionCommit) -> CommitOutcome:
        """The §11.4 protocol: atomic, idempotent, refuses stale input."""
        ...

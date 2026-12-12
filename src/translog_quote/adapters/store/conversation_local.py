"""The conversation ledger for the single-process stores (memory and JSON file).

Same contract as ``RedisStore.commit_decision`` (plan §11.4), with a lock in
place of WATCH: the stores it backs are single-process by design. The checks
are identical and run in the same order: request revision, status version,
idempotency, delivery and legacy-review gates, legal workflow edge. Only then
is anything written, all under the lock.

Persistence is delegated to an ``on_change`` callback, so the JSON store can
write its ``ci`` file atomically and the memory store can keep it in memory.
"""

from __future__ import annotations

import json
from threading import Lock
from typing import TYPE_CHECKING, Any, Protocol

from translog_quote.domain.conversation.decision import (
    CommitOutcome,
    DecisionCommit,
    DecisionRecord,
)
from translog_quote.domain.conversation.reconciliation import review_revision
from translog_quote.domain.conversation.status import ConversationStatus, load_status
from translog_quote.domain.workflow import TRANSITIONS

if TYPE_CHECKING:
    from collections.abc import Callable

    from translog_quote.domain.clarification.pending import DraftSnapshot
    from translog_quote.domain.conversation import Thread
    from translog_quote.domain.workflow import QuotationRequest

#: The deterministic delivery-intent keys for a request (``pipeline/outbound.py``).
_INTENT_KINDS = ("quotation", "no_rates")


class _LocalStore(Protocol):
    def get_request(self, request_id: str) -> QuotationRequest | None: ...

    def save_request(self, request: QuotationRequest) -> None: ...

    def all_threads(self) -> tuple[Thread, ...]: ...

    def all_drafts(self) -> tuple[DraftSnapshot, ...]: ...

    def draft_claimed(self, request_id: str) -> bool: ...


def delivery_intents(request_id: str) -> tuple[str, ...]:
    return tuple(json.dumps([kind, request_id, None]) for kind in _INTENT_KINDS)


def pending_intent(raw: str | None) -> bool:
    if raw is None:
        return False
    try:
        return bool(json.loads(raw).get("state") != "accepted")
    except (ValueError, AttributeError):
        return True


class LocalConversationLedger:
    """``ci:*`` for one account, in memory, with optional persistence."""

    def __init__(
        self,
        initial: dict[str, Any] | None = None,
        on_change: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        data = initial or {}
        self.status: dict[str, str] = dict(data.get("status", {}))
        self.decisions: dict[str, str] = dict(data.get("decisions", {}))
        self.shadow: dict[str, str] = dict(data.get("shadow", {}))
        self.reviews: dict[str, str] = dict(data.get("reviews", {}))
        self.intent_shadow: dict[str, str] = dict(data.get("intent_shadow", {}))
        self.intent_baselines: dict[str, str] = dict(data.get("intent_baselines", {}))
        self.archive: dict[str, str] = dict(data.get("archive", {}))
        self.meta: str | None = data.get("meta")
        self.messages: dict[str, str] = dict(data.get("messages", {}))
        self.observations: dict[str, str] = dict(data.get("observations", {}))
        self.audit: list[str] = list(data.get("audit", []))
        self._on_change = on_change
        self._lock = Lock()

    def dump(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "decisions": self.decisions,
            "shadow": self.shadow,
            "archive": self.archive,
            "reviews": self.reviews,
            "intent_shadow": self.intent_shadow,
            "intent_baselines": self.intent_baselines,
            "meta": self.meta,
            "audit": self.audit,
            "messages": self.messages,
            "observations": self.observations,
        }

    def _changed(self) -> None:
        if self._on_change is not None:
            self._on_change(self.dump())

    # -- reads ---------------------------------------------------------------

    def ci_status(self, request_id: str) -> ConversationStatus | None:
        return load_status(self.status.get(request_id))

    def ci_all_status(self) -> dict[str, ConversationStatus]:
        rows = {rid: load_status(raw) for rid, raw in self.status.items()}
        return {rid: row for rid, row in rows.items() if row is not None}

    def ci_decisions(self, request_id: str | None = None) -> tuple[DecisionRecord, ...]:
        records = [DecisionRecord.model_validate_json(raw) for raw in self.decisions.values()]
        if request_id is not None:
            records = [r for r in records if r.request_id == request_id]
        return tuple(sorted(records, key=lambda r: (r.at is None, r.at, r.decision_id)))

    def ci_shadow(self, request_id: str) -> DecisionRecord | None:
        raw = self.shadow.get(request_id)
        return DecisionRecord.model_validate_json(raw) if raw else None

    # -- caches (§13.2): message facts and observations ----------------------

    def ci_messages(self, message_ids: tuple[str, ...]) -> dict[str, str]:
        with self._lock:
            return {m: self.messages[m] for m in message_ids if m in self.messages}

    def set_ci_messages(self, records: dict[str, str]) -> None:
        if not records:
            return
        with self._lock:
            self.messages.update(records)
            self._changed()

    def ci_observation(self, key: str) -> str | None:
        with self._lock:
            return self.observations.get(key)

    def set_ci_observation(self, key: str, raw: str) -> None:
        with self._lock:
            self.observations[key] = raw
            self._changed()

    def ci_observation_keys(self) -> dict[str, str]:
        with self._lock:
            return dict(self.observations)

    def delete_ci_observations(self, keys: tuple[str, ...]) -> int:
        with self._lock:
            removed = sum(1 for k in keys if self.observations.pop(k, None) is not None)
            if removed:
                self._changed()
            return removed

    def ci_dump(self) -> dict[str, dict[str, str]]:
        with self._lock:
            return {
                "status": dict(self.status),
                "decisions": dict(self.decisions),
                "shadow": dict(self.shadow),
                "archive": dict(self.archive),
            }

    def ci_reviews(self) -> dict[str, str]:
        with self._lock:
            return dict(self.reviews)

    def set_ci_review(self, field: str, raw: str) -> None:
        with self._lock:
            self.reviews[field] = raw
        self._changed()

    def ci_intent_shadow(self) -> dict[str, str]:
        with self._lock:
            return dict(self.intent_shadow)

    def set_ci_intent_shadow(self, field: str, raw: str) -> None:
        with self._lock:
            self.intent_shadow[field] = raw
        self._changed()

    def ci_intent_baselines(self) -> dict[str, str]:
        with self._lock:
            return dict(self.intent_baselines)

    def add_ci_intent_baseline(self, version: str, raw: str, expected_current: str | None) -> None:
        from translog_quote.domain.conversation.intent_baseline import CURRENT_FIELD
        from translog_quote.errors import IllegalTransition

        with self._lock:
            if self.intent_baselines.get(CURRENT_FIELD) != expected_current:
                raise IllegalTransition("The baseline changed; reload it.")
            if version in self.intent_baselines or version == CURRENT_FIELD:
                raise IllegalTransition("That baseline version already exists.")
            self.intent_baselines[version] = raw
            self.intent_baselines[CURRENT_FIELD] = version
        self._changed()

    def ci_all_shadow(self) -> dict[str, DecisionRecord]:
        with self._lock:
            return {
                rid: DecisionRecord.model_validate_json(raw) for rid, raw in self.shadow.items()
            }

    def ci_archive(self, decision_id: str) -> dict[str, Any] | None:
        raw = self.archive.get(decision_id)
        return json.loads(raw) if raw else None

    def ci_meta(self) -> dict[str, Any] | None:
        return json.loads(self.meta) if self.meta else None

    def set_ci_meta(self, meta: dict[str, Any]) -> None:
        with self._lock:
            self.meta = json.dumps(meta, sort_keys=True)
            self._changed()

    # -- the commit ----------------------------------------------------------

    @staticmethod
    def snapshot(store: _LocalStore, request_id: str) -> dict[str, Any]:
        request = store.get_request(request_id)
        thread = next((t for t in store.all_threads() if t.request_id == request_id), None)
        draft = next((d for d in store.all_drafts() if d.request.request_id == request_id), None)
        return {
            "request": request.model_dump(mode="json") if request else None,
            "thread": thread.model_dump(mode="json") if thread else None,
            "draft": draft.model_dump(mode="json") if draft else None,
        }

    def request_revision(self, store: _LocalStore, request_id: str) -> str:
        return review_revision(self.snapshot(store, request_id))

    def commit(
        self,
        store: _LocalStore,
        commit: DecisionCommit,
        *,
        delivery: dict[str, str],
        legacy_reviews: frozenset[str] = frozenset(),
        drop_draft: Callable[[str], None] | None = None,
    ) -> CommitOutcome:
        record, plan = commit.record, commit.plan
        rid = record.request_id
        with self._lock:
            snapshot = self.snapshot(store, rid)
            if review_revision(snapshot) != commit.expected_request_revision:
                return CommitOutcome("stale", "request, thread or draft changed")
            row = load_status(self.status.get(rid))
            if (row.version if row else 0) != commit.expected_status_version:
                return CommitOutcome("stale", "status changed")
            if record.decision_id in self.decisions:
                return CommitOutcome("already_applied")
            effect = plan.workflow_effect
            if effect is not None or commit.new_requests:
                refusal = self._refuse_effect(store, commit, snapshot, delivery, legacy_reviews)
                if refusal:
                    return CommitOutcome("refused", refusal)
            self.decisions[record.decision_id] = record.model_dump_json()
            if plan.shadow_only:
                self.shadow[rid] = record.model_dump_json()
            elif commit.status is not None:
                self.status[rid] = commit.status.model_dump_json()
            if effect is not None:
                self.archive[record.decision_id] = json.dumps(snapshot, sort_keys=True)
                store.save_request(commit.workflow_request)
                if snapshot["draft"] and drop_draft is not None:
                    drop_draft(rid)
            for new in commit.new_requests:
                store.save_request(new)
            if commit.audit_event is not None:
                self.audit.append(commit.audit_event)
            self._changed()
        return CommitOutcome("shadow_recorded" if plan.shadow_only else "applied")

    def _refuse_effect(
        self,
        store: _LocalStore,
        commit: DecisionCommit,
        snapshot: dict[str, Any],
        delivery: dict[str, str],
        legacy_reviews: frozenset[str],
    ) -> str:
        rid = commit.record.request_id
        if (snapshot["draft"] and store.draft_claimed(rid)) or any(
            pending_intent(delivery.get(key)) for key in delivery_intents(rid)
        ):
            return "G-DELIVERY"
        if rid in legacy_reviews:
            return "legacy review decision exists"
        for new in commit.new_requests:
            if store.get_request(new.request_id) is not None:
                return "successor already exists"
        effect = commit.plan.workflow_effect
        if effect is None:
            return ""
        current = snapshot["request"]
        if current is None or commit.workflow_request is None:
            return "no stored request"
        from translog_quote.domain.workflow import RequestState

        state = RequestState(current["state"])
        if effect not in TRANSITIONS[state] or commit.workflow_request.state is not effect:
            return "illegal workflow edge"
        return ""

"""The conversation analyzer: reconstruct, observe, validate, propose, plan,
commit (plan §11, §14). One instance per account; the web process is the only
writer of ``ci:*`` (§11.1).

Mode ``off`` (the only mode configuration allows today) returns before any
read: zero ``ci:*`` commands, zero mailbox reads, zero model calls (§13.4). The
other modes exist so that tests and the offline evaluation can exercise the
engine end to end; production reaches them only through a future, approved
configuration change (M5, M6) after M1-B.

Ordering guarantees (§11.4, CLAUDE.md):

* Everything is computed before the store's transaction; the store re-reads
  and re-checks inside it.
* A decision's id is a function of the request, its input revision, the rule
  versions, the target and the level, so re-running the same analysis is a
  no-op (``already_applied``).
* Audit entries use existing event types and ride in the same transaction;
  in-process state is updated only after the commit succeeds.
* An unchanged conversation (same request revision, same messages, same rules)
  is not analysed again and costs no model call, also after a restart, because
  the analysed revisions are rebuilt from one read of ``ci:status``.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from translog_quote.domain.conversation.decision import (
    RULES_VERSIONS,
    CommitOutcome,
    DecisionCommit,
    DecisionPlan,
    DecisionRecord,
    Mode,
    build_record,
    canonical,
    conversation_revision,
    next_status,
    plan_decision,
)
from translog_quote.domain.conversation.evidence import validate
from translog_quote.domain.conversation.matrix import Gates
from translog_quote.domain.conversation.observation import ObservationSet, normalise_message_id
from translog_quote.domain.conversation.observe_prompt import observation_cache_key
from translog_quote.domain.conversation.outcome import DeskFacts, OutcomeProposal, propose
from translog_quote.domain.conversation.review import ShadowReview
from translog_quote.domain.conversation.status import CLOSED_STATUSES, ConversationStatus
from translog_quote.domain.conversation.successor import root_of
from translog_quote.domain.workflow import QuotationRequest, RequestState
from translog_quote.errors import ContractViolation, TransientFailure
from translog_quote.pipeline.audit import AuditEvent, AuditEventType

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from translog_quote.domain.conversation.observation import CheckedObservation
    from translog_quote.domain.conversation.reconstruction import ReconstructedConversation
    from translog_quote.pipeline.conversation.reconstructor import ConversationReconstructor
    from translog_quote.ports.clock import ClockPort as Clock
    from translog_quote.ports.extraction import ConversationObserver


@dataclass(frozen=True, slots=True)
class Analysis:
    request_id: str
    conversation: ReconstructedConversation | None
    proposal: OutcomeProposal | None
    plan: DecisionPlan | None = None
    record: DecisionRecord | None = None
    commit: DecisionCommit | None = None
    analysis_key: str = ""
    model_calls: int = 0
    skipped: str = ""


def analysis_key(request_revision: str, messages_digest: str) -> str:
    """Work-selection key (§11.7): the request, its messages and the rules.
    Unlike the decision's input revision it excludes the status version, so a
    committed decision does not by itself trigger another analysis."""
    payload = canonical([request_revision, messages_digest, list(RULES_VERSIONS)])
    return hashlib.sha256(payload.encode()).hexdigest()


def default_desk_facts(request: QuotationRequest) -> DeskFacts:
    """Desk facts from the stored request alone. Audit-derived facts (a
    ``quotation_sent`` entry) must be supplied by the caller; without them a
    desk quotation is treated as delivery-unverified (§9.7), never as quoted."""
    return DeskFacts(
        state=request.state,
        lane=(request.record.origin, request.record.destination),
        settled_at=request.settled_at or request.resolved_at,
        notes=request.manual_review_notes,
    )


class ConversationAnalyzer:
    def __init__(
        self,
        *,
        store: Any,
        reconstructor: ConversationReconstructor,
        clock: Clock,
        mode: Mode = "off",
        account_id: str = "",
        observer: ConversationObserver | None = None,
        max_model_calls: int = 0,
        ceilings: dict[str, str] | None = None,
        visibility_writes: bool = False,
        gates: Callable[[QuotationRequest], Gates] | None = None,
        desk_facts: Callable[[QuotationRequest], DeskFacts] | None = None,
        fence_closed: Callable[[], bool] | None = None,
    ) -> None:
        self._store = store
        self._reconstructor = reconstructor
        self._clock = clock
        self.mode: Mode = mode
        self._account = account_id
        self._observer = observer
        self._model_budget = max_model_calls
        self._ceilings = dict(ceilings or {})
        self._visibility_writes = visibility_writes
        self._gates = gates or (lambda request: Gates())
        self._desk_facts = desk_facts or default_desk_facts
        self._fence_closed = fence_closed or (lambda: False)
        self.model_calls = 0
        self._budget_day: object = None
        self._analysed: dict[str, str] | None = None
        #: ``ci:status`` held in memory after the one startup read (§14.3):
        #: an idle poll costs no Redis command.
        self.rows: dict[str, ConversationStatus] = {}
        #: Latest shadow recommendation per request and every review of it, held
        #: in memory after the one startup read (shadow mode only): the detail
        #: pane costs no Redis command.
        self.shadow_records: dict[str, DecisionRecord] = {}
        self.reviews: dict[str, ShadowReview] = {}
        #: request -> thread length at its persisted analysis (restart, G14).
        self.analysed_counts: dict[str, int] = {}
        #: request -> (request revision, thread length, last full read), for
        #: the §14.2 probe. Per process: a restart's first check reads in full.
        self._last_read: dict[str, tuple[str, int, ReconstructedConversation, str]] = {}

    # -- restart ---------------------------------------------------------------

    def restore(self) -> int:
        """Rebuild the analysed keys from one read of ``ci:status`` (§11.7).
        Returns the number of rows. No mailbox read, no model call."""
        if self.mode == "off":
            return 0
        rows = self._store.ci_all_status()
        self.rows = dict(rows)
        self.prune_observations()
        self._analysed = {rid: row.analysed_revision or "" for rid, row in rows.items()}
        self.analysed_counts = {
            rid: row.analysed_message_count
            for rid, row in rows.items()
            if row.analysed_revision and row.analysed_message_count is not None
        }
        if self.mode == "shadow":
            # Shadow never writes ci:status; its restart key is kept in the
            # latest shadow record (one more read, shadow mode only).
            for rid, record in self._store.ci_all_shadow().items():
                self.shadow_records[rid] = record
                key = str(record.facts.get("analysis_key", ""))
                if key and rid not in self._analysed:
                    self._analysed[rid] = key
                    count = record.facts.get("message_count")
                    if isinstance(count, int) and count > 0:
                        self.analysed_counts[rid] = count
            self.reviews = {
                field: ShadowReview.model_validate_json(raw)
                for field, raw in self._store.ci_reviews().items()
            }
        return len(self._analysed)

    def record_review(self, review: ShadowReview) -> None:
        """Store one shadow review (``ci:reviews`` only) and keep the held copy."""
        self._store.set_ci_review(review.field, review.model_dump_json())
        self.reviews[review.field] = review

    # -- analysis --------------------------------------------------------------

    def analyse(self, request_id: str, *, thread_id: str) -> Analysis | None:
        if self.mode == "off":
            return None
        if self._analysed is None:
            self.restore()
        assert self._analysed is not None
        request = self._store.get_request(request_id)
        if request is None:
            return Analysis(request_id, None, None, skipped="no_request")
        threads = tuple(self._store.all_threads())
        own = next((t for t in threads if t.request_id == request_id), None)
        message_count = len(own.message_ids) if own is not None else 0
        request_revision = self._store.request_revision(request_id)
        last = self._last_read.get(request_id)
        if (
            last is not None
            and last[:2] == (request_revision, message_count)
            # Only a read whose analysis completed: a DEFER, a stale commit or
            # a conflict leaves the old key, and the next pass reads in full.
            and self._analysed.get(request_id) == last[3]
            and self._reconstructor.unchanged_since(last[2], thread_id=thread_id)
        ):
            # §14.2: historyId and the Sent ids are unchanged; no full read.
            return Analysis(
                request_id,
                last[2],
                None,
                analysis_key=self._analysed[request_id],
                skipped="unchanged",
            )
        conversation = self._reconstructor.reconstruct(
            request_id, client=request.client_address, thread_id=thread_id, threads=threads
        )
        if not conversation.completeness.anchor_found:
            # §7.3: no outcome decision without exactly one anchor.
            return Analysis(request_id, conversation, None, skipped="anchor_not_found")
        self._record_messages(request_id, conversation)
        key = analysis_key(request_revision, conversation.messages_digest())
        self._last_read[request_id] = (request_revision, message_count, conversation, key)
        if self._analysed.get(request_id) == key:
            return Analysis(request_id, conversation, None, analysis_key=key, skipped="unchanged")
        row = self._store.ci_status(request_id)
        desk = self._desk_facts(request)
        proposal = propose(conversation, desk, row)
        checked: tuple[CheckedObservation, ...] = ()
        calls, prompt, model = 0, None, None
        if proposal.candidates and self._observer is not None:
            # Prefilter (§14.4): the model is asked only when the deterministic
            # reading holds a terminal outcome for review, the one case a
            # validated observation (E2) can change. Quotes, acknowledgements
            # and visibility changes never cost a call.
            observed = self._observe(conversation, request_id)
            if observed is None:
                # DEFER: nothing decided; analysed again when budget returns.
                return Analysis(request_id, conversation, None, skipped="deferred")
            checked, calls, prompt, model = observed
            proposal = propose(conversation, desk, row, checked)
        version = row.version if row else 0
        input_revision = conversation_revision(
            request_revision, conversation.messages_digest(), version
        )
        gates = replace(
            self._gates(request),
            history=not conversation.completeness.history_complete,
            approval=request.state is RequestState.PENDING_APPROVAL,
            conflict=bool(request.unresolved_conflicts),
            mode=self.mode != "auto",
            fence=self.mode == "auto" and self._fence_closed(),
        )
        plan = plan_decision(
            proposal,
            mode=self.mode,
            state=request.state,
            gates=gates,
            ceilings=self._ceilings,
            visibility_writes=self._visibility_writes,
        )
        if not plan.record:
            self._analysed[request_id] = key
            return Analysis(
                request_id, conversation, proposal, plan, analysis_key=key, model_calls=calls
            )
        now = self._clock.now()
        through = max((m.sent_at for m in conversation.messages if m.sent_at), default=None)
        record = build_record(
            proposal,
            plan,
            account_id=self._account,
            input_revision=input_revision,
            at=now,
            prompt_version=prompt,
            model_id=model,
            analysis_key=key,
            analysed_through=through,
            request_revision=request_revision,
            message_count=message_count,
        )
        status: ConversationStatus | None = None
        if plan.apply_status:
            status = next_status(
                row,
                proposal,
                record,
                analysed_revision=key,
                count_identity=root_of(request_id),
                analysed_through=through,
            ).model_copy(update={"analysed_message_count": message_count})
        elif not plan.shadow_only:
            # A suggestion leaves the status unchanged; the row still records
            # what was analysed, so a restart does not analyse it again (§11.7).
            base = row or ConversationStatus(
                request_id=request_id,
                status=proposal.from_status,
                owner=proposal.from_owner,
                count_identity=root_of(request_id),
            )
            # The suggested events are not applied, so the cursor does not
            # advance; without a row the legacy close time still bounds
            # history (§10.1).
            cursor = base.analysed_through
            if row is None and proposal.from_status in CLOSED_STATUSES:
                cursor = self._desk_facts(request).settled_at
            status = base.model_copy(
                update={
                    "analysed_revision": key,
                    "analysed_message_count": message_count,
                    "analysed_through": cursor,
                    "version": base.version + 1,
                }
            )
        workflow_request, audit = self._effect(request, record, proposal, conversation, now)
        commit = DecisionCommit(
            record=record,
            plan=plan,
            status=status,
            expected_request_revision=request_revision,
            expected_status_version=version,
            workflow_request=workflow_request,
            audit_event=audit,
        )
        return Analysis(
            request_id,
            conversation,
            proposal,
            plan,
            record,
            commit,
            analysis_key=key,
            model_calls=calls,
        )

    def _budget_left(self) -> bool:
        """``max_model_calls`` per day (§14.4), counted per clock date."""
        today = self._clock.now().date()
        if self._budget_day != today:
            self._budget_day, self.model_calls = today, 0
        return self.model_calls < self._model_budget

    @property
    def gmail_calls(self) -> int:
        """Upper bound of Gmail calls spent so far (the desk's sub-budget)."""
        return int(self._reconstructor.gmail_calls)

    def owner(self, request_id: str) -> str:
        row = self.rows.get(request_id)
        return row.owner if row is not None else "us"

    def commit(self, analysis: Analysis) -> CommitOutcome | None:
        """Commit an analysis. A stale or refused commit is dropped; the
        conversation is analysed again on the next poll (§11.4 step 8)."""
        if self.mode == "off" or analysis.commit is None:
            return None
        outcome: CommitOutcome = self._store.commit_decision(analysis.commit)
        if outcome.result in ("applied", "already_applied", "shadow_recorded"):
            assert self._analysed is not None
            self._analysed[analysis.request_id] = analysis.analysis_key
            if outcome.result == "shadow_recorded":
                self.shadow_records[analysis.request_id] = analysis.commit.record
            if outcome.result == "applied" and analysis.commit.status is not None:
                self.rows[analysis.request_id] = analysis.commit.status
        return outcome

    def run(
        self, request_id: str, *, thread_id: str
    ) -> tuple[Analysis | None, CommitOutcome | None]:
        analysis = self.analyse(request_id, thread_id=thread_id)
        if analysis is None:
            return None, None
        return analysis, self.commit(analysis)

    # -- helpers ---------------------------------------------------------------

    def _observe(
        self, conversation: ReconstructedConversation, request_id: str
    ) -> tuple[tuple[CheckedObservation, ...], int, str | None, str | None] | None:
        """Model observations, validated (V1–V9). A stored observation for the
        same view and model (``ci:observations``, §14.4) is reused and costs
        no call. ``None`` means the daily budget is spent (DEFER). A model
        failure never becomes a decision: it means no observations (§8.4)."""
        if self._observer is None:
            return (), 0, None, None
        view = conversation.view()
        cache_key = observation_cache_key(view, str(getattr(self._observer, "model_id", "")))
        observed = self._stored_observation(cache_key)
        calls = 0
        if observed is None:
            if not self._budget_left():
                return None
            self.model_calls += 1
            calls = 1
            try:
                observed = self._observer.observe_conversation(view)
            except (ContractViolation, TransientFailure):
                return (), 1, None, None
            entry = {
                "request_id": request_id,
                "stored_at": self._clock.now().isoformat(),
                "set": observed.model_dump(mode="json"),
            }
            self._store.set_ci_observation(cache_key, json.dumps(entry, sort_keys=True))
        report = validate(view, observed.observations)
        return report.checked, calls, observed.prompt_version, observed.model_id or None

    def _stored_observation(self, cache_key: str) -> ObservationSet | None:
        raw = self._store.ci_observation(cache_key)
        if raw is None:
            return None
        try:
            return ObservationSet.model_validate(json.loads(raw)["set"])
        except (ValueError, KeyError, TypeError):
            return None  # unreadable or a future shape: ask again

    def prune_observations(self, *, keep_days: int = 30) -> int:
        """§14.5: keep each request's latest observation and anything younger
        than ``keep_days``; drop the rest. Startup only (one HGETALL)."""
        entries = self._store.ci_observation_keys()
        cutoff = (self._clock.now() - timedelta(days=keep_days)).isoformat()
        latest: dict[str, tuple[str, str]] = {}
        stamps: dict[str, str] = {}
        for key, raw in entries.items():
            try:
                data = json.loads(raw)
                rid, at = str(data["request_id"]), str(data["stored_at"])
            except (ValueError, KeyError, TypeError):
                continue  # unknown shape: left alone
            stamps[key] = at
            if rid not in latest or at > latest[rid][0]:
                latest[rid] = (at, key)
        keep = {key for _, key in latest.values()}
        stale = tuple(k for k, at in stamps.items() if k not in keep and at < cutoff)
        return int(self._store.delete_ci_observations(stale))

    def _record_messages(self, request_id: str, conversation: ReconstructedConversation) -> None:
        """``ci:messages`` (§13.2): role, direction, Gmail ids, time, a content
        digest and attachment metadata per message. Never a body. Written once
        per message: one HMGET, then one HSET for the new ones."""
        if self.mode == "shadow":
            return
        by_id = {normalise_message_id(m.message_id): m for m in conversation.messages}
        known = self._store.ci_messages(tuple(by_id))
        new = {
            mid: json.dumps(
                {
                    "request_id": request_id,
                    "role": m.role.value,
                    "direction": m.direction,
                    "gmail_id": m.gmail_id,
                    "provider_thread": m.provider_thread,
                    "sent_at": m.sent_at.isoformat() if m.sent_at else None,
                    "content_sha256": hashlib.sha256(m.current_text.encode()).hexdigest(),
                    "attachment_kinds": list(m.attachment_kinds),
                    "attachment_unreadable": m.attachment_unreadable,
                },
                sort_keys=True,
            )
            for mid, m in by_id.items()
            if mid not in known
        }
        self._store.set_ci_messages(new)

    def _effect(
        self,
        request: QuotationRequest,
        record: DecisionRecord,
        proposal: OutcomeProposal,
        conversation: ReconstructedConversation,
        now: datetime,
    ) -> tuple[QuotationRequest | None, str | None]:
        """The request after its legal workflow edge, and the audit entry
        (existing types only; an automatic entry never carries ``by``)."""
        effect = record.workflow_effect
        if effect is None:
            return None, None
        rule = record.category or "outcome"
        label = f"{proposal.to_status.value} by rule {rule}"
        update: dict[str, Any] = {"state": effect, "settled_at": now}
        if effect is RequestState.RESOLVED:
            quote = (
                conversation.message(proposal.current_quote_message_id)
                if proposal.employee_quoted and proposal.current_quote_message_id
                else None
            )
            update.update(
                resolved_by=f"Automatic (rule {rule})",
                resolved_at=now,
                resolution_note=f"Decision {record.decision_id}: {label}",
                final_reply_text=quote.current_text if quote else request.final_reply_text,
            )
        event = AuditEvent(
            request_id=request.request_id,
            event=(
                AuditEventType.MANUAL_REVIEW_RESOLVED
                if effect is RequestState.RESOLVED
                else AuditEventType.STATE_CHANGED
            ),
            at=now,
            detail={
                "decision_id": record.decision_id,
                "rule": rule,
                "level": "auto",
                "automatic": True,
                "note": label,
            },
        )
        return request.model_copy(update=update), event.model_dump_json()

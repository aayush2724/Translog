"""Human decisions on a conversation: confirm, override, reverse (plan §12).

Each is a new, append-only ``human`` decision naming the person, carrying a
mandatory note, and committed through the same atomic protocol as an
automatic one (§11.4), against the status version the person saw (§11.8):
a person acting on a stale screen gets "changed, review again", never a
silent overwrite. Nothing is ever deleted (§11.5).

Reversal never moves ``RequestState`` backwards (§12.3). When the reversed
decision moved the workflow and the request is now terminal, a successor
``<root>~r<n>`` is created in ``MANUAL_REVIEW`` from the archived snapshot,
with the intent-review phrase in its note (so a rollback desk lists it and does
not count it), and the original's status row records the successor.

The HTTP endpoints and per-operator authorisation are M4 (D3); these
functions are the storage-level contract they will call.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from translog_quote.domain.conversation.decision import (
    CommitOutcome,
    DecisionCommit,
    DecisionPlan,
    DecisionRecord,
    decision_id,
)
from translog_quote.domain.conversation.matrix import Gates, workflow_effect
from translog_quote.domain.conversation.status import (
    BusinessStatus,
    ConversationStatus,
    Owner,
)
from translog_quote.domain.conversation.successor import (
    MARKED_UNRESOLVED_PREFIX,
    parse_successor,
    root_of,
    successor_id,
)
from translog_quote.domain.workflow import TERMINAL_STATES, QuotationRequest, RequestState
from translog_quote.errors import IllegalTransition
from translog_quote.pipeline.audit import AuditEvent, AuditEventType

if TYPE_CHECKING:
    from translog_quote.ports.clock import ClockPort as Clock


class ConversationActions:
    def __init__(
        self,
        store: Any,
        clock: Clock,
        *,
        account_id: str = "",
        attribution: dict[str, str | bool | int] | None = None,
    ) -> None:
        self._store = store
        self._clock = clock
        self._account = account_id
        #: §12.5: who acted, from which slot, in which role. Recorded in every
        #: decision this instance writes (``facts``), never trusted from mail.
        self._attribution = dict(attribution or {})

    # -- helpers ---------------------------------------------------------------

    def _current(self, request_id: str, expected_version: int) -> ConversationStatus | None:
        row: ConversationStatus | None = self._store.ci_status(request_id)
        if (row.version if row else 0) != expected_version:
            raise IllegalTransition("The conversation changed; review it again.")
        return row

    @staticmethod
    def _named(by: str, note: str) -> tuple[str, str]:
        who, why = by.strip(), " ".join(note.split())
        if not who or who == "system":
            raise IllegalTransition("Only a named person can decide this.")
        if not why:
            raise IllegalTransition("Say why.")
        return who[:200], why[:2000]

    def _commit(
        self,
        record: DecisionRecord,
        status: ConversationStatus,
        expected_version: int,
        *,
        effect: RequestState | None = None,
        workflow_request: QuotationRequest | None = None,
        new_requests: tuple[QuotationRequest, ...] = (),
        audit: AuditEvent | None = None,
    ) -> CommitOutcome:
        plan = DecisionPlan(True, "human", True, effect, ())
        outcome: CommitOutcome = self._store.commit_decision(
            DecisionCommit(
                record=record,
                plan=plan,
                status=status,
                expected_request_revision=self._store.request_revision(record.request_id),
                expected_status_version=expected_version,
                workflow_request=workflow_request,
                new_requests=new_requests,
                audit_event=audit.model_dump_json() if audit else None,
            )
        )
        if outcome.result not in ("applied", "already_applied"):
            raise IllegalTransition(f"Not saved ({outcome.result}: {outcome.reason}).")
        return outcome

    def _record(
        self,
        request_id: str,
        *,
        by: str,
        note: str,
        to_status: BusinessStatus,
        owner: Owner,
        from_status: BusinessStatus | None,
        category: str,
        expected_version: int,
        now: datetime,
        supersedes: str | None = None,
        evidence: tuple[Any, ...] = (),
        effect: RequestState | None = None,
        extra: dict[str, str | bool | int] | None = None,
    ) -> DecisionRecord:
        revision = f"human:{expected_version}:{self._store.request_revision(request_id)}"
        return DecisionRecord(
            decision_id=decision_id(
                request_id, revision, to_status.value, "human", by, extra=supersedes or category
            ),
            request_id=request_id,
            account_id=self._account,
            level="human",
            from_status=from_status,
            to_status=to_status,
            workflow_effect=effect,
            category=category,
            owner=owner,
            evidence=evidence,
            facts={**self._attribution, **(extra or {})},
            input_revision=revision,
            by=by,
            at=now,
            supersedes=supersedes,
            note=note,
        )

    def _human_audit(
        self, request: QuotationRequest, record: DecisionRecord, effect: RequestState, now: datetime
    ) -> AuditEvent:
        # A human decision keeps ``by``, as today's desk events do.
        return AuditEvent(
            request_id=request.request_id,
            event=(
                AuditEventType.MANUAL_REVIEW_RESOLVED
                if effect is RequestState.RESOLVED
                else AuditEventType.STATE_CHANGED
            ),
            at=now,
            detail={"decision_id": record.decision_id, "by": record.by, "note": record.note},
        )

    # -- actions ---------------------------------------------------------------

    def confirm(
        self,
        suggestion_id: str,
        *,
        by: str,
        note: str,
        expected_version: int,
        gates: Gates | None = None,
    ) -> DecisionRecord:
        """Accept a ``suggest`` decision (§12.2). Applies the transition and any
        legal workflow edge when every gate is clear."""
        who, why = self._named(by, note)
        suggestion = next(
            (d for d in self._store.ci_decisions() if d.decision_id == suggestion_id), None
        )
        if suggestion is None or suggestion.level != "suggest":
            raise IllegalTransition("There is no such suggestion.")
        rid = suggestion.request_id
        row = self._current(rid, expected_version)
        made_on = str(suggestion.facts.get("request_revision", ""))
        if made_on and made_on != self._store.request_revision(rid):
            # §11.2: the request, thread or draft changed after the suggestion
            # (for example a person settled it on an older release while
            # fenced). An earlier decision is never re-applied to new state.
            raise IllegalTransition("The conversation changed; review it again.")
        request: QuotationRequest | None = self._store.get_request(rid)
        if request is None:
            raise IllegalTransition(f"There is no request {rid}.")
        now = self._clock.now()
        gated = gates or Gates(mode=False)
        effect = None
        if not [g for g in gated.closed() if g != "G-MODE"]:
            effect = workflow_effect(
                request.state,
                suggestion.to_status,
                employee_quoted=suggestion.category == "employee_quoted",
            )
        record = self._record(
            rid,
            by=who,
            note=why,
            to_status=suggestion.to_status,
            owner=suggestion.owner,
            from_status=row.status if row else suggestion.from_status,
            category=suggestion.category or "confirm",
            expected_version=expected_version,
            now=now,
            supersedes=suggestion.decision_id,
            evidence=suggestion.evidence,
            effect=effect,
        )
        stamp = str(suggestion.facts.get("analysed_through", ""))
        through = datetime.fromisoformat(stamp) if stamp else None
        status = self._next(row, rid, record, through)
        workflow_request = audit = None
        if effect is not None:
            workflow_request = request.model_copy(
                update={"state": effect, "settled_at": now}
                | (
                    {"resolved_by": who, "resolved_at": now, "resolution_note": why}
                    if effect is RequestState.RESOLVED
                    else {}
                )
            )
            audit = self._human_audit(request, record, effect, now)
        self._commit(
            record,
            status,
            expected_version,
            effect=effect,
            workflow_request=workflow_request,
            audit=audit,
        )
        return record

    def override(
        self,
        request_id: str,
        *,
        to_status: BusinessStatus,
        owner: Owner,
        by: str,
        note: str,
        reason_category: str,
        expected_version: int,
    ) -> DecisionRecord:
        """Set any business status with a note and a reason category (§12.2).
        Pins the status: automation may then move it only towards visibility
        (M-1, R-VIS-4). Status only: no workflow edge."""
        who, why = self._named(by, note)
        if not reason_category.strip():
            raise IllegalTransition("A reason category is required.")
        row = self._current(request_id, expected_version)
        if self._store.get_request(request_id) is None:
            raise IllegalTransition(f"There is no request {request_id}.")
        record = self._record(
            request_id,
            by=who,
            note=why,
            to_status=to_status,
            owner=owner,
            from_status=row.status if row else None,
            category=f"override:{reason_category.strip()[:60]}",
            expected_version=expected_version,
            now=self._clock.now(),
        )
        status = self._next(row, request_id, record, record.at).model_copy(
            update={"pinned_by_human": True}
        )
        self._commit(record, status, expected_version)
        return record

    def reverse(
        self, target_id: str, *, by: str, note: str, expected_version: int
    ) -> DecisionRecord:
        """Supersede decision ``target_id`` (§12.3): the status returns to its
        ``from_status`` with owner us, so the enquiry is visible at once. A
        workflow edge is never undone; a successor carries the work instead."""
        who, why = self._named(by, note)
        target = next((d for d in self._store.ci_decisions() if d.decision_id == target_id), None)
        if target is None:
            raise IllegalTransition("There is no such decision.")
        rid = target.request_id
        row = self._current(rid, expected_version)
        if row is not None and row.last_decision_id != target.decision_id:
            raise IllegalTransition("A later decision exists; reverse that one first.")
        request: QuotationRequest | None = self._store.get_request(rid)
        if request is None:
            raise IllegalTransition(f"There is no request {rid}.")
        now = self._clock.now()
        back = target.from_status or BusinessStatus.OPEN
        if back in (BusinessStatus.NEW, BusinessStatus.EXCLUDED, BusinessStatus.LINKED):
            back = BusinessStatus.OPEN if back is BusinessStatus.NEW else back
        record = self._record(
            rid,
            by=who,
            note=why,
            to_status=back,
            owner="us",
            from_status=row.status if row else target.to_status,
            category="reverse",
            expected_version=expected_version,
            now=now,
            supersedes=target.decision_id,
            evidence=target.evidence,
        )
        status = self._next(row, rid, record, record.at).model_copy(update={"owner": "us"})
        new_requests: tuple[QuotationRequest, ...] = ()
        if target.workflow_effect is not None and request.state in TERMINAL_STATES:
            successor = self._successor(request, target, who)
            new_requests = (successor,)
            status = status.model_copy(update={"successor_request_id": successor.request_id})
        self._commit(record, status, expected_version, new_requests=new_requests)
        return record

    def reject(
        self, suggestion_id: str, *, by: str, note: str, expected_version: int
    ) -> DecisionRecord:
        """Turn a ``suggest`` decision down (§15.5). The status is unchanged; the
        human decision supersedes the suggestion, so it is never offered again
        for the same analysis, and it can itself be reversed."""
        who, why = self._named(by, note)
        suggestion = next(
            (d for d in self._store.ci_decisions() if d.decision_id == suggestion_id), None
        )
        if suggestion is None or suggestion.level != "suggest":
            raise IllegalTransition("There is no such suggestion.")
        rid = suggestion.request_id
        row = self._current(rid, expected_version)
        if self._store.get_request(rid) is None:
            raise IllegalTransition(f"There is no request {rid}.")
        current = row.status if row else suggestion.from_status or BusinessStatus.OPEN
        record = self._record(
            rid,
            by=who,
            note=why,
            to_status=current,
            owner=row.owner if row else "us",
            from_status=current,
            category="reject",
            expected_version=expected_version,
            now=self._clock.now(),
            supersedes=suggestion.decision_id,
            evidence=suggestion.evidence,
        )
        self._commit(record, self._next(row, rid, record, record.at), expected_version)
        return record

    def link(
        self,
        request_id: str,
        *,
        canonical_request_id: str,
        by: str,
        note: str,
        expected_version: int,
    ) -> DecisionRecord:
        """Mark a request as a follow-up of another (§12.2): LINKED, with the
        same validations as the legacy follow-up reconciliation. Status only."""
        who, why = self._named(by, note)
        if canonical_request_id == request_id:
            raise IllegalTransition("A request cannot follow up itself.")
        if request_id.split(":", 1)[0] != canonical_request_id.split(":", 1)[0]:
            raise IllegalTransition("Follow-up crosses mailbox ownership.")
        own = self._store.get_request(request_id)
        target = self._store.get_request(canonical_request_id)
        if own is None or target is None:
            raise IllegalTransition("Follow-up must name an existing original enquiry.")
        if own.client_address.casefold() != target.client_address.casefold():
            raise IllegalTransition("Follow-up must name the same customer's enquiry.")
        target_row = self._store.ci_status(canonical_request_id)
        if target_row is not None and target_row.status is BusinessStatus.LINKED:
            raise IllegalTransition("Link to the original enquiry, not to another follow-up.")
        row = self._current(request_id, expected_version)
        record = self._record(
            request_id,
            by=who,
            note=why,
            to_status=BusinessStatus.LINKED,
            owner="none",
            from_status=row.status if row else None,
            category="link",
            expected_version=expected_version,
            now=self._clock.now(),
            extra={"canonical_request_id": canonical_request_id},
        )
        status = self._next(row, request_id, record, record.at).model_copy(
            update={"canonical_request_id": canonical_request_id, "pinned_by_human": True}
        )
        self._commit(record, status, expected_version)
        return record

    def unlink(
        self, request_id: str, *, by: str, note: str, expected_version: int
    ) -> DecisionRecord:
        """Undo LINKED: the request is its own enquiry again, re-derived from
        its workflow state with owner us (visible at once)."""
        from translog_quote.domain.conversation.status import derive_legacy_status

        who, why = self._named(by, note)
        row = self._current(request_id, expected_version)
        if row is None or row.status is not BusinessStatus.LINKED:
            raise IllegalTransition("This request is not linked.")
        request: QuotationRequest | None = self._store.get_request(request_id)
        if request is None:
            raise IllegalTransition(f"There is no request {request_id}.")
        status, _owner = derive_legacy_status(request.state, None, request.manual_review_notes)
        record = self._record(
            request_id,
            by=who,
            note=why,
            to_status=status,
            owner="us",
            from_status=row.status,
            category="unlink",
            expected_version=expected_version,
            now=self._clock.now(),
            supersedes=row.last_decision_id,
        )
        updated = self._next(row, request_id, record, record.at).model_copy(
            update={"canonical_request_id": None}
        )
        self._commit(record, updated, expected_version)
        return record

    def restore(
        self, request_id: str, *, by: str, note: str, expected_version: int
    ) -> DecisionRecord:
        """Restore excluded correspondence as an enquiry (§12.2, §15.4):
        EXCLUDED → NEW with owner us. Status only; reversible with
        :meth:`reverse`, which returns it to EXCLUDED."""
        who, why = self._named(by, note)
        row = self._current(request_id, expected_version)
        request: QuotationRequest | None = self._store.get_request(request_id)
        if request is None:
            raise IllegalTransition(f"There is no request {request_id}.")
        excluded = (row is not None and row.status is BusinessStatus.EXCLUDED) or (
            row is None and self._legacy_kind(request_id) == "non_quotation"
        )
        if not excluded:
            raise IllegalTransition("Only excluded correspondence can be restored.")
        record = self._record(
            request_id,
            by=who,
            note=why,
            to_status=BusinessStatus.NEW,
            owner="us",
            from_status=BusinessStatus.EXCLUDED,
            category="restore",
            expected_version=expected_version,
            now=self._clock.now(),
        )
        updated = self._next(row, request_id, record, record.at).model_copy(
            update={"pinned_by_human": True}
        )
        self._commit(record, updated, expected_version)
        return record

    def mirror_reconciliation(
        self, request_id: str, *, kind: str, by: str, note: str
    ) -> DecisionRecord | None:
        """§12.2: the legacy ``request/reconcile`` is mirrored into
        ``ci:decisions`` so the old and new views agree. Called only while the
        engine is on. A request that already has a newer row keeps it."""
        from translog_quote.domain.conversation.status import derive_legacy_status

        row: ConversationStatus | None = self._store.ci_status(request_id)
        request: QuotationRequest | None = self._store.get_request(request_id)
        if request is None:
            return None
        status, owner = derive_legacy_status(request.state, kind, ())
        record = self._record(
            request_id,
            by=by.strip() or "unknown",
            note=" ".join(note.split()) or f"Legacy reconciliation: {kind}.",
            to_status=status,
            owner=owner,
            from_status=row.status if row else None,
            category=f"legacy:reconcile:{kind}",
            expected_version=row.version if row else 0,
            now=self._clock.now(),
        )
        self._commit(
            record, self._next(row, request_id, record, record.at), row.version if row else 0
        )
        return record

    def _legacy_kind(self, request_id: str) -> str | None:
        reviews = getattr(self._store, "all_reconciliations", None)
        decision = reviews().get(request_id) if callable(reviews) else None
        return getattr(decision, "kind", None)

    def rederive(
        self, request_id: str, *, by: str, note: str, expected_version: int
    ) -> DecisionRecord:
        """Re-derive a status from the request's current workflow state
        (§13.7 rule 3): after a fence, or an older writer, changed it. A
        human decision, so the ledger shows who accepted the re-derivation.
        Status only. The next analysis starts from it, and only messages after
        the legacy close (if closed) count as new."""
        from translog_quote.domain.conversation.status import (
            CLOSED_STATUSES,
            derive_legacy_status,
        )

        who, why = self._named(by, note)
        row = self._current(request_id, expected_version)
        request: QuotationRequest | None = self._store.get_request(request_id)
        if request is None:
            raise IllegalTransition(f"There is no request {request_id}.")
        status, owner = derive_legacy_status(request.state, None, request.manual_review_notes)
        record = self._record(
            request_id,
            by=who,
            note=why,
            to_status=status,
            owner=owner,
            from_status=row.status if row else None,
            category="fence:rederive",
            expected_version=expected_version,
            now=self._clock.now(),
        )
        settled = request.settled_at or request.resolved_at
        updated = self._next(row, request_id, record, None).model_copy(
            update={
                "pinned_by_human": False,
                "analysed_revision": None,
                "analysed_through": settled if status in CLOSED_STATUSES else None,
            }
        )
        self._commit(record, updated, expected_version)
        return record

    # -- internals -------------------------------------------------------------

    @staticmethod
    def _next(
        row: ConversationStatus | None,
        request_id: str,
        record: DecisionRecord,
        through: datetime | None,
    ) -> ConversationStatus:
        """The row after a human decision. ``through``: what the person decided
        on (the suggestion's analysis, or everything up to now)."""
        base = row or ConversationStatus(request_id=request_id, count_identity=root_of(request_id))
        return base.model_copy(
            update={
                "request_id": request_id,
                "status": record.to_status,
                "owner": record.owner,
                "owner_reason": record.category or "",
                "last_decision_id": record.decision_id,
                "count_identity": base.count_identity or root_of(request_id),
                "analysed_through": max(
                    (t for t in (base.analysed_through, through) if t is not None), default=None
                ),
                "version": base.version + 1,
            }
        )

    def _successor(
        self, request: QuotationRequest, target: DecisionRecord, who: str
    ) -> QuotationRequest:
        archived = self._store.ci_archive(target.decision_id) or {}
        source = archived.get("request") or request.model_dump(mode="json")
        original = QuotationRequest.model_validate(source)
        root = root_of(request.request_id)
        taken = [
            parsed[1]
            for stored in self._store.all_requests()
            if (parsed := parse_successor(stored.request_id)) is not None and parsed[0] == root
        ]
        new_id = successor_id(root, max(taken, default=0) + 1)
        note = (
            f"{MARKED_UNRESOLVED_PREFIX}{who}: reversal of decision {target.decision_id}. "
            f"Reopened from {request.request_id}, which is kept unchanged. Nothing is priced "
            "or sent automatically from a reopened request."
        )
        return QuotationRequest(
            request_id=new_id,
            state=RequestState.MANUAL_REVIEW,
            record=original.record.model_copy(update={"request_id": new_id}),
            client_address=original.client_address,
            manual_review_notes=(note,),
        )

"""Passive dashboard views over durable evidence, independent of Gmail sessions.

Only LiveRequest (the presentation dataclass) is reused. LiveSession and its
restore/reconciliation code are never constructed here. No operational method
is exposed by these views. Active sessions win on an explicitly matching
mailbox identity when composing a normal live dashboard.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from translog_quote.domain.conversation.reconciliation import Reconciliation
from translog_quote.domain.validation import ValidationResult
from translog_quote.domain.workflow import TERMINAL_STATES, RequestState
from translog_quote.interface.jobs.automation import AutomationStatus
from translog_quote.interface.web.history_store import (
    HistoryManifest,
    MailboxHistory,
    RedisHistoryReader,
)
from translog_quote.interface.web.live_session import LiveRequest
from translog_quote.pipeline.audit import AuditEventType

if TYPE_CHECKING:
    from translog_quote.config import Settings
    from translog_quote.interface.web.demonstration import Demonstration
    from translog_quote.interface.web.live_session import LiveSession
    from translog_quote.interface.web.multi_account_session import MultiAccountSession
    from translog_quote.pipeline.audit import AuditEvent


@dataclass
class Evidence:
    events: list[AuditEvent] = field(default_factory=list)


class HistoricalMailbox:
    """Serializer facts only; missing facts remain missing, not recalculated."""

    operations_mode = True
    last_poll_new = 0
    skipped_internal = 0
    blocked_messages = 0
    outside_demonstration = 0
    last_poll_at: datetime | None = None
    last_poll_error: str | None = None
    send_authorization_revoked = False
    worker_status = "unknown"
    approver_address = ""
    general_cargo_label = ""

    def __init__(self, stored: MailboxHistory, status: AutomationStatus) -> None:
        self.stored = stored
        self.mailbox_address = stored.mapping.address
        self.automation_status = status
        self.audit = Evidence(stored.events)
        self.demonstration: Demonstration = stored.demonstration
        self.requests: dict[str, LiveRequest] = {}
        # The live pipeline saves new clarification requests in the draft
        # checkpoint before it writes a committed request. Prefer the committed
        # record whenever both exist.
        self.persisted_requests = {
            identity: draft.request for identity, draft in stored.drafts.items()
        } | stored.requests
        for identity, request in self.persisted_requests.items():
            draft = stored.drafts.get(identity)
            thread = stored.threads.get(identity)
            if thread is None and draft is not None and identity not in stored.requests:
                thread = draft.thread
            messages = list(thread.message_ids) if thread is not None else []
            # Only fields actually persisted in QuotationRequest are copied.
            # Empty validation is a serializer placeholder, explicitly replaced
            # with unavailable in the API; today's validator must never run.
            row = LiveRequest(
                request_id=identity,
                client_address=request.client_address,
                state=request.state,
                record=request.record,
                validation=ValidationResult(),
                messages=messages,
                last_message_id=messages[-1] if messages else None,
                operator_goods_type=request.operator_goods_type,
                operator_goods_type_fingerprint=request.operator_goods_type_fingerprint,
                operator_goods_type_by=request.operator_goods_type_by,
                manual_review_notes=request.manual_review_notes,
                resolved_by=request.resolved_by,
                resolved_at=request.resolved_at,
                final_reply_text=request.final_reply_text,
                resolution_note=request.resolution_note,
                rate_preference=request.rate_preference,
                settled_at=request.settled_at,
                quotation_sent=request.state is RequestState.QUOTATION_SENT,
                history=request.state in TERMINAL_STATES
                and request.state is not RequestState.MANUAL_REVIEW,
            )
            if draft is not None:
                # Preserve a stale draft as evidence too. Never replace the
                # authoritative request state with a draft's checkpoint state.
                row.subject = draft.subject
                row.enquiry = draft.enquiry
                row.clarification = draft.draft.message
                row.clarification_delivery_uncertain = identity in stored.claims
            sent = [
                e
                for e in stored.events
                if e.request_id == identity and e.event is AuditEventType.CLARIFICATION_SENT
            ]
            if sent and isinstance(sent[-1].detail.get("by"), str):
                row.clarification_sent_by = sent[-1].detail["by"]
            reviews = [
                e
                for e in stored.events
                if e.request_id == identity and e.event is AuditEventType.REQUEST_RECONCILED
            ]
            if reviews:
                row.reconciliation = Reconciliation.model_validate(
                    {**reviews[-1].detail, "employee_response": request.final_reply_text}
                )
            self.requests[identity] = row

    def now(self) -> datetime:
        return datetime.now(UTC)

    def in_demonstration(self, request_id: str) -> bool:
        return True

    def goods_type_hold_options(self) -> list[str]:
        return []

    def goods_type_hold_reason(self, request: LiveRequest) -> str | None:
        return None


class HistoricalView:
    """A collection understood by the existing pure serializers, with no actions."""

    operations_mode = True
    last_poll_new = 0
    skipped_internal = 0
    blocked_messages = 0
    outside_demonstration = 0
    last_poll_at: datetime | None = None
    last_poll_error: str | None = None
    approver_address = ""

    def __init__(
        self,
        sessions: dict[str, LiveSession | HistoricalMailbox],
        status: AutomationStatus,
        availability: list[dict[str, object]],
    ) -> None:
        self.sessions = sessions
        self.automation_status = status
        self.availability = availability
        self.audit = Evidence(
            sorted(
                [event for session in sessions.values() for event in session.audit.events],
                key=lambda event: event.at,
            )
        )

    def metadata(self, slot: str | None) -> dict[str, object]:
        visible = [row for row in self.availability if slot is None or row["account"] == slot]
        return {
            "mailboxes": visible,
            "complete": bool(visible) and all(row["complete"] for row in visible),
            "read_only": all(
                isinstance(s, HistoricalMailbox)
                for k, s in self.sessions.items()
                if slot is None or k == slot
            ),
            "source": "durable Redis records; Gmail connectivity is separate",
        }


class HistoricalProvider:
    """Bounded read cache; refreshes never touch operational stores or grants."""

    def __init__(self, manifest: HistoryManifest, reader: RedisHistoryReader | None) -> None:
        self.manifest = manifest
        self.reader = reader
        self._at = float("-inf")
        self._histories: dict[str, MailboxHistory] = {}
        self._status = AutomationStatus.unknown("historical store not configured")

    def resolve_slot(self, roster_slot: str) -> str:
        return next(
            (row.slot for row in self.manifest.mailboxes if row.roster_slot == roster_slot),
            roster_slot,
        )

    def matches_live_identity(self, slot: str, active: LiveSession) -> bool:
        mapping = next((row for row in self.manifest.mailboxes if row.slot == slot), None)
        if mapping is None:
            return True
        namespace = active.account.state_id if active.account is not None else "default"
        return (
            namespace == mapping.namespace
            and (active.mailbox_address or "").strip().lower() == mapping.address
        )

    def require_replay_watermarks(self, slots: tuple[str, ...]) -> None:
        self.view()
        for slot in slots:
            history = self._histories.get(slot)
            if (
                history is None
                or not history.available
                or history.problems
                or history.demonstration.last_poll_watermark is None
            ):
                raise ValueError("active mailbox history or replay watermark unavailable")

    def view(self, live: LiveSession | MultiAccountSession | None = None) -> HistoricalView:
        from translog_quote.interface.web.multi_account_session import MultiAccountSession

        active_sessions: dict[str, LiveSession] = {}
        if isinstance(live, MultiAccountSession):
            active_sessions = live.sessions
        elif live is not None:
            namespace = live.account.state_id if live.account is not None else "default"
            matching = [
                r
                for r in self.manifest.mailboxes
                if r.namespace == namespace
                and r.address == (live.mailbox_address or "").strip().lower()
            ]
            if len(matching) != 1:
                raise ValueError(
                    "single live mailbox requires an exact historical identity mapping"
                )
            active_sessions = {matching[0].slot: live}
        if self.reader is not None:
            # A slot with a live session is served from it (or refused on an
            # identity change) below, so its stored history is never shown:
            # re-reading it every 30 s only cost Redis bandwidth.
            stale = time.monotonic() - self._at >= 30
            for row in self.manifest.mailboxes:
                if row.slot in active_sessions:
                    self._histories.pop(row.slot, None)
                elif stale or row.slot not in self._histories:
                    self._histories[row.slot] = self.reader.read(row)
            if stale:
                self._status = self.reader.automation_status()
                self._at = time.monotonic()
        sessions: dict[str, LiveSession | HistoricalMailbox] = {
            slot: HistoricalMailbox(history, self._status)
            for slot, history in self._histories.items()
            if history.available
        }
        availability: dict[str, dict[str, object]] = {
            row.slot: {
                "account": row.slot,
                "address": row.address,
                "source": "historical",
                "gmail_connected": False,
                "available": bool((history := self._histories.get(row.slot)) and history.available),
                "complete": bool(history and history.available and not history.problems),
                "problems": sorted(set(history.problems)) if history else ["history unavailable"],
                "record_counts": history.counts if history else {},
            }
            for row in self.manifest.mailboxes
        }
        for slot, active in active_sessions.items():
            if not self.matches_live_identity(slot, active):
                # A slot handed to another address must never inherit the
                # old owner's namespace. Refuse the ambiguous read entirely.
                sessions.pop(slot, None)
                availability[slot].update(
                    available=False,
                    complete=False,
                    gmail_connected=False,
                    problems=["mailbox identity changed"],
                )
                continue
            sessions[slot] = active
            availability[slot] = {
                "account": slot,
                "address": active.mailbox_address,
                "source": "live",
                "gmail_connected": active.last_poll_error is None,
                "available": True,
                "complete": True,
                "problems": [],
            }
        return HistoricalView(sessions, self._status, list(availability.values()))

    def close(self) -> None:
        if self.reader is not None:
            self.reader.close()


def build_historical_provider(settings: Settings) -> HistoricalProvider:
    from translog_quote import bootstrap

    path = settings.demo.history_manifest
    inline = settings.demo.history_manifest_json
    if path is not None and inline is not None:
        raise ValueError("supply only one historical namespace manifest")
    raw = path.read_bytes() if path is not None else inline
    manifest = (
        HistoryManifest.model_validate_json(raw)
        if raw is not None
        else HistoryManifest(mailboxes=())
    )
    if manifest.mailboxes and settings.demo.durable_backend != "redis":
        raise ValueError("historical viewing requires the explicitly configured Redis backend")
    reader = (
        RedisHistoryReader(bootstrap.build_redis_client(settings)) if manifest.mailboxes else None
    )
    return HistoricalProvider(manifest, reader)

"""MultiAccountSession — many LiveSessions presented as one to the dashboard.

Owns one :class:`LiveSession` per configured Gmail account and routes every
per-request action to the session that owns the mailbox the request arrived on,
so a reply always leaves from the account that received it. It presents the same
surface a single ``LiveSession`` does (``poll``, ``requests``, ``audit``,
``decide``, …) so the server and the serializer treat one mailbox and sixteen
identically.

Requests are identified by their namespaced id (``"<account_id>:<id>"``), which
is globally unique and carries its owner, so routing is a prefix split.

The WebCargo worker and the Redis/RQ queue stay shared and account-blind: each
``LiveSession`` enqueues to the one queue and polls its own request's job;
nothing here touches either.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from translog_quote.config import resolve_gmail_accounts
from translog_quote.errors import PermanentFailure
from translog_quote.interface.jobs import WORKER_UNKNOWN
from translog_quote.interface.jobs.automation import build_automation_control
from translog_quote.interface.web.live_session import LiveSequenceError, LiveSession
from translog_quote.observability import get_logger

if TYPE_CHECKING:
    import datetime

    from translog_quote.config import Settings
    from translog_quote.interface.jobs.automation import AutomationStatus
    from translog_quote.interface.web.live_session import LiveRequest
    from translog_quote.pipeline.audit import AuditEvent

_log = get_logger("interface.web.multi_account_session")


class _MergedAudit:
    """The audit trails of every account, concatenated and time-ordered.

    Only ``events`` is read (the serializer's top-level audit block); per-request
    timelines are rendered from each owning session's own audit."""

    def __init__(self, sessions: dict[str, LiveSession]) -> None:
        self._sessions = sessions

    @property
    def events(self) -> list[AuditEvent]:
        merged: list[AuditEvent] = []
        for session in self._sessions.values():
            merged.extend(session.audit.events)
        merged.sort(key=lambda event: event.at)
        return merged


class MultiAccountSession:
    """Sixteen mailboxes, one session surface for the dashboard."""

    def __init__(self, settings: Settings, sessions: dict[str, LiveSession]) -> None:
        if not sessions:
            raise PermanentFailure(
                "No enabled Gmail accounts configured; a multi-account session needs at least one."
            )
        self._settings = settings
        self.sessions = sessions
        self.audit = _MergedAudit(sessions)
        self.approver_address = settings.gmail.approver_address or ""
        # Aggregated poll telemetry, recomputed on every poll.
        self.last_poll_new = 0
        self.skipped_internal = 0
        self.blocked_messages = 0
        self.outside_demonstration = 0
        self.last_poll_at: datetime.datetime | None = None
        self.last_poll_error: str | None = None
        self.worker_status: str = WORKER_UNKNOWN

    @classmethod
    def build(cls, settings: Settings) -> MultiAccountSession:
        """One :class:`LiveSession` per ENABLED configured account, all sharing
        the ONE desk-wide automation pause flag."""
        automation = build_automation_control(settings)
        sessions = {
            account.account_id: LiveSession(settings, account=account, automation=automation)
            for account in resolve_gmail_accounts(settings)
            if account.enabled
        }
        return cls(settings, sessions)

    # ------------------------------------------------------------- routing --

    def _owner(self, request_id: str) -> LiveSession:
        """The session that owns a request, by its ``<account_id>:`` prefix."""
        prefix = request_id.split(":", 1)[0] if ":" in request_id else None
        if prefix is not None and prefix in self.sessions:
            return self.sessions[prefix]
        if len(self.sessions) == 1:
            return next(iter(self.sessions.values()))
        for session in self.sessions.values():
            if request_id in session.requests:
                return session
        raise LiveSequenceError(f"There is no request {request_id}.")

    def account_of(self, request_id: str) -> str:
        """The account id that owns a request — its namespaced prefix."""
        for account_id, session in self.sessions.items():
            if request_id in session.requests:
                return account_id
        if ":" in request_id:
            return request_id.split(":", 1)[0]
        return next(iter(self.sessions))

    # ----------------------------------------------------- unified surface --

    @property
    def requests(self) -> dict[str, LiveRequest]:
        merged: dict[str, LiveRequest] = {}
        for session in self.sessions.values():
            merged.update(session.requests)
        return merged

    @property
    def operations_mode(self) -> bool:
        return next(iter(self.sessions.values())).operations_mode

    def in_demonstration(self, request_id: str) -> bool:
        return self._owner(request_id).in_demonstration(request_id)

    def goods_type_hold_options(self) -> list[str]:
        # Same configuration for every account, so any session answers.
        return next(iter(self.sessions.values())).goods_type_hold_options()

    @property
    def general_cargo_label(self) -> str:
        return next(iter(self.sessions.values())).general_cargo_label

    def start_demonstration(self) -> None:
        for session in self.sessions.values():
            session.start_demonstration()

    # ---------------------------------------------------- automation pause --

    @property
    def automation_status(self) -> AutomationStatus:
        """One shared flag: every account session read the same one on its
        last poll, so the first session's cached view answers for the desk."""
        return next(iter(self.sessions.values())).automation_status

    def pause_automation(self, *, by: str, reason: str = "") -> AutomationStatus:
        """Desk-wide: the flag is written once (through the first session, which
        validates the operator and refuses a double pause), then mirrored into
        every account session's cached view so the next snapshot agrees."""
        status = next(iter(self.sessions.values())).pause_automation(by=by, reason=reason)
        for session in self.sessions.values():
            session.automation_status = status
        return status

    def resume_automation(self, *, by: str) -> AutomationStatus:
        status = next(iter(self.sessions.values())).resume_automation(by=by)
        for session in self.sessions.values():
            session.automation_status = status
        return status

    def resume_operations(self) -> None:
        for session in self.sessions.values():
            session.resume_operations()

    def poll(self) -> None:
        """Poll every account, each isolated: one account's failed poll records
        its own error and never stops the others. Telemetry is aggregated."""
        new = internal = blocked = outside = 0
        last_at: datetime.datetime | None = None
        first_error: str | None = None
        worker = WORKER_UNKNOWN
        for account_id, session in self.sessions.items():
            try:
                session.poll()
            except Exception as exc:  # noqa: BLE001 - one account must not stop the rest
                session.last_poll_error = type(exc).__name__
                _log.warning("Mailbox poll failed for account %s: %s", account_id, exc)
            new += session.last_poll_new
            internal += session.skipped_internal
            blocked += session.blocked_messages
            outside += session.outside_demonstration
            if session.last_poll_at is not None and (
                last_at is None or session.last_poll_at > last_at
            ):
                last_at = session.last_poll_at
            if first_error is None and session.last_poll_error is not None:
                first_error = session.last_poll_error
            worker = session.worker_status  # shared worker; every session agrees
        self.last_poll_new = new
        self.skipped_internal = internal
        self.blocked_messages = blocked
        self.outside_demonstration = outside
        self.last_poll_at = last_at
        self.last_poll_error = first_error
        self.worker_status = worker

    def approve_clarification(
        self, *, by: str, request_id: str | None = None, body_text: str | None = None
    ) -> None:
        if request_id is None:
            raise LiveSequenceError(
                "A clarification approval must name a request in multi-account mode."
            )
        self._owner(request_id).approve_clarification(
            by=by, request_id=request_id, body_text=body_text
        )

    def decide(
        self,
        request_id: str,
        *,
        choice: str,
        by: str,
        reason: str = "",
        option: str | None = None,
        rate_ref: str | None = None,
        client_note: str | None = None,
        internal_note: str | None = None,
        body_text: str | None = None,
    ) -> LiveRequest:
        return self._owner(request_id).decide(
            request_id,
            choice=choice,
            by=by,
            reason=reason,
            option=option,
            rate_ref=rate_ref,
            client_note=client_note,
            internal_note=internal_note,
            body_text=body_text,
        )

    def preview_quotation(
        self,
        request_id: str,
        *,
        option: str | None = None,
        rate_ref: str | None = None,
        client_note: str | None = None,
    ) -> dict[str, str]:
        return self._owner(request_id).preview_quotation(
            request_id, option=option, rate_ref=rate_ref, client_note=client_note
        )

    def decide_goods_type(
        self, request_id: str, *, goods_type: str, by: str, confirm_general_cargo: bool = False
    ) -> None:
        self._owner(request_id).decide_goods_type(
            request_id, goods_type=goods_type, by=by, confirm_general_cargo=confirm_general_cargo
        )

    def decline_goods_type(self, request_id: str, *, by: str, note: str = "") -> None:
        self._owner(request_id).decline_goods_type(request_id, by=by, note=note)

    def goods_type_hold_reason(self, request: LiveRequest) -> str | None:
        # Config (special handling, catalog) is identical across accounts and the
        # reason reads only that plus the request's own record, so any session
        # answers.
        return next(iter(self.sessions.values())).goods_type_hold_reason(request)

    def send_manual_email(self, request_id: str, *, by: str, subject: str, body: str) -> None:
        # Routed to the owning session, so the request's own account mailbox and
        # thread are used — never another account's.
        self._owner(request_id).send_manual_email(
            request_id, by=by, subject=subject, body=body
        )

    def resolve_manual_review(self, request_id: str, *, by: str, note: str = "") -> LiveRequest:
        return self._owner(request_id).resolve_manual_review(request_id, by=by, note=note)

    def close_clarification(self, request_id: str, *, by: str, note: str = "") -> LiveRequest:
        return self._owner(request_id).close_clarification(request_id, by=by, note=note)

    def close(self) -> None:
        """Release every account session's pooled connections."""
        for session in self.sessions.values():
            session.close()

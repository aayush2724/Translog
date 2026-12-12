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

import concurrent.futures
import threading
import time
from typing import TYPE_CHECKING, Any

from translog_quote import bootstrap
from translog_quote.config import resolve_gmail_accounts
from translog_quote.errors import GmailAuthorizationRevoked, PermanentFailure
from translog_quote.interface.jobs import WORKER_UNKNOWN
from translog_quote.interface.jobs.automation import build_automation_control
from translog_quote.interface.web.live_session import LiveSequenceError, LiveSession
from translog_quote.interface.web.onboarding import SLOT_IDS
from translog_quote.observability import get_logger

if TYPE_CHECKING:
    import datetime
    from collections.abc import Callable

    from translog_quote.config import Settings
    from translog_quote.domain.conversation.reconciliation import Reconciliation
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

    def __init__(
        self,
        settings: Settings,
        sessions: dict[str, LiveSession],
        *,
        disabled: Callable[[], frozenset[str]] | None = None,
    ) -> None:
        if not sessions:
            raise PermanentFailure(
                "No enabled Gmail accounts configured; a multi-account session needs at least one."
            )
        self._settings = settings
        self.sessions = sessions
        self.audit = _MergedAudit(sessions)
        # Hosted mailboxes connected while the process runs. A new session is
        # built by whoever connected it, outside the server lock, and joins the
        # dict only inside ``poll()`` (which runs under that lock), so nothing
        # iterating ``sessions`` ever sees it change underneath.
        self._pending: dict[str, LiveSession] = {}
        self._reconnected: set[str] = set()
        self._pending_lock = threading.Lock()
        self._message_locks = tuple(threading.Lock() for _ in range(64))
        for account_id, session in sessions.items():
            self._coordinate_session(account_id, session)
        self._disabled_source = disabled
        self._last_disabled: frozenset[str] = frozenset()
        self._disabled_known = False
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
    def build(
        cls, settings: Settings, *, disabled: Callable[[], frozenset[str]] | None = None
    ) -> MultiAccountSession:
        """One :class:`LiveSession` per ENABLED configured account, all sharing
        the ONE desk-wide automation pause flag.

        File-based accounts come first and always win. When hosted onboarding is
        switched on, every slot that also has a stored credential is added; a
        hosted slot that cannot be built is logged and left out, never fatal.
        """
        automation = build_automation_control(settings)
        file_accounts = resolve_gmail_accounts(settings)
        sessions: dict[str, LiveSession] = {}
        if settings.onboarding.active_slots is not None:
            from translog_quote.interface.web.stage_hosted_roster import expected_accounts

            expected = expected_accounts(settings)
            if {account.account_id: account for account in file_accounts} != {
                account.account_id: account for account in expected
            }:
                raise ValueError("account files do not match the authorized hosted roster")
            for account in expected:
                sessions[account.account_id] = LiveSession(
                    settings, account=account, automation=automation
                )
            return cls(settings, sessions, disabled=disabled)

        for account in file_accounts:
            if account.enabled:
                acc_id = account.account_id
                sessions[acc_id] = LiveSession(
                    settings,
                    account=account,
                    automation=automation,
                )
        taken = {account.account_id for account in file_accounts}
        for account in bootstrap.resolve_hosted_accounts(settings, SLOT_IDS, taken=taken):
            try:
                acc_id = account.account_id
                sessions[acc_id] = LiveSession(
                    settings,
                    account=account,
                    automation=automation,
                )
            except Exception as exc:  # noqa: BLE001 - one hosted slot must not stop the service
                _log.warning("Hosted mailbox %s was not started: %s", account.account_id, exc)
        return cls(settings, sessions, disabled=disabled)

    # ----------------------------------------------------- hosted mailboxes --

    def _coordinate_session(self, account_id: str, session: LiveSession) -> None:
        def cross_seen(message_id: str) -> bool:
            return any(
                other.message_seen(message_id)
                for other_id, other in self.sessions.items()
                if other_id != account_id
            )

        session.coordinate_messages(
            extra_seen=cross_seen,
            message_guard=lambda message_id: self._message_locks[
                hash(message_id) % len(self._message_locks)
            ],
        )

    def connect_hosted(self, slot: str) -> None:
        """A credential was just stored for ``slot``.

        Safe from any thread and without the server lock: a mailbox that already
        has a session only has its old refusals forgotten (the credential is read
        at each refresh, so nothing is rebuilt); a new one has its session built
        here and joins at the next poll. A slot handed to a DIFFERENT mailbox
        gets a fresh session that replaces the old one at the next poll: the old
        one is bound to the previous address, and keeping it would poll the wrong
        mailbox and send its approvals from the new person's address.
        """
        if self._settings.onboarding.active_slots is not None:
            return
        accounts = bootstrap.resolve_hosted_accounts(self._settings, [slot])
        stored = accounts[0] if accounts else None
        with self._pending_lock:
            queued = slot in self._pending
            current = self._pending[slot] if queued else self.sessions.get(slot)
        if current is not None:
            bound = current.account
            same_mailbox = (
                bound is None
                or bound.credential_source != "hosted"
                or stored is None
                or bound.address.lower() == stored.address.lower()
            )
            if same_mailbox:
                if not queued:
                    with self._pending_lock:
                        self._reconnected.add(slot)
                return
            _log.warning(
                "Mailbox %s was handed to a different address; replacing its session", slot
            )
        if stored is None:
            return
        existing = list(self.sessions.values())[0]
        session = LiveSession(self._settings, account=stored, automation=existing.automation)
        if existing.operations_mode:
            session.resume_operations()
        else:
            session.start_demonstration()
        with self._pending_lock:
            self._pending[slot] = session

    def reauth_slots(self) -> frozenset[str]:
        """Mailboxes a person must reconnect: Google refused a grant."""
        return frozenset(
            account_id
            for account_id, session in list(self.sessions.items())
            if session.needs_reauthorization
        )

    def _admit_connected(self) -> None:
        with self._pending_lock:
            joining, self._pending = self._pending, {}
            reconnected, self._reconnected = self._reconnected, set()
        for slot, session in joining.items():
            replaced = self.sessions.get(slot)
            self._coordinate_session(slot, session)
            self.sessions[slot] = session
            if replaced is not None and replaced is not session:
                replaced.close()
        for slot in reconnected:
            if slot in self.sessions:
                self.sessions[slot].mark_reconnected()

    def _disabled_now(self) -> frozenset[str] | None:
        """The slots an admin switched off, the last list read if this read
        fails, or ``None`` when no read has ever succeeded in this process (a
        restart during a Redis outage). ``None`` means "cannot tell", and the
        caller must not poll a hosted mailbox on it."""
        if self._disabled_source is None:
            return frozenset()
        try:
            self._last_disabled = self._disabled_source()
            self._disabled_known = True
        except Exception as exc:  # noqa: BLE001 - keep the last known set rather than guess
            _log.warning("The disabled-mailbox list could not be read: %s", type(exc).__name__)
        return self._last_disabled if self._disabled_known else None

    # ------------------------------------------------------------- routing --

    def _owner(self, request_id: str) -> LiveSession:
        """The session that owns a request, by its ``<account_id>:`` prefix."""
        prefix = request_id.split(":", 1)[0] if ":" in request_id else None
        if prefix is not None and prefix in self.sessions:
            return self.sessions[prefix]
        if len(self.sessions) == 1 and self._settings.onboarding.active_slots is None:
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
        self._admit_connected()
        disabled = self._disabled_now()

        eligible = {
            account_id: session
            for account_id, session in list(self.sessions.items())
            if not (
                getattr(session.account, "credential_source", "file") == "hosted"
                and (disabled is None or account_id in disabled)
            )
        }

        def _poll_one(account_id: str, session: LiveSession) -> None:
            if session.authorization_backoff_active():
                # Google refused this grant and it only recovers by a new consent.
                # Do not ask again at the normal cadence (it costs a token call
                # per cycle and teaches nothing); the desk keeps saying it needs
                # reconnecting, and the other mailboxes are unaffected.
                session.last_poll_new = 0
                return
            try:
                session.poll()
            except GmailAuthorizationRevoked as exc:
                session.last_poll_error = type(exc).__name__
                session.note_authorization_failure()
                _log.warning(
                    "Mailbox %s needs reconnecting (attempt %d; next check %s): %s",
                    account_id,
                    session.auth_failures,
                    session.auth_retry_at,
                    exc,
                )
            except Exception as exc:  # noqa: BLE001 - one account must not stop the rest
                session.last_poll_error = type(exc).__name__
                _log.warning("Mailbox poll failed for account %s: %s", account_id, exc)
            else:
                session.clear_authorization_failure()

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(eligible) or 1) as pool:
            futures = {}
            for i, (aid, sess) in enumerate(eligible.items()):
                if i > 0:
                    time.sleep(1.0)
                futures[pool.submit(_poll_one, aid, sess)] = aid
            concurrent.futures.wait(futures)

        for session in eligible.values():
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
        self._owner(request_id).send_manual_email(request_id, by=by, subject=subject, body=body)

    def reconcile_request(
        self, request_id: str, *, expected_revision: str, decision: Reconciliation
    ) -> None:
        self._owner(request_id).reconcile_request(
            request_id, expected_revision=expected_revision, decision=decision
        )

    @property
    def conversation_enabled(self) -> bool:
        return any(s.conversation_enabled for s in self.sessions.values())

    @property
    def shadow_review_active(self) -> bool:
        return any(s.shadow_review_active for s in self.sessions.values())

    def shadow_view(self, request_id: str) -> dict[str, Any] | None:
        if request_id not in self.requests:
            return None
        return self._owner(request_id).shadow_view(request_id)

    def shadow_assess(
        self,
        body: dict[str, object],
        *,
        actor: str,
        attribution: dict[str, str | bool | int],
    ) -> None:
        self._owner(str(body.get("request_id") or "")).shadow_assess(
            body, actor=actor, attribution=attribution
        )

    def intent_shadow_session(self, account: str) -> Any:
        """One mailbox's session, for the intent shadow (read or review): the
        slot is named by the caller and checked by the server."""
        session = self.sessions.get(account)
        if session is None:
            raise LiveSequenceError("Unknown mailbox.")
        return session

    def conversation_request_of(self, body: dict[str, object]) -> str | None:
        for session in self.sessions.values():
            if not session.conversation_enabled:
                continue
            found = session.conversation_request_of(body)
            if found is not None and found in session.requests:
                return found
        rid = body.get("request_id")
        return rid if isinstance(rid, str) and rid else None

    def conversation_action(
        self,
        kind: str,
        body: dict[str, object],
        *,
        actor: str,
        attribution: dict[str, str | bool | int],
    ) -> Any:
        request_id = self.conversation_request_of(body)
        if request_id is None:
            raise LiveSequenceError("Unknown request or decision.")
        return self._owner(request_id).conversation_action(
            kind, body, actor=actor, attribution=attribution
        )

    def confirm_enquiry(
        self, request_id: str, *, by: str, expected_revision: str, note: str = ""
    ) -> None:
        self._owner(request_id).confirm_enquiry(
            request_id, by=by, expected_revision=expected_revision, note=note
        )

    def mark_unresolved(self, request_id: str, *, by: str, reason: str) -> LiveRequest:
        return self._owner(request_id).mark_unresolved(request_id, by=by, reason=reason)

    def resolve_manual_review(self, request_id: str, *, by: str, note: str = "") -> LiveRequest:
        return self._owner(request_id).resolve_manual_review(request_id, by=by, note=note)

    def close_clarification(self, request_id: str, *, by: str, note: str = "") -> LiveRequest:
        return self._owner(request_id).close_clarification(request_id, by=by, note=note)

    def ambiguous_for(self, request_id: str) -> list[dict[str, object]]:
        try:
            return self._owner(request_id).ambiguous_for(request_id)
        except LiveSequenceError:
            return []

    def _ambiguous_owner(self, ref: str) -> LiveSession:
        for session in self.sessions.values():
            try:
                session._ambiguous_by_ref(ref)
            except LiveSequenceError:
                continue
            return session
        raise LiveSequenceError("There is no ambiguous message with that reference.")

    def resolve_ambiguous(
        self, ref: str, *, by: str, action: str, request_id: str | None = None, note: str = ""
    ) -> None:
        self._ambiguous_owner(ref).resolve_ambiguous(
            ref, by=by, action=action, request_id=request_id, note=note
        )

    def ambiguous_account(self, ref: str) -> str:
        """The mailbox (account id) that owns an ambiguous message."""
        for account_id, session in self.sessions.items():
            if session.ambiguous_exists(ref):
                return account_id
        raise LiveSequenceError("There is no ambiguous message with that reference.")

    def escalate_ambiguous(self, ref: str, *, by: str, note: str, clear: bool = False) -> None:
        self._ambiguous_owner(ref).escalate_ambiguous(ref, by=by, note=note, clear=clear)

    def reopen_ambiguous(self, ref: str, *, by: str, note: str = "") -> None:
        self._ambiguous_owner(ref).reopen_ambiguous(ref, by=by, note=note)

    def close(self) -> None:
        """Release every account session's pooled connections."""
        with self._pending_lock:
            unjoined = list(self._pending.values())
            self._pending = {}
        for session in [*self.sessions.values(), *unjoined]:
            session.close()

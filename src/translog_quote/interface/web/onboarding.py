"""Hosted Gmail onboarding: the rules, with no HTTP in them.

An admin issues a single-use link for one mailbox slot and one intended Gmail
address. The employee opens it on their own device and consents at Google; the
callback proves the right mailbox consented to both scopes and stores the
refresh token behind ``MailboxCredentialStore``.

What the public side can learn is deliberately small. A wrong, expired-and-gone
or malformed link all read as "invalid"; only a caller holding the real secret
learns that an invite is expired or used. Nothing here returns a token, a link
secret or an authorization code.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

from translog_quote.errors import PermanentFailure, TransientFailure
from translog_quote.interface.jobs.automation import SYSTEM_REQUEST_ID
from translog_quote.interface.web.onboarding_store import (
    Invite,
    OnboardingRefused,
    PendingConsent,
)
from translog_quote.observability import describe_failure, get_logger
from translog_quote.pipeline.audit import AuditEvent, AuditEventType
from translog_quote.ports.mailbox_credentials import MailboxCredential

if TYPE_CHECKING:
    from collections.abc import Callable

    from translog_quote.config import Settings
    from translog_quote.interface.web.admin_store import AdminStore
    from translog_quote.interface.web.historical import HistoricalProvider
    from translog_quote.interface.web.onboarding_store import OnboardingStore
    from translog_quote.ports.mailbox_consent import ConsentGrant, MailboxConsent
    from translog_quote.ports.mailbox_credentials import MailboxCredentialStore

_log = get_logger("interface.web.onboarding")

SLOT_IDS: tuple[str, ...] = tuple("abcdefghijklmnop")

#: How long the employee has between "Connect with Google" and the callback.
PENDING_TTL_SECONDS = 600

_INVITE_ID = re.compile(r"^[0-9a-f]{16}$")
_LINK_SECRET = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
_ADDRESS = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class Outcome(StrEnum):
    """The closed set the callback can end in. Also the only thing the public
    result page is ever told."""

    CONNECTED = "connected"
    DENIED = "denied"
    EXPIRED = "expired"
    USED = "used"
    INVALID_STATE = "invalid_state"
    WRONG_ACCOUNT = "wrong_account"
    MISSING_SCOPE = "missing_scope"
    NO_REFRESH_TOKEN = "no_refresh_token"  # noqa: S105 - an outcome name, not a token
    UNAVAILABLE = "unavailable"


class SlotState(StrEnum):
    AVAILABLE = "available"
    PENDING_CONNECTION = "pending_connection"
    CONNECTED = "connected"
    REAUTH_REQUIRED = "reauth_required"
    DISABLED = "disabled"
    ERROR = "error"
    FILE = "file"
    """Served by a file-based account (the original onboarding); not managed here."""


class InviteStatus(StrEnum):
    READY = "ready"
    EXPIRED = "expired"
    USED = "used"


@dataclass(frozen=True)
class IssuedInvite:
    url: str = ""
    """The full link. Shown to the admin once; only a hash is ever stored."""
    slot: str = ""
    expires_at: datetime | None = None


@dataclass(frozen=True)
class InviteView:
    status: InviteStatus
    address: str


@dataclass(frozen=True)
class ConsentStart:
    url: str
    browser_binding: str
    """Raw value for the ``SameSite=Lax`` cookie; only its hash is stored."""


@dataclass(frozen=True)
class CallbackResult:
    outcome: Outcome
    slot: str | None = None


@dataclass(frozen=True)
class SlotRow:
    slot: str
    state: SlotState
    address: str | None = None
    connected_at: datetime | None = None
    invite_expires_at: datetime | None = None


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def parse_link(token: str) -> tuple[str, str] | None:
    """``<invite id>.<secret>`` or ``None`` for anything else."""
    invite_id, dot, link_secret = token.partition(".")
    if not dot or not _INVITE_ID.match(invite_id) or not _LINK_SECRET.match(link_secret):
        return None
    return invite_id, link_secret


def checked_address(value: str) -> str:
    address = value.strip().lower()
    if len(address) > 254 or not _ADDRESS.match(address):
        raise OnboardingRefused("That does not look like an email address.")
    return address


def slots_payload(rows: list[SlotRow]) -> list[dict[str, object]]:
    """The admin table as JSON-ready rows. Addresses are shown to the admin
    only; no token, link or invite id is ever part of it."""
    return [
        {
            "slot": row.slot,
            "state": row.state.value,
            "address": row.address,
            "connected_at": row.connected_at.isoformat() if row.connected_at else None,
            "invite_expires_at": (
                row.invite_expires_at.isoformat() if row.invite_expires_at else None
            ),
        }
        for row in rows
    ]


class OnboardingService:
    def __init__(
        self,
        *,
        store: OnboardingStore,
        credentials: MailboxCredentialStore,
        existing_credentials: MailboxCredentialStore | None = None,
        consent: MailboxConsent,
        audit: AdminStore,
        public_base_url: str,
        required_scopes: frozenset[str],
        invite_ttl_hours: int = 72,
        bindings: dict[str, str] | None = None,
        file_slots: frozenset[str] = frozenset(),
        file_addresses: frozenset[str] = frozenset(),
        reauth_slots: Callable[[], frozenset[str]] | None = None,
        on_connected: Callable[[str], None] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.bindings = bindings or {}
        self._store = store
        self._credentials = credentials
        # Reconnection flows write new grants into a pending directory. Keep
        # the active store available for identity and revoke-safety checks.
        self._existing_credentials = existing_credentials or credentials
        self._consent = consent
        self._audit = audit
        self._base = public_base_url.rstrip("/")
        self._required = required_scopes
        self._ttl = timedelta(hours=invite_ttl_hours)
        self._file_slots = file_slots
        self._file_addresses = file_addresses
        self._reauth_slots = reauth_slots or (lambda: frozenset())
        self._on_connected = on_connected
        self._clock = clock or (lambda: datetime.now(UTC))

    # --- admin side ---------------------------------------------------------

    def create_invite(
        self, *, slot: str, address: str, operator: str, reauth: bool = False
    ) -> IssuedInvite:
        slot = self._checked_slot(slot)
        address = checked_address(address)
        if self.bindings and (slot not in self.bindings or self.bindings[slot] != address):
            raise OnboardingRefused("Address does not match this historical mailbox.")
        now = self._clock()
        connected = self._connected_address(slot)
        if connected is not None and not reauth:
            raise OnboardingRefused(
                f"Slot {slot} is already connected. Use reconnect, or disconnect it first."
            )
        if reauth and connected is None:
            raise OnboardingRefused(f"Slot {slot} has no connection to renew; invite it instead.")
        self._refuse_duplicate_address(slot, address, now)

        invite_id = secrets.token_hex(8)
        link_secret = secrets.token_urlsafe(32)
        invite = Invite(
            id=invite_id,
            slot=slot,
            address=address,
            secret_hash=_sha256(link_secret),
            created_by=operator,
            created_at=now,
            expires_at=now + self._ttl,
            reauth=reauth,
        )
        self._store.put_invite(invite)
        self._record(AuditEventType.ONBOARD_INVITED, slot, by=operator, reauth=reauth)
        return IssuedInvite(
            url=f"{self._base}/onboard#{invite_id}.{link_secret}",
            slot=slot,
            expires_at=invite.expires_at,
        )

    def disconnect(self, *, slot: str, operator: str) -> bool:
        """Revoke at Google, then delete. Returns whether Google confirmed."""
        slot = self._checked_slot(slot)
        try:
            credential = self._credentials.load(slot)
        except PermanentFailure:
            credential = None
        confirmed = False
        if credential is not None:
            elsewhere = self._served_addresses(excluding=slot)
            if elsewhere is None or credential.address.strip().lower() in elsewhere:
                _log.warning("Slot %s was disconnected without a revoke: address in use", slot)
            else:
                confirmed = self._consent.revoke(credential.refresh_token)
        deleted = self._credentials.delete(slot)
        try:
            self._store.set_disabled(slot, disabled=False)
        except OnboardingRefused:
            _log.warning("Slot %s kept its paused flag after disconnect", slot)
        self._burn_outstanding_invite(slot)
        if not deleted and credential is None:
            raise OnboardingRefused(f"Slot {slot} has nothing connected.")
        self._record(AuditEventType.MAILBOX_DISCONNECTED, slot, by=operator, revoked=confirmed)
        return confirmed

    def _burn_outstanding_invite(self, slot: str) -> None:
        """A link issued before a disconnect must not reconnect the slot after it."""
        try:
            invite = self._store.invite_for_slot(slot)
            if invite is not None and invite.used_at is None:
                self._store.claim_invite(invite.id, self._clock())
        except OnboardingRefused:
            _log.warning("Slot %s kept an outstanding link after disconnect", slot)

    def set_disabled(self, *, slot: str, disabled: bool, operator: str) -> None:
        slot = self._checked_slot(slot)
        self._store.set_disabled(slot, disabled=disabled)
        event = AuditEventType.MAILBOX_DISABLED if disabled else AuditEventType.MAILBOX_ENABLED
        self._record(event, slot, by=operator)

    def slot_table(self) -> list[SlotRow]:
        now = self._clock()
        disabled = self._store.disabled_slots()
        reauth = self._reauth_slots()
        rows: list[SlotRow] = []
        for slot in SLOT_IDS:
            if slot in self._file_slots:
                rows.append(SlotRow(slot, SlotState.FILE))
                continue
            try:
                credential = self._credentials.load(slot)
            except PermanentFailure:
                rows.append(SlotRow(slot, SlotState.ERROR))
                continue
            invite = self._store.invite_for_slot(slot)
            waiting = invite is not None and invite.used_at is None and invite.expires_at > now
            expires = invite.expires_at if waiting and invite is not None else None
            if credential is not None:
                if slot in disabled:
                    state = SlotState.DISABLED
                elif slot in reauth:
                    state = SlotState.REAUTH_REQUIRED
                else:
                    state = SlotState.CONNECTED
                rows.append(
                    SlotRow(slot, state, credential.address, credential.connected_at, expires)
                )
            elif waiting and invite is not None:
                rows.append(
                    SlotRow(slot, SlotState.PENDING_CONNECTION, invite.address, None, expires)
                )
            else:
                rows.append(SlotRow(slot, SlotState.AVAILABLE))
        return rows

    # --- employee side (public) ---------------------------------------------

    def inspect(self, link: str) -> InviteView | None:
        """``None`` for any link that does not prove itself, whatever the reason."""
        invite = self._authentic(link)
        if invite is None:
            return None
        return InviteView(self._status(invite), invite.address)

    def start(self, link: str) -> ConsentStart | None:
        invite = self._authentic(link)
        if invite is None or self._status(invite) is not InviteStatus.READY:
            return None
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        binding = secrets.token_urlsafe(32)
        pending = PendingConsent(
            invite_id=invite.id,
            code_verifier=verifier,
            browser_binding=_sha256(binding),
            expires_at=self._clock() + timedelta(seconds=PENDING_TTL_SECONDS),
        )
        self._store.put_pending(_sha256(state), pending, PENDING_TTL_SECONDS)
        url = self._consent.authorization_url(
            state=state, code_challenge=_challenge(verifier), login_hint=invite.address
        )
        return ConsentStart(url=url, browser_binding=binding)

    def complete(
        self, *, code: str | None, state: str | None, error: str | None, binding: str | None
    ) -> CallbackResult:
        if not state:
            return CallbackResult(Outcome.INVALID_STATE)
        pending = self._store.take_pending(_sha256(state))
        if pending is None or not binding:
            return CallbackResult(Outcome.INVALID_STATE)
        if not hmac.compare_digest(_sha256(binding), pending.browser_binding):
            return CallbackResult(Outcome.INVALID_STATE)
        if pending.expires_at <= self._clock():
            return CallbackResult(Outcome.EXPIRED)
        invite = self._store.invite(pending.invite_id)
        if invite is None:
            return CallbackResult(Outcome.INVALID_STATE)
        slot = invite.slot
        current = self._store.invite_for_slot(slot)
        if current is None or current.id != invite.id:
            return CallbackResult(Outcome.INVALID_STATE)
        status = self._status(invite)
        if status is InviteStatus.USED:
            return CallbackResult(Outcome.USED, slot)
        if status is InviteStatus.EXPIRED:
            self._record(AuditEventType.ONBOARD_EXPIRED, slot)
            return CallbackResult(Outcome.EXPIRED, slot)
        if error or not code:
            self._record(AuditEventType.ONBOARD_DENIED, slot, kind=Outcome.DENIED)
            return CallbackResult(Outcome.DENIED, slot)
        return self._finish(invite, code, pending.code_verifier)

    # --- internals ----------------------------------------------------------

    def _finish(self, invite: Invite, code: str, verifier: str) -> CallbackResult:
        slot = invite.slot
        if self.bindings and (slot not in self.bindings or self.bindings[slot] != invite.address):
            return CallbackResult(Outcome.INVALID_STATE, slot)
        try:
            grant = self._consent.exchange_code(code=code, code_verifier=verifier)
        except TransientFailure:
            return CallbackResult(Outcome.UNAVAILABLE, slot)
        except PermanentFailure:
            return CallbackResult(Outcome.INVALID_STATE, slot)

        # From here a token exists at Google. A refused attempt revokes it only
        # when ``_discard`` can show that is safe: Google's revoke may remove the
        # whole grant for that user and client, which could be a live mailbox.
        revocable = grant.refresh_token or grant.access_token
        if not self._required <= grant.scopes or (self.bindings and self._required != grant.scopes):
            self._refuse(slot, revocable, Outcome.MISSING_SCOPE, self._try_address(grant))
            return CallbackResult(Outcome.MISSING_SCOPE, slot)
        if grant.refresh_token is None:
            self._refuse(slot, revocable, Outcome.NO_REFRESH_TOKEN, self._try_address(grant))
            return CallbackResult(Outcome.NO_REFRESH_TOKEN, slot)
        try:
            address = self._consent.mailbox_address(grant.access_token)
        except TransientFailure:
            self._discard(revocable, None)
            return CallbackResult(Outcome.UNAVAILABLE, slot)
        except PermanentFailure:
            self._refuse(slot, revocable, Outcome.MISSING_SCOPE, None)
            return CallbackResult(Outcome.MISSING_SCOPE, slot)
        address = address.strip().lower()
        if address != invite.address:
            self._refuse(slot, revocable, Outcome.WRONG_ACCOUNT, address)
            return CallbackResult(Outcome.WRONG_ACCOUNT, slot)

        # The slot's invite may have been replaced while Google was being called.
        latest = self._store.invite_for_slot(slot)
        if latest is None or latest.id != invite.id:
            self._discard(revocable, address)
            return CallbackResult(Outcome.INVALID_STATE, slot)

        try:
            won = self._store.claim_invite(invite.id, self._clock())
        except OnboardingRefused:
            self._discard(revocable, address)
            return CallbackResult(Outcome.UNAVAILABLE, slot)
        if not won:
            # The winner is storing a token for this same address right now, and
            # a revoke here could take its grant down with ours.
            _log.warning("A losing consent on slot %s was not revoked", slot)
            return CallbackResult(Outcome.USED, slot)

        try:
            self._credentials.save(
                slot,
                MailboxCredential(
                    address=invite.address,
                    refresh_token=grant.refresh_token,
                    scopes=grant.scopes,
                    connected_at=self._clock(),
                ),
            )
        except Exception as exc:  # noqa: BLE001 - nothing may escape with a token in hand
            _log.error("Could not store the credential for slot %s (%s)", slot, type(exc).__name__)
            self._discard(revocable, address)
            return CallbackResult(Outcome.UNAVAILABLE, slot)
        # The replaced token is deliberately not revoked: Google's revoke may
        # remove the whole grant for this user and client, killing the token
        # just saved. It is already dead in the usual reauth case.
        self._record(AuditEventType.ONBOARD_CONNECTED, slot, reauth=invite.reauth)
        if self._on_connected is not None:
            try:
                self._on_connected(slot)
            except Exception as exc:  # noqa: BLE001 - the connection stands; pickup retries on restart
                _log.error(
                    "Slot %s connected but could not be picked up live: %s",
                    slot,
                    describe_failure(exc),
                )
        return CallbackResult(Outcome.CONNECTED, slot)

    def _refuse(self, slot: str, token: str, outcome: Outcome, address: str | None) -> None:
        revoked = self._discard(token, address)
        self._record(AuditEventType.ONBOARD_DENIED, slot, kind=outcome, revoked=revoked)

    def _try_address(self, grant: ConsentGrant) -> str | None:
        """The account behind a grant, or ``None`` when Google will not say."""
        try:
            return self._consent.mailbox_address(grant.access_token).strip().lower()
        except (TransientFailure, PermanentFailure):
            return None

    def _discard(self, token: str, address: str | None) -> bool:
        """Revoke a grant this attempt created, only when that cannot hurt a
        live mailbox. Unknown account, or an account any slot or file account
        already serves, means the grant is left alone: an unreferenced token we
        no longer hold is harmless, a revoked live mailbox is an outage."""
        if address is None:
            _log.warning("A refused grant was not revoked: its account is unknown")
            return False
        served = self._served_addresses()
        if served is None or address in served:
            _log.warning("A refused grant was not revoked: its account may serve a live mailbox")
            return False
        return self._consent.revoke(token)

    def _served_addresses(self, *, excluding: str | None = None) -> set[str] | None:
        """Every address a mailbox here depends on (optionally leaving one slot
        out), or ``None`` when a stored credential cannot be read and so cannot
        be ruled out."""
        served = set(self._file_addresses)
        for slot in SLOT_IDS:
            if slot in self._file_slots or slot == excluding:
                continue
            for credentials in self._credential_stores():
                try:
                    credential = credentials.load(slot)
                except PermanentFailure:
                    return None
                if credential is not None:
                    served.add(credential.address.strip().lower())
        return served

    def _authentic(self, link: str) -> Invite | None:
        parsed = parse_link(link)
        if parsed is None:
            return None
        invite_id, link_secret = parsed
        invite = self._store.invite(invite_id)
        if invite is None:
            return None
        if not hmac.compare_digest(_sha256(link_secret), invite.secret_hash):
            return None
        current = self._store.invite_for_slot(invite.slot)
        if current is None or current.id != invite.id:
            # A newer invite replaced this one: the old link is dead.
            return None
        return invite

    def _status(self, invite: Invite) -> InviteStatus:
        if invite.used_at is not None:
            return InviteStatus.USED
        if invite.expires_at <= self._clock():
            return InviteStatus.EXPIRED
        return InviteStatus.READY

    def _checked_slot(self, slot: str) -> str:
        if slot not in SLOT_IDS:
            raise OnboardingRefused("That is not one of the 16 mailbox slots.")
        if slot in self._file_slots:
            raise OnboardingRefused(
                f"Slot {slot} is set up from account files and is not managed here."
            )
        return slot

    def _connected_address(self, slot: str) -> str | None:
        for credentials in self._credential_stores():
            try:
                credential = credentials.load(slot)
            except PermanentFailure:
                return "unreadable"
            if credential is not None:
                return credential.address
        return None

    def _credential_stores(self) -> tuple[MailboxCredentialStore, ...]:
        if self._existing_credentials is self._credentials:
            return (self._credentials,)
        return (self._existing_credentials, self._credentials)

    def _refuse_duplicate_address(self, slot: str, address: str, now: datetime) -> None:
        if address in self._file_addresses:
            raise OnboardingRefused("That address is already served by a file-based account.")
        for other in SLOT_IDS:
            if other == slot or other in self._file_slots:
                continue
            for credentials in self._credential_stores():
                try:
                    credential = credentials.load(other)
                except PermanentFailure:
                    continue
                if credential is not None and credential.address.lower() == address:
                    raise OnboardingRefused(
                        f"That address is already connected on slot {other}."
                    )
            invite = self._store.invite_for_slot(other)
            if (
                invite is not None
                and invite.used_at is None
                and invite.expires_at > now
                and invite.address == address
            ):
                raise OnboardingRefused(f"That address already has an open invite on slot {other}.")

    def _record(self, event: AuditEventType, slot: str, **detail: object) -> None:
        clean = {key: str(getattr(value, "value", value)) for key, value in detail.items()}
        self._audit.record(
            AuditEvent(
                request_id=SYSTEM_REQUEST_ID,
                event=event,
                at=self._clock(),
                detail={"slot": slot, **clean},
            )
        )


def build_onboarding_service(
    settings: Settings, session: object | None
) -> OnboardingService | None:
    """The service the live server attaches, or ``None`` when hosted onboarding
    is off: not configured, no encryption key, or not a multi-account deployment
    (slots only exist alongside ``accounts_dir``). ``None`` leaves every
    ``/onboard`` route and admin mailbox action answering 404, and every
    file-based account exactly as it was."""
    from translog_quote import bootstrap
    from translog_quote.config import resolve_gmail_accounts
    from translog_quote.interface.web.admin_store import build_admin_store
    from translog_quote.interface.web.multi_account_session import MultiAccountSession
    from translog_quote.interface.web.onboarding_store import build_onboarding_store

    if not isinstance(session, MultiAccountSession) or settings.gmail.accounts_dir is None:
        return None
    credentials = bootstrap.build_hosted_credential_store(settings)
    consent = bootstrap.build_mailbox_consent(settings)
    if credentials is None or consent is None or settings.onboarding.public_base_url is None:
        return None
    return OnboardingService(
        store=build_onboarding_store(settings),
        credentials=credentials,
        consent=consent,
        audit=build_admin_store(settings),
        public_base_url=settings.onboarding.public_base_url,
        required_scopes=bootstrap.hosted_required_scopes(settings),
        invite_ttl_hours=settings.onboarding.invite_ttl_hours,
        file_slots=frozenset(a.account_id for a in resolve_gmail_accounts(settings)),
        file_addresses=frozenset(
            value.strip().lower()
            for a in resolve_gmail_accounts(settings)
            for value in (a.address, a.effective_sender)
            if value
        ),
        reauth_slots=session.reauth_slots,
        on_connected=session.connect_hosted,
    )


def build_reconnection_service(
    settings: Settings, history: HistoricalProvider
) -> OnboardingService:
    """Keep owner consent and its pending grants separate from live intake."""
    from translog_quote import bootstrap
    from translog_quote.interface.web.admin_store import FileAdminStore
    from translog_quote.interface.web.onboarding_store import FileOnboardingStore

    directory = settings.onboarding.credentials_dir
    bindings = {row.slot: row.address for row in history.manifest.mailboxes if row.kind == "hosted"}
    partial = settings.onboarding.active_slots is not None
    if (
        (not partial and not (settings.demo.history_only and settings.demo.maintenance_read_only))
        or settings.gmail.send_enabled
        or not bindings
        or directory is None
        or not directory.is_absolute()
        or not directory.is_dir()
    ):
        raise ValueError("Invalid disconnected website configuration")
    # Ordinary live startup never discovers grants saved under this subdirectory.
    # Promotion must restore the original intake boundary after replay verification.
    quarantine = settings.onboarding.model_copy(
        update={"credentials_dir": directory / "pending-grants"}
    )
    credentials = bootstrap.build_hosted_credential_store(
        settings.model_copy(update={"onboarding": quarantine})
    )
    existing_credentials = bootstrap.build_hosted_credential_store(settings)
    consent = bootstrap.build_mailbox_consent(settings)
    if (
        credentials is None
        or existing_credentials is None
        or consent is None
        or settings.onboarding.public_base_url is None
    ):
        raise ValueError("Hosted reconnection client and encryption key are required")
    return OnboardingService(
        credentials=credentials,
        existing_credentials=existing_credentials,
        consent=consent,
        bindings=bindings,
        required_scopes=bootstrap.hosted_required_scopes(settings),
        public_base_url=settings.onboarding.public_base_url,
        store=FileOnboardingStore(directory),
        audit=FileAdminStore(directory),
        file_slots=frozenset(SLOT_IDS) - bindings.keys(),
    )

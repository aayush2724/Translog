"""Durable state for hosted Gmail onboarding: invites, the short-lived record of
a consent in flight, and which mailbox slots an admin has switched off.

No Gmail credential is kept here — those live behind ``MailboxCredentialStore``
— and no link secret either: an invite keeps only a hash of it. Reads never
raise (a failed read is "not found" and the caller fails closed); writes raise
``OnboardingRefused`` with a sentence a person can read.

Backends follow the rule of the other admin state: Redis when the durable
backend is Redis (production), the state directory otherwise.
"""

from __future__ import annotations

import json
import os
import secrets as _secrets
import threading
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from translog_quote.interface.jobs.automation import as_text
from translog_quote.interface.jobs.retry import with_retry
from translog_quote.observability import get_logger

if TYPE_CHECKING:
    from pathlib import Path

    from translog_quote.config import Settings

_log = get_logger("interface.web.onboarding_store")

INVITE_KEY = "translog:onboard:invite:{}"
SLOT_KEY = "translog:onboard:slot:{}"
USED_KEY = "translog:onboard:used:{}"
PENDING_KEY = "translog:onboard:pending:{}"
MAILBOXES_KEY = "translog:admin:mailboxes"

ONBOARDING_FILE = "onboarding.json"

#: How long an expired invite stays readable, so "expired" can be told apart
#: from "never existed" on the employee's page.
_INVITE_GRACE = timedelta(days=7)


class OnboardingRefused(Exception):
    """A request that is well-formed but not allowed as asked, or state that
    could not be recorded. The text is for a person and carries no secret."""


class Invite(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    slot: str
    address: str
    """The mailbox the invite is for, lower-cased. Required: without it anyone
    holding the link could attach their own mailbox to the slot."""
    secret_hash: str = Field(repr=False)
    created_by: str
    created_at: datetime
    expires_at: datetime
    used_at: datetime | None = None
    reauth: bool = False


class PendingConsent(BaseModel):
    """A consent that has been started and not yet come back from Google."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    invite_id: str
    code_verifier: str = Field(repr=False)
    browser_binding: str = Field(repr=False)
    """Hash of the cookie set in the starting browser; the callback must present
    the matching cookie, which ties it to that browser."""
    expires_at: datetime


class OnboardingStore(Protocol):
    def put_invite(self, invite: Invite) -> None:
        """Store the invite and make it the slot's current one, replacing any
        earlier invite for that slot."""
        ...

    def invite(self, invite_id: str) -> Invite | None: ...

    def invite_for_slot(self, slot: str) -> Invite | None: ...

    def claim_invite(self, invite_id: str, at: datetime) -> bool:
        """Mark the invite used. Atomic: exactly one caller gets ``True``."""
        ...

    def put_pending(self, state_hash: str, pending: PendingConsent, ttl_seconds: int) -> None: ...

    def take_pending(self, state_hash: str) -> PendingConsent | None:
        """Return and delete the record in one step, so a state value works once."""
        ...

    def disabled_slots(self, *, strict: bool = False) -> frozenset[str]: ...

    def set_disabled(self, slot: str, *, disabled: bool) -> None: ...


def _seconds_until(moment: datetime, now: datetime | None = None) -> int:
    return max(1, int((moment - (now or datetime.now(UTC))).total_seconds()))


class RedisOnboardingStore:
    def __init__(self, client: Any) -> None:
        self._client = client

    def put_invite(self, invite: Invite) -> None:
        ttl = _seconds_until(invite.expires_at + _INVITE_GRACE)
        try:
            self._client.set(INVITE_KEY.format(invite.id), invite.model_dump_json(), ex=ttl)
            self._client.set(SLOT_KEY.format(invite.slot), invite.id, ex=ttl)
        except Exception as exc:
            raise OnboardingRefused(
                "The shared state could not be reached; the invite was NOT created."
            ) from exc

    def invite(self, invite_id: str) -> Invite | None:
        try:
            raw = with_retry(lambda: self._client.get(INVITE_KEY.format(invite_id)))
            used = with_retry(lambda: self._client.get(USED_KEY.format(invite_id)))
        except Exception as exc:  # noqa: BLE001 - a read never raises
            _log.warning("Invite unreadable (%s)", type(exc).__name__)
            return None
        if raw is None:
            return None
        try:
            invite = Invite.model_validate_json(as_text(raw))
        except ValueError:
            _log.warning("An invite is stored in an unreadable shape")
            return None
        if used is not None:
            try:
                return invite.model_copy(update={"used_at": datetime.fromisoformat(as_text(used))})
            except ValueError:
                return invite.model_copy(update={"used_at": datetime.now(UTC)})
        return invite

    def invite_for_slot(self, slot: str) -> Invite | None:
        try:
            raw = with_retry(lambda: self._client.get(SLOT_KEY.format(slot)))
        except Exception as exc:  # noqa: BLE001
            _log.warning("Slot pointer unreadable (%s)", type(exc).__name__)
            return None
        return None if raw is None else self.invite(as_text(raw))

    def claim_invite(self, invite_id: str, at: datetime) -> bool:
        try:
            won = self._client.set(
                USED_KEY.format(invite_id),
                at.isoformat(),
                nx=True,
                ex=int(_INVITE_GRACE.total_seconds()) * 4,
            )
        except Exception as exc:
            raise OnboardingRefused("The shared state could not be reached.") from exc
        return bool(won)

    def put_pending(self, state_hash: str, pending: PendingConsent, ttl_seconds: int) -> None:
        try:
            self._client.set(
                PENDING_KEY.format(state_hash), pending.model_dump_json(), ex=ttl_seconds
            )
        except Exception as exc:
            raise OnboardingRefused("The shared state could not be reached.") from exc

    def take_pending(self, state_hash: str) -> PendingConsent | None:
        try:
            raw = self._client.getdel(PENDING_KEY.format(state_hash))
        except Exception as exc:  # noqa: BLE001
            _log.warning("Pending consent unreadable (%s)", type(exc).__name__)
            return None
        if raw is None:
            return None
        try:
            return PendingConsent.model_validate_json(as_text(raw))
        except ValueError:
            return None

    def disabled_slots(self, *, strict: bool = False) -> frozenset[str]:
        """``strict`` lets a read failure raise, for the poller, which then keeps
        its last known set instead of treating an outage as "nothing disabled"."""
        try:
            entries = with_retry(lambda: self._client.hgetall(MAILBOXES_KEY)) or {}
        except Exception as exc:  # noqa: BLE001
            if strict:
                raise
            _log.warning("Mailbox registry unreadable (%s)", type(exc).__name__)
            return frozenset()
        disabled: set[str] = set()
        for field_name, raw in entries.items():
            try:
                if json.loads(as_text(raw)).get("disabled") is True:
                    disabled.add(as_text(field_name))
            except (ValueError, AttributeError):
                continue
        return frozenset(disabled)

    def set_disabled(self, slot: str, *, disabled: bool) -> None:
        try:
            if disabled:
                self._client.hset(MAILBOXES_KEY, slot, json.dumps({"disabled": True}))
            else:
                self._client.hdel(MAILBOXES_KEY, slot)
        except Exception as exc:
            raise OnboardingRefused("The shared state could not be reached.") from exc


def _still_pending(value: Any, now: datetime) -> bool:
    """A malformed pending entry is dropped rather than failing every write."""
    try:
        return datetime.fromisoformat(value["expires_at"]) > now
    except (KeyError, TypeError, ValueError):
        return False


class FileOnboardingStore:
    """One JSON document in the state directory, rewritten atomically. The web
    service is a single process, so a process-local lock is enough."""

    def __init__(self, directory: Path) -> None:
        self._path = directory / ONBOARDING_FILE
        self._lock = threading.Lock()

    def _load(self, *, strict: bool = False) -> dict[str, Any]:
        try:
            if not self._path.exists():
                return {}
            loaded = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            if strict:
                raise
            _log.warning("Onboarding file unreadable (%s)", type(exc).__name__)
            return {}
        return loaded if isinstance(loaded, dict) else {}

    def _load_for_write(self) -> dict[str, Any]:
        """Like ``_load`` but an unreadable file stops the write: reading it as
        empty and saving would erase the used-invite markers."""
        try:
            return self._load(strict=True)
        except (OSError, ValueError) as exc:
            raise OnboardingRefused("The onboarding state could not be read.") from exc

    def _save(self, data: dict[str, Any]) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temp = self._path.with_name(f".{self._path.name}.{_secrets.token_hex(4)}.tmp")
            descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(data, handle, sort_keys=True)
            os.replace(temp, self._path)
        except OSError as exc:
            raise OnboardingRefused("The onboarding state could not be written.") from exc

    def put_invite(self, invite: Invite) -> None:
        with self._lock:
            data = self._load_for_write()
            data.setdefault("invites", {})[invite.id] = invite.model_dump(mode="json")
            data.setdefault("slots", {})[invite.slot] = invite.id
            self._save(data)

    def invite(self, invite_id: str) -> Invite | None:
        data = self._load()
        raw = data.get("invites", {}).get(invite_id)
        if raw is None:
            return None
        try:
            invite = Invite.model_validate(raw)
        except ValidationError:
            return None
        used = data.get("used", {}).get(invite_id)
        if used is not None:
            try:
                used_at = datetime.fromisoformat(used)
            except (TypeError, ValueError):
                used_at = datetime.fromtimestamp(0, UTC)
            return invite.model_copy(update={"used_at": used_at})
        return invite

    def invite_for_slot(self, slot: str) -> Invite | None:
        invite_id = self._load().get("slots", {}).get(slot)
        return None if invite_id is None else self.invite(invite_id)

    def claim_invite(self, invite_id: str, at: datetime) -> bool:
        with self._lock:
            data = self._load_for_write()
            used = data.setdefault("used", {})
            if invite_id in used:
                return False
            used[invite_id] = at.isoformat()
            self._save(data)
        return True

    def put_pending(self, state_hash: str, pending: PendingConsent, ttl_seconds: int) -> None:
        with self._lock:
            data = self._load_for_write()
            now = datetime.now(UTC)
            live = {
                key: value
                for key, value in data.get("pending", {}).items()
                if _still_pending(value, now)
            }
            live[state_hash] = pending.model_dump(mode="json")
            data["pending"] = live
            self._save(data)

    def take_pending(self, state_hash: str) -> PendingConsent | None:
        with self._lock:
            try:
                data = self._load_for_write()
            except OnboardingRefused:
                return None
            raw = data.get("pending", {}).pop(state_hash, None)
            if raw is None:
                return None
            self._save(data)
        try:
            pending = PendingConsent.model_validate(raw)
        except ValidationError:
            return None
        return pending if pending.expires_at > datetime.now(UTC) else None

    def disabled_slots(self, *, strict: bool = False) -> frozenset[str]:
        return frozenset(str(slot) for slot in self._load(strict=strict).get("disabled", []))

    def set_disabled(self, slot: str, *, disabled: bool) -> None:
        with self._lock:
            data = self._load_for_write()
            current = {str(item) for item in data.get("disabled", [])}
            if disabled:
                current.add(slot)
            else:
                current.discard(slot)
            data["disabled"] = sorted(current)
            self._save(data)


def build_onboarding_store(settings: Settings) -> OnboardingStore:
    """Redis when the durable backend is Redis, else the state directory."""
    from translog_quote import bootstrap

    if settings.demo.durable_backend == "redis":
        return RedisOnboardingStore(bootstrap.build_redis_client(settings))
    return FileOnboardingStore(settings.demo.state_dir)


__all__ = [
    "INVITE_KEY",
    "MAILBOXES_KEY",
    "ONBOARDING_FILE",
    "PENDING_KEY",
    "SLOT_KEY",
    "USED_KEY",
    "FileOnboardingStore",
    "Invite",
    "OnboardingRefused",
    "OnboardingStore",
    "PendingConsent",
    "RedisOnboardingStore",
    "build_onboarding_store",
]

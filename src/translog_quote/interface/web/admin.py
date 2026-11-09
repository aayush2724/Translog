"""The admin console behind the dashboard: who may use it, and what it does.

Two secrets, both bootstrapped from the environment and rotatable here:

- the **quotation desk password** (``TRANSLOG_DASHBOARD_TOKEN``) every
  operator signs in with — rotating it signs every operator out;
- the **admin secret** (``TRANSLOG_ADMIN_TOKEN``) that gates this console —
  an operator session alone never reaches an admin route.

A rotated value lives only as a salted hash in the admin store; the hash is
the signing key for the sessions it protects. No admin secret configured
anywhere means no console: the routes answer 503, never open.

The console changes nothing else. Mailboxes, their Google tokens and the
desk's settings stay where they are — the account files and the platform's
secret store — and are deliberately out of its reach.
"""

from __future__ import annotations

import hmac
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from translog_quote.interface.jobs.automation import SYSTEM_REQUEST_ID
from translog_quote.interface.web.admin_store import (
    AdminRefused,
    SecretRecord,
    build_admin_store,
    checked_new_secret,
    checked_operator,
    hash_secret,
    verify_secret,
)
from translog_quote.observability import get_logger
from translog_quote.pipeline.audit import AuditEvent, AuditEventType

if TYPE_CHECKING:
    from collections.abc import Callable

    from translog_quote.config import Settings
    from translog_quote.interface.web.admin_store import AdminStore, SecretKind

_log = get_logger("interface.web.admin")

DASHBOARD_TOKEN_VAR = "TRANSLOG_DASHBOARD_TOKEN"  # noqa: S105 - env var name, not a secret
ADMIN_TOKEN_VAR = "TRANSLOG_ADMIN_TOKEN"  # noqa: S105 - env var name, not a secret

#: How many audit entries the page shows (newest last; the page reverses).
PAGE_AUDIT_ENTRIES = 20

#: How long the desk password's stored hash is reused before the store is read
#: again. Every desk request (the page refreshes every few seconds) checks it,
#: and each store read is a billed Redis command. A rotation here drops it at
#: once; this bound only matters for a change made outside this process.
DASHBOARD_CREDENTIAL_TTL_SECONDS = 30.0


def _env(name: str) -> str | None:
    return os.environ.get(name, "").strip() or None


@dataclass(frozen=True)
class Credential:
    """One secret as the server checks it: how to verify a submitted value, the
    key that signs the sessions it protects, and where it came from."""

    verify: Callable[[str], bool]
    key: str
    source: str  # "admin" (rotated in the console) or "env"


def _credential(kind: SecretKind, store: AdminStore | None) -> Credential | None:
    """The current credential of a kind: the rotated hash when one is stored,
    else the environment value, else ``None`` (nothing configured)."""
    return _credential_from(kind, store.secret(kind) if store is not None else None)


def _credential_from(kind: SecretKind, record: SecretRecord | None) -> Credential | None:
    """``_credential`` once the store has been read."""
    if record is not None:
        stored = record.hash
        return Credential(
            verify=lambda submitted: verify_secret(submitted.strip(), stored),
            key=stored,
            source="admin",
        )
    env_value = _env(DASHBOARD_TOKEN_VAR if kind == "dashboard" else ADMIN_TOKEN_VAR)
    if env_value is None:
        return None
    return Credential(
        verify=lambda submitted: hmac.compare_digest(
            submitted.strip().encode("utf-8"), env_value.encode("utf-8")
        ),
        key=env_value,
        source="env",
    )


class AdminConsole:
    """Everything the admin routes do, with the store behind it."""

    def __init__(
        self,
        settings: Settings,
        *,
        store: AdminStore | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store: AdminStore = store if store is not None else build_admin_store(settings)
        self._monotonic = monotonic
        #: (read at, stored record) for the desk password. Only a record that
        #: was found is kept: the store reads an unreachable Redis as ``None``,
        #: and a blip must not stick for the whole TTL.
        self._dashboard_cache: tuple[float, SecretRecord] | None = None

    @property
    def store(self) -> AdminStore:
        return self._store

    def dashboard_credential(self) -> Credential | None:
        now = self._monotonic()
        cached = self._dashboard_cache
        if cached is not None and now - cached[0] < DASHBOARD_CREDENTIAL_TTL_SECONDS:
            return _credential_from("dashboard", cached[1])
        record = self._store.secret("dashboard")
        self._dashboard_cache = (now, record) if record is not None else None
        return _credential_from("dashboard", record)

    def admin_credential(self) -> Credential | None:
        return _credential("admin", self._store)

    def rotate(self, *, kind: object, current: object, new: object, by: object) -> Credential:
        """Replace a secret. The CURRENT ADMIN secret authorises both kinds;
        the new value is stored hashed; sessions under the old key die with it.
        Returns the credential now in force, so the caller can re-mint its own
        admin session when the admin secret itself changed."""
        if kind not in ("dashboard", "admin"):
            raise AdminRefused("kind must be 'dashboard' or 'admin'.")
        who = checked_operator(by)
        admin = self.admin_credential()
        if admin is None:
            raise AdminRefused("No admin secret is configured; nothing can be rotated.")
        if not isinstance(current, str) or not admin.verify(current):
            raise AdminRefused("The current admin secret does not match.")
        value = checked_new_secret(new)
        if admin.verify(value) or (
            kind == "dashboard"
            and (dash := self.dashboard_credential()) is not None
            and dash.verify(value)
        ):
            raise AdminRefused("The new secret must differ from the secrets in use.")
        now = datetime.now(UTC)
        try:
            self._store.set_secret(
                kind, SecretRecord(hash=hash_secret(value), rotated_by=who, rotated_at=now)
            )
        finally:
            self._dashboard_cache = None  # the next request reads the new one
        self._store.record(
            AuditEvent(
                request_id=SYSTEM_REQUEST_ID,
                event=AuditEventType.ADMIN_SECRET_ROTATED,
                at=now,
                detail={"kind": kind, "by": who},
            )
        )
        _log.warning("Admin console: the %s secret was rotated by %s", kind, who)
        fresh = _credential(kind, self._store)
        assert fresh is not None  # noqa: S101 - just stored
        return fresh

    def state(self) -> dict[str, Any]:
        """What the admin page shows: where each secret currently comes from
        (never a value, never a hash) and the recent admin audit."""
        dash = self.dashboard_credential()
        admin = self.admin_credential()
        return {
            "secrets": {
                "dashboard": {
                    "configured": dash is not None,
                    "source": dash.source if dash else None,
                },
                "admin": {
                    "configured": admin is not None,
                    "source": admin.source if admin else None,
                },
            },
            "audit": [
                {
                    "at": e.at.isoformat(),
                    "event": e.event.value,
                    "detail": {k: v for k, v in e.detail.items() if v is not None},
                }
                for e in self._store.history()
            ][-PAGE_AUDIT_ENTRIES:],
        }


__all__ = ["ADMIN_TOKEN_VAR", "DASHBOARD_TOKEN_VAR", "AdminConsole", "AdminRefused", "Credential"]

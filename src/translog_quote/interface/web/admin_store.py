"""The admin console's durable state: two rotatable secrets and an
append-only admin audit.

- **Secrets**: the quotation desk password every operator uses, and the admin
  secret that gates this console. Each is bootstrapped from an environment
  variable and may be rotated from the console; a rotated value is stored only
  as a salted scrypt hash, and the hash doubles as the signing key for the
  sessions it protects, so rotating one invalidates every session issued under
  the old value. Deleting the stored hash falls back to the environment value:
  that is the recovery path.
- **Audit**: who rotated which secret, when — never the secret itself.

Backends follow the same rule as the store, the watermark, the audit and the
pause flag: Redis when ``durable_backend`` is Redis (production), the state
directory otherwise.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets as _secrets
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, ValidationError

from translog_quote.interface.jobs.automation import as_text
from translog_quote.interface.jobs.retry import with_retry
from translog_quote.observability import get_logger
from translog_quote.pipeline.audit import AuditEvent

if TYPE_CHECKING:
    from pathlib import Path

    from translog_quote.config import Settings

_log = get_logger("interface.web.admin_store")

#: Redis keys, beside the other desk-wide `translog:` keys.
ADMIN_SECRETS_KEY = "translog:admin:secrets"  # noqa: S105 - key name, not a secret
ADMIN_AUDIT_KEY = "translog:admin:audit"

#: Filesystem twins, in ``demo.state_dir``.
ADMIN_FILE = "admin.json"
ADMIN_AUDIT_FILE = "admin-audit.jsonl"

#: A rotated secret must be at least this long — the same bar the dashboard
#: already warns about for its environment token.
MIN_SECRET_CHARS = 20

#: How many admin audit entries a history read returns by default.
HISTORY_LIMIT = 30

SecretKind = Literal["dashboard", "admin"]


class AdminRefused(Exception):
    """An admin request that is well-formed but not allowed as asked: the text
    is written for a person and carries no secret and no provider detail."""


# --- secrets ---------------------------------------------------------------------


def hash_secret(secret: str, *, salt: bytes | None = None) -> str:
    """A salted scrypt hash, self-describing: ``scrypt$<salt hex>$<hash hex>``."""
    salt = salt if salt is not None else _secrets.token_bytes(16)
    digest = hashlib.scrypt(secret.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_secret(secret: str, stored: str) -> bool:
    """Whether ``secret`` is the value ``stored`` hashes, in constant time.
    An unparseable stored value verifies nothing (fail closed)."""
    try:
        scheme, salt_hex, digest_hex = stored.split("$", 2)
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    candidate = hash_secret(secret, salt=salt)
    return hmac.compare_digest(candidate.encode("utf-8"), stored.encode("utf-8"))


def checked_new_secret(value: object) -> str:
    """A new secret as it may be stored: a string, stripped, long enough."""
    if not isinstance(value, str):
        raise AdminRefused("The new secret must be text.")
    text = value.strip()
    if len(text) < MIN_SECRET_CHARS:
        raise AdminRefused(f"A secret must be at least {MIN_SECRET_CHARS} characters long.")
    return text


def checked_operator(value: object) -> str:
    """The person making the change, for the record — never blank."""
    if not isinstance(value, str) or not value.strip():
        raise AdminRefused("This change must be made by a named person.")
    return value.strip()


# --- models ----------------------------------------------------------------------


class SecretRecord(BaseModel):
    """A stored secret hash and who rotated it, when."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    hash: str
    rotated_by: str
    rotated_at: datetime


# --- the store -------------------------------------------------------------------


class AdminStore(Protocol):
    """Durable admin state. Reads never raise: a failed read is ``None``/empty
    and the caller fails closed. Writes raise ``AdminRefused`` with a plain
    sentence when the state could not be recorded."""

    def secret(self, kind: SecretKind) -> SecretRecord | None: ...

    def set_secret(self, kind: SecretKind, record: SecretRecord) -> None: ...

    def record(self, event: AuditEvent) -> None: ...

    def history(self, *, limit: int = HISTORY_LIMIT) -> list[AuditEvent]: ...


def _parse_events(entries: list[Any]) -> list[AuditEvent]:
    events: list[AuditEvent] = []
    for number, entry in enumerate(entries, start=1):
        try:
            events.append(AuditEvent.model_validate_json(as_text(entry)))
        except ValueError:
            _log.warning("Skipping unreadable admin audit entry %d", number)
    return events


class RedisAdminStore:
    """The secrets as one hash, the audit as a list."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def secret(self, kind: SecretKind) -> SecretRecord | None:
        try:
            raw = with_retry(lambda: self._client.hget(ADMIN_SECRETS_KEY, kind))
        except Exception as exc:  # noqa: BLE001 - a read never raises
            _log.warning("Admin secret %s unreadable (%s)", kind, exc)
            return None
        if raw is None:
            return None
        try:
            return SecretRecord.model_validate_json(as_text(raw))
        except ValueError:
            _log.warning("Admin secret %s is stored in an unreadable shape", kind)
            return None

    def set_secret(self, kind: SecretKind, record: SecretRecord) -> None:
        try:
            self._client.hset(ADMIN_SECRETS_KEY, kind, record.model_dump_json())
        except Exception as exc:
            raise AdminRefused(
                "The shared admin state could not be reached; the secret was NOT rotated."
            ) from exc

    def record(self, event: AuditEvent) -> None:
        try:
            self._client.rpush(ADMIN_AUDIT_KEY, event.model_dump_json())
        except Exception as exc:  # noqa: BLE001 - a lost audit line never aborts the action
            _log.warning("Could not append %s to the admin audit (%s)", event.event, exc)

    def history(self, *, limit: int = HISTORY_LIMIT) -> list[AuditEvent]:
        try:
            entries = self._client.lrange(ADMIN_AUDIT_KEY, -limit, -1) or []
        except Exception as exc:  # noqa: BLE001
            _log.warning("Could not read the admin audit (%s)", exc)
            return []
        return _parse_events(entries)


class FileAdminStore:
    """One JSON file for the secrets, one JSONL file for the audit."""

    def __init__(self, directory: Path) -> None:
        self._path = directory / ADMIN_FILE
        self._audit_path = directory / ADMIN_AUDIT_FILE

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> dict[str, Any]:
        try:
            if not self._path.exists():
                return {}
            loaded = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            _log.warning("Admin file %s unreadable (%s)", self._path, exc)
            return {}
        return loaded if isinstance(loaded, dict) else {}

    def _save(self, data: dict[str, Any], what: str) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        except OSError as exc:
            raise AdminRefused(
                f"The admin state at {self._path} could not be written; {what}."
            ) from exc

    def secret(self, kind: SecretKind) -> SecretRecord | None:
        raw = self._load().get("secrets", {}).get(kind)
        if raw is None:
            return None
        try:
            return SecretRecord.model_validate(raw)
        except ValidationError:
            return None

    def set_secret(self, kind: SecretKind, record: SecretRecord) -> None:
        data = self._load()
        data.setdefault("secrets", {})[kind] = record.model_dump(mode="json")
        self._save(data, "the secret was NOT rotated")

    def record(self, event: AuditEvent) -> None:
        try:
            self._audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self._audit_path.open("a", encoding="utf-8") as stream:
                stream.write(event.model_dump_json() + "\n")
        except OSError as exc:  # pragma: no cover - filesystem failure
            _log.warning("Could not append %s to the admin audit (%s)", event.event, exc)

    def history(self, *, limit: int = HISTORY_LIMIT) -> list[AuditEvent]:
        try:
            if not self._audit_path.exists():
                return []
            lines = self._audit_path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            _log.warning("Could not read the admin audit (%s)", exc)
            return []
        return _parse_events([line for line in lines if line.strip()][-limit:])


def build_admin_store(settings: Settings) -> AdminStore:
    """Redis when the durable backend is Redis, else the state directory —
    the rule every other durable surface follows."""
    from translog_quote import bootstrap

    if settings.demo.durable_backend == "redis":
        return RedisAdminStore(bootstrap.build_redis_client(settings))
    return FileAdminStore(settings.demo.state_dir)


__all__ = [
    "ADMIN_AUDIT_FILE",
    "ADMIN_AUDIT_KEY",
    "ADMIN_FILE",
    "ADMIN_SECRETS_KEY",
    "HISTORY_LIMIT",
    "MIN_SECRET_CHARS",
    "AdminRefused",
    "AdminStore",
    "FileAdminStore",
    "RedisAdminStore",
    "SecretKind",
    "SecretRecord",
    "build_admin_store",
    "checked_new_secret",
    "checked_operator",
    "hash_secret",
    "verify_secret",
]

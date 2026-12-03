"""Per-operator passwords: the one mutable secret each named operator sets.

The roster — who may sign in and which mailbox slot they see — stays in the
``TRANSLOG_USERS`` environment variable (``{"alice@acme.com": {"slot":
"account-a"}}``). The *password* is not there: an operator sets their own on the
signup page, and it lives here as a salted scrypt hash, never in the clear.

Backends follow the same rule as the admin store, the watermark, the audit and
the pause flag: Redis when ``durable_backend`` is Redis (production), the state
directory otherwise. The scrypt hashing is shared with the admin store, so an
operator password is stored exactly as a rotated admin secret is.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import BaseModel, ConfigDict, ValidationError

from translog_quote.interface.jobs.automation import as_text
from translog_quote.interface.jobs.retry import with_retry
from translog_quote.observability import get_logger

if TYPE_CHECKING:
    from pathlib import Path

    from translog_quote.config import Settings

_log = get_logger("interface.web.user_store")

#: Redis key, beside the other desk-wide `translog:` keys. One hash, a field per
#: operator username.
USER_PASSWORDS_KEY = "translog:users:passwords"  # noqa: S105 - key name, not a secret

#: Filesystem twin, in ``demo.state_dir``.
USERS_FILE = "users.json"

#: An operator password must be at least this long. With open signup the
#: password is the only barrier on the account, so the floor is a real one — not
#: the 8-character allowance made for the *shared* demo key (a different threat).
MIN_PASSWORD_CHARS = 12


class UserRecord(BaseModel):
    """One operator's stored password hash and when it was first set."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    hash: str
    created_at: datetime


class UserStore(Protocol):
    """Durable operator passwords. Reads never raise: a failed read is ``None``
    and the caller fails closed (no password on file means no sign-in). Writes
    raise ``RuntimeError`` with a plain sentence when the password could not be
    recorded."""

    def password(self, username: str) -> UserRecord | None: ...

    def set_password(self, username: str, record: UserRecord) -> None: ...

    def clear(self, username: str) -> None: ...


class RedisUserStore:
    """Every operator password as one Redis hash, a field per username."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def password(self, username: str) -> UserRecord | None:
        try:
            raw = with_retry(lambda: self._client.hget(USER_PASSWORDS_KEY, username))
        except Exception as exc:  # noqa: BLE001 - a read never raises
            _log.warning("Operator password for %s unreadable (%s)", username, exc)
            return None
        if raw is None:
            return None
        try:
            return UserRecord.model_validate_json(as_text(raw))
        except ValueError:
            _log.warning("Operator password for %s is stored in an unreadable shape", username)
            return None

    def set_password(self, username: str, record: UserRecord) -> None:
        try:
            self._client.hset(USER_PASSWORDS_KEY, username, record.model_dump_json())
        except Exception as exc:
            raise RuntimeError(
                "The shared user state could not be reached; the password was NOT saved."
            ) from exc

    def clear(self, username: str) -> None:
        try:
            self._client.hdel(USER_PASSWORDS_KEY, username)
        except Exception as exc:
            raise RuntimeError(
                "The shared user state could not be reached; the password was NOT cleared."
            ) from exc


class FileUserStore:
    """One JSON file, a username-keyed object of password records."""

    def __init__(self, directory: Path) -> None:
        self._path = directory / USERS_FILE

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> dict[str, Any]:
        try:
            if not self._path.exists():
                return {}
            loaded = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            _log.warning("User file %s unreadable (%s)", self._path, exc)
            return {}
        return loaded if isinstance(loaded, dict) else {}

    def _save(self, data: dict[str, Any], what: str) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        except OSError as exc:
            raise RuntimeError(
                f"The user state at {self._path} could not be written; {what}."
            ) from exc

    def password(self, username: str) -> UserRecord | None:
        raw = self._load().get(username)
        if raw is None:
            return None
        try:
            return UserRecord.model_validate(raw)
        except ValidationError:
            return None

    def set_password(self, username: str, record: UserRecord) -> None:
        data = self._load()
        data[username] = record.model_dump(mode="json")
        self._save(data, "the password was NOT saved")

    def clear(self, username: str) -> None:
        data = self._load()
        if username in data:
            del data[username]
            self._save(data, "the password was NOT cleared")


def build_user_store(settings: Settings) -> UserStore:
    """Redis when the durable backend is Redis, else the state directory —
    the rule every other durable surface follows."""
    from translog_quote import bootstrap

    if settings.demo.durable_backend == "redis":
        return RedisUserStore(bootstrap.build_redis_client(settings))
    return FileUserStore(settings.demo.state_dir)


__all__ = [
    "MIN_PASSWORD_CHARS",
    "USERS_FILE",
    "USER_PASSWORDS_KEY",
    "FileUserStore",
    "RedisUserStore",
    "UserRecord",
    "UserStore",
    "build_user_store",
]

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

#: Per-operator "sessions issued before this second are void" floors, written only by a
#: later release (never by this one) and READ here. One Redis hash, a field per username,
#: with the decimal epoch second as the value; the file twin is a username -> int object.
USER_SESSION_FLOORS_KEY = "translog:users:session_floors"

#: Filesystem twin, in ``demo.state_dir``.
USERS_FILE = "users.json"
SESSION_FLOORS_FILE = "user_session_floors.json"

#: What an unreadable floor VALUE reads as: later than any session this process could have
#: issued, so the operator's sessions are void rather than silently unrestricted.
VOID_FLOOR = 2**62

#: An operator password must be at least this long. With open signup the
#: password is the only barrier on the account, so the floor is a real one — not
#: the 8-character allowance made for the *shared* demo key (a different threat).
MIN_PASSWORD_CHARS = 12


class SessionFloorUnavailableError(RuntimeError):
    """The floor could not be READ (store down, unreadable file). Distinct from "no floor
    was ever set", which is a successful read of 0. Callers must refuse the session."""


def parse_floor(raw: object) -> int:
    """One stored floor value as epoch seconds; anything that is not a plain non-negative
    integer (text, float, bool, negative, absurdly long, null) is ``VOID_FLOOR``."""
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("ascii")
        except UnicodeDecodeError:
            return VOID_FLOOR
    if isinstance(raw, bool):
        return VOID_FLOOR
    if isinstance(raw, int):
        return raw if 0 <= raw < VOID_FLOOR else VOID_FLOOR
    if isinstance(raw, str) and raw.isascii() and raw.isdigit() and len(raw) <= 18:
        return int(raw)
    return VOID_FLOOR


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

    def session_floor(self, username: str) -> int:
        """The authoritative floor for ``username``: 0 when none was ever set, the stored
        epoch second otherwise, ``VOID_FLOOR`` for a malformed value. Raises
        ``SessionFloorUnavailableError`` when it cannot be read. Never cached, never written."""
        ...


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

    def session_floor(self, username: str) -> int:
        try:
            raw = with_retry(lambda: self._client.hget(USER_SESSION_FLOORS_KEY, username))
        except Exception as exc:  # noqa: BLE001 - any failure to read must refuse the session
            raise SessionFloorUnavailableError("The session floor could not be read.") from exc
        return 0 if raw is None else parse_floor(raw)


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

    def session_floor(self, username: str) -> int:
        return _read_floor_file(self._path.parent / SESSION_FLOORS_FILE, username)


def _read_floor_file(path: Path, username: str) -> int:
    """Floor for ``username`` from the floors file. A missing file is "no floors"; a file
    that exists but cannot be read or is not an object is unavailable (fail closed)."""
    try:
        if not path.exists():
            return 0
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SessionFloorUnavailableError("The session floor file could not be read.") from exc
    if not isinstance(loaded, dict):
        raise SessionFloorUnavailableError("The session floor file is not an object.")
    return parse_floor(loaded[username]) if username in loaded else 0


def build_user_store(settings: Settings) -> UserStore:
    """Redis when the durable backend is Redis, else the state directory —
    the rule every other durable surface follows."""
    from translog_quote import bootstrap

    if settings.demo.durable_backend == "redis":
        return RedisUserStore(bootstrap.build_redis_client(settings))
    return FileUserStore(settings.demo.state_dir)


__all__ = [
    "MIN_PASSWORD_CHARS",
    "SESSION_FLOORS_FILE",
    "USERS_FILE",
    "USER_PASSWORDS_KEY",
    "USER_SESSION_FLOORS_KEY",
    "VOID_FLOOR",
    "SessionFloorUnavailableError",
    "FileUserStore",
    "RedisUserStore",
    "UserRecord",
    "UserStore",
    "build_user_store",
    "parse_floor",
]

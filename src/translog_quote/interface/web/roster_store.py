"""Dynamic operator roster: who may sign in and which mailbox slot they own.

The static part lives in ``TRANSLOG_USERS``; this store holds the same map but
is writable at runtime (admin console). Both are merged at sign-in time, with
the env-var winning on a conflict, so the static entries can never be displaced
by a dynamic write.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Protocol

from translog_quote.interface.jobs.retry import with_retry
from translog_quote.observability import get_logger

if TYPE_CHECKING:
    from pathlib import Path

    from translog_quote.config import Settings

_log = get_logger("interface.web.roster_store")

#: Redis key alongside the other ``translog:`` desk keys. One hash, email → slot.
ROSTER_KEY = "translog:users:roster"  # noqa: S105 - key name, not a secret

#: Filesystem twin, in ``demo.state_dir``.
ROSTER_FILE = "roster.json"

#: The 16 Gmail slots the system supports (a–p).
VALID_SLOTS: frozenset[str] = frozenset(f"account-{c}" for c in "abcdefghijklmnop")


class RosterStore(Protocol):
    """Dynamic operator roster — email → mailbox slot.

    Reads never raise: a failed read returns an empty dict and the caller
    falls back to the static env-var entries only.  Writes raise
    ``RuntimeError`` with a plain sentence when the entry could not be saved.
    """

    def all(self) -> dict[str, str]: ...

    def set_slot(self, email: str, slot: str) -> None: ...


class RedisRosterStore:
    """Dynamic roster as a single Redis hash, one field per operator email."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def all(self) -> dict[str, str]:
        try:
            raw = with_retry(lambda: self._client.hgetall(ROSTER_KEY))
        except Exception as exc:  # noqa: BLE001 - reads never raise
            _log.warning("Dynamic roster unreadable (%s)", exc)
            return {}
        if not raw:
            return {}
        from translog_quote.interface.jobs.automation import as_text

        return {as_text(k): as_text(v) for k, v in raw.items()}

    def set_slot(self, email: str, slot: str) -> None:
        try:
            self._client.hset(ROSTER_KEY, email, slot)
        except Exception as exc:
            raise RuntimeError(
                "The roster store could not be reached; the entry was NOT saved."
            ) from exc


class FileRosterStore:
    """One JSON file: ``{email: slot}``, in the state directory."""

    def __init__(self, directory: Path) -> None:
        self._path = directory / ROSTER_FILE

    def _load(self) -> dict[str, Any]:
        try:
            if not self._path.exists():
                return {}
            loaded = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            _log.warning("Roster file %s unreadable (%s)", self._path, exc)
            return {}
        return loaded if isinstance(loaded, dict) else {}

    def all(self) -> dict[str, str]:
        return {str(k): str(v) for k, v in self._load().items()}

    def set_slot(self, email: str, slot: str) -> None:
        data = self._load()
        data[email] = slot
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        except OSError as exc:
            raise RuntimeError(
                f"Roster at {self._path} could not be written; the entry was NOT saved."
            ) from exc


def build_roster_store(settings: Settings) -> RosterStore:
    """Redis when the durable backend is Redis, else the state directory."""
    from translog_quote import bootstrap

    if settings.demo.durable_backend == "redis":
        return RedisRosterStore(bootstrap.build_redis_client(settings))
    return FileRosterStore(settings.demo.state_dir)


__all__ = [
    "ROSTER_FILE",
    "ROSTER_KEY",
    "VALID_SLOTS",
    "FileRosterStore",
    "RedisRosterStore",
    "RosterStore",
    "build_roster_store",
]

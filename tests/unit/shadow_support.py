"""Shared synthetic doubles for the M5-S2 shadow tests. Not collected (no ``test_`` prefix)."""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

CANARY = "ZXQ-CANARY-7731-customer-secret"


class RecordingRedis:
    """The few commands shadow uses, each one recorded, so a test can count commands
    (not round trips). ``fail`` makes every command raise, as an outage does."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.commands: list[tuple[str, tuple[Any, ...]]] = []
        self.values: dict[str, int] = {}
        self.strings: dict[str, tuple[str, int | None]] = {}
        self.ttls: dict[str, int] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.fail = False
        #: Command names that raise (everything else works): one failing command, not an outage.
        self.fail_names: set[str] = set()

    def _log(self, name: str, *args: Any) -> None:
        with self._lock:
            self.commands.append((name, args))
        if self.fail or name in self.fail_names:
            raise ConnectionError("redis is down")

    @property
    def names(self) -> list[str]:
        return [name for name, _ in self.commands]

    def incr(self, key: str) -> int:
        self._log("incr", key)
        with self._lock:
            self.values[key] = self.values.get(key, 0) + 1
            return self.values[key]

    def expire(self, key: str, seconds: int) -> bool:
        self._log("expire", key, seconds)
        self.ttls[key] = seconds
        return True

    def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self._log("set", key, ex)
        with self._lock:
            self.strings[key] = (value, ex)
        return True

    def zadd(self, key: str, mapping: dict[str, float]) -> int:
        self._log("zadd", key, tuple(mapping))
        with self._lock:
            members = self.zsets.setdefault(key, {})
            added = sum(1 for m in mapping if m not in members)
            members.update(mapping)
            return added

    def reset(self) -> None:
        self.commands.clear()


def wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def shadow_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "intent-shadow" and t.is_alive()]

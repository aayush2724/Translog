"""Synthetic doubles for the M5-S3 reviewer tests. Not collected (no ``test_`` prefix).

``KVRedis`` models the parts of Redis the shadow writer and the reviewer reader use, closely
enough that the mistakes a recording stub cannot catch show up: replies are ``bytes`` (the
production client has no ``decode_responses``), ``MGET``/``HMGET`` with no keys raise as real
Redis does, ranges use real lexicographic order and ``(`` / ``[`` / ``-`` / ``+`` bounds, and
keys expire on a fake clock. Every command is logged, so a test counts commands exactly.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from typing import Any

from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord

CANARY = "ZXQ-CANARY-7731-customer-secret"
NOW = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self, start: datetime = NOW) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def _bytes(value: str | bytes) -> bytes:
    return value if isinstance(value, bytes) else value.encode("utf-8")


class KVRedis:
    def __init__(self, clock: FakeClock | None = None) -> None:
        self._lock = threading.RLock()
        self.clock = clock or FakeClock()
        self.commands: list[tuple[str, tuple[Any, ...]]] = []
        self._strings: dict[str, bytes] = {}
        self._zsets: dict[str, dict[bytes, float]] = {}
        self._hashes: dict[str, dict[bytes, bytes]] = {}
        self._counters: dict[str, int] = {}
        self._expires: dict[str, datetime] = {}
        self.fail = False
        self.fail_names: set[str] = set()

    # ------------------------------------------------------------- plumbing
    @property
    def names(self) -> list[str]:
        return [name for name, _ in self.commands]

    def reset(self) -> None:
        self.commands.clear()

    def _log(self, name: str, *args: Any) -> None:
        with self._lock:
            self.commands.append((name, args))
        if self.fail or name in self.fail_names:
            raise ConnectionError("redis is down")

    def _live(self, key: str) -> bool:
        deadline = self._expires.get(key)
        if deadline is not None and deadline <= self.clock.now:
            for table in (self._strings, self._zsets, self._hashes, self._counters):
                table.pop(key, None)
            del self._expires[key]
            return False
        return any(key in t for t in (self._strings, self._zsets, self._hashes, self._counters))

    def ttl_of(self, key: str) -> int | None:
        deadline = self._expires.get(key)
        return None if deadline is None else int((deadline - self.clock.now).total_seconds())

    def keys_now(self) -> list[str]:
        with self._lock:
            tables = (self._strings, self._zsets, self._hashes, self._counters)
            return sorted({k for t in tables for k in list(t) if self._live(k)})

    # ------------------------------------------------------------- commands
    def incr(self, key: str) -> int:
        self._log("incr", key)
        with self._lock:
            self._live(key)
            self._counters[key] = self._counters.get(key, 0) + 1
            return self._counters[key]

    def expire(self, key: str, seconds: int) -> bool:
        self._log("expire", key, seconds)
        with self._lock:
            if not self._live(key):
                return False
            self._expires[key] = self.clock.now + timedelta(seconds=seconds)
            return True

    def set(self, key: str, value: str | bytes, ex: int | None = None) -> bool:
        self._log("set", key, ex)
        with self._lock:
            self._strings[key] = _bytes(value)
            if ex is not None:
                self._expires[key] = self.clock.now + timedelta(seconds=ex)
            else:
                self._expires.pop(key, None)
            return True

    def get(self, key: str) -> bytes | None:
        self._log("get", key)
        with self._lock:
            return self._strings.get(key) if self._live(key) else None

    def mget(self, keys: list[str]) -> list[bytes | None]:
        self._log("mget", tuple(keys))
        if not keys:
            raise ValueError("wrong number of arguments for 'mget' command")
        with self._lock:
            return [self._strings.get(k) if self._live(k) else None for k in keys]

    def zadd(self, key: str, mapping: dict[str, float]) -> int:
        self._log("zadd", key, tuple(mapping))
        with self._lock:
            self._live(key)
            members = self._zsets.setdefault(key, {})
            added = sum(1 for m in mapping if _bytes(m) not in members)
            for member, score in mapping.items():
                members[_bytes(member)] = score
            return added

    def zrevrangebylex(
        self, key: str, maximum: str, minimum: str, start: int | None = None, num: int | None = None
    ) -> list[bytes]:
        self._log("zrevrangebylex", key, maximum, minimum, start, num)
        with self._lock:
            if not self._live(key):
                return []
            members = sorted(self._zsets.get(key, {}), reverse=True)

        def inside(member: bytes) -> bool:
            for bound, upper in ((maximum, True), (minimum, False)):
                if bound in ("+", "-"):
                    continue
                edge = _bytes(bound[1:])
                if bound[0] not in "([":
                    raise ValueError("min or max not valid string range item")
                if upper and not (member < edge or (bound[0] == "[" and member == edge)):
                    return False
                if not upper and not (member > edge or (bound[0] == "[" and member == edge)):
                    return False
            return True

        picked = [m for m in members if inside(m)]
        if start is not None and num is not None:
            picked = picked[start : start + num]
        return picked

    def hsetnx(self, key: str, field: str, value: str | bytes) -> int:
        self._log("hsetnx", key, field)
        with self._lock:
            self._live(key)
            fields = self._hashes.setdefault(key, {})
            if _bytes(field) in fields:
                return 0
            fields[_bytes(field)] = _bytes(value)
            return 1

    def hdel(self, key: str, field: str) -> int:
        self._log("hdel", key, field)
        with self._lock:
            return 1 if self._hashes.get(key, {}).pop(_bytes(field), None) is not None else 0

    def ttl(self, key: str) -> int:
        self._log("ttl", key)
        with self._lock:
            if not self._live(key):
                return -2
            left = self.ttl_of(key)
            return -1 if left is None else left

    def hmget(self, key: str, fields: list[str]) -> list[bytes | None]:
        self._log("hmget", key, tuple(fields))
        if not fields:
            raise ValueError("wrong number of arguments for 'hmget' command")
        with self._lock:
            table = self._hashes.get(key, {}) if self._live(key) else {}
            return [table.get(_bytes(f)) for f in fields]


def record(
    message_id: str = "<m1@customer.test>",
    *,
    at: datetime = NOW,
    regex: str = "uncertain",
    kind: str = "admit_rfq",
    outcome: str = "ok",
    persisted: bool = False,
    failure: str = "",
    latency_ms: int = 120,
    calls: int = 1,
) -> IntentShadowRecord:
    from translog_quote.domain.conversation.decision import EvidenceRef

    return IntentShadowRecord(
        message_id=message_id,
        regex_intent=regex,
        candidate_kind=kind,
        candidate_rule="I8" if kind else "",
        candidate_reason=f"reason {CANARY}" if persisted else "",
        model_outcome=outcome,  # type: ignore[arg-type]
        failure=failure,  # type: ignore[arg-type]
        evidence=(
            (EvidenceRef(message_id=message_id, kind="rfq", span=CANARY, source="intent_shadow"),)
            if persisted
            else ()
        ),
        model_id="model-x",
        rules_version="r1",
        at=at,
        model_calls=calls,
        prompt_tokens=100,
        completion_tokens=20,
        latency_ms=latency_ms,
    )


def freeze_reviewer_clock(monkeypatch: object) -> None:
    """Pin the reviewer's default clock to ``NOW``. Records are written at ``NOW``; a server built
    through ``build_service`` otherwise reads "today" from the real clock, so a test that passed
    on the day it was written listed nothing the next UTC day."""
    from translog_quote.interface.web import shadow_review

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
            return NOW

    monkeypatch.setattr(shadow_review, "datetime", _Frozen)  # type: ignore[attr-defined]

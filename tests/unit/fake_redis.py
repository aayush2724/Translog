"""A minimal in-memory Redis double for the durable-store tests.

Not a pytest module (no ``test_`` prefix, so it is not collected). It implements
only the commands ``RedisStore`` / ``RedisDemonstrationStore`` / ``RedisAuditLog``
use — ``hset``/``hgetall``, ``get``/``set``, ``rpush``/``lrange`` and a
transactional ``pipeline`` — and returns ``bytes`` for values and hash fields,
exactly as ``redis-py`` does when the client is built without ``decode_responses``
(which is how ``build_redis`` builds it). A real ``fakeredis`` dependency is not
added: the project already hand-rolls a queue-specific fake, and these few
commands are cheaper to model directly than to take on a dependency.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable


def _b(value: object) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode("utf-8")
    return str(value).encode("utf-8")


class FakeRedis:
    """A tiny subset of the redis-py client, in memory. One instance = one DB, so
    passing the same instance to a second store models a process restart."""

    def __init__(self) -> None:
        self._hashes: dict[str, dict[bytes, bytes]] = {}
        self._strings: dict[str, bytes] = {}
        self._lists: dict[str, list[bytes]] = {}

    # --- hashes (requests / threads) ---
    def hset(
        self,
        name: str,
        key: object = None,
        value: object = None,
        mapping: dict[str, str] | None = None,
    ) -> int:
        pairs = [(key, value)] if key is not None else []
        pairs += list((mapping or {}).items())
        created = 0
        for k, v in pairs:
            created += 0 if _b(k) in self._hashes.get(name, {}) else 1
            self._hashes.setdefault(name, {})[_b(k)] = _b(v)
        return created

    def hmget(self, name: str, keys: list[str]) -> list[bytes | None]:
        table = self._hashes.get(name, {})
        return [table.get(_b(k)) for k in keys]

    def hsetnx(self, name: str, key: object, value: object) -> int:
        if _b(key) in self._hashes.get(name, {}):
            return 0
        return self.hset(name, key, value)

    def eval(self, script: str, numkeys: int, *args: object) -> int:
        if "local current" in script and "ARGV[5]" in script:
            drafts, claims, requests, threads, key, expected, replacement, record, thread = args
            current = self.hget(str(drafts), key)
            if current != _b(expected):
                if replacement:
                    return int(current == _b(replacement))
                return int(
                    current is None
                    and self.hget(str(requests), key) == _b(record)
                    and self.hget(str(threads), key) == _b(thread)
                )
            if self.hget(str(claims), key):
                return 0
            if replacement:
                self.hset(str(drafts), key, replacement)
            else:
                self.hset(str(requests), key, record)
                self.hset(str(threads), key, thread)
                self.hdel(str(drafts), key)
            return 1
        assert numkeys == 4 and "HSETNX" in script
        drafts, claims, requests, threads, key, expected, state, message_ids = args
        if self.hget(str(drafts), key) != _b(expected):
            return 0
        request = json.loads(self.hget(str(requests), key) or "{}")
        thread = json.loads(self.hget(str(threads), key) or "{}")
        if request.get("state", "") != state or thread.get("message_ids", []) != json.loads(
            str(message_ids)
        ):
            return 0
        return self.hsetnx(str(claims), key, "1")

    def hgetall(self, name: str) -> dict[bytes, bytes]:
        return dict(self._hashes.get(name, {}))

    def hget(self, name: str, key: object) -> bytes | None:
        return self._hashes.get(name, {}).get(_b(key))

    # --- strings (watermark) ---
    def get(self, name: str) -> bytes | None:
        return self._strings.get(name)

    def set(self, name: str, value: object, nx: bool = False, ex: int | None = None) -> bool | None:  # noqa: FBT001, FBT002
        """``nx=True`` is the real client's contract: ``None`` (falsy) when the
        key already exists, ``True`` when set. ``ex`` is accepted and ignored."""
        if nx and name in self._strings:
            return None
        self._strings[name] = _b(value)
        return True

    def getdel(self, name: str) -> bytes | None:
        """Atomic get-and-delete, the primitive a single-use value relies on."""
        return self._strings.pop(name, None)

    def hdel(self, name: str, *keys: object) -> int:
        bucket = self._hashes.get(name, {})
        return sum(1 for key in keys if bucket.pop(_b(key), None) is not None)

    def delete(self, *names: str) -> int:
        removed = 0
        for name in names:
            for bucket in (self._strings, self._hashes, self._lists):
                if name in bucket:
                    del bucket[name]  # type: ignore[arg-type]
                    removed += 1
        return removed

    # --- lists (audit) ---
    def rpush(self, name: str, *values: object) -> int:
        bucket = self._lists.setdefault(name, [])
        bucket.extend(_b(v) for v in values)
        return len(bucket)

    def scan_iter(self, match: str = "*") -> list[bytes]:
        from fnmatch import fnmatchcase

        names = {*self._hashes, *self._strings, *self._lists}
        return [n.encode() for n in sorted(names) if fnmatchcase(n, match)]

    def lrange(self, name: str, start: int, end: int) -> list[bytes]:
        bucket = self._lists.get(name, [])
        if end == -1:
            return list(bucket[start:])
        return list(bucket[start : end + 1])

    # --- transactions (atomic request+thread commit) ---
    def pipeline(self, transaction: bool = True) -> _FakePipeline:  # noqa: FBT001, FBT002
        return _FakePipeline(self)


class _FakePipeline:
    """Buffers ``hset`` calls and applies them all on ``execute`` — a stand-in for
    MULTI/EXEC. In this single-threaded fake, applying them together on execute is
    exactly the atomicity the real transaction provides."""

    def __init__(self, redis: FakeRedis) -> None:
        self._redis = redis
        self._ops: list[tuple[str, tuple[object, ...]]] = []

    def hset(self, name: str, key: object, value: object) -> _FakePipeline:
        self._ops.append(("hset", (name, key, value)))
        return self

    def hdel(self, name: str, key: object) -> _FakePipeline:
        self._ops.append(("hdel", (name, key)))
        return self

    def execute(self) -> list[int]:
        results = [getattr(self._redis, method)(*args) for method, args in self._ops]
        self._ops = []
        return results


class FailingPipeline(_FakePipeline):
    """A pipeline whose ``execute`` raises, to prove an atomic commit leaves
    nothing behind (neither request nor thread) and the cache unchanged."""

    def execute(self) -> list[int]:
        raise RuntimeError("simulated Redis EXEC failure")


class FailingCommitRedis(FakeRedis):
    """A FakeRedis whose transactional pipeline fails on execute."""

    def pipeline(self, transaction: bool = True) -> _FakePipeline:  # noqa: FBT001, FBT002
        return FailingPipeline(self)


def keys_of(redis: FakeRedis) -> Iterable[str]:
    """Every key this fake currently holds, across hashes/strings/lists."""
    return (*redis._hashes.keys(), *redis._strings.keys(), *redis._lists.keys())

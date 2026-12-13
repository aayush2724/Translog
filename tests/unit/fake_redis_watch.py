"""A WATCH/MULTI/EXEC-capable extension of the Redis double (M3 commit tests).

Not a pytest module. Every write bumps a per-key version; a pipeline that
WATCHed a key raises ``redis.exceptions.WatchError`` on ``execute`` when that
key's version moved, which is how real Redis aborts an optimistic transaction.
``before_exec`` lets a test inject a concurrent writer between the checks and
EXEC. Before ``multi()`` reads run immediately, as redis-py's watching
pipeline does; after it, commands are buffered.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tests.unit.fake_redis import FakeRedis, _b


class WatchingRedis(FakeRedis):
    def __init__(self) -> None:
        super().__init__()
        self.versions: dict[str, int] = {}
        self.before_exec: Callable[[], None] | None = None
        self.commands: list[str] = []

    def _bump(self, name: str) -> None:
        self.versions[name] = self.versions.get(name, 0) + 1

    def hset(
        self,
        name: str,
        key: object = None,
        value: object = None,
        mapping: dict[str, str] | None = None,
    ) -> int:
        self._bump(name)
        self.commands.append(f"hset {name}")
        return super().hset(name, key, value, mapping=mapping)

    def hmget(self, name: str, keys: list[str]) -> list[bytes | None]:
        self.commands.append(f"hmget {name}")
        return super().hmget(name, keys)

    def hdel(self, name: str, *keys: object) -> int:
        self._bump(name)
        self.commands.append(f"hdel {name}")
        return super().hdel(name, *keys)

    def rpush(self, name: str, *values: object) -> int:
        self._bump(name)
        self.commands.append(f"rpush {name}")
        return super().rpush(name, *values)

    def set(self, name: str, value: object, nx: bool = False, ex: int | None = None) -> bool | None:  # noqa: FBT001, FBT002
        self._bump(name)
        self.commands.append(f"set {name}")
        return super().set(name, value, nx=nx, ex=ex)

    def hget(self, name: str, key: object) -> bytes | None:
        self.commands.append(f"hget {name}")
        return super().hget(name, key)

    def hgetall(self, name: str) -> dict[bytes, bytes]:
        self.commands.append(f"hgetall {name}")
        return super().hgetall(name)

    def get(self, name: str) -> bytes | None:
        self.commands.append(f"get {name}")
        return super().get(name)

    def hexists(self, name: str, key: object) -> bool:
        self.commands.append(f"hexists {name}")
        return _b(key) in self._hashes.get(name, {})

    def type(self, name: str) -> bytes:
        if name in self._hashes and self._hashes[name]:
            return b"hash"
        if name in self._lists and self._lists[name]:
            return b"list"
        if name in self._strings:
            return b"string"
        return b"none"

    def pipeline(self, transaction: bool = True) -> Any:  # noqa: FBT001, FBT002
        return _WatchPipeline(self)


class _WatchPipeline:
    def __init__(self, redis: WatchingRedis) -> None:
        self._redis = redis
        self._watched: dict[str, int] = {}
        self._ops: list[tuple[str, tuple[object, ...]]] | None = None

    def watch(self, *names: str) -> None:
        self._watched = {n: self._redis.versions.get(n, 0) for n in names}

    def multi(self) -> None:
        self._ops = []

    def __getattr__(self, method: str) -> Any:
        target = getattr(self._redis, method)

        def call(*args: object, **kwargs: object) -> Any:
            if self._ops is None:
                return target(*args, **kwargs)
            self._ops.append((method, args))
            return self

        return call

    def execute(self) -> list[Any]:
        from redis.exceptions import WatchError

        if self._redis.before_exec is not None:
            hook, self._redis.before_exec = self._redis.before_exec, None
            hook()
        if any(self._redis.versions.get(n, 0) != v for n, v in self._watched.items()):
            self.reset()
            raise WatchError("watched key changed")
        ops = self._ops or []
        self.reset()
        return [getattr(self._redis, m)(*a) for m, a in ops]

    def reset(self) -> None:
        self._watched = {}
        self._ops = None

"""A Redis client that can only read (plan M4, historical replay).

The replay runs against a *copy* of a store (an export loaded into a local
Redis). This wrapper makes its read-only promise structural rather than a
matter of care: every command not on the read list raises before it reaches
the server, and every command that does run is logged, so a test can prove the
source saw no write.
"""

from __future__ import annotations

from typing import Any

#: The only commands the replay may send.
READ_COMMANDS = frozenset(
    {
        "get",
        "hget",
        "hgetall",
        "hmget",
        "hkeys",
        "hlen",
        "lrange",
        "llen",
        "exists",
        "type",
        "scan_iter",
        "ping",
    }
)


class ReadOnlyViolationError(PermissionError):
    """A write was attempted through the read-only client."""


class ReadOnlyRedis:
    def __init__(self, client: Any) -> None:
        self._client = client
        #: Every command sent, in order.
        self.commands: list[str] = []

    def __getattr__(self, name: str) -> Any:
        if name not in READ_COMMANDS:
            raise ReadOnlyViolationError(f"The replay is read-only: {name!r} refused.")
        method = getattr(self._client, name)

        def call(*args: Any, **kwargs: Any) -> Any:
            self.commands.append(name)
            return method(*args, **kwargs)

        return call

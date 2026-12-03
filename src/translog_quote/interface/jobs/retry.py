"""The ONE bounded retry layer for a transient broker drop.

Shared by the queue (enqueue, status reads, the worker lock) and the automation
pause flag, so there is exactly one retry policy to reason about and to test.
Only redis-py's ``ConnectionError``/``TimeoutError`` — the transient Upstash
drop — are retried, a few times with a short backoff; any other error
propagates at once. Redis-py's own ``retry`` is deliberately NOT configured on
the client. Small on purpose: one "Connection closed by server" is absorbed; a
real outage still surfaces quickly rather than hanging a page or a worker.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

RETRY_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 0.2


def _transient_errors() -> tuple[type[BaseException], ...]:
    """The exception classes a retry may absorb; none without redis installed."""
    try:
        from redis.exceptions import ConnectionError as RedisConnectionError
        from redis.exceptions import TimeoutError as RedisTimeoutError
    except ImportError:  # pragma: no cover - a core install without the extra
        return ()
    return (RedisConnectionError, RedisTimeoutError)


def with_retry[T](
    operation: Callable[[], T],
    *,
    attempts: int = RETRY_ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Run a Redis operation, retrying a transient connection drop a few times.

    Retrying an enqueue is safe because the RQ job id is the request's
    deterministic idempotency key: a retry after a lost response joins the
    existing job rather than creating a duplicate. A flag read or a queue push
    is safe to retry for the same reason: idempotent, or keyed.
    """
    transient = _transient_errors()
    last: BaseException | None = None
    for attempt in range(attempts):
        try:
            return operation()
        except transient as exc:
            last = exc
            if attempt + 1 < attempts:
                sleep(RETRY_BACKOFF_SECONDS * (attempt + 1))
    assert last is not None  # noqa: S101 - loop runs at least once
    raise last

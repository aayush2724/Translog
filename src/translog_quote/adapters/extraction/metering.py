"""Token and latency telemetry for model calls.

Counts and milliseconds only. Nothing here reads, keeps or logs a request or
response body: the meter sees the ``usage`` numbers and a clock, and the
transport wrapper passes everything else through untouched.
"""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING, Any

from translog_quote.adapters.extraction.transport import ModelTimeout, _Throttled
from translog_quote.ports.usage import UsageSnapshot

if TYPE_CHECKING:
    from collections.abc import Callable

    from translog_quote.adapters.extraction.transport import ChatTransport


class UsageMeter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = UsageSnapshot()

    def snapshot(self) -> UsageSnapshot:
        with self._lock:
            return self._state

    def record(
        self,
        *,
        prompt: int,
        completion: int,
        latency_ms: int,
        failed: bool,
        timeout: bool = False,
        throttled: bool = False,
    ) -> None:
        with self._lock:
            s = self._state
            self._state = UsageSnapshot(
                s.calls + 1,
                s.failures + int(failed),
                s.prompt_tokens + prompt,
                s.completion_tokens + completion,
                s.latency_ms + latency_ms,
                s.timeouts + int(timeout),
                s.throttled + int(throttled),
            )


def _count(body: object, key: str) -> int:
    usage = body.get("usage") if isinstance(body, dict) else None
    value = usage.get(key) if isinstance(usage, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


class MeteredTransport:
    """A ``ChatTransport`` that counts what passes through it."""

    def __init__(
        self,
        inner: ChatTransport,
        meter: UsageMeter,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._inner = inner
        self.meter = meter
        self._clock = clock

    def post_chat_completion(self, payload: dict[str, Any]) -> dict[str, Any]:
        started = self._clock()
        try:
            body = self._inner.post_chat_completion(payload)
        except BaseException as exc:
            self.meter.record(
                prompt=0,
                completion=0,
                latency_ms=round((self._clock() - started) * 1000),
                failed=True,
                timeout=isinstance(exc, ModelTimeout),
                throttled=isinstance(exc, _Throttled),
            )
            raise
        self.meter.record(
            prompt=_count(body, "prompt_tokens"),
            completion=_count(body, "completion_tokens"),
            latency_ms=round((self._clock() - started) * 1000),
            failed=False,
        )
        return body

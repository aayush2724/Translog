"""Model-usage counters: calls, tokens and milliseconds, never text."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class UsageSnapshot:
    calls: int = 0
    failures: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    timeouts: int = 0
    throttled: int = 0

    def since(self, earlier: UsageSnapshot) -> UsageSnapshot:
        return UsageSnapshot(
            self.calls - earlier.calls,
            self.failures - earlier.failures,
            self.prompt_tokens - earlier.prompt_tokens,
            self.completion_tokens - earlier.completion_tokens,
            self.latency_ms - earlier.latency_ms,
            self.timeouts - earlier.timeouts,
            self.throttled - earlier.throttled,
        )


class UsageSource(Protocol):
    """Anything that can say how much model use it has seen so far."""

    def snapshot(self) -> UsageSnapshot: ...

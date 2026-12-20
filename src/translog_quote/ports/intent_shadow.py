"""Where M5-S2 shadow intent records and the daily inspection budget live.

Observation only: nothing read through these ports routes, counts, drafts or
sends. Both raise on any store failure; the runner treats that as "stop shadow
for a while", never as a reason to touch the message.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from datetime import datetime

    from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord


class ShadowBudget(Protocol):
    """The account's daily inspection allowance, shared by every process.

    One unit is charged per inspection the worker starts, before it knows whether a
    model call will follow: carrier-status and automated mail are inspected without
    one. A unit therefore bounds model calls from above; the record's ``model_calls``
    says how many were actually made."""

    def charge_inspection(self, now: datetime) -> bool:
        """Charge one inspection. ``False`` when none is left; raises when the store fails."""
        ...


class ShadowRecordSink(Protocol):
    """Persists one record. Holds no text unless evidence persistence was enabled."""

    def put(self, record: IntentShadowRecord) -> None: ...

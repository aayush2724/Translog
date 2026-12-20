"""Redis persistence for M5-S2 shadow intent records and the daily inspection budget.

Two key families per account, both outside every hash the rollback fence,
``commit_decision`` and ``ci_dump`` read, so no existing safety check can see
them:

* ``<ns>:<account>:ci:ishadow-inspections:<YYYYMMDD>``  an integer, ``INCR``'d.
* ``<ns>:<account>:ci:ishadow:<YYYYMMDD>:<digest>`` one record, ``SET ... EX``.

Command cost (commands, not round trips):

* budget zero, or already exhausted today in this process: 0
* first call of the day: ``INCR`` + ``EXPIRE`` (+ ``SET`` for the record) = 3
* every later call: ``INCR`` (+ ``SET``) = 2
* a call over the limit: 1 ``INCR``, then 0 for the rest of that day

``SET ... EX`` carries its own TTL, so a record can never outlive its retention
by a failed second command. When evidence persistence is off the record is
redacted here, at the last step before the wire, so no caller can forget it.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from translog_quote.adapters.store.redis import STORE_NAMESPACE

if TYPE_CHECKING:
    from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord

_log = logging.getLogger("translog.adapters.store.intent_shadow_redis")

_BUDGET_TTL_SECONDS = 2 * 24 * 60 * 60
_DAY = "%Y%m%d"


def redact(record: IntentShadowRecord) -> IntentShadowRecord:
    """The record without anything derived from customer text or a provider message."""
    return record.model_copy(update={"evidence": (), "candidate_reason": ""})


class RedisIntentShadowStore:
    """Both ports for one account. Thread-safe: a Redis client is, and the only
    local state is a day label that is assigned whole."""

    def __init__(
        self,
        client: Any,
        *,
        account_id: str,
        daily_inspections: int,
        retention_days: int,
        persist_evidence: bool = False,
    ) -> None:
        account = account_id or "default"
        self._client = client
        self._charge_prefix = f"{STORE_NAMESPACE}:{account}:ci:ishadow-inspections:"
        self._record_prefix = f"{STORE_NAMESPACE}:{account}:ci:ishadow:"
        self._limit = max(0, daily_inspections)
        self._ttl = max(1, retention_days) * 24 * 60 * 60
        self._persist_evidence = persist_evidence
        self._exhausted_day: str | None = None

    def charge_inspection(self, now: datetime) -> bool:
        day = now.strftime(_DAY)
        if self._limit == 0 or self._exhausted_day == day:
            return False
        key = self._charge_prefix + day
        used = int(self._client.incr(key))
        if used == 1:
            try:
                self._client.expire(key, _BUDGET_TTL_SECONDS)
            except Exception as exc:  # noqa: BLE001 - one dated counter left without a TTL is harmless
                _log.warning("intent shadow budget expiry failed (%s)", type(exc).__name__)
        if used > self._limit:
            self._exhausted_day = day
            return False
        return True

    def put(self, record: IntentShadowRecord) -> None:
        stored = record if self._persist_evidence else redact(record)
        day = (stored.at or datetime.now(UTC)).strftime(_DAY)
        digest = hashlib.sha256(stored.message_id.encode("utf-8")).hexdigest()[:24]
        self._client.set(
            f"{self._record_prefix}{day}:{digest}", stored.model_dump_json(), ex=self._ttl
        )

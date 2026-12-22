"""Redis persistence for M5-S2 shadow intent records and the daily inspection budget.

Per account, all outside every hash the rollback fence, ``commit_decision`` and
``ci_dump`` read, so no existing safety check can see them (names: ``intent_shadow_keys``):

* ``ci:ishadow-inspections:<YYYYMMDD>``  an integer, ``INCR``'d.
* ``ci:ishadow:<YYYYMMDD>:<digest>``     one record, ``SET ... EX``.
* ``ci:ishadow-index:<YYYYMMDD>``        M5-S3: a sorted set (all scores 0) of
  ``<13-digit ms>:<digest>``, so the reviewer page can list a day without ``SCAN``.

Command cost (commands, not round trips):

* budget zero, or already exhausted today in this process: 0
* first call of the day: ``INCR`` ``EXPIRE`` record ``SET`` index ``ZADD`` ``EXPIRE`` = 5
* every later call: ``INCR`` + ``SET`` + ``ZADD`` + ``EXPIRE`` = 4
* a call over the limit: 1 ``INCR``, then 0 for the rest of that day

``SET ... EX`` carries its own TTL, so a record can never outlive its retention by a failed
second command. The index key is given a TTL on EVERY write (retention plus one day, so it
always outlives the records it names): a crash between ``ZADD`` and ``EXPIRE`` is healed by the
next write instead of leaving a key with no expiry. The index is written AFTER the record, and
an index failure is logged by class name and swallowed: the record is still stored (it is just
not listed and expires on schedule), and the runner's breaker is untouched. Its size is bounded
by the daily inspection budget. When evidence persistence is off the record is redacted here, at
the last step before the wire, so no caller can forget it.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from translog_quote.adapters.store import intent_shadow_keys as keys

if TYPE_CHECKING:
    from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord

_log = logging.getLogger("translog.adapters.store.intent_shadow_redis")

_BUDGET_TTL_SECONDS = 2 * 24 * 60 * 60
_DAY_SECONDS = 24 * 60 * 60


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
        self._client = client
        self._account = account_id
        self._limit = max(0, daily_inspections)
        self._ttl = max(1, retention_days) * _DAY_SECONDS
        self._persist_evidence = persist_evidence
        self._exhausted_day: str | None = None

    def charge_inspection(self, now: datetime) -> bool:
        day = now.strftime(keys.DAY_FORMAT)
        if self._limit == 0 or self._exhausted_day == day:
            return False
        key = keys.charge_prefix(self._account) + day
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
        at = stored.at or datetime.now(UTC)
        day = at.strftime(keys.DAY_FORMAT)
        digest = keys.message_digest(stored.message_id)
        self._client.set(
            keys.record_key(self._account, day, digest), stored.model_dump_json(), ex=self._ttl
        )
        self._index(day, at, digest)

    def _index(self, day: str, at: datetime, digest: str) -> None:
        try:
            index = keys.index_key(self._account, day)
            self._client.zadd(index, {keys.index_member(at, digest): 0})
            self._client.expire(index, self._ttl + _DAY_SECONDS)
        except Exception as exc:  # noqa: BLE001 - an unlisted record is harmless; shadow never stops mail
            _log.warning("intent shadow index write failed (%s)", type(exc).__name__)

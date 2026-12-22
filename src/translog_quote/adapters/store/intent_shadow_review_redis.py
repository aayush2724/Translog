"""Redis reads and verdict writes for the M5-S3 shadow reviewer page, for ONE account.

Command cost (commands, not round trips; nothing here ever uses ``SCAN``, ``KEYS``, ``TYPE``
or ``HKEYS``, which the production Redis user refuses):

* ``page``      1 ``ZREVRANGEBYLEX``; when it names members, +1 ``MGET`` (the records);
                when any record is readable, +1 ``HMGET`` (this reviewer's verdicts) = 1 to 3.
                An empty day costs exactly 1.
* ``records``   1 ``ZREVRANGEBYLEX`` + ``ceil(n / 100)`` ``MGET`` (at most 6 for 500 records).
* ``record``    1 ``GET``.
* ``add_verdict``  1 ``HSETNX``; when it creates the verdict, +1 ``EXPIRE`` (refreshed on every
                creation, so the hash can never be left without a TTL) = 1 or 2.

An index member whose record has expired, was never readable, or fails validation is
skipped, never an error, and the cursor is the last member SCANNED, so a page of nothing but
expired records still advances. ``MGET`` and ``HMGET`` are never sent with zero keys (real
Redis rejects that). Replies may be ``bytes`` (the client is built without
``decode_responses``) or ``str``. This adapter touches only ``ci:ishadow*`` keys.
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import ValidationError

from translog_quote.adapters.store import intent_shadow_keys as keys
from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord
from translog_quote.domain.conversation.intent_shadow_review import (
    ReviewPage,
    ShadowVerdict,
    StoredRecord,
    valid_cursor,
    valid_digest,
)

_log = logging.getLogger("translog.adapters.store.intent_shadow_review_redis")

_DAY_SECONDS = 24 * 60 * 60
_MGET_CHUNK = 100


def _text(value: object) -> str:
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)


class RedisShadowReviewStore:
    def __init__(self, client: Any, *, account_id: str, verdict_retention_days: int) -> None:
        self._client = client
        self._account = account_id
        self._verdict_ttl = max(1, verdict_retention_days) * _DAY_SECONDS

    # ---------------------------------------------------------------- reads
    def _members(self, day: str, after: str | None, count: int) -> list[str]:
        upper = "+" if after is None else "(" + after
        raw = self._client.zrevrangebylex(
            keys.index_key(self._account, day), upper, "-", start=0, num=count
        )
        # A member that is not exactly ``<ms>:<digest>`` is ignored: the key is ours, but
        # nothing read back from Redis is trusted to be well formed.
        out: list[str] = []
        for member in raw or []:
            text = _text(member)
            if valid_cursor(text):
                out.append(text)
        return out

    def _load(self, day: str, digests: list[str]) -> dict[str, IntentShadowRecord]:
        found: dict[str, IntentShadowRecord] = {}
        for start in range(0, len(digests), _MGET_CHUNK):
            chunk = digests[start : start + _MGET_CHUNK]
            values = self._client.mget([keys.record_key(self._account, day, d) for d in chunk])
            for digest, value in zip(chunk, values or [], strict=False):
                if value is None:
                    continue
                try:
                    found[digest] = IntentShadowRecord.model_validate_json(_text(value))
                except ValidationError:
                    _log.warning("intent shadow record unreadable (ValidationError)")
        return found

    def page(self, day: str, cursor: str | None, limit: int, reviewer: str) -> ReviewPage:
        if cursor is not None and not valid_cursor(cursor):
            raise ValueError("cursor")
        limit = max(1, limit)
        members = self._members(day, cursor, limit + 1)
        scanned = members[:limit]
        next_cursor = scanned[-1] if len(members) > limit else None
        digests: list[str] = []
        for member in scanned:
            digest = member.split(":", 1)[1]
            if digest not in digests:  # a re-inspection indexes the same record twice
                digests.append(digest)
        found = self._load(day, digests) if digests else {}
        items = tuple(StoredRecord(day, d, found[d]) for d in digests if d in found)
        mine: dict[str, ShadowVerdict] = {}
        if items:
            who = keys.reviewer_hash(reviewer)
            values = self._client.hmget(
                keys.verdicts_key(self._account, day), [f"{i.digest}:{who}" for i in items]
            )
            for item, value in zip(items, values or [], strict=False):
                if value is None:
                    continue
                try:
                    mine[item.digest] = ShadowVerdict.model_validate_json(_text(value))
                except ValidationError:
                    _log.warning("intent shadow verdict unreadable (ValidationError)")
        return ReviewPage(items=items, mine=mine, next_cursor=next_cursor, scanned=len(scanned))

    def records(self, day: str, cap: int) -> tuple[tuple[StoredRecord, ...], bool]:
        cap = max(1, cap)
        members = self._members(day, None, cap + 1)
        truncated = len(members) > cap
        digests: list[str] = []
        for member in members[:cap]:
            digest = member.split(":", 1)[1]
            if digest not in digests:
                digests.append(digest)
        found = self._load(day, digests) if digests else {}
        return tuple(StoredRecord(day, d, found[d]) for d in digests if d in found), truncated

    def record(self, day: str, digest: str) -> IntentShadowRecord | None:
        if not valid_digest(digest):
            return None
        raw = self._client.get(keys.record_key(self._account, day, digest))
        if raw is None:
            return None
        try:
            return IntentShadowRecord.model_validate_json(_text(raw))
        except ValidationError:
            return None

    # --------------------------------------------------------------- verdict
    def add_verdict(self, verdict: ShadowVerdict) -> bool:
        key = keys.verdicts_key(self._account, verdict.day)
        field = f"{verdict.digest}:{keys.reviewer_hash(verdict.reviewer)}"
        created = bool(self._client.hsetnx(key, field, verdict.model_dump_json()))
        if created:
            try:
                self._client.expire(key, self._verdict_ttl)
            except Exception:
                # Never leave a verdict that cannot expire: take it back (best effort) and let
                # the caller see the failure. The reviewer may simply file it again.
                try:
                    self._client.hdel(key, field)
                except Exception as cleanup:  # noqa: BLE001 - the original failure is what matters
                    _log.warning("shadow verdict rollback failed (%s)", type(cleanup).__name__)
                raise
        elif self._client.ttl(key) == -1:
            # A crash between HSETNX and EXPIRE left a hash with no expiry: the next attempt on
            # that day heals it. (-2 means the key just expired; nothing to do.)
            self._client.expire(key, self._verdict_ttl)
        return created

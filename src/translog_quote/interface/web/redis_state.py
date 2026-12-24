"""Redis-backed durable variants of the watermark and audit stores.

Restart-safe operations needs more than the request store: the operations
**watermark** and the **audit** trail live outside ``StorePort`` (in
``DemonstrationFile`` and ``JsonFileAuditLog``), and on Render's free tier their
files are wiped on every restart just like the store. These two classes mirror
those file-backed ones API-for-API so ``LiveSession`` uses them interchangeably,
backed by Redis keys namespaced per account and kept apart from the RQ keys::

    translog:store:<account_id>:watermark   String  Demonstration JSON
    translog:store:<account_id>:quarantine  String  QuarantineRecord list JSON (separate key)
    translog:store:<account_id>:audit        List    RPUSH AuditEvent JSON

Only selected when ``demo.durable_backend == "redis"`` (production); local, demo
and test runs keep the filesystem classes unchanged.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from translog_quote.errors import ContractViolation
from translog_quote.interface.web.demonstration import (
    AMBIGUOUS_CORRELATION,
    MAX_HELD_REPLY_RECORDS,
    MAX_TERMINAL_SKIP_RECORDS,
    TERMINAL_SKIP_TTL_SECONDS,
    Demonstration,
    HeldReplyRecord,
    TerminalSkipRecord,
)
from translog_quote.observability import describe_failure, get_logger
from translog_quote.pipeline.audit import AuditEvent

if TYPE_CHECKING:
    from datetime import datetime

_log = get_logger("interface.web.redis_state")

#: Same key root the RedisStore uses (``adapters.store.redis.STORE_NAMESPACE``),
#: repeated here rather than imported because ``interface`` may not import
#: ``adapters``. The exact per-account key strings are pinned by tests, so the two
#: cannot drift apart unnoticed.
STORE_NAMESPACE = "translog:store"


def _text(value: Any) -> str:
    """A Redis reply as text; ``build_redis_client`` does not decode responses, so
    values arrive as ``bytes`` (a fake may return ``str`` already)."""
    if isinstance(value, bytes | bytearray):
        return value.decode("utf-8")
    return str(value)


class RedisDemonstrationStore:
    """A ``DemonstrationFile``-compatible store keeping the demonstration and its
    watermark in one Redis key.

    In operations mode only the watermark is exercised (``record_watermark`` and
    ``current.last_poll_watermark``); the full :class:`Demonstration` is persisted
    anyway so the class is correct if ever used in demonstration mode too.
    """

    def __init__(self, client: Any, *, account_id: str | None = None) -> None:
        self._client = client
        account = account_id or "default"
        self._key = f"{STORE_NAMESPACE}:{account}:watermark"
        self._quarantine_key = f"{STORE_NAMESPACE}:{account}:quarantine"
        self._terminal_skips_key = f"{STORE_NAMESPACE}:{account}:terminal-skips"
        self._held_replies_key = f"{STORE_NAMESPACE}:{account}:held-replies"
        # Ambiguous-correlation records live in their own hash. The previous release
        # validates every field of ``held-replies`` strictly, so new fields there
        # would make a rollback read it as corrupt; a separate key is simply ignored.
        self._ambiguous_key = f"{STORE_NAMESPACE}:{account}:ambiguous-messages"
        self.held_ledger_usable = True
        self.current = self._load()
        self.quarantine_records = self._load_quarantine()
        self.terminal_skips = self._load_terminal_skips()
        self.held_replies = self._load_held_replies()

    @property
    def path(self) -> str:
        return self._key

    def _load_quarantine(self) -> tuple:  # type: ignore[type-arg]
        from translog_quote.interface.web.demonstration import QuarantineRecord

        raw = self._client.get(self._quarantine_key)
        if raw is None:
            return ()
        try:
            import json

            data = json.loads(_text(raw))
            return tuple(QuarantineRecord.model_validate(r) for r in data)
        except (ValueError, Exception) as exc:  # noqa: BLE001
            _log.warning(
                "Could not read %s (%s); starting with empty quarantine",
                self._quarantine_key,
                describe_failure(exc),
            )
            return ()

    def _load_terminal_skips(self) -> dict[str, TerminalSkipRecord]:
        import json

        raw = self._client.get(self._terminal_skips_key)
        if raw is None:
            return {}
        try:
            data = json.loads(_text(raw))
            if not isinstance(data, list) or len(data) > MAX_TERMINAL_SKIP_RECORDS:
                raise ValueError("terminal skip record limit exceeded")
            from datetime import UTC, datetime, timedelta

            expiry = datetime.now(UTC) - timedelta(days=30)
            records = (TerminalSkipRecord.model_validate(item) for item in data)
            return {record.gmail_id: record for record in records if record.first_seen >= expiry}
        except (ValueError, TypeError) as exc:
            raise ContractViolation("Could not load bounded Gmail terminal-skip state") from exc

    def _load(self) -> Demonstration:
        raw = self._client.get(self._key)
        if raw is None:
            return Demonstration()
        try:
            return Demonstration.model_validate_json(_text(raw))
        except ValueError as exc:
            # An unreadable value must not stop the session; the safe reading is
            # "no demonstration / no watermark", matching DemonstrationFile.
            _log.warning(
                "Could not read %s (%s); treating as no demonstration",
                self._key,
                describe_failure(exc),
            )
            return Demonstration()

    def save(self, demonstration: Demonstration) -> None:
        self._client.set(self._key, demonstration.model_dump_json())
        self.current = demonstration

    def start(self, at: datetime) -> Demonstration:
        started = Demonstration(started_at=at)
        self.save(started)
        _log.info("New demonstration started at %s", at.isoformat())
        return started

    def include(self, request_id: str) -> Demonstration:
        updated = self.current.including(request_id)
        if updated is not self.current:
            self.save(updated)
        return updated

    def record_quarantine(self, records: tuple) -> None:  # type: ignore[type-arg]
        """Persist quarantine records to a separate Redis key; does not touch the watermark."""
        import json

        from translog_quote.interface.web.demonstration import QuarantineRecord

        typed: tuple[QuarantineRecord, ...] = tuple(records)
        self._client.set(
            self._quarantine_key,
            json.dumps([r.model_dump(mode="json") for r in typed]),
        )
        self.quarantine_records = typed

    def record_terminal_skips(
        self,
        records: tuple[tuple[str, str, datetime | None, datetime], ...],
    ) -> None:
        """Persist a capped mailbox-local ledger before advancing its watermark."""
        import json

        if len(records) > MAX_TERMINAL_SKIP_RECORDS:
            raise ContractViolation("Terminal skip record limit exceeded; mailbox checkpoint held")
        typed = tuple(
            TerminalSkipRecord.model_validate(
                {
                    "gmail_id": gmail_id,
                    "reason": reason,
                    "internal_ts": internal_ts,
                    "first_seen": first_seen,
                }
            )
            for gmail_id, reason, internal_ts, first_seen in records
        )
        self._client.set(
            self._terminal_skips_key,
            json.dumps([record.model_dump(mode="json") for record in typed]),
            ex=TERMINAL_SKIP_TTL_SECONDS,
        )
        self.terminal_skips = {record.gmail_id: record for record in typed}

    def _load_held_replies(self) -> dict[str, HeldReplyRecord]:
        """One HGETALL at startup. A hash, one field per Gmail id, so two writers
        (an overlapping deploy) each change only their own records instead of one
        replacing the other's whole list."""
        from redis.exceptions import NoPermissionError

        try:
            raw = {
                **self._client.hgetall(self._held_replies_key),
                **self._client.hgetall(self._ambiguous_key),
            }
        except NoPermissionError:
            # This Redis user may not touch the new key (a per-key ACL granted before
            # the ledger existed). The mailbox must still start: it runs on the
            # previous pinning behaviour, and is reported as degraded.
            _log.warning(
                "No permission for %s; the held-reply ledger is off for this mailbox",
                self._held_replies_key,
            )
            self.held_ledger_usable = False
            return {}
        if len(raw) > MAX_HELD_REPLY_RECORDS:
            raise ContractViolation("Held reply record limit exceeded")
        try:
            records = (HeldReplyRecord.model_validate_json(_text(v)) for v in raw.values())
            return {record.gmail_id: record for record in records}
        except (TypeError, ValueError) as exc:
            # Unreadable is unknown, not empty: see the file store.
            raise ContractViolation(
                f"Could not load held reply records at {self._held_replies_key}"
            ) from exc

    def record_held_replies(self, records: tuple[HeldReplyRecord, ...]) -> None:
        """Make the ledger equal ``records`` before the checkpoint moves.

        Writes only the difference (``HSET`` changed fields, ``HDEL`` removed ones,
        one non-transactional round trip), so it is idempotent, costs nothing when
        nothing changed, and a retry after a crash repeats the same commands. No
        expiry: dropping a record would lose customer mail."""
        if len(records) > MAX_HELD_REPLY_RECORDS:
            raise ContractViolation("Held reply record limit exceeded; mailbox checkpoint held")
        wanted = {record.gmail_id: record for record in records}
        changed = {gid: r for gid, r in wanted.items() if self.held_replies.get(gid) != r}
        removed = [gid for gid in self.held_replies if gid not in wanted]
        if (changed or removed) and not self.held_ledger_usable:
            raise ContractViolation("Held-reply ledger is not permitted for this mailbox")
        if changed or removed:
            from redis.exceptions import NoPermissionError

            try:
                self._write_held_replies(changed, removed)
            except NoPermissionError as exc:
                self.held_ledger_usable = False
                raise ContractViolation("Held-reply ledger write is not permitted") from exc
        self.held_replies = wanted

    def _key_for(self, reason: str) -> str:
        return self._ambiguous_key if reason == AMBIGUOUS_CORRELATION else self._held_replies_key

    def _other_key_for(self, reason: str) -> str:
        return self._held_replies_key if reason == AMBIGUOUS_CORRELATION else self._ambiguous_key

    def _write_held_replies(self, changed: dict[str, HeldReplyRecord], removed: list[str]) -> None:
        pipe = self._client.pipeline(transaction=False)
        for gid, record in changed.items():
            pipe.hset(self._key_for(record.reason), gid, record.model_dump_json())
            # A message can move between the two hashes (held behind a draft, later
            # found ambiguous); never leave a stale copy in the other one.
            pipe.hdel(self._other_key_for(record.reason), gid)
        for gid in removed:
            # Which hash held it is unknown here; deleting a missing field is a no-op.
            pipe.hdel(self._held_replies_key, gid)
            pipe.hdel(self._ambiguous_key, gid)
        pipe.execute()

    def record_watermark(self, at: datetime) -> Demonstration:
        """Persist the mail cutoff after a successful poll, so a restart resumes
        from here rather than from wall-clock ``now``."""
        self.save(self.current.with_watermark(at))
        return self.current


class RedisAuditLog:
    """Collects audit events in memory and appends them to a Redis list.

    Both, like ``JsonFileAuditLog``: the in-memory list is what the snapshot
    renders from, and the Redis list is what makes it survive the process. A
    write that fails is logged and does **not** raise — losing a line of the
    display trail must never abort a workflow step that has already happened.
    """

    def __init__(self, client: Any, *, account_id: str | None = None) -> None:
        self._client = client
        account = account_id or "default"
        self._key = f"{STORE_NAMESPACE}:{account}:audit"
        self.events: list[AuditEvent] = list(self._load())

    @property
    def path(self) -> str:
        return self._key

    def _load(self) -> list[AuditEvent]:
        events: list[AuditEvent] = []
        for number, entry in enumerate(self._client.lrange(self._key, 0, -1) or [], start=1):
            try:
                events.append(AuditEvent.model_validate_json(_text(entry)))
            except ValueError:
                # An entry from an older shape, skipped rather than fatal — a
                # session must not refuse to start over one unreadable line.
                _log.warning("Skipping unreadable audit entry %d in %s", number, self._key)
        return events

    def record(self, event: AuditEvent) -> None:
        self.events.append(event)
        try:
            self._client.rpush(self._key, event.model_dump_json())
        except Exception as exc:  # noqa: BLE001 - a lost display line must not abort a step
            _log.warning("Could not append audit event to %s (%s)", self._key, exc)

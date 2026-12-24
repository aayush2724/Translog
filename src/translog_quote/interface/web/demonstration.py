"""Which real messages belong to the demonstration being given right now.

A mailbox used for testing accumulates history, and during a presentation that
history competes with the one enquiry the room is meant to be following. The
answer here is neither to delete it nor to name it: a demonstration is simply
**everything that arrived after the presenter pressed Start**.

That definition earns its place three times over:

- Nothing is hardcoded. No subject, sender or shipment is named anywhere, so
  the scope holds for whatever enquiry is sent on the day.
- Nothing is hidden. Earlier mail is still in the mailbox, still reported, and
  still counted on screen — it is simply not the thing in focus.
- An old reply cannot attach itself to a new demonstration, because it predates
  the cutoff. That is structural rather than a rule someone has to remember.

Membership is recorded as well as inferred. The cutoff decides what to *ingest*;
the recorded request ids decide what is *in focus*, so a restarted server knows
exactly which requests belong to the demonstration rather than re-deriving it
from timestamps it may no longer hold.

Starting a demonstration writes one small file. It deletes nothing — not a
Gmail message, not a persisted request, not an audit entry.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict

from translog_quote.errors import ContractViolation
from translog_quote.observability import describe_failure, get_logger

if TYPE_CHECKING:
    from pathlib import Path

    from translog_quote.config import Settings
    from translog_quote.interface.web.redis_state import RedisDemonstrationStore

_log = get_logger("interface.web.demonstration")

DEMONSTRATION_FILE = "demonstration.json"
QUARANTINE_FILE = "quarantine_records.json"
TERMINAL_SKIPS_FILE = "terminal_skips.json"
HELD_REPLIES_FILE = "held_replies.json"
#: Far above any plausible backlog (the largest seen is ~230 unsent drafts). Over
#: it, persisting refuses and the mailbox checkpoint holds, so mail is never
#: dropped to stay under a cap.
MAX_HELD_REPLY_RECORDS = 5_000
MAX_TERMINAL_SKIP_RECORDS = 12_000
TERMINAL_SKIP_TTL_SECONDS = 45 * 24 * 60 * 60


def build_demonstration(
    settings: Settings, *, account_id: str | None = None
) -> DemonstrationFile | RedisDemonstrationStore:
    """The demonstration/watermark store for a live run, optionally per account.

    ``redis`` backend (production): the watermark lives in a Redis key, so it
    survives a restart with no disk. ``filesystem`` (default — local/demo/tests):
    rooted like the store and the audit log, ``demo.state_dir`` when
    ``account_id`` is omitted (today's single-account layout), the account's own
    directory when given, so each account's watermark is isolated. Kept beside
    the class rather than in the composition root, which may not import
    ``interface``.
    """
    from translog_quote import bootstrap

    if settings.demo.durable_backend == "redis":
        from translog_quote.interface.web.redis_state import RedisDemonstrationStore

        return RedisDemonstrationStore(
            bootstrap.build_redis_client(settings), account_id=account_id
        )

    directory = (
        settings.demo.state_dir
        if account_id is None
        else bootstrap.account_state_dir(settings, account_id)
    )
    return DemonstrationFile(directory)


class QuarantineRecord(BaseModel):
    """A Gmail message that could not be parsed, persisted for durable recovery.

    Once recorded here the message is skipped pre-get on every restart without
    re-spending the quota budget; the operator can inspect ``gmail_id`` directly
    in Gmail to decide whether manual intervention is needed.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    gmail_id: str
    """The Gmail-assigned id, e.g. ``18c3a2f9b7d1e4f0``."""

    internal_ts: datetime
    """The ``internalDate`` of the message (epoch-ms / 1000), used for
    ordering and operator reference.  Stored as UTC datetime."""

    first_seen: datetime
    """When this session first failed to parse the message."""

    retry_count: int = 0
    """How many parse attempts were made in the same session before persisting.
    Informational; not used to gate skipping."""


class TerminalSkipRecord(BaseModel):
    """A bounded, expiring mailbox-local classification of a terminal Gmail skip."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    gmail_id: str
    reason: Literal["internal", "outbound", "sent_by_us"]
    internal_ts: datetime | None = None
    first_seen: datetime


class HeldReplyRecord(BaseModel):
    """A client message Gmail has delivered that cannot be applied *yet*.

    It is a reply that arrived behind an unsent clarification draft (or whose
    request is otherwise waiting on a person). The message is real mail that must
    never be lost, but waiting for a human must not also freeze discovery: once
    this record is durable the mailbox checkpoint may pass the message, and the
    reply is fetched again **by Gmail id** when its request stops waiting.

    No expiry on purpose. Unlike a terminal skip, dropping one of these silently
    would lose customer mail.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    gmail_id: str
    message_id: str
    internal_ts: datetime | None = None
    request_id: str | None = None
    """The request this reply waits behind, when the pre-check could name it."""
    first_seen: datetime
    misses: int = 0
    """Consecutive by-id reads Gmail answered with "not found". A 404 can be
    transient, so the reply is kept and retried."""
    unresolved: bool = False
    """Set after repeated misses. The record is never dropped: it stays in the
    ledger as customer correspondence a person must look at, retried slowly."""
    next_attempt_at: datetime | None = None
    reason: str = "awaiting_request"
    """Why the message is held: ``awaiting_request`` (behind a draft) or
    ``ambiguous_correlation`` (its headers place it in several requests)."""
    candidates: tuple[str, ...] = ()
    """For an ambiguous message: the requests it may belong to, for a person."""
    resolution: str | None = None
    """None while open; ``attached:<request_id>``, ``new_enquiry`` or ``dismissed``
    once a named person decided. The record is kept either way."""
    resolved_by: str | None = None
    resolved_at: datetime | None = None
    resolution_note: str = ""
    escalated: bool = False
    """A person said the decision was wrong. An attachment cannot be silently
    undone (the reply went through the normal pipeline), so it is flagged for the
    request's reviewer instead of being hidden."""
    escalation_note: str = ""


AMBIGUOUS_CORRELATION = "ambiguous_correlation"


class Demonstration(BaseModel):
    """The demonstration in progress, if there is one."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    started_at: datetime | None = None
    """When the presenter pressed Start. Messages older than this are history.

    ``None`` means no demonstration has been started, and nothing is filtered —
    which is exactly how the interface behaved before this existed.
    """

    request_ids: tuple[str, ...] = ()
    """Requests first seen during this demonstration, in the order they arrived."""

    last_poll_watermark: datetime | None = None
    """The received-at of the newest message a successful poll has fully settled,
    never advanced past a message whose work is not yet durably committed.

    In operations mode this — not wall-clock ``now`` — is the mail cutoff, so a
    restart resumes reading from where the last poll left off and mail that
    arrived during a deploy is processed. ``None`` until the first successful
    poll writes one (seeded from ``operations_since`` on a fresh disk)."""

    @property
    def is_active(self) -> bool:
        return self.started_at is not None

    def covers(self, received_at: datetime) -> bool:
        """Whether a message that arrived then belongs to this demonstration.

        Inclusive of the start instant. The presenter presses Start and *then*
        sends the enquiry, so the boundary case that matters is a message
        arriving in the same second, not one arriving before.
        """
        return self.started_at is None or received_at >= self.started_at

    def focuses(self, request_id: str) -> bool:
        """Whether this request is one the demonstration is following."""
        return not self.is_active or request_id in self.request_ids

    def including(self, request_id: str) -> Demonstration:
        """This demonstration, now also following that request."""
        if not self.is_active or request_id in self.request_ids:
            return self
        return self.model_copy(update={"request_ids": (*self.request_ids, request_id)})

    def with_watermark(self, at: datetime) -> Demonstration:
        """This demonstration, with the mail cutoff advanced to ``at``."""
        return self.model_copy(update={"last_poll_watermark": at})


class DemonstrationFile:
    """Where the demonstration is remembered between runs.

    One small JSON file beside the durable store. It is deliberately not part
    of `StorePort`: which messages a *presenter* is currently showing is a
    property of the presentation, not of the workflow, and the workflow is
    entirely unaware that any of this exists.
    """

    def __init__(self, directory: Path) -> None:
        self._path = directory / DEMONSTRATION_FILE
        self._quarantine_path = directory / QUARANTINE_FILE
        self._terminal_skips_path = directory / TERMINAL_SKIPS_FILE
        self._held_replies_path = directory / HELD_REPLIES_FILE
        self.current = self._load()
        self.quarantine_records: tuple[QuarantineRecord, ...] = self._load_quarantine()
        self.terminal_skips = self._load_terminal_skips()
        self.held_replies = self._load_held_replies()

    @property
    def path(self) -> Path:
        return self._path

    def _load_quarantine(self) -> tuple[QuarantineRecord, ...]:
        if not self._quarantine_path.exists():
            return ()
        try:
            import json

            raw = json.loads(self._quarantine_path.read_text(encoding="utf-8"))
            return tuple(QuarantineRecord.model_validate(r) for r in raw)
        except (OSError, ValueError) as exc:
            _log.warning(
                "Could not read %s (%s); starting with empty quarantine",
                self._quarantine_path,
                describe_failure(exc),
            )
            return ()

    def _load_terminal_skips(self) -> dict[str, TerminalSkipRecord]:
        if not self._terminal_skips_path.exists():
            return {}
        try:
            import json

            raw = json.loads(self._terminal_skips_path.read_text(encoding="utf-8"))
            if not isinstance(raw, list) or len(raw) > MAX_TERMINAL_SKIP_RECORDS:
                raise ValueError("terminal skip record limit exceeded")
            expiry = datetime.now(UTC) - timedelta(days=30)
            records = (TerminalSkipRecord.model_validate(item) for item in raw)
            return {record.gmail_id: record for record in records if record.first_seen >= expiry}
        except (OSError, TypeError, ValueError) as exc:
            raise ContractViolation(
                f"Could not load terminal skip records at {self._terminal_skips_path}"
            ) from exc

    def record_terminal_skips(
        self,
        records: tuple[tuple[str, str, datetime | None, datetime], ...],
    ) -> None:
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
        try:
            self._terminal_skips_path.parent.mkdir(parents=True, exist_ok=True)
            self._terminal_skips_path.write_text(
                json.dumps([record.model_dump(mode="json") for record in typed]),
                encoding="utf-8",
            )
        except OSError as exc:
            raise ContractViolation("Could not persist terminal Gmail skip records") from exc
        self.terminal_skips = {record.gmail_id: record for record in typed}

    def _load_held_replies(self) -> dict[str, HeldReplyRecord]:
        if not self._held_replies_path.exists():
            return {}
        try:
            import json

            raw = json.loads(self._held_replies_path.read_text(encoding="utf-8"))
            if not isinstance(raw, list) or len(raw) > MAX_HELD_REPLY_RECORDS:
                raise ValueError("held reply record limit exceeded")
            records = (HeldReplyRecord.model_validate(item) for item in raw)
            return {record.gmail_id: record for record in records}
        except (OSError, TypeError, ValueError) as exc:
            # Unreadable means unknown, not empty: treating it as empty would let
            # the checkpoint pass mail that only this ledger accounts for.
            raise ContractViolation(
                f"Could not load held reply records at {self._held_replies_path}"
            ) from exc

    def record_held_replies(self, records: tuple[HeldReplyRecord, ...]) -> None:
        """Persist the full ledger of held replies before the checkpoint moves."""
        import json

        if len(records) > MAX_HELD_REPLY_RECORDS:
            raise ContractViolation("Held reply record limit exceeded; mailbox checkpoint held")
        try:
            self._held_replies_path.parent.mkdir(parents=True, exist_ok=True)
            self._held_replies_path.write_text(
                json.dumps([record.model_dump(mode="json") for record in records]),
                encoding="utf-8",
            )
        except OSError as exc:
            raise ContractViolation("Could not persist held reply records") from exc
        self.held_replies = {record.gmail_id: record for record in records}

    def _load(self) -> Demonstration:
        if not self._path.exists():
            return Demonstration()
        try:
            return Demonstration.model_validate_json(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            # An unreadable file must not stop a demonstration starting. The
            # safe reading is "no demonstration is in progress", which shows
            # everything rather than hiding something.
            _log.warning(
                "Could not read %s (%s); treating as no demonstration",
                self._path,
                describe_failure(exc),
            )
            return Demonstration()

    def save(self, demonstration: Demonstration) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(demonstration.model_dump_json(indent=2), encoding="utf-8")
        except OSError as exc:  # pragma: no cover - filesystem failure
            raise ContractViolation(f"Could not record the demonstration at {self._path}") from exc
        self.current = demonstration

    def start(self, at: datetime) -> Demonstration:
        """Begin a new demonstration. Deletes nothing.

        Earlier requests stay in the store and stay on screen; they simply stop
        being what the interface leads with.
        """
        started = Demonstration(started_at=at)
        self.save(started)
        _log.info("New demonstration started at %s", at.isoformat())
        return started

    def include(self, request_id: str) -> Demonstration:
        updated = self.current.including(request_id)
        if updated is not self.current:
            self.save(updated)
        return updated

    def record_quarantine(self, records: tuple[QuarantineRecord, ...]) -> None:
        """Persist quarantine records to a separate file; does not touch the watermark."""
        import json

        self._quarantine_path.parent.mkdir(parents=True, exist_ok=True)
        self._quarantine_path.write_text(
            json.dumps([r.model_dump(mode="json") for r in records], indent=2),
            encoding="utf-8",
        )
        self.quarantine_records = records

    def record_watermark(self, at: datetime) -> Demonstration:
        """Persist the mail cutoff after a successful poll. Written through so a
        restart resumes from here rather than from wall-clock ``now``."""
        updated = self.current.with_watermark(at)
        self.save(updated)
        return updated

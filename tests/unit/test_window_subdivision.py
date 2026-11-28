"""Window subdivision (Fix B-extended) and quarantine persistence tests.

Verifies that epoch-second ``after:``/``before:`` subdivision drains backlogs
exceeding ``_LIST_ID_CAP`` without losing messages, and that quarantine records
survive process restarts via the durable store.

All tests use scripted transports; no network calls are made.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from tests.unit.test_gmail_email_source import MAILBOX, b64, headers
from tests.unit.test_operations_restart import _base_settings, _operations
from tests.unit.test_operations_starvation import AlwaysExtractor

from translog_quote.adapters.clock import FixedClock
from translog_quote.adapters.email import CollectingEmailSink, GmailEmailSource
from translog_quote.adapters.email.gmail import _LIST_ID_CAP, _LIST_PAGE_SIZE
from translog_quote.adapters.store import InMemoryStore
from translog_quote.domain.extraction import ExtractedValue, ExtractionResult
from translog_quote.interface.web.live_session import LiveSession

SINCE = datetime(2026, 11, 20, tzinfo=UTC)
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
INCOMPLETE = ExtractionResult(origin=ExtractedValue[str].stated("Ahmedabad"))

_AFTER_RE = re.compile(r"after:(\d+)")
_BEFORE_RE = re.compile(r"before:(\d+)")


def _msg_body(gmail_id: str, epoch_ms: int, mid: str) -> dict[str, Any]:
    """A minimal valid INBOX message with an explicit internalDate."""
    return {
        "id": gmail_id,
        "internalDate": str(epoch_ms),
        "threadId": gmail_id,
        "labelIds": ["INBOX"],
        "payload": {
            "mimeType": "text/plain",
            "headers": headers(**{"Message-ID": mid, "Date": "Mon, 20 Nov 2026 10:00:00 +0000"}),
            "body": {"data": b64("500 kg cargo BOM to JFK")},
        },
    }


class EpochFilteringTransport:
    """A Gmail transport that honours ``after:`` and ``before:`` epoch filters.

    Internally holds a list of ``(epoch_ms, gmail_id)`` tuples sorted
    oldest-first.  When a ``messages.list`` call comes in, the transport
    parses the ``q`` parameter, filters by the epoch range, and pages the
    result newest-first (as the real Gmail API does).  ``messages.get``
    returns pre-built bodies.
    """

    def __init__(
        self,
        messages: list[tuple[int, str]],  # (epoch_ms, gmail_id), any order
        bodies: dict[str, dict[str, Any]],
    ) -> None:
        self._messages = sorted(messages, key=lambda x: x[0])  # oldest-first
        self._bodies = bodies
        self.calls: list[tuple[str, dict[str, str] | None]] = []

    def get_json(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        self.calls.append((path, params))
        if path == "profile":
            return {"emailAddress": MAILBOX}
        if path == "messages":
            q = (params or {}).get("q", "")
            after_m = _AFTER_RE.search(q)
            before_m = _BEFORE_RE.search(q)
            after_epoch_ms = int(after_m.group(1)) * 1000 if after_m else 0
            before_epoch_ms = int(before_m.group(1)) * 1000 if before_m else 10**18

            matching = [
                gid
                for epoch_ms, gid in self._messages
                if after_epoch_ms <= epoch_ms < before_epoch_ms
            ]
            # Gmail pages newest-first.
            matching_newest_first = list(reversed(matching))

            page_token = (params or {}).get("pageToken")
            start = int(page_token) if page_token else 0
            page = matching_newest_first[start : start + _LIST_PAGE_SIZE]
            end = start + len(page)

            response: dict[str, Any] = {}
            if page:
                response["messages"] = [{"id": gid} for gid in page]
            if end < len(matching_newest_first):
                response["nextPageToken"] = str(end)
            return response
        return self._bodies[path]


def _make_transport(
    n_messages: int,
    base_epoch: int,
    *,
    epoch_step: int = 60,
) -> tuple[EpochFilteringTransport, list[str]]:
    """Return a transport with n_messages spread oldest-first by epoch_step seconds."""
    messages = []
    bodies = {}
    ids = []
    for i in range(n_messages):
        gmail_id = f"m{i:05d}"
        epoch_ms = (base_epoch + i * epoch_step) * 1000
        mid = f"<msg{i}@test>"
        messages.append((epoch_ms, gmail_id))
        bodies[f"messages/{gmail_id}"] = _msg_body(gmail_id, epoch_ms, mid)
        ids.append(gmail_id)
    return EpochFilteringTransport(messages, bodies), ids


# ---------------------------------------------------------------------------
# Subdivision: messages collected without truncation
# ---------------------------------------------------------------------------


def test_subdivision_collects_3000_messages() -> None:
    """With 3 000 messages (1.5× LIST_ID_CAP), subdivision transparently
    collects all ids and ``last_list_truncated`` stays False."""
    base_epoch = int(SINCE.timestamp())
    transport, _ = _make_transport(3000, base_epoch)
    source = GmailEmailSource(
        transport,  # type: ignore[arg-type]
        mailbox_address=MAILBOX,
        max_results=3000,
        overlap_seconds=0.0,
        get_budget=3000,
    )

    emails = source.fetch_new(since=SINCE)

    assert len(emails) == 3000, "all 3 000 messages must be collected"
    assert source.last_list_truncated is False, "subdivision succeeded; flag must be False"


def test_subdivision_collects_10000_messages() -> None:
    """With 10 000 messages (5× cap), subdivision still collects all and the
    result is returned oldest-first."""
    base_epoch = int(SINCE.timestamp())
    transport, _ = _make_transport(10_000, base_epoch)
    source = GmailEmailSource(
        transport,  # type: ignore[arg-type]
        mailbox_address=MAILBOX,
        max_results=10_000,
        overlap_seconds=0.0,
        get_budget=10_000,
    )

    emails = source.fetch_new(since=SINCE)

    assert len(emails) == 10_000
    assert source.last_list_truncated is False
    received_times = [e.received_at for e in emails]
    assert received_times == sorted(received_times), "emails must be oldest-first"


def test_subdivision_no_duplicate_messages() -> None:
    """The overlap at sub-window boundaries must not cause duplicate enquiries."""
    base_epoch = int(SINCE.timestamp())
    transport, _ = _make_transport(3000, base_epoch)
    source = GmailEmailSource(
        transport,  # type: ignore[arg-type]
        mailbox_address=MAILBOX,
        max_results=3000,
        overlap_seconds=0.0,
        get_budget=3000,
    )

    emails = source.fetch_new(since=SINCE)

    message_ids = [e.message_id for e in emails]
    assert len(message_ids) == len(set(message_ids)), "no duplicate message ids after subdivision"


def test_subdivision_does_not_lose_messages_on_boundaries() -> None:
    """Messages whose internalDate falls exactly on a sub-window split epoch are
    not lost (the 1-second overlap at the split ensures they appear in one half)."""
    base_epoch = int(SINCE.timestamp())
    n = _LIST_ID_CAP + 1
    # Half at base_epoch, half at base_epoch + 1 — the split lands between them.
    messages_data: list[tuple[int, str]] = []
    bodies: dict[str, Any] = {}
    for i in range(n // 2):
        gid = f"a{i:04d}"
        messages_data.append((base_epoch * 1000, gid))
        bodies[f"messages/{gid}"] = _msg_body(gid, base_epoch * 1000, f"<a{i}@test>")
    for i in range(n - n // 2):
        gid = f"b{i:04d}"
        messages_data.append(((base_epoch + 1) * 1000, gid))
        bodies[f"messages/{gid}"] = _msg_body(gid, (base_epoch + 1) * 1000, f"<b{i}@test>")

    transport = EpochFilteringTransport(messages_data, bodies)
    source = GmailEmailSource(
        transport,  # type: ignore[arg-type]
        mailbox_address=MAILBOX,
        max_results=n,
        overlap_seconds=0.0,
        get_budget=n,
    )

    emails = source.fetch_new(since=SINCE)

    assert len(emails) == n, f"expected {n} emails, got {len(emails)}"


def test_get_budget_spans_all_sub_windows() -> None:
    """The get budget is shared across the full subdivision; it does not reset
    between sub-windows.  With budget=50 and 3 000 messages, only 50 gets happen."""
    base_epoch = int(SINCE.timestamp())
    transport, _ = _make_transport(3000, base_epoch)
    source = GmailEmailSource(
        transport,  # type: ignore[arg-type]
        mailbox_address=MAILBOX,
        max_results=3000,
        overlap_seconds=0.0,
        get_budget=50,
    )

    emails = source.fetch_new(since=SINCE)

    get_calls = [path for path, _ in transport.calls if path.startswith("messages/m")]
    assert len(get_calls) <= 50, "get budget must span all sub-windows"
    assert source.last_budget_exhausted is True
    assert len(emails) == 50


def test_watermark_advances_to_budget_frontier_after_subdivision() -> None:
    """When subdivision succeeds but the get budget is exhausted, the watermark
    advances to ``last_examined_ceiling`` (the budget frontier) rather than
    staying at the window start."""
    base_epoch = int(SINCE.timestamp())
    transport, _ = _make_transport(3000, base_epoch)
    source = GmailEmailSource(
        transport,  # type: ignore[arg-type]
        mailbox_address=MAILBOX,
        max_results=3000,
        overlap_seconds=0.0,
        get_budget=50,
    )

    source.fetch_new(since=SINCE)

    assert source.last_examined_ceiling is not None
    assert source.last_examined_ceiling > SINCE, (
        "examined ceiling must be ahead of SINCE after partial drain"
    )
    assert source.last_list_truncated is False, (
        "subdivision succeeded; truncation flag must not be set"
    )


# ---------------------------------------------------------------------------
# Quarantine persistence across restarts
# ---------------------------------------------------------------------------


def test_quarantine_records_survive_session_restart(tmp_path: Any) -> None:
    """Durable quarantine records written in session 1 are readable in session 2."""
    settings = _operations(_base_settings(tmp_path), since=SINCE)
    from translog_quote.interface.web.demonstration import QuarantineRecord

    # Session 1: write a quarantine record.
    s1 = LiveSession(
        settings,  # type: ignore[arg-type]
        sink=CollectingEmailSink(),
        extractor=AlwaysExtractor(INCOMPLETE),
        durable=InMemoryStore(),
        clock=FixedClock(NOW),
    )
    s1._demonstration.record_watermark(SINCE)
    record = QuarantineRecord(gmail_id="bad_msg_1", internal_ts=SINCE, first_seen=NOW)
    s1._demonstration.record_quarantine((record,))

    # Session 2: same state directory, different object.
    s2 = LiveSession(
        settings,  # type: ignore[arg-type]
        sink=CollectingEmailSink(),
        extractor=AlwaysExtractor(INCOMPLETE),
        durable=InMemoryStore(),
        clock=FixedClock(NOW),
    )

    quarantine_ids = frozenset(r.gmail_id for r in s2._demonstration.current.quarantine_records)
    assert "bad_msg_1" in quarantine_ids, "quarantine record must survive restart"


def test_one_mailbox_quarantine_isolated_from_another(tmp_path: Any) -> None:
    """Quarantine records for account A must not affect account B."""
    from pathlib import Path

    from translog_quote.interface.web.demonstration import (
        DemonstrationFile,
        QuarantineRecord,
    )

    dir_a = Path(tmp_path) / "a"
    dir_b = Path(tmp_path) / "b"
    dir_a.mkdir()
    dir_b.mkdir()

    store_a = DemonstrationFile(dir_a)
    store_b = DemonstrationFile(dir_b)

    record_a = QuarantineRecord(gmail_id="only_in_a", internal_ts=SINCE, first_seen=NOW)
    store_a.record_quarantine((record_a,))

    ids_b = frozenset(r.gmail_id for r in store_b.current.quarantine_records)
    assert "only_in_a" not in ids_b, "account A quarantine must not bleed into account B"


def test_watermark_still_advances_with_active_quarantines(tmp_path: Any) -> None:
    """The watermark is never held behind quarantined messages; it advances to
    the newest settled in-scope email regardless."""
    from translog_quote.domain.email.model import RawEmail
    from translog_quote.interface.web.demonstration import QuarantineRecord

    quarantine_epoch = SINCE + timedelta(hours=1)
    fresh_epoch = SINCE + timedelta(hours=3)

    settings = _operations(_base_settings(tmp_path), since=SINCE)
    session = LiveSession(
        settings,  # type: ignore[arg-type]
        sink=CollectingEmailSink(),
        extractor=AlwaysExtractor(INCOMPLETE),
        durable=InMemoryStore(),
        clock=FixedClock(NOW),
    )
    session._demonstration.record_watermark(SINCE)

    record = QuarantineRecord(gmail_id="bad1", internal_ts=quarantine_epoch, first_seen=NOW)
    session._demonstration.record_quarantine((record,))

    class _Stub:
        last_examined_ceiling = fresh_epoch
        last_list_truncated = False
        _unparseable_timestamps: dict[str, datetime] = {}

    session._source = _Stub()  # type: ignore[assignment]

    settled_email = RawEmail(
        message_id="<fresh@x>",
        from_address="client@x.com",
        subject="Cargo",
        body_text="1000kg DEL to ORD",
        received_at=fresh_epoch,
    )

    session._advance_watermark([settled_email])

    assert session.demonstration.last_poll_watermark == fresh_epoch, (
        "watermark must advance to fresh_epoch, not be held at quarantine_epoch"
    )

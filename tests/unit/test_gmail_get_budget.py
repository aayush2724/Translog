"""Gmail per-poll get-budget (Fix A), list-stage self-exclusion (Fix B), and
examined-floor checkpoint advancement (Fix C).

Production root cause: slots F and G hit Gmail's "Total Query Cost — Units per
minute per user" 403 on every poll because the per-poll get count was unbounded.
One cycle logged 214 internal-approval gets. The 403 fires BEFORE
``_advance_watermark``, so the watermark cannot advance → the ``after:`` window
widens daily → more gets → permanent freeze spiral.

Fix A: ``get_budget`` caps every ``messages.get`` attempt per poll (including
mail skipped after download). Exhaustion is a normal bounded outcome, not an
error.

Fix B: two list-stage exclusions: ``-from:{mailbox}`` (self-addressed mail) and
``-subject:"[TRANSLOG INTERNAL]"`` (approver reply mail, which is FROM the
approver address not the mailbox, caught by subject substring match).

Fix C: ``last_examined_ceiling`` tracks the newest timestamp examined this poll
so ``_advance_watermark`` can advance past a poll where every message was
skippable — breaking the stall where the entire budget is spent on irrelevant
mail and the watermark never moves.

All tests use scripted transports; no network calls are made.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from tests.unit.test_gmail_email_source import MAILBOX, PagingTransport, dated
from tests.unit.test_operations_restart import _base_settings, _operations
from tests.unit.test_operations_starvation import AlwaysExtractor

from translog_quote.adapters.clock import FixedClock
from translog_quote.adapters.email import CollectingEmailSink, GmailEmailSource
from translog_quote.adapters.store import InMemoryStore
from translog_quote.domain.email import RawEmail
from translog_quote.domain.extraction import ExtractedValue, ExtractionResult
from translog_quote.interface.web.live_session import LiveSession

INCOMPLETE = ExtractionResult(origin=ExtractedValue[str].stated("Ahmedabad"))

SINCE = datetime(2026, 11, 20, tzinfo=UTC)
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _source(
    transport: PagingTransport,
    *,
    get_budget: int | None = None,
    max_results: int = 50,
    is_internal: Any = None,
    seen: Any = None,
) -> GmailEmailSource:
    return GmailEmailSource(
        transport,
        mailbox_address=MAILBOX,
        max_results=max_results,
        overlap_seconds=0.0,
        is_internal=is_internal,
        seen=seen,
        get_budget=get_budget,
    )


def _gets(transport: PagingTransport) -> list[str]:
    """Gmail ids actually downloaded (messages/id paths)."""
    return [path.removeprefix("messages/") for path, _ in transport.calls if "/" in path]


def _list_params(transport: PagingTransport) -> list[dict[str, str]]:
    return [(p or {}) for path, p in transport.calls if path == "messages"]


# ---------------------------------------------------------------------------
# Fix A: get-budget
# ---------------------------------------------------------------------------


def test_get_budget_caps_total_messages_get_attempts() -> None:
    """With budget=2, only 2 messages.get are attempted regardless of list size."""
    bodies = {
        f"messages/m{i}": dated(f"m{i}", f"Fri, {20 + i} Nov 2026 10:00:00 +0000", f"<m{i}@x>")
        for i in range(1, 6)
    }
    transport = PagingTransport([(["m5", "m4", "m3", "m2", "m1"], None)], bodies)
    source = _source(transport, get_budget=2, max_results=50)

    source.fetch_new(since=SINCE)

    assert len(_gets(transport)) == 2, "budget of 2 → exactly 2 gets"


def test_skip_before_get_does_not_consume_budget() -> None:
    """Messages skipped via the in-session quarantine never reach a messages.get."""
    bodies = {
        "messages/m1": dated("m1", "Fri, 21 Nov 2026 10:00:00 +0000", "<m1@x>"),
        "messages/m2": dated("m2", "Fri, 22 Nov 2026 10:00:00 +0000", "<m2@x>"),
    }
    transport = PagingTransport([(["m2", "m1"], None)], bodies)
    source = _source(transport, get_budget=1, max_results=50)
    # Quarantine m1 (simulating a previous unparseable): skip-before-get.
    source._unparseable.add("m1")

    source.fetch_new(since=SINCE)

    # Only m2 caused a get (m1 was skipped before get); budget of 1 suffices.
    assert _gets(transport) == ["m2"]


def test_memoised_seen_skip_does_not_consume_budget() -> None:
    """A memoised already-handled message is skipped without a get."""
    bodies = {
        "messages/m1": dated("m1", "Fri, 21 Nov 2026 10:00:00 +0000", "<m1@x>"),
        "messages/m2": dated("m2", "Fri, 22 Nov 2026 10:00:00 +0000", "<m2@x>"),
    }
    transport = PagingTransport([(["m2", "m1"], None)], bodies)

    seen_ids: set[str] = set()

    def seen(mid: str) -> bool:
        return mid in seen_ids

    source = _source(transport, get_budget=1, max_results=50, seen=seen)
    # Seed the memo: m1's Message-ID is already known and seen.
    source._message_id_by_gmail_id["m1"] = "<m1@x>"
    seen_ids.add("<m1@x>")

    source.fetch_new(since=SINCE)

    # Only m2 caused a get (m1 was skipped by the memo+seen check).
    assert _gets(transport) == ["m2"]


def test_skipped_after_get_consumes_budget() -> None:
    """Internal mail downloaded then discarded still counts against the budget."""
    bodies = {
        "messages/int1": dated("int1", "Fri, 21 Nov 2026 10:00:00 +0000", "<int1@x>"),
        "messages/int2": dated("int2", "Fri, 22 Nov 2026 10:00:00 +0000", "<int2@x>"),
        "messages/m1": dated("m1", "Fri, 23 Nov 2026 10:00:00 +0000", "<m1@x>"),
    }
    transport = PagingTransport([(["m1", "int2", "int1"], None)], bodies)

    def is_internal(email: RawEmail) -> bool:
        return "int" in email.message_id

    source = _source(transport, get_budget=2, max_results=50, is_internal=is_internal)
    emails = source.fetch_new(since=SINCE)

    # int1 and int2 each consumed one budget slot; m1 is beyond the budget.
    assert _gets(transport) == ["int1", "int2"]
    assert emails == ()
    assert source.last_budget_exhausted is True


def test_not_found_consumes_budget() -> None:
    """A 404-deleted message still uses one budget slot."""
    from translog_quote.adapters.email.gmail import _NotFound

    class _NF:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def get_json(self, path: str, params: Any = None) -> dict[str, Any]:
            self.calls.append(path)
            if path == "profile":
                return {"emailAddress": MAILBOX}
            if path == "messages":
                # Gmail returns newest-first: "here" (newer) first, "gone" (older) second.
                # _fetch_since reverses to oldest-first, so "gone" is drained first.
                return {"messages": [{"id": "here"}, {"id": "gone"}]}
            if path == "messages/gone":
                raise _NotFound("vanished")
            return dated("here", "Fri, 22 Nov 2026 10:00:00 +0000", "<here@x>")

    transport = _NF()
    source = GmailEmailSource(
        transport,  # type: ignore[arg-type]
        mailbox_address=MAILBOX,
        max_results=50,
        get_budget=1,
    )
    source.fetch_new(since=SINCE)

    get_calls = [p for p in transport.calls if "/" in p]
    # "gone" is the oldest (listed last by Gmail, first after reversal); it consumes
    # the 1 budget slot and raises _NotFound. "here" is never reached.
    assert get_calls == ["messages/gone"], "gone used the 1 budget slot"
    assert source.last_budget_exhausted is True


# ---------------------------------------------------------------------------
# Fix A: examined ceiling
# ---------------------------------------------------------------------------


def test_examined_ceiling_is_set_to_newest_downloaded_timestamp() -> None:
    """``last_examined_ceiling`` tracks the newest timestamp of any downloaded
    message, regardless of whether it ended up in the returned emails."""
    bodies = {
        "messages/m1": dated("m1", "Fri, 21 Nov 2026 09:00:00 +0000", "<m1@x>"),
        "messages/m2": dated("m2", "Fri, 22 Nov 2026 10:00:00 +0000", "<m2@x>"),
    }
    transport = PagingTransport([(["m2", "m1"], None)], bodies)

    def is_internal(email: RawEmail) -> bool:
        return email.message_id == "<m2@x>"  # newer message is internal (skipped after get)

    source = _source(transport, is_internal=is_internal)
    emails = source.fetch_new(since=SINCE)

    # Only m1 is returned, but m2 was downloaded (then skipped).
    assert [e.message_id for e in emails] == ["<m1@x>"]
    assert source.last_examined_ceiling is not None
    # Ceiling is m2's timestamp (the newer one), not m1's.
    assert source.last_examined_ceiling.date().isoformat() == "2026-11-22"


def test_examined_ceiling_reset_at_start_of_each_poll() -> None:
    """Stale state from a previous poll must not bleed into the next."""
    bodies = {"messages/m1": dated("m1", "Fri, 21 Nov 2026 10:00:00 +0000", "<m1@x>")}
    transport = PagingTransport([(["m1"], None)], bodies)
    source = _source(transport)
    source.fetch_new(since=SINCE)
    assert source.last_examined_ceiling is not None

    # Second poll: empty window.
    class _Empty:
        def get_json(self, path: str, params: Any = None) -> dict[str, Any]:
            if path == "profile":
                return {"emailAddress": MAILBOX}
            return {}  # no "messages" key → empty result

    source._transport = _Empty()  # type: ignore[assignment]
    source.fetch_new(since=SINCE)

    assert source.last_examined_ceiling is None, "ceiling reset for empty poll"


def test_budget_exhausted_flag_is_set_when_budget_spent_mid_drain() -> None:
    """``last_budget_exhausted`` is True when the drain stopped at the budget."""
    bodies = {
        f"messages/m{i}": dated(f"m{i}", f"Fri, {20 + i} Nov 2026 10:00:00 +0000", f"<m{i}@x>")
        for i in range(1, 6)
    }
    transport = PagingTransport([(["m5", "m4", "m3", "m2", "m1"], None)], bodies)
    source = _source(transport, get_budget=3, max_results=50)
    source.fetch_new(since=SINCE)

    assert source.last_budget_exhausted is True


def test_budget_exhausted_flag_is_false_when_drain_completes() -> None:
    """``last_budget_exhausted`` is False when all listed messages were examined."""
    bodies = {
        f"messages/m{i}": dated(f"m{i}", f"Fri, {20 + i} Nov 2026 10:00:00 +0000", f"<m{i}@x>")
        for i in range(1, 4)
    }
    transport = PagingTransport([(["m3", "m2", "m1"], None)], bodies)
    source = _source(transport, get_budget=10, max_results=50)
    source.fetch_new(since=SINCE)

    assert source.last_budget_exhausted is False


# ---------------------------------------------------------------------------
# Fix B: list-stage self/internal-mail exclusion
# ---------------------------------------------------------------------------


def test_list_query_includes_self_exclusion_on_operations_path() -> None:
    """The ``after:`` query includes both ``-from:{mailbox}`` (self-addressed
    mail) and ``-subject:"[TRANSLOG INTERNAL]"`` (approval/review replies from
    the approver) to suppress internal mail before any messages.get."""
    bodies = {"messages/m1": dated("m1", "Fri, 21 Nov 2026 10:00:00 +0000", "<m1@x>")}
    transport = PagingTransport([(["m1"], None)], bodies)
    source = _source(transport)
    source.fetch_new(since=SINCE)

    params = _list_params(transport)
    assert params, "at least one list call"
    assert all(f"-from:{MAILBOX}" in p.get("q", "") for p in params)
    assert all('-subject:"[TRANSLOG INTERNAL]"' in p.get("q", "") for p in params)


def test_list_query_does_not_include_self_exclusion_on_demo_path() -> None:
    """The demonstration path (since=None) uses a single-page list without
    ``-from:`` — the exclusion is an operations-only optimisation."""
    from tests.unit.test_gmail_email_source import message

    responses: dict[str, Any] = {
        "profile": {"emailAddress": MAILBOX},
        "messages": {"messages": [{"id": "m1"}]},
        "messages/m1": message(gmail_id="m1"),
    }
    calls: list[tuple[str, Any]] = []

    class _Simple:
        def get_json(self, path: str, params: Any = None) -> dict[str, Any]:
            calls.append((path, params))
            return responses[path]  # type: ignore[literal-required]

    source = GmailEmailSource(_Simple(), mailbox_address=MAILBOX, max_results=1)  # type: ignore[arg-type]
    source.fetch_new()  # since=None → demo path

    list_queries = [(p or {}).get("q", "") for path, p in calls if path == "messages"]
    assert all("-from:" not in q for q in list_queries)


# ---------------------------------------------------------------------------
# Fix C: list truncation guard
# ---------------------------------------------------------------------------


def test_list_ids_returns_truncated_when_cap_reached_with_pages_remaining() -> None:
    """``_list_ids`` returns ``truncated=True`` when it hits ``_LIST_ID_CAP`` while
    a ``nextPageToken`` is still present — this is the signal to ``_collect_window_ids``
    that it must subdivide the window rather than advance the watermark."""
    from translog_quote.adapters.email.gmail import _LIST_ID_CAP, _LIST_PAGE_SIZE

    total = _LIST_ID_CAP
    ids_per_page = _LIST_PAGE_SIZE
    pages_needed = total // ids_per_page

    pages: list[tuple[list[str], str | None]] = []
    all_ids: list[str] = []
    for page_num in range(pages_needed):
        page_ids = [f"p{page_num}_{i}" for i in range(ids_per_page)]
        all_ids.extend(page_ids)
        token = f"tok{page_num + 1}"  # every page has a next-token
        pages.append((page_ids, token))

    transport = PagingTransport(pages, {})
    source = _source(transport)
    ids, truncated = source._list_ids("in:inbox after:0")

    assert truncated is True, "_list_ids must report truncated when cap hit with pages remaining"
    assert len(ids) == _LIST_ID_CAP


def test_list_truncated_false_when_all_pages_exhausted() -> None:
    """No truncation when the list naturally exhausts without hitting the cap."""
    bodies = {"messages/m1": dated("m1", "Fri, 21 Nov 2026 10:00:00 +0000", "<m1@x>")}
    transport = PagingTransport([(["m1"], None)], bodies)
    source = _source(transport)
    source.fetch_new(since=SINCE)

    assert source.last_list_truncated is False


# ---------------------------------------------------------------------------
# Fix C: _advance_watermark examined-floor (via LiveSession)
# ---------------------------------------------------------------------------


class _SourceStub:
    """Minimal stub the session's _advance_watermark reads via getattr."""

    def __init__(
        self,
        ceiling: datetime | None = None,
        truncated: bool = False,
        unparseable_timestamps: dict[str, datetime] | None = None,
    ) -> None:
        self.last_examined_ceiling = ceiling
        self.last_list_truncated = truncated
        self._unparseable_timestamps: dict[str, datetime] = unparseable_timestamps or {}


def _session_with_stub_source(
    tmp_path: object,
    *,
    ceiling: datetime | None = None,
    truncated: bool = False,
    unparseable_timestamps: dict[str, datetime] | None = None,
) -> LiveSession:
    settings = _operations(_base_settings(tmp_path), since=SINCE)
    session = LiveSession(
        settings,  # type: ignore[arg-type]
        source=_SourceStub(ceiling, truncated, unparseable_timestamps),  # type: ignore[arg-type]
        sink=CollectingEmailSink(),
        extractor=AlwaysExtractor(INCOMPLETE),
        durable=InMemoryStore(),
        clock=FixedClock(NOW),
    )
    session._demonstration.record_watermark(SINCE)
    return session


def test_advance_watermark_uses_examined_floor_when_in_scope_empty(
    tmp_path: object,
) -> None:
    """When no client mail was returned but messages were examined (all skippable),
    the watermark advances to the examined ceiling — breaking the stall."""
    ceiling = SINCE + timedelta(days=3)
    session = _session_with_stub_source(tmp_path, ceiling=ceiling)

    session._advance_watermark([])

    assert session.demonstration.last_poll_watermark == ceiling


def test_advance_watermark_does_not_advance_without_examined_ceiling(
    tmp_path: object,
) -> None:
    """With no examined ceiling (empty window), the watermark is left unchanged."""
    session = _session_with_stub_source(tmp_path, ceiling=None)

    session._advance_watermark([])

    assert session.demonstration.last_poll_watermark == SINCE


def test_advance_watermark_does_not_advance_when_list_was_truncated(
    tmp_path: object,
) -> None:
    """With list truncation, older unlisted messages may exist. The watermark is
    held even when an examined ceiling is available."""
    ceiling = SINCE + timedelta(days=3)
    session = _session_with_stub_source(tmp_path, ceiling=ceiling, truncated=True)

    session._advance_watermark([])

    assert session.demonstration.last_poll_watermark == SINCE, (
        "truncation guard: watermark must not advance past potentially-unlisted older messages"
    )


def test_advance_watermark_does_not_move_ceiling_backwards(tmp_path: object) -> None:
    """Examined ceiling older than the current watermark must not regress it."""
    old_ceiling = SINCE - timedelta(hours=1)  # older than SINCE (the current watermark)
    session = _session_with_stub_source(tmp_path, ceiling=old_ceiling)

    session._advance_watermark([])

    assert session.demonstration.last_poll_watermark == SINCE, (
        "watermark must only move forward, never back"
    )


# ---------------------------------------------------------------------------
# Fix A+C integration: budget exhaustion → examined-floor → no lost messages
# ---------------------------------------------------------------------------


def test_budget_exhaustion_does_not_lose_unexamined_messages() -> None:
    """With budget=2 and 4 messages (oldest-first: m1..m4), poll 1 examines m1
    and m2, the watermark advances to m2's timestamp, and poll 2 picks up m3 and
    m4. No message is ever missed."""
    bodies = {
        "messages/m1": dated("m1", "Mon, 21 Nov 2026 09:00:00 +0000", "<m1@x>"),
        "messages/m2": dated("m2", "Tue, 22 Nov 2026 09:00:00 +0000", "<m2@x>"),
        "messages/m3": dated("m3", "Wed, 23 Nov 2026 09:00:00 +0000", "<m3@x>"),
        "messages/m4": dated("m4", "Thu, 24 Nov 2026 09:00:00 +0000", "<m4@x>"),
    }

    class _Transport:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def get_json(self, path: str, params: Any = None) -> dict[str, Any]:
            self.calls.append(path)
            if path == "profile":
                return {"emailAddress": MAILBOX}
            if path == "messages":
                return {"messages": [{"id": "m4"}, {"id": "m3"}, {"id": "m2"}, {"id": "m1"}]}
            return bodies[path]

    t1 = _Transport()
    source = GmailEmailSource(
        t1,  # type: ignore[arg-type]
        mailbox_address=MAILBOX,
        max_results=50,
        overlap_seconds=0.0,
        get_budget=2,
    )

    poll1 = source.fetch_new(since=SINCE)
    ceiling1 = source.last_examined_ceiling

    assert [e.message_id for e in poll1] == ["<m1@x>", "<m2@x>"]
    assert source.last_budget_exhausted is True
    assert ceiling1 is not None

    # Advance watermark to ceiling1; next poll starts from there.
    new_since = ceiling1

    # Memo-seed so m1/m2 are skip-before-get on the next poll.
    source._message_id_by_gmail_id["m1"] = "<m1@x>"
    source._message_id_by_gmail_id["m2"] = "<m2@x>"
    seen_ids: set[str] = {"<m1@x>", "<m2@x>"}
    source._seen = lambda mid: mid in seen_ids  # type: ignore[assignment]

    t2 = _Transport()
    source._transport = t2  # type: ignore[assignment]

    poll2 = source.fetch_new(since=new_since)

    assert [e.message_id for e in poll2] == ["<m3@x>", "<m4@x>"]
    assert source.last_budget_exhausted is False


# ---------------------------------------------------------------------------
# Parse-failure restart safety (Point 3)
# ---------------------------------------------------------------------------


def test_parse_failure_does_not_advance_examined_ceiling() -> None:
    """When a message fails to parse (ContractViolation), its internalDate must
    NOT advance last_examined_ceiling. Rolling it back keeps the message within
    the overlap window on the next poll, so it is re-listed and re-quarantined
    rather than silently dropped after a service restart."""
    from tests.unit.test_gmail_email_source import MAILBOX as _MB
    from tests.unit.test_gmail_email_source import malformed

    bad_date = "Fri, 21 Nov 2026 08:00:00 +0000"
    good_date = "Fri, 21 Nov 2026 06:00:00 +0000"  # older, would set a lower ceiling

    bodies = {
        "messages/bad1": malformed("bad1", bad_date, "<bad1@x>"),
        "messages/good1": dated("good1", good_date, "<good1@x>"),
    }
    # Gmail lists newest-first; bad1 is newer so it comes first.
    bodies["messages/bad1"]["internalDate"] = str(
        int((SINCE + timedelta(days=1, hours=8)).timestamp() * 1000)
    )
    transport = PagingTransport([(["bad1", "good1"], None)], bodies)
    source = GmailEmailSource(
        transport,  # type: ignore[arg-type]
        mailbox_address=_MB,
        max_results=50,
        overlap_seconds=0.0,
    )
    source.fetch_new(since=SINCE)

    # bad1 (08:00) failed to parse; ceiling must be from good1 (06:00), not bad1.
    assert source.last_examined_ceiling is not None
    assert source.last_examined_ceiling.hour == 6, (
        "ceiling should be good1's 06:00, not bad1's 08:00"
    )
    assert "bad1" in source._unparseable
    assert "bad1" in source._unparseable_timestamps


def test_parse_failure_records_internal_ts_in_unparseable_timestamps() -> None:
    """When multiple messages fail to parse, their internalDates are all recorded
    in ``_unparseable_timestamps``.  The session uses this to build durable
    quarantine records after each poll."""
    from tests.unit.test_gmail_email_source import MAILBOX as _MB

    bad1_ms = int(datetime(2026, 11, 21, 9, 0, tzinfo=UTC).timestamp() * 1000)
    bad2_ms = int(datetime(2026, 11, 21, 11, 0, tzinfo=UTC).timestamp() * 1000)

    def _malformed_body(gmail_id: str, internal_ms: int, mid: str) -> dict[str, Any]:
        return {
            "id": gmail_id,
            "internalDate": str(internal_ms),
            "labelIds": ["INBOX"],
            "threadId": gmail_id,
            # No text and no attachment: still unparseable after M2-A, which
            # keeps an attachment-only message instead of quarantining it.
            "payload": {
                "mimeType": "text/plain",
                "headers": [
                    {"name": "From", "value": "client@example.com"},
                    {"name": "Date", "value": "Fri, 21 Nov 2026 10:00:00 +0000"},
                    {"name": "Message-ID", "value": mid},
                ],
                "body": {"size": 0},
            },
        }

    bodies = {
        "messages/bad1": _malformed_body("bad1", bad1_ms, "<bad1@x>"),
        "messages/bad2": _malformed_body("bad2", bad2_ms, "<bad2@x>"),
        "messages/good1": dated("good1", "Fri, 21 Nov 2026 10:00:00 +0000", "<good1@x>"),
    }
    transport = PagingTransport([(["bad2", "good1", "bad1"], None)], bodies)
    source = GmailEmailSource(
        transport,  # type: ignore[arg-type]
        mailbox_address=_MB,
        max_results=50,
        overlap_seconds=0.0,
    )
    source.fetch_new(since=SINCE)

    assert "bad1" in source._unparseable_timestamps
    assert "bad2" in source._unparseable_timestamps
    assert source._unparseable_timestamps["bad1"].hour == 9
    assert source._unparseable_timestamps["bad2"].hour == 11


def test_watermark_advances_freely_past_quarantined_message(
    tmp_path: object,
) -> None:
    """With durable quarantine, _advance_watermark does NOT hold the watermark
    behind a parse-failed message.  The durable record is the recovery path;
    the watermark advances to the newest committed or in-scope message."""
    quarantine_time = SINCE + timedelta(hours=2)
    newer_time = SINCE + timedelta(hours=5)

    # Stub source has a quarantined message at quarantine_time and ceiling at newer_time.
    session = _session_with_stub_source(
        tmp_path,
        ceiling=newer_time,
        unparseable_timestamps={"bad1": quarantine_time},
    )
    from translog_quote.domain.email.model import RawEmail

    in_scope_email = RawEmail(
        message_id="<new@x>",
        from_address="client@example.com",
        subject="Cargo",
        body_text="500kg BOM-JFK",
        received_at=newer_time,
    )

    session._advance_watermark([in_scope_email])

    # Watermark advances to newer_time (the in-scope email), not held at quarantine_time.
    assert session.demonstration.last_poll_watermark == newer_time, (
        "watermark should advance to in-scope email, not be held at quarantine timestamp"
    )


def test_quarantines_persisted_to_durable_store_after_poll(tmp_path: object) -> None:
    """After a poll with parse failures, _persist_new_quarantines writes the
    failed ids into the durable demonstration store so they survive a restart."""
    quarantine_time = SINCE + timedelta(hours=2)
    session = _session_with_stub_source(
        tmp_path,
        ceiling=quarantine_time,
        unparseable_timestamps={"bad1": quarantine_time},
    )
    session._persist_new_quarantines()

    records = session._demonstration.quarantine_records
    assert len(records) == 1
    assert records[0].gmail_id == "bad1"
    assert records[0].internal_ts == quarantine_time


def test_no_duplicate_quarantine_records_on_repeated_persist(tmp_path: object) -> None:
    """Calling _persist_new_quarantines twice for the same id does not add a
    duplicate record."""
    quarantine_time = SINCE + timedelta(hours=2)
    session = _session_with_stub_source(
        tmp_path,
        ceiling=quarantine_time,
        unparseable_timestamps={"bad1": quarantine_time},
    )
    session._persist_new_quarantines()
    session._persist_new_quarantines()  # second call should be idempotent

    assert len(session._demonstration.quarantine_records) == 1


def test_watermark_held_when_quarantine_persist_fails(tmp_path: object) -> None:
    """If record_quarantine raises, _advance_watermark must NOT be called."""
    quarantine_time = SINCE + timedelta(hours=2)
    session = _session_with_stub_source(
        tmp_path,
        ceiling=quarantine_time,
        unparseable_timestamps={"bad1": quarantine_time},
    )
    session._demonstration.record_watermark(SINCE)

    record_watermark_calls: list[object] = []
    original_record_watermark = session._demonstration.record_watermark

    def _failing_record_quarantine(records: object) -> None:
        raise OSError("disk full")

    def _tracking_record_watermark(at: object) -> object:
        record_watermark_calls.append(at)
        return original_record_watermark(at)  # type: ignore[arg-type]

    session._demonstration.record_quarantine = _failing_record_quarantine  # type: ignore[method-assign]
    session._demonstration.record_watermark = _tracking_record_watermark  # type: ignore[method-assign]

    persisted = session._persist_new_quarantines()
    assert not persisted, "_persist_new_quarantines must return False on failure"

    # Caller respects the return value — simulated here as the _poll logic does it.
    if persisted:
        from translog_quote.domain.email.model import RawEmail

        in_scope_email = RawEmail(
            message_id="<x@x>",
            from_address="c@x.com",
            subject="S",
            body_text="1t DEL-ORD",
            received_at=quarantine_time,
        )
        session._advance_watermark([in_scope_email])

    assert record_watermark_calls == [], "record_watermark must not be called when persist failed"
    assert session._demonstration.current.last_poll_watermark == SINCE


def test_demonstration_json_contains_no_quarantine_records_field(tmp_path: object) -> None:
    """Serialised Demonstration must not contain quarantine_records.

    Old code has extra='forbid' on Demonstration. If the JSON contained
    quarantine_records a rollback would silently reset every watermark to None,
    re-seed from operations_since, and re-ingest a month of mail.
    """
    from pathlib import Path

    from translog_quote.interface.web.demonstration import DemonstrationFile, QuarantineRecord

    store = DemonstrationFile(Path(str(tmp_path)))
    store.record_watermark(SINCE)
    store.record_quarantine(
        (QuarantineRecord(gmail_id="bad1", internal_ts=SINCE, first_seen=SINCE),)
    )
    # Read back the watermark JSON (the key old code deserializes).
    watermark_json = store.path.read_text(encoding="utf-8")
    assert "quarantine_records" not in watermark_json, (
        "quarantine_records must not appear in demonstration.json — old code (extra='forbid') "
        "would raise ValidationError and silently reset the watermark"
    )


def test_durably_quarantined_ids_skipped_pre_get() -> None:
    """When quarantined_ids is populated at build time (from a previous session),
    messages in that set are skipped before a messages.get call."""
    bodies = {
        "messages/m1": dated("m1", "Fri, 21 Nov 2026 10:00:00 +0000", "<m1@x>"),
        "messages/m2": dated("m2", "Fri, 22 Nov 2026 10:00:00 +0000", "<m2@x>"),
    }
    transport = PagingTransport([(["m2", "m1"], None)], bodies)
    source = GmailEmailSource(
        transport,  # type: ignore[arg-type]
        mailbox_address=MAILBOX,
        max_results=50,
        overlap_seconds=0.0,
        quarantined_ids=frozenset({"m1"}),
    )
    emails = source.fetch_new(since=SINCE)

    # m1 is durably quarantined — no get for it, only m2 is fetched.
    assert _gets(transport) == ["m2"]
    assert len(emails) == 1
    assert emails[0].message_id == "<m2@x>"


# ---------------------------------------------------------------------------
# Fix B: forwarding / self-FROM exclusion (Point 4)
# ---------------------------------------------------------------------------


def test_self_from_excluded_at_list_stage() -> None:
    """The list query contains -from:{mailbox} to prevent self-addressed mail
    (desk→desk) from spending the get budget.

    Forwarding from the desk account to itself (e.g. a Translog operator logged
    into the desk Gmail and using Gmail's Forward button) produces a message
    with FROM = desk address. Such messages ARE excluded by this term. This is
    an intentional design restriction: the expected workflow is clients emailing
    the desk directly, not desk-account-originated forwards. If operator-to-desk
    forwarding is needed, the operator should forward from their own account."""
    bodies = {"messages/m1": dated("m1", "Fri, 21 Nov 2026 10:00:00 +0000", "<m1@x>")}
    transport = PagingTransport([(["m1"], None)], bodies)
    source = _source(transport)
    source.fetch_new(since=SINCE)

    params = _list_params(transport)
    assert params
    # The mailbox address is excluded at the list stage.
    assert all(f"-from:{MAILBOX}" in p.get("q", "") for p in params), (
        "self-FROM exclusion must be in list query"
    )


def test_operator_forwarded_message_uses_operator_address_as_from() -> None:
    """When a Translog operator forwards a client enquiry from THEIR OWN email
    account (not the desk account), the forwarded message arrives with
    FROM = operator address (e.g. ajay@translogexpress.com). The -from:{mailbox}
    term does NOT match, so the message is not excluded at the list stage."""
    operator_address = "ajay@translogexpress.com"
    assert operator_address != MAILBOX, "test requires a different FROM address"

    # The list query contains -from:{MAILBOX}. An operator-forwarded message has
    # FROM = operator_address, which does not match {MAILBOX}. Verify the query
    # would not suppress it: i.e. the query contains -from:MAILBOX, not
    # -from:operator_address.
    bodies = {"messages/fwd1": dated("fwd1", "Fri, 21 Nov 2026 10:00:00 +0000", "<fwd1@x>")}
    transport = PagingTransport([(["fwd1"], None)], bodies)
    source = _source(transport)
    source.fetch_new(since=SINCE)

    params = _list_params(transport)
    assert params
    q = params[0].get("q", "")
    assert f"-from:{MAILBOX}" in q, "desk address is excluded"
    assert f"-from:{operator_address}" not in q, (
        "operator address is NOT excluded — forwarded enquiries from operators reach the desk"
    )


# ---------------------------------------------------------------------------
# Fairness: newest mail is not starved behind a long oldest-first catch-up
# ---------------------------------------------------------------------------


def _backlog(count: int) -> tuple[list[str], dict[str, Any]]:
    ids = [f"m{i:03d}" for i in range(count)]  # m000 oldest
    bodies = {
        f"messages/{gid}": dated(
            gid, f"Fri, 20 Nov 2026 {10 + i // 60:02d}:{i % 60:02d}:00 +0000", f"<{gid}@x>"
        )
        for i, gid in enumerate(ids)
    }
    return ids, bodies


def test_a_catch_up_poll_reserves_part_of_its_budget_for_the_newest_mail() -> None:
    ids, bodies = _backlog(100)
    transport = PagingTransport([(list(reversed(ids)), None)], bodies)  # Gmail lists newest first
    source = _source(transport, get_budget=50, max_results=500)

    source.fetch_new(since=SINCE)

    got = _gets(transport)
    assert len(got) == 50
    assert got[:40] == ids[:40]  # the oldest-first replay still makes progress
    assert set(got[40:]) == set(ids[-10:])  # and the newest ten were not starved
    assert source.last_scan_incomplete
    assert source.last_checkpoint_unsafe  # out-of-order reads never advance the checkpoint


def test_a_poll_that_finishes_the_window_reads_everything_in_order_and_stays_safe() -> None:
    ids, bodies = _backlog(30)
    transport = PagingTransport([(list(reversed(ids)), None)], bodies)
    source = _source(transport, get_budget=50, max_results=500)

    source.fetch_new(since=SINCE)

    assert _gets(transport) == ids
    assert not source.last_scan_incomplete and not source.last_checkpoint_unsafe


def test_the_email_cap_also_leaves_room_for_the_newest_message() -> None:
    ids, bodies = _backlog(30)
    transport = PagingTransport([(list(reversed(ids)), None)], bodies)
    source = _source(transport, get_budget=50, max_results=5)

    emails = source.fetch_new(since=SINCE)

    assert [e.message_id for e in emails] == [f"<{g}@x>" for g in ids[:4]] + [f"<{ids[-1]}@x>"]

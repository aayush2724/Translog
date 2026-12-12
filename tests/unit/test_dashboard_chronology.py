"""Pending and Completed are ordered by time, newest first (UTC inside, IST shown).

Pending: when the enquiry was received. Completed: when it was completed. A request with
no recorded time sorts last and never gets an invented one. The order is the server's, so
search, filters, paging and automatic refreshes all see the same sequence.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from tests.unit.test_active_exit_paths import _live, _seed
from tests.unit.test_end_to_end_regressions import TODAY
from tests.unit.test_reply_gate_and_extraction_isolation import _ops_browser

from translog_quote.adapters.store import InMemoryStore
from translog_quote.domain.workflow import RequestState
from translog_quote.interface.web import live_serialize
from translog_quote.pipeline.audit import AuditEvent, AuditEventType

BASE = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)


def _desk(
    pending: dict[str, int | None], completed: dict[str, tuple[int | None, int | None]]
) -> Any:
    """A desk holding the named requests. ``pending`` maps id -> minutes after BASE at which
    the desk first saw it (None: no recorded time). ``completed`` maps id -> (received,
    completed) minutes (None: unrecorded)."""
    durable = InMemoryStore()
    for i, rid in enumerate((*pending, *completed)):
        _seed(
            durable,
            rid,
            RequestState.VALIDATED if rid in pending else RequestState.RESOLVED,
            message_id=f"<m{i}@c.example>",
        )
    session, _ = _live(_ops_browser(), durable)
    received = {**pending, **{rid: r for rid, (r, _) in completed.items()}}
    for rid, minutes in received.items():
        if minutes is not None:
            session.audit.record(
                AuditEvent(
                    request_id=rid,
                    at=BASE + timedelta(minutes=minutes),
                    event=AuditEventType.EMAIL_RECEIVED,
                    detail={},
                )
            )
    for rid, (_, done) in completed.items():
        request = session.requests[rid]
        request.settled_at = BASE + timedelta(minutes=done) if done is not None else None
        request.resolved_at = None
    return session


def _ids(rows: Any) -> list[str]:
    return [r["request_id"] for r in rows]


def test_pending_is_newest_received_first_and_unrecorded_sorts_last() -> None:
    session = _desk({"A": 10, "B": 30, "C": 20, "D": None}, {})
    snap = live_serialize.snapshot(session, now=TODAY)
    assert _ids(snap["requests"]) == ["B", "C", "A", "D"]
    assert snap["requests"][-1]["received_at"] is None
    assert snap["requests"][-1]["first_seen_at"] is None, "no date is invented"


def test_completed_is_newest_completed_first_not_newest_received() -> None:
    # Received order is A, B, C; completed order is C, A, B.
    session = _desk({}, {"A": (10, 50), "B": (20, 40), "C": (30, 60)})
    query = live_serialize.ArchiveQuery(stage="completed")
    items = live_serialize.archive(session, query)["items"]
    assert _ids(items) == ["C", "A", "B"]
    assert [i["completed_at"] for i in items] == [
        (BASE + timedelta(minutes=m)).isoformat() for m in (60, 50, 40)
    ]


def test_a_completed_request_without_a_completion_time_falls_back_without_inventing_one() -> None:
    session = _desk({}, {"A": (10, 50), "B": (20, None), "C": (None, None)})
    items = live_serialize.archive(session, live_serialize.ArchiveQuery(stage="completed"))["items"]
    assert _ids(items) == ["A", "B", "C"], "completed first, then by received, unrecorded last"
    assert items[1]["completed_at"] is None and items[2]["first_seen_at"] is None


def test_paging_and_search_keep_one_consistent_order() -> None:
    session = _desk({}, {f"R{i}": (i, 100 + i) for i in range(5)})  # R4 completed last
    everything = _ids(
        live_serialize.archive(session, live_serialize.ArchiveQuery(stage="completed"))["items"]
    )
    assert everything == ["R4", "R3", "R2", "R1", "R0"]
    paged: list[str] = []
    for offset in (0, 2, 4):
        page = live_serialize.ArchiveQuery(stage="completed", limit=2, offset=offset)
        paged += _ids(live_serialize.archive(session, page)["items"])
    assert paged == everything
    searched = live_serialize.archive(
        session, live_serialize.ArchiveQuery(text="R", stage="completed")
    )
    assert _ids(searched["items"]) == everything


def test_the_snapshot_history_is_newest_completed_first_and_refresh_is_stable() -> None:
    session = _desk({"P": 5}, {"A": (10, 50), "B": (20, 70), "C": (30, 60)})
    at = BASE + timedelta(minutes=80)
    first = live_serialize.snapshot(session, now=at)
    again = live_serialize.snapshot(session, now=at)
    assert _ids(first["history"]) == ["B", "C", "A"]
    assert _ids(first["history"]) == _ids(again["history"])
    assert _ids(first["requests"]) == ["P"]
    assert first["requests"][0]["completed_at"] is None, "pending carries no completion time"


def test_completed_at_is_the_completion_instant_not_later_email_activity() -> None:
    session = _desk({}, {"A": (10, 50), "B": (20, 40)})
    before = {
        i["request_id"]: i["completed_at"]
        for i in live_serialize.archive(session, live_serialize.ArchiveQuery(stage="completed"))[
            "items"
        ]
    }
    # A client writes again on A long after both were completed.
    session.audit.record(
        AuditEvent(
            request_id="A",
            at=BASE + timedelta(minutes=500),
            event=AuditEventType.EMAIL_RECEIVED,
            detail={},
        )
    )
    after = live_serialize.archive(session, live_serialize.ArchiveQuery(stage="completed"))["items"]
    assert {i["request_id"]: i["completed_at"] for i in after} == before
    assert _ids(after) == ["A", "B"], "ordered by completion (50 > 40), unmoved by the late email"
    assert before["A"] == (BASE + timedelta(minutes=50)).isoformat()

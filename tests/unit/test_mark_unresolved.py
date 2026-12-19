"""Mark as unresolved: a person reopens a completed enquiry from the desk.

The M2-A successor path, started by a named person: the original (record,
state, quotation evidence, audit) is never written, nothing is priced or sent,
a second mark is refused, and the desk counts move at once (the enquiry counts
once, as pending, at its latest person-reopened link).
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.unit.test_active_exit_paths import Inbox, _live, _seed
from tests.unit.test_active_exit_paths import spy as spy  # noqa: F401  (fixture)
from tests.unit.test_live_browser_bridge import QueueSpy
from tests.unit.test_m2a_visibility import FUTURE, QUOTED, QUOTED_ENQ, SUCCESSOR, _ids, _reply
from tests.unit.test_reply_gate_and_extraction_isolation import ProviderExtractor, _ops_browser

from translog_quote.adapters.store import InMemoryStore, JsonFileStore
from translog_quote.domain.conversation.successor import MARKED_UNRESOLVED_PREFIX
from translog_quote.domain.workflow import RequestState
from translog_quote.interface.web import live_serialize
from translog_quote.interface.web.live_serialize import ArchiveQuery
from translog_quote.interface.web.live_session import LiveSequenceError, LiveSession
from translog_quote.pipeline.audit import AuditEvent, AuditEventType

RECEIVED_AT = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
_SESSION: list[LiveSession] = []
WHO = "A. Operator"
WHY = "Client disputes the rate by phone"


def _quoted_desk(
    durable: Any = None, state: RequestState = RequestState.QUOTATION_SENT
) -> tuple[LiveSession, Any, Any, ProviderExtractor]:
    durable = durable if durable is not None else InMemoryStore()
    _seed(durable, QUOTED, state, ship_date=FUTURE, message_id=QUOTED_ENQ)
    extractor = ProviderExtractor({})  # any model call raises
    inbox = Inbox()
    session, sink = _live(_ops_browser(), durable, source=inbox, extractor=extractor)
    session.poll()
    session.audit.record(
        AuditEvent(
            request_id=QUOTED,
            event=AuditEventType.EMAIL_RECEIVED,
            at=RECEIVED_AT,
            detail={"message_id": QUOTED_ENQ},
        )
    )
    _SESSION[:] = [session]
    return session, durable, sink, extractor


def _row(snap: Any, request_id: str) -> Any:
    """The desk row: from the snapshot when listed, else as the archive shows
    it (a restored terminal request without a settle time is archive-only)."""
    rows = [*snap["requests"], *snap["history"]]
    found = [r for r in rows if r["request_id"] == request_id]
    return (
        found[0]
        if found
        else live_serialize.request_summary(_SESSION[0], _SESSION[0].requests[request_id])
    )


def _pending_header(snap: Any) -> int:
    return sum(1 for r in snap["requests"] if r["counted"] and not r.get("duplicate_of"))


@pytest.mark.parametrize(
    "state",
    [
        RequestState.QUOTATION_SENT,
        RequestState.RESOLVED,
        RequestState.CLOSED_NO_RATES,
        RequestState.MAKER_REJECTED,
    ],
)
def test_marking_unresolved_reopens_once_and_moves_the_count_to_pending(
    state: RequestState, spy: QueueSpy
) -> None:
    session, durable, sink, extractor = _quoted_desk(state=state)
    before = live_serialize.snapshot(session)
    assert _row(before, QUOTED)["can_mark_unresolved"] is True
    original_before = durable.get_request(QUOTED).model_dump()
    original_events = [e for e in session.audit.events if e.request_id == QUOTED]

    session.mark_unresolved(QUOTED, by=WHO, reason=WHY)

    after = live_serialize.snapshot(session)
    counts, was = after["counts"], before["counts"]
    assert counts["received"] == was["received"] == 1, "still one enquiry"
    assert counts["pending"] == was["pending"] + 1
    assert counts["quoted"] + counts["closed"] == was["quoted"] + was["closed"] - 1
    assert _pending_header(after) == counts["pending"], "the Pending list agrees at once"
    row = _row(after, SUCCESSOR)
    assert row["counted"] and not row["uncertain"] and row["reopened_by_person"]
    assert row["reopened_from"] == QUOTED
    assert not _row(after, QUOTED)["can_mark_unresolved"], "no second reopen"

    # The original and its evidence are untouched; it stays in Completed.
    assert durable.get_request(QUOTED).model_dump() == original_before
    assert [e for e in session.audit.events if e.request_id == QUOTED] == original_events
    completed = live_serialize.archive(session, ArchiveQuery(stage="completed"))
    assert QUOTED in _ids(completed["items"])

    stored = durable.get_request(SUCCESSOR)
    assert stored is not None and stored.state is RequestState.MANUAL_REVIEW
    [note] = stored.manual_review_notes
    assert note.startswith(MARKED_UNRESOLVED_PREFIX + WHO) and WHY in note
    [event] = [e for e in session.audit.events if e.request_id == SUCCESSOR]
    assert event.event is AuditEventType.MANUAL_REVIEW_ESCALATED
    assert event.detail["by"] == WHO and event.detail["reopened_from"] == QUOTED

    # Nothing is priced, extracted or sent from it, poll after poll.
    session.poll()
    session.poll()
    assert spy.enqueued == [] and sink.sent == [] and extractor.calls == []
    assert durable.get_request(SUCCESSOR).state is RequestState.MANUAL_REVIEW


def test_a_second_mark_and_an_open_link_are_refused(spy: QueueSpy) -> None:
    session, durable, _, _ = _quoted_desk()
    session.mark_unresolved(QUOTED, by=WHO, reason=WHY)
    with pytest.raises(LiveSequenceError, match="already reopened as " + SUCCESSOR):
        session.mark_unresolved(QUOTED, by="Someone Else", reason="double click")
    with pytest.raises(LiveSequenceError):
        session.mark_unresolved(SUCCESSOR, by=WHO, reason=WHY)
    assert [r.request_id for r in durable.all_requests()].count(SUCCESSOR) == 1
    assert not any(r.request_id.endswith("~r2") for r in durable.all_requests())


def test_a_resolved_reopen_can_be_reopened_again_at_its_latest_link(spy: QueueSpy) -> None:
    session, durable, _, _ = _quoted_desk()
    session.mark_unresolved(QUOTED, by=WHO, reason=WHY)
    session.resolve_manual_review(SUCCESSOR, by=WHO, note="Agreed by phone")
    snap = live_serialize.snapshot(session)
    assert snap["counts"]["received"] == 1 and snap["counts"]["pending"] == 0
    assert _row(snap, SUCCESSOR)["can_mark_unresolved"]
    assert not _row(snap, QUOTED)["can_mark_unresolved"], "only the latest link"

    session.mark_unresolved(SUCCESSOR, by=WHO, reason="Client wrote again by phone")
    snap = live_serialize.snapshot(session)
    assert durable.get_request(QUOTED + "~r2").state is RequestState.MANUAL_REVIEW
    assert (snap["counts"]["received"], snap["counts"]["pending"]) == (1, 1)
    assert _pending_header(snap) == 1


@pytest.mark.parametrize(
    ("by", "reason", "message"),
    [("", WHY, "named person"), ("   ", WHY, "named person"), (WHO, "  ", "why")],
)
def test_a_name_and_a_reason_are_required(by: str, reason: str, message: str) -> None:
    session, durable, _, _ = _quoted_desk()
    with pytest.raises(LiveSequenceError, match=message):
        session.mark_unresolved(QUOTED, by=by, reason=reason)
    assert durable.get_request(SUCCESSOR) is None


@pytest.mark.parametrize(
    "state", [RequestState.EXTRACTED, RequestState.MANUAL_REVIEW, RequestState.VALIDATED]
)
def test_an_open_request_cannot_be_marked_unresolved(state: RequestState) -> None:
    session, durable, _, _ = _quoted_desk(state=state)
    assert not _row(live_serialize.snapshot(session), QUOTED)["can_mark_unresolved"]
    with pytest.raises(LiveSequenceError):
        session.mark_unresolved(QUOTED, by=WHO, reason=WHY)
    assert durable.get_request(SUCCESSOR) is None


def test_a_customer_reopen_blocks_a_manual_one_until_it_is_finished(spy: QueueSpy) -> None:
    session, durable, _, _ = _quoted_desk()
    session._source.emails.append(_reply("<again@c.example>", "Please add insurance."))  # type: ignore[attr-defined]
    session.poll()
    assert durable.get_request(SUCCESSOR) is not None, "the customer reopened it"
    with pytest.raises(LiveSequenceError, match="already reopened"):
        session.mark_unresolved(QUOTED, by=WHO, reason=WHY)


def test_the_count_survives_a_restart(tmp_path: Path, spy: QueueSpy) -> None:
    durable = JsonFileStore(tmp_path)
    session, _, _, _ = _quoted_desk(durable)
    session.mark_unresolved(QUOTED, by=WHO, reason=WHY)
    live = live_serialize.snapshot(session)["counts"]

    restarted, restarted_sink = _live(_ops_browser(), JsonFileStore(tmp_path), source=Inbox())  # type: ignore[arg-type]
    restarted.poll()
    assert spy.enqueued == [] and restarted_sink.sent == [], "a restart prices and sends nothing"
    snap = live_serialize.snapshot(restarted)
    assert {k: snap["counts"][k] for k in ("received", "pending", "quoted", "closed")} == {
        k: live[k] for k in ("received", "pending", "quoted", "closed")
    }
    assert _pending_header(snap) == snap["counts"]["pending"] == 1
    assert _row(snap, SUCCESSOR)["reopened_by_person"]


def test_a_rollback_reader_counts_the_enquiry_once() -> None:
    """The pre-M2-B desk reads only the intent phrase: it lists the successor
    as held and uncounted, and keeps the original where it was."""
    session, _, _, _ = _quoted_desk()
    session.mark_unresolved(QUOTED, by=WHO, reason=WHY)
    successor = session.requests[SUCCESSOR]
    assert (
        "Quotation intent or original conversation requires review"
        in (successor.manual_review_notes[0])
    )
    # The per-request rule is what an older desk applies to every row.
    legacy = [r for r in session.requests.values() if live_serialize.counts_as_enquiry(r)]
    assert [r.request_id for r in legacy] == [QUOTED]


def test_a_reopened_enquiry_keeps_its_received_date() -> None:
    session, _, _, _ = _quoted_desk()
    session.mark_unresolved(QUOTED, by=WHO, reason=WHY)
    original = live_serialize._first_seen(session, session.requests[QUOTED])
    assert original == RECEIVED_AT
    assert live_serialize._first_seen(session, session.requests[SUCCESSOR]) == original

    day = ArchiveQuery(since=original - timedelta(hours=1), until=original + timedelta(hours=1))
    assert set(_ids(live_serialize.archive(session, day)["items"])) == {QUOTED, SUCCESSOR}


# --- over HTTP --------------------------------------------------------------------------


def test_the_endpoint_requires_confirmation_and_returns_the_moved_counts(spy: QueueSpy) -> None:
    from tests.unit.test_web_live import call

    from translog_quote.interface.web.server import DemoServer

    session, durable, sink, _ = _quoted_desk()
    server = DemoServer(("127.0.0.1", 0), _ops_browser(), live_session=session)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = "/api/live/request/mark-unresolved"
        body: dict[str, object] = {"request_id": QUOTED, "by": WHO, "reason": WHY}
        status, payload = call(server, "POST", url, body)
        assert status == 409 and "Confirm" in payload["error"]
        status, payload = call(server, "POST", url, {"by": WHO, "reason": WHY, "confirm": True})
        assert status == 409 and "name the request" in payload["error"]
        assert durable.get_request(SUCCESSOR) is None

        status, payload = call(server, "POST", url, {**body, "confirm": True})
        assert status == 200
        assert payload["counts"]["pending"] == 1 and payload["counts"]["received"] == 1
        assert SUCCESSOR in _ids(payload["requests"])

        status, payload = call(server, "POST", url, {**body, "confirm": True})
        assert status == 409 and "already reopened" in payload["error"]
        assert sink.sent == [] and spy.enqueued == []
    finally:
        server.shutdown()
        server.server_close()


def test_a_review_cannot_make_a_reopened_enquiry_vanish() -> None:
    from translog_quote.domain.conversation.reconciliation import Reconciliation

    session, _, _, _ = _quoted_desk()
    session.mark_unresolved(QUOTED, by=WHO, reason=WHY)
    decision = Reconciliation(
        kind="non_quotation",
        by=WHO,
        at=RECEIVED_AT,
        note="Not a new request",
        evidence_ids=(QUOTED_ENQ,),
    )
    # Today the review endpoint refuses it: a person-reopened successor holds no
    # message of its own to cite (on a store that can reconcile at all)...
    with pytest.raises(LiveSequenceError, match="cannot be reconciled|Evidence|Not an enquiry"):
        session.reconcile_request(SUCCESSOR, expected_revision="", decision=decision)
    # ...and if one ever applied, the enquiry falls back to its original.
    session.requests[SUCCESSOR].reconciliation = decision
    counts = live_serialize.snapshot(session)["counts"]
    assert (counts["received"], counts["pending"], counts["quoted"]) == (1, 0, 1)

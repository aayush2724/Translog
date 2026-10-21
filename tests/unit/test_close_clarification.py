"""Closing a request without sending its clarification draft.

A draft that must not go out — an enquiry for a service we do not quote, a
duplicate of one already answered — used to have no exit but Approve, so the
request sat in Active until someone mailed the client a question that made no
sense (live: a sea-freight FCL request and a duplicate air enquiry, 2026-10-20).
Closing is the other exit from NEEDS_INFO: a named person, an optional note,
NEEDS_INFO -> RESOLVED, nothing sent.
"""

from __future__ import annotations

import pytest
from tests.unit.test_gmail_thread import (
    ENQUIRY,
    ENQUIRY_EXTRACTION,
    REPLY,
    ScriptedExtractor,
    StubSource,
)
from tests.unit.test_web_live import (  # noqa: F401 - fixtures
    APPROVER,
    only_request,
    session_for,
    settings,
    sink,
)

from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.adapters.store import JsonFileStore
from translog_quote.config import Settings
from translog_quote.domain.workflow import TRANSITIONS, RequestState
from translog_quote.interface.web import live_serialize
from translog_quote.interface.web.live_session import LiveSequenceError, LiveSession
from translog_quote.interface.web.server import _LIVE_ACTIONS
from translog_quote.pipeline.audit import AuditEventType


def _events(session: LiveSession, request_id: str) -> list[AuditEventType]:
    return [e.event for e in session.audit.events if e.request_id == request_id]


def test_the_table_lets_a_person_close_a_draft_but_still_blocks_a_reply() -> None:
    assert RequestState.RESOLVED in TRANSITIONS[RequestState.NEEDS_INFO]
    assert RequestState.EXTRACTED not in TRANSITIONS[RequestState.NEEDS_INFO]


def test_closing_resolves_the_request_records_who_and_sends_nothing(
    settings: Settings,  # noqa: F811
    sink: CollectingEmailSink,  # noqa: F811
) -> None:
    session = session_for(settings, sink)
    session.poll()
    request = only_request(session)
    rid = request.request_id  # type: ignore[attr-defined]

    session.close_clarification(rid, by=APPROVER, note="Sea freight; we only quote air.")

    assert sink.sent == [], "closing never emails anyone"
    assert request.state is RequestState.RESOLVED  # type: ignore[attr-defined]
    assert request.awaiting_clarification_approval is False  # type: ignore[attr-defined]
    assert request.resolved_by == APPROVER  # type: ignore[attr-defined]
    assert request.resolution_note == "Sea freight; we only quote air."  # type: ignore[attr-defined]
    events = _events(session, rid)
    assert AuditEventType.CLARIFICATION_CLOSED in events
    assert AuditEventType.CLARIFICATION_APPROVED not in events
    assert AuditEventType.CLARIFICATION_SENT not in events

    stored = JsonFileStore(settings.demo.state_dir).get_request(rid)
    assert stored is not None, "committed durably"
    assert stored.state is RequestState.RESOLVED
    assert stored.resolved_by == APPROVER
    assert stored.settled_at is not None

    snap = live_serialize.snapshot(session)
    assert [r["request_id"] for r in snap["requests"]] == []
    assert [r["request_id"] for r in snap["history"]] == [rid]


def test_the_closed_card_says_closed_not_manual_review(
    settings: Settings,  # noqa: F811
    sink: CollectingEmailSink,  # noqa: F811
) -> None:
    session = session_for(settings, sink)
    session.poll()
    request = only_request(session)
    session.close_clarification(request.request_id, by=APPROVER)  # type: ignore[attr-defined]

    detail = live_serialize.request_detail(session, request)  # type: ignore[arg-type]

    assert detail["resolution"]["kind"] == "clarification_closed"
    assert detail["resolution"]["by"] == APPROVER
    assert detail["clarification"] is None, "no draft left to approve"


def test_only_a_named_person_can_close_and_only_a_held_draft(
    settings: Settings,  # noqa: F811
    sink: CollectingEmailSink,  # noqa: F811
) -> None:
    session = session_for(settings, sink)
    session.poll()
    rid = only_request(session).request_id  # type: ignore[attr-defined]

    with pytest.raises(LiveSequenceError, match="named person"):
        session.close_clarification(rid, by="   ")
    with pytest.raises(LiveSequenceError, match="no clarification awaiting"):
        session.close_clarification("R-GMAIL-nope", by=APPROVER)

    session.approve_clarification(by=APPROVER, request_id=rid)
    with pytest.raises(LiveSequenceError):
        session.close_clarification(rid, by=APPROVER)  # already sent: nothing to close
    assert only_request(session).state is RequestState.CLARIFICATION_SENT  # type: ignore[attr-defined]


def test_a_restart_does_not_redraft_a_closed_request(
    settings: Settings,  # noqa: F811
    sink: CollectingEmailSink,  # noqa: F811
) -> None:
    """The enquiry's thread is committed with the close, so a fresh session does
    not re-read it and draft the same question again (no extraction at all:
    the scripted extractor is empty and would raise if called)."""
    session = session_for(settings, sink)
    session.poll()
    rid = only_request(session).request_id  # type: ignore[attr-defined]
    session.close_clarification(rid, by=APPROVER)

    extractor = ScriptedExtractor()
    restarted = LiveSession(
        settings,
        source=StubSource(ENQUIRY),  # type: ignore[arg-type]
        sink=sink,
        extractor=extractor,  # type: ignore[arg-type]
    )
    restarted.poll()

    assert extractor.calls == []
    assert restarted.requests[rid].state is RequestState.RESOLVED
    assert not restarted.requests[rid].awaiting_clarification_approval
    assert sink.sent == []


def test_a_late_client_reply_to_a_closed_request_costs_no_model_call(
    settings: Settings,  # noqa: F811
    sink: CollectingEmailSink,  # noqa: F811
) -> None:
    extractor = ScriptedExtractor(ENQUIRY_EXTRACTION)
    session = LiveSession(
        settings,
        source=StubSource(ENQUIRY, REPLY),  # type: ignore[arg-type]
        sink=sink,
        extractor=extractor,  # type: ignore[arg-type]
    )
    session.poll()
    rid = only_request(session).request_id  # type: ignore[attr-defined]
    session.close_clarification(rid, by=APPROVER)

    session.poll()

    assert len(extractor.calls) == 1, "only the enquiry was ever extracted"
    assert session.requests[rid].state is RequestState.RESOLVED
    assert sink.sent == []


def test_the_close_action_is_a_live_route() -> None:
    assert "clarification/close" in _LIVE_ACTIONS

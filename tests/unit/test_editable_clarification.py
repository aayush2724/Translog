"""The approver may rewrite a clarification draft before sending it.

The card showed the composed draft and offered only Approve or Close. Now the
draft can be edited on the desk: what the person approves is what the client
receives, verbatim, in place of the composed text — recipient, subject and the
fields asked about unchanged — and the rewrite is kept in full in the audit,
which is the only record of it (the card keeps showing the composed draft
until the send, and the sent text after it).
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from tests.unit.test_web_live import (  # noqa: F401 - fixtures
    APPROVER,
    only_request,
    session_for,
    settings,
    sink,
)

from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.config import Settings
from translog_quote.domain.quotation import EDITED_BODY_MAX_CHARS
from translog_quote.domain.workflow import RequestState
from translog_quote.interface.web import live_serialize
from translog_quote.interface.web.live_session import LiveSequenceError
from translog_quote.interface.web.server import _LIVE_ACTIONS
from translog_quote.pipeline.audit import AuditEvent, AuditEventType

EDITED = (
    "Dear Priya,\n\nIs the cargo a chemical product, and is delivery to the airport?\n\nTranslog"
)


def _held(cfg: Settings, outbox: CollectingEmailSink):  # type: ignore[no-untyped-def]
    session = session_for(cfg, outbox)
    session.poll()
    request = only_request(session)
    return session, request, request.request_id  # type: ignore[attr-defined]


def test_an_edited_draft_is_sent_verbatim_and_recorded(
    settings: Settings,  # noqa: F811
    sink: CollectingEmailSink,  # noqa: F811
) -> None:
    session, request, rid = _held(settings, sink)
    composed = request.clarification.body_text  # type: ignore[attr-defined]

    session.approve_clarification(by=APPROVER, request_id=rid, body_text="\r\n" + EDITED + "\r\n")

    [sent] = sink.sent
    assert sent.to_address == request.client_address  # type: ignore[attr-defined]
    assert sent.body_text == EDITED  # exactly as written, not the composed draft
    assert composed != EDITED
    assert request.state is RequestState.CLARIFICATION_SENT  # type: ignore[attr-defined]
    edits = [
        e
        for e in session.audit.events  # type: ignore[union-attr]
        if e.request_id == rid and e.event is AuditEventType.CLARIFICATION_EDITED
    ]
    assert len(edits) == 1
    assert edits[0].detail == {"by": APPROVER, "chars": len(EDITED), "body": EDITED}
    card = live_serialize.snapshot(session, selected=rid)["selected"]["clarification"]
    assert card["sent_body"] == EDITED  # the card shows what the client received
    assert card["body_text"] == composed  # and still knows the composed draft


def test_a_blank_edit_sends_the_draft_as_composed(
    settings: Settings,  # noqa: F811
    sink: CollectingEmailSink,  # noqa: F811
) -> None:
    session, request, rid = _held(settings, sink)
    composed = request.clarification.body_text  # type: ignore[attr-defined]
    before = live_serialize.snapshot(session, selected=rid)["selected"]["clarification"]
    assert before["sent_body"] is None
    assert before["edited_body_max_chars"] == EDITED_BODY_MAX_CHARS

    session.approve_clarification(by=APPROVER, request_id=rid, body_text="  \n ")

    [sent] = sink.sent
    assert sent.body_text == composed
    events = [e.event for e in session.audit.events if e.request_id == rid]  # type: ignore[union-attr]
    assert AuditEventType.CLARIFICATION_EDITED not in events
    assert AuditEventType.CLARIFICATION_SENT in events
    card = live_serialize.snapshot(session, selected=rid)["selected"]["clarification"]
    assert card["sent_body"] is None


def test_a_too_long_edit_is_refused_before_anything_is_sent(
    settings: Settings,  # noqa: F811
    sink: CollectingEmailSink,  # noqa: F811
) -> None:
    session, request, rid = _held(settings, sink)

    with pytest.raises(LiveSequenceError, match=f"at most {EDITED_BODY_MAX_CHARS} characters"):
        session.approve_clarification(
            by=APPROVER, request_id=rid, body_text="x" * (EDITED_BODY_MAX_CHARS + 1)
        )

    assert sink.sent == []
    assert request.state is RequestState.NEEDS_INFO  # type: ignore[attr-defined]
    assert request.clarification is not None  # type: ignore[attr-defined]
    events = [e.event for e in session.audit.events if e.request_id == rid]  # type: ignore[union-attr]
    assert AuditEventType.CLARIFICATION_APPROVED not in events


def test_the_approve_route_passes_the_edited_text_through() -> None:
    seen: dict[str, object] = {}

    class _Session:
        def approve_clarification(self, **kwargs: object) -> None:
            seen.update(kwargs)

    _LIVE_ACTIONS["clarification/approve"](
        _Session(),  # type: ignore[arg-type]
        {"request_id": "R-1", "by": "A", "body_text": EDITED},
    )
    assert seen == {"request_id": "R-1", "by": "A", "body_text": EDITED}


def test_a_draft_composed_after_the_rewrite_is_shown_as_composed() -> None:
    """A later round's draft is a different message: the earlier rewrite must
    not be shown over it, even though it is the last rewrite in the audit."""
    at = datetime(2026, 10, 24, 10, 0, tzinfo=UTC)

    def event(kind: AuditEventType, minute: int, **detail: object) -> AuditEvent:
        return AuditEvent(request_id="R-1", event=kind, at=at.replace(minute=minute), detail=detail)

    rewrite = event(AuditEventType.CLARIFICATION_EDITED, 5, by="A", chars=4, body="Dear")
    request = SimpleNamespace(request_id="R-1")

    sent_as_rewritten = SimpleNamespace(audit=SimpleNamespace(events=[
        event(AuditEventType.CLARIFICATION_DRAFTED, 1), rewrite,
    ]))
    assert live_serialize._sent_clarification_text(sent_as_rewritten, request) == "Dear"  # type: ignore[arg-type]

    new_round = SimpleNamespace(audit=SimpleNamespace(events=[
        event(AuditEventType.CLARIFICATION_DRAFTED, 1), rewrite,
        event(AuditEventType.CLARIFICATION_DRAFTED, 9),
    ]))
    assert live_serialize._sent_clarification_text(new_round, request) is None  # type: ignore[arg-type]

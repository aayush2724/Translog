"""Manual review keeps the client conversation open.

From any MANUAL_REVIEW case the operator can send a real email to the client,
through the account's own Gmail sink and the client's thread, without resolving
the case, approving a quotation, or resuming rate search. A named operator is
required; the recipient and message are validated; an exact repeat is refused;
and the send is audited (operator, recipient, subject, length — never a secret).

Reuses the Goods Type hold harness to reach a genuine MANUAL_REVIEW via the
decline flow; the behaviour under test is cause-independent — it depends only on
the request being in MANUAL_REVIEW.
"""

from __future__ import annotations

import pytest
from tests.unit.test_goods_type_hold import (
    _build_session,
    _drive_to_validated,
    _hold_settings,
)
from tests.unit.test_live_browser_bridge import (
    QueueSpy,
    _forbid_demo_provider,
    _install_queue,
    _only,
)

from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.domain.workflow import RequestState
from translog_quote.interface.web import live_serialize
from translog_quote.interface.web.live_session import (
    CollectingAudit,
    LiveRequest,
    LiveSequenceError,
    LiveSession,
)
from translog_quote.pipeline.audit import AuditEventType


@pytest.fixture
def sink() -> CollectingEmailSink:
    return CollectingEmailSink()


def _held(
    sink: CollectingEmailSink, monkeypatch: pytest.MonkeyPatch
) -> tuple[LiveSession, LiveRequest, CollectingAudit, QueueSpy]:
    """A driven-to-VALIDATED, goods-type-held request (state VALIDATED)."""
    spy = QueueSpy()
    _install_queue(monkeypatch, spy)
    _forbid_demo_provider(monkeypatch)
    audit = CollectingAudit()
    session = _build_session(_hold_settings(catalog=()), sink, audit=audit)
    _drive_to_validated(session)
    request = _only(session)
    assert request.awaiting_goods_type is True
    return session, request, audit, spy


def _manual_review(
    sink: CollectingEmailSink, monkeypatch: pytest.MonkeyPatch
) -> tuple[LiveSession, LiveRequest, CollectingAudit, QueueSpy]:
    """The same request, declined into a genuine MANUAL_REVIEW."""
    session, request, audit, spy = _held(sink, monkeypatch)
    session.decline_goods_type(request.request_id, by="Dana")
    assert request.state is RequestState.MANUAL_REVIEW
    return session, request, audit, spy


def _manual_emails(audit: CollectingAudit) -> list[dict[str, object]]:
    return [
        dict(e.detail)
        for e in audit.events
        if e.event is AuditEventType.MANUAL_EMAIL_SENT
    ]


# --- availability -----------------------------------------------------------------


def test_the_detail_offers_the_manual_email_composer_for_a_manual_review_case(
    sink: CollectingEmailSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, request, _audit, _spy = _manual_review(sink, monkeypatch)

    info = live_serialize.request_detail(session, request)["manual_email"]
    assert info is not None
    assert info["to"] == request.client_address
    assert info["default_subject"].lower().startswith("re:")
    assert info["sent"] == 0


def test_no_manual_email_composer_before_manual_review(
    sink: CollectingEmailSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, request, _audit, _spy = _held(sink, monkeypatch)  # still VALIDATED (held)
    assert live_serialize.request_detail(session, request)["manual_email"] is None


# --- a successful send -------------------------------------------------------------


def test_a_manual_review_case_emails_the_client_in_thread_and_audits_it(
    sink: CollectingEmailSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, request, audit, spy = _manual_review(sink, monkeypatch)
    before = len(sink.sent)
    message = "We need the gross weight per package to price this."

    session.send_manual_email(
        request.request_id, by="Dana", subject="Re: your enquiry", body=message
    )

    assert len(sink.sent) == before + 1
    msg = sink.sent[-1]
    assert msg.to_address == request.client_address  # the known client, not operator input
    assert msg.subject == "Re: your enquiry"
    assert msg.body_text == message
    assert msg.in_reply_to == request.last_message_id  # threaded on the client's message

    # The case is untouched: still open, nothing searched, nothing resolved.
    assert request.state is RequestState.MANUAL_REVIEW
    assert spy.enqueued == []
    assert request.resolved_by is None

    sent = _manual_emails(audit)
    assert sent == [
        {
            "by": "Dana",
            "to": request.client_address,
            "subject": "Re: your enquiry",
            "chars": len(message),
        }
    ]
    # The composer now reports the send.
    assert live_serialize.request_detail(session, request)["manual_email"]["sent"] == 1


# --- validation --------------------------------------------------------------------


def test_an_unnamed_operator_cannot_send(
    sink: CollectingEmailSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, request, _audit, _spy = _manual_review(sink, monkeypatch)
    with pytest.raises(LiveSequenceError, match="named person"):
        session.send_manual_email(request.request_id, by="  ", subject="Re: x", body="hello")


def test_a_manual_email_is_refused_outside_manual_review(
    sink: CollectingEmailSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, request, _audit, _spy = _held(sink, monkeypatch)  # VALIDATED, not manual review
    before = len(sink.sent)
    with pytest.raises(LiveSequenceError, match="not in manual review"):
        session.send_manual_email(request.request_id, by="Dana", subject="Re: x", body="hello")
    assert len(sink.sent) == before


def test_an_empty_subject_or_body_is_refused(
    sink: CollectingEmailSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, request, _audit, _spy = _manual_review(sink, monkeypatch)
    with pytest.raises(LiveSequenceError, match="needs a subject"):
        session.send_manual_email(request.request_id, by="Dana", subject="   ", body="hello")
    with pytest.raises(LiveSequenceError, match="needs a message"):
        session.send_manual_email(request.request_id, by="Dana", subject="Re: x", body="   ")


def test_a_request_without_a_client_address_cannot_be_emailed(
    sink: CollectingEmailSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, request, _audit, _spy = _manual_review(sink, monkeypatch)
    request.client_address = ""  # nothing to send to
    before = len(sink.sent)
    with pytest.raises(LiveSequenceError, match="no valid"):
        session.send_manual_email(request.request_id, by="Dana", subject="Re: x", body="hello")
    assert len(sink.sent) == before


# --- duplicate-send protection -----------------------------------------------------


def test_an_exact_repeat_is_refused_but_a_different_follow_up_sends(
    sink: CollectingEmailSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, request, _audit, _spy = _manual_review(sink, monkeypatch)
    before = len(sink.sent)

    session.send_manual_email(request.request_id, by="Dana", subject="Re: x", body="same text")
    with pytest.raises(LiveSequenceError, match="just sent"):
        session.send_manual_email(request.request_id, by="Dana", subject="Re: x", body="same text")
    # A genuinely different message is not blocked.
    session.send_manual_email(
        request.request_id, by="Dana", subject="Re: x", body="a different update"
    )

    assert len(sink.sent) == before + 2  # the repeat did not send


# --- sending is inert on the workflow ----------------------------------------------


def test_sending_does_not_resolve_approve_or_search_and_resolution_still_works(
    sink: CollectingEmailSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, request, _audit, spy = _manual_review(sink, monkeypatch)
    session.send_manual_email(request.request_id, by="Dana", subject="Re: x", body="an update")
    session.poll()  # a manual email must not have re-armed any automation

    assert request.state is RequestState.MANUAL_REVIEW
    assert spy.enqueued == []
    assert request.quotation_sent is False

    # The existing manual-review resolution still closes the case normally.
    session.resolve_manual_review(request.request_id, by="Dana", note="Handled by phone.")
    assert request.state is RequestState.RESOLVED

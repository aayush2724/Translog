"""An automatic client email that cannot be sent no longer wedges the mailbox.

Two sends happen on their own, mid-turn, after the message was already
extracted (a paid model call) and before anything of the turn is persisted: the
extraction-failure notice and the non-answer reminder. A Gmail failure on either
used to escape `LiveSession.poll`. The message stayed unrecorded and sorted
first, so every poll re-extracted it (paid), failed again, and never reached the
newer mail, the rate searches or the watermark behind it — the same cost-drain
shape as the 2026-09-23 OpenRouter incident.

The send failure is now translated into `OutboundUnavailable` at those two send
sites and isolated to the one message, exactly like `ExtractionUnavailable`:
left unrecorded (the watermark holds at it) and held for `OUTBOUND_RETRY_AFTER`
so its extraction is not paid for again on every poll.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from tests.unit.test_clarification_loop import (
    REQ,
    _followup_workflow,
    approve,
    complete,
    email,
    workflow,
)
from tests.unit.test_end_to_end_regressions import TODAY, _email, _extraction
from tests.unit.test_gmail_thread import StubSource
from tests.unit.test_live_browser_bridge import QueueSpy, _settings
from tests.unit.test_reply_gate_and_extraction_isolation import (
    SHIP,
    MovableClock,
    ProviderExtractor,
    _committed,
    _ops_browser,
    spy,  # noqa: F401 - pytest fixture
)

from translog_quote.adapters.store import InMemoryStore
from translog_quote.config import Settings, WebCargoMode
from translog_quote.domain.email import OutboundMessage
from translog_quote.domain.extraction import ExtractedValue, ExtractionResult
from translog_quote.domain.workflow import RequestState
from translog_quote.errors import ContractViolation, OutboundUnavailable, TransientFailure
from translog_quote.interface.web.live_session import OUTBOUND_RETRY_AFTER, LiveSession
from translog_quote.pipeline.audit import AuditEventType


class FlakySink:
    """A mail sink that raises what it is told to, until told otherwise."""

    def __init__(self, fail: Exception | None = None) -> None:
        self.fail = fail
        self.sent: list[OutboundMessage] = []
        self.attempts = 0

    def send(self, message: OutboundMessage) -> None:
        self.attempts += 1
        if self.fail is not None:
            raise self.fail
        self.sent.append(message)


#: The model's answer could not be read — the path that sends the client the
#: automatic "we could not process your message" notice.
UNREADABLE = ContractViolation("model output did not match the extraction contract")
GMAIL_TIMEOUT = TransientFailure("Gmail send timed out after 30s")

BAD = _email(
    "<o-bad@c.example>",
    "Rate required - scanned form",
    "unreadable email",
    TODAY - timedelta(hours=3),
)
GOOD = _email(
    "<o-good@c.example>",
    "Rate required - Chennai to Singapore",
    "short enquiry",
    TODAY - timedelta(hours=1),
)


def _session(
    settings: Settings,
    *,
    sink: FlakySink,
    extractor: ProviderExtractor,
    source: object,
    durable: InMemoryStore | None = None,
    clock: MovableClock | None = None,
) -> LiveSession:
    return LiveSession(
        settings,
        source=source,  # type: ignore[arg-type]
        sink=sink,  # type: ignore[arg-type]
        extractor=extractor,  # type: ignore[arg-type]
        durable=durable,
        clock=clock or MovableClock(TODAY),
    )


def _outbound_events(session: LiveSession) -> list[dict[str, object]]:
    return [
        dict(e.detail)
        for e in session.audit.events
        if e.event is AuditEventType.OUTBOUND_UNAVAILABLE
    ]


def test_an_unreadable_email_routes_to_manual_review_without_sending(
    spy: QueueSpy,  # noqa: F811
) -> None:
    """Extraction failure goes straight to MANUAL_REVIEW; no send is attempted."""
    extractor = ProviderExtractor(
        {"unreadable email": UNREADABLE, "short enquiry": _extraction(ship_date=SHIP)}
    )
    durable = InMemoryStore()
    sink = FlakySink(fail=GMAIL_TIMEOUT)
    session = _session(
        _settings(WebCargoMode.BROWSER),
        sink=sink,
        extractor=extractor,
        source=StubSource(BAD, GOOD),
        durable=durable,
    )

    session.poll()

    assert extractor.calls == ["unreadable email", "short enquiry"]
    assert _committed(durable, BAD.message_id), "extraction failure is committed as MANUAL_REVIEW"
    assert sink.attempts == 0, "no send attempted for extraction failure"
    good_requests = [r for r in session.requests.values()
                     if r.enquiry is not None and r.enquiry.message_id == GOOD.message_id]
    assert len(good_requests) == 1
    assert good_requests[0].state is RequestState.VALIDATED
    assert len(spy.enqueued) == 1


def test_an_unreadable_email_is_committed_so_extraction_is_not_repeated(
    spy: QueueSpy,  # noqa: F811
) -> None:
    """Extraction failure is committed on first poll; subsequent polls skip it."""
    extractor = ProviderExtractor({"unreadable email": UNREADABLE})
    durable = InMemoryStore()
    session = _session(
        _settings(WebCargoMode.BROWSER),
        sink=FlakySink(),
        extractor=extractor,
        source=StubSource(BAD),
        durable=durable,
    )

    session.poll()
    session.poll()
    session.poll()

    assert extractor.calls == ["unreadable email"], "one paid call, not one per poll"
    assert _committed(durable, BAD.message_id)


def test_the_watermark_advances_normally_for_extraction_failures(
    spy: QueueSpy,  # noqa: F811
) -> None:
    """In ops mode, the watermark advances past an extraction failure since it
    is committed (no outbound hold)."""
    extractor = ProviderExtractor(
        {"unreadable email": UNREADABLE, "short enquiry": _extraction(ship_date=SHIP)}
    )
    durable = InMemoryStore()
    session = _session(
        _ops_browser(),
        sink=FlakySink(),
        extractor=extractor,
        source=StubSource(BAD, GOOD),
        durable=durable,
    )

    session.poll()

    assert _committed(durable, BAD.message_id)
    assert _committed(durable, GOOD.message_id)
    assert session.demonstration.last_poll_watermark == GOOD.received_at


# --- the reminder send, and the operator send, at the workflow -----------------------------


def test_a_non_answer_persists_the_deadline_without_any_send() -> None:
    """A non-answer records the deadline for the sweep without attempting any send."""
    initial = complete(pcs=ExtractedValue[int].not_stated())
    wf, _, store = _followup_workflow(initial, ExtractionResult())
    wf.handle(REQ, email("no piece count", n=1))
    approve(wf)

    sink = FlakySink(fail=GMAIL_TIMEOUT)
    wf._sink = sink  # type: ignore[assignment]
    outcome = wf.handle(REQ, email("still checking, will send shortly", n=2))

    assert outcome.state is RequestState.CLARIFICATION_SENT
    assert sink.attempts == 0, "no send attempted for a non-answer"
    stored = store.get_request(REQ)
    assert stored is not None
    assert stored.clarification_followup_sent_at is not None, "deadline written for sweep"


def test_an_operator_approved_send_failure_is_unchanged() -> None:
    """The approval send is not wrapped: its failure reaches the operator as before."""
    wf, _ = workflow(complete(pcs=ExtractedValue[int].not_stated()))
    assert wf.handle(REQ, email("no piece count", n=1)).state is RequestState.NEEDS_INFO
    wf._sink = FlakySink(fail=GMAIL_TIMEOUT)  # type: ignore[assignment]

    with pytest.raises(TransientFailure):
        approve(wf)

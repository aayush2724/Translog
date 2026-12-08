"""M2-A: message visibility and deterministic safety foundations, at the live desk.

Synthetic mail, mocked services. Nothing here reaches Gmail, a model or
WebCargo, and nothing presses Approve on production.

- A customer writing after closure opens one linked successor (G5): visible,
  not counted, not priced, not sent, and never duplicated across polls,
  restarts or a crash between the two writes.
- An attachment-only first contact is visible for review, not counted, not
  extracted (G7/G15).
- The employee-response review runs while a rate job is in flight (G17), the
  rate search waits for a review that has not happened yet, and a person's
  approval re-reads the conversation and fails closed.
- Uncertain delivery stays uncertain: an unreadable reply cannot replace or
  resend a clarification whose delivery is unknown.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.unit.test_active_exit_paths import Inbox, _events, _live, _seed
from tests.unit.test_active_exit_paths import spy as spy  # noqa: F401  (fixture)
from tests.unit.test_automation_pause import _mock_settings
from tests.unit.test_end_to_end_regressions import TODAY, _email
from tests.unit.test_gmail_thread import (
    ENQUIRY,
    ENQUIRY_EXTRACTION,
    REPLY,
    REPLY_EXTRACTION,
    ScriptedExtractor,
    StubSource,
)
from tests.unit.test_live_browser_bridge import QueueSpy
from tests.unit.test_redis_backend import (  # noqa: F401
    IntermittentRedis,
    _draft_session,
    draft_redis,
)
from tests.unit.test_reply_gate_and_extraction_isolation import ProviderExtractor, _ops_browser
from tests.unit.test_web_live import APPROVER, GrowingSource, to_client

from translog_quote.adapters.clock import FixedClock
from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.adapters.store import InMemoryStore, JsonFileStore
from translog_quote.domain.conversation import Thread
from translog_quote.domain.conversation.employee_response import (
    REVIEW_PREFIX,
    blocks_automatic_delivery,
)
from translog_quote.domain.email import InboundFacts, RawEmail
from translog_quote.domain.email.facts import AttachmentInfo
from translog_quote.domain.workflow import QuotationRequest, RequestState
from translog_quote.errors import TransientFailure
from translog_quote.interface.web import live_serialize
from translog_quote.interface.web.live_session import LiveSequenceError, LiveSession
from translog_quote.pipeline.audit import AuditEvent, AuditEventType

QUOTED = "R-GMAIL-quoted"
QUOTED_ENQ = "<quoted-enq@client.example>"
SUCCESSOR = QUOTED + "~r1"
FUTURE = date(2026, 12, 1)
QUOTE_NOTE = REVIEW_PREFIX + "quotation found. Verify terms and customer decision."


def _reply(mid: str, body: str, *, parent: str = QUOTED_ENQ, minutes: int = 30) -> RawEmail:
    return _email(mid, "Re: Rate", body, TODAY - timedelta(minutes=minutes), in_reply_to=parent)


def _ids(rows: Any) -> list[str]:
    return [r["request_id"] for r in rows]


# --- G5: reopening as a linked successor ------------------------------------------------


@pytest.mark.parametrize(
    "state",
    [
        RequestState.QUOTATION_SENT,
        RequestState.RESOLVED,
        RequestState.CLOSED_NO_RATES,
        RequestState.MAKER_REJECTED,
    ],
)
def test_a_reply_after_closure_opens_one_visible_uncounted_successor(
    state: RequestState, spy: QueueSpy
) -> None:
    durable = InMemoryStore()
    _seed(durable, QUOTED, state, ship_date=FUTURE, message_id=QUOTED_ENQ)
    inbox = Inbox()
    extractor = ProviderExtractor({})  # any model call raises
    session, sink = _live(_ops_browser(), durable, source=inbox, extractor=extractor)
    before = live_serialize.snapshot(session)["counts"]

    inbox.emails.append(_reply("<again@c.example>", "Please also include insurance and resend."))
    session.poll()
    session.poll()

    assert extractor.calls == []
    assert sink.sent == []
    assert spy.enqueued == []
    original = durable.get_request(QUOTED)
    successor = durable.get_request(SUCCESSOR)
    assert original is not None and original.state is state, "the original is untouched"
    assert successor is not None and successor.state is RequestState.MANUAL_REVIEW
    assert successor.client_address == original.client_address
    assert successor.record.origin == original.record.origin
    assert any(QUOTED in n and "<again@c.example>" in n for n in successor.manual_review_notes)
    assert [r.request_id for r in durable.all_requests()].count(SUCCESSOR) == 1
    assert not any("~r2" in r.request_id for r in durable.all_requests())

    snap = live_serialize.snapshot(session)
    assert SUCCESSOR in _ids(snap["requests"]), "a person sees the reopened conversation"
    [row] = [r for r in snap["requests"] if r["request_id"] == SUCCESSOR]
    assert row["reopened_from"] == QUOTED
    assert snap["counts"]["received"] == before["received"], "no second received enquiry"
    assert _events(session, QUOTED).count(AuditEventType.REPLY_NOT_ACCEPTED) == 1
    escalated = [
        e
        for e in session.audit.events
        if e.request_id == SUCCESSOR and e.event is AuditEventType.MANUAL_REVIEW_ESCALATED
    ]
    assert len(escalated) == 1 and escalated[0].detail["reopened_from"] == QUOTED
    assert "by" not in escalated[0].detail, "nobody decided anything"


def test_successors_survive_a_restart_on_the_json_store_without_duplicating(
    tmp_path: Path, spy: QueueSpy
) -> None:
    durable = JsonFileStore(tmp_path)
    _seed(durable, QUOTED, RequestState.QUOTATION_SENT, ship_date=FUTURE, message_id=QUOTED_ENQ)  # type: ignore[arg-type]
    again = _reply("<again@c.example>", "Can you resend the rate with insurance?")
    first, _ = _live(_ops_browser(), durable, source=Inbox(again))  # type: ignore[arg-type]
    first.poll()

    # A new process reads the same files; Gmail delivers the same message again
    # and then a second reply in the conversation.
    reloaded = JsonFileStore(tmp_path)
    more = _reply("<more@c.example>", "The pallets can be stacked.", parent="<again@c.example>")
    second, sink = _live(_ops_browser(), reloaded, source=Inbox(again, more))  # type: ignore[arg-type]
    second.poll()
    second.poll()

    ids = sorted(r.request_id for r in reloaded.all_requests())
    assert ids == [QUOTED, SUCCESSOR], "one successor across restart and redelivery"
    thread = next(t for t in reloaded.all_threads() if t.request_id == SUCCESSOR)
    assert thread.message_ids == ("<again@c.example>", "<more@c.example>")
    assert "<more@c.example>" in {m.message_id for m in second.requests[SUCCESSOR].late_messages}
    assert sink.sent == []


def test_a_crash_between_saving_the_successor_and_its_thread_does_not_duplicate(
    spy: QueueSpy,
) -> None:
    durable = InMemoryStore()
    _seed(durable, QUOTED, RequestState.QUOTATION_SENT, ship_date=FUTURE, message_id=QUOTED_ENQ)
    original = durable.get_request(QUOTED)
    assert original is not None
    # What a crash after save_request and before save_thread leaves behind.
    durable.save_request(
        QuotationRequest(
            request_id=SUCCESSOR,
            state=RequestState.MANUAL_REVIEW,
            record=original.record.model_copy(update={"request_id": SUCCESSOR}),
            client_address=original.client_address,
            manual_review_notes=(f"Reopened from {QUOTED}: ... (<again@c.example>).",),
        )
    )
    again = _reply("<again@c.example>", "Can you resend the rate with insurance?")
    session, _ = _live(_ops_browser(), durable, source=Inbox(again))
    session.poll()

    assert sorted(r.request_id for r in durable.all_requests()) == [QUOTED, SUCCESSOR]
    thread = next(t for t in durable.all_threads() if t.request_id == SUCCESSOR)
    assert thread.message_ids == ("<again@c.example>",)
    assert SUCCESSOR in session.requests, "the recovered successor is on the desk now"
    assert SUCCESSOR in _ids(live_serialize.snapshot(session)["requests"])


def test_acknowledgements_and_auto_replies_after_closure_do_not_reopen(spy: QueueSpy) -> None:
    class FactsInbox(Inbox):
        def facts_for(self, message_id: str) -> InboundFacts:
            return InboundFacts(auto_submitted=message_id == "<ooo@c.example>")

    durable = InMemoryStore()
    _seed(durable, QUOTED, RequestState.QUOTATION_SENT, ship_date=FUTURE, message_id=QUOTED_ENQ)
    inbox = FactsInbox(
        _reply("<thanks@c.example>", "Thanks, noted!", minutes=40),
        _reply("<ooo@c.example>", "I am out of the office until Monday.", minutes=35),
    )
    session, _ = _live(_ops_browser(), durable, source=inbox)
    session.poll()

    assert [r.request_id for r in durable.all_requests()] == [QUOTED]
    shown = {m.message_id for m in session.requests[QUOTED].late_messages}
    assert shown == {"<thanks@c.example>", "<ooo@c.example>"}, "shown on the original"


@pytest.mark.parametrize(
    "headers",
    [{"auto_submitted": False}, {"auto_submitted": True}],
    ids=["plain", "auto-reply-marker"],
)
def test_facts_never_exclude_a_first_contact_rfq_with_text(
    headers: dict[str, bool], spy: QueueSpy
) -> None:
    """Even a (mis)marked auto-reply that states a shipment is read as before."""
    from tests.unit.test_reply_gate_and_extraction_isolation import SHIP, _extraction

    body = "Please quote BOM-FRA 300 kg general cargo."
    rfq = _email("<rfq@c.example>", "Rate required", body, TODAY - timedelta(minutes=10))

    class FactsInbox(Inbox):
        def facts_for(self, message_id: str) -> InboundFacts:
            return InboundFacts(auto_submitted=headers["auto_submitted"])

    extractor = ProviderExtractor({body: _extraction(ship_date=SHIP)})
    session, _ = _live(_ops_browser(), InMemoryStore(), source=FactsInbox(rfq), extractor=extractor)
    session.poll()
    assert extractor.calls == [body]
    [request] = session.requests.values()
    assert live_serialize.counts_as_enquiry(request)


def test_a_new_shipment_in_a_closed_thread_is_new_business_not_a_successor(
    spy: QueueSpy,
) -> None:
    from tests.unit.test_reply_gate_and_extraction_isolation import SHIP, _extraction

    durable = InMemoryStore()
    _seed(durable, QUOTED, RequestState.QUOTATION_SENT, ship_date=FUTURE, message_id=QUOTED_ENQ)
    body = "Please quote a new shipment: DEL-LHR 200 kg, 3 cartons of textiles."
    extractor = ProviderExtractor({body: _extraction(ship_date=SHIP)})
    session, _ = _live(
        _ops_browser(), durable, source=Inbox(_reply("<new@c.example>", body)), extractor=extractor
    )
    session.poll()

    assert not any("~r" in r for r in session.requests)
    assert len(session.requests) == 2
    new = next(r for r in session.requests.values() if r.request_id != QUOTED)
    assert live_serialize.counts_as_enquiry(new)


# --- G7/G15: attachment-only mail -------------------------------------------------------


def test_an_attachment_only_first_contact_is_listed_for_review_and_not_counted(
    spy: QueueSpy,
) -> None:
    pdf = _email("<pdf@c.example>", "Shipment", "", TODAY - timedelta(minutes=20))

    class PdfInbox(Inbox):
        def facts_for(self, message_id: str) -> InboundFacts:
            return InboundFacts(
                attachments=(AttachmentInfo("rfq.pdf", "application/pdf", 51200, "unsupported"),)
            )

    durable = InMemoryStore()
    extractor = ProviderExtractor({})
    session, sink = _live(_ops_browser(), durable, source=PdfInbox(pdf), extractor=extractor)
    session.poll()

    assert extractor.calls == []
    [request] = session.requests.values()
    assert request.state is RequestState.MANUAL_REVIEW
    assert any("rfq.pdf" in n for n in request.manual_review_notes)
    snap = live_serialize.snapshot(session)
    [row] = snap["requests"]
    assert row["intent_review_required"] is True
    assert snap["counts"]["received"] == 0, "visible, but not a received enquiry yet"
    assert sink.sent == [] and spy.enqueued == []
    assert durable.get_request(request.request_id) is not None, "durable across restarts"


# --- G17: the review is independent of pricing, and approval re-reads --------------------


class ReviewingInbox(Inbox):
    """A mailbox offering the conversation review, scripted per call."""

    def __init__(self, *emails: RawEmail, note: str | None = None) -> None:
        super().__init__(*emails)
        self.note = note
        self.fail = False
        self.mailbox_revision = "1"
        self.reviews: list[str] = []

    def enquiry_thread(self, mid: str) -> str:
        return "thread"

    def find_sent_reply_in_thread(self, *args: object, **kwargs: object) -> str | None:
        return None

    def review_conversation(self, thread_id: str, **kwargs: Any) -> str | None:
        if self.fail:
            raise TransientFailure("Gmail unavailable")
        self.reviews.append(str(kwargs["request_id"]))
        return self.note


def _received(session: LiveSession, request_id: str, mid: str) -> None:
    session.audit.record(
        AuditEvent(
            request_id=request_id,
            event=AuditEventType.EMAIL_RECEIVED,
            at=session._clock.now(),
            detail={"message_id": mid},
        )
    )


def test_the_review_runs_while_a_rate_job_is_in_flight(spy: QueueSpy) -> None:
    durable = InMemoryStore()
    _seed(durable, "R-V", RequestState.VALIDATED, ship_date=FUTURE, message_id="<v@c.example>")
    inbox = ReviewingInbox(note=QUOTE_NOTE)
    session, _ = _live(_ops_browser(), durable, source=inbox)
    _received(session, "R-V", "<v@c.example>")
    session.requests["R-V"].rate_job_id = "job-in-flight"

    session.poll()

    assert inbox.reviews == ["R-V"], "before M2-A a rate job skipped the review"
    assert blocks_automatic_delivery(session.requests["R-V"].manual_review_notes)


def test_rate_search_waits_for_requests_the_review_cap_has_not_reached(spy: QueueSpy) -> None:
    durable = InMemoryStore()
    ids = [f"R-V{n}" for n in range(5)]
    for n, rid in enumerate(ids):
        _seed(durable, rid, RequestState.VALIDATED, ship_date=FUTURE, message_id=f"<v{n}@c.ex>")
    inbox = ReviewingInbox()
    session, _ = _live(_ops_browser(), durable, source=inbox)
    for n, rid in enumerate(ids):
        _received(session, rid, f"<v{n}@c.ex>")

    session.poll()
    assert len(inbox.reviews) == 4, "at most four conversation reads per poll"
    priced = {rid for rid in ids if session.requests[rid].rate_job_id is not None}
    assert priced == set(inbox.reviews), "only conversations already read are priced"
    assert len(spy.enqueued) == 4

    session.poll()
    assert len(inbox.reviews) == 5
    [late] = set(ids) - priced
    assert session.requests[late].rate_job_id is not None, "priced once it was read"
    assert len(spy.enqueued) == 5


def test_a_failed_review_holds_every_eligible_search(spy: QueueSpy) -> None:
    durable = InMemoryStore()
    _seed(durable, "R-V", RequestState.VALIDATED, ship_date=FUTURE, message_id="<v@c.example>")
    inbox = ReviewingInbox()
    inbox.fail = True
    session, _ = _live(_ops_browser(), durable, source=inbox)
    _received(session, "R-V", "<v@c.example>")

    session.poll()
    assert spy.enqueued == []
    inbox.fail = False
    session.poll()
    assert len(spy.enqueued) == 1


class ReviewingGrowingSource(GrowingSource):
    def __init__(self, *states: tuple[object, ...]) -> None:
        super().__init__(*states)
        self.note: str | None = None
        self.fail = False

    def enquiry_thread(self, mid: str) -> str:
        return "thread"

    def review_conversation(self, thread_id: str, **kwargs: Any) -> str | None:
        if self.fail:
            raise TransientFailure("Gmail unavailable")
        return self.note


def _at_the_quotation_gate() -> tuple[LiveSession, CollectingEmailSink, ReviewingGrowingSource]:
    sink = CollectingEmailSink()
    source = ReviewingGrowingSource((ENQUIRY,), (ENQUIRY, REPLY))
    session = LiveSession(
        _mock_settings(),
        source=source,  # type: ignore[arg-type]
        sink=sink,
        extractor=ScriptedExtractor(ENQUIRY_EXTRACTION, REPLY_EXTRACTION),
        clock=FixedClock(),
    )
    session.poll()
    session.approve_clarification(by=APPROVER)
    session.poll()
    return session, sink, source


def test_approval_rechecks_the_conversation_even_while_paused() -> None:
    session, sink, source = _at_the_quotation_gate()
    [request] = session.requests.values()
    assert request.packet is not None
    sent = len(to_client(sink))
    session.pause_automation(by="Dana", reason="checking")

    source.note = QUOTE_NOTE  # an employee quoted the customer meanwhile
    with pytest.raises(LiveSequenceError, match="already have quoted"):
        session.decide(request.request_id, choice="approve", by=APPROVER)
    assert len(to_client(sink)) == sent
    assert request.decision is None

    source.note = None  # the person checked: nothing was sent by a colleague
    session.decide(request.request_id, choice="approve", by=APPROVER)
    assert len(to_client(sink)) == sent + 1


def test_approval_fails_closed_when_the_conversation_cannot_be_read() -> None:
    session, sink, source = _at_the_quotation_gate()
    [request] = session.requests.values()
    sent = len(to_client(sink))
    source.fail = True
    with pytest.raises(LiveSequenceError, match="could not be checked"):
        session.decide(request.request_id, choice="approve", by=APPROVER)
    assert len(to_client(sink)) == sent
    assert request.decision is None


def test_a_decline_is_never_blocked_by_the_recheck() -> None:
    session, sink, source = _at_the_quotation_gate()
    [request] = session.requests.values()
    source.fail = True
    session.decide(request.request_id, choice="decline", by=APPROVER, reason="priced elsewhere")
    assert request.decision is not None


# --- note effects: one table -----------------------------------------------------------

NOTE_EFFECTS = [
    # note, blocks rate search / clarification approval / quotation approval, counted
    (QUOTE_NOTE, True, True),
    (
        REVIEW_PREFIX + "customer appears to accept pricing. Review quotation completion.",
        True,
        True,
    ),
    (
        REVIEW_PREFIX + "customer requested further pricing. Review the existing quotation.",
        True,
        True,
    ),
    (REVIEW_PREFIX + "quotations conflict: different prices were sent.", True, True),
    (REVIEW_PREFIX + "quotation-like message from a colleague address that failed.", True, True),
    (REVIEW_PREFIX + "clarification may already have been requested.", False, True),
    (REVIEW_PREFIX + "operational update found.", False, True),
    (REVIEW_PREFIX + "acknowledgement found. No quotation or completion established.", False, True),
    (
        REVIEW_PREFIX + "conversation history incomplete: the original enquiry is missing.",
        False,
        True,
    ),
    ("Quotation intent or original conversation requires review: attachments.", False, False),
    (
        "Quotation intent or original conversation requires review: reopened from R-0.",
        False,
        False,
    ),
]


@pytest.mark.parametrize(("note", "blocks", "counted"), NOTE_EFFECTS)
def test_what_each_review_note_does(note: str, blocks: bool, counted: bool) -> None:
    from translog_quote.interface.web.live_session import LiveRequest

    assert blocks_automatic_delivery((note,)) is blocks
    request = LiveRequest(
        request_id="R-1",
        client_address="c@c.example",
        state=RequestState.VALIDATED,
        record=_seeded_record(),
        validation=None,  # type: ignore[arg-type]
        enquiry=None,
    )
    request.manual_review_notes = (note,)
    assert live_serialize.counts_as_enquiry(request) is counted


def _seeded_record() -> Any:
    from tests.unit.test_end_to_end_regressions import _full_record

    return _full_record("R-1", ship_date=FUTURE)


# --- uncertain delivery -----------------------------------------------------------------


def test_an_unreadable_reply_cannot_resend_an_uncertain_clarification(
    draft_redis: IntermittentRedis,  # noqa: F811
) -> None:
    sink = CollectingEmailSink()
    first = _draft_session(sink=sink)
    first.poll()
    draft_redis.fail_finish = True
    with pytest.raises(RuntimeError):
        first.approve_clarification(by="Operator")
    assert len(sink.sent) == 1

    restarted = _draft_session(sink=sink)
    [request] = restarted.requests.values()
    assert request.clarification_delivery_uncertain
    blank = _email(
        "<blank@c.example>",
        "Re: " + (request.subject or ""),
        "",
        request.enquiry.received_at + timedelta(minutes=5),  # type: ignore[union-attr]
        in_reply_to=request.enquiry.message_id,  # type: ignore[union-attr]
    )
    restarted._source = StubSource(request.enquiry, blank)  # type: ignore[arg-type]
    restarted.poll()

    assert len(sink.sent) == 1, "nothing was sent again"
    assert request.clarification_delivery_uncertain, "still uncertain until Gmail is checked"
    with pytest.raises(LiveSequenceError, match="Check Gmail Sent"):
        restarted.approve_clarification(by="Operator")
    assert len(sink.sent) == 1


# --- unreadable replies on open requests ------------------------------------------------


def test_an_attachment_only_reply_to_a_clarification_goes_to_a_person() -> None:
    from tests.unit.test_clarification_loop import _followup_workflow

    from translog_quote.pipeline.inbound import InboundRouter  # noqa: F401

    workflow, store, router = _router_at(RequestState.CLARIFICATION_SENT, _followup_workflow)
    routed = router.route(_reply("<pdf@c.example>", ""))

    stored = store.get_request(QUOTED)
    assert stored is not None and stored.state is RequestState.MANUAL_REVIEW
    assert any("without readable text" in n for n in stored.manual_review_notes)
    assert routed.needs_manual_review and routed.updates_request


def test_an_attachment_only_reply_during_approval_keeps_the_state_and_a_saved_note() -> None:
    from tests.unit.test_clarification_loop import _followup_workflow

    _, store, router = _router_at(RequestState.PENDING_APPROVAL, _followup_workflow)
    routed = router.route(_reply("<pdf@c.example>", ""))

    stored = store.get_request(QUOTED)
    assert stored is not None and stored.state is RequestState.PENDING_APPROVAL
    assert any("without readable text" in n for n in stored.manual_review_notes)
    assert routed.ignored and routed.updates_request and routed.outcome is not None


def _router_at(state: RequestState, factory: Any) -> tuple[Any, InMemoryStore, Any]:
    from tests.unit.test_end_to_end_regressions import CLIENT, _full_record

    from translog_quote import bootstrap
    from translog_quote.config import Settings

    store = InMemoryStore()
    store.save_request(
        QuotationRequest(
            request_id=QUOTED,
            state=state,
            record=_full_record(QUOTED, ship_date=FUTURE),
            client_address=CLIENT,
        )
    )
    store.save_thread(Thread(request_id=QUOTED, message_ids=(QUOTED_ENQ,)))
    router = bootstrap.build_inbound_router(
        Settings(_env_file=None),  # type: ignore[call-arg]
        new_request_id=lambda e: "R-NEW",
        store=store,
        extractor=ProviderExtractor({}),  # type: ignore[arg-type]
        clock=FixedClock(),
    )
    return None, store, router


# --- the desk over HTTP, hostile header text, clarification approval ---------------------


def test_a_successor_opens_and_resolves_through_the_real_endpoints(spy: QueueSpy) -> None:
    import threading
    from urllib.parse import quote

    from tests.unit.test_web_live import call

    from translog_quote.interface.web.server import DemoServer

    durable = InMemoryStore()
    _seed(durable, QUOTED, RequestState.QUOTATION_SENT, ship_date=FUTURE, message_id=QUOTED_ENQ)
    inbox = Inbox(_reply("<again@c.example>", "Please resend with insurance."))
    settings = _ops_browser()
    session, sink = _live(settings, durable, source=inbox)
    session.poll()
    server = DemoServer(("127.0.0.1", 0), settings, live_session=session)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, payload = call(server, "GET", f"/api/live/state?request_id={quote(SUCCESSOR)}")
        assert status == 200
        selected: Any = payload["selected"]
        assert selected["request_id"] == SUCCESSOR
        assert selected["reopened_from"] == QUOTED
        status, payload = call(
            server,
            "POST",
            "/api/live/manual-review/resolve",
            {"request_id": SUCCESSOR, "by": "A. Operator", "note": "answered by phone"},
        )
        assert status == 200
        assert SUCCESSOR in _ids(payload["history"])
        assert durable.get_request(SUCCESSOR).state is RequestState.RESOLVED  # type: ignore[union-attr]
        assert durable.get_request(QUOTED).state is RequestState.QUOTATION_SENT  # type: ignore[union-attr]
        assert sink.sent == []
    finally:
        server.shutdown()
        server.server_close()


def test_hostile_header_text_is_bounded_and_cleaned_in_notes(spy: QueueSpy) -> None:
    hostile = "<" + "‮" + "x" * 10_000 + "\x07@evil.example>"
    reply = _email(
        "<orphan@c.example>",
        "Re: Shipment",
        "Any update on this?",
        TODAY - timedelta(minutes=5),
        in_reply_to=hostile,
    )
    from translog_quote.domain.extraction import ExtractionResult

    extractor = ProviderExtractor({"Any update on this?": ExtractionResult()})
    session, _ = _live(_ops_browser(), InMemoryStore(), source=Inbox(reply), extractor=extractor)
    session.poll()

    [request] = session.requests.values()
    [note] = request.manual_review_notes
    assert len(note) < 600
    assert "‮" not in note and "\x07" not in note
    assert "original conversation requires review" in note


@pytest.mark.parametrize(
    ("note", "fail", "match"),
    [
        (QUOTE_NOTE, False, "existing employee quotation"),
        (None, True, "could not be checked"),
    ],
)
def test_clarification_approval_rechecks_and_fails_closed(
    note: str | None, fail: bool, match: str
) -> None:
    sink = CollectingEmailSink()
    source = ReviewingGrowingSource((ENQUIRY,))
    session = LiveSession(
        _mock_settings(),
        source=source,  # type: ignore[arg-type]
        sink=sink,
        extractor=ScriptedExtractor(ENQUIRY_EXTRACTION),
        clock=FixedClock(),
    )
    session.poll()
    [request] = session.requests.values()
    assert request.awaiting_clarification_approval
    source.note, source.fail = note, fail

    with pytest.raises(LiveSequenceError, match=match):
        session.approve_clarification(by=APPROVER)
    assert to_client(sink) == []
    assert request.awaiting_clarification_approval

    source.note, source.fail = None, False
    session.approve_clarification(by=APPROVER)
    assert len(to_client(sink)) == 1

"""Synthetic booking instructions go to a person without a clarification."""

import pytest
from tests.unit.test_clarification_loop import REQ, complete
from tests.unit.test_sea_freight_scope import _email, _workflow

from translog_quote.domain.extraction import ExtractedValue
from translog_quote.domain.scope import booking_markers, booking_note
from translog_quote.domain.workflow import RequestState
from translog_quote.pipeline.audit import AuditEventType


@pytest.mark.parametrize(
    ("subject", "body", "label"),
    [
        ("Air shipment", "Please book on XY and provide AWB", "please book"),
        ("Shipment", "Kindly book this shipment", "please book"),
        ("Shipment", "Book on XY", "book on"),
        ("Shipment", "Please provide the AWB", "provide AWB"),
        ("Shipment", "Issue AWB today", "provide AWB"),
        ("Shipment", "Proceed with the shipment", "proceed with shipment"),
        ("Booking confirmation", "100 kg", "booking confirmation"),
        ("Fwd: BOOKING//AWB NO 999-12345678//BOM-SIN", "100 kg", "booking AWB number"),
        ("Rates", "Rates are valid, kindly confirm", "rate acceptance confirmation"),
        ("Lead no 100", "BUYING: 10\nSELLING: 12", "internal buying/selling margins"),
    ],
)
def test_specific_booking_instructions(subject: str, body: str, label: str) -> None:
    assert label in booking_markers(subject, body)


@pytest.mark.parametrize(
    "body",
    [
        "Please quote air freight BOM to SIN, 100 kg. Kindly confirm your best rate.",
        "Please confirm rates and space availability before we book.",
        "Previous AWB 999-12345678. Please quote a new shipment.",
        "Rates are valid until Friday. What is the new rate?",
        "Our buying team needs a quote for selling spare parts.",
        "Lead no 100: please quote air freight.",
        "Please quote booking rates for next month.",
        "Please send your AWB charges.",
    ],
)
def test_real_rfqs_are_left_in_scope(body: str) -> None:
    assert booking_markers("Air freight rate request", body) == ()


@pytest.mark.parametrize("incomplete", [False, True])
def test_booking_routes_to_manual_review_without_drafting(incomplete: bool) -> None:
    result = complete()
    if incomplete:
        result = complete(dimensions_in=ExtractedValue.not_stated())
    wf, sink, audit = _workflow(result)
    outcome = wf.handle(REQ, _email("Air shipment BOM-SIN 100kg", "Please book on XY"))
    assert outcome.state is RequestState.MANUAL_REVIEW
    assert outcome.clarification is None
    assert sink.sent == []
    assert outcome.escalation_notes == (booking_note(("please book", "book on")),)
    events = [e for e in audit.events if e.event is AuditEventType.MANUAL_REVIEW_ESCALATED]
    assert len(events) == 1
    assert events[0].detail["reason"] == "booking_or_confirmation"
    assert events[0].detail["markers"] == ["please book", "book on"]


def test_reply_in_accepted_thread_keeps_existing_handling() -> None:
    wf, _, _ = _workflow(complete(dimensions_in=ExtractedValue.not_stated()), complete())
    wf.handle(REQ, _email("Rate request", "Please quote air freight", n=1))
    wf.approve_clarification(REQ, by="synthetic.operator")
    outcome = wf.handle(
        REQ,
        _email(
            "Re: Rate request",
            "50x40x40 cm. Please book on XY.",
            n=2,
            reply_to="<sea1@clientco.example>",
        ),
    )
    assert outcome.state is RequestState.VALIDATED

"""A sea-freight enquiry is handed to a person, not quoted as air freight.

Reproduced from a live test (2026-10-20, P7): "Please quote ocean freight, 1 x
20ft FCL, Nhava Sheva to Jebel Ali, general cargo (furniture), 12 tonnes" went
through the air pipeline unchanged — the desk asked for carton dimensions and
airports, and the client's "20ft FCL, port to port" reply was asked again. The
desk quotes air only, so the first message now goes to MANUAL_REVIEW with
nothing drafted, sent or searched.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from tests.unit.test_clarification_loop import (
    REQ,
    ScriptedExtractor,
    _RecordingAudit,
    complete,
)

from translog_quote.adapters.clock import FixedClock
from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.adapters.store import InMemoryStore
from translog_quote.domain.email import RawEmail
from translog_quote.domain.extraction import ExtractedValue
from translog_quote.domain.scope import sea_freight_markers, sea_freight_note
from translog_quote.domain.workflow import RequestState
from translog_quote.pipeline import ClarificationWorkflow
from translog_quote.pipeline.audit import AuditEventType

P7_SUBJECT = "P7 Sea freight quote Nhava Sheva to Jebel Ali"
P7_BODY = (
    "Hi,\n\nPlease quote ocean freight, 1 x 20ft FCL, Nhava Sheva to Jebel Ali, "
    "general cargo (furniture), 12 tonnes, ready 30 October 2026.\n\nRegards,\nP7"
)


def _email(subject: str, body: str, *, n: int = 1, reply_to: str | None = None) -> RawEmail:
    return RawEmail(
        message_id=f"<sea{n}@clientco.example>",
        from_address="buyer@clientco.example",
        subject=subject,
        body_text=body,
        received_at=datetime(2026, 9, 1, 10, n, tzinfo=UTC),
        in_reply_to=reply_to,
        references=(reply_to,) if reply_to else (),
    )


def _workflow(*results):  # type: ignore[no-untyped-def]
    sink = CollectingEmailSink()
    audit = _RecordingAudit()
    wf = ClarificationWorkflow(
        extractor=ScriptedExtractor(*results),
        sink=sink,
        store=InMemoryStore(),
        clock=FixedClock(),
        audit=audit,
    )
    return wf, sink, audit


# --- the detector -------------------------------------------------------------


def test_the_live_p7_enquiry_is_recognised_as_sea_freight() -> None:
    markers = sea_freight_markers(P7_SUBJECT, P7_BODY)

    assert markers == ("sea freight", "ocean freight", "FCL", "container size")


@pytest.mark.parametrize(
    ("body", "label"),
    [
        ("1 x 40' HC container Chennai to Hamburg", "container size"),
        ("2 x 20GP Mundra to Felixstowe", "container size"),
        ("LCL shipment, 3 CBM", "LCL"),
        ("5 TEUs per month", "TEU"),
        ("port to port please", "port to port"),
        ("next vessel out of Nhava Sheva", "vessel"),
        ("please share the bill of lading draft", "bill of lading"),
        ("send it by sea", "by sea"),
    ],
)
def test_each_sea_term_is_recognised(body: str, label: str) -> None:
    assert label in sea_freight_markers("Rate request", body)


@pytest.mark.parametrize(
    "body",
    [
        # Ordinary air enquiries, including the desk's own vocabulary.
        "BOM to SIN, 120 kg, 3 x 60x40x40 cm, airport to airport",
        "Need air freight Delhi to Frankfurt, 330 lbs",
        # "airport-to-airport" contains "port-to-airport": never "port to port".
        "airport-to-airport, general cargo",
        # A sea term next to any air term is left alone: the desk can quote air.
        "Please quote both sea freight and air freight, DEL to DXB",
        "FCL is too slow, we need it by air",
        "1 x 20ft FCL or an AWB if air is cheaper",
    ],
)
def test_air_enquiries_and_mixed_ones_are_not_flagged(body: str) -> None:
    assert sea_freight_markers("Rate request", body) == ()


def test_a_dimension_in_feet_alone_is_not_a_container() -> None:
    assert sea_freight_markers("Rate request", "1 crate, 20 ft long, 900 kg, DEL-SIN") == ()


def test_the_note_names_the_terms_and_tells_the_operator_what_to_do() -> None:
    note = sea_freight_note(("FCL", "port to port"))

    assert "FCL, port to port" in note
    assert "air freight only" in note


# --- the workflow -------------------------------------------------------------


def test_a_sea_enquiry_goes_to_a_person_with_nothing_drafted_or_sent() -> None:
    wf, sink, audit = _workflow(complete())

    outcome = wf.handle(REQ, _email(P7_SUBJECT, P7_BODY))

    assert outcome.state is RequestState.MANUAL_REVIEW
    assert outcome.clarification is None
    assert sink.sent == []
    assert outcome.escalation_notes == (
        sea_freight_note(("sea freight", "ocean freight", "FCL", "container size")),
    )
    escalation = [e for e in audit.events if e.event is AuditEventType.MANUAL_REVIEW_ESCALATED]
    assert len(escalation) == 1
    assert escalation[0].detail["reason"] == "out_of_scope_sea_freight"
    assert escalation[0].detail["markers"] == [
        "sea freight",
        "ocean freight",
        "FCL",
        "container size",
    ]


def test_an_incomplete_sea_enquiry_is_not_asked_for_air_details() -> None:
    """The live failure: the desk asked a container shipper for carton sizes and
    airports. An incomplete sea enquiry is handed over, not clarified."""
    wf, sink, _ = _workflow(complete(dimensions_in=ExtractedValue.not_stated()))

    outcome = wf.handle(REQ, _email(P7_SUBJECT, P7_BODY))

    assert outcome.state is RequestState.MANUAL_REVIEW
    assert outcome.clarification is None
    assert sink.sent == []


def test_an_air_enquiry_is_unaffected() -> None:
    wf, _, audit = _workflow(complete())

    outcome = wf.handle(REQ, _email("Air freight rate", "BOM to SIN, 120 kg, airport to airport"))

    assert outcome.state is RequestState.VALIDATED
    assert all(e.event is not AuditEventType.MANUAL_REVIEW_ESCALATED for e in audit.events)


def test_a_reply_in_an_accepted_thread_is_never_re_scoped() -> None:
    """Scope is judged on first contact. A reply mentioning a port belongs to a
    thread the desk already took on, and is handled as the answer it is."""
    first = complete(dimensions_in=ExtractedValue.not_stated())
    wf, _, _ = _workflow(first, complete())
    wf.handle(REQ, _email("Rate request", "DEL to DXB, 200 kg", n=1))
    wf.approve_clarification(REQ, by="test.operator")

    outcome = wf.handle(
        REQ,
        _email(
            "Re: Rate request",
            "50x40x40 cm. Port to port is fine too.",
            n=2,
            reply_to="<sea1@clientco.example>",
        ),
    )

    assert outcome.state is RequestState.VALIDATED

"""No rates for implausible cargo goes to a person, not to the client.

Live 2026-10-19: E8 (300 kg-class density in 5 cm boxes) and E13 (a crate too
big for any freighter door) both carried a cargo plausibility warning, WebCargo
returned no rows for them, and each was closed with an automatic "unable to
quote" email — no person ever saw the warning that explained the empty result.

Now an empty search on a request with a cargo warning is handed to a person
(MANUAL_REVIEW, with a note), nothing is emailed, and the hand-over survives a
restart like the door-leg one. An empty search on plausible cargo still sends
the ordinary notice, and a warning never stops a search that did find rates.
"""

from __future__ import annotations

from typing import Any

import pytest
from tests.unit.test_door_leg_hand_over import (
    AIRPORT_RATES,
    ENQUIRY,
    SHIP,
    _client_mail,
    _completed,
    _run,
)
from tests.unit.test_end_to_end_regressions import _extraction
from tests.unit.test_gmail_thread import ScriptedExtractor, StubSource
from tests.unit.test_live_browser_bridge import QueueSpy, _forbid_demo_provider, _install_queue
from tests.unit.test_reply_gate_and_extraction_isolation import _ops_browser

from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.adapters.store import InMemoryStore
from translog_quote.domain.extraction import ExtractedValue, ExtractionResult
from translog_quote.domain.shipment import CargoDimensions
from translog_quote.domain.workflow import RequestState
from translog_quote.interface.web import live_serialize
from translog_quote.interface.web.live_session import IMPLAUSIBLE_NO_RATES_NOTE, LiveSession
from translog_quote.pipeline.audit import AuditEventType


def _implausible() -> ExtractionResult:
    """300 kg in three 2-inch (5.08 cm) boxes: ~762,797 kg/m³ — the live T3/E8 shape."""
    return _extraction(
        ship_date=SHIP,
        weight_kg=ExtractedValue[float].stated(300.0),
        dimensions_in=ExtractedValue[CargoDimensions].stated(
            CargoDimensions(length=2, width=2, height=2)
        ),
        pcs=ExtractedValue[int].stated(3),
    )


def _plausible() -> ExtractionResult:
    return _extraction(ship_date=SHIP)


def test_no_rates_for_implausible_cargo_goes_to_a_person_and_emails_nobody(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    durable = InMemoryStore()
    session, queue, sink, rid = _run(
        monkeypatch, _completed((), door=False), _implausible(), durable=durable
    )
    request = session.requests[rid]

    assert request.validation.warnings, "the cargo check flagged it"
    assert request.state is RequestState.MANUAL_REVIEW
    assert request.manual_review_notes == (IMPLAUSIBLE_NO_RATES_NOTE,)
    assert request.packet is None
    assert request.final_reply_sent is False
    assert _client_mail(sink) == [], "no 'unable to quote' email"
    assert len(queue.enqueued) == 1

    stored = durable.get_request(rid)
    assert stored is not None
    assert stored.state is RequestState.MANUAL_REVIEW
    assert stored.manual_review_notes == (IMPLAUSIBLE_NO_RATES_NOTE,)

    [event] = [
        e
        for e in session.audit.events  # type: ignore[union-attr]
        if e.request_id == rid and e.event is AuditEventType.MANUAL_REVIEW_ESCALATED
    ]
    assert event.detail["reason"] == "no_rates_with_cargo_warning"
    assert event.detail["returned"] == 0
    assert event.detail["warnings"] == ["CARGO_DENSITY_IMPOSSIBLE"]


def test_the_operator_sees_the_note_and_the_warning_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, _, _, rid = _run(monkeypatch, _completed((), door=False), _implausible())

    snap = live_serialize.snapshot(session)
    [row] = snap["requests"]  # type: ignore[misc]

    assert row["request_id"] == rid, "Active, not history"
    assert row["manual_review_notes"] == [IMPLAUSIBLE_NO_RATES_NOTE]
    assert row["cargo_warnings"] and "kg/m³" in row["cargo_warnings"][0]
    assert snap["history"] == []


def test_no_rates_for_plausible_cargo_routes_to_manual_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, _, sink, rid = _run(monkeypatch, _completed((), door=False), _plausible())
    request = session.requests[rid]

    assert request.validation.warnings == ()
    assert request.state is RequestState.MANUAL_REVIEW
    assert len(_client_mail(sink)) == 0, "no automatic email; operator handles it"


def test_a_warning_never_stops_a_search_that_found_rates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, _, sink, rid = _run(monkeypatch, _completed(AIRPORT_RATES, door=False), _implausible())
    request = session.requests[rid]

    assert request.validation.warnings
    assert request.state is RequestState.RATE_SELECTED
    assert request.packet is not None, "the approval card is built as normal"
    assert _client_mail(sink) == []


def test_the_hand_over_survives_a_restart_without_searching_or_emailing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = QueueSpy(fetch_returns=_completed((), door=False))
    _install_queue(monkeypatch, queue)
    _forbid_demo_provider(monkeypatch)
    settings = _ops_browser()
    durable = InMemoryStore()
    sinks = [CollectingEmailSink(), CollectingEmailSink()]

    def session(sink: CollectingEmailSink, extractor: Any) -> LiveSession:
        return LiveSession(
            settings,
            source=StubSource(ENQUIRY),  # type: ignore[arg-type]
            sink=sink,
            extractor=extractor,
            durable=durable,
        )

    first = session(sinks[0], ScriptedExtractor(_implausible()))
    first.poll()
    first.poll()
    [rid] = first.requests
    assert first.requests[rid].state is RequestState.MANUAL_REVIEW

    second = session(sinks[1], ScriptedExtractor())  # any model call would fail
    second.poll()
    second.poll()

    restored = second.requests[rid]
    assert restored.state is RequestState.MANUAL_REVIEW
    assert restored.manual_review_notes == (IMPLAUSIBLE_NO_RATES_NOTE,)
    assert len(queue.enqueued) == 1, "not searched again after the restart"
    assert sinks[0].sent == [] and sinks[1].sent == [], "nobody emailed, before or after"

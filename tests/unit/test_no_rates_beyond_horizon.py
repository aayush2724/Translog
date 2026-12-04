"""An empty search for a date beyond WebCargo's listing horizon goes to a person.

Live 2026-10-23: every ready date 14+ days ahead (6 Nov, 10 Nov) returned zero
rows on three lanes — including BOM-DXB, which had 74 rates for 2 Nov — and the
desk emailed each client "unable to quote". That far out an empty result most
likely means "not listed yet", so the request is handed to a person and nobody
is emailed. Inside the horizon an empty search is still a genuine "no rates".
"""

from __future__ import annotations

from datetime import date

import pytest
from tests.unit.test_door_leg_hand_over import _client_mail, _completed, _run
from tests.unit.test_end_to_end_regressions import _extraction

from translog_quote.adapters.store import InMemoryStore
from translog_quote.domain.extraction import ExtractedValue
from translog_quote.domain.workflow import RequestState
from translog_quote.pipeline.audit import AuditEventType

# The session clock is 2026-09-23 (test_end_to_end_regressions.TODAY).
BEYOND = date(2026, 10, 20)  # 27 days ahead
AT_HORIZON = date(2026, 10, 6)  # 13 days ahead: still searched and notified


def test_no_rates_beyond_the_horizon_goes_to_a_person_and_emails_nobody(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    durable = InMemoryStore()
    session, _, sink, rid = _run(
        monkeypatch,
        _completed((), door=False),
        _extraction(ship_date=ExtractedValue[date].stated(BEYOND)),
        durable=durable,
    )
    request = session.requests[rid]

    assert request.state is RequestState.MANUAL_REVIEW
    [note] = request.manual_review_notes
    assert "20 Oct 2026, 27 days ahead" in note
    assert "No 'unable to quote' email was sent" in note
    assert _client_mail(sink) == []

    stored = durable.get_request(rid)
    assert stored is not None
    assert stored.state is RequestState.MANUAL_REVIEW
    assert stored.manual_review_notes == (note,)

    [event] = [
        e
        for e in session.audit.events  # type: ignore[union-attr]
        if e.request_id == rid and e.event is AuditEventType.MANUAL_REVIEW_ESCALATED
    ]
    assert event.detail["reason"] == "no_rates_beyond_search_horizon"
    assert event.detail["days_ahead"] == 27
    assert event.detail["returned"] == 0


def test_no_rates_inside_the_horizon_routes_to_manual_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, _, sink, rid = _run(
        monkeypatch,
        _completed((), door=False),
        _extraction(ship_date=ExtractedValue[date].stated(AT_HORIZON)),
    )

    assert session.requests[rid].state is RequestState.MANUAL_REVIEW
    assert len(_client_mail(sink)) == 0, "no automatic email; operator handles it"

"""Received counts every distinct genuine enquiry the pipeline accepted, once.

A first contact that gives only a ship date, or only a value judged invalid, leaves the
canonical record empty but is still an enquiry awaiting clarification: it is on the desk,
so it must be in the totals. Replies, duplicates, unreadable mail, holds for a person and
mail with no shipment content must not raise Received. The totals and the lists read the
same rule, and Received = Pending + Quoted + Closed always.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pytest
from tests.unit.test_active_exit_paths import StubSource, _live
from tests.unit.test_end_to_end_regressions import TODAY, _email, _extraction
from tests.unit.test_live_browser_bridge import QueueSpy, _forbid_demo_provider, _install_queue
from tests.unit.test_reply_gate_and_extraction_isolation import ProviderExtractor, _ops_browser

from translog_quote.adapters.store import InMemoryStore
from translog_quote.domain.extraction import ExtractedValue, ExtractionResult
from translog_quote.domain.workflow import RequestState
from translog_quote.errors import ContractViolation
from translog_quote.interface.web import live_serialize

SHIP = TODAY.date() + timedelta(days=5)
ENQUIRY = _email("<enq@c.example>", "Rate request", "enquiry", TODAY - timedelta(hours=2))


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_queue(monkeypatch, QueueSpy())
    _forbid_demo_provider(monkeypatch)


def _desk(*emails: Any, answers: dict[str, Any] | None = None) -> Any:
    extractor = ProviderExtractor(answers or {"enquiry": _extraction()})
    session, _ = _live(
        _ops_browser(), InMemoryStore(), source=StubSource(*emails), extractor=extractor
    )
    session.poll()
    return session


def _snap(session: Any) -> Any:
    return live_serialize.snapshot(session, now=TODAY)


def _assert_consistent(snap: Any) -> None:
    counts = snap["counts"]
    assert counts["received"] == counts["pending"] + counts["quoted"] + counts["closed"]
    listed = [r for r in snap["requests"] if r["counted"]]
    assert counts["received"] == len(listed), "the tiles and the list count the same requests"
    assert all(r["is_enquiry"] for r in listed), "a counted request is listed as an enquiry"


@pytest.mark.parametrize(
    "result",
    [
        ExtractionResult(ship_date=ExtractedValue[date].stated(SHIP)),
        ExtractionResult(weight_kg=ExtractedValue[float].invalid(note="zero weight")),
        ExtractionResult(pcs=ExtractedValue[int].stated(3)),
        ExtractionResult(origin=ExtractedValue[str].stated("Zzqx Nowhereville")),
    ],
    ids=["ship_date_only", "invalid_value_only", "one_field", "unresolvable_place"],
)
def test_an_incomplete_enquiry_awaiting_clarification_is_received(result: Any) -> None:
    snap = _snap(_desk(ENQUIRY, answers={"enquiry": result}))
    assert [r["status"]["state"] for r in snap["requests"]] == ["needs_info"]
    assert snap["counts"]["received"] == 1 and snap["counts"]["pending"] == 1
    _assert_consistent(snap)


def test_a_manual_review_enquiry_is_received() -> None:
    session = _desk(
        ENQUIRY, answers={"enquiry": ExtractionResult(ship_date=ExtractedValue[date].stated(SHIP))}
    )
    request = next(iter(session.requests.values()))
    request.state = RequestState.MANUAL_REVIEW  # escalated after clarification rounds
    snap = _snap(session)
    assert snap["counts"]["received"] == 1 and snap["counts"]["pending"] == 1
    _assert_consistent(snap)


def test_the_fact_comes_from_the_audit_so_it_survives_a_restart() -> None:
    session = _desk(
        ENQUIRY, answers={"enquiry": ExtractionResult(ship_date=ExtractedValue[date].stated(SHIP))}
    )
    request = next(iter(session.requests.values()))
    request.pipeline_accepted = False  # a restored request has no in-memory mark
    assert _snap(session)["counts"]["received"] == 1


def test_mail_the_pipeline_did_not_accept_is_not_received() -> None:
    nothing = _snap(_desk(ENQUIRY, answers={"enquiry": ExtractionResult()}))
    assert nothing["requests"] == [] and nothing["counts"]["received"] == 0
    ambiguous = ExtractionResult(weight_kg=ExtractedValue[float].ambiguous(note="500 or 600"))
    assert _snap(_desk(ENQUIRY, answers={"enquiry": ambiguous}))["counts"]["received"] == 0
    unreadable = _snap(_desk(ENQUIRY, answers={"enquiry": ContractViolation("malformed")}))
    assert [r["status"]["state"] for r in unreadable["requests"]] == ["manual_review"]
    assert unreadable["counts"]["received"] == 0, (
        "unreadable mail is listed but never invented as an enquiry"
    )
    _assert_consistent(unreadable)


def test_a_hold_for_a_person_stays_out_even_when_something_was_merged() -> None:
    session = _desk(
        ENQUIRY, answers={"enquiry": ExtractionResult(ship_date=ExtractedValue[date].stated(SHIP))}
    )
    request = next(iter(session.requests.values()))
    request.manual_review_notes = ("Quotation intent or original conversation requires review.",)
    snap = _snap(session)
    assert snap["counts"]["received"] == 0
    _assert_consistent(snap)


def test_a_reply_and_a_duplicate_do_not_raise_received() -> None:
    reply = _email(
        "<reply@c.example>",
        "Re: Rate request",
        "reply",
        TODAY - timedelta(hours=1),
        in_reply_to=ENQUIRY.message_id,
    )
    snap = _snap(
        _desk(
            ENQUIRY,
            ENQUIRY,  # the same message delivered twice
            reply,
            answers={
                "enquiry": _extraction(),
                "reply": ExtractionResult(pcs=ExtractedValue[int].stated(4)),
            },
        )
    )
    assert len(snap["requests"]) == 1 and snap["counts"]["received"] == 1
    _assert_consistent(snap)


def test_two_distinct_enquiries_are_two() -> None:
    other = _email("<enq2@c.example>", "Another rate request", "second", TODAY - timedelta(hours=1))
    answers = {
        "enquiry": ExtractionResult(ship_date=ExtractedValue[date].stated(SHIP)),
        "second": _extraction(),
    }
    snap = _snap(_desk(ENQUIRY, other, answers=answers))
    assert snap["counts"]["received"] == 2
    _assert_consistent(snap)

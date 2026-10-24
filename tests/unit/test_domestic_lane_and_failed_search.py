"""Domestic Indian lanes and request-specific search failures go to a person.

Live 2026-10-24: Delhi (DEL) to Mumbai (BOM) twice failed in WebCargo with
"could not reach the Full list view" and the request sat at VALIDATED with a raw
`translog_quote.errors.taxonomy.ContractViolation: ...` message and no dashboard
action that could move it. A domestic lane is now handed to a person before any
search; a failure that belongs to the request is handed over after it; a
session/login failure still stays visible and is retried.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from tests.unit.test_live_browser_bridge import QueueSpy, _install_queue
from tests.unit.test_location_clarification import (
    _ScriptedExtractor,
    _seed_validated,
    _session,
    _Source,
    browser,  # noqa: F401 - fixture
)

from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.config import Settings
from translog_quote.domain.scope import domestic_note, is_domestic_india
from translog_quote.domain.workflow import RequestState
from translog_quote.interface.jobs import JobState, JobStatus
from translog_quote.interface.web.live_session import _plain_failure


@pytest.mark.parametrize(
    ("origin", "destination", "domestic"),
    [
        ("DEL", "BOM", True),
        ("BLR", "CCU", True),
        ("DEL", "DXB", False),
        ("SIN", "BOM", False),
        ("DEL", "DEL", False),  # same airport is asked about separately
        (None, "BOM", False),
    ],
)
def test_domestic_india_is_both_ends_indian(
    origin: str | None, destination: str | None, domestic: bool
) -> None:
    assert is_domestic_india(origin, destination) is domestic


def test_a_domestic_lane_is_handed_over_before_any_search(
    browser: Settings,  # noqa: F811 - pytest fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy = QueueSpy()
    _install_queue(monkeypatch, spy)
    sink = CollectingEmailSink()
    session = _session(browser, source=_Source(()), extractor=_ScriptedExtractor(), sink=sink)
    request = _seed_validated(session, origin="Delhi (DEL)", destination="Mumbai (BOM)")
    request.rate_job_id = None  # not yet enqueued
    # The seed's ship date is past on the real clock; a past date is asked
    # about first, so give this one a current date.
    request.record = request.record.model_copy(
        update={"ship_date": date.today() + timedelta(days=7)}
    )

    session.poll()

    assert request.state is RequestState.MANUAL_REVIEW
    assert request.manual_review_notes == (domestic_note("Delhi (DEL)", "Mumbai (BOM)"),)
    assert spy.enqueued == [], "never searched"
    assert sink.sent == []


def test_the_live_full_list_failure_goes_to_a_person(
    browser: Settings,  # noqa: F811 - pytest fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy = QueueSpy(
        fetch_returns=JobStatus(
            job_id="job-1",
            state=JobState.FAILED,
            result=None,
            error=(
                "translog_quote.errors.taxonomy.ContractViolation: could not reach the Full "
                "list view: {'ok': False, 'reason': 'accordion did not appear'}"
            ),
        )
    )
    _install_queue(monkeypatch, spy)
    session = _session(
        browser, source=_Source(()), extractor=_ScriptedExtractor(), sink=CollectingEmailSink()
    )
    request = _seed_validated(session, origin="Delhi (DEL)", destination="Dubai (DXB)")

    session.poll()

    assert request.state is RequestState.MANUAL_REVIEW
    [note] = request.manual_review_notes
    assert "could not reach the Full list view" in note
    assert "translog_quote.errors" not in note
    assert request.rate_failure is None


def test_a_session_failure_stays_visible_and_is_not_handed_over(
    browser: Settings,  # noqa: F811 - pytest fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy = QueueSpy(
        fetch_returns=JobStatus(
            job_id="job-1",
            state=JobState.FAILED,
            result=None,
            error="translog_quote.errors.taxonomy.SessionExpired: the WebCargo session ended",
        )
    )
    _install_queue(monkeypatch, spy)
    session = _session(
        browser, source=_Source(()), extractor=_ScriptedExtractor(), sink=CollectingEmailSink()
    )
    request = _seed_validated(session, origin="Delhi (DEL)", destination="Dubai (DXB)")

    session.poll()

    assert request.state is RequestState.VALIDATED
    assert request.rate_failure == "the WebCargo session ended"


@pytest.mark.parametrize(
    ("raw", "plain"),
    [
        ("translog_quote.errors.taxonomy.ContractViolation: page broke", "page broke"),
        ("PermanentFailure: WebCargo said no", "WebCargo said no"),
        (None, "the rate search failed"),
    ],
)
def test_the_error_class_prefix_is_removed(raw: str | None, plain: str) -> None:
    assert _plain_failure(raw) == plain


def test_the_domestic_check_is_live_webcargo_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """The simulated provider still prices a domestic lane in a local demo."""
    from datetime import UTC, datetime

    from tests.unit.test_door_leg_hand_over import ENQUIRY, _settings
    from tests.unit.test_end_to_end_regressions import _browser_session, _extraction
    from tests.unit.test_gmail_thread import ScriptedExtractor, StubSource

    from translog_quote import bootstrap
    from translog_quote.adapters.webcargo import MockWebCargoAdapter
    from translog_quote.config import WebCargoMode
    from translog_quote.domain.extraction import ExtractedValue
    from translog_quote.interface.web.live_session import LiveSession

    def _never(self: LiveSession, request: object) -> bool:
        raise AssertionError("domestic check ran outside browser mode")

    monkeypatch.setattr(LiveSession, "_hand_over_if_domestic", _never)
    monkeypatch.setattr(bootstrap, "build_demo_rate_provider", lambda: MockWebCargoAdapter())
    ship = datetime.now(UTC).date() + timedelta(days=7)
    session = _browser_session(
        _settings(WebCargoMode.MOCK),
        source=StubSource(ENQUIRY),
        extractor=ScriptedExtractor(
            _extraction(
                origin=ExtractedValue[str].stated("Delhi (DEL)"),
                destination=ExtractedValue[str].stated("Mumbai (BOM)"),
                ship_date=ExtractedValue[date].stated(ship),
            )
        ),
        sink=CollectingEmailSink(),
    )

    session.poll()
    session.poll()

    [request] = session.requests.values()
    assert request.state is not RequestState.MANUAL_REVIEW

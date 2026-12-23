"""Exception text never reaches the desk's logs (findings F1-F3).

Mailbox, Redis, routing and validation errors can quote client mail, model
output or connection details. Each site below logs only the exception's class;
the request still records what the person at the desk needs. A canary planted
in each exception must never appear in a captured log record or a traceback.
"""

from __future__ import annotations

import json
import logging
import threading
import traceback
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError
from tests.unit.test_live_browser_bridge import QueueSpy, _install_queue
from tests.unit.test_location_clarification import (
    _ScriptedExtractor,
    _seed_validated,
    _session,
    _Source,
    browser,  # noqa: F401 - fixture
)
from tests.unit.test_multi_account_session import (
    _multi_settings,
    offline_builders,  # noqa: F401 - autouse fixture
)

from translog_quote import bootstrap
from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.adapters.extraction.observer import parse_observations
from translog_quote.config import Settings
from translog_quote.errors import (
    ContractViolation,
    ExtractionUnavailable,
    OutboundUnavailable,
    TransientFailure,
    UnresolvedLocation,
)
from translog_quote.interface.web import multi_account_session as mas_module
from translog_quote.interface.web.live_poller import LivePoller
from translog_quote.interface.web.live_session import LiveSession
from translog_quote.interface.web.multi_account_session import MultiAccountSession

CANARY = "CANARY-f13-7d41c9"


def everything(caplog: pytest.LogCaptureFixture) -> str:
    """Every rendered message, argument, traceback and attribute of every record."""
    parts = [caplog.text]
    for r in caplog.records:
        parts.append(r.getMessage() + repr(r.args) + repr(r.__dict__))
        if r.exc_info:
            parts.append("".join(traceback.format_exception(*r.exc_info)))
    return "\n".join(parts)


def validation_error() -> ValidationError:
    try:
        TypeAdapter(int).validate_python(CANARY)
    except ValidationError as exc:
        assert CANARY in str(exc)  # the hazard is real: pydantic quotes its input
        return exc
    raise AssertionError("expected a ValidationError")


def browser_session(settings: Settings) -> LiveSession:
    return _session(
        settings, source=_Source(()), extractor=_ScriptedExtractor(), sink=CollectingEmailSink()
    )


# --- F1: mailbox polling -----------------------------------------------------------


@pytest.mark.parametrize("make", [lambda: RuntimeError(CANARY), validation_error])
def test_a_failed_mailbox_poll_logs_the_class_only(
    make: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _multi_settings(tmp_path, ("alpha", True), ("beta", True))
    ms = MultiAccountSession.build(settings)
    polled: list[str] = []
    error = make()

    def boom() -> None:
        raise error

    monkeypatch.setattr(ms.sessions["alpha"], "poll", boom)
    monkeypatch.setattr(ms.sessions["beta"], "poll", lambda: polled.append("beta"))

    with caplog.at_level(logging.DEBUG):
        ms.poll()

    assert polled == ["beta"]
    assert ms.sessions["alpha"].last_poll_error == type(error).__name__
    assert f"Mailbox poll failed for account alpha: {type(error).__name__}" in caplog.text
    assert CANARY not in everything(caplog)


def test_a_hosted_mailbox_that_cannot_start_logs_the_class_only(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _multi_settings(tmp_path, ("alpha", True))
    real = mas_module.LiveSession

    def build(settings: Settings, *, account: Any, **kw: Any) -> Any:
        if account.account_id == "hosted1":
            raise validation_error()
        return real(settings, account=account, **kw)

    monkeypatch.setattr(mas_module, "LiveSession", build)
    monkeypatch.setattr(
        bootstrap,
        "resolve_hosted_accounts",
        lambda *a, **k: [SimpleNamespace(account_id="hosted1")],
    )

    with caplog.at_level(logging.DEBUG):
        ms = MultiAccountSession.build(settings)

    assert set(ms.sessions) == {"alpha"}  # the slot is left out, never fatal
    assert "Hosted mailbox hosted1 was not started: ValidationError" in caplog.text
    assert CANARY not in everything(caplog)


class _BrokenSession:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0
        self.last_poll_error: str | None = None

    def poll(self) -> None:
        self.calls += 1
        raise self.error


@pytest.mark.parametrize("make", [lambda: TransientFailure(CANARY), validation_error])
def test_a_failed_background_poll_logs_the_class_only(
    make: Any, caplog: pytest.LogCaptureFixture
) -> None:
    broken = _BrokenSession(make())
    poller = LivePoller(broken, lock=threading.Lock(), interval_seconds=60)  # type: ignore[arg-type]

    with caplog.at_level(logging.DEBUG):
        assert poller.poll_once() is False
        assert poller.poll_once() is False  # the thread keeps polling

    name = type(broken.error).__name__
    assert broken.calls == 2
    assert broken.last_poll_error == name
    assert "Background mailbox poll 1 failed" in caplog.text and name in caplog.text
    assert CANARY not in everything(caplog)


# --- F3: rate search, held replies, shutdown ----------------------------------------


def test_a_failed_rate_search_keeps_the_detail_on_the_request_not_in_the_log(
    browser: Settings,  # noqa: F811 - fixture
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = browser_session(browser)
    request = _seed_validated(session, origin="Delhi (DEL)", destination="Dubai (DXB)")
    message = f"No airport could be resolved for {CANARY!r} without guessing."

    def run(*_a: Any, **_k: Any) -> Any:
        raise UnresolvedLocation(message)

    with caplog.at_level(logging.DEBUG):
        session._run_sync_rate_search(request, SimpleNamespace(run=run))  # type: ignore[arg-type]

    assert request.rate_failure == message  # the desk still sees why
    assert f"Rate search failed for {request.request_id}: UnresolvedLocation" in caplog.text
    assert CANARY not in everything(caplog)


def _ready_to_enqueue(session: LiveSession, monkeypatch: pytest.MonkeyPatch) -> Any:
    request = _seed_validated(session, origin="Delhi (DEL)", destination="Dubai (DXB)")
    request.rate_job_id = None
    monkeypatch.setattr(session, "_resolve_goods_type", lambda r: ("General Cargo", "rule"))
    return request


@pytest.mark.parametrize(
    "make", [validation_error, lambda: ContractViolation(CANARY), lambda: ValueError(CANARY)]
)
def test_an_invalid_rate_search_request_logs_the_class_only(
    make: Any,
    browser: Settings,  # noqa: F811 - fixture
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    spy = QueueSpy()
    _install_queue(monkeypatch, spy)
    session = browser_session(browser)
    request = _ready_to_enqueue(session, monkeypatch)
    error = make()

    def refuse(*_a: Any, **_k: Any) -> Any:
        raise error

    monkeypatch.setattr(LiveSession, "_job_request_from_record", staticmethod(refuse))
    with caplog.at_level(logging.DEBUG):
        session._advance_browser_rate_search(request)

    assert spy.enqueued == []
    assert request.rate_job_id is None
    assert request.rate_failure is not None
    assert request.rate_failure.startswith("Could not build the rate-search request")
    assert f"Rate-search request invalid for {request.request_id}: {type(error).__name__}" in (
        caplog.text
    )
    assert CANARY not in everything(caplog)


def test_a_redis_error_on_enqueue_logs_the_class_only(
    browser: Settings,  # noqa: F811 - fixture
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from redis.exceptions import ConnectionError as RedisConnectionError

    _install_queue(monkeypatch, QueueSpy(enqueue_returns=RedisConnectionError(CANARY)))
    session = browser_session(browser)
    request = _ready_to_enqueue(session, monkeypatch)

    with caplog.at_level(logging.DEBUG):
        session._advance_browser_rate_search(request)

    assert request.rate_job_id is None  # retried next poll
    assert request.rate_failure == "the rate-search queue is unavailable; retry shortly"
    assert "Could not enqueue rate search" in caplog.text and "ConnectionError" in caplog.text
    assert CANARY not in everything(caplog)


def test_a_redis_error_reading_a_job_logs_the_class_only(
    browser: Settings,  # noqa: F811 - fixture
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from redis.exceptions import ConnectionError as RedisConnectionError

    _install_queue(monkeypatch, QueueSpy(fetch_returns=RedisConnectionError(CANARY)))
    session = browser_session(browser)
    request = _seed_validated(session, origin="Delhi (DEL)", destination="Dubai (DXB)")
    request.rate_job_id = "job-1"

    with caplog.at_level(logging.DEBUG):
        session._advance_browser_rate_search(request)

    assert request.rate_job_id == "job-1"  # kept: the next poll reads it again
    assert request.rate_failure == "the rate-search queue is unavailable; retry shortly"
    assert "Could not read rate-search job" in caplog.text and "ConnectionError" in caplog.text
    assert CANARY not in everything(caplog)


def test_a_held_reply_ledger_failure_holds_the_checkpoint_and_logs_the_class_only(
    browser: Settings,  # noqa: F811 - fixture
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = browser_session(browser)
    # Operations mode with a usable ledger; the browser test session is neither.
    monkeypatch.setattr(LiveSession, "_held_ledger_available", property(lambda self: True))
    session._held = {"<m@example.test>": SimpleNamespace(first_seen=1, gmail_id="g1")}  # type: ignore[dict-item]

    def boom(_records: Any) -> None:
        raise RuntimeError(CANARY)

    monkeypatch.setattr(session._demonstration, "record_held_replies", boom)
    with caplog.at_level(logging.DEBUG):
        assert session._persist_held_replies() is False  # fail closed

    assert "Could not persist held replies (RuntimeError); watermark held" in caplog.text
    assert CANARY not in everything(caplog)


def test_a_collaborator_that_fails_to_close_logs_the_class_and_no_traceback(
    browser: Settings,  # noqa: F811 - fixture
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = browser_session(browser)
    closed: list[str] = []

    class Refuses:
        def close(self) -> None:
            try:
                raise ValueError(CANARY)
            except ValueError as inner:
                raise RuntimeError(CANARY) from inner

    class Closes:
        def close(self) -> None:
            closed.append("sink")

    session._source = Refuses()  # type: ignore[assignment]
    session._sink = Closes()  # type: ignore[assignment]
    with caplog.at_level(logging.DEBUG):
        session.close()  # shutdown never raises

    assert closed == ["sink"]  # the next collaborator is still closed
    assert "A collaborator refused to close cleanly: RuntimeError" in caplog.text
    assert all(r.exc_info is None for r in caplog.records)
    assert CANARY not in everything(caplog)


# --- F2: the conversation observer's contract violations ------------------------------


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (f"not json {CANARY}", "Observation output was not JSON"),
        (
            json.dumps({"observations": [{"unexpected": CANARY}]}),
            "An observation did not match the schema",
        ),
    ],
)
def test_an_observer_contract_violation_carries_no_model_output(content: str, message: str) -> None:
    with pytest.raises(ContractViolation) as raised:
        parse_observations(content, model_id="m")

    exc = raised.value
    assert str(exc) == message
    assert exc.__cause__ is None and exc.__context__ is None
    assert CANARY not in "".join(traceback.format_exception(exc))


def test_a_json_null_is_a_shape_violation_not_unreadable() -> None:
    with pytest.raises(ContractViolation, match="unexpected shape"):
        parse_observations("null", model_id="m")


# --- F3: quarantine, extraction and outbound holds ------------------------------------


def test_a_quarantine_write_failure_holds_the_watermark_and_logs_the_class_only(
    browser: Settings,  # noqa: F811 - fixture
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = browser_session(browser)
    session._source = SimpleNamespace(_unparseable_timestamps={"g1": None})  # type: ignore[assignment]

    def boom(_records: Any) -> None:
        raise RuntimeError(CANARY)

    monkeypatch.setattr(session._demonstration, "record_quarantine", boom)
    with caplog.at_level(logging.DEBUG):
        assert session._persist_new_quarantines() is False  # the watermark holds

    assert "Could not persist quarantine records (RuntimeError)" in caplog.text
    assert CANARY not in everything(caplog)


@pytest.mark.parametrize("permanent", [True, False])
def test_an_extraction_failure_hold_logs_the_class_only(
    permanent: bool,
    browser: Settings,  # noqa: F811 - fixture
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = browser_session(browser)
    email = SimpleNamespace(message_id="<m1@example.test>")
    exc = ExtractionUnavailable(f"provider said {CANARY}", permanent=permanent)

    with caplog.at_level(logging.DEBUG):
        session._hold_after_extraction_failure(email, exc)  # type: ignore[arg-type]

    assert session._extraction_failed_this_poll is True
    assert ("<m1@example.test>" in session._extraction_hold) is permanent
    kind = "permanent" if permanent else "transient"
    assert f"Extraction unavailable for message <m1@example.test> ({kind}" in caplog.text
    assert caplog.text.rstrip().endswith("ExtractionUnavailable")
    assert CANARY not in everything(caplog)


def test_an_outbound_failure_hold_logs_the_class_only(
    browser: Settings,  # noqa: F811 - fixture
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = browser_session(browser)
    email = SimpleNamespace(message_id="<m2@example.test>")
    exc = OutboundUnavailable(f"Gmail rejected the send (400): {CANARY}", permanent=True)

    with caplog.at_level(logging.DEBUG):
        session._hold_after_outbound_failure(email, exc)  # type: ignore[arg-type]

    assert "<m2@example.test>" in session._outbound_hold
    assert "Automatic client email not sent for message <m2@example.test> (permanent" in (
        caplog.text
    )
    assert caplog.text.rstrip().endswith("OutboundUnavailable")
    assert CANARY not in everything(caplog)

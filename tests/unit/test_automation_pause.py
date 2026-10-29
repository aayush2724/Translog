"""The desk-wide automation pause: one shared flag every web instance obeys, an
operator's own button, and the record of who used it.

What a pause must do: stop the poll reading mail, extracting, drafting,
sweeping, queueing searches, applying results and sending the automatic client
notices — on every web instance, from shared state, never from a process-local
flag. What it must not do: touch a person's own actions on an open case (a
draft approved or closed, a goods type picked, a quotation decided, a manual
review emailed or resolved), lose or duplicate anything queued, or send a stale
email on resume. And an unreadable flag must hold exactly like a pause.

The router, correlation, merge, validator, clarification loop, both gates and
the state machine are real; the mailbox, the model, the outbound sink and the
queue are not.
"""

from __future__ import annotations

import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from tests.unit.fake_redis import FakeRedis
from tests.unit.test_gmail_thread import (
    ENQUIRY,
    ENQUIRY_EXTRACTION,
    REPLY,
    REPLY_EXTRACTION,
    ScriptedExtractor,
    StubSource,
)
from tests.unit.test_goods_type_hold import _build_session, _drive_to_validated, _hold_settings
from tests.unit.test_live_browser_bridge import (
    _RESOLVABLE_ENQUIRY,
    JOB_ID,
    QueueSpy,
    _completed_status,
    _forbid_demo_provider,
    _install_queue,
    _only,
)
from tests.unit.test_live_browser_bridge import _settings as _bridge_settings
from tests.unit.test_multi_account_session import _FakeSource, _multi_settings
from tests.unit.test_web_live import APPROVER, GrowingSource, call, to_client

from translog_quote import bootstrap
from translog_quote.adapters.clock import FixedClock
from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.config import Settings, WebCargoMode
from translog_quote.domain.email import RawEmail
from translog_quote.domain.quotation import NotADecision
from translog_quote.domain.rates import LocationRef as RateLocationRef
from translog_quote.domain.rates import RateQuery, filter_rates
from translog_quote.domain.shipment import CargoDimensions
from translog_quote.domain.workflow import RequestState
from translog_quote.errors import AutomationStateUnavailable
from translog_quote.interface.jobs import JobState, JobStatus, RateSearchJobResult
from translog_quote.interface.jobs.automation import (
    AUTOMATION_FILE,
    AUTOMATION_PAUSE_KEY,
    REASON_MAX_CHARS,
    SYSTEM_REQUEST_ID,
    AutomationStatus,
    FileAutomationControl,
    PauseRecord,
    RedisAutomationControl,
    build_automation_control,
)
from translog_quote.interface.web import live_serialize
from translog_quote.interface.web.live_poller import LivePoller
from translog_quote.interface.web.live_session import LiveSequenceError, LiveSession
from translog_quote.interface.web.multi_account_session import MultiAccountSession
from translog_quote.interface.web.server import DemoServer
from translog_quote.pipeline.audit import AuditEventType

if TYPE_CHECKING:
    from collections.abc import Iterator
    from datetime import date

FAKE_KEY = "test-not-a-real-credential"
APPROVER_MAILBOX = "approvals@translog.example"
AT = datetime(2026, 10, 29, 9, 0, tzinfo=UTC)


# --- fixtures and small doubles -------------------------------------------------


def _mock_settings() -> Settings:
    """Mock rates, a throwaway state directory: the shared flag lives there."""
    base = Settings(_env_file=None)  # type: ignore[call-arg]
    return base.model_copy(
        update={
            "openrouter": base.openrouter.model_copy(update={"api_key": FAKE_KEY}),
            "demo": base.demo.model_copy(update={"state_dir": Path(tempfile.mkdtemp())}),
            "gmail": base.gmail.model_copy(
                update={
                    "test_address": "translog@example.com",
                    "sender_address": "translog@example.com",
                    "approver_address": APPROVER_MAILBOX,
                    "send_enabled": True,
                }
            ),
        }
    )


class _CountingSource:
    """A mailbox that counts how often it is read: a paused desk reads it never."""

    def __init__(self, *emails: object) -> None:
        self._emails = emails
        self.reads = 0

    def fetch_new(self, *, since: object = None) -> tuple[object, ...]:
        self.reads += 1
        return self._emails


class _Unreadable:
    """A control whose shared state cannot be read: every status is unknown."""

    def status(self) -> AutomationStatus:
        return AutomationStatus.unknown("ConnectionError")

    def pause(self, *, by: str, reason: str, at: datetime) -> AutomationStatus:
        raise AutomationStateUnavailable("the pause was NOT recorded")

    def resume(self, *, by: str, at: datetime) -> AutomationStatus:
        raise AutomationStateUnavailable("automation is still paused")

    def history(self, *, limit: int = 20) -> list[Any]:
        return []


class _Flipping(FileAutomationControl):
    """A file control that reads as paused from the Nth read on — another web
    instance pausing the desk while this one's poll is in progress."""

    def __init__(self, directory: Path, *, paused_from_read: int) -> None:
        super().__init__(directory)
        self._paused_from = paused_from_read
        self.reads = 0

    def status(self) -> AutomationStatus:
        self.reads += 1
        if self.reads >= self._paused_from:
            return AutomationStatus.paused_by(PauseRecord(by="Other instance", at=AT))
        return super().status()


def _session(
    settings: Settings,
    sink: CollectingEmailSink,
    *,
    source: object | None = None,
    emails: tuple[object, ...] = (ENQUIRY,),
    extractions: tuple[object, ...] = (ENQUIRY_EXTRACTION,),
    automation: object | None = None,
    clock: FixedClock | None = None,
) -> LiveSession:
    return LiveSession(
        settings,
        source=source if source is not None else StubSource(*emails),  # type: ignore[arg-type]
        sink=sink,
        extractor=ScriptedExtractor(*extractions),  # type: ignore[arg-type]
        automation=automation,  # type: ignore[arg-type]
        clock=clock,
    )


def _extractions(session: LiveSession) -> int:
    """How many model calls the session made, from its own audit trail."""
    return sum(1 for e in session.audit.events if e.event is AuditEventType.EXTRACTION_CALLED)


def _events(session: LiveSession, kind: AuditEventType) -> int:
    return sum(1 for e in session.audit.events if e.event is kind)


@pytest.fixture(params=["file", "redis"])
def control(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    if request.param == "file":
        return FileAutomationControl(tmp_path)
    return RedisAutomationControl(FakeRedis())


@pytest.fixture(params=["file", "redis"])
def pair(request: pytest.FixtureRequest, tmp_path: Path) -> tuple[Any, Any]:
    """Two controls over ONE store: two processes reading the same flag."""
    if request.param == "file":
        return FileAutomationControl(tmp_path), FileAutomationControl(tmp_path)
    redis = FakeRedis()
    return RedisAutomationControl(redis), RedisAutomationControl(redis)


# --- the control: both backends -------------------------------------------------


def test_a_fresh_control_is_running(control: Any) -> None:
    status = control.status()
    assert status.state == "running"
    assert status.allows_automation is True
    assert status.pause is None


def test_pause_records_who_when_why_and_resume_clears_it(control: Any) -> None:
    paused = control.pause(by="Dana", reason="WebCargo page changed", at=AT)

    assert paused.state == "paused"
    assert paused.allows_automation is False
    assert paused.pause == PauseRecord(by="Dana", at=AT, reason="WebCargo page changed")
    # Re-read from the store, not a cached answer: this is what another process sees.
    assert control.status() == paused

    resumed = control.resume(by="Ravi", at=AT + timedelta(minutes=5))
    assert resumed.allows_automation is True
    assert control.status().state == "running"


def test_pause_and_resume_are_audited_with_the_operator(control: Any) -> None:
    control.pause(by="Dana", reason="why", at=AT)
    control.resume(by="Ravi", at=AT + timedelta(minutes=5))

    events = control.history()
    assert [e.event for e in events] == [
        AuditEventType.AUTOMATION_PAUSED,
        AuditEventType.AUTOMATION_RESUMED,
    ]
    assert all(e.request_id == SYSTEM_REQUEST_ID for e in events)
    assert events[0].at == AT
    assert events[0].detail == {"by": "Dana", "reason": "why"}
    assert events[1].detail["by"] == "Ravi"
    assert events[1].detail["paused_by"] == "Dana"
    assert events[1].detail["reason"] == "why"
    assert events[1].detail["cleared_unknown"] is False


def test_two_processes_on_one_store_see_one_flag(pair: tuple[Any, Any]) -> None:
    first, second = pair
    first.pause(by="Dana", reason="", at=AT)

    seen = second.status()
    assert seen.state == "paused"
    assert seen.pause is not None and seen.pause.by == "Dana"

    second.resume(by="Ravi", at=AT)
    assert first.status().allows_automation is True


def test_an_unreadable_flag_is_unknown_and_holds(tmp_path: Path) -> None:
    redis = FakeRedis()
    redis.set(AUTOMATION_PAUSE_KEY, "not json at all")
    status = RedisAutomationControl(redis).status()
    assert status.state == "unknown"
    assert status.allows_automation is False
    assert "unreadable" in (status.problem or "")

    (tmp_path / AUTOMATION_FILE).write_text("{", encoding="utf-8")
    assert FileAutomationControl(tmp_path).status().state == "unknown"


def test_two_operators_pausing_at_once_cannot_overwrite_each_other(pair: tuple[Any, Any]) -> None:
    """The flag is written atomically: the second writer gets the FIRST pause
    back, unrecorded, so the session can name whose pause stands."""
    first, second = pair
    theirs = first.pause(by="Dana", reason="first", at=AT)

    refused = second.pause(by="Ravi", reason="second", at=AT + timedelta(seconds=1))

    assert refused == theirs, "the standing pause, not the loser's"
    assert first.status().pause is not None and first.status().pause.by == "Dana"
    recorded = [e.detail["by"] for e in first.history()]
    assert recorded == ["Dana"], "no audit line for the refused pause"


def test_an_unreadable_flag_is_replaced_by_a_real_pause(tmp_path: Path) -> None:
    redis = FakeRedis()
    redis.set(AUTOMATION_PAUSE_KEY, "garbage")
    status = RedisAutomationControl(redis).pause(by="Dana", reason="", at=AT)
    assert status.state == "paused" and status.pause is not None and status.pause.by == "Dana"

    (tmp_path / AUTOMATION_FILE).write_text("{", encoding="utf-8")
    status = FileAutomationControl(tmp_path).pause(by="Dana", reason="", at=AT)
    assert status.state == "paused" and status.pause is not None and status.pause.by == "Dana"


def test_a_transient_broker_drop_on_the_flag_read_is_retried_not_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One dropped connection must not read as a pause: the queue's own retry
    layer absorbs it. A persistent one still holds."""
    from redis.exceptions import ConnectionError as RedisConnectionError

    monkeypatch.setattr("translog_quote.interface.jobs.retry.time.sleep", lambda _s: None)

    class _Blip:
        def __init__(self, failures: int) -> None:
            self.failures = failures
            self.calls = 0

        def get(self, _key: str) -> object:
            self.calls += 1
            if self.calls <= self.failures:
                raise RedisConnectionError("Connection closed by server")
            return None

    once = _Blip(1)
    assert RedisAutomationControl(once).status().state == "running"
    assert once.calls == 2

    forever = _Blip(10)
    status = RedisAutomationControl(forever).status()
    assert status.state == "unknown"
    assert status.problem == "ConnectionError"
    assert forever.calls == 3, "bounded: the queue's three attempts, no more"


def test_a_failing_read_is_unknown_never_running() -> None:
    class _Down:
        def get(self, _key: str) -> object:
            raise ConnectionError("down")

    status = RedisAutomationControl(_Down()).status()
    assert status.state == "unknown"
    assert status.problem == "ConnectionError"
    assert status.allows_automation is False
    assert "could not be read" in status.describe()


def test_a_failing_write_raises_so_the_operator_knows() -> None:
    class _Down:
        def get(self, _key: str) -> object:
            return None

        def set(self, *_a: object, **_k: object) -> None:
            raise ConnectionError("down")

        def delete(self, *_a: object) -> None:
            raise ConnectionError("down")

    control = RedisAutomationControl(_Down())
    with pytest.raises(AutomationStateUnavailable, match="NOT recorded"):
        control.pause(by="Dana", reason="", at=AT)
    with pytest.raises(AutomationStateUnavailable, match="still paused"):
        control.resume(by="Ravi", at=AT)


def test_a_lost_audit_line_never_fails_the_pause() -> None:
    class _NoAudit(FakeRedis):
        def rpush(self, name: str, *values: object) -> int:
            raise ConnectionError("list write failed")

    redis = _NoAudit()
    control = RedisAutomationControl(redis)
    assert control.pause(by="Dana", reason="", at=AT).state == "paused"
    assert redis.get(AUTOMATION_PAUSE_KEY) is not None  # the flag itself is set
    assert control.history() == []


def test_a_resume_that_clears_an_unreadable_flag_is_recorded_as_such() -> None:
    redis = FakeRedis()
    redis.set(AUTOMATION_PAUSE_KEY, "garbage")
    control = RedisAutomationControl(redis)

    assert control.resume(by="Ravi", at=AT).state == "running"

    last = control.history()[-1]
    assert last.event is AuditEventType.AUTOMATION_RESUMED
    assert last.detail["cleared_unknown"] is True
    assert last.detail["paused_by"] is None


def test_the_control_follows_the_durable_backend(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    base = Settings(_env_file=None)  # type: ignore[call-arg]
    on_disk = base.model_copy(update={"demo": base.demo.model_copy(update={"state_dir": tmp_path})})
    built = build_automation_control(on_disk)
    assert isinstance(built, FileAutomationControl)
    assert built.path == tmp_path / AUTOMATION_FILE

    fake = FakeRedis()
    monkeypatch.setattr(bootstrap, "build_redis_client", lambda _settings: fake)
    on_redis = base.model_copy(
        update={"demo": base.demo.model_copy(update={"durable_backend": "redis"})}
    )
    assert isinstance(build_automation_control(on_redis), RedisAutomationControl)


# --- the session: a paused desk does nothing on its own ---------------------------


def test_a_paused_session_reads_no_mail_routes_nothing_and_sends_nothing() -> None:
    sink = CollectingEmailSink()
    source = _CountingSource(ENQUIRY)
    session = _session(_mock_settings(), sink, source=source)

    status = session.pause_automation(by="Dana", reason="suspicious extraction")
    session.poll()
    session.poll()

    assert source.reads == 0, "the mailbox is not even read while paused"
    assert session.requests == {}
    assert sink.sent == []
    assert _extractions(session) == 0
    assert status.state == session.automation_status.state == "paused"

    snap = live_serialize.snapshot(session)
    automation = snap["automation"]
    assert isinstance(automation, dict)
    assert automation["state"] == "paused"
    assert automation["by"] == "Dana"
    assert automation["reason"] == "suspicious extraction"
    assert automation["at"] is not None
    assert automation["problem"] is None


def test_an_unknown_flag_holds_the_poll_exactly_like_a_pause() -> None:
    sink = CollectingEmailSink()
    source = _CountingSource(ENQUIRY)
    session = _session(_mock_settings(), sink, source=source, automation=_Unreadable())

    session.poll()

    assert source.reads == 0
    assert session.requests == {}
    automation = live_serialize.snapshot(session)["automation"]
    assert isinstance(automation, dict)
    assert automation["state"] == "unknown"
    assert automation["problem"] == "ConnectionError"


def test_resuming_processes_mail_that_arrived_during_the_pause_exactly_once() -> None:
    sink = CollectingEmailSink()
    session = _session(_mock_settings(), sink)
    session.pause_automation(by="Dana")
    for _ in range(3):
        session.poll()
    assert session.requests == {}

    session.resume_automation(by="Ravi")
    session.poll()

    request = _only(session)
    assert request.state is RequestState.NEEDS_INFO
    assert request.clarification is not None, "the draft is held for a person, as always"
    assert to_client(sink) == [], "nothing is sent to the client by the resume"
    assert _extractions(session) == 1

    session.poll()  # a further poll finds nothing new
    assert len(session.requests) == 1
    assert _extractions(session) == 1, "no re-extraction, no duplicate request"


def test_a_pause_set_mid_poll_stops_before_the_next_message(tmp_path: Path) -> None:
    """Two enquiries in one poll; another instance pauses after the first is
    routed. The second is left unread — and read once, after the resume."""
    second = RawEmail(
        message_id="<second-client@example>",
        from_address="second@example.com",
        subject="Air freight quote, second shipment",
        body_text=ENQUIRY.body_text,
        received_at=ENQUIRY.received_at + timedelta(minutes=1),
    )
    # Reads: the session's own at construction (1), the poll's gate (2), the
    # checkpoint before message one (3), the checkpoint before message two (4)
    # -> paused from the fourth read on.
    control = _Flipping(tmp_path, paused_from_read=4)
    sink = CollectingEmailSink()
    session = _session(
        _mock_settings(),
        sink,
        emails=(ENQUIRY, second),
        extractions=(ENQUIRY_EXTRACTION, ENQUIRY_EXTRACTION),
        automation=control,
    )

    session.poll()

    assert len(session.requests) == 1, "the message in hand finished; the next did not start"
    assert _extractions(session) == 1
    assert sink.sent == []

    control._paused_from = 10_000  # the other instance resumed
    session.poll()

    assert len(session.requests) == 2
    assert _extractions(session) == 2, "the deferred message was extracted once, not twice"


def test_the_rate_pass_is_skipped_under_a_pause_and_runs_once_on_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy = QueueSpy()
    _install_queue(monkeypatch, spy)
    _forbid_demo_provider(monkeypatch)
    sink = CollectingEmailSink()
    session = _browser_session(_bridge_settings(WebCargoMode.BROWSER), sink)
    session.poll()
    session.approve_clarification(by=APPROVER)  # a person's send, as before

    session.pause_automation(by="Dana", reason="hold the searches")
    session.poll()  # the client's reply is in the mailbox by now: not read

    assert spy.enqueued == []
    assert _only(session).state is RequestState.CLARIFICATION_SENT

    session.resume_automation(by="Ravi")
    session.poll()

    request = _only(session)
    assert request.state is RequestState.VALIDATED
    assert request.rate_job_id == JOB_ID
    assert len(spy.enqueued) == 1

    session.poll()
    assert len(spy.enqueued) == 1, "the queued job is polled, never queued twice"


def test_a_search_that_completed_during_the_pause_is_applied_once_after_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy = QueueSpy(fetch_returns=_completed_status(is_simulated=False, departure_label="Sep 15"))
    _install_queue(monkeypatch, spy)
    _forbid_demo_provider(monkeypatch)
    sink = CollectingEmailSink()
    session = _browser_session(_bridge_settings(WebCargoMode.BROWSER), sink)
    session.poll()
    session.approve_clarification(by=APPROVER)
    session.poll()  # reply merged -> VALIDATED -> queued
    assert _only(session).rate_job_id == JOB_ID
    sent_before = len(to_client(sink))  # the approved clarification, a person's send

    session.pause_automation(by="Dana")
    session.poll()
    session.poll()

    request = _only(session)
    assert spy.fetched == [], "the finished job is not even looked at while paused"
    assert request.state is RequestState.VALIDATED
    assert request.packet is None
    assert len(to_client(sink)) == sent_before
    summary = live_serialize.request_summary(session, request)
    assert "stays queued" in str(summary["paused_notice"])

    session.resume_automation(by="Ravi")
    session.poll()

    assert spy.fetched == [JOB_ID]
    assert request.state is RequestState.RATE_SELECTED
    assert request.packet is not None, "the approval card is built once, after the resume"
    assert _events(session, AuditEventType.RATES_FETCHED) == 1
    assert len(to_client(sink)) == sent_before, "a result applied on resume sends nothing"
    assert live_serialize.request_summary(session, request)["paused_notice"] is None

    session.poll()
    assert _events(session, AuditEventType.RATES_FETCHED) == 1, "applied exactly once"


def test_the_no_rates_outcome_lands_once_and_only_after_the_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A search that found nothing: its client notice (or hand-over) happens
    once, after the resume — never during the pause, never twice."""
    spy = QueueSpy(fetch_returns=_no_rates_status())
    _install_queue(monkeypatch, spy)
    _forbid_demo_provider(monkeypatch)
    sink = CollectingEmailSink()
    # Within the search horizon of the scripted 2026-09-15 ship date.
    session = _browser_session(
        _bridge_settings(WebCargoMode.BROWSER),
        sink,
        clock=FixedClock(datetime(2026, 9, 10, 9, 0, tzinfo=UTC)),
    )
    session.poll()
    session.approve_clarification(by=APPROVER)
    session.poll()
    assert _only(session).rate_job_id == JOB_ID
    sent_before = len(to_client(sink))

    session.pause_automation(by="Dana")
    session.poll()
    session.poll()
    assert len(to_client(sink)) == sent_before
    assert _only(session).state is RequestState.VALIDATED

    session.resume_automation(by="Ravi")
    session.poll()
    request = _only(session)
    assert request.state in {RequestState.CLOSED_NO_RATES, RequestState.MANUAL_REVIEW}
    after_resume = len(to_client(sink))
    assert after_resume - sent_before <= 1
    if request.state is RequestState.CLOSED_NO_RATES:
        assert after_resume - sent_before == 1, "the notice went out exactly once"

    session.poll()
    assert len(to_client(sink)) == after_resume
    assert request.state in {RequestState.CLOSED_NO_RATES, RequestState.MANUAL_REVIEW}


def _browser_session(
    settings: Settings, sink: CollectingEmailSink, *, clock: FixedClock | None = None
) -> LiveSession:
    """A browser-mode session whose enquiry's places resolve, so the bridge
    reaches the enqueue (the shape of the bridge tests' own fixture)."""
    return LiveSession(
        settings,
        source=GrowingSource((ENQUIRY,), (ENQUIRY, REPLY)),  # type: ignore[arg-type]
        sink=sink,
        extractor=ScriptedExtractor(_RESOLVABLE_ENQUIRY, REPLY_EXTRACTION),
        clock=clock or FixedClock(),
    )


def _no_rates_status() -> JobStatus:
    """A COMPLETED job that returned no rows at all."""
    filtered = filter_rates(())
    query = RateQuery(
        origin=RateLocationRef(stated="Delhi (DEL)"),
        destination=RateLocationRef(stated="Singapore (SIN)"),
        weight_kg=500.0,
        dimensions_in=CargoDimensions(length=34, width=24, height=6),
        pieces=1,
        date=_ship_date(),
        commodity="Engineering components",
    )
    result = RateSearchJobResult(
        adapter_id="webcargo-browser",
        is_simulated=False,
        returned=0,
        query=query,
        filtered=filtered,
        selection=None,
    )
    return JobStatus(job_id=JOB_ID, state=JobState.COMPLETED, result=result)


def _ship_date() -> date:
    from datetime import date as _date

    return _date(2026, 9, 15)


# --- the operator's own authority -------------------------------------------------


def test_pausing_and_resuming_need_a_named_person_and_a_consistent_state() -> None:
    session = _session(_mock_settings(), CollectingEmailSink())

    with pytest.raises(LiveSequenceError, match="named person"):
        session.pause_automation(by="   ")
    with pytest.raises(LiveSequenceError, match="not paused"):
        session.resume_automation(by="Ravi")

    session.pause_automation(by="Dana", reason="first")
    with pytest.raises(LiveSequenceError, match="already paused by Dana"):
        session.pause_automation(by="Ravi", reason="second")
    with pytest.raises(LiveSequenceError, match="named person"):
        session.resume_automation(by="")
    assert session.automation_status.pause is not None
    assert session.automation_status.pause.reason == "first", "the standing pause is untouched"


def test_a_pause_lost_to_another_operator_is_refused_by_name() -> None:
    """The session's own check passed, but another operator's write landed
    first: the atomic flag keeps theirs and the session says so."""

    class _Racy(FileAutomationControl):
        def __init__(self, directory: Path) -> None:
            super().__init__(directory)
            self.lied = False

        def status(self) -> AutomationStatus:
            if not self.lied:  # the pre-check sees "running" ...
                self.lied = True
                return AutomationStatus.running()
            return super().status()

    store = Path(tempfile.mkdtemp())
    # ... but Dana's write already landed.
    FileAutomationControl(store).pause(by="Dana", reason="theirs", at=AT)
    session = _session(_mock_settings(), CollectingEmailSink(), automation=_Racy(store))

    with pytest.raises(LiveSequenceError, match="already paused by Dana"):
        session.pause_automation(by="Ravi", reason="mine")

    standing = FileAutomationControl(store).status().pause
    assert standing is not None and standing.by == "Dana" and standing.reason == "theirs"


def test_a_paused_poll_keeps_a_standing_mailbox_problem_visible() -> None:
    """Nothing was checked, so nothing can read as fixed: a revoked mailbox
    stays 'Mailbox down' through the pause rather than clearing on its first
    paused poll."""
    sink = CollectingEmailSink()
    session = _session(_mock_settings(), sink, source=_CountingSource())
    session.last_poll_error = "GmailAuthorizationRevoked"
    session.pause_automation(by="Dana")

    session.poll()

    assert session.last_poll_error == "GmailAuthorizationRevoked"
    poll = live_serialize.snapshot(session)["poll"]
    assert isinstance(poll, dict)
    assert poll["error"] == "GmailAuthorizationRevoked"
    problems = poll["mailbox_problems"]
    assert isinstance(problems, list) and problems and problems[0]["needs_reauth"] is True


def test_a_pause_reason_is_bounded_and_trimmed() -> None:
    session = _session(_mock_settings(), CollectingEmailSink())
    with pytest.raises(LiveSequenceError, match="characters"):
        session.pause_automation(by="Dana", reason="x" * (REASON_MAX_CHARS + 1))
    assert session.automation_status.state == "running", "refused before anything was written"

    status = session.pause_automation(by="  Dana  ", reason="  " + "y" * REASON_MAX_CHARS + "  ")
    assert status.pause is not None
    assert status.pause.by == "Dana"
    assert status.pause.reason == "y" * REASON_MAX_CHARS


def test_a_person_can_still_release_a_held_draft_while_paused() -> None:
    sink = CollectingEmailSink()
    session = _session(_mock_settings(), sink)
    session.poll()
    assert _only(session).state is RequestState.NEEDS_INFO

    session.pause_automation(by="Dana")
    session.approve_clarification(by=APPROVER)

    assert _only(session).state is RequestState.CLARIFICATION_SENT
    assert len(to_client(sink)) == 1, "a named person's send is not automation"


def test_a_person_can_still_work_a_held_goods_type_and_a_manual_review_while_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy = QueueSpy()
    _install_queue(monkeypatch, spy)
    _forbid_demo_provider(monkeypatch)
    sink = CollectingEmailSink()
    session = _build_session(_hold_settings(catalog=()), sink)
    _drive_to_validated(session)
    request = _only(session)
    assert request.awaiting_goods_type is True
    session.pause_automation(by="Dana", reason="checking a classification")

    # Decline for review -> MANUAL_REVIEW, the manual email, then resolution:
    # every one of them a person's named action, every one still open.
    session.decline_goods_type(request.request_id, by="Dana")
    assert request.state is RequestState.MANUAL_REVIEW
    before = len(to_client(sink))
    session.send_manual_email(
        request.request_id, by="Dana", subject="Your enquiry", body="We are looking into it."
    )
    assert len(to_client(sink)) == before + 1
    session.resolve_manual_review(request.request_id, by="Dana", note="quoted by hand")
    assert request.state is RequestState.RESOLVED
    assert spy.enqueued == [], "nothing automated ran underneath"

    detail = live_serialize.request_detail(session, request)
    assert detail["paused_notice"] is None, "a case in a person's hands carries no pause note"


def test_a_goods_type_approved_while_paused_is_queued_only_after_the_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy = QueueSpy()
    _install_queue(monkeypatch, spy)
    _forbid_demo_provider(monkeypatch)
    sink = CollectingEmailSink()
    session = _build_session(_hold_settings(catalog=()), sink)
    _drive_to_validated(session)
    request = _only(session)
    session.pause_automation(by="Dana")

    session.decide_goods_type(request.request_id, goods_type="0000 - General Cargo", by="Dana")
    session.poll()
    assert spy.enqueued == [], "the pick is recorded; the search waits for the resume"
    summary = live_serialize.request_summary(session, request)
    assert "queued only when" in str(summary["paused_notice"])

    session.resume_automation(by="Ravi")
    session.poll()
    assert len(spy.enqueued) == 1
    assert request.rate_job_id == JOB_ID


def test_the_quotation_gate_is_unchanged_under_a_pause() -> None:
    """Mock mode prices in-process, so the request reaches the gate; a pause
    neither opens it nor closes it — only a named approver's click sends."""
    sink = CollectingEmailSink()
    session = LiveSession(
        _mock_settings(),
        source=GrowingSource((ENQUIRY,), (ENQUIRY, REPLY)),  # type: ignore[arg-type]
        sink=sink,
        extractor=ScriptedExtractor(ENQUIRY_EXTRACTION, REPLY_EXTRACTION),
        clock=FixedClock(),
    )
    session.poll()
    session.approve_clarification(by=APPROVER)
    session.poll()
    request = _only(session)
    assert request.packet is not None, "priced in-process; the gate is next"
    sent_before = len(to_client(sink))

    session.pause_automation(by="Dana", reason="double-checking the rate")
    session.poll()
    assert len(to_client(sink)) == sent_before, "a pause sends nothing"
    with pytest.raises(NotADecision):
        session.decide(request.request_id, choice="approve", by="")
    assert len(to_client(sink)) == sent_before

    session.decide(request.request_id, choice="approve", by=APPROVER)
    assert request.state is RequestState.QUOTATION_SENT
    assert len(to_client(sink)) == sent_before + 1, "exactly the approver's one send"


# --- over HTTP ----------------------------------------------------------------------


@pytest.fixture
def served(request: pytest.FixtureRequest) -> Iterator[tuple[DemoServer, CollectingEmailSink]]:
    sink = CollectingEmailSink()
    settings = _mock_settings()
    instance = DemoServer(("127.0.0.1", 0), settings, live_session=_session(settings, sink))
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    yield instance, sink
    instance.shutdown()
    instance.server_close()


def test_pause_and_resume_over_http(served: tuple[DemoServer, CollectingEmailSink]) -> None:
    server, sink = served

    status, payload = call(server, "POST", "/api/live/automation/pause", {})
    assert status == 409
    assert "named person" in str(payload["error"])

    status, snap = call(
        server, "POST", "/api/live/automation/pause", {"by": "Dana", "reason": "page changed"}
    )
    assert status == 200
    automation = snap["automation"]
    assert isinstance(automation, dict)
    assert automation["state"] == "paused"
    assert automation["by"] == "Dana"
    assert automation["reason"] == "page changed"

    status, snap = call(server, "POST", "/api/live/poll", {})
    assert status == 200
    assert snap["requests"] == [], "a manual poll under a pause reads nothing either"
    assert sink.sent == []

    status, payload = call(server, "POST", "/api/live/automation/pause", {"by": "Ravi"})
    assert status == 409
    assert "already paused by Dana" in str(payload["error"])

    status, payload = call(server, "POST", "/api/live/automation/resume", {"by": ""})
    assert status == 409

    status, snap = call(server, "POST", "/api/live/automation/resume", {"by": "Ravi"})
    assert status == 200
    automation = snap["automation"]
    assert isinstance(automation, dict)
    assert automation["state"] == "running"

    status, snap = call(server, "POST", "/api/live/poll", {})
    assert status == 200
    requests = snap["requests"]
    assert isinstance(requests, list) and len(requests) == 1

    status, snap = call(server, "GET", "/api/live/state")
    assert status == 200
    assert isinstance(snap["automation"], dict)


def test_a_pause_the_store_cannot_record_is_a_503_in_plain_words() -> None:
    sink = CollectingEmailSink()
    settings = _mock_settings()
    session = _session(settings, sink, automation=_Unreadable())
    server = DemoServer(("127.0.0.1", 0), settings, live_session=session)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, payload = call(server, "POST", "/api/live/automation/pause", {"by": "Dana"})
        assert status == 503
        assert "NOT recorded" in str(payload["error"])
        status, payload = call(server, "POST", "/api/live/automation/resume", {"by": "Dana"})
        assert status == 503
        assert "still paused" in str(payload["error"])
        status, snap = call(server, "GET", "/api/live/state")
        assert status == 200
        automation = snap["automation"]
        assert isinstance(automation, dict) and automation["state"] == "unknown"
    finally:
        server.shutdown()
        server.server_close()


def test_manual_review_routes_stay_open_over_http_while_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy = QueueSpy()
    _install_queue(monkeypatch, spy)
    _forbid_demo_provider(monkeypatch)
    sink = CollectingEmailSink()
    settings = _hold_settings(catalog=())
    session = _build_session(settings, sink)
    _drive_to_validated(session)
    request_id = _only(session).request_id
    server = DemoServer(("127.0.0.1", 0), settings, live_session=session)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert call(server, "POST", "/api/live/automation/pause", {"by": "Dana"})[0] == 200
        status, snap = call(
            server, "POST", "/api/live/goods-type/decline", {"by": "Dana", "request_id": request_id}
        )
        assert status == 200
        selected = snap["selected"]
        assert isinstance(selected, dict)
        assert selected["status"]["state"] == "manual_review"  # type: ignore[index]
        status, _ = call(
            server,
            "POST",
            "/api/live/manual-review/send-email",
            {"by": "Dana", "request_id": request_id, "subject": "Hello", "body": "Looking into it"},
        )
        assert status == 200
        assert len(to_client(sink)) >= 1
        status, snap = call(
            server,
            "POST",
            "/api/live/manual-review/resolve",
            {"by": "Dana", "request_id": request_id, "note": "done by hand"},
        )
        assert status == 200
        assert spy.enqueued == []
    finally:
        server.shutdown()
        server.server_close()


# --- many mailboxes, one flag -----------------------------------------------------


def test_every_account_session_shares_one_flag_and_a_pause_reaches_all(tmp_path: Path) -> None:
    settings = _mock_settings()
    shared = FileAutomationControl(tmp_path / "state")
    sources = {"alpha": _CountingSource(ENQUIRY), "beta": _CountingSource()}
    sessions = {
        name: _session(
            settings, CollectingEmailSink(), source=source, automation=shared
        )
        for name, source in sources.items()
    }
    desk = MultiAccountSession(settings, sessions)

    status = desk.pause_automation(by="Dana", reason="all mailboxes")
    assert status.state == "paused"
    assert all(s.automation_status.state == "paused" for s in sessions.values())
    desk.poll()
    assert [source.reads for source in sources.values()] == [0, 0]
    automation = live_serialize.snapshot(desk)["automation"]
    assert isinstance(automation, dict)
    assert automation["by"] == "Dana"

    with pytest.raises(LiveSequenceError, match="already paused"):
        desk.pause_automation(by="Ravi")

    desk.resume_automation(by="Ravi")
    assert all(s.automation_status.state == "running" for s in sessions.values())
    desk.poll()
    assert [source.reads for source in sources.values()] == [1, 1]
    assert len(sessions["alpha"].requests) == 1


def test_a_second_web_instance_honours_a_pause_set_by_the_first(tmp_path: Path) -> None:
    settings = _mock_settings()
    store = tmp_path / "shared"
    first = _session(
        settings, CollectingEmailSink(), source=_CountingSource(ENQUIRY),
        automation=FileAutomationControl(store),
    )
    second_source = _CountingSource(ENQUIRY)
    second = _session(
        settings, CollectingEmailSink(), source=second_source,
        automation=FileAutomationControl(store),
    )

    first.pause_automation(by="Dana", reason="from instance one")
    second.poll()

    assert second_source.reads == 0
    assert second.automation_status.pause is not None
    assert second.automation_status.pause.by == "Dana"

    second.resume_automation(by="Ravi")
    first.poll()
    assert first.automation_status.state == "running"


def test_build_hands_every_account_the_same_control(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(bootstrap, "build_extractor", lambda settings: object())
    monkeypatch.setattr(
        bootstrap, "build_gmail_email_sink", lambda settings, *, account=None: object()
    )
    monkeypatch.setattr(
        bootstrap,
        "build_gmail_email_source",
        lambda settings, *, account=None, **_: _FakeSource(),
    )
    desk = MultiAccountSession.build(_multi_settings(tmp_path, ("alpha", True), ("beta", True)))
    assert desk.sessions["alpha"].automation is desk.sessions["beta"].automation


# --- the background poller ---------------------------------------------------------


def test_the_background_poller_reads_nothing_while_paused() -> None:
    source = _CountingSource(ENQUIRY)
    session = _session(_mock_settings(), CollectingEmailSink(), source=source)
    session.pause_automation(by="Dana")
    poller = LivePoller(session, lock=threading.Lock(), interval_seconds=60)

    assert poller.poll_once() is True
    assert source.reads == 0
    assert session.last_poll_error is None
    assert session.requests == {}


# --- the snapshot ------------------------------------------------------------------


def test_a_request_waiting_on_a_person_carries_no_pause_note() -> None:
    sink = CollectingEmailSink()
    session = _session(_mock_settings(), sink)
    session.poll()
    request = _only(session)
    assert request.state is RequestState.NEEDS_INFO
    session.pause_automation(by="Dana")

    summary = live_serialize.request_summary(session, request)
    assert summary["paused_notice"] is None
    assert summary["awaiting_clarification"] is True

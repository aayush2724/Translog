"""The idle keep-alive and the "worker needs a sign-in" email.

On 2026-10-19 WebCargo ended the worker's login after ~34 h with no searches,
and the first client enquiry was what found out. Two guards, tested here:

- the worker loads WebCargo's search page itself when it has been idle, on its
  one session, as an ordinary queued job — and if that page is the login page
  it parks exactly as a search would, without requeueing the keep-alive;
- the dashboard emails the approver once per outage when the worker parks or
  stays offline.

Real adapter + manager over the fake browser and scripted drivers; no
Playwright, no Redis, no WebCargo.
"""

from __future__ import annotations

import datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from tests.unit import test_web_live as web
from tests.unit.test_browser_manager import FakeHandle, Launcher
from tests.unit.test_webcargo_adapter import adapter_over
from tests.unit.test_webcargo_extraction import FakeDriver
from tests.unit.test_worker_jobs import payload

from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.adapters.webcargo.browser import SessionState
from translog_quote.config import WebCargoMode
from translog_quote.errors import WebCargoSessionLost, WebCargoUnreachable
from translog_quote.interface.jobs.queue import (
    WORKER_NEEDS_LOGIN,
    WORKER_OFFLINE,
    WORKER_ONLINE,
    WORKER_UNKNOWN,
)
from translog_quote.interface.web import worker_alert
from translog_quote.interface.web.worker_alert import (
    OFFLINE_GRACE,
    WORKER_ALERT_KEY,
    WorkerAlert,
)
from translog_quote.interface.worker import jobs
from translog_quote.interface.worker import main as worker_main

#: The live-view suite's offline settings fixture, reused as-is.
settings = web.settings

if TYPE_CHECKING:
    from translog_quote.config import Settings

APPROVER = "approver@example.test"
T0 = datetime.datetime(2026, 10, 19, 3, 0, tzinfo=datetime.UTC)


class _NeitherPage(FakeDriver):
    """A page that is neither the search form nor the login page (half-up network)."""

    def __init__(self) -> None:
        super().__init__(authenticated=False)

    def wait_attached(self, selector: str, timeout_seconds: float) -> bool:
        return False


# --- the adapter's keep-alive -------------------------------------------------------


def test_keep_alive_on_a_live_session_loads_the_form_and_keeps_the_context() -> None:
    handle = FakeHandle(1)
    adapter, handed = adapter_over(Launcher(handle), [FakeDriver(authenticated=True)])

    adapter.keep_alive()

    assert len(handed) == 1  # one page load on the session
    assert handle.pages[0].closed  # the page is disposed like a job's
    assert not handle.closed  # the session itself stays up
    assert adapter._manager.state is SessionState.READY  # noqa: SLF001


def test_keep_alive_on_the_login_page_reports_the_expiry_like_a_search_would() -> None:
    adapter, _ = adapter_over(Launcher(FakeHandle(1)), [FakeDriver(authenticated=False)])

    with pytest.raises(WebCargoSessionLost, match="idle"):
        adapter.keep_alive()

    assert adapter._manager.state is SessionState.SESSION_EXPIRED  # noqa: SLF001


def test_keep_alive_on_an_unreachable_page_is_not_a_needs_login() -> None:
    adapter, _ = adapter_over(Launcher(FakeHandle(1)), [_NeitherPage()])

    with pytest.raises(WebCargoUnreachable):
        adapter.keep_alive()

    assert adapter._manager.state is SessionState.READY  # noqa: SLF001 - try again later


# --- the job function and the activity clock ------------------------------------------


def test_the_keepalive_job_uses_the_provider_and_records_activity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(jobs, "_last_activity", 0.0)
    jobs.set_provider(SimpleNamespace(keep_alive=lambda: calls.append("kept")))  # type: ignore[arg-type]
    try:
        jobs.keep_session_alive()
    finally:
        jobs.set_provider(None)

    assert calls == ["kept"]
    assert jobs.last_activity() > 0.0


def test_a_provider_without_a_session_makes_the_keepalive_a_no_op() -> None:
    jobs.set_provider(SimpleNamespace())  # type: ignore[arg-type]  # mock/demo: no keep_alive
    try:
        jobs.keep_session_alive()  # must not raise
    finally:
        jobs.set_provider(None)


def test_a_failed_search_still_counts_as_activity(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_query: object) -> None:
        raise WebCargoSessionLost("login page")

    monkeypatch.setattr(jobs, "_last_activity", 0.0)
    jobs.set_provider(SimpleNamespace(search=boom))  # type: ignore[arg-type]
    try:
        with pytest.raises(WebCargoSessionLost):
            jobs.run_rate_search(payload())
    finally:
        jobs.set_provider(None)

    assert jobs.last_activity() > 0.0


# --- the scheduler ----------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _scheduler(
    clock: _Clock, *, idle: list[bool], enqueued: list[float], last: list[float]
) -> worker_main.SessionKeepAlive:
    return worker_main.SessionKeepAlive(
        interval_seconds=1800,
        is_idle=lambda: idle[0],
        enqueue=lambda: enqueued.append(clock.now),
        last_activity=lambda: last[0],
        monotonic=clock,
    )


def test_no_keepalive_while_the_session_was_used_recently() -> None:
    clock, enqueued = _Clock(), []  # type: ignore[var-annotated]
    keepalive = _scheduler(clock, idle=[True], enqueued=enqueued, last=[0.0])

    clock.now = 1799
    assert keepalive.tick() is False
    assert enqueued == []


def test_one_keepalive_per_idle_interval_and_only_when_nothing_is_queued() -> None:
    clock, enqueued = _Clock(), []  # type: ignore[var-annotated]
    idle, last = [False], [0.0]
    keepalive = _scheduler(clock, idle=idle, enqueued=enqueued, last=last)

    clock.now = 1800
    assert keepalive.tick() is False  # a search is queued or running: never in its way
    idle[0] = True
    assert keepalive.tick() is True
    clock.now = 1860
    assert keepalive.tick() is False  # already queued this interval
    clock.now = 3600
    assert keepalive.tick() is True  # still idle a whole interval later (job didn't run)
    last[0] = 3700  # the keep-alive (or a search) used the session
    clock.now = 5000
    assert keepalive.tick() is False
    assert enqueued == [1800, 3600]


# --- run_worker: wiring, and a keep-alive that meets the login page ----------------------


def _settings(interval: int) -> Any:
    return SimpleNamespace(
        queue=SimpleNamespace(
            worker_lock_ttl_seconds=120, rate_search_queue="rate-search", job_timeout_seconds=600
        ),
        webcargo=SimpleNamespace(
            startup_unreachable_max_wait_seconds=120.0,
            mode=WebCargoMode.BROWSER,
            keepalive_interval_seconds=interval,
        ),
    )


def _run_worker_raising(
    monkeypatch: pytest.MonkeyPatch, job_id: str, *, interval: int = 0
) -> tuple[int, dict[str, Any]]:
    """Run the real `run_worker` with a worker whose one job raises a session loss."""
    seen: dict[str, Any] = {"requeued": [], "recorded": []}

    class _Lock:
        def release(self) -> None:
            pass

    class _Heartbeat:
        def __init__(self, *a: object, **k: object) -> None:
            pass

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    class _KeepAlive:
        def __init__(self, **kwargs: Any) -> None:
            seen["keepalive_interval"] = kwargs["interval_seconds"]

        def start(self) -> None:
            seen["keepalive_started"] = True

        def stop(self) -> None:
            seen["keepalive_stopped"] = True

    class _Worker:
        def __init__(self, *a: object, exception_handlers: list[Any], **k: object) -> None:
            self._handler = exception_handlers[0]

        def work(self, **_kw: object) -> None:
            job = SimpleNamespace(id=job_id)
            self._handler(job, WebCargoSessionLost, WebCargoSessionLost("login page"), None)

    monkeypatch.setattr(worker_main, "acquire_worker_lock", lambda _s: _Lock())
    monkeypatch.setattr(worker_main, "LockHeartbeat", _Heartbeat)
    monkeypatch.setattr(worker_main, "SessionKeepAlive", _KeepAlive)
    monkeypatch.setattr(worker_main, "build_provider", lambda _s: SimpleNamespace(close=None))
    monkeypatch.setattr(worker_main, "_authenticate_with_retry", lambda *_a, **_k: None)
    monkeypatch.setattr(worker_main, "clear_worker_status", lambda _s: None)
    monkeypatch.setattr(worker_main, "_drain_pending_requeue", lambda _s: None)
    monkeypatch.setattr(worker_main, "build_redis", lambda _s: object())
    monkeypatch.setattr(worker_main, "Queue", lambda *a, **k: object())
    monkeypatch.setattr(worker_main, "_LockRefreshingWorker", _Worker)
    monkeypatch.setattr(worker_main, "_stop_worker_on_lock_loss", lambda _e: None)
    monkeypatch.setattr(
        worker_main, "publish_worker_needs_login", lambda _s: seen.__setitem__("needs_login", True)
    )
    monkeypatch.setattr(
        worker_main, "record_pending_requeue", lambda _s, jid: seen["recorded"].append(jid)
    )
    monkeypatch.setattr(
        worker_main, "_requeue_failed_at_front", lambda _s, jid: seen["requeued"].append(jid)
    )
    return worker_main.run_worker(_settings(interval)), seen


def test_a_keepalive_that_finds_the_login_page_parks_without_requeueing_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, seen = _run_worker_raising(monkeypatch, f"{jobs.KEEPALIVE_JOB_PREFIX}abc")

    assert code == worker_main.EXIT_NEEDS_LOGIN == 78
    assert seen.get("needs_login") is True  # the dashboard (and its alert) learn now
    assert seen["recorded"] == []
    assert seen["requeued"] == []


def test_a_client_search_that_finds_the_login_page_is_still_requeued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, seen = _run_worker_raising(monkeypatch, "rate-search-123")

    assert code == 78
    assert seen["recorded"] == ["rate-search-123"]
    assert seen["requeued"] == ["rate-search-123"]


def test_the_worker_runs_the_keepalive_for_its_whole_serving_life(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, seen = _run_worker_raising(monkeypatch, "rate-search-1", interval=1800)

    assert seen["keepalive_interval"] == 1800
    assert seen.get("keepalive_started") is True
    assert seen.get("keepalive_stopped") is True  # never outlives the worker


def test_an_interval_of_zero_turns_the_keepalive_off(monkeypatch: pytest.MonkeyPatch) -> None:
    _, seen = _run_worker_raising(monkeypatch, "rate-search-1", interval=0)

    assert "keepalive_started" not in seen


# --- the approver alert -----------------------------------------------------------------


class _Redis:
    """Just the commands the alert uses: SET NX EX and DELETE."""

    def __init__(self, *, broken: bool = False) -> None:
        self.values: dict[str, str] = {}
        self.broken = broken

    def set(self, key: str, value: str, *, nx: bool, ex: int) -> bool:
        if self.broken:
            raise ConnectionError("redis down")
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    def delete(self, key: str) -> int:
        if self.broken:
            raise ConnectionError("redis down")
        return 1 if self.values.pop(key, None) is not None else 0


class _FailingSink:
    def send(self, message: object) -> None:
        raise RuntimeError("gmail down")


def _alert(
    redis: _Redis, sink: Any = None, approver: str = APPROVER
) -> tuple[WorkerAlert, CollectingEmailSink]:
    collecting = CollectingEmailSink()
    alert = WorkerAlert(
        settings=SimpleNamespace(),  # type: ignore[arg-type]
        sink=sink or collecting,
        approver_address=approver,
        redis_factory=lambda _s: redis,
    )
    return alert, collecting


def test_a_parked_worker_emails_the_approver_once() -> None:
    redis = _Redis()
    alert, sink = _alert(redis)

    assert alert.observe(WORKER_NEEDS_LOGIN, T0) is True
    assert alert.observe(WORKER_NEEDS_LOGIN, T0 + datetime.timedelta(minutes=1)) is False

    assert len(sink.sent) == 1
    message = sink.sent[0]
    assert message.to_address == APPROVER
    assert message.subject == "Translog: the WebCargo worker needs a sign-in"
    assert "login mode" in message.body_text
    assert redis.values[WORKER_ALERT_KEY] == WORKER_NEEDS_LOGIN


def test_every_mailbox_session_shares_one_alert_per_outage() -> None:
    redis = _Redis()
    first, sink_a = _alert(redis)
    second, sink_b = _alert(redis)  # another mailbox, or the web after a restart

    first.observe(WORKER_NEEDS_LOGIN, T0)
    second.observe(WORKER_NEEDS_LOGIN, T0)

    assert len(sink_a.sent) + len(sink_b.sent) == 1


def test_offline_alerts_only_after_the_grace_a_redeploy_never_reaches() -> None:
    redis = _Redis()
    alert, sink = _alert(redis)

    assert alert.observe(WORKER_OFFLINE, T0) is False
    assert alert.observe(WORKER_OFFLINE, T0 + datetime.timedelta(minutes=2)) is False
    assert alert.observe(WORKER_ONLINE, T0 + datetime.timedelta(minutes=3)) is False  # redeployed
    assert alert.observe(WORKER_OFFLINE, T0 + datetime.timedelta(minutes=10)) is False
    assert alert.observe(WORKER_OFFLINE, T0 + datetime.timedelta(minutes=10) + OFFLINE_GRACE)

    assert [m.subject for m in sink.sent] == ["Translog: the WebCargo worker is offline"]


def test_the_worker_coming_back_rearms_the_alert_for_the_next_outage() -> None:
    redis = _Redis()
    alert, sink = _alert(redis)

    alert.observe(WORKER_NEEDS_LOGIN, T0)
    alert.observe(WORKER_ONLINE, T0 + datetime.timedelta(hours=1))
    assert WORKER_ALERT_KEY not in redis.values
    alert.observe(WORKER_NEEDS_LOGIN, T0 + datetime.timedelta(hours=30))

    assert len(sink.sent) == 2


def test_unknown_status_never_alerts_and_never_rearms() -> None:
    redis = _Redis()
    alert, sink = _alert(redis)
    alert.observe(WORKER_NEEDS_LOGIN, T0)

    assert alert.observe(WORKER_UNKNOWN, T0 + datetime.timedelta(hours=1)) is False
    assert redis.values[WORKER_ALERT_KEY] == WORKER_NEEDS_LOGIN
    assert len(sink.sent) == 1


def test_a_failed_send_is_retried_on_a_later_poll_and_never_raises() -> None:
    redis = _Redis()
    alert, _ = _alert(redis, sink=_FailingSink())

    assert alert.observe(WORKER_NEEDS_LOGIN, T0) is False  # logged, not raised
    assert WORKER_ALERT_KEY not in redis.values  # the claim was released


def test_no_redis_means_no_email_rather_than_one_every_poll() -> None:
    alert, sink = _alert(_Redis(broken=True))

    assert alert.observe(WORKER_NEEDS_LOGIN, T0) is False
    assert alert.observe(WORKER_ONLINE, T0) is False  # re-arm failure is logged too
    assert sink.sent == []


def test_no_approver_address_sends_nothing() -> None:
    redis = _Redis()
    alert, sink = _alert(redis, approver="")

    assert alert.observe(WORKER_NEEDS_LOGIN, T0) is False
    assert sink.sent == []
    assert redis.values == {}


def test_the_offline_email_names_the_grace_and_the_place_to_look() -> None:
    message = worker_alert.worker_alert_message(WORKER_OFFLINE, to_address=APPROVER)

    assert "over 15 minutes" in message.body_text
    assert "translog-worker" in message.body_text


# --- wired into the dashboard's mailbox poll ----------------------------------------------


def test_a_browser_mode_poll_emails_the_approver_when_the_worker_parks(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from translog_quote.interface.web import live_session
    from translog_quote.interface.web.live_session import LiveSession

    settings = settings.model_copy(
        update={"webcargo": settings.webcargo.model_copy(update={"mode": WebCargoMode.BROWSER})}
    )
    sink = CollectingEmailSink()
    monkeypatch.setattr(live_session, "worker_liveness", lambda _s: WORKER_NEEDS_LOGIN)
    session = LiveSession(
        settings,
        source=web.GrowingSource(()),  # type: ignore[arg-type]  # an empty mailbox
        sink=sink,
        extractor=web.ScriptedExtractor(),  # type: ignore[arg-type]
    )
    redis = _Redis()
    session._worker_alert = WorkerAlert(  # noqa: SLF001 - swap in the fake broker
        settings=settings,
        sink=sink,
        approver_address=session.approver_address,
        redis_factory=lambda _s: redis,
    )

    session.poll()
    session.poll()

    assert session.worker_status == WORKER_NEEDS_LOGIN
    alerts = [m for m in sink.sent if "needs a sign-in" in m.subject]
    assert len(alerts) == 1
    assert alerts[0].to_address == web.APPROVER_MAILBOX

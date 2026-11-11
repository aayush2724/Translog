"""A held lease must mean a live job loop, or the worker ends itself.

2026-11-09: RQ's job loop wedged during a keep-alive while `LockHeartbeat` (a
daemon thread) kept renewing the single-worker lease. The desk read "online",
the approver alert never fired, and a queued keep-alive sat for 43 hours.

`_LockRefreshingWorker.heartbeat` now stamps `last_progress` after each RQ
heartbeat that succeeds, and `LoopWatchdog` ends the process with
`EXIT_STALLED` once that stamp is older than one job plus one dequeue window
plus slack. It is armed only around `work()`, never during the operator login
or the startup probes.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any

import pytest
from rq import SimpleWorker

from translog_quote.config import WebCargoMode
from translog_quote.errors import WebCargoSessionLost
from translog_quote.interface.worker import main as worker_main
from translog_quote.interface.worker.main import (
    EXIT_STALLED,
    LoopWatchdog,
    _LockRefreshingWorker,
    stall_after_seconds,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _watchdog(clock: _Clock, progress: list[float], fired: list[bool]) -> LoopWatchdog:
    return LoopWatchdog(
        last_progress=lambda: progress[0],
        stall_after=795.0,
        on_stalled=lambda: fired.append(True),
        monotonic=clock,
    )


def test_the_exit_code_is_its_own() -> None:
    assert EXIT_STALLED == 69  # EX_UNAVAILABLE
    assert EXIT_STALLED not in (
        0,
        worker_main.EXIT_NEEDS_LOGIN,
        worker_main.EXIT_UNREACHABLE,
        worker_main.EXIT_UNEXPECTED_STOP,
    )


def test_the_limit_outlasts_the_longest_job_and_one_dequeue_window() -> None:
    settings = SimpleNamespace(queue=SimpleNamespace(job_timeout_seconds=600))
    assert stall_after_seconds(settings) == 600 + 135 + 60  # type: ignore[arg-type]


def test_a_loop_silent_past_the_limit_is_ended_once() -> None:
    clock, progress, fired = _Clock(), [1000.0], []
    watchdog = _watchdog(clock, progress, fired)

    clock.now = 1000.0 + 795.0
    assert watchdog.check() is False  # at the limit is still healthy
    clock.now += 1.0
    assert watchdog.check() is True
    clock.now += 600.0
    assert watchdog.check() is False  # fires at most once

    assert fired == [True]


def test_a_loop_that_keeps_stamping_is_never_ended() -> None:
    clock, progress, fired = _Clock(), [1000.0], []
    watchdog = _watchdog(clock, progress, fired)

    for _ in range(100):
        clock.now += 600.0
        progress[0] = clock.now - 120.0  # last dequeue heartbeat up to 120 s ago
        assert watchdog.check() is False

    assert fired == []


def test_a_job_running_up_to_its_timeout_is_not_a_stall() -> None:
    clock, progress, fired = _Clock(), [1000.0], []
    watchdog = _watchdog(clock, progress, fired)

    clock.now = 1000.0 + 600.0 + 120.0  # the whole job, then a full dequeue window
    assert watchdog.check() is False
    assert fired == []


# --- the progress stamp ------------------------------------------------------------


def _bare_worker() -> Any:
    worker = object.__new__(_LockRefreshingWorker)
    worker.last_progress = 0.0
    return worker


def test_a_successful_heartbeat_stamps_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, Any]] = []

    def _rq_heartbeat(self: object, timeout: Any = None, pipeline: Any = None) -> None:
        calls.append((timeout, pipeline))

    monkeypatch.setattr(SimpleWorker, "heartbeat", _rq_heartbeat)
    monkeypatch.setattr(worker_main.time, "monotonic", lambda: 4242.0)
    worker = _bare_worker()

    worker.heartbeat(90)

    assert calls == [(90, None)]  # RQ's own heartbeat still runs, arguments intact
    assert worker.last_progress == 4242.0


def test_a_failed_heartbeat_does_not_stamp(monkeypatch: pytest.MonkeyPatch) -> None:
    def _broken(self: object, timeout: Any = None, pipeline: Any = None) -> None:
        raise ConnectionError("broker gone")

    monkeypatch.setattr(SimpleWorker, "heartbeat", _broken)
    worker = _bare_worker()

    with pytest.raises(ConnectionError):
        worker.heartbeat()

    assert worker.last_progress == 0.0


def test_rq_heartbeats_on_every_dequeue_and_every_job_start() -> None:
    """The stamp rides on RQ calling `self.heartbeat()` in its dequeue loop and in
    `prepare_job_execution`. The pinned rq==2.12.0 does; if an upgrade stops, the
    watchdog would end a healthy idle worker, so this fails first."""
    assert "self.heartbeat()" in inspect.getsource(SimpleWorker.dequeue_job_and_maintain_ttl)
    assert "self.heartbeat(" in inspect.getsource(SimpleWorker.prepare_job_execution)


def test_a_long_automation_pause_keeps_stamping(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hold beats on every tick, so hours of pause never read as a stall."""
    clock = _Clock()
    monkeypatch.setattr(SimpleWorker, "heartbeat", lambda self, timeout=None, pipeline=None: None)
    monkeypatch.setattr(worker_main.time, "monotonic", clock)
    paused = SimpleNamespace(allows_automation=False, describe=lambda: "paused")

    worker = _bare_worker()
    worker._automation = SimpleNamespace(status=lambda: paused)
    worker._stop_requested = False
    worker.stop_was_requested = False
    worker._pause_poll = 5.0
    worker.set_state = lambda _state: None
    worker.queues = [SimpleNamespace(get_job_ids=lambda _offset, _length: [])]
    fired: list[bool] = []
    watchdog = LoopWatchdog(
        last_progress=lambda: worker.last_progress,
        stall_after=795.0,
        on_stalled=lambda: fired.append(True),
        monotonic=clock,
    )
    ticks: list[float] = []

    def _sleep(seconds: float) -> None:
        clock.now += seconds
        watchdog.check()
        ticks.append(seconds)
        if len(ticks) >= 3 * 3600 // 5:  # three hours of 5 s ticks
            worker._stop_requested = True

    worker._sleep = _sleep
    worker._hold_while_automation_paused()

    assert fired == []
    assert worker.last_progress > 1000.0


# --- armed only around work() --------------------------------------------------------


def _run(monkeypatch: pytest.MonkeyPatch, *, authenticate: Any) -> tuple[int, list[str]]:
    """The real `run_worker`, every Redis/browser edge stubbed, recording the order
    of authentication, watchdog start, work() and watchdog stop."""
    order: list[str] = []

    class _Lock:
        def release(self) -> None:
            order.append("lock released")

    class _Heartbeat:
        def __init__(self, *a: object, **k: object) -> None:
            pass

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    class _Worker:
        def __init__(self, *a: object, **k: object) -> None:
            self.stop_was_requested = True
            self.last_progress = 0.0

        def work(self, **_kw: object) -> None:
            order.append("work")

    class _Watchdog:
        def __init__(self, *, stall_after: float, **_k: object) -> None:
            order.append(f"watchdog armed ({stall_after:.0f}s)")

        def start(self) -> None:
            order.append("watchdog started")

        def stop(self) -> None:
            order.append("watchdog stopped")

    def _auth(*_a: object, **_k: object) -> None:
        order.append("authenticate")
        authenticate()

    settings = SimpleNamespace(
        queue=SimpleNamespace(
            worker_lock_ttl_seconds=120, rate_search_queue="rate-search", job_timeout_seconds=600
        ),
        webcargo=SimpleNamespace(
            startup_unreachable_max_wait_seconds=120.0,
            mode=WebCargoMode.BROWSER,
            keepalive_interval_seconds=0,
        ),
    )
    monkeypatch.setattr(worker_main, "acquire_worker_lock", lambda _s: _Lock())
    monkeypatch.setattr(worker_main, "LockHeartbeat", _Heartbeat)
    monkeypatch.setattr(worker_main, "LoopWatchdog", _Watchdog)
    monkeypatch.setattr(
        worker_main, "build_provider", lambda _s: SimpleNamespace(close=lambda: None)
    )
    monkeypatch.setattr(worker_main, "_authenticate_with_retry", _auth)
    monkeypatch.setattr(worker_main, "clear_worker_status", lambda _s: None)
    monkeypatch.setattr(worker_main, "_drain_pending_requeue", lambda _s: None)
    monkeypatch.setattr(worker_main, "build_redis", lambda _s: object())
    monkeypatch.setattr(worker_main, "Queue", lambda *a, **k: object())
    monkeypatch.setattr(worker_main, "_LockRefreshingWorker", _Worker)
    monkeypatch.setattr(worker_main, "publish_worker_needs_login", lambda _s: None)
    return worker_main.run_worker(settings), order  # type: ignore[arg-type]


def test_the_watchdog_is_armed_after_sign_in_and_stopped_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, order = _run(monkeypatch, authenticate=lambda: None)

    assert code == 0
    assert order == [
        "authenticate",
        "watchdog armed (795s)",
        "watchdog started",
        "work",
        "lock released",
        "watchdog stopped",
    ]


def test_a_worker_that_parks_for_sign_in_never_arms_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _lost() -> None:
        raise WebCargoSessionLost("login page")

    code, order = _run(monkeypatch, authenticate=_lost)

    assert code == worker_main.EXIT_NEEDS_LOGIN
    assert not any(step.startswith("watchdog") for step in order)

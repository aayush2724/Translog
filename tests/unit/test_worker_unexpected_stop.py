"""A job loop that ends on its own is a failure, so the worker is restarted.

2026-10-19 11:35 UTC: Upstash answered the worker's blocking dequeue with
``ResponseError: caller gone``. RQ catches any exception in its loop, logs
"found an unhandled exception, quitting..." and returns normally, so
`run_worker` returned 0, the entrypoint logged "worker stopped cleanly", and
Railway (restart ON_FAILURE) left the worker down until a person redeployed.

Now a loop that ends without a stop request exits `EXIT_UNEXPECTED_STOP` (70),
which the entrypoint and Railway treat as a failure and restart. A requested
stop (SIGTERM/SIGINT) still exits 0, and a session loss still exits 78.
"""

from __future__ import annotations

import signal
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from rq import Queue
from rq.exceptions import StopRequested

from translog_quote.config import WebCargoMode
from translog_quote.errors import WebCargoSessionLost
from translog_quote.interface.worker import main as worker_main
from translog_quote.interface.worker.main import EXIT_UNEXPECTED_STOP, _LockRefreshingWorker


def _rq_worker() -> _LockRefreshingWorker:
    conn = MagicMock()
    conn.connection_pool.connection_kwargs = {}
    return _LockRefreshingWorker([Queue("rate-search", connection=conn)], connection=conn)


@pytest.mark.filterwarnings("ignore:CLIENT LIST command not supported")
def test_a_new_worker_has_not_been_asked_to_stop() -> None:
    assert _rq_worker().stop_was_requested is False


@pytest.mark.filterwarnings("ignore:CLIENT LIST command not supported")
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_a_stop_signal_is_recorded_even_when_rq_stops_by_raising(signum: int) -> None:
    """Idle, RQ stops by raising StopRequested without setting its own flag;
    the handler still records that the stop was asked for."""
    worker = _rq_worker()
    try:
        worker.request_stop(signum, None)
    except StopRequested:
        pass
    finally:
        signal.signal(signal.SIGINT, signal.default_int_handler)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)

    assert worker.stop_was_requested is True


def test_the_exit_code_is_a_failure_and_not_the_parking_code() -> None:
    assert EXIT_UNEXPECTED_STOP == 70  # EX_SOFTWARE
    assert EXIT_UNEXPECTED_STOP not in (
        0,
        worker_main.EXIT_NEEDS_LOGIN,
        worker_main.EXIT_UNREACHABLE,
    )


# --- run_worker: which exit code for which ending -------------------------------------


def _settings() -> Any:
    return SimpleNamespace(
        queue=SimpleNamespace(
            worker_lock_ttl_seconds=120, rate_search_queue="rate-search", job_timeout_seconds=600
        ),
        webcargo=SimpleNamespace(
            startup_unreachable_max_wait_seconds=120.0,
            mode=WebCargoMode.BROWSER,
            keepalive_interval_seconds=0,
        ),
    )


def _run(monkeypatch: pytest.MonkeyPatch, work: Any) -> tuple[int, dict[str, Any]]:
    """The real `run_worker` with every Redis/browser edge stubbed and the RQ
    worker replaced by one whose `work()` is ``work(self, handler)``."""
    seen: dict[str, Any] = {}

    class _Lock:
        def release(self) -> None:
            seen["released"] = True

    class _Heartbeat:
        def __init__(self, *a: object, **k: object) -> None:
            pass

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    class _Worker:
        def __init__(self, *a: object, exception_handlers: list[Any], **k: object) -> None:
            self.stop_was_requested = False
            self._handler = exception_handlers[0]

        def work(self, **_kw: object) -> None:
            work(self, self._handler)

    monkeypatch.setattr(worker_main, "acquire_worker_lock", lambda _s: _Lock())
    monkeypatch.setattr(worker_main, "LockHeartbeat", _Heartbeat)
    monkeypatch.setattr(
        worker_main, "build_provider", lambda _s: SimpleNamespace(close=lambda: None)
    )
    monkeypatch.setattr(worker_main, "_authenticate_with_retry", lambda *_a, **_k: None)
    monkeypatch.setattr(worker_main, "clear_worker_status", lambda _s: None)
    monkeypatch.setattr(worker_main, "_drain_pending_requeue", lambda _s: None)
    monkeypatch.setattr(worker_main, "build_redis", lambda _s: object())
    monkeypatch.setattr(worker_main, "Queue", lambda *a, **k: object())
    monkeypatch.setattr(worker_main, "_LockRefreshingWorker", _Worker)
    monkeypatch.setattr(worker_main, "_stop_worker_on_lock_loss", lambda _e: None)
    monkeypatch.setattr(worker_main, "record_pending_requeue", lambda *_a: None)
    monkeypatch.setattr(worker_main, "_requeue_failed_at_front", lambda *_a: None)
    monkeypatch.setattr(
        worker_main, "publish_worker_needs_login", lambda _s: seen.__setitem__("needs_login", True)
    )
    return worker_main.run_worker(_settings()), seen


def test_a_loop_that_ends_on_its_own_exits_70_so_it_is_restarted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RQ swallowed an error ("caller gone") and returned; nobody asked to stop."""
    code, seen = _run(monkeypatch, lambda _worker, _handler: None)

    assert code == EXIT_UNEXPECTED_STOP
    assert seen.get("released") is True  # the lock is still released on the way out
    assert "needs_login" not in seen  # not a sign-in problem


def test_a_requested_stop_still_exits_0(monkeypatch: pytest.MonkeyPatch) -> None:
    def stopped(worker: Any, _handler: Any) -> None:
        worker.stop_was_requested = True  # Railway's SIGTERM on a redeploy

    code, _ = _run(monkeypatch, stopped)

    assert code == 0


def test_a_session_loss_still_exits_78_not_70(monkeypatch: pytest.MonkeyPatch) -> None:
    def lost(worker: Any, handler: Any) -> None:
        handler(SimpleNamespace(id="rate-search-1"), WebCargoSessionLost, WebCargoSessionLost("x"))
        worker.stop_was_requested = True  # the self-SIGINT that follows

    code, seen = _run(monkeypatch, lost)

    assert code == worker_main.EXIT_NEEDS_LOGIN == 78
    assert seen.get("needs_login") is True

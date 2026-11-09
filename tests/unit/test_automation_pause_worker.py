"""The desk-wide pause as the queue, the worker, the API and the health check
see it.

The web session stops at its own gate; this is the rest of the system: the ONE
enqueue path refuses while paused (or while the flag cannot be read), the
worker holds at RQ's between-jobs checkpoint without touching anything queued,
a job already running is never interrupted, a keep-alive may still go so the
WebCargo sign-in survives a long pause, the API answers 503, and the health
check names the pause.

No real Redis, RQ loop or browser: fakes and monkeypatches throughout.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tests.unit.fake_redis import FakeRedis
from tests.unit.test_ops_healthcheck import _KeysConn
from tests.unit.test_rate_search_jobs import request as job_request

from translog_quote.config import WebCargoMode
from translog_quote.errors import AutomationPaused
from translog_quote.interface.jobs import queue
from translog_quote.interface.jobs.automation import (
    AUTOMATION_PAUSE_KEY,
    AutomationStatus,
    PauseRecord,
    RedisAutomationControl,
)
from translog_quote.interface.worker import jobs
from translog_quote.interface.worker import main as worker_main
from translog_quote.ops import healthcheck as hc

AT = datetime(2026, 10, 29, 9, 0, tzinfo=UTC)
PAUSED = AutomationStatus.paused_by(PauseRecord(by="Dana", at=AT, reason="page changed"))
RUNNING = AutomationStatus.running()
UNKNOWN = AutomationStatus.unknown("ConnectionError")


def _paused_redis() -> FakeRedis:
    redis = FakeRedis()
    RedisAutomationControl(redis).pause(by="Dana", reason="page changed", at=AT)
    return redis


def _queue_settings() -> Any:
    return SimpleNamespace(
        queue=SimpleNamespace(
            rate_search_queue="rate-search",
            job_timeout_seconds=600,
            result_ttl_seconds=60,
            failure_ttl_seconds=60,
            worker_lock_key="lock",
            worker_lock_ttl_seconds=120,
            redis_url="redis://fake:6379/0",
        ),
        webcargo=SimpleNamespace(
            startup_unreachable_max_wait_seconds=120.0,
            mode=WebCargoMode.BROWSER,
            keepalive_interval_seconds=1800,
        ),
    )


# --- the one enqueue path ---------------------------------------------------------


def test_enqueue_refuses_while_paused_before_handing_out_a_job_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = _paused_redis()
    monkeypatch.setattr(queue, "build_redis", lambda _settings: redis)
    looked_up: list[str] = []
    monkeypatch.setattr(queue, "_fetch_rq_job", lambda job_id, _c: looked_up.append(job_id))

    with pytest.raises(AutomationPaused, match="paused by Dana"):
        queue.enqueue_rate_search(job_request(), _queue_settings())

    assert looked_up == [], "refused before the idempotent join: no job id is handed out"


def test_enqueue_refuses_when_the_flag_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Down(FakeRedis):
        def get(self, name: str) -> bytes | None:
            raise ConnectionError("down")

    monkeypatch.setattr(queue, "build_redis", lambda _settings: _Down())

    with pytest.raises(AutomationPaused, match="could not be read"):
        queue.enqueue_rate_search(job_request(), _queue_settings())


def test_enqueue_proceeds_while_running(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = FakeRedis()
    monkeypatch.setattr(queue, "build_redis", lambda _settings: redis)
    monkeypatch.setattr(queue, "_fetch_rq_job", lambda *_a: None)
    recorded: dict[str, Any] = {}

    class _Queue:
        def __init__(self, name: str, connection: Any) -> None:
            recorded["name"] = name

        def enqueue(self, *_a: object, **kwargs: object) -> None:
            recorded["kwargs"] = kwargs

    monkeypatch.setattr("rq.Queue", _Queue)

    job_id, created = queue.enqueue_rate_search(job_request(), _queue_settings())

    assert created is True
    assert job_id == job_request().idempotency_key()
    assert recorded["name"] == "rate-search"
    assert recorded["kwargs"]["job_id"] == job_id  # type: ignore[index]


# --- the worker's hold -------------------------------------------------------------


class _Scripted:
    """A control that answers a scripted sequence of statuses, the last repeating."""

    def __init__(self, *states: AutomationStatus) -> None:
        self._states = list(states)
        self.reads = 0

    def status(self) -> AutomationStatus:
        self.reads += 1
        if len(self._states) > 1:
            return self._states.pop(0)
        return self._states[0]


def _held_worker(
    control: Any, *, head: tuple[str, ...] = (), stop_after: int | None = None
) -> Any:
    """A ``_LockRefreshingWorker`` without RQ's constructor: only the attributes
    the hold reads, with the broker calls recorded instead of made."""
    worker = object.__new__(worker_main._LockRefreshingWorker)
    worker._automation = control
    worker._stop_requested = False
    worker.stop_was_requested = False
    worker._pause_poll = 5.0
    worker._worker_lock = None
    worker.sleeps = []
    worker.states = []
    worker.beats = 0

    def _sleep(seconds: float) -> None:
        worker.sleeps.append(seconds)
        if stop_after is not None and len(worker.sleeps) >= stop_after:
            worker._stop_requested = True

    worker._sleep = _sleep
    worker.set_state = lambda state: worker.states.append(state)
    worker.heartbeat = lambda: setattr(worker, "beats", worker.beats + 1)
    worker.queues = [SimpleNamespace(get_job_ids=lambda offset, length: list(head)[:length])]
    return worker


def test_the_worker_holds_between_jobs_while_paused_and_releases_on_resume() -> None:
    worker = _held_worker(_Scripted(PAUSED, PAUSED, RUNNING))

    worker._hold_while_automation_paused()

    assert worker.sleeps == [5.0, 5.0], "two reads said paused; the third released"
    assert worker.states == [worker_main.WorkerStatus.SUSPENDED, worker_main.WorkerStatus.IDLE]
    assert worker.beats == 2, "RQ's own registration is kept alive while held"


def test_a_running_flag_never_holds() -> None:
    worker = _held_worker(_Scripted(RUNNING))
    worker._hold_while_automation_paused()
    assert worker.sleeps == []
    assert worker.states == []


def test_an_unreadable_flag_holds_the_worker_too() -> None:
    worker = _held_worker(_Scripted(UNKNOWN, RUNNING))
    worker._hold_while_automation_paused()
    assert worker.sleeps == [5.0], "unknown is never permission to dequeue"


def test_a_stop_request_ends_the_hold() -> None:
    worker = _held_worker(_Scripted(PAUSED), stop_after=3)
    worker._hold_while_automation_paused()
    assert len(worker.sleeps) == 3
    assert worker.states[-1] == worker_main.WorkerStatus.IDLE


def test_the_workers_own_stop_flag_ends_the_hold_too() -> None:
    """RQ sets `_stop_requested` only from a BUSY state; a signal during the
    hold sets the class's own flag, and that must end the loop as well."""
    worker = _held_worker(_Scripted(PAUSED))
    worker.stop_was_requested = True
    worker._hold_while_automation_paused()
    assert worker.sleeps == []


def test_a_worker_without_a_flag_never_holds() -> None:
    worker = _held_worker(None)
    worker._hold_while_automation_paused()
    assert worker.sleeps == []


def test_a_keep_alive_at_the_head_runs_during_the_pause_but_a_client_job_waits() -> None:
    keepalive_next = _held_worker(_Scripted(PAUSED), head=(f"{jobs.KEEPALIVE_JOB_PREFIX}abc",))
    keepalive_next._hold_while_automation_paused()
    assert keepalive_next.sleeps == [], "a keep-alive searches nothing: let it through"

    client_next = _held_worker(_Scripted(PAUSED, RUNNING), head=("rate-search-123",))
    client_next._hold_while_automation_paused()
    assert client_next.sleeps == [5.0], "a client search waits for the resume"


def test_two_workers_on_one_store_hold_together_and_release_together() -> None:
    redis = _paused_redis()
    for _ in range(2):
        held = _held_worker(RedisAutomationControl(redis), stop_after=1)
        held._hold_while_automation_paused()
        assert held.sleeps == [5.0], "both instances read the same flag"

    RedisAutomationControl(redis).resume(by="Ravi", at=AT)

    for _ in range(2):
        released = _held_worker(RedisAutomationControl(redis))
        released._hold_while_automation_paused()
        assert released.sleeps == []


def test_a_broker_blip_in_the_heartbeat_or_state_write_keeps_the_hold() -> None:
    worker = _held_worker(_Scripted(PAUSED, RUNNING))

    def _boom(*_a: object) -> None:
        raise ConnectionError("down")

    worker.heartbeat = _boom
    worker.set_state = _boom

    worker._hold_while_automation_paused()  # neither error escapes

    assert worker.sleeps == [5.0]


def test_rqs_own_suspension_check_still_runs_first(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        worker_main.SimpleWorker,
        "check_for_suspension",
        lambda self, burst: seen.append(("rq", burst)),
    )
    worker = _held_worker(_Scripted(PAUSED, RUNNING))

    worker.check_for_suspension(False)

    assert seen == [("rq", False)], "`rq suspend` keeps working exactly as before"
    assert worker.sleeps == [5.0], "then the desk-wide pause is honoured"


class _PoppedQueue:
    """The queue a popped job came from: records what is pushed back, and the
    intermediate-list removal, through the one pipeline the worker uses."""

    def __init__(self) -> None:
        self.name = "rate-search"
        self.intermediate_queue_key = "rq:queue:rate-search:intermediate"
        self.ops: list[tuple[Any, ...]] = []
        self.executed = 0
        self.connection = SimpleNamespace(pipeline=self._pipeline)

    def push_job_id(self, job_id: str, pipeline: Any = None, at_front: bool = False) -> None:
        self.ops.append(("push", job_id, at_front, pipeline is not None))

    def _pipeline(self) -> Any:
        queue = self

        class _Pipe:
            def __enter__(self) -> _Pipe:
                return self

            def __exit__(self, *_a: object) -> None:
                pass

            def lrem(self, key: str, count: int, value: str) -> None:
                queue.ops.append(("lrem", key, count, value))

            def execute(self) -> None:
                queue.executed += 1

        return _Pipe()


def _job(job_id: str) -> Any:
    return SimpleNamespace(id=job_id)


def test_a_client_search_popped_while_paused_goes_back_to_the_head_unexecuted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The exact boundary: RQ's dequeue blocks waiting for work, so a pause set
    meanwhile is only seen when a job arrives — and that job must not run."""
    executed: list[object] = []
    monkeypatch.setattr(
        worker_main.SimpleWorker, "execute_job", lambda self, job, q: executed.append(job.id)
    )
    refreshed: list[int] = []
    worker = _held_worker(_Scripted(PAUSED))
    worker._worker_lock = SimpleNamespace(refresh=lambda: refreshed.append(1))
    queue = _PoppedQueue()

    worker.execute_job(_job("rate-search-1"), queue)

    assert executed == [], "not started"
    assert refreshed == [1], "the single-worker lease is still refreshed first"
    assert queue.ops == [
        ("push", "rate-search-1", True, True),
        ("lrem", queue.intermediate_queue_key, 1, "rate-search-1"),
    ], "back at the FRONT and out of RQ's intermediate list, in one transaction"
    assert queue.executed == 1


def test_returning_a_job_survives_one_broker_blip_and_stops_loudly_on_a_persistent_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from redis.exceptions import ConnectionError as RedisConnectionError

    monkeypatch.setattr(worker_main.SimpleWorker, "execute_job", lambda self, job, q: None)

    class _Blippy(_PoppedQueue):
        def __init__(self, failures: int) -> None:
            super().__init__()
            self.failures = failures

        def _pipeline(self) -> Any:
            queue = self
            pipe = super()._pipeline()
            original = pipe.execute

            def execute() -> None:
                if queue.failures:
                    queue.failures -= 1
                    raise RedisConnectionError("Connection closed by server")
                original()

            pipe.execute = execute
            return pipe

    blip = _Blippy(1)
    worker = _held_worker(_Scripted(PAUSED))
    worker.execute_job(_job("rate-search-5"), blip)
    assert blip.executed == 1, "returned on the second attempt"
    assert worker.sleeps == [0.2], "the queue's own backoff, through the injected sleep"

    down = _Blippy(10)
    with pytest.raises(RedisConnectionError):
        _held_worker(_Scripted(PAUSED)).execute_job(_job("rate-search-6"), down)
    assert down.executed == 0, "never ran the job, never pretended to have returned it"


def test_an_unreadable_flag_returns_a_popped_search_too(monkeypatch: pytest.MonkeyPatch) -> None:
    executed: list[object] = []
    monkeypatch.setattr(
        worker_main.SimpleWorker, "execute_job", lambda self, job, q: executed.append(job.id)
    )
    worker = _held_worker(_Scripted(UNKNOWN))
    queue = _PoppedQueue()

    worker.execute_job(_job("rate-search-2"), queue)

    assert executed == []
    assert queue.ops[0] == ("push", "rate-search-2", True, True)


def test_a_popped_keep_alive_still_runs_while_paused(monkeypatch: pytest.MonkeyPatch) -> None:
    executed: list[object] = []
    monkeypatch.setattr(
        worker_main.SimpleWorker, "execute_job", lambda self, job, q: executed.append(job.id)
    )
    worker = _held_worker(_Scripted(PAUSED))
    queue = _PoppedQueue()

    worker.execute_job(_job(f"{jobs.KEEPALIVE_JOB_PREFIX}abc"), queue)

    assert executed == [f"{jobs.KEEPALIVE_JOB_PREFIX}abc"]
    assert queue.ops == []


def test_a_popped_search_runs_while_running(monkeypatch: pytest.MonkeyPatch) -> None:
    executed: list[object] = []
    monkeypatch.setattr(
        worker_main.SimpleWorker, "execute_job", lambda self, job, q: executed.append(job.id)
    )
    worker = _held_worker(_Scripted(RUNNING))
    queue = _PoppedQueue()

    worker.execute_job(_job("rate-search-3"), queue)

    assert executed == ["rate-search-3"]
    assert queue.ops == []


def test_a_job_whose_execution_has_begun_is_never_interrupted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pause landing DURING a search changes nothing for that search: it
    completes, is not returned to the queue, and the hold applies to the next."""
    control = _Scripted(RUNNING)
    finished: list[str] = []

    def _run(self: Any, job: Any, q: Any) -> None:
        control._states = [PAUSED]  # the operator pauses mid-search
        finished.append(job.id)

    monkeypatch.setattr(worker_main.SimpleWorker, "execute_job", _run)
    # The scripted control answers "paused" for good after the flip, so the
    # between-jobs hold below is bounded by a stop request after one tick.
    worker = _held_worker(control, stop_after=1)
    queue = _PoppedQueue()

    worker.execute_job(_job("rate-search-4"), queue)

    assert finished == ["rate-search-4"], "ran to completion"
    assert queue.ops == [], "not returned to the queue"
    assert worker.sleeps == [], "execute_job itself never holds"
    worker._hold_while_automation_paused()  # the next between-jobs checkpoint
    assert worker.sleeps == [5.0], "...and the hold takes it from there"


# --- the keep-alive under a pause --------------------------------------------------


class _FakeQueue:
    def __init__(self, ids: list[str]) -> None:
        self.ids = ids
        self.name = "rate-search"
        self.connection = None
        self.enqueued: list[dict[str, Any]] = []

    @property
    def count(self) -> int:
        return len(self.ids)

    def get_job_ids(self, offset: int = 0, length: int = -1) -> list[str]:
        return self.ids[offset:] if length < 0 else self.ids[offset : offset + length]

    def enqueue(self, *_a: object, **kwargs: Any) -> None:
        self.enqueued.append(kwargs)


def _nothing_started(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Registry:
        count = 0

        def __init__(self, name: str, connection: Any) -> None:
            pass

    monkeypatch.setattr("rq.registry.StartedJobRegistry", _Registry)


def test_queue_idle_under_a_pause_ignores_waiting_client_jobs_but_not_a_queued_keep_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _nothing_started(monkeypatch)
    waiting = _FakeQueue(["rate-search-1", "rate-search-2"])
    assert worker_main._queue_idle(waiting) is False, "unchanged while running"
    assert worker_main._queue_idle(waiting, paused=True) is True

    one_already = _FakeQueue([f"{jobs.KEEPALIVE_JOB_PREFIX}x", "rate-search-1"])
    assert worker_main._queue_idle(one_already, paused=True) is False, "one at a time"


def test_a_keep_alive_is_queued_at_the_front_under_a_pause() -> None:
    settings = SimpleNamespace(queue=SimpleNamespace(job_timeout_seconds=600))
    held = _FakeQueue([])
    worker_main._enqueue_keepalive(held, settings, at_front=True)  # type: ignore[arg-type]
    assert held.enqueued[0]["at_front"] is True

    running = _FakeQueue([])
    worker_main._enqueue_keepalive(running, settings)  # type: ignore[arg-type]
    assert running.enqueued[0]["at_front"] is False


def test_run_worker_hands_the_worker_and_the_keep_alive_the_shared_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real `run_worker`, with the broker, lock, browser and RQ loop replaced:
    the worker is built with the pause flag, and the keep-alive scheduler reads it."""
    redis = _paused_redis()
    rq_queue = _FakeQueue(["rate-search-1"])
    built: dict[str, Any] = {}
    _nothing_started(monkeypatch)

    class _Worker:
        def __init__(self, *_a: object, **kwargs: Any) -> None:
            built.update(kwargs)
            self.stop_was_requested = True

        def work(self, **_kw: object) -> None:
            pass

    class _KeepAlive:
        def __init__(self, **kwargs: Any) -> None:
            built["is_idle"] = kwargs["is_idle"]
            built["enqueue"] = kwargs["enqueue"]

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    idle = SimpleNamespace(start=lambda: None, stop=lambda: None, release=lambda: None)
    monkeypatch.setattr(worker_main, "acquire_worker_lock", lambda _s: idle)
    monkeypatch.setattr(worker_main, "LockHeartbeat", lambda *a, **k: idle)
    monkeypatch.setattr(worker_main, "SessionKeepAlive", _KeepAlive)
    monkeypatch.setattr(worker_main, "build_provider", lambda _s: SimpleNamespace(close=None))
    monkeypatch.setattr(worker_main, "_authenticate_with_retry", lambda *_a, **_k: None)
    monkeypatch.setattr(worker_main, "clear_worker_status", lambda _s: None)
    monkeypatch.setattr(worker_main, "_drain_pending_requeue", lambda _s: None)
    monkeypatch.setattr(worker_main, "build_redis", lambda _s: redis)
    monkeypatch.setattr(worker_main, "Queue", lambda *a, **k: rq_queue)
    monkeypatch.setattr(worker_main, "_LockRefreshingWorker", _Worker)

    assert worker_main.run_worker(_queue_settings()) == 0

    automation = built["automation"]
    assert isinstance(automation, RedisAutomationControl)
    assert automation.status().state == "paused", "the worker reads the flag the web wrote"
    assert built["is_idle"]() is True, "paused: waiting client jobs do not block a keep-alive"
    # The flag is read ONCE per tick: a resume landing between idle() and
    # enqueue() does not change where this tick's keep-alive goes.
    RedisAutomationControl(redis).resume(by="Ravi", at=AT)
    built["enqueue"]()
    assert rq_queue.enqueued[-1]["at_front"] is True


# --- the API service ----------------------------------------------------------------


def test_the_api_refuses_new_work_with_503_while_paused(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from translog_quote.config import Settings
    from translog_quote.interface.api import app as app_module

    def _refuse(request: object, settings: object) -> tuple[str, bool]:
        raise AutomationPaused("no rate search can be queued: automation is paused by Dana")

    monkeypatch.setattr(app_module, "enqueue_rate_search", _refuse)
    client = TestClient(
        app_module.create_app(Settings(_env_file=None), api_token="drill-token"),  # type: ignore[call-arg]
        headers={"Authorization": "Bearer drill-token"},
    )

    response = client.post("/api/rate-search", json=job_request().model_dump(mode="json"))

    assert response.status_code == 503
    assert "paused by Dana" in response.json()["detail"]


# --- the health check ---------------------------------------------------------------


def _finding(conn: _KeysConn) -> Any:
    return next(f for f in hc.check_keys(conn, "lockkey") if f.check == "5 automation")


class _KeysWithAudit(_KeysConn):
    """The keys fake plus the shared audit list, so the finding can name the
    last pause/resume."""

    def __init__(self, mapping: dict[str, object], audit: list[bytes]) -> None:
        super().__init__(mapping)
        self._audit = audit

    def lrange(self, _key: str, start: int, end: int) -> list[bytes]:
        return self._audit[start:] if end == -1 else self._audit[start : end + 1]


def test_the_health_check_names_the_pause_state() -> None:
    running = _finding(_KeysConn({"lockkey": b"tok"}))
    assert running.verdict == hc.PASS
    assert "running" in running.detail
    assert "last:" not in running.detail, "no audit to read on a bare connection"

    flag = PauseRecord(by="Dana", at=AT, reason="page changed").model_dump_json().encode()
    paused = _finding(_KeysConn({"lockkey": b"tok", AUTOMATION_PAUSE_KEY: flag}))
    assert paused.verdict == hc.WARN
    assert "Dana" in paused.detail and "page changed" in paused.detail

    broken = _finding(_KeysConn({AUTOMATION_PAUSE_KEY: b"garbage"}))
    assert broken.verdict == hc.FAIL
    assert "UNREADABLE" in broken.detail


def test_the_health_check_names_who_last_paused_or_resumed() -> None:
    redis = FakeRedis()
    control = RedisAutomationControl(redis)
    control.pause(by="Dana", reason="x", at=AT)
    control.resume(by="Ravi", at=AT)
    audit = redis.lrange("translog:automation:audit", 0, -1)

    finding = _finding(_KeysWithAudit({"lockkey": b"tok"}, audit))

    assert finding.verdict == hc.PASS
    assert "last: automation_resumed by Ravi" in finding.detail

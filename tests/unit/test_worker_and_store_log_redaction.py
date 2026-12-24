"""Audit items 4 and 8: what the rate-search worker and the stores log.

RQ logs a job's description (its call string: the shipment) when it dequeues
and completes a job, and on a failure the whole traceback plus the job's
arguments. The stores log a pydantic error's text, which quotes the stored
input. Each test plants a canary and proves it appears in no log record, no
record attribute and nothing written to the terminal, and that the line a
person needs (job id, failure class and place) is still logged.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from rq import Queue
from tests.unit.fake_redis import FakeRedis
from tests.unit.test_end_to_end_pipeline import redis_url  # noqa: F401 - fixture

from translog_quote.errors import PermanentFailure
from translog_quote.interface.worker.main import _LockRefreshingWorker

CANARY = "canary-5b19e0"


def _leaks(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.name
        for r in caplog.records
        if CANARY in r.getMessage() or CANARY in repr(r.__dict__) or CANARY in str(r.exc_text)
    ]


# --- jobs run by the worker (module level so RQ can import them) ----------------


def failing_search(shipment: dict[str, Any]) -> None:
    try:
        raise ValueError(f"page said {shipment['origin']}")
    except ValueError as inner:
        raise PermanentFailure(f"WebCargo offered nothing for {CANARY}") from inner


def succeeding_search(shipment: dict[str, Any]) -> dict[str, Any]:
    return {"rates": [], "origin": shipment["origin"]}


def _mock_worker(**kwargs: Any) -> _LockRefreshingWorker:
    conn = MagicMock()
    conn.connection_pool.connection_kwargs = {}
    return _LockRefreshingWorker([Queue("rate-search", connection=conn)], connection=conn, **kwargs)


@pytest.mark.filterwarnings("ignore:CLIENT LIST command not supported")
def test_the_worker_does_not_log_job_descriptions_by_default() -> None:
    assert _mock_worker().log_job_description is False
    assert _mock_worker(log_job_description=True).log_job_description is True


@pytest.mark.filterwarnings("ignore:CLIENT LIST command not supported")
def test_a_real_worker_logs_job_ids_and_failure_class_never_the_shipment(
    redis_url: str,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    from redis import Redis

    connection = Redis.from_url(redis_url)
    queue = Queue("rate-search", connection=connection)
    shipment = {"origin": f"Delhi {CANARY}", "weight_kg": 500}
    # The default description is the call string, canary included: the worker
    # must not print it whatever the enqueuer chose.
    failed = queue.enqueue(failing_search, shipment, failure_ttl=60)
    done = queue.enqueue(succeeding_search, shipment, result_ttl=60)

    with caplog.at_level(logging.DEBUG):
        _LockRefreshingWorker([queue], connection=connection).work(burst=True)
    printed = capfd.readouterr()

    # RQ logs a job's return value (the query) at DEBUG; that stays silent
    # only because RQ's own logger is at INFO, which this pins.
    assert logging.getLogger("rq.worker").level == logging.INFO
    assert _leaks(caplog) == []
    assert CANARY not in caplog.text
    assert CANARY not in printed.out and CANARY not in printed.err
    assert all(r.exc_info is None for r in caplog.records if r.levelno >= logging.ERROR)
    failures = [r.getMessage() for r in caplog.records if "failed:" in r.getMessage()]
    assert len(failures) == 1, failures
    assert failures[0].startswith(f"worker: job {failed.id} (")
    assert "failing_search) failed: PermanentFailure raised in " in failures[0]
    assert ".py:" in failures[0] and " in failing_search " in failures[0]
    assert failures[0].endswith("(cause: ValueError)")
    assert any(done.id in r.getMessage() for r in caplog.records), "completion still names the job"

    # What RQ stores for the desk is unchanged: its last line is the failure's
    # own sentence, which the desk shows as the rate failure.
    failed.refresh()
    assert failed.get_status() == "failed"
    from translog_quote.interface.jobs.queue import _failure_summary

    assert _failure_summary(failed.exc_info).endswith(f"WebCargo offered nothing for {CANARY}")
    connection.close()


@pytest.mark.filterwarnings("ignore:CLIENT LIST command not supported")
def test_the_exception_handlers_still_run_in_rq_order(caplog: pytest.LogCaptureFixture) -> None:
    calls: list[str] = []

    def first(job: Any, *exc_info: Any) -> None:
        calls.append("first")  # None falls through, as in RQ

    def stopper(job: Any, *exc_info: Any) -> bool:
        calls.append("stopper")
        return False  # stops the rest (the session-lost handler relies on this)

    def never(job: Any, *exc_info: Any) -> bool:
        calls.append("never")
        return True

    worker = _mock_worker(exception_handlers=[first, stopper, never])

    class _Unreadable:
        id = "job-x"

        @property
        def func_name(self) -> str:
            from rq.exceptions import DeserializationError

            raise DeserializationError(CANARY)

    try:
        raise PermanentFailure(CANARY)
    except PermanentFailure as exc:
        with caplog.at_level(logging.DEBUG):
            worker.handle_exception(_Unreadable(), type(exc), exc, exc.__traceback__)

    assert calls == ["first", "stopper"]
    assert _leaks(caplog) == []
    line = next(r.getMessage() for r in caplog.records if "failed:" in r.getMessage())
    assert line.startswith("worker: job job-x (<DeserializationError>) failed: PermanentFailure")


def test_a_queued_search_carries_a_description_without_the_shipment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Set at enqueue, so the worker already deployed (which still logs
    descriptions) prints this instead of the shipment."""
    from tests.unit.test_automation_pause_worker import _queue_settings, job_request

    from translog_quote.interface.jobs import queue

    monkeypatch.setattr(queue, "build_redis", lambda _settings: FakeRedis())
    monkeypatch.setattr(queue, "_fetch_rq_job", lambda *_a: None)
    recorded: dict[str, Any] = {}

    class _Queue:
        def __init__(self, name: str, connection: Any) -> None:
            pass

        def enqueue(self, *args: object, **kwargs: object) -> None:
            recorded.update(kwargs, args=args)

    monkeypatch.setattr("rq.Queue", _Queue)
    job_id, _ = queue.enqueue_rate_search(job_request(), _queue_settings())

    assert recorded["description"] == f"rate search {job_id}"
    assert job_request().origin not in str(recorded["description"])


# --- stores: a corrupt record's text never reaches the log -----------------------

_BAD_QUARANTINE = json.dumps([{"gmail_id": f"id-{CANARY}", "internal_ts": f"not a date {CANARY}"}])
_BAD_DEMONSTRATION = json.dumps({"started_at": f"not a date {CANARY}", "unknown": CANARY})


def _assert_store_line(caplog: pytest.LogCaptureFixture, start: str) -> None:
    assert _leaks(caplog) == []
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith(start)]
    assert len(lines) == 1, [r.getMessage() for r in caplog.records]
    assert "(ValidationError raised in pydantic" in lines[0] or "(ValidationError at " in lines[0]


def test_a_corrupt_redis_quarantine_and_demonstration_log_class_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from translog_quote.interface.web.redis_state import RedisDemonstrationStore

    client = FakeRedis()
    probe = RedisDemonstrationStore(client, account_id="acct")
    client.set(probe._quarantine_key, _BAD_QUARANTINE)  # type: ignore[attr-defined]
    client.set(probe.path, _BAD_DEMONSTRATION)
    with caplog.at_level(logging.DEBUG):
        store = RedisDemonstrationStore(client, account_id="acct")

    assert store.quarantine_records == ()
    _assert_store_line(caplog, "Could not read translog:store:acct:quarantine")
    _assert_store_line(caplog, "Could not read translog:store:acct:watermark")


def test_a_corrupt_demonstration_file_and_quarantine_file_log_class_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from translog_quote.interface.web import demonstration

    (tmp_path / demonstration.QUARANTINE_FILE).write_text(_BAD_QUARANTINE, encoding="utf-8")
    (tmp_path / demonstration.DEMONSTRATION_FILE).write_text(_BAD_DEMONSTRATION, encoding="utf-8")
    with caplog.at_level(logging.DEBUG):
        store = demonstration.DemonstrationFile(tmp_path)

    assert store.quarantine_records == ()
    _assert_store_line(caplog, f"Could not read {tmp_path / demonstration.QUARANTINE_FILE}")
    _assert_store_line(caplog, f"Could not read {tmp_path / demonstration.DEMONSTRATION_FILE}")


def test_the_canary_reaches_the_validation_error_text() -> None:
    """Guards the store tests above: without the fix the canary would be logged."""
    from pydantic import ValidationError

    from translog_quote.interface.web.demonstration import Demonstration, QuarantineRecord

    with pytest.raises(ValidationError, match=CANARY):
        QuarantineRecord.model_validate(json.loads(_BAD_QUARANTINE)[0])
    with pytest.raises(ValidationError, match=CANARY):
        Demonstration.model_validate_json(_BAD_DEMONSTRATION)

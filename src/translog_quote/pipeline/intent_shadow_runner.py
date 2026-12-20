"""Runs the shadow intent engine off the polling path (M5-S2).

``read`` returns the regex reading before it does anything else, so routing is
byte for byte what it was. Only an UNCERTAIN reading is copied into a bounded
queue; one worker thread per mailbox spends a unit of the daily budget, runs the
M5-S1 shadow decider and stores its record.

Nothing here can touch a message, a request, a quotation, an approval or a send:
it holds no store, sink or workflow, only the budget and record ports. Every
failure is swallowed and logged by exception class name, never by message.

Bounds:

* one thread per runner, started on first use and never restarted while alive,
  so threads cannot accumulate; it exits after ``idle_seconds`` with nothing to
  do and restarts on the next job, so an idle or forgotten runner holds none;
  the model call runs on that same thread, so a slow call cannot be abandoned
  and left running;
* the queue holds ``queue_size`` jobs and drops the newest on overflow;
* a job older than ``max_age_seconds`` is dropped unread, so nothing waits long
  with customer text in memory;
* after any store failure the runner is silent for ``breaker_seconds``: no
  model call, no Redis command; after an unavailable provider (timeout, throttle,
  slow DNS) it pauses for ``provider_pause_seconds``, so an outage costs one blocked
  call, not one per queued message.
"""

from __future__ import annotations

import copy
import logging
import queue
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from translog_quote.domain.conversation.intent import MailIntent

if TYPE_CHECKING:
    from collections.abc import Callable

    from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord
    from translog_quote.domain.email import InboundFacts, RawEmail
    from translog_quote.domain.workflow import QuotationRequest
    from translog_quote.pipeline.intent_decider import IntentDecider, IntentReading
    from translog_quote.ports.clock import ClockPort
    from translog_quote.ports.intent_shadow import ShadowBudget, ShadowRecordSink

_log = logging.getLogger("translog.pipeline.intent_shadow_runner")
_POLL_SECONDS = 0.25


@dataclass(frozen=True, slots=True)
class _Job:
    email: RawEmail
    subject: str
    linked: QuotationRequest | None
    correlated: bool
    facts: InboundFacts
    queued_at: float


class ShadowRunner:
    """An ``IntentDecider`` that is exactly ``live`` as far as the router can tell."""

    def __init__(
        self,
        *,
        live: IntentDecider,
        make_inner: Callable[[Callable[[IntentShadowRecord], None]], IntentDecider],
        budget: ShadowBudget,
        records: ShadowRecordSink,
        clock: ClockPort,
        queue_size: int,
        max_age_seconds: float,
        breaker_seconds: float,
        idle_seconds: float = 30.0,
        provider_pause_seconds: float = 30.0,
        cancel: Callable[[], None] = lambda: None,
        release: Callable[[], None] = lambda: None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._live = live
        self._inner = make_inner(self._write)
        self._budget = budget
        self._records = records
        self._clock = clock
        self._queue: queue.Queue[_Job] = queue.Queue(maxsize=queue_size)
        self._max_age = max_age_seconds
        self._breaker_seconds = breaker_seconds
        self._idle_seconds = idle_seconds
        self._provider_pause = provider_pause_seconds
        self._provider_until = 0.0
        self._cancel = cancel
        self._release = release
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._count_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._closed = threading.Event()
        self._paused = False
        self._breaker_until = 0.0
        self.counts: dict[str, int] = dict.fromkeys(
            (
                "queued",
                "dropped_full",
                "dropped_stale",
                "skipped",
                "exhausted",
                "processed",
                "store_errors",
            ),
            0,
        )

    # -- the router's seam ---------------------------------------------------
    def read(
        self,
        email: RawEmail,
        *,
        subject: str,
        linked: QuotationRequest | None,
        correlated: bool,
        facts: InboundFacts,
    ) -> IntentReading:
        reading = self._live.read(
            email, subject=subject, linked=linked, correlated=correlated, facts=facts
        )
        if reading.intent is MailIntent.UNCERTAIN:
            try:
                self._submit(email, subject, linked, correlated, facts)
            except Exception as exc:  # noqa: BLE001 - shadow must never touch a message
                _log.warning("intent shadow submit failed (%s)", type(exc).__name__)
        return reading

    # -- controls ------------------------------------------------------------
    def set_paused(self, paused: bool) -> None:
        """Mirror the desk-wide automation pause: while paused, nothing is queued or run."""
        self._paused = paused

    def close(self, timeout: float = 2.0) -> None:
        """Stop. Idempotent. Queued jobs are discarded, a call in flight stops at its next chunk."""
        self._closed.set()
        self._drain()
        try:
            self._cancel()
        except Exception as exc:  # noqa: BLE001 - shutdown must not raise
            _log.warning("intent shadow cancel failed (%s)", type(exc).__name__)
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
            if thread.is_alive():
                return  # the call in flight ends within its own bound; the client is left to it
        try:
            self._release()
        except Exception as exc:  # noqa: BLE001 - shutdown must not raise
            _log.warning("intent shadow release failed (%s)", type(exc).__name__)

    # -- internals -----------------------------------------------------------
    def _bump(self, name: str) -> None:
        with self._count_lock:
            self.counts[name] += 1

    def _blocked(self) -> bool:
        return (
            self._closed.is_set()
            or self._paused
            or self._monotonic() < max(self._breaker_until, self._provider_until)
        )

    def _submit(
        self,
        email: RawEmail,
        subject: str,
        linked: QuotationRequest | None,
        correlated: bool,
        facts: InboundFacts,
    ) -> None:
        if self._blocked():
            self._bump("skipped")
            return
        job = _Job(
            copy.deepcopy(email),
            subject,
            copy.deepcopy(linked),
            correlated,
            facts,
            self._monotonic(),
        )
        try:
            self._queue.put_nowait(job)
        except queue.Full:
            self._bump("dropped_full")
            return
        self._bump("queued")
        self._ensure_thread()

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._closed.is_set() or (self._thread is not None and self._thread.is_alive()):
                return
            self._thread = threading.Thread(target=self._run, name="intent-shadow", daemon=True)
            self._thread.start()

    def _drain(self) -> None:
        try:
            while True:
                self._queue.get_nowait()
        except queue.Empty:
            pass

    def _run(self) -> None:
        idle_since = self._monotonic()
        while not self._closed.is_set():
            try:
                job = self._queue.get(timeout=_POLL_SECONDS)
            except queue.Empty:
                if self._monotonic() - idle_since >= self._idle_seconds:
                    with self._lock:
                        if self._queue.empty():
                            self._thread = None  # restarted by the next submit
                            return
                continue
            try:
                self._process(job)
            except Exception as exc:  # noqa: BLE001 - the worker must outlive any one job
                _log.warning("intent shadow job failed (%s)", type(exc).__name__)
            idle_since = self._monotonic()

    def _process(self, job: _Job) -> None:
        if self._blocked():
            self._bump("skipped")
            return
        if self._monotonic() - job.queued_at > self._max_age:
            self._bump("dropped_stale")
            return
        try:
            granted = self._budget.charge_inspection(self._clock.now())
        except Exception as exc:  # noqa: BLE001
            self._trip(exc)
            return
        if not granted:
            self._bump("exhausted")
            return
        self._inner.read(
            job.email,
            subject=job.subject,
            linked=job.linked,
            correlated=job.correlated,
            facts=job.facts,
        )
        self._bump("processed")

    def _write(self, record: IntentShadowRecord) -> None:
        if record.model_outcome == "unavailable":
            # Provider or network trouble (a timeout, a throttle, a slow resolver): stop
            # for a while, so one outage costs one blocked call, not one per message.
            self._provider_until = self._monotonic() + self._provider_pause
        try:
            self._records.put(record)
        except Exception as exc:  # noqa: BLE001
            self._trip(exc)

    def _trip(self, exc: Exception) -> None:
        self._bump("store_errors")
        self._breaker_until = self._monotonic() + self._breaker_seconds
        _log.warning(
            "intent shadow store failed (%s); shadow is silent for %ss",
            type(exc).__name__,
            self._breaker_seconds,
        )

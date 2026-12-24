"""The browser worker process: one queue, one worker, one persistent browser.

Startup order is the safety order:

    1. acquire the single-worker lock   (a second worker refuses loudly)
    2. build the provider ONCE          (persistent session, reused per job)
    3. consume the queue serially       (SimpleWorker: in-process, one job
                                         at a time)

`SimpleWorker` is deliberate and load-bearing: RQ's default worker forks a
child per job, and a forked child cannot drive the parent's browser. Running
jobs in this process is what lets one authenticated Chromium session serve
every job. It also makes execution strictly serial — one job must finish
before the next is dequeued — which is the concurrency=1 requirement: shared
session state, deterministic runs, controlled provider load, and failures
that are easy to reason about.
"""

from __future__ import annotations

import contextlib
import os
import signal
import sys
import threading
import time
from typing import TYPE_CHECKING, Any

from rq import Queue, SimpleWorker
from rq.worker import WorkerStatus

from translog_quote import bootstrap
from translog_quote.config import WebCargoMode
from translog_quote.interface.jobs import (
    AutomationControl,
    LockHeartbeat,
    RedisAutomationControl,
    WorkerLock,
    acquire_worker_lock,
    build_redis,
    clear_pending_requeue,
    clear_worker_status,
    publish_worker_needs_login,
    read_pending_requeue,
    record_pending_requeue,
)
from translog_quote.interface.jobs.retry import with_retry
from translog_quote.interface.worker import jobs
from translog_quote.observability import describe_failure, get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

    from translog_quote.config import Settings
    from translog_quote.ports import RateSearchPort

_log = get_logger("interface.worker")

#: RQ worker TTL for the browser worker. RQ derives its blocking-dequeue window
#: as ``dequeue_timeout = worker_ttl - 15`` (rq 2.12, rq/worker/base.py:443), so
#: 135 -> a 120s BLPOP. The default 420 gives ~405s, well past Upstash's ~270s
#: idle reset, which cut the pop every cycle and drifted RQ's reconnect backoff.
#: A 120s window re-issues the pop before the idle reset, keeping the connection
#: live. Unrelated to the systemd RestartSec (130) / lock TTL (120).
_WORKER_TTL_SECONDS = 135

#: The exit code the worker uses when it stops because the persistent WebCargo
#: session needs an operator sign-in. It is `EX_CONFIG` from sysexits.h — a
#: configuration/state the process cannot fix itself — and the systemd unit sets
#: `RestartPreventExitStatus=78`, so this exit does NOT restart-loop. Recovery is
#: `--login` then `systemctl --user start …` (see docs/webcargo-operator-auth.md).
EXIT_NEEDS_LOGIN = 78

#: The worker uses this when it stops because WebCargo was UNREACHABLE at
#: startup (DNS/connection/timeout/navigation failure — e.g. booting before the
#: network is up), as opposed to a real login page. It is `EX_TEMPFAIL` from
#: sysexits.h — a temporary condition to retry later — and is deliberately NOT
#: 78, so `RestartPreventExitStatus=78` does NOT apply and systemd restarts the
#: worker after `RestartSec`. It never writes `needs_login`.
EXIT_UNREACHABLE = 75

#: The worker uses this when RQ's job loop ended although nobody asked it to stop
#: (no SIGTERM/SIGINT, no session loss). RQ catches *any* exception in its loop,
#: logs "found an unhandled exception, quitting..." and returns normally
#: (rq/worker/base.py) — on 2026-10-19 an Upstash "caller gone" reply to the
#: blocking dequeue did exactly that, the worker exited 0 as if stopped on
#: purpose, and Railway (restart ON_FAILURE) left it down for 21 minutes until a
#: person redeployed. It is `EX_SOFTWARE` from sysexits.h, and deliberately not 0
#: or 78: the entrypoint waits out the lock TTL and exits with it, so Railway (and
#: systemd's Restart=on-failure) restart the worker. The WebCargo session
#: survives that restart.
EXIT_UNEXPECTED_STOP = 70

#: The worker uses this when its own watchdog finds that RQ's job loop has made
#: no progress for longer than any job may run (`stall_after_seconds`). On
#: 2026-11-09 the loop wedged during a keep-alive while the lock heartbeat — a
#: daemon thread — kept renewing the lease, so the desk, the healthcheck and the
#: approver alert all read "online" for 43 hours. A daemon thread cannot
#: interrupt the wedged main thread, so the watchdog ends the process: the lease
#: then lapses on its own TTL, the desk reads offline (and the alert fires), and
#: the entrypoint restarts the worker — whose startup probe parks it at 78 if the
#: session is gone. It is `EX_UNAVAILABLE` from sysexits.h; 70, 75 and 78 are
#: taken.
EXIT_STALLED = 69

#: The worker refuses to start on a SIMULATED WebCargo mode (mock/demo) unless the
#: operator explicitly opts in with ``TRANSLOG_ALLOW_SIMULATED_WORKER=1``. This
#: keeps a production browser-queue worker from silently returning invented rates
#: for real queued jobs. It reuses EX_CONFIG (78) — a configuration the process
#: cannot fix itself — so ``RestartPreventExitStatus=78`` leaves it stopped rather
#: than restart-looping; the fix is to set the mode (or the opt-in) and start it.
EXIT_SIMULATED_REFUSED = 78

#: Explicit opt-in to run the worker on simulated rates (local/testing only).
ALLOW_SIMULATED_WORKER_VAR = "TRANSLOG_ALLOW_SIMULATED_WORKER"

#: The startup auth probe is retried a few times to absorb a cold-start race:
#: the persistent browser/profile may not have rendered the authenticated form
#: within one navigation timeout, which would otherwise read as a false session
#: loss. Only non-interactive startup retries; an operator `--login` gets one
#: honest attempt.
_AUTH_PROBE_ATTEMPTS = 3
_AUTH_PROBE_BACKOFF_SECONDS = 3.0

#: Boot-before-network: retry the reachability probe with backoff up to this
#: bounded wall-clock, then exit `EXIT_UNREACHABLE` and let systemd restart us
#: later. The network usually comes up within seconds; the bound keeps a truly
#: offline box from holding the process (and the lock) indefinitely.
_UNREACHABLE_MAX_WAIT_SECONDS = 120.0
_UNREACHABLE_BACKOFF_START_SECONDS = 5.0
_UNREACHABLE_BACKOFF_MAX_SECONDS = 30.0

#: While the desk-wide automation pause is set, the worker re-reads the flag
#: this often between jobs instead of dequeueing. Short enough that a resume is
#: picked up within seconds; the read is one GET on the queue connection.
_PAUSE_POLL_SECONDS = 5.0


def _stop_worker_on_lock_loss(lost: BaseException) -> None:
    """Warmly stop this process when the heartbeat finds the lease lost, or a
    job hit a mid-job session loss.

    Logs the reason at WARNING first (so the journal always says *why* the
    worker self-stopped), then sends SIGINT to ourselves so RQ runs its normal
    warm shutdown — never a hard kill. Invoked from the heartbeat thread or a
    job exception handler; the signal is handled on the main thread, which
    unblocks ``SimpleWorker.work()`` and runs the finally cleanup (stop
    heartbeat, close browser, release — a no-op once the lock is another
    worker's)."""
    _log.warning("worker: self-stopping (%s): %s", type(lost).__name__, lost)
    os.kill(os.getpid(), signal.SIGINT)


def build_provider(settings: Settings) -> RateSearchPort:
    """The provider this worker serves jobs with.

    The worker is the ONE process allowed to construct the browser provider;
    every other mode goes through the ordinary composition root. Mock and
    demo modes exist here so the whole queue pipeline can be exercised end to
    end before — and independently of — the live WebCargo extraction.
    """
    if settings.webcargo.mode is WebCargoMode.BROWSER:
        return bootstrap.build_browser_rate_provider(settings)
    return bootstrap.build_rate_provider(settings)


def _simulated_worker_opt_in() -> bool:
    """Whether the operator has explicitly allowed a simulated (mock/demo) worker."""
    return os.environ.get(ALLOW_SIMULATED_WORKER_VAR, "").strip() == "1"


def _refuse_simulated_worker(settings: Settings) -> int | None:
    """Guard: a non-browser worker serves SIMULATED rates. Refuse to start unless
    the operator explicitly opts in, so a production browser-queue worker can never
    silently return invented rates for real queued jobs.

    Returns an exit code to stop with, or ``None`` to proceed. Browser mode always
    proceeds and is completely unaffected.
    """
    mode = settings.webcargo.mode
    if mode is WebCargoMode.BROWSER:
        return None
    if _simulated_worker_opt_in():
        _log.warning(
            "worker: running on SIMULATED rates (mode=%s, %s=1) — local/testing only, "
            "never production.",
            mode.value,
            ALLOW_SIMULATED_WORKER_VAR,
        )
        return None
    _log.error(
        "Refusing to start the worker in WebCargo mode '%s': a browser-queue worker "
        "on simulated rates would return invented rates for real queued jobs. Set "
        "TRANSLOG_WEBCARGO__MODE=browser for production, or set %s=1 to explicitly "
        "allow a simulated worker (local/testing only).",
        mode.value,
        ALLOW_SIMULATED_WORKER_VAR,
    )
    return EXIT_SIMULATED_REFUSED


class _LockRefreshingWorker(SimpleWorker):
    """SimpleWorker that re-checks single-worker ownership before each job and
    caps RQ's reconnect backoff.

    ``max_connection_wait_time`` is 5s (RQ's default is 60s). RQ does not reset
    its reconnect backoff after a successful reconnect during an idle dequeue,
    so on a broker that resets idle connections the wait drifts to 60s and stays
    there. Capping keeps recovery quick and bounded; the real cure is the short
    dequeue window (``worker_ttl=_WORKER_TTL_SECONDS``), this is the
    belt-and-suspenders. ``worker_lock`` is refreshed right before each job; the
    heartbeat keeps the same lease alive in the idle gaps between jobs.

    ``automation`` is the desk-wide pause flag, honoured at two points that
    together make the boundary exact:

    - ``check_for_suspension`` — RQ's own between-jobs hook (the one ``rq
      suspend`` uses). While the flag says paused, or cannot be read, the
      worker holds there and dequeues nothing, so queued jobs stay queued,
      untouched, in order.
    - ``execute_job`` — the moment a popped job is about to start. RQ's
      dequeue blocks for up to ``worker_ttl - 15`` seconds waiting for work and
      loops on its own timeout, so the hook above runs once per job: a pause
      set while the worker was blocked waiting would otherwise go unseen until
      a job arrived — and that job would run. Here the flag is read again and a
      client search that finds it paused is returned to the FRONT of the queue
      unexecuted; the worker then holds. The boundary is therefore this read:
      a job whose execution has begun completes (a search sends nothing and
      changes no request; its result waits in RQ for the web, which applies it
      only under its own gate); a job that has not begun does not start.

    The one exception at both points is a keep-alive (it loads a page and
    searches nothing), which keeps the WebCargo sign-in alive through a long
    pause so the resume needs no operator login.

    An IDLE worker — blocked in RQ's dequeue with an empty queue — learns of a
    pause only when the next job arrives: that job is returned unexecuted and
    the hold begins then. Re-reading the flag every few seconds while idle
    would need RQ's dequeue loop re-implemented in short slices, multiplying
    the broker's command count (billed per command on Upstash) for no change
    in what runs; the boundary above is exact without it, so the idle case is
    documented rather than polled.
    """

    max_connection_wait_time = 5.0

    def __init__(
        self,
        *args: Any,
        worker_lock: WorkerLock | None = None,
        automation: AutomationControl | None = None,
        pause_poll_seconds: float = _PAUSE_POLL_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
        **kwargs: Any,
    ) -> None:
        # Job id only on dequeue and completion: RQ's description is the call
        # string, i.e. the shipment (origin, weights, dates).
        kwargs.setdefault("log_job_description", False)
        super().__init__(*args, **kwargs)
        self._worker_lock = worker_lock
        self._automation = automation
        self._pause_poll = pause_poll_seconds
        self._sleep = sleep
        #: When the job loop last made progress (`time.monotonic()`), stamped by
        #: `heartbeat` and read by `LoopWatchdog`.
        self.last_progress = time.monotonic()
        #: Whether a stop was asked for (Railway's SIGTERM, our own SIGINT on a
        #: lost lock or session). RQ's own flag is not set on every path — an
        #: idle worker stops by raising StopRequested instead — so it is
        #: recorded here, on the handler RQ installs for both signals.
        self.stop_was_requested = False

    def request_stop(self, signum: Any, frame: Any) -> None:
        self.stop_was_requested = True
        super().request_stop(signum, frame)  # type: ignore[no-untyped-call]

    def heartbeat(self, timeout: int | None = None, pipeline: Any = None) -> None:
        """RQ's own heartbeat, then a note that the job loop is alive.

        RQ calls this before every blocking dequeue (at most a dequeue window
        apart), at the start of every job, and the automation hold calls it on
        every tick, so between them a healthy loop stamps `last_progress` at
        least once per job plus one window. The stamp follows a heartbeat that
        succeeded: a loop that cannot reach the broker is not making progress
        either. `LoopWatchdog` reads it from another thread; a float assignment
        needs no lock."""
        super().heartbeat(timeout, pipeline)
        self.last_progress = time.monotonic()

    def execute_job(self, job: Any, queue: Any) -> None:
        if self._worker_lock is not None:
            self._worker_lock.refresh()
        # The exact pause boundary (see the class docstring): a client search
        # popped while paused — or while the flag cannot be read — goes back
        # to the head of the queue unexecuted. Past this line a job completes.
        if self._automation is not None and not _is_keepalive(job.id):
            status = self._automation.status()
            if not status.allows_automation:
                self._return_to_queue(job, queue, status)
                return
        super().execute_job(job, queue)

    def handle_exception(self, job: Any, *exc_info: Any) -> None:
        """RQ's failure hook, minus what RQ itself logs: the whole traceback
        (exception text can quote WebCargo page text or a stated location) and
        the job's arguments (the shipment). Logged instead: job id, function and
        `describe_failure`. The handler stack runs exactly as RQ runs it: a
        handler returning ``None`` falls through, ``False`` stops the rest; the
        session-lost handler depends on that. What RQ stores on the job (the
        desk's failure line) is unchanged.

        shortcut: RQ also logs a job's return value (the search query) at DEBUG;
        `rq.worker` stays at INFO here, so override `perform_job` if the worker
        is ever run with RQ logging at DEBUG."""
        from rq.exceptions import DeserializationError

        try:
            func_name = job.func_name
        except DeserializationError:
            func_name = "<DeserializationError>"
        exc_value = exc_info[1] if len(exc_info) > 1 else None
        _log.error(
            "worker: job %s (%s) failed: %s",
            job.id,
            func_name,
            describe_failure(exc_value) if isinstance(exc_value, BaseException) else "-",
        )
        for handler in self._exc_handlers:
            fallthrough = handler(job, *exc_info)
            if fallthrough is None:
                fallthrough = True
            if not fallthrough:
                break

    def _return_to_queue(self, job: Any, queue: Any, status: Any) -> None:
        """Put a popped-but-unstarted job back at the head of its queue, and
        out of RQ's intermediate list, in one MULTI/EXEC — so it is neither
        lost nor duplicated. RQ has not marked it started (that happens inside
        ``execute_job``), so its status is still QUEUED and the first dequeue
        after the resume runs it first.

        A transient broker drop is retried (the queue's one retry layer); a
        persistent one propagates and stops the worker loudly rather than run a
        job under a pause or drop it quietly. What happens to the job then: it
        stays in RQ's intermediate list, and the next worker's maintenance
        (``IntermediateQueue.cleanup``, rq 2.12) marks it FAILED as "stuck" a
        minute later — the desk shows that search as failed for a person, the
        same visible, non-retried outcome any other worker-side failure has."""
        _log.warning(
            "worker: %s; returning %s to the front of the queue unexecuted",
            status.describe(),
            job.id,
        )

        def _push_back() -> None:
            with queue.connection.pipeline() as pipe:
                queue.push_job_id(job.id, pipeline=pipe, at_front=True)
                pipe.lrem(queue.intermediate_queue_key, 1, job.id)
                pipe.execute()

        with_retry(_push_back, sleep=self._sleep)

    def check_for_suspension(self, burst: bool) -> None:  # noqa: FBT001 - RQ's signature
        """RQ's between-jobs checkpoint: its own ``rq suspend`` first, unchanged,
        then the desk-wide automation pause."""
        super().check_for_suspension(burst)
        self._hold_while_automation_paused()

    def _hold_while_automation_paused(self) -> None:
        """Hold here — dequeueing nothing — for as long as the flag says paused
        or cannot be read. Returns the moment it says running, when a stop is
        requested (SIGTERM/SIGINT still end the worker cleanly from here), or
        when a keep-alive is next in the queue. Kept total: a broker error in
        the status read reads as "unknown" and keeps holding; one in the
        heartbeat or state write is logged and the hold continues."""
        if self._automation is None:
            return
        held = False
        # Both stop flags: RQ sets `_stop_requested` only from a BUSY state,
        # and `stop_was_requested` (ours) on every signal path.
        while not (self._stop_requested or self.stop_was_requested):
            status = self._automation.status()
            if status.allows_automation or self._keepalive_is_next():
                break
            if not held:
                _log.warning("worker: %s; holding, no job will start", status.describe())
                self._mark(WorkerStatus.SUSPENDED)
                held = True
            self._beat()
            self._sleep(self._pause_poll)
        if held:
            _log.info("worker: hold released; consuming the queue")
            self._mark(WorkerStatus.IDLE)

    def _keepalive_is_next(self) -> bool:
        """Whether the head of the rate-search queue is a keep-alive job."""
        try:
            head = self.queues[0].get_job_ids(0, 1)
        except Exception:  # noqa: BLE001 - a broker blip: treat as no keep-alive
            return False
        return bool(head) and _is_keepalive(head[0])

    def _mark(self, state: Any) -> None:
        try:
            self.set_state(state)
        except Exception as exc:  # noqa: BLE001 - the hold must outlive a broker blip
            _log.warning("worker: could not record state %s: %s", state, exc)

    def _beat(self) -> None:
        try:
            self.heartbeat()
        except Exception as exc:  # noqa: BLE001 - same: skip the tick, keep holding
            _log.warning("worker: heartbeat skipped while held: %s", exc)


def _authenticate_with_retry(
    provider: RateSearchPort,
    *,
    interactive: bool,
    attempts: int = _AUTH_PROBE_ATTEMPTS,
    unreachable_max_wait: float = _UNREACHABLE_MAX_WAIT_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> None:
    """Bring the session to the authenticated form, distinguishing two waits.

    Non-interactive startup retries on two conditions, which must not be
    conflated:

    - ``WebCargoUnreachable`` (DNS/connection/timeout/navigation failure — a
      boot-before-network) is retried with backoff up to a bounded wall-clock,
      then re-raised. It is NOT a login problem, so the caller exits
      ``EXIT_UNREACHABLE`` (not 78) and never writes ``needs_login``.
    - ``WebCargoSessionLost`` (WebCargo loaded and showed the login page) is
      retried a few times to absorb the cold-start render race, then re-raised
      so the caller records ``needs_login`` and exits 78.

    An operator ``--login`` gets one honest attempt — no retries.
    """
    from translog_quote.errors import WebCargoSessionLost, WebCargoUnreachable

    if interactive:
        bootstrap.ensure_worker_session_authenticated(provider, interactive=True)
        return

    session_attempts = 0
    deadline = monotonic() + unreachable_max_wait
    wait = _UNREACHABLE_BACKOFF_START_SECONDS
    while True:
        try:
            bootstrap.ensure_worker_session_authenticated(provider, interactive=False)
            return
        except WebCargoUnreachable as exc:
            if monotonic() >= deadline:
                _log.error(
                    "worker: WebCargo still unreachable after ~%.0fs; exiting for a later restart",
                    unreachable_max_wait,
                )
                raise
            _log.warning("worker: WebCargo unreachable (%s); retrying in %.0fs", exc, wait)
            sleep(wait)
            wait = min(wait * 2, _UNREACHABLE_BACKOFF_MAX_SECONDS)
        except WebCargoSessionLost:
            session_attempts += 1
            if session_attempts >= attempts:
                raise
            _log.warning(
                "worker: auth probe %d/%d found no session yet; retrying in %.0fs",
                session_attempts,
                attempts,
                _AUTH_PROBE_BACKOFF_SECONDS,
            )
            sleep(_AUTH_PROBE_BACKOFF_SECONDS)


#: How often the keep-alive scheduler checks whether the worker has been idle
#: long enough. Coarse on purpose: the interval it enforces is ~30 minutes.
_KEEPALIVE_CHECK_SECONDS = 60.0

#: A keep-alive that fails (WebCargo unreachable) is kept this long as
#: evidence, not the week a failed client search is kept.
_KEEPALIVE_FAILURE_TTL_SECONDS = 3600


class SessionKeepAlive:
    """Queues a keep-alive job when the worker has been idle for ``interval``.

    The browser can only be driven from the worker's main thread, which is
    blocked in RQ's dequeue while idle — so this thread never touches the
    browser. It only *enqueues* ``jobs.keep_session_alive``, and the worker
    runs it like any job: serially, on the one session, never alongside a
    client's search. It enqueues only when the queue is empty and nothing is
    running, so a keep-alive never delays real work by more than one page
    load, and at most once per interval.
    """

    def __init__(
        self,
        *,
        interval_seconds: float,
        is_idle: Callable[[], bool],
        enqueue: Callable[[], None],
        last_activity: Callable[[], float],
        check_seconds: float = _KEEPALIVE_CHECK_SECONDS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._interval = interval_seconds
        self._is_idle = is_idle
        self._enqueue = enqueue
        self._last_activity = last_activity
        self._check = check_seconds
        self._monotonic = monotonic
        self._last_enqueued: float | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="webcargo-keepalive", daemon=True)

    def tick(self) -> bool:
        """Enqueue one keep-alive if it is due. Returns whether it did."""
        now = self._monotonic()
        if now - self._last_activity() < self._interval:
            return False
        if self._last_enqueued is not None and now - self._last_enqueued < self._interval:
            return False  # one already queued this interval; let it run first
        if not self._is_idle():
            return False
        self._enqueue()
        self._last_enqueued = now
        return True

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=self._check + 5.0)

    def _run(self) -> None:
        while not self._stop.wait(self._check):
            try:
                if self.tick():
                    _log.info("worker: idle; queued a WebCargo keep-alive")
            except Exception as exc:  # noqa: BLE001 - a broker blip skips one tick
                _log.warning("worker: could not queue a keep-alive: %s", exc)


#: Slack on top of the longest a healthy job loop can go without a heartbeat (one
#: job of up to `job_timeout`, then one dequeue window) before it counts as stalled.
_STALL_SLACK_SECONDS = 60.0

#: How often the loop watchdog looks. Coarse on purpose: the limit it enforces is
#: ~13 minutes.
_WATCHDOG_CHECK_SECONDS = 30.0


def stall_after_seconds(settings: Settings) -> float:
    """How long RQ's job loop may go without a heartbeat before it is stalled.

    A SimpleWorker runs each job in the loop's own thread, so a healthy loop is
    silent for as long as one job may run (`job_timeout`), and then for up to
    one blocking dequeue before its next heartbeat — plus slack."""
    return settings.queue.job_timeout_seconds + _WORKER_TTL_SECONDS + _STALL_SLACK_SECONDS


class LoopWatchdog:
    """Ends the process when RQ's job loop stops making progress.

    The single-worker lease is renewed by `LockHeartbeat`, a daemon thread, so
    a lease that is held proves only that the *process* lives — not that the
    loop consuming the queue does. On 2026-11-09 the loop wedged during a
    keep-alive and the lease stayed fresh for 43 hours: the desk said online,
    the approver alert never fired, a queued job never ran. This watchdog
    reads the loop's own progress stamp (`_LockRefreshingWorker.last_progress`)
    and, once it is older than `stall_after`, calls `on_stalled` — in
    production a hard exit, since nothing else stops a wedged main thread.

    Armed only around `worker.work()`: the operator login and the startup
    probes run before it starts, so a slow sign-in is never taken for a stall.
    It fires at most once.
    """

    def __init__(
        self,
        *,
        last_progress: Callable[[], float],
        stall_after: float,
        on_stalled: Callable[[], None],
        check_seconds: float = _WATCHDOG_CHECK_SECONDS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._last_progress = last_progress
        self._stall_after = stall_after
        self._on_stalled = on_stalled
        self._check = check_seconds
        self._monotonic = monotonic
        self._fired = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="worker-loop-watchdog", daemon=True)

    def check(self) -> bool:
        """Call `on_stalled` if the loop has been silent too long. Returns whether it did."""
        if self._fired:
            return False
        silent = self._monotonic() - self._last_progress()
        if silent <= self._stall_after:
            return False
        self._fired = True
        _log.error(
            "worker: RQ's job loop made no progress for %.0fs (limit %.0fs); "
            "exiting %d so the worker is restarted",
            silent,
            self._stall_after,
            EXIT_STALLED,
        )
        self._on_stalled()
        return True

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=self._check + 5.0)

    def _run(self) -> None:
        while not self._stop.wait(self._check):
            try:
                self.check()
            except Exception as exc:  # noqa: BLE001 - a watchdog must not die quietly
                _log.warning("worker: loop watchdog check failed: %s", exc)


def _exit_stalled() -> None:
    """End the whole process with `EXIT_STALLED`. `sys.exit` here would end only
    the watchdog's thread; the wedged main thread would carry on, and with it
    the lease. Output is flushed first so the reason reaches the log."""
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):  # best effort; the exit matters more
            stream.flush()
    os._exit(EXIT_STALLED)


def _is_keepalive(job_id: Any) -> bool:
    """Whether a job id names one of the worker's own keep-alives."""
    return str(job_id).startswith(jobs.KEEPALIVE_JOB_PREFIX)


def _queue_idle(queue: Queue, *, paused: bool = False) -> bool:
    """Nothing waiting and nothing running on the rate-search queue.

    Under the automation pause the queue may be full of client searches that
    will not run, so "waiting" is ignored and a keep-alive may still go — but
    only one at a time: not while one already heads the queue."""
    from rq.registry import StartedJobRegistry

    if paused:
        head = queue.get_job_ids(0, 1)
        if head and _is_keepalive(head[0]):
            return False
    elif queue.count:
        return False
    return StartedJobRegistry(queue.name, connection=queue.connection).count == 0


def _enqueue_keepalive(queue: Queue, settings: Settings, *, at_front: bool = False) -> None:
    """Queue one keep-alive; at the FRONT under a pause, so it is not stuck
    behind client searches the held worker will not run."""
    import uuid

    queue.enqueue(
        jobs.keep_session_alive,
        job_id=f"{jobs.KEEPALIVE_JOB_PREFIX}{uuid.uuid4().hex}",
        job_timeout=settings.queue.job_timeout_seconds,
        result_ttl=0,
        failure_ttl=_KEEPALIVE_FAILURE_TTL_SECONDS,
        at_front=at_front,
    )


class _PauseAwareKeepAlive:
    """The keep-alive scheduler's view of the pause: the flag is read ONCE per
    tick, in ``idle``, and that same answer decides where ``enqueue`` puts the
    keep-alive — never two reads that a resume or a pause could fall between."""

    def __init__(self, control: AutomationControl) -> None:
        self._control = control
        self.held = False

    def idle(self, queue: Queue) -> bool:
        self.held = not self._control.status().allows_automation
        return _queue_idle(queue, paused=self.held)

    def enqueue(self, queue: Queue, settings: Settings) -> None:
        _enqueue_keepalive(queue, settings, at_front=self.held)


def _requeue_failed_at_front(settings: Settings, job_id: str) -> None:
    """Move a just-failed job off the failed registry and back to the FRONT of
    the queue, so a session-loss failure is retried after the operator re-logs
    in rather than ending permanently FAILED. Best-effort: an unreachable broker
    at shutdown is logged, never raised into the clean exit."""
    try:
        from rq.registry import FailedJobRegistry

        registry = FailedJobRegistry(
            settings.queue.rate_search_queue, connection=build_redis(settings)
        )
        registry.requeue(job_id, at_front=True)
        _log.info("worker: requeued %s at front after mid-job session loss", job_id)
    except Exception as exc:  # noqa: BLE001 - must not break the clean exit
        _log.warning("worker: could not requeue %s after session loss: %s", job_id, exc)


def _drain_pending_requeue(settings: Settings) -> None:
    """Crash-safety backstop, run at startup BEFORE any job is consumed.

    A mid-job session loss records its job id in Redis the instant it happens
    (`record_pending_requeue`), so even a hard death before the normal
    after-work() requeue cannot strand the job permanently FAILED. On the next
    authenticated start we requeue that job at the front if it is still in the
    FailedJobRegistry, then clear the record. An id that was already requeued
    (the normal path ran) or is simply gone is a no-op — we still clear it.
    Best-effort: a broker error leaves the record in place for the next start
    rather than raising into startup, and the record's TTL bounds it regardless.
    """
    job_id = read_pending_requeue(settings)
    if job_id is None:
        return
    try:
        from rq.registry import FailedJobRegistry

        registry = FailedJobRegistry(
            settings.queue.rate_search_queue, connection=build_redis(settings)
        )
        if job_id in registry.get_job_ids():
            registry.requeue(job_id, at_front=True)
            _log.info("worker: requeued stranded %s at front on startup", job_id)
        else:
            _log.info("worker: pending requeue %s already handled; clearing record", job_id)
    except Exception as exc:  # noqa: BLE001 - must not break startup
        _log.warning("worker: could not drain pending requeue %s: %s", job_id, exc)
        return
    clear_pending_requeue(settings)


def run_worker(settings: Settings, *, interactive_login: bool = False) -> int:
    """Run until interrupted. Returns an exit code: ``0`` for a normal stop,
    ``EXIT_NEEDS_LOGIN`` (78) when it stops because the WebCargo session needs an
    operator sign-in — startup loss or mid-job loss alike.

    Session loss no longer crashes the process. At startup the auth probe is
    retried (cold-start race); if it still finds no session, the worker records
    ``needs_login`` in Redis, releases the browser and the lock, and exits 78 so
    systemd (``RestartPreventExitStatus=78``) leaves it stopped — queued jobs,
    which carry no TTL, simply wait for the operator. A session lost MID-JOB
    requeues that job at the front (it must not end permanently FAILED) and exits
    the same way. A live session at startup clears any stale ``needs_login``.
    """
    from translog_quote.errors import WebCargoSessionLost, WebCargoUnreachable

    demo = getattr(settings, "demo", None)
    if getattr(demo, "maintenance_read_only", False) or getattr(demo, "history_only", False):
        _log.warning("worker: maintenance read-only mode; queue consumption is disabled")
        return 0

    # Fail closed before touching Redis or the browser: a simulated-mode worker on
    # the browser queue would serve invented rates for real jobs. Browser mode
    # passes straight through; mock/demo needs an explicit opt-in.
    refusal = _refuse_simulated_worker(settings)
    if refusal is not None:
        return refusal

    if os.environ.get("TRANSLOG_WORKER_VERIFY") == "1":
        # Authentication only: do not acquire a lease, inspect a registry,
        # create a queue, enqueue keepalives or consume any job.
        expected = "redis://translog-worker-test-redis.railway.internal:6379/0"
        if (
            interactive_login
            or os.environ.get("TRANSLOG_WORKER_LOGIN") != "0"
            or os.environ.get("TRANSLOG_WORKER_VERIFY_REDIS_URL") != expected
            or settings.queue.redis_url != expected
            or settings.gmail.send_enabled
            or settings.webcargo.mode is not WebCargoMode.BROWSER
        ):
            _log.error("worker: verification configuration rejected")
            return 1
        verification_provider = build_provider(settings)
        try:
            _authenticate_with_retry(
                verification_provider,
                interactive=False,
                unreachable_max_wait=settings.webcargo.startup_unreachable_max_wait_seconds,
            )
            _log.info("worker: verification authenticated; search form is ready")
            return 0
        except WebCargoSessionLost:
            _log.error("worker: verification requires operator sign-in")
            return EXIT_NEEDS_LOGIN
        except WebCargoUnreachable:
            _log.error("worker: verification provider unreachable")
            return EXIT_UNREACHABLE
        finally:
            close = getattr(verification_provider, "close", None)
            if callable(close):
                close()

    lock = acquire_worker_lock(settings)
    heartbeat: LockHeartbeat | None = None
    keepalive: SessionKeepAlive | None = None
    watchdog: LoopWatchdog | None = None
    provider: RateSearchPort | None = None
    # Written by the exception handler (a callback) and read here after work().
    session_lost: dict[str, Any] = {"needs_login": False, "requeue": None}

    try:
        # Keep the lease alive for the worker's ENTIRE life — the idle waits
        # between jobs and any interactive operator login, not only per job —
        # so a merely-idle worker never lets its lock lapse. Refresh at ~ttl/6,
        # frequent enough to survive a couple of skipped ticks during a broker
        # blip (round-2 fix: a lapse is re-acquired, not fatal).
        heartbeat = LockHeartbeat(
            lock,
            interval_seconds=max(1.0, settings.queue.worker_lock_ttl_seconds / 6),
            on_lock_lost=_stop_worker_on_lock_loss,
        )
        heartbeat.start()

        provider = build_provider(settings)
        try:
            _authenticate_with_retry(
                provider,
                interactive=interactive_login,
                unreachable_max_wait=settings.webcargo.startup_unreachable_max_wait_seconds,
            )
        except WebCargoUnreachable as exc:
            # Boot-before-network (DNS/connection/timeout/navigation): NOT a
            # login problem. We already retried with backoff; exit non-78 so
            # systemd restarts us later, and DO NOT write needs_login.
            _log.error("worker: WebCargo unreachable at startup; exiting to retry later: %s", exc)
            return EXIT_UNREACHABLE
        except WebCargoSessionLost as exc:
            # Startup session loss (a real login page): degrade cleanly.
            _log.error("worker: stopping, session needs an operator sign-in: %s", exc)
            publish_worker_needs_login(settings)
            return EXIT_NEEDS_LOGIN

        clear_worker_status(settings)  # a live session clears a prior stop's note
        # Before consuming anything, rescue a job stranded by a previous worker
        # that died mid-job after flagging but before its own requeue ran.
        _drain_pending_requeue(settings)
        jobs.set_provider(provider)

        def _on_job_exception(job: Any, *exc_info: Any) -> bool:
            """Mid-job session loss: flag it and warm-stop. The job is requeued
            AFTER ``work()`` returns — RQ's ``perform_job`` runs this handler and
            then, unconditionally, records the failure (``handle_job_failure``),
            so a requeue here would be overwritten (verified in rq 2.12)."""
            exc_value = exc_info[1] if len(exc_info) > 1 else None
            if isinstance(exc_value, WebCargoSessionLost):
                session_lost["needs_login"] = True
                # A keep-alive that found the login page has done its job by
                # failing: park and say so. Requeueing it would only run a
                # pointless keep-alive after the operator signs in.
                if not str(job.id).startswith(jobs.KEEPALIVE_JOB_PREFIX):
                    session_lost["requeue"] = job.id
                    # Persist the id NOW, before work() unwinds, so a hard death
                    # before the after-work() requeue still leaves a record the
                    # next start can rescue (see _drain_pending_requeue).
                    record_pending_requeue(settings, job.id)
                _stop_worker_on_lock_loss(exc_value)  # SIGINT self -> warm stop
                return False  # stop other handlers; the failure is still recorded
            return True

        connection = build_redis(settings)
        rq_queue = Queue(settings.queue.rate_search_queue, connection=connection)
        # The desk-wide automation pause, read on the queue connection — the
        # same flag the web writes and the enqueue path checks.
        automation = RedisAutomationControl(connection)
        worker = _LockRefreshingWorker(
            [rq_queue],
            connection=connection,
            exception_handlers=[_on_job_exception],
            worker_ttl=_WORKER_TTL_SECONDS,
            # Guard for the in-process (SimpleWorker) model: a job's worker key
            # and StartedJobRegistry entry get a heartbeat TTL of
            # min(job.timeout, job_monitoring_interval) + 60, set once at job
            # start. SimpleWorker runs the job in this thread and does NOT
            # refresh mid-job, so with the default interval (30 -> 90s TTL) a
            # search slower than 90s could have its entry expire and be
            # abandoned by a later cleanup. Setting the interval to the job
            # timeout makes that one start-heartbeat cover the WHOLE job
            # (min(600,600)+60 = 660s), so no search up to job_timeout is ever
            # marked abandoned. Unrelated to worker_ttl (the idle dequeue TTL).
            job_monitoring_interval=settings.queue.job_timeout_seconds,
            worker_lock=lock,
            automation=automation,
        )
        interval = settings.webcargo.keepalive_interval_seconds
        if interval > 0:
            aware = _PauseAwareKeepAlive(automation)
            keepalive = SessionKeepAlive(
                interval_seconds=interval,
                is_idle=lambda: aware.idle(rq_queue),
                enqueue=lambda: aware.enqueue(rq_queue, settings),
                last_activity=jobs.last_activity,
            )
            keepalive.start()
        # Armed only now, past the login and the startup probes: from here on a
        # held lease must also mean a loop that consumes the queue.
        watchdog = LoopWatchdog(
            last_progress=lambda: worker.last_progress,
            stall_after=stall_after_seconds(settings),
            on_stalled=_exit_stalled,
        )
        watchdog.start()
        worker.work(with_scheduler=False)

        if session_lost["needs_login"]:
            job_id = session_lost["requeue"]
            if job_id is not None:
                _requeue_failed_at_front(settings, job_id)
            publish_worker_needs_login(settings)
            return EXIT_NEEDS_LOGIN
        if not getattr(worker, "stop_was_requested", True):
            _log.error(
                "worker: the job loop ended without a stop request (see RQ's error above); "
                "exiting %d so the worker is restarted",
                EXIT_UNEXPECTED_STOP,
            )
            return EXIT_UNEXPECTED_STOP
        return 0
    finally:
        if keepalive is not None:
            keepalive.stop()
        if heartbeat is not None:
            heartbeat.stop()
        jobs.set_provider(None)
        close = getattr(provider, "close", None)
        if callable(close):
            close()
        lock.release()
        # Last, so a shutdown that hangs (closing the browser) is still ended.
        if watchdog is not None:
            watchdog.stop()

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

import os
import signal
import threading
import time
from typing import TYPE_CHECKING, Any

from rq import Queue, SimpleWorker

from translog_quote import bootstrap
from translog_quote.config import WebCargoMode
from translog_quote.interface.jobs import (
    LockHeartbeat,
    WorkerLock,
    acquire_worker_lock,
    build_redis,
    clear_pending_requeue,
    clear_worker_status,
    publish_worker_needs_login,
    read_pending_requeue,
    record_pending_requeue,
)
from translog_quote.interface.worker import jobs
from translog_quote.observability import get_logger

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
    """

    max_connection_wait_time = 5.0

    def __init__(self, *args: Any, worker_lock: WorkerLock | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._worker_lock = worker_lock
        #: Whether a stop was asked for (Railway's SIGTERM, our own SIGINT on a
        #: lost lock or session). RQ's own flag is not set on every path — an
        #: idle worker stops by raising StopRequested instead — so it is
        #: recorded here, on the handler RQ installs for both signals.
        self.stop_was_requested = False

    def request_stop(self, signum: Any, frame: Any) -> None:
        self.stop_was_requested = True
        super().request_stop(signum, frame)  # type: ignore[no-untyped-call]

    def execute_job(self, job: Any, queue: Any) -> None:
        if self._worker_lock is not None:
            self._worker_lock.refresh()
        super().execute_job(job, queue)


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
                    "worker: WebCargo still unreachable after ~%.0fs; exiting for a "
                    "later restart",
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


def _queue_idle(queue: Queue) -> bool:
    """Nothing waiting and nothing running on the rate-search queue."""
    from rq.registry import StartedJobRegistry

    if queue.count:
        return False
    return StartedJobRegistry(queue.name, connection=queue.connection).count == 0


def _enqueue_keepalive(queue: Queue, settings: Settings) -> None:
    import uuid

    queue.enqueue(
        jobs.keep_session_alive,
        job_id=f"{jobs.KEEPALIVE_JOB_PREFIX}{uuid.uuid4().hex}",
        job_timeout=settings.queue.job_timeout_seconds,
        result_ttl=0,
        failure_ttl=_KEEPALIVE_FAILURE_TTL_SECONDS,
    )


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

    # Fail closed before touching Redis or the browser: a simulated-mode worker on
    # the browser queue would serve invented rates for real jobs. Browser mode
    # passes straight through; mock/demo needs an explicit opt-in.
    refusal = _refuse_simulated_worker(settings)
    if refusal is not None:
        return refusal

    lock = acquire_worker_lock(settings)
    heartbeat: LockHeartbeat | None = None
    keepalive: SessionKeepAlive | None = None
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
        )
        interval = settings.webcargo.keepalive_interval_seconds
        if interval > 0:
            keepalive = SessionKeepAlive(
                interval_seconds=interval,
                is_idle=lambda: _queue_idle(rq_queue),
                enqueue=lambda: _enqueue_keepalive(rq_queue, settings),
                last_activity=jobs.last_activity,
            )
            keepalive.start()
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

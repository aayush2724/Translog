"""The persistent-session lifecycle rules the browser worker depends on.

1. **Persistent session, disposable pages.** One launch serves every job; no
   job ever sees another job's page.
2. **One relaunch, then a loud stop.** A dead session earns a single retry on
   the same profile; a second failure is the supervisor's problem.
3. **An expired session is never logged into.** Jobs fail fast with the
   reason until an operator re-authenticates.

All driven with fakes: the lifecycle layer knows nothing about Playwright or
WebCargo, and these tests prove it needs neither.
"""

from __future__ import annotations

import pytest

from translog_quote.adapters.webcargo.browser import ManagedBrowser, SessionState
from translog_quote.errors import PermanentFailure, TransientFailure


class FakePage:
    def __init__(self, handle_id: int, page_number: int) -> None:
        self.handle_id = handle_id
        self.page_number = page_number
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeHandle:
    def __init__(self, handle_id: int, *, dead: bool = False) -> None:
        self.handle_id = handle_id
        self.dead = dead
        self.closed = False
        self.pages: list[FakePage] = []

    def new_page(self) -> FakePage:
        if self.dead:
            raise RuntimeError("browser process is gone")
        page = FakePage(self.handle_id, len(self.pages))
        self.pages.append(page)
        return page

    def close(self) -> None:
        self.closed = True


class Launcher:
    """A scripted launch factory: hands out handles in order, then refuses."""

    def __init__(self, *handles: FakeHandle) -> None:
        self._handles = list(handles)
        self.calls = 0

    def __call__(self) -> FakeHandle:
        self.calls += 1
        if not self._handles:
            raise RuntimeError("no browser available")
        return self._handles.pop(0)


# --- 1. persistent session, disposable pages ------------------------------------


def test_the_session_is_launched_once_and_reused_across_jobs() -> None:
    launcher = Launcher(FakeHandle(1))
    browser = ManagedBrowser(launcher)

    with browser.job_page() as first, browser.job_page() as second:
        assert first.handle_id == second.handle_id == 1

    assert launcher.calls == 1  # job B rode the SAME session, not a new login


def test_every_job_gets_a_fresh_page_which_dies_with_the_job() -> None:
    """Job B must not inherit job A's search state: new page, old one closed."""
    browser = ManagedBrowser(Launcher(FakeHandle(1)))

    with browser.job_page() as first_page:
        pass
    with browser.job_page() as second_page:
        assert first_page.closed  # A's page was disposed before B ran
        assert second_page is not first_page
        assert not second_page.closed

    assert second_page.closed  # and B's page died with B


def test_the_page_is_closed_even_when_the_job_fails() -> None:
    browser = ManagedBrowser(Launcher(FakeHandle(1)))

    with pytest.raises(RuntimeError, match="job blew up"):  # noqa: SIM117
        with browser.job_page() as page:
            raise RuntimeError("job blew up")

    assert page.closed
    assert browser.state is SessionState.READY  # ready for the next job


def test_states_walk_ready_processing_ready() -> None:
    browser = ManagedBrowser(Launcher(FakeHandle(1)))
    assert browser.state is SessionState.STARTING

    with browser.job_page():
        assert browser.state is SessionState.PROCESSING

    assert browser.state is SessionState.READY


# --- 2. one relaunch, then a loud stop -------------------------------------------


def test_a_dead_session_is_relaunched_once_and_the_job_proceeds() -> None:
    dead, replacement = FakeHandle(1, dead=True), FakeHandle(2)
    launcher = Launcher(dead, replacement)
    browser = ManagedBrowser(launcher)

    with browser.job_page() as page:
        assert page.handle_id == 2  # the job ran on the relaunched session

    assert dead.closed  # the dead handle was not leaked
    assert launcher.calls == 2
    assert browser.state is SessionState.READY


def test_a_failed_relaunch_stops_loudly_for_the_supervisor() -> None:
    launcher = Launcher(FakeHandle(1, dead=True))  # nothing left to relaunch
    browser = ManagedBrowser(launcher)

    with pytest.raises(TransientFailure, match="restarted by its supervisor"), browser.job_page():
        pass  # pragma: no cover - the page is never produced

    assert browser.state is SessionState.BROWSER_FAILED


def test_a_launch_that_never_succeeds_is_transient_not_silent() -> None:
    browser = ManagedBrowser(Launcher())  # empty: launch always raises

    with pytest.raises(TransientFailure):
        browser.ensure_ready()

    assert browser.state is SessionState.BROWSER_FAILED


# --- 3. an expired session is never logged into ----------------------------------


def test_an_expired_session_fails_fast_with_the_reason() -> None:
    launcher = Launcher(FakeHandle(1))
    browser = ManagedBrowser(launcher)
    with browser.job_page():
        pass

    browser.mark_session_expired("WebCargo presented its login page")

    with pytest.raises(PermanentFailure, match="login page"), browser.job_page():
        pass  # pragma: no cover
    assert browser.state is SessionState.SESSION_EXPIRED


def test_expiry_does_not_hammer_the_login_with_relaunches() -> None:
    """Ten failed jobs after expiry mean ten refusals — zero new launches."""
    launcher = Launcher(FakeHandle(1))
    browser = ManagedBrowser(launcher)
    with browser.job_page():
        pass
    browser.mark_session_expired("session expired")

    for _ in range(10):
        with pytest.raises(PermanentFailure):
            browser.ensure_ready()

    assert launcher.calls == 1  # the login page was never revisited


def test_the_refusal_points_at_the_operator_not_at_automation() -> None:
    browser = ManagedBrowser(Launcher(FakeHandle(1)))
    browser.mark_session_expired("session expired")

    with pytest.raises(PermanentFailure) as raised:
        browser.ensure_ready()

    message = str(raised.value)
    assert "operator" in message
    assert "No automated login" in message


def test_close_disposes_the_handle() -> None:
    handle = FakeHandle(1)
    browser = ManagedBrowser(Launcher(handle))
    browser.ensure_ready()

    browser.close()

    assert handle.closed


# --- 4. idle timer — browser closes when idle, relaunches on next job ----------


def _make_browser_no_timeout(launcher: Launcher) -> ManagedBrowser[FakePage]:
    """Convenience: browser with idle timer disabled (safe for existing-style tests)."""
    return ManagedBrowser(launcher, idle_timeout_seconds=None)


def _fire_idle(browser: ManagedBrowser[FakePage]) -> None:
    """Force the idle timer callback synchronously — no real sleep needed."""
    browser._on_idle_timeout()


def test_idle_timer_disabled_when_timeout_is_none() -> None:
    """With idle_timeout_seconds=None no timer is ever scheduled."""
    browser = ManagedBrowser(Launcher(FakeHandle(1)), idle_timeout_seconds=None)

    with browser.job_page():
        pass

    assert browser._idle_timer is None


def test_idle_timeout_closes_browser_after_job() -> None:
    """After a job finishes the idle timer fires → state becomes IDLE, handle closed."""
    handle = FakeHandle(1)
    browser = ManagedBrowser(Launcher(handle), idle_timeout_seconds=0.01)

    with browser.job_page():
        pass

    # Force the timer to fire immediately (no real sleep)
    _fire_idle(browser)

    assert browser.state is SessionState.IDLE
    assert handle.closed


def test_idle_timer_cancelled_when_new_job_arrives() -> None:
    """The timer is cancelled the moment a new job starts."""
    handle = FakeHandle(1)
    browser = ManagedBrowser(Launcher(handle), idle_timeout_seconds=900.0)

    with browser.job_page():
        pass  # timer armed after this exits

    # Immediately start another job — timer must be cancelled before ensure_ready
    with browser.job_page():
        # During the job the previous timer should have been cancelled and
        # a new one not yet armed (we're still inside the job)
        assert browser._idle_timer is None or not browser._idle_timer.is_alive()

    assert browser.state is SessionState.READY


def test_idle_browser_relaunches_transparently_on_next_job() -> None:
    """After idle shutdown, next job_page() silently relaunches → READY → job works."""
    handle1, handle2 = FakeHandle(1), FakeHandle(2)
    browser = ManagedBrowser(Launcher(handle1, handle2), idle_timeout_seconds=900.0)

    with browser.job_page():
        pass

    _fire_idle(browser)
    assert browser.state is SessionState.IDLE
    assert handle1.closed

    with browser.job_page() as page:
        assert page.handle_id == 2  # new handle
        assert browser.state is SessionState.PROCESSING

    assert browser.state is SessionState.READY
    assert not handle2.closed  # second handle stays open (not idled yet)


def test_idle_timer_not_armed_after_failed_job() -> None:
    """When new_page() itself fails (BROWSER_FAILED), no idle timer is armed."""
    # A dead handle makes new_page() raise immediately; the second launch also
    # fails (empty queue) → TransientFailure + BROWSER_FAILED.
    browser = ManagedBrowser(Launcher(FakeHandle(1, dead=True)), idle_timeout_seconds=0.01)

    with pytest.raises(TransientFailure), browser.job_page():
        pass  # pragma: no cover — page is never produced

    assert browser.state is SessionState.BROWSER_FAILED
    # Timer must NOT have been armed
    assert browser._idle_timer is None


def test_idle_timer_not_armed_when_session_expired() -> None:
    """After session expiry, idle timer is never rearmed."""
    browser = ManagedBrowser(Launcher(FakeHandle(1)), idle_timeout_seconds=0.01)

    with browser.job_page():
        browser.mark_session_expired("login page appeared")

    # state is SESSION_EXPIRED; _arm_idle_timer skips when state != READY
    assert browser.state is SessionState.SESSION_EXPIRED
    assert browser._idle_timer is None


def test_on_idle_timeout_noop_when_processing() -> None:
    """If a job is in progress when the timer fires, the handle is left open."""
    handle = FakeHandle(1)
    browser = ManagedBrowser(Launcher(handle), idle_timeout_seconds=900.0)
    browser.ensure_ready()
    browser._state = SessionState.PROCESSING  # simulate mid-job

    _fire_idle(browser)  # should be a no-op

    assert browser.state is SessionState.PROCESSING
    assert not handle.closed


def test_state_walks_ready_idle_starting_ready() -> None:
    """Full READY → IDLE → STARTING → READY cycle (force-fired idle)."""
    h1, h2 = FakeHandle(1), FakeHandle(2)
    browser = ManagedBrowser(Launcher(h1, h2), idle_timeout_seconds=900.0)

    with browser.job_page():
        pass
    assert browser.state is SessionState.READY

    _fire_idle(browser)
    assert browser.state is SessionState.IDLE

    with browser.job_page() as page:
        assert browser.state is SessionState.PROCESSING
        assert page.handle_id == 2

    assert browser.state is SessionState.READY


def test_close_cancels_idle_timer() -> None:
    """Calling close() cancels a pending idle timer and closes the handle."""
    handle = FakeHandle(1)
    browser = ManagedBrowser(Launcher(handle), idle_timeout_seconds=900.0)

    with browser.job_page():
        pass  # timer armed

    assert browser._idle_timer is not None
    browser.close()

    assert browser._idle_timer is None
    assert handle.closed


def test_idle_timer_is_daemon_thread() -> None:
    """The idle timer thread is a daemon so it never prevents process exit."""
    browser = ManagedBrowser(Launcher(FakeHandle(1)), idle_timeout_seconds=900.0)

    with browser.job_page():
        pass

    assert browser._idle_timer is not None
    assert browser._idle_timer.daemon is True
    browser.close()  # clean up


def test_on_idle_exit_called_after_lock_released() -> None:
    """on_idle_exit fires after _lock is released so a signal handler that
    calls close() — which also acquires _lock — cannot deadlock."""
    callback_called: list[bool] = []
    lock_free_during_callback: list[bool] = []

    handle = FakeHandle(1)
    browser = ManagedBrowser(Launcher(handle), idle_timeout_seconds=900.0)

    def exit_callback() -> None:
        acquired = browser._lock.acquire(blocking=False)
        lock_free_during_callback.append(acquired)
        if acquired:
            browser._lock.release()
        callback_called.append(True)

    browser._on_idle_exit = exit_callback

    with browser.job_page():
        pass

    _fire_idle(browser)

    assert callback_called == [True]
    assert lock_free_during_callback == [True], "lock was still held when callback ran"
    assert handle.closed
    assert browser.state is SessionState.IDLE

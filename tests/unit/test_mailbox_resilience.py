"""Mailbox isolation, authorisation backoff and health reporting.

Production (2026-12-09): mailbox f's Google grant was revoked and the desk asked
Google again on every ~2 minute cycle (282 refused refreshes in one day). A
revoked grant only recovers through a new consent, so it must back off, never
affect other mailboxes, and be reported as what it is.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tests.unit.test_multi_account_session import _multi_settings, offline_builders  # noqa: F401

from translog_quote.errors import GmailAuthorizationRevoked
from translog_quote.interface.web import live_serialize
from translog_quote.interface.web.multi_account_session import MultiAccountSession

T0 = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.at = T0

    def now(self) -> datetime:
        return self.at

    def advance(self, **kw: float) -> None:
        self.at += timedelta(**kw)


@pytest.fixture
def desk(tmp_path: Path):
    ms = MultiAccountSession.build(_multi_settings(tmp_path, ("alpha", True), ("beta", True)))
    clock = Clock()
    for session in ms.sessions.values():
        session._clock = clock  # type: ignore[assignment]
    return ms, clock


def revoking(counter: list[int]):
    def poll() -> None:
        counter.append(1)
        raise GmailAuthorizationRevoked("Gmail token refresh was rejected (400: invalid_grant).")

    return poll


def test_a_revoked_mailbox_backs_off_instead_of_asking_google_every_cycle(desk) -> None:
    ms, clock = desk
    attempts: list[int] = []
    beta: list[int] = []
    ms.sessions["alpha"].poll = revoking(attempts)  # type: ignore[method-assign]
    ms.sessions["beta"].poll = lambda: beta.append(1)  # type: ignore[method-assign]

    for _ in range(5):  # five normal 2-minute cycles
        ms.poll()
        clock.advance(minutes=2)

    assert len(attempts) == 1  # not 5
    assert len(beta) == 5  # the healthy mailbox is never skipped or slowed
    assert ms.sessions["alpha"].last_poll_error == "GmailAuthorizationRevoked"


def test_backoff_grows_and_is_capped(desk) -> None:
    ms, clock = desk
    attempts: list[int] = []
    ms.sessions["alpha"].poll = revoking(attempts)  # type: ignore[method-assign]
    ms.sessions["beta"].poll = lambda: None  # type: ignore[method-assign]

    waits = []
    for _ in range(8):
        ms.poll()
        waits.append(ms.sessions["alpha"].auth_retry_at - clock.now())
        clock.advance(hours=3)  # always past the retry time

    assert waits[0] == timedelta(minutes=10)
    assert waits[1] == timedelta(minutes=20)
    assert max(waits) == timedelta(hours=2)  # never longer than the cap
    assert len(attempts) == 8


def test_reconnecting_a_mailbox_clears_the_backoff_immediately(desk) -> None:
    ms, _ = desk
    ms.sessions["alpha"].poll = revoking([])  # type: ignore[method-assign]
    ms.sessions["beta"].poll = lambda: None  # type: ignore[method-assign]
    ms.poll()
    assert ms.sessions["alpha"].authorization_backoff_active()

    ms.sessions["alpha"].mark_reconnected()

    assert not ms.sessions["alpha"].authorization_backoff_active()
    assert ms.sessions["alpha"].auth_failures == 0
    assert ms.sessions["alpha"].last_poll_error is None


def test_a_mailbox_that_recovers_resets_its_failure_count(desk) -> None:
    ms, clock = desk
    ms.sessions["alpha"].poll = revoking([])  # type: ignore[method-assign]
    ms.sessions["beta"].poll = lambda: None  # type: ignore[method-assign]
    ms.poll()
    assert ms.sessions["alpha"].auth_failures == 1

    clock.advance(minutes=11)
    ms.sessions["alpha"].poll = lambda: None  # type: ignore[method-assign]
    ms.poll()

    assert ms.sessions["alpha"].auth_failures == 0
    assert ms.sessions["alpha"].auth_retry_at is None


def test_other_failures_are_not_treated_as_authorisation_and_keep_normal_cadence(desk) -> None:
    ms, clock = desk
    attempts: list[int] = []

    def flaky() -> None:
        attempts.append(1)
        raise TimeoutError("gmail timed out")

    ms.sessions["alpha"].poll = flaky  # type: ignore[method-assign]
    ms.sessions["beta"].poll = lambda: None  # type: ignore[method-assign]
    for _ in range(3):
        ms.poll()
        clock.advance(minutes=2)

    assert len(attempts) == 3  # transient errors still retry every cycle
    assert not ms.sessions["alpha"].authorization_backoff_active()


def test_a_skipped_mailbox_reports_no_new_mail_rather_than_stale_counts(desk) -> None:
    ms, _ = desk
    ms.sessions["alpha"].poll = revoking([])  # type: ignore[method-assign]
    ms.sessions["beta"].poll = lambda: None  # type: ignore[method-assign]
    ms.poll()
    ms.sessions["alpha"].last_poll_new = 7  # stale value from an earlier cycle
    ms.poll()  # skipped by the backoff

    assert ms.sessions["alpha"].last_poll_new == 0


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        ({}, "healthy"),
        ({"last_poll_error": "GmailAuthorizationRevoked"}, "auth_required"),
        ({"last_poll_error": "TimeoutError"}, "polling_failed"),
        ({"_scan_incomplete": True}, "backlog"),
        ({"_oldest_pinned_at": T0 - timedelta(hours=2)}, "limited_progress"),
        ({"_oldest_pinned_at": T0 - timedelta(minutes=5)}, "healthy"),  # recent: not stuck
    ],
)
def test_mailbox_health_states(desk, setup, expected) -> None:
    ms, _ = desk
    session = ms.sessions["alpha"]
    for key, value in setup.items():
        setattr(session, key, value)
    assert session.mailbox_health == expected


def test_authorisation_outranks_everything_else_in_health(desk) -> None:
    ms, _ = desk
    session = ms.sessions["alpha"]
    session.last_poll_error = "GmailAuthorizationRevoked"
    session._scan_incomplete = True
    session._oldest_pinned_at = T0 - timedelta(days=9)
    assert session.mailbox_health == "auth_required"


def test_snapshot_names_each_mailbox_health_and_omits_healthy_ones(desk) -> None:
    ms, _ = desk
    ms.sessions["alpha"].poll = lambda: None  # type: ignore[method-assign]
    ms.sessions["beta"].poll = lambda: None  # type: ignore[method-assign]
    ms.poll()
    ms.sessions["beta"]._scan_incomplete = True

    problems = live_serialize.snapshot(ms)["poll"]["mailbox_problems"]  # type: ignore[index]

    assert problems == [
        {
            "account": "beta",
            "address": "beta@example.com",
            "needs_reauth": False,
            "health": "backlog",
        }
    ]


def test_each_mailbox_polls_independently_in_one_cycle(desk) -> None:
    ms, _ = desk
    seen: list[str] = []
    ms.sessions["alpha"].poll = lambda: seen.append("alpha")  # type: ignore[method-assign]
    ms.sessions["beta"].poll = lambda: seen.append("beta")  # type: ignore[method-assign]
    ms.poll()
    assert sorted(seen) == ["alpha", "beta"]


def test_a_flooded_mailbox_cannot_starve_another_mailboxs_budget(tmp_path: Path) -> None:
    """Each mailbox has its own Gmail get budget, so one drowning in mail (or stuck at
    its budget) never keeps another from reading its enquiry in the same cycle."""
    from tests.unit.test_gmail_get_budget import INCOMPLETE
    from tests.unit.test_mailbox_intake_progress import START, Inbox, source
    from tests.unit.test_operations_restart import _base_settings, _operations
    from tests.unit.test_operations_starvation import AlwaysExtractor

    from translog_quote.adapters.clock import FixedClock
    from translog_quote.adapters.email import CollectingEmailSink
    from translog_quote.interface.web.live_session import LiveSession

    def build(name: str, inbox: Inbox, budget: int) -> LiveSession:
        settings = _operations(_base_settings(tmp_path / name), since=START)
        gmail = source(inbox, budget=budget)
        session = LiveSession(
            settings,
            source=gmail,
            extractor=AlwaysExtractor(INCOMPLETE),
            sink=CollectingEmailSink(),
            clock=FixedClock(START + timedelta(days=1)),
        )
        gmail._seen = session._seen_message
        session.resume_operations()
        return session

    flood = [f"internal{i}" for i in range(200, 0, -1)]
    drowning = build("alpha", Inbox([flood]), budget=5)
    quiet_inbox = Inbox([["enquiry"]])
    quiet = build("beta", quiet_inbox, budget=5)

    ms = MultiAccountSession.build(_multi_settings(tmp_path, ("alpha", True), ("beta", True)))
    ms.sessions["alpha"] = drowning
    ms.sessions["beta"] = quiet
    ms.poll()

    assert len(quiet.requests) == 1  # beta read its enquiry in the very first cycle
    assert drowning._source.last_gets <= 5  # alpha stayed inside its own budget
    assert quiet_inbox.gets == ["enquiry"]


def test_a_reconnected_mailbox_is_polled_on_the_very_next_cycle_not_after_the_backoff(desk) -> None:
    ms, clock = desk
    ms.sessions["alpha"].poll = revoking([])  # type: ignore[method-assign]
    ms.sessions["beta"].poll = lambda: None  # type: ignore[method-assign]
    ms.poll()
    clock.advance(minutes=2)  # still deep inside the 10 minute backoff

    polled: list[int] = []
    ms.sessions["alpha"].mark_reconnected()
    ms.sessions["alpha"].poll = lambda: polled.append(1)  # type: ignore[method-assign]
    ms.poll()

    assert polled == [1]
    assert ms.sessions["alpha"].last_poll_error is None
    assert ms.sessions["alpha"].mailbox_health in {"healthy", "backlog", "limited_progress"}


def test_an_unexpected_crash_in_one_mailbox_never_stops_the_others_or_their_health(desk) -> None:
    ms, _ = desk
    beta: list[int] = []

    def crash() -> None:
        raise RuntimeError("unexpected")

    ms.sessions["alpha"].poll = crash  # type: ignore[method-assign]
    ms.sessions["beta"].poll = lambda: beta.append(1)  # type: ignore[method-assign]
    for _ in range(3):
        ms.poll()

    assert len(beta) == 3
    assert ms.sessions["alpha"].mailbox_health == "polling_failed"
    assert ms.sessions["beta"].mailbox_health == "healthy"
    assert not ms.sessions["alpha"].authorization_backoff_active()  # not an auth problem


def test_backoff_survives_a_failed_retry_and_still_recovers_after_reconnect(desk) -> None:
    ms, clock = desk
    attempts: list[int] = []
    ms.sessions["alpha"].poll = revoking(attempts)  # type: ignore[method-assign]
    ms.sessions["beta"].poll = lambda: None  # type: ignore[method-assign]
    ms.poll()
    clock.advance(minutes=11)
    ms.poll()  # retry after the first backoff: refused again, so it doubles
    assert len(attempts) == 2
    clock.advance(minutes=11)
    ms.poll()
    assert len(attempts) == 2  # the second backoff (20 min) is still running

    ms.sessions["alpha"].mark_reconnected()
    ms.sessions["alpha"].poll = lambda: None  # type: ignore[method-assign]
    ms.poll()
    assert ms.sessions["alpha"].auth_failures == 0
    assert ms.sessions["alpha"].mailbox_health == "healthy"

"""M5-S2 runner and gates: regex stays authoritative, nothing accumulates, nothing leaks.

Synthetic data and scripted observers only. No Gmail, WebCargo, model or real Redis.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import SecretStr
from tests.unit.shadow_support import CANARY, RecordingRedis, shadow_threads, wait_until
from tests.unit.test_intent_decider import _corpus, _email, _Failing, _span

from translog_quote import bootstrap
from translog_quote.adapters.extraction.observer import ScriptedConversationObserver
from translog_quote.adapters.store.intent_shadow_redis import RedisIntentShadowStore
from translog_quote.config import Settings
from translog_quote.domain.conversation.intent import MailIntent
from translog_quote.domain.conversation.observation import ObservationKind
from translog_quote.domain.email import NO_FACTS, RawEmail
from translog_quote.errors import ContractViolation, TransientFailure
from translog_quote.pipeline.intent_decider import (
    CandidateIntentDecider,
    LegacyIntentDecider,
    ShadowIntentDecider,
)
from translog_quote.pipeline.intent_shadow_runner import ShadowRunner

NOW = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
VAGUE = "Can you help us with a shipment next month?"
M1 = "<m1@customer.test>"
SAYS_YES = ScriptedConversationObserver({M1: (_span(ObservationKind.RFQ_REQUEST, VAGUE),)})


class _Clock:
    def now(self) -> datetime:
        return NOW


class _Budget:
    def __init__(self, grants: int = 10**6) -> None:
        self.grants, self.calls, self.fail = grants, 0, False

    def charge_inspection(self, now: datetime) -> bool:
        self.calls += 1
        if self.fail:
            raise ConnectionError("down")
        self.grants -= 1
        return self.grants >= 0


class _Records:
    def __init__(self) -> None:
        self.items: list[Any] = []
        self.fail = False

    def put(self, record: Any) -> None:
        if self.fail:
            raise ConnectionError("down")
        self.items.append(record)


def _runner(
    observer: Any = SAYS_YES,
    *,
    budget: Any = None,
    records: Any = None,
    queue_size: int = 8,
    max_age: float = 300,
    breaker: float = 60,
    idle: float = 30.0,
    monotonic: Any = time.monotonic,
    cancel: Any = lambda: None,
    release: Any = lambda: None,
) -> tuple[ShadowRunner, _Budget, _Records]:
    budget = budget or _Budget()
    records = records or _Records()

    def make_inner(sink: Any) -> ShadowIntentDecider:
        return ShadowIntentDecider(
            live=LegacyIntentDecider(),
            candidate=CandidateIntentDecider(observer),
            sink=sink,
            clock=lambda: NOW,
            max_model_calls_per_day=10**9,
        )

    runner = ShadowRunner(
        live=LegacyIntentDecider(),
        make_inner=make_inner,
        budget=budget,
        records=records,
        clock=_Clock(),
        queue_size=queue_size,
        max_age_seconds=max_age,
        breaker_seconds=breaker,
        idle_seconds=idle,
        cancel=cancel,
        release=release,
        monotonic=monotonic,
    )
    return runner, budget, records


def _read(decider: Any, email: RawEmail) -> Any:
    return decider.read(email, subject=email.subject, linked=None, correlated=False, facts=NO_FACTS)


@pytest.fixture(autouse=True)
def _no_leftover_threads() -> Any:
    yield
    assert wait_until(lambda: not shadow_threads(), 3.0), "a shadow thread outlived its test"


# ------------------------------------------------------------ regex stays authoritative


def test_every_fixture_reads_exactly_as_regex_does_and_only_uncertain_starts_a_thread() -> None:
    runner, _, _ = _runner(SAYS_YES)
    legacy = LegacyIntentDecider()
    for subject, body in _corpus():
        email = _email(body, subject=subject)
        assert _read(runner, email) == _read(legacy, email)
    runner.close()


def test_a_disagreeing_candidate_is_recorded_and_the_reading_is_unchanged() -> None:
    runner, _, records = _runner(SAYS_YES)
    reading = _read(runner, _email(VAGUE))
    assert reading.intent is MailIntent.UNCERTAIN
    assert wait_until(lambda: len(records.items) == 1)
    assert records.items[0].disagrees
    runner.close()


def test_a_certain_message_creates_no_thread_no_budget_call_no_record() -> None:
    runner, budget, records = _runner()
    _read(runner, _email("Please quote 500 kg BOM to FRA."))
    assert (shadow_threads(), budget.calls, records.items) == ([], 0, [])
    runner.close()


# ------------------------------------------------------------ failures never reach the message


@pytest.mark.parametrize(
    "failure", [TransientFailure("down"), ContractViolation("bad"), RuntimeError("boom")]
)
def test_a_model_failure_leaves_the_reading_and_the_worker_alive(failure: Exception) -> None:
    runner, _, records = _runner(_Failing(failure))
    try:
        assert _read(runner, _email(VAGUE)) == _read(LegacyIntentDecider(), _email(VAGUE))
        assert wait_until(lambda: runner.counts["processed"] == 1)
        assert _read(runner, _email(VAGUE)) == _read(LegacyIntentDecider(), _email(VAGUE))
        if isinstance(failure, TransientFailure):
            # An unavailable provider pauses shadow instead of retrying every message.
            assert runner.counts["skipped"] == 1 and runner.counts["processed"] == 1
        else:
            assert wait_until(lambda: runner.counts["processed"] == 2)
    finally:
        runner.close()


def test_a_budget_outage_stops_model_calls_and_commands_for_the_breaker_window() -> None:
    now = [0.0]
    runner, budget, records = _runner(monotonic=lambda: now[0], breaker=60)
    budget.fail = True
    _read(runner, _email(VAGUE))
    assert wait_until(lambda: runner.counts["store_errors"] == 1)
    for _ in range(5):
        assert _read(runner, _email(VAGUE)).intent is MailIntent.UNCERTAIN
    assert budget.calls == 1, "silent while the breaker is open"
    assert runner.counts["skipped"] == 5 and records.items == []
    now[0] = 61.0
    budget.fail = False
    _read(runner, _email(VAGUE))
    assert wait_until(lambda: len(records.items) == 1), "resumes after the window"
    runner.close()


def test_a_record_write_outage_trips_the_breaker_and_loses_only_the_record() -> None:
    runner, budget, records = _runner()
    records.fail = True
    assert _read(runner, _email(VAGUE)).intent is MailIntent.UNCERTAIN
    assert wait_until(lambda: runner.counts["store_errors"] == 1)
    _read(runner, _email(VAGUE))
    assert budget.calls == 1
    runner.close()


def test_an_exhausted_budget_makes_no_model_call_and_writes_no_record() -> None:
    observer = ScriptedConversationObserver({M1: (_span(ObservationKind.RFQ_REQUEST, VAGUE),)})
    runner, budget, records = _runner(observer, budget=_Budget(grants=0))
    _read(runner, _email(VAGUE))
    assert wait_until(lambda: runner.counts["exhausted"] == 1)
    assert observer.calls == 0 and records.items == []
    runner.close()


def test_a_pause_holds_shadow_without_touching_the_budget() -> None:
    runner, budget, _ = _runner()
    runner.set_paused(True)
    assert _read(runner, _email(VAGUE)).intent is MailIntent.UNCERTAIN
    assert (budget.calls, runner.counts["skipped"], runner.counts["queued"]) == (0, 1, 0)
    runner.close()


def test_a_stale_job_is_dropped_unread() -> None:
    now = [0.0]
    gate = threading.Event()

    class _Blocking:
        model_id = "blocking"

        def observe_conversation(self, view: Any) -> Any:
            gate.wait(5)
            return SAYS_YES.observe_conversation(view)

    runner, budget, _ = _runner(_Blocking(), monotonic=lambda: now[0], max_age=300)
    _read(runner, _email(VAGUE))
    assert wait_until(lambda: budget.calls == 1)
    _read(runner, _email(VAGUE))  # waits behind the first
    now[0] = 1000.0
    gate.set()
    assert wait_until(lambda: runner.counts["dropped_stale"] == 1)
    runner.close()


# ------------------------------------------------------------ bounded queue and threads


def test_a_full_queue_drops_the_newest_and_never_blocks_the_reader() -> None:
    gate = threading.Event()

    class _Blocking:
        model_id = "blocking"

        def observe_conversation(self, view: Any) -> Any:
            gate.wait(10)
            return SAYS_YES.observe_conversation(view)

    runner, budget, _ = _runner(_Blocking(), queue_size=8)
    _read(runner, _email(VAGUE))
    assert wait_until(lambda: budget.calls == 1)  # one in flight, queue empty
    started = time.monotonic()
    for _ in range(8 + 5):
        _read(runner, _email(VAGUE))
    assert time.monotonic() - started < 1.0, "reads never wait for the model"
    assert (runner.counts["queued"], runner.counts["dropped_full"]) == (1 + 8, 5)
    gate.set()
    assert wait_until(lambda: runner.counts["processed"] == 9)
    runner.close()


def test_hundreds_of_uncertain_messages_never_grow_the_thread_count() -> None:
    runner, _, _ = _runner()
    peak = 0
    for _ in range(300):
        _read(runner, _email(VAGUE))
        peak = max(peak, len(shadow_threads()))
    assert peak == 1
    runner.close()


def test_close_discards_the_queue_cancels_and_releases_after_the_thread_ends() -> None:
    order: list[str] = []
    gate = threading.Event()

    class _Blocking:
        model_id = "blocking"

        def observe_conversation(self, view: Any) -> Any:
            gate.wait(10)
            return SAYS_YES.observe_conversation(view)

    runner, budget, records = _runner(
        _Blocking(),
        cancel=lambda: (order.append("cancel"), gate.set()),
        release=lambda: order.append("release"),
    )
    for _ in range(4):
        _read(runner, _email(VAGUE))
    assert wait_until(lambda: budget.calls == 1)
    runner.close()
    assert order == ["cancel", "release"]
    assert not shadow_threads()
    assert budget.calls == 1, "queued jobs were discarded, not run"
    assert _read(runner, _email(VAGUE)).intent is MailIntent.UNCERTAIN
    assert not shadow_threads(), "nothing restarts after close"
    runner.close()  # idempotent


def test_close_does_not_hang_on_a_call_that_ignores_cancel_and_leaves_the_client_to_it() -> None:
    gate = threading.Event()
    released: list[str] = []

    class _Stuck:
        model_id = "stuck"

        def observe_conversation(self, view: Any) -> Any:
            gate.wait(10)
            raise TransientFailure("gave up")

    runner, budget, _ = _runner(_Stuck(), release=lambda: released.append("release"))
    _read(runner, _email(VAGUE))
    assert wait_until(lambda: budget.calls == 1)
    started = time.monotonic()
    runner.close(timeout=0.2)
    assert time.monotonic() - started < 1.0
    assert released == [], "the client is not closed under a call still using it"
    assert len(shadow_threads()) == 1, "one thread, bounded by the call's own deadline"
    gate.set()
    assert wait_until(lambda: not shadow_threads())


# ------------------------------------------------------------ gates: everything off


def _settings(**shadow: Any) -> Settings:
    base = Settings(_env_file=None)  # type: ignore[call-arg]
    return base.model_copy(
        update={
            "intent_shadow": base.intent_shadow.model_copy(update=shadow),
            "openrouter": base.openrouter.model_copy(update={"api_key": SecretStr("k-synthetic")}),
            "demo": base.demo.model_copy(update={"durable_backend": "redis"}),
        }
    )


OPEN = {"enabled": True, "accounts": frozenset({"a"}), "max_inspections_per_account_per_day": 5}


def test_every_default_is_off() -> None:
    s = Settings(_env_file=None).intent_shadow  # type: ignore[call-arg]
    assert (s.enabled, s.accounts, s.max_inspections_per_account_per_day, s.persist_evidence) == (
        False,
        frozenset(),
        0,
        False,
    )
    assert (s.queue_size, s.queue_max_age_seconds) == (8, 300)


@pytest.mark.parametrize(
    "closed",
    [
        {"enabled": False},
        {"accounts": frozenset()},
        {"accounts": frozenset({"other"})},
        {"max_inspections_per_account_per_day": 0},
    ],
)
def test_one_closed_gate_builds_nothing_and_touches_no_client(
    closed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*_: Any, **__: Any) -> Any:
        raise AssertionError("shadow built something while a gate was closed")

    monkeypatch.setattr(bootstrap, "build_redis_client", forbidden)
    monkeypatch.setattr(
        "translog_quote.adapters.extraction.shadow_transport.ShadowChatTransport", forbidden
    )
    settings = _settings(**{**OPEN, **closed})
    assert bootstrap.build_intent_shadow_runner(settings, account_id="a", clock=_Clock()) is None
    assert not shadow_threads()


def test_no_key_or_a_non_redis_backend_also_builds_nothing() -> None:
    no_key = _settings(**OPEN).model_copy(
        update={"openrouter": _settings().openrouter.model_copy(update={"api_key": None})}
    )
    files = _settings(**OPEN).model_copy(
        update={"demo": _settings().demo.model_copy(update={"durable_backend": "filesystem"})}
    )
    for settings in (no_key, files):
        assert (
            bootstrap.build_intent_shadow_runner(settings, account_id="a", clock=_Clock()) is None
        )


def test_a_build_failure_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_: Any) -> Any:
        raise OSError("redis url invalid")

    monkeypatch.setattr(bootstrap, "build_redis_client", broken)
    monkeypatch.setattr(bootstrap, "_shadow_clients", {})
    assert (
        bootstrap.build_intent_shadow_runner(_settings(**OPEN), account_id="a", clock=_Clock())
        is None
    )


def test_all_gates_open_builds_one_runner_but_no_thread_until_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = RecordingRedis()
    monkeypatch.setattr(bootstrap, "build_redis_client", lambda _s: redis)
    monkeypatch.setattr(bootstrap, "_shadow_clients", {})
    runner = bootstrap.build_intent_shadow_runner(_settings(**OPEN), account_id="a", clock=_Clock())
    assert isinstance(runner, ShadowRunner)
    assert (shadow_threads(), redis.commands) == ([], []), "idle runner: no thread, no command"
    runner.close()


# ------------------------------------------------------------ concurrency across mailboxes


def test_many_mailboxes_run_concurrently_with_separate_budgets_and_keys() -> None:
    redis = RecordingRedis()
    runners = []
    for account in ("a", "b", "c", "d"):
        store = RedisIntentShadowStore(
            redis, account_id=account, daily_inspections=5, retention_days=14
        )
        runner, _, _ = _runner(budget=store, records=store)
        runners.append((account, runner))

    def feed(runner: ShadowRunner) -> None:
        for i in range(12):
            _read(runner, _email(VAGUE).model_copy(update={"message_id": f"<m{i}@customer.test>"}))

    threads = [threading.Thread(target=feed, args=(r,)) for _, r in runners]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert wait_until(
        lambda: sum(r.counts["processed"] + r.counts["exhausted"] for _, r in runners) >= 4
    )
    for _, runner in runners:
        runner.close(timeout=5)
    for account, _ in runners:
        key = [k for k in redis.values if f":{account}:ci:ishadow-inspections:" in k]
        assert len(key) == 1
        assert redis.values[key[0]] >= 1
    assert all(":ci:ishadow" in k for k in [*redis.values, *redis.strings]), (
        "nothing outside the shadow key family"
    )
    granted = {a: sum(1 for k in redis.strings if f":{a}:ci:ishadow:" in k) for a, _ in runners}
    assert all(0 < n <= 5 for n in granted.values()), granted


# ------------------------------------------------------------ nothing sensitive leaks


def test_customer_text_and_provider_errors_reach_no_log_and_no_record(
    caplog: pytest.LogCaptureFixture,
) -> None:
    body = f"{VAGUE} {CANARY}"
    observer = ScriptedConversationObserver({M1: (_span(ObservationKind.RFQ_REQUEST, body),)})
    redis = RecordingRedis()
    store = RedisIntentShadowStore(redis, account_id="a", daily_inspections=9, retention_days=14)
    runner, _, _ = _runner(observer, budget=store, records=store)
    with caplog.at_level(logging.DEBUG):
        _read(runner, _email(body, subject=f"subject {CANARY}"))
        assert wait_until(lambda: runner.counts["processed"] == 1)
        failing, _, _ = _runner(_Failing(TransientFailure(f"provider echoed {CANARY}")))
        _read(failing, _email(body))
        assert wait_until(lambda: failing.counts["processed"] == 1)
        broken, _, records = _runner(budget=_Budget())
        records.fail = True
        _read(broken, _email(body))
        assert wait_until(lambda: broken.counts["store_errors"] == 1)
        for r in (runner, failing, broken):
            r.close()
    assert CANARY not in caplog.text
    stored = " ".join(v for v, _ in redis.strings.values())
    assert stored and CANARY not in stored
    assert all(CANARY not in k for k in [*redis.values, *redis.strings])


def test_an_idle_worker_exits_and_the_next_job_restarts_it() -> None:
    runner, _, records = _runner(idle=0.3)
    _read(runner, _email(VAGUE))
    assert wait_until(lambda: len(records.items) == 1)
    assert wait_until(lambda: not shadow_threads(), 3.0), "an idle runner holds no thread"
    _read(runner, _email(VAGUE))
    assert wait_until(lambda: len(records.items) == 2), "restarted by the next job"
    runner.close()


def test_the_web_layers_shared_redis_client_is_used_when_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared = RecordingRedis()

    def forbidden(_: Any) -> Any:
        raise AssertionError("shadow opened a connection of its own")

    monkeypatch.setattr(bootstrap, "build_redis_client", forbidden)
    runner = bootstrap.build_intent_shadow_runner(
        _settings(**OPEN), account_id="a", clock=_Clock(), redis_factory=lambda: shared
    )
    assert isinstance(runner, ShadowRunner)
    _read(runner, _email(VAGUE))
    assert wait_until(lambda: runner.counts["processed"] + runner.counts["store_errors"] >= 1)
    assert shared.commands, "its budget went through the handed-over client"
    runner.close()


def test_after_the_provider_is_unavailable_shadow_pauses_instead_of_blocking_per_message() -> None:
    now = [0.0]
    calls: list[int] = []

    class _Down:
        model_id = "down"

        def observe_conversation(self, view: Any) -> Any:
            calls.append(1)
            raise TransientFailure("provider unavailable")

    runner, budget, _ = _runner(_Down(), monotonic=lambda: now[0])
    _read(runner, _email(VAGUE))
    assert wait_until(lambda: len(calls) == 1)
    assert wait_until(lambda: runner._provider_until > 0)
    for _ in range(6):
        _read(runner, _email(VAGUE))
    assert (len(calls), budget.calls, runner.counts["skipped"]) == (1, 1, 6)
    now[0] = 31.0  # the pause is over
    _read(runner, _email(VAGUE))
    assert wait_until(lambda: len(calls) == 2)
    runner.close()


def test_at_most_one_model_call_is_ever_in_flight() -> None:
    state = {"now": 0, "peak": 0}
    lock = threading.Lock()

    class _Measuring:
        model_id = "measuring"

        def observe_conversation(self, view: Any) -> Any:
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(0.01)
            with lock:
                state["now"] -= 1
            return SAYS_YES.observe_conversation(view)

    runner, _, _ = _runner(_Measuring(), queue_size=64)
    feeders = [
        threading.Thread(target=lambda: [_read(runner, _email(VAGUE)) for _ in range(40)])
        for _ in range(4)
    ]
    [t.start() for t in feeders]
    [t.join() for t in feeders]
    assert wait_until(
        lambda: (
            runner.counts["processed"] + runner.counts["dropped_full"] >= 160
            or runner._queue.empty()
        )
    )
    runner.close()
    assert state["peak"] == 1
    assert len(shadow_threads()) == 0


def test_the_inspection_charge_is_documented_as_not_a_model_call() -> None:
    from translog_quote.ports.intent_shadow import ShadowBudget

    assert "model_calls" in (ShadowBudget.__doc__ or "")
    assert "charge_inspection" in dir(ShadowBudget)


def test_the_accounts_allowlist_parses_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TRANSLOG_INTENT_SHADOW__ENABLED", "true")
    monkeypatch.setenv("TRANSLOG_INTENT_SHADOW__ACCOUNTS", '["account-a","default"]')
    monkeypatch.setenv("TRANSLOG_INTENT_SHADOW__MAX_INSPECTIONS_PER_ACCOUNT_PER_DAY", "7")
    s = Settings(_env_file=None).intent_shadow  # type: ignore[call-arg]
    assert (s.enabled, s.accounts, s.max_inspections_per_account_per_day) == (
        True,
        frozenset({"account-a", "default"}),
        7,
    )

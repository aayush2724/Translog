"""The engine's desk wiring (plan M3): off by default, gated when on.

With production settings (``conversation.mode`` off) a poll, an approve, a
close and a finished rate search issue no ``ci:*`` Redis command and build no
engine. With the mode forced on (only possible in tests; settings allow
``off`` alone) the gated paths hold: restart link rebuild (§11.7), the closed
business status guard on a draft (§13.7), the late-result guard with a
business status (§11.9), and the poll pass with its budget and mirroring.
"""

from __future__ import annotations

from typing import Any

import pytest
from tests.unit.fake_redis_watch import WatchingRedis
from tests.unit.test_gmail_thread import REPLY_EXTRACTION, ScriptedExtractor
from tests.unit.test_live_browser_bridge import (
    _RESOLVABLE_ENQUIRY,
    APPROVER,
    JOB_ID,
    QueueSpy,
    _completed_status,
    _forbid_demo_provider,
    _install_queue,
    _only,
    _settings,
)
from tests.unit.test_web_live import ENQUIRY, REPLY, GrowingSource

from translog_quote.adapters.clock import FixedClock
from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.adapters.store import InMemoryStore
from translog_quote.adapters.store.redis import RedisStore
from translog_quote.config import Settings, WebCargoMode
from translog_quote.config.settings import ConversationSettings
from translog_quote.domain.conversation.status import BusinessStatus, ConversationStatus
from translog_quote.domain.workflow import RequestState
from translog_quote.interface.jobs import JobState, JobStatus
from translog_quote.interface.web.live_session import LiveSequenceError, LiveSession


def _session(settings: Settings, durable: Any, sink: CollectingEmailSink) -> LiveSession:
    return LiveSession(
        settings,
        source=GrowingSource((ENQUIRY,), (ENQUIRY, REPLY)),  # type: ignore[arg-type]
        sink=sink,
        extractor=ScriptedExtractor(_RESOLVABLE_ENQUIRY, REPLY_EXTRACTION),
        clock=FixedClock(),
        durable=durable,
    )


def _engine_on(settings: Settings, mode: str = "suggest") -> Settings:
    return settings.model_copy(
        update={"conversation": ConversationSettings.model_construct(mode=mode)}
    )


# --- mode off: nothing at all -------------------------------------------------


def test_mode_off_issues_no_ci_command_through_poll_approve_and_rates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy = QueueSpy(fetch_returns=JobStatus(job_id=JOB_ID, state=JobState.QUEUED))
    _install_queue(monkeypatch, spy)
    _forbid_demo_provider(monkeypatch)
    redis = WatchingRedis()
    session = _session(
        _settings(WebCargoMode.BROWSER), RedisStore(redis, account_id="a"), CollectingEmailSink()
    )
    assert session._engine is None
    session.poll()
    session.approve_clarification(by=APPROVER)
    session.poll()
    spy._fetch_returns = _completed_status(is_simulated=False, departure_label="16/09/2026")
    session.poll()
    assert _only(session).state is RequestState.RATE_SELECTED
    assert redis.commands, "the store was used"
    assert not [c for c in redis.commands if ":ci:" in c]


def test_mode_off_close_issues_no_ci_command() -> None:
    redis = WatchingRedis()
    session = _session(
        _settings(WebCargoMode.MOCK), RedisStore(redis, account_id="a"), CollectingEmailSink()
    )
    session.poll()
    request = _only(session)
    session.close_clarification(request.request_id, by=APPROVER, note="Duplicate.")
    session.close()
    assert not [c for c in redis.commands if ":ci:" in c]


def test_production_settings_can_turn_on_shadow_only() -> None:
    """Shadow (M5) is settable, with its own gating tests in test_conversation_shadow.
    Suggest and auto (M6) are not."""
    from pydantic import ValidationError

    assert Settings(_env_file=None, conversation={"mode": "shadow"}).conversation.mode == "shadow"  # type: ignore[call-arg]
    for mode in ("suggest", "auto"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, conversation={"mode": mode})  # type: ignore[call-arg]


# --- mode on (tests only) -----------------------------------------------------


def test_a_mailbox_without_conversation_reads_keeps_the_engine_off() -> None:
    session = _session(
        _engine_on(_settings(WebCargoMode.MOCK)), InMemoryStore(), CollectingEmailSink()
    )
    assert session._engine is None


def _store_with_request_and_link(target: str) -> tuple[InMemoryStore, str]:
    store = InMemoryStore()
    seed = _session(_settings(WebCargoMode.MOCK), store, CollectingEmailSink())
    seed.poll()
    rid = _only(seed).request_id
    row = ConversationStatus(
        request_id=rid, status=BusinessStatus.LINKED, canonical_request_id=target, version=1
    )
    store._ci.status[rid] = row.model_dump_json()
    return store, rid


def test_a_dangling_conversation_link_stops_the_start() -> None:
    store, _ = _store_with_request_and_link("missing-request")
    with pytest.raises(LiveSequenceError, match="Conversation link invalid"):
        _session(_engine_on(_settings(WebCargoMode.MOCK)), store, CollectingEmailSink())


def test_mode_off_never_reads_the_links() -> None:
    store, _ = _store_with_request_and_link("missing-request")
    _session(_settings(WebCargoMode.MOCK), store, CollectingEmailSink())  # does not raise


def test_a_closed_business_status_blocks_sending_the_draft_but_not_closing_it() -> None:
    sink = CollectingEmailSink()
    store = InMemoryStore()
    session = _session(_engine_on(_settings(WebCargoMode.MOCK)), store, sink)
    session.poll()
    request = _only(session)
    session._engine = object()  # the guard is on whenever the engine is
    store._ci.status[request.request_id] = ConversationStatus(
        request_id=request.request_id, status=BusinessStatus.DECLINED, owner="none", version=1
    ).model_dump_json()
    with pytest.raises(LiveSequenceError, match="closed by a recorded decision"):
        session.approve_clarification(by=APPROVER, request_id=request.request_id)
    assert sink.sent == []
    assert not request.clarification_delivery_uncertain
    # Closing the draft sends nothing and agrees with the closed status.
    session.close_clarification(request.request_id, by=APPROVER, note="Declined by phone.")
    assert request.state is RequestState.RESOLVED
    assert sink.sent == []


def test_a_late_result_with_a_closed_business_status_is_not_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy = QueueSpy(fetch_returns=JobStatus(job_id=JOB_ID, state=JobState.QUEUED))
    _install_queue(monkeypatch, spy)
    _forbid_demo_provider(monkeypatch)
    store = InMemoryStore()
    session = _session(_engine_on(_settings(WebCargoMode.BROWSER)), store, CollectingEmailSink())
    session.poll()
    session.approve_clarification(by=APPROVER)
    session.poll()  # enqueues
    request = _only(session)
    session._engine = _StubEngine()
    store._ci.status[request.request_id] = ConversationStatus(
        request_id=request.request_id, status=BusinessStatus.CANCELLED, owner="none", version=1
    ).model_dump_json()
    spy._fetch_returns = _completed_status(is_simulated=False, departure_label="16/09/2026")
    session.poll()
    assert request.packet is None
    assert request.rate_job_id is None


class _Record:
    workflow_effect = RequestState.RESOLVED


class _Analysis:
    record = _Record()
    skipped = ""


class _Outcome:
    result = "applied"


class _StubEngine:
    """Stands in for the analyzer to test the desk's pass around it."""

    def __init__(
        self, store: Any = None, settle: set[str] | None = None, working: Any = None
    ) -> None:
        self.calls: list[str] = []
        self.store = store
        self.working = working
        self.settle = settle or set()
        self.rows: dict[str, Any] = {}

    def owner(self, rid: str) -> str:
        return "us"

    def run(self, rid: str, *, thread_id: str) -> tuple[Any, Any]:
        self.calls.append(rid)
        if rid in self.settle:
            request = self.store.get_request(rid) or self.working.get_request(rid)
            self.store.save_request(request.model_copy(update={"state": RequestState.RESOLVED}))
            return _Analysis(), _Outcome()
        return None, None


def test_the_poll_pass_is_bounded_and_mirrors_a_committed_effect() -> None:
    store = InMemoryStore()
    session = _session(_engine_on(_settings(WebCargoMode.MOCK)), store, CollectingEmailSink())
    session.poll()
    request = _only(session)
    session._source.enquiry_thread = lambda _mid: "t1"  # type: ignore[attr-defined]
    engine = _StubEngine(store, settle={request.request_id}, working=session._working)
    session._engine = engine
    session._analyse_conversations()
    assert engine.calls == [request.request_id]
    assert request.state is RequestState.RESOLVED
    assert request.clarification is None
    assert session._working.get_request(request.request_id).state is RequestState.RESOLVED


def test_the_poll_pass_respects_its_budget() -> None:
    store = InMemoryStore()
    settings = _engine_on(_settings(WebCargoMode.MOCK))
    settings = settings.model_copy(
        update={
            "conversation": ConversationSettings.model_construct(
                mode="suggest",
                max_analyses_per_poll=0,
                sent_budget=3,
                analyzer_get_budget=10,
                sent_check_interval_minutes=10,
            )
        }
    )
    session = _session(settings, store, CollectingEmailSink())
    session.poll()
    session._source.enquiry_thread = lambda _mid: "t1"  # type: ignore[attr-defined]
    engine = _StubEngine(store)
    session._engine = engine
    session._analyse_conversations()
    assert engine.calls == []


def test_an_idle_poll_selects_nothing_until_mail_arrives_or_a_check_is_due() -> None:
    from datetime import timedelta

    store = InMemoryStore()
    session = _session(_engine_on(_settings(WebCargoMode.MOCK)), store, CollectingEmailSink())
    session.poll()
    request = _only(session)
    session._source.enquiry_thread = lambda _mid: "t1"  # type: ignore[attr-defined]
    engine = _StubEngine(store)
    session._engine = engine
    session._analyse_conversations()
    session._analyse_conversations()
    assert engine.calls == [request.request_id]  # the second pass found nothing new
    # A new message committed to the thread makes it a candidate again.
    thread = session._working.all_threads()[0]
    session._working.save_thread(
        thread.model_copy(update={"message_ids": (*thread.message_ids, "<new@x>")})
    )
    session._analyse_conversations()
    assert len(engine.calls) == 2
    # And so does the Sent-side check, once its interval has passed.
    session._clock = FixedClock(session._clock.now() + timedelta(minutes=11))
    session._analyse_conversations()
    assert len(engine.calls) == 3


def test_the_gmail_sub_budget_bounds_analyses_per_poll() -> None:
    settings = _settings(WebCargoMode.MOCK).model_copy(
        update={
            "conversation": ConversationSettings.model_construct(
                mode="suggest",
                max_analyses_per_poll=4,
                sent_budget=3,
                analyzer_get_budget=4,  # < 2 + 3: not even one analysis fits
                sent_check_interval_minutes=10,
            )
        }
    )
    store = InMemoryStore()
    session = _session(settings, store, CollectingEmailSink())
    session.poll()
    session._source.enquiry_thread = lambda _mid: "t1"  # type: ignore[attr-defined]
    engine = _StubEngine(store)
    session._engine = engine
    session._analyse_conversations()
    assert engine.calls == []


def test_a_restarted_desk_does_not_reread_an_unchanged_conversation() -> None:
    store = InMemoryStore()
    session = _session(_engine_on(_settings(WebCargoMode.MOCK)), store, CollectingEmailSink())
    session.poll()
    request = _only(session)
    session._source.enquiry_thread = lambda _mid: "t1"  # type: ignore[attr-defined]
    thread = next(t for t in session._working.all_threads() if t.request_id == request.request_id)
    engine = _StubEngine(store)
    engine.analysed_counts = {request.request_id: len(thread.message_ids)}  # type: ignore[attr-defined]
    session._engine = engine
    session._seed_engine_seen(engine)
    session._analyse_conversations()
    assert engine.calls == []  # no mailbox read until new mail or the check is due


def test_counted_gmail_spend_stops_the_pass_inside_the_sub_budget() -> None:
    settings = _settings(WebCargoMode.MOCK).model_copy(
        update={
            "conversation": ConversationSettings.model_construct(
                mode="suggest",
                max_analyses_per_poll=10,
                sent_budget=3,
                analyzer_get_budget=10,
                sent_check_interval_minutes=10,
            )
        }
    )
    store = InMemoryStore()
    session = _session(settings, store, CollectingEmailSink())
    session.poll()
    session._source.enquiry_thread = lambda _mid: "t1"  # type: ignore[attr-defined]

    class _Spending(_StubEngine):
        gmail_calls = 0

        def run(self, rid: str, *, thread_id: str) -> Any:
            self.gmail_calls += 7  # a probe that found a change, then a full read
            return super().run(rid, thread_id=thread_id)

    engine = _Spending(store)
    engine.gmail_calls = 0
    session._engine = engine
    # Three candidates: two more requests sharing the one thread shape.
    thread = session._working.all_threads()[0]
    request = _only(session)
    for n in (2, 3):
        rid = f"{request.request_id}~x{n}"
        session.requests[rid] = request
        session._working.save_thread(thread.model_copy(update={"request_id": rid}))
    session._analyse_conversations()
    assert len(engine.calls) == 1  # 7 spent; another worst case (7) would pass 10


# --- M4: the business projection on the snapshot --------------------------------


def test_mode_off_snapshot_is_unchanged_and_issues_no_ci_command() -> None:
    from translog_quote.interface.web.live_serialize import _snapshot, snapshot

    redis = WatchingRedis()
    session = _session(
        _settings(WebCargoMode.MOCK), RedisStore(redis, account_id="a"), CollectingEmailSink()
    )
    session.poll()
    before = len(redis.commands)
    payload = snapshot(session)
    assert "business" not in payload
    assert payload == _snapshot(session)  # byte-for-byte the pre-M4 desk
    assert not [c for c in redis.commands[before:] if ":ci:" in c]
    assert session.conversation_rows() is None
    assert session.conversation_decisions() == ()
    assert all(r.conversation is None for r in session.requests.values())


def _engine_with(store: Any, session: LiveSession, status: BusinessStatus, owner: str) -> Any:
    request = _only(session)
    engine = _StubEngine(store)
    engine.rows = {
        request.request_id: ConversationStatus(
            request_id=request.request_id,
            status=status,
            owner=owner,  # type: ignore[arg-type]
        )
    }
    session._engine = engine
    return request


@pytest.mark.parametrize(
    ("status", "owner", "counted", "bucket", "outcome"),
    [
        # A delivered quotation and a commercially completed one stay distinct.
        (BusinessStatus.QUOTED, "customer", 1, "quoted", "quotation_sent"),
        (BusinessStatus.ACCEPTED, "none", 1, "quoted", "accepted"),
        (BusinessStatus.CLOSED_WITHOUT_QUOTATION, "none", 1, "closed", None),
        # Excluded correspondence and linked duplicates are not enquiries.
        (BusinessStatus.EXCLUDED, "none", 0, None, None),
        (BusinessStatus.LINKED, "none", 0, None, None),
        # Ours to act on: back on Pending.
        (BusinessStatus.NEW, "us", 1, "pending", None),
    ],
)
def test_with_the_engine_on_the_existing_tiles_count_the_validated_outcome(
    status: BusinessStatus, owner: str, counted: int, bucket: str | None, outcome: str | None
) -> None:
    from translog_quote.interface.web.live_serialize import snapshot

    store = InMemoryStore()
    session = _session(_engine_on(_settings(WebCargoMode.MOCK)), store, CollectingEmailSink())
    session.poll()
    _engine_with(store, session, status, owner)
    payload = snapshot(session)
    counts = payload["counts"]
    assert set(payload["business"]) == {"statuses", "selected_decisions"}  # no new tiles
    assert counts["received"] == counted
    assert counts["received"] == counts["pending"] + counts["quoted"] + counts["closed"]
    if bucket is not None:
        assert counts[bucket] == 1
    if outcome is not None:
        assert counts["outcome"][outcome] == 1


def test_decision_history_is_read_once_and_only_for_the_open_request() -> None:
    from translog_quote.interface.web.live_serialize import snapshot

    store = InMemoryStore()
    session = _session(_engine_on(_settings(WebCargoMode.MOCK)), store, CollectingEmailSink())
    session.poll()
    request = _engine_with(store, session, BusinessStatus.QUOTED, "customer")
    reads = 0
    real = store.ci_decisions

    def counting() -> Any:
        nonlocal reads
        reads += 1
        return real()

    store.ci_decisions = counting  # type: ignore[method-assign]

    session._decisions_cache = None
    for _ in range(3):
        listed = snapshot(session)
    assert reads == 1  # cached until a decision is committed
    assert listed["business"]["selected_decisions"] == []
    opened = snapshot(session, selected=request.request_id)
    assert "decisions" not in opened["business"]["statuses"][request.request_id]
    assert reads == 1


def test_mode_off_conversation_actions_issue_no_redis_command() -> None:
    redis = WatchingRedis()
    session = _session(
        _settings(WebCargoMode.MOCK), RedisStore(redis, account_id="a"), CollectingEmailSink()
    )
    session.poll()
    request = _only(session)
    before = list(redis.commands)
    for kind in sorted(session.CONVERSATION_ACTIONS):
        with pytest.raises(LiveSequenceError, match="engine is off"):
            session.conversation_action(
                kind,
                {"request_id": request.request_id, "note": "x", "expected_version": 0},
                actor="opa@example.com",
                attribution={},
            )
    assert session.conversation_request_of({"suggestion_id": "s"}) is None
    assert redis.commands == before  # not one command, ci:* or otherwise


def _reconcile_non_quotation(session: LiveSession) -> str:
    from translog_quote.domain.conversation.reconciliation import Reconciliation

    request = _only(session)
    session.reconcile_request(
        request.request_id,
        expected_revision=session.reconciliation_revision(request.request_id) or "",
        decision=Reconciliation(
            kind="non_quotation",
            by="Ana",
            at=session._clock.now(),
            note="A newsletter.",
            evidence_ids=(next(iter(request.messages)),),
        ),
    )
    return request.request_id


def test_the_legacy_reconcile_is_mirrored_only_while_the_engine_is_on() -> None:
    redis = WatchingRedis()
    off = _session(
        _settings(WebCargoMode.MOCK), RedisStore(redis, account_id="a"), CollectingEmailSink()
    )
    off.poll()
    _reconcile_non_quotation(off)
    assert not [c for c in redis.commands if ":ci:" in c]

    store = RedisStore(WatchingRedis(), account_id="b")
    on = _session(_engine_on(_settings(WebCargoMode.MOCK)), store, CollectingEmailSink())
    on.poll()
    on._engine = _StubEngine(store)
    rid = _reconcile_non_quotation(on)
    (mirrored,) = store.ci_decisions()
    assert mirrored.category == "legacy:reconcile:non_quotation" and mirrored.by == "Ana"
    assert on._engine.rows[rid].status is BusinessStatus.EXCLUDED

"""M5-S2 through a real ``LiveSession``: shadow on changes nothing a person or a client sees.

The mailbox, model and Redis are synthetic. The router, workflow, serializer and
state machine are the real ones.
"""

from __future__ import annotations

import json
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tests.unit.shadow_support import CANARY, RecordingRedis, shadow_threads, wait_until
from tests.unit.test_gmail_thread import ENQUIRY, ENQUIRY_EXTRACTION, ScriptedExtractor, StubSource
from tests.unit.test_intent_decider import _span

from translog_quote import bootstrap
from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.adapters.extraction.observer import ScriptedConversationObserver
from translog_quote.adapters.store.intent_shadow_redis import RedisIntentShadowStore
from translog_quote.config import Settings
from translog_quote.domain.conversation.observation import ObservationKind
from translog_quote.domain.email import RawEmail
from translog_quote.interface.web import live_serialize
from translog_quote.interface.web.live_session import LiveSession
from translog_quote.pipeline.intent_decider import (
    CandidateIntentDecider,
    LegacyIntentDecider,
    ShadowIntentDecider,
)
from translog_quote.pipeline.intent_shadow_runner import ShadowRunner

NOW = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
VAGUE = f"Can you help us with a shipment next month? {CANARY}"
VAGUE_MAIL = RawEmail(
    message_id="<vague1@customer.test>",
    from_address="client@example.com",
    subject="A shipment",
    body_text=VAGUE,
    received_at=NOW,
)


class _Clock:
    def now(self) -> datetime:
        return NOW


def _settings() -> Settings:
    base = Settings(_env_file=None)  # type: ignore[call-arg]
    return base.model_copy(
        update={
            "demo": base.demo.model_copy(update={"state_dir": Path(tempfile.mkdtemp())}),
            "gmail": base.gmail.model_copy(
                update={
                    "test_address": "translog@example.com",
                    "sender_address": "translog@example.com",
                    "approver_address": "approvals@translog.example",
                    "send_enabled": True,
                }
            ),
        }
    )


def _session(
    emails: tuple[RawEmail, ...], monkeypatch: pytest.MonkeyPatch, runner: Any
) -> tuple[LiveSession, CollectingEmailSink]:
    monkeypatch.setattr(bootstrap, "build_intent_shadow_runner", lambda *a, **k: runner)
    sink = CollectingEmailSink()
    session = LiveSession(
        _settings(),
        source=StubSource(*emails),  # type: ignore[arg-type]
        sink=sink,
        extractor=ScriptedExtractor(ENQUIRY_EXTRACTION),  # type: ignore[arg-type]
    )
    return session, sink


def _runner(redis: RecordingRedis, observer: Any, *, limit: int = 5) -> ShadowRunner:
    store = RedisIntentShadowStore(
        redis, account_id="default", daily_inspections=limit, retention_days=14
    )

    def make_inner(sink: Any) -> ShadowIntentDecider:
        return ShadowIntentDecider(
            live=LegacyIntentDecider(),
            candidate=CandidateIntentDecider(observer),
            sink=sink,
            clock=lambda: NOW,
            max_model_calls_per_day=10**9,
        )

    return ShadowRunner(
        live=LegacyIntentDecider(),
        make_inner=make_inner,
        budget=store,
        records=store,
        clock=_Clock(),
        queue_size=8,
        max_age_seconds=300,
        breaker_seconds=60,
    )


def _strip_wall_clock(value: Any) -> Any:
    """Audit events are stamped by the system clock, which differs between two runs."""
    if isinstance(value, dict):
        return {k: _strip_wall_clock(v) for k, v in value.items() if k != "at"}
    if isinstance(value, list):
        return [_strip_wall_clock(v) for v in value]
    return value


def _payload(session: LiveSession) -> str:
    snapshot = live_serialize.snapshot(session, now=NOW)
    text = json.dumps(_strip_wall_clock(snapshot), sort_keys=True, default=str)
    return re.sub(r"\d{4}-\d\d-\d\dT[\d:]+\.\d+\+00:00", "WALL-CLOCK", text)


SAYS_YES = ScriptedConversationObserver(
    {"<vague1@customer.test>": (_span(ObservationKind.RFQ_REQUEST, VAGUE),)}
)


def _observer() -> ScriptedConversationObserver:
    return ScriptedConversationObserver(
        {
            "<vague1@customer.test>": (
                _span(ObservationKind.RFQ_REQUEST, VAGUE).model_copy(
                    update={"message_id": "<vague1@customer.test>"}
                ),
            )
        }
    )


@pytest.mark.parametrize("email", [VAGUE_MAIL, ENQUIRY])
def test_shadow_on_changes_nothing_the_desk_or_a_client_sees(
    email: RawEmail, monkeypatch: pytest.MonkeyPatch
) -> None:
    off, off_sink = _session((email,), monkeypatch, None)
    off.poll()
    redis = RecordingRedis()
    runner = _runner(redis, _observer())
    on, on_sink = _session((email,), monkeypatch, runner)
    on.poll()
    runner.close()
    assert [(r.state, r.subject) for r in on.requests.values()] == [
        (r.state, r.subject) for r in off.requests.values()
    ]
    assert [(m.to_address, m.subject) for m in on_sink.sent] == [
        (m.to_address, m.subject) for m in off_sink.sent
    ]
    assert len(on.audit.events) == len(off.audit.events), "shadow writes no audit event"
    assert _payload(on) == _payload(off), "the browser payload is byte-identical"
    off.close()
    on.close()


def test_an_uncertain_message_is_shadowed_after_routing_and_stored_without_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = RecordingRedis()
    runner = _runner(redis, _observer())
    session, _ = _session((VAGUE_MAIL,), monkeypatch, runner)
    session.poll()
    assert wait_until(lambda: runner.counts["processed"] == 1)
    assert redis.names == ["incr", "expire", "set", "zadd", "expire"], (
        "exact first-message command cost (M5-S3: record + per-day index)"
    )
    stored = " ".join(v for v, _ in redis.strings.values())
    assert '"candidate_kind":"admit_rfq"' in stored and CANARY not in stored
    assert CANARY not in _payload(session).replace(VAGUE, ""), "no shadow text in the payload"
    session.close()
    assert not shadow_threads()


def test_a_redis_outage_leaves_the_poll_and_the_desk_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    off, _ = _session((VAGUE_MAIL,), monkeypatch, None)
    off.poll()
    redis = RecordingRedis()
    redis.fail = True
    runner = _runner(redis, _observer())
    on, _ = _session((VAGUE_MAIL,), monkeypatch, runner)
    on.poll()
    assert wait_until(lambda: runner.counts["store_errors"] == 1)
    assert redis.names == ["incr"]
    assert _payload(on) == _payload(off)
    on.close()
    off.close()


def test_an_index_failure_leaves_intake_the_record_and_the_breaker_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M5-S3: the per-day index is written after the record and may fail on its own. The desk's
    routing, replies and payload are unchanged, the record is stored, and the runner counts it as
    processed (no store error, so no breaker silence for the next message)."""
    off, _ = _session((VAGUE_MAIL,), monkeypatch, None)
    off.poll()
    redis = RecordingRedis()
    redis.fail_names = {"zadd"}
    runner = _runner(redis, _observer())
    on, _ = _session((VAGUE_MAIL,), monkeypatch, runner)
    on.poll()
    assert wait_until(lambda: runner.counts["processed"] == 1)
    assert runner.counts["store_errors"] == 0
    assert redis.names == ["incr", "expire", "set", "zadd"]
    assert len(redis.strings) == 1, "the authoritative record was stored"
    assert _payload(on) == _payload(off)
    on.close()
    off.close()


def test_session_close_stops_the_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _runner(RecordingRedis(), _observer())
    session, _ = _session((VAGUE_MAIL,), monkeypatch, runner)
    session.poll()
    session.close()
    assert wait_until(lambda: not shadow_threads())


def test_a_paused_desk_holds_shadow_through_the_session_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _runner(RecordingRedis(), _observer())
    session, _ = _session((VAGUE_MAIL,), monkeypatch, runner)
    session.pause_automation(by="ops")
    session.poll()
    assert runner._paused is True
    assert runner.counts["queued"] == 0
    session.close()


def test_a_replaced_mailbox_session_leaves_one_thread_and_the_budget_survives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reconnect builds a new LiveSession and closes the old one; a restart is the same."""
    redis = RecordingRedis()
    first_observer = _observer()
    first = _runner(redis, first_observer, limit=1)
    old, _ = _session((VAGUE_MAIL,), monkeypatch, first)
    old.poll()
    assert wait_until(lambda: first.counts["processed"] == 1)
    second_observer = _observer()
    second = _runner(redis, second_observer, limit=1)
    new, _ = _session((VAGUE_MAIL,), monkeypatch, second)
    assert len(shadow_threads()) <= 1
    old.close()  # what MultiAccountSession does with the session it replaces
    new.poll()
    assert wait_until(lambda: second.counts["exhausted"] == 1)
    assert second_observer.calls == 0, "the restarted process cannot spend the day's budget twice"
    new.close()
    assert wait_until(lambda: not shadow_threads())

"""End-to-end: operations mode over the Redis backend survives a restart.

A shared FakeRedis stands in for Upstash; ``bootstrap.build_redis_client`` is
monkeypatched to return it, so a LiveSession built with
``durable_backend="redis"`` stores requests, threads, the watermark and audit in
that fake. Handing the same fake to a second LiveSession models a Render restart
with no persistent disk — the failure the whole change exists to fix.
"""

from __future__ import annotations

import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tests.unit.fake_redis import FailingPipeline, FakeRedis
from tests.unit.test_gmail_thread import ScriptedExtractor, StubSource
from tests.unit.test_manual_review_escalation import (
    ENQUIRY,
    MALFORMED,
    PoisonExtractor,
    enquiry_extraction,
)

from translog_quote.adapters.clock import FixedClock
from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.adapters.routing import StatedLocationResolver
from translog_quote.adapters.store import JsonFileStore
from translog_quote.adapters.store.redis import RedisStore
from translog_quote.config import Settings
from translog_quote.domain.workflow import RequestState
from translog_quote.errors import TransientFailure
from translog_quote.interface.web.audit_log import JsonFileAuditLog
from translog_quote.interface.web.live_session import LiveSequenceError, LiveSession
from translog_quote.interface.web.redis_state import RedisAuditLog, RedisDemonstrationStore


def _base_settings(*, backend: str) -> Settings:
    base = Settings(_env_file=None)  # type: ignore[call-arg]
    return base.model_copy(
        update={
            "openrouter": base.openrouter.model_copy(update={"api_key": "test-not-a-credential"}),
            "demo": base.demo.model_copy(
                update={
                    "state_dir": Path(tempfile.mkdtemp()),
                    "durable_backend": backend,
                    "startup_mode": "operations",
                    "operations_since": datetime(2026, 9, 1, 0, 0, tzinfo=UTC),
                }
            ),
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


def _session(settings: Settings, source: StubSource, sink: CollectingEmailSink, extractor: object):  # type: ignore[no-untyped-def]
    session = LiveSession(
        settings,
        source=source,  # type: ignore[arg-type]
        sink=sink,
        extractor=extractor,  # type: ignore[arg-type]
        resolver=StatedLocationResolver(),
        clock=FixedClock(datetime(2026, 9, 1, 10, 0, tzinfo=UTC)),
    )
    session.resume_operations()  # what create_session() does in operations mode
    return session


def test_redis_backend_is_selected_for_operations(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRedis()
    monkeypatch.setattr("translog_quote.bootstrap.build_redis_client", lambda _s: fake)
    session = _session(
        _base_settings(backend="redis"), StubSource(), CollectingEmailSink(), ScriptedExtractor()
    )

    assert isinstance(session._durable, RedisStore)
    assert isinstance(session.audit, RedisAuditLog)
    assert isinstance(session._demonstration, RedisDemonstrationStore)


def test_filesystem_backend_stays_the_default() -> None:
    session = _session(
        _base_settings(backend="filesystem"),
        StubSource(),
        CollectingEmailSink(),
        ScriptedExtractor(),
    )
    assert isinstance(session._durable, JsonFileStore)
    assert isinstance(session.audit, JsonFileAuditLog)


def test_operations_watermark_persists_across_restart_on_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRedis()
    monkeypatch.setattr("translog_quote.bootstrap.build_redis_client", lambda _s: fake)

    # First process: seed the watermark from operations_since (no watermark yet).
    first = _session(
        _base_settings(backend="redis"), StubSource(), CollectingEmailSink(), ScriptedExtractor()
    )
    seeded = first._demonstration.current.last_poll_watermark
    assert seeded == datetime(2026, 9, 1, 0, 0, tzinfo=UTC)

    # Restart: a fresh session over the same Redis reloads the persisted watermark
    # rather than re-seeding — it is durable, not a process-local timer.
    reborn = _session(
        _base_settings(backend="redis"), StubSource(), CollectingEmailSink(), ScriptedExtractor()
    )
    assert reborn._demonstration.current.last_poll_watermark == seeded


def test_a_malformed_email_is_committed_and_not_re_extracted_after_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Malformed email → MANUAL_REVIEW with no client email; a restart does not
    re-extract it (it is already committed in Redis)."""
    fake = FakeRedis()
    monkeypatch.setattr("translog_quote.bootstrap.build_redis_client", lambda _s: fake)
    settings = _base_settings(backend="redis")

    sink1 = CollectingEmailSink()
    first = _session(settings, StubSource(MALFORMED), sink1, PoisonExtractor(MALFORMED.body_text))
    first.poll()
    assert any(r.state is RequestState.MANUAL_REVIEW for r in first.requests.values())
    assert [m for m in sink1.sent if m.to_address == MALFORMED.from_address] == [], (
        "no automatic email on extraction failure"
    )

    # Restart: same Redis, fresh session/extractor/sink.
    sink2 = CollectingEmailSink()
    reborn_extractor = PoisonExtractor(MALFORMED.body_text)
    reborn = _session(settings, StubSource(MALFORMED), sink2, reborn_extractor)
    reborn.poll()

    assert reborn_extractor.calls.count(MALFORMED.body_text) == 0, "already processed, not re-run"
    assert sink2.sent == [], "no email after restart either"
    # The MANUAL_REVIEW request is restored from Redis.
    assert [r for r in reborn._durable.all_requests() if r.state is RequestState.MANUAL_REVIEW]


class IntermittentRedis(FakeRedis):
    fail_save = False
    fail_claim = False
    fail_finish = False
    fail_watermark = False

    def set(self, name: str, value: object, nx=False, ex=None):  # type: ignore[no-untyped-def]
        if self.fail_watermark and name.endswith(":watermark"):
            raise RuntimeError("watermark write failed")
        return super().set(name, value, nx=nx, ex=ex)

    def hsetnx(self, name: str, key: object, value: object) -> int:
        if self.fail_save and name.endswith(":clarification-drafts"):
            raise RuntimeError("draft write failed")
        return super().hsetnx(name, key, value)

    def eval(self, script: str, numkeys: int, *args: object) -> int:
        if self.fail_claim:
            raise RuntimeError("draft claim failed")
        return super().eval(script, numkeys, *args)

    def pipeline(self, transaction: bool = True):  # type: ignore[no-untyped-def]
        return FailingPipeline(self) if self.fail_finish else super().pipeline(transaction)


@pytest.fixture
def draft_redis(monkeypatch: pytest.MonkeyPatch) -> IntermittentRedis:
    redis = IntermittentRedis()
    monkeypatch.setattr("translog_quote.bootstrap.build_redis_client", lambda _s: redis)
    return redis


def _draft_session(*, sink: CollectingEmailSink | None = None) -> LiveSession:
    return _session(
        _base_settings(backend="redis"),
        StubSource(ENQUIRY),
        sink if sink is not None else CollectingEmailSink(),
        ScriptedExtractor(enquiry_extraction()),
    )


def test_draft_restores_without_gmail_after_the_watermark_has_advanced(
    draft_redis: IntermittentRedis,
) -> None:
    first = _draft_session()
    first.poll()
    request = next(iter(first.requests.values()))
    first._source.last_examined_ceiling = ENQUIRY.received_at + timedelta(days=1)
    first._advance_watermark([])
    # The saved draft no longer pins the checkpoint; the next lines prove why that is
    # safe: the draft restores from its own durable snapshot with no Gmail read.
    assert first.demonstration.last_poll_watermark == first._source.last_examined_ceiling
    assert first._durable.all_requests() == first._durable.all_threads() == ()

    # An older or externally advanced checkpoint cannot hide a durable draft.
    first._demonstration.record_watermark(first._source.last_examined_ceiling)
    sink = CollectingEmailSink()
    second = _session(_base_settings(backend="redis"), StubSource(), sink, ScriptedExtractor())
    restored = second.requests[request.request_id]
    assert restored.clarification == request.clarification
    assert restored.awaiting_clarification_approval and restored.messages == [ENQUIRY.message_id]
    assert RedisStore(draft_redis, account_id="other").all_drafts() == ()
    second.poll()
    assert not sink.sent
    second.approve_clarification(by="Operator", request_id=restored.request_id)
    assert len(sink.sent) == 1
    assert sink.sent[0].in_reply_to == ENQUIRY.message_id
    assert second._durable.all_drafts() == ()
    assert _draft_session().requests[request.request_id].state is RequestState.CLARIFICATION_SENT


def test_failed_draft_write_blocks_checkpoint_and_is_retried(
    draft_redis: IntermittentRedis,
) -> None:
    session = _draft_session()
    original = session.demonstration.last_poll_watermark
    draft_redis.fail_save = True
    with pytest.raises(RuntimeError, match="draft write failed"):
        session.poll()
    assert session.demonstration.last_poll_watermark == original
    assert session._durable.all_drafts() == ()
    draft_redis.fail_save = False
    session.poll()
    assert len(session._durable.all_drafts()) == 1
    assert session.demonstration.last_poll_watermark == ENQUIRY.received_at


def test_failed_durable_claim_prevents_dispatch(draft_redis: IntermittentRedis) -> None:
    sink = CollectingEmailSink()
    session = _draft_session(sink=sink)
    session.poll()
    draft_redis.fail_claim = True
    with pytest.raises(RuntimeError, match="claim failed"):
        session.approve_clarification(by="Operator")
    assert not sink.sent
    draft_redis.fail_claim = False
    reborn = _draft_session(sink=sink)
    reborn.approve_clarification(by="Operator")
    assert len(sink.sent) == 1


def test_accepted_send_with_failed_commit_is_never_resent(
    draft_redis: IntermittentRedis,
) -> None:
    sink = CollectingEmailSink()
    first = _draft_session(sink=sink)
    first.poll()
    draft_redis.fail_finish = True
    with pytest.raises(RuntimeError, match="EXEC failure"):
        first.approve_clarification(by="Operator")
    assert len(sink.sent) == 1

    restarted = _draft_session(sink=sink)
    restored = next(iter(restarted.requests.values()))
    assert restored.clarification_delivery_uncertain
    with pytest.raises(LiveSequenceError, match="Check Gmail Sent"):
        restarted.approve_clarification(by="Operator")
    assert len(sink.sent) == 1

    # The still-running first process knows the outcome and retries only Redis.
    draft_redis.fail_finish = False
    first.poll()
    assert len(sink.sent) == 1
    assert first._durable.all_drafts() == ()
    assert _draft_session().requests[restored.request_id].state is RequestState.CLARIFICATION_SENT


def test_overlapping_session_cannot_send_an_already_completed_draft(
    draft_redis: IntermittentRedis,
) -> None:
    sink = CollectingEmailSink()
    first = _draft_session(sink=sink)
    first.poll()
    stale = _draft_session(sink=sink)
    (original_draft,) = stale._durable.all_drafts()
    first.approve_clarification(by="Operator")
    # Another pre-restart process could finish writing its copy after the send
    # transaction cleared the draft. The committed state still fences it out.
    stale._durable.save_draft(original_draft)
    with pytest.raises(LiveSequenceError, match="already acted on"):
        stale.approve_clarification(by="Operator")
    assert len(sink.sent) == 1


def test_ambiguous_gmail_failure_keeps_the_draft_held(
    draft_redis: IntermittentRedis,
) -> None:
    class AmbiguousSink(CollectingEmailSink):
        def send(self, message):  # type: ignore[no-untyped-def]
            super().send(message)
            raise TransientFailure("Gmail response lost")

    sink = AmbiguousSink()
    first = _draft_session(sink=sink)
    first.poll()
    with pytest.raises(TransientFailure, match="response lost"):
        first.approve_clarification(by="Operator")
    restarted = _draft_session(sink=sink)
    with pytest.raises(LiveSequenceError, match="Check Gmail Sent"):
        restarted.approve_clarification(by="Operator")
    assert len(sink.sent) == 1


def test_draft_survives_failure_of_the_following_watermark_write(
    draft_redis: IntermittentRedis,
) -> None:
    first = _draft_session()
    original = first.demonstration.last_poll_watermark
    draft_redis.fail_watermark = True
    with pytest.raises(RuntimeError, match="watermark write failed"):
        first.poll()
    assert first.demonstration.last_poll_watermark == original
    assert len(first._durable.all_drafts()) == 1

    draft_redis.fail_watermark = False
    sink = CollectingEmailSink()
    second = _session(_base_settings(backend="redis"), StubSource(), sink, ScriptedExtractor())
    assert next(iter(second.requests.values())).awaiting_clarification_approval
    assert not sink.sent


def test_legacy_decision_wins_when_upgrading_again(draft_redis: IntermittentRedis) -> None:
    first = _draft_session()
    first.poll()
    (snapshot,) = first._durable.all_drafts()
    legacy_state = snapshot.request.model_copy(update={"state": RequestState.CLARIFICATION_SENT})
    legacy = RedisStore(draft_redis)
    legacy.commit_request_and_thread(legacy_state, snapshot.thread)

    second = _draft_session()
    assert second.requests[legacy_state.request_id].state is RequestState.CLARIFICATION_SENT
    assert second._durable.all_drafts() == ()

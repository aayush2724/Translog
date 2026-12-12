"""M5 beside #41: the intent shadow observes the same held messages a person
confirms, and neither changes the other. Synthetic mail, a fake Redis, a scripted
model; nothing is sent."""

from __future__ import annotations

from typing import Any

import pytest
from tests.unit.fake_redis_watch import WatchingRedis
from tests.unit.test_active_exit_paths import StubSource
from tests.unit.test_conversation_shadow import REGISTRY, _shadow_settings
from tests.unit.test_intent_confirmation import desk
from tests.unit.test_intent_shadow import ACCOUNT, DESK_SAYS_YES, PARTIAL, _mails
from tests.unit.test_reply_gate_and_extraction_isolation import ProviderExtractor

from translog_quote import bootstrap
from translog_quote.adapters.clock import FixedClock
from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.adapters.store.redis import RedisStore
from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord
from translog_quote.domain.conversation.reconstruction import MailboxConversation
from translog_quote.interface.web.live_session import LiveSession
from translog_quote.pipeline.conversation import intent_review as review
from translog_quote.pipeline.inbound import INTENT_REVIEW_PHRASE

HELD_MESSAGE = "<m2@customer.test>"  # regex cannot decide it: held, and observed


class _ThreadSource(StubSource):
    """A source that can read a conversation, so the M5 outcome engine is built
    (and with it the second ``_restore_reconciliations`` pass at start-up)."""

    def conversation_messages(
        self, thread_id: str, *, anchor: str, client: str, budget: int
    ) -> MailboxConversation:
        return MailboxConversation(messages=(), anchor_thread=thread_id)


def _session(
    mode: str, redis: WatchingRedis, monkeypatch: pytest.MonkeyPatch, *, poll: bool
) -> tuple[LiveSession, CollectingEmailSink]:
    monkeypatch.setattr(
        bootstrap, "build_conversation_observer", lambda s, meter=None: DESK_SAYS_YES
    )
    base = _shadow_settings(shadow_accounts=("g",), registry_path=REGISTRY)
    settings = (
        base
        if mode == "shadow"
        else base.model_copy(
            update={"conversation": base.conversation.model_copy(update={"mode": "off"})}
        )
    )
    sink = CollectingEmailSink()
    session = LiveSession(
        settings,
        source=_ThreadSource(*(_mails() if poll else [])),  # type: ignore[arg-type]
        sink=sink,
        extractor=ProviderExtractor({m.body_text: PARTIAL for m in _mails()}),  # type: ignore[arg-type]
        clock=FixedClock(),
        durable=RedisStore(redis, account_id="g"),
        account=ACCOUNT,
    )
    assert (session._engine is not None) is (mode == "shadow")
    if poll:
        session.poll()
    return session, sink


def _held(session: LiveSession) -> str:
    return next(rid for rid, r in session.requests.items() if HELD_MESSAGE in r.messages)


def _operational(redis: WatchingRedis) -> dict[str, dict[Any, Any]]:
    """Every key the desk works from: all but the M5 ``ci:*`` evaluation keys."""
    return {k: dict(v) for k, v in redis._hashes.items() if ":ci:" not in k}


def _confirm(session: LiveSession, rid: str) -> None:
    session.confirm_enquiry(
        rid, by="sam@example.test", expected_revision=session.reconciliation_revision(rid)
    )


def test_shadow_observes_the_held_message_and_leaves_its_hold_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    off_redis, on_redis = WatchingRedis(), WatchingRedis()
    off, _ = _session("off", off_redis, monkeypatch, poll=True)
    on, on_sink = _session("shadow", on_redis, monkeypatch, poll=True)
    held = _held(on)
    assert held == _held(off)
    for session in (off, on):
        request = session.requests[held]
        assert request.state.value == "manual_review" and request.intent_confirmation is None
        assert any(INTENT_REVIEW_PHRASE in n for n in request.manual_review_notes)
    assert desk(on) == desk(off), "Pending / Needs confirmation / Completed counts unchanged"
    assert _operational(on_redis) == _operational(off_redis), "identical desk state"
    rows = on_redis._hashes["translog:store:g:ci:intent-shadow"]
    assert [IntentShadowRecord.model_validate_json(v).message_id for v in rows.values()] == [
        HELD_MESSAGE.strip("<>")
    ]
    assert on_sink.sent == []


def test_a_confirmation_survives_a_restart_with_the_shadow_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = WatchingRedis()
    first, sink = _session("shadow", redis, monkeypatch, poll=True)
    held = _held(first)
    before = desk(first)
    shadow_rows = dict(redis._hashes["translog:store:g:ci:intent-shadow"])
    ci_before = {k: dict(v) for k, v in redis._hashes.items() if ":ci:" in k}
    _confirm(first, held)
    assert {k: dict(v) for k, v in redis._hashes.items() if ":ci:" in k} == ci_before, (
        "confirming writes no ci:* key"
    )
    after = desk(first)
    assert (after["received"], after["pending"]) == (before["received"] + 1, before["pending"] + 1)

    restarted, _ = _session("shadow", redis, monkeypatch, poll=False)
    confirmation = restarted.requests[held].intent_confirmation
    assert confirmation is not None and confirmation.by == "sam@example.test"
    assert confirmation == first.requests[held].intent_confirmation
    assert desk(restarted) == after
    assert redis._hashes["translog:store:g:ci:intent-shadow"] == shadow_rows
    assert sink.sent == []


def test_verdicts_and_baselines_never_touch_enquiry_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = WatchingRedis()
    session, sink = _session("shadow", redis, monkeypatch, poll=True)
    held = _held(session)
    _confirm(session, held)
    desk_state = _operational(redis)
    in_memory = {rid: (r.state, r.intent_confirmation) for rid, r in session.requests.items()}
    counts = desk(session)
    record = IntentShadowRecord.model_validate_json(
        next(iter(redis._hashes["translog:store:g:ci:intent-shadow"].values()))
    )
    session.intent_shadow_assess(
        {
            "message_id": record.message_id,
            "decision_id": review.decision_id(record),
            "verdict": "incorrect",
            "evidence": [record.message_id],
            "note": "synthetic",
        },
        actor="sam@example.test",
        attribution={"source": "test"},
    )
    session.intent_shadow_set_baseline(
        {"expected_current": None, "reason": "synthetic"}, actor="boss@example.test"
    )
    assert _operational(redis) == desk_state, "only ci:reviews and ci:intent-baseline changed"
    assert {k for k in redis._hashes if ":ci:" in k} == {
        "translog:store:g:ci:intent-shadow",
        "translog:store:g:ci:reviews",
        "translog:store:g:ci:intent-baseline",
    }
    assert {r: (q.state, q.intent_confirmation) for r, q in session.requests.items()} == in_memory
    assert desk(session) == counts and sink.sent == []

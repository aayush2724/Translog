"""Regression: the "delivery uncertain" mark precedes any contact with Gmail.

Production semantics (b7afa22): ``_claim_draft`` sets
``clarification_delivery_uncertain`` before the durable claim, so a failure at
any later point leaves the draft held until a person checks Gmail Sent. These
tests use synthetic Gmail failures only.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
from tests.unit.fake_redis import FakeRedis
from tests.unit.test_redis_backend import (
    IntermittentRedis,
    _draft_session,
    draft_redis,  # noqa: F401 - fixture
)

from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.adapters.store import InMemoryStore, JsonFileStore
from translog_quote.adapters.store.redis import RedisStore
from translog_quote.domain.conversation.status import BusinessStatus
from translog_quote.errors import PermanentFailure, TransientFailure
from translog_quote.interface.web.live_session import LiveSequenceError


class _FailingSink(CollectingEmailSink):
    def __init__(self, exc: Exception) -> None:
        super().__init__()
        self._exc = exc

    def send(self, message):  # type: ignore[no-untyped-def]
        raise self._exc


def test_the_mark_is_set_even_when_the_claim_call_itself_fails(
    draft_redis: IntermittentRedis,  # noqa: F811
) -> None:
    sink = CollectingEmailSink()
    session = _draft_session(sink=sink)
    session.poll()
    draft_redis.fail_claim = True  # Redis may have accepted it; the reply was lost
    with pytest.raises(RuntimeError, match="claim failed"):
        session.approve_clarification(by="Operator")
    request = next(iter(session.requests.values()))
    assert request.clarification_delivery_uncertain
    draft_redis.fail_claim = False
    with pytest.raises(LiveSequenceError, match="Check Gmail Sent"):
        session.approve_clarification(by="Operator")
    assert not sink.sent


def test_a_transient_gmail_failure_holds_the_draft_durably_and_never_resends(
    draft_redis: IntermittentRedis,  # noqa: F811
) -> None:
    sink = _FailingSink(TransientFailure("Gmail 503, outcome unknown"))
    first = _draft_session(sink=sink)
    first.poll()
    with pytest.raises(TransientFailure):
        first.approve_clarification(by="Operator")
    request = next(iter(first.requests.values()))
    assert request.clarification_delivery_uncertain
    assert first._durable.draft_claimed(request.request_id)  # durable before the send
    with pytest.raises(LiveSequenceError, match="Check Gmail Sent"):
        first.approve_clarification(by="Operator")
    restarted = _draft_session(sink=sink)
    assert next(iter(restarted.requests.values())).clarification_delivery_uncertain
    with pytest.raises(LiveSequenceError, match="Check Gmail Sent"):
        restarted.approve_clarification(by="Operator")
    assert not sink.sent


def test_a_permanent_refusal_releases_the_claim_and_allows_one_retry(
    draft_redis: IntermittentRedis,  # noqa: F811
) -> None:
    refusing = _FailingSink(PermanentFailure("Gmail refused the message"))
    session = _draft_session(sink=refusing)
    session.poll()
    with pytest.raises(PermanentFailure):
        session.approve_clarification(by="Operator")
    request = next(iter(session.requests.values()))
    assert not request.clarification_delivery_uncertain
    assert not session._durable.draft_claimed(request.request_id)


def test_a_business_closed_draft_is_refused_without_marking_or_claiming(
    draft_redis: IntermittentRedis,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sink = CollectingEmailSink()
    session = _draft_session(sink=sink)
    session.poll()
    monkeypatch.setattr(session, "_business_status", lambda _rid: BusinessStatus.CANCELLED)
    with pytest.raises(LiveSequenceError, match="closed by a recorded decision"):
        session.approve_clarification(by="Operator")
    request = next(iter(session.requests.values()))
    assert not request.clarification_delivery_uncertain
    assert not session._durable.draft_claimed(request.request_id)
    assert not sink.sent


# -- delete_ci_observations touches only the observation cache -----------------


def _stores():  # type: ignore[no-untyped-def]
    return [
        InMemoryStore(),
        JsonFileStore(Path(tempfile.mkdtemp())),
        RedisStore(FakeRedis(), account_id="acct"),
    ]


@pytest.mark.parametrize("store", _stores(), ids=["memory", "json", "redis"])
def test_delete_ci_observations_removes_only_named_observations(store) -> None:  # type: ignore[no-untyped-def]
    store.set_ci_observation("k1", "{}")
    store.set_ci_observation("k2", "{}")
    store.set_ci_messages({"m1": "{}"})
    store.set_ci_meta({"v": 1})
    before = (
        store.all_requests(),
        store.all_threads(),
        store.all_drafts(),
        store.ci_all_status(),
        store.ci_decisions(),
        store.ci_all_shadow(),
        store.ci_dump(),
        store.ci_messages(("m1",)),
        store.ci_meta(),
    )
    assert store.delete_ci_observations(("k1", "missing")) == 1
    assert store.delete_ci_observations(()) == 0
    assert set(store.ci_observation_keys()) == {"k2"}
    after = (
        store.all_requests(),
        store.all_threads(),
        store.all_drafts(),
        store.ci_all_status(),
        store.ci_decisions(),
        store.ci_all_shadow(),
        store.ci_dump(),
        store.ci_messages(("m1",)),
        store.ci_meta(),
    )
    assert after == before

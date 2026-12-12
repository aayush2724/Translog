# ruff: noqa: F811  (pytest fixtures are imported, then named as parameters)
"""M5 intent-shadow review: coverage, disagreements, failures, usage, Redis attribution.

Synthetic data only; no model and no network.
"""

from __future__ import annotations

import contextlib
import json
from datetime import UTC, datetime
from typing import Any

import pytest
from tests.unit.fake_redis import FakeRedis
from tests.unit.test_admin_all_accounts_view import _signup_cookie
from tests.unit.test_admin_routes import call, desk_cookie, offline, server  # noqa: F401
from tests.unit.test_conversation_endpoints import desk  # noqa: F401

from translog_quote.adapters.clock import FixedClock
from translog_quote.adapters.extraction.metering import MeteredTransport, UsageMeter
from translog_quote.adapters.extraction.transport import ModelTimeout, _Throttled
from translog_quote.adapters.store import InMemoryStore
from translog_quote.domain.conversation.decision import EvidenceRef
from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord
from translog_quote.errors import PermanentFailure
from translog_quote.interface.web.live_session import LiveSession
from translog_quote.interface.web.server import DemoServer
from translog_quote.pipeline.conversation import intent_review as review
from translog_quote.pipeline.conversation.shadow_review import ReviewRefusedError

NOW = datetime(2026, 12, 1, tzinfo=UTC)
SPAN = "Can you help us with a shipment next month?"


def _rec(mid: str, kind: str, rule: str, regex: str = "uncertain", **kw: Any) -> IntentShadowRecord:
    return IntentShadowRecord(
        message_id=mid, regex_intent=regex, candidate_kind=kind, candidate_rule=rule, **kw
    )


EXCLUDE_1 = _rec("m-x1", "exclude", "I2", model_outcome="not_called")
EXCLUDE_2 = _rec("m-x2", "exclude", "I10", model_outcome="ok")
ADMIT = _rec(
    "m-a1",
    "admit_rfq",
    "I8",
    model_outcome="ok",
    evidence=(EvidenceRef(message_id="m-a1", kind="rfq_request", span=SPAN),),
)
AGREE = _rec("m-g1", "admit_rfq", "I7", regex="quotation", model_outcome="ok")
DEFERRED = _rec("m-d1", "defer", "DEFER", model_outcome="unavailable", failure="timeout")
SPENT = _rec("m-s1", "", "", model_outcome="budget_exhausted")
ALL = (EXCLUDE_1, EXCLUDE_2, ADMIT, AGREE, DEFERRED, SPENT)


def _store(*records: IntentShadowRecord) -> InMemoryStore:
    store = InMemoryStore()
    for r in records:
        store.set_ci_intent_shadow(r.message_id, r.model_dump_json())
    return store


def _assess(store: Any, rec: IntentShadowRecord, reviewer: str = "opa@x", **kw: Any) -> Any:
    args: dict[str, Any] = {
        "message_id": rec.message_id,
        "decision": review.decision_id(rec),
        "reviewer": reviewer,
        "verdict": "correct",
        "evidence_ids": (rec.message_id,),
        "note": "ok",
        "attribution": {"actor": reviewer},
        "now": NOW,
    }
    return review.assess(store, **{**args, **kw})


# ------------------------------------------------------------- coverage metric


def test_only_a_definite_reading_that_drops_or_disagrees_needs_review() -> None:
    needs = {r.message_id for r in ALL if review.needs_review(r)}
    assert needs == {"m-x1", "m-x2", "m-a1"}, "agreement, deferral and a spent budget need none"
    assert {r.message_id for r in ALL if review.is_terminal_target(r)} == {"m-x1", "m-x2"}
    assert not review.is_prediction(DEFERRED) and not review.is_prediction(SPENT)


def test_coverage_is_explicit_and_claims_nothing_from_an_empty_set() -> None:
    empty = review.coverage([AGREE, DEFERRED], {})
    assert empty.terminal_coverage is None and not empty.meets_full_terminal_coverage

    store = _store(*ALL)
    none = review.coverage(ALL, {})
    assert (none.terminal_targets, none.terminal_reviewed, none.terminal_coverage) == (2, 0, 0.0)
    _assess(store, EXCLUDE_1)
    half = review.coverage(ALL, review.parse_reviews(store.ci_reviews()))
    assert (half.terminal_reviewed, half.terminal_coverage) == (1, 0.5)
    assert not half.meets_full_terminal_coverage
    _assess(store, EXCLUDE_2, verdict="incorrect")
    full = review.coverage(ALL, review.parse_reviews(store.ci_reviews()))
    assert full.terminal_coverage == 1.0 and full.meets_full_terminal_coverage


def test_disagreements_are_tracked_by_verdict() -> None:
    store = _store(*ALL)
    _assess(store, ADMIT, "ana@x", verdict="correct")
    _assess(store, ADMIT, "raj@x", verdict="incorrect")
    got = review.coverage(ALL, review.parse_reviews(store.ci_reviews()))
    assert (got.disagreements, got.disagreements_reviewed) == (3, 1)  # m-x1, m-x2, m-a1 differ
    assert got.verdicts == {"correct": 1, "incorrect": 1, "uncertain": 0}


def test_a_later_review_by_the_same_person_replaces_theirs() -> None:
    store = _store(ADMIT)
    _assess(store, ADMIT, verdict="incorrect")
    _assess(store, ADMIT, verdict="correct")
    [only] = review.reviews_of(ADMIT, review.parse_reviews(store.ci_reviews()))
    assert only.verdict == "correct"


# ------------------------------------------------------------ review is narrow


def test_a_review_writes_only_ci_reviews() -> None:
    store = _store(*ALL)
    before = (store.ci_dump(), store.all_threads(), dict(store.ci_intent_shadow()))
    review_row = _assess(store, EXCLUDE_1)
    after = store.ci_dump()
    assert set(store.ci_reviews()) == {review_row.field}
    assert {k: v for k, v in after.items() if k != "reviews"} == {
        k: v for k, v in before[0].items() if k != "reviews"
    }
    assert store.all_threads() == before[1] and store.ci_intent_shadow() == before[2]


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"decision": "intent:m-x1|I2|other"}, 409),
        ({"verdict": "maybe"}, 400),
        ({"evidence_ids": ()}, 400),
        ({"evidence_ids": ("m-elsewhere",)}, 400),
        ({"note": "x" * 501}, 400),
    ],
)
def test_a_stale_or_malformed_review_is_refused(change: dict[str, Any], status: int) -> None:
    store = _store(EXCLUDE_1)
    with pytest.raises(ReviewRefusedError) as refused:
        _assess(store, EXCLUDE_1, **change)
    assert refused.value.status == status and store.ci_reviews() == {}


def test_a_reading_that_decided_nothing_is_not_reviewable() -> None:
    store = _store(*ALL)
    for rec in (DEFERRED, SPENT, AGREE):
        with pytest.raises(ReviewRefusedError) as refused:
            _assess(store, rec)
        assert refused.value.status == 409
    with pytest.raises(ReviewRefusedError):
        review.assess(
            store, message_id="nope", decision="x", reviewer="r", verdict="correct",
            evidence_ids=("nope",), note="", attribution={}, now=NOW,
        )  # fmt: skip


# -------------------------------------------------- failed-model visibility


def test_the_view_separates_predictions_from_unavailable_and_deferred() -> None:
    class Session(LiveSession):
        def __init__(self) -> None:  # the view needs only the store and the mode
            self._durable = _store(*ALL)
            self.account = None
            self._clock = FixedClock()

        @property
        def _conversation_mode(self) -> str:
            return "shadow"

    view = Session().intent_shadow_view()
    rows = {r["message_id"]: r for r in view["readings"]}
    assert rows["m-d1"]["prediction"] is False and rows["m-d1"]["failure"] == "timeout"
    assert rows["m-s1"]["model_outcome"] == "budget_exhausted"
    assert rows["m-x1"]["prediction"] and rows["m-x1"]["terminal_target"]
    cov = view["coverage"]
    assert (cov["readings"], cov["predictions"], cov["unanswered"]) == (6, 4, 2)
    assert cov["terminal_coverage"] == 0.0 and cov["meets_full_terminal_coverage"] is False
    text = json.dumps(view)
    assert "traceback" not in text.lower() and "Error" not in text


# ----------------------------------------------------------- usage accounting


class _Transport:
    def __init__(self, outcome: dict[str, Any] | Exception) -> None:
        self.outcome = outcome

    def post_chat_completion(self, payload: dict[str, Any]) -> dict[str, Any]:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


#: The shape OpenRouter returns, including fields the meter must ignore.
OPENROUTER = {
    "id": "gen-1",
    "model": "qwen/qwen3.7-flash",
    "provider": "Example",
    "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "SECRET"}}],
    "usage": {
        "prompt_tokens": 812,
        "completion_tokens": 96,
        "total_tokens": 908,
        "cost": 0.00031,
        "prompt_tokens_details": {"cached_tokens": 0},
    },
}


def test_usage_is_counted_from_a_realistic_openrouter_response() -> None:
    meter = UsageMeter()
    clock = iter([0.0, 1.25, 2.0, 2.4, 3.0, 3.3, 4.0, 4.1])
    for outcome in (
        OPENROUTER,
        ModelTimeout("timed out"),
        _Throttled("429", retry_after=2.0),
        PermanentFailure("401"),
    ):
        wrapped = MeteredTransport(_Transport(outcome), meter, clock=lambda: next(clock))
        with contextlib.suppress(Exception):  # the failure is what is being counted
            wrapped.post_chat_completion({"messages": [{"content": "customer words"}]})
    snap = meter.snapshot()
    assert (snap.calls, snap.failures, snap.timeouts, snap.throttled) == (4, 3, 1, 1)
    assert (snap.prompt_tokens, snap.completion_tokens) == (812, 96)
    assert snap.latency_ms == 1250 + 400 + 300 + 100
    assert "SECRET" not in repr(snap) and "customer words" not in repr(snap)


def test_a_record_labels_a_timeout_without_the_providers_words() -> None:
    from tests.unit.test_intent_shadow import _email, _read, _shadow  # noqa: PLC0415

    meter = UsageMeter()

    class Slow:
        model_id = "slow"

        def observe_conversation(self, view: Any) -> Any:
            MeteredTransport(
                _Transport(ModelTimeout("provider said: SECRET")),
                meter,
                clock=iter([0, 30]).__next__,
            ).post_chat_completion({})

    shadow, records = _shadow(Slow(), meter=meter)
    _read(shadow, _email(SPAN))
    [rec] = records
    assert (rec.failure, rec.model_outcome, rec.candidate_kind) == (
        "timeout",
        "unavailable",
        "defer",
    )
    assert "SECRET" not in rec.model_dump_json()


# ------------------------------------------------ Redis command attribution


def test_every_shadow_redis_command_is_attributable() -> None:
    from tests.unit.test_intent_shadow import _desk  # noqa: PLC0415

    mp = pytest.MonkeyPatch()
    try:
        _, _, off = _desk("off", mp)
        _, _, on = _desk("shadow", mp)
    finally:
        mp.undo()
    extra = {
        k: on.commands.count(k) - off.commands.count(k)
        for k in set(on.commands) | set(off.commands)
    }
    assert {k: v for k, v in extra.items() if v} == {"hgetall": 1, "hset": 1}
    # hset: the one ci:intent-shadow row. hgetall: ci:status, read once in __init__ by
    # _restore_reconciliations after the engine is built (the existing M5 start-up read).
    assert isinstance(on, FakeRedis)


# --------------------------------------------------------- over HTTP

VIEW, ASSESS = "/api/live/shadow/intent-view", "/api/live/shadow/assess-intent"


@pytest.fixture
def armed(desk: DemoServer, monkeypatch: pytest.MonkeyPatch) -> DemoServer:
    monkeypatch.setattr(
        LiveSession,
        "_conversation_mode",
        property(lambda s: "shadow" if s.account.account_id == "account-a" else "off"),  # type: ignore[arg-type]
    )
    for account in ("account-a", "account-b"):
        for r in ALL:
            desk.live.sessions[account]._durable.set_ci_intent_shadow(
                r.message_id, r.model_dump_json()
            )
    return desk


def _body(rec: IntentShadowRecord = EXCLUDE_1, **extra: Any) -> dict[str, Any]:
    return {
        "account": "account-a",
        "message_id": rec.message_id,
        "decision_id": review.decision_id(rec),
        "verdict": "correct",
        "evidence": [rec.message_id],
        **extra,
    }


def test_http_shared_login_and_other_mailboxes_are_refused(armed: DemoServer) -> None:
    assert call(armed, "POST", VIEW, {"account": "account-a"}, cookie=desk_cookie(armed))[0] == 401
    opa = _signup_cookie(armed, "opa@example.com")  # account-a
    boss = _signup_cookie(armed, "boss@example.com")  # admin of account-b
    assert call(armed, "POST", VIEW, {"account": "account-b"}, cookie=opa)[0] == 403
    assert call(armed, "POST", ASSESS, _body(), cookie=boss)[0] == 403
    assert call(armed, "POST", ASSESS, _body(reason="Covering."), cookie=boss)[0] == 200


def test_http_a_mailbox_not_in_shadow_answers_409_and_writes_nothing(armed: DemoServer) -> None:
    opa = _signup_cookie(armed, "opa@example.com")
    boss = _signup_cookie(armed, "boss@example.com")
    status, _, _ = call(armed, "POST", ASSESS, _body(account="account-b", reason="x"), cookie=boss)
    assert status == 409
    assert armed.live.sessions["account-b"]._durable.ci_reviews() == {}
    assert call(armed, "POST", VIEW, {"account": "account-a"}, cookie=opa)[0] == 200


def test_http_review_updates_coverage_and_is_attributed(armed: DemoServer) -> None:
    opa = _signup_cookie(armed, "opa@example.com")
    first = call(armed, "POST", VIEW, {"account": "account-a"}, cookie=opa)[1]
    assert first["coverage"]["terminal_reviewed"] == 0
    status, payload, _ = call(armed, "POST", ASSESS, _body(EXCLUDE_1), cookie=opa)
    assert status == 200 and payload["coverage"]["terminal_reviewed"] == 1
    status, payload, _ = call(armed, "POST", ASSESS, _body(EXCLUDE_2), cookie=opa)
    assert payload["coverage"]["meets_full_terminal_coverage"] is True
    [stored, *_] = armed.live.sessions["account-a"]._durable.ci_reviews().values()
    assert json.loads(stored)["attribution"]["actor"] == "opa@example.com"

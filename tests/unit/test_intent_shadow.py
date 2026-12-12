"""M5 intent shadow: the candidate engine watches beside regex and changes nothing.

Synthetic data and scripted observers only; nothing here measures a model.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tests.unit.fake_redis import FakeRedis
from tests.unit.test_active_exit_paths import StubSource
from tests.unit.test_conversation_shadow import REGISTRY, _shadow_settings
from tests.unit.test_intent_decider import (
    _corpus,
    _email,
    _Failing,
    _span,
)
from tests.unit.test_reply_gate_and_extraction_isolation import ProviderExtractor

from translog_quote import bootstrap
from translog_quote.adapters.clock import FixedClock
from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.adapters.extraction.metering import MeteredTransport, UsageMeter
from translog_quote.adapters.extraction.observer import ScriptedConversationObserver
from translog_quote.adapters.store.redis import RedisStore
from translog_quote.config import GmailAccount
from translog_quote.domain.conversation.intent import MailIntent
from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord
from translog_quote.domain.conversation.observation import Observation, ObservationKind
from translog_quote.domain.email import NO_FACTS, RawEmail
from translog_quote.domain.extraction import ExtractedValue, ExtractionResult
from translog_quote.errors import ContractViolation, TransientFailure
from translog_quote.interface.web.live_session import LiveSession
from translog_quote.pipeline.intent_decider import (
    CandidateIntentDecider,
    LegacyIntentDecider,
    ShadowIntentDecider,
)

PARTIAL = ExtractionResult(
    origin=ExtractedValue[str].stated("Chennai (MAA)"),
    destination=ExtractedValue[str].stated("Singapore (SIN)"),
    weight_kg=ExtractedValue[float].stated(500.0),
)
VAGUE = "Can you help us with a shipment next month?"
M1 = "<m1@customer.test>"


def _shadow(
    observer: Any,
    *,
    scope: str = "uncertain",
    budget: int = 100,
    sink: Any = None,
    meter: Any = None,
) -> tuple[ShadowIntentDecider, list[IntentShadowRecord]]:
    records: list[IntentShadowRecord] = []
    decider = ShadowIntentDecider(
        live=LegacyIntentDecider(),
        candidate=CandidateIntentDecider(observer),
        sink=sink or records.append,
        clock=lambda: datetime(2026, 12, 1, tzinfo=UTC),
        meter=meter,
        max_model_calls_per_day=budget,
        scope=scope,  # type: ignore[arg-type]
    )
    return decider, records


def _read(decider: Any, email: RawEmail) -> Any:
    return decider.read(email, subject=email.subject, linked=None, correlated=False, facts=NO_FACTS)


class _Counting:
    model_id = "counting"

    def __init__(self, inner: Any) -> None:
        self.inner, self.calls = inner, 0

    def observe_conversation(self, view: Any) -> Any:
        self.calls += 1
        return self.inner.observe_conversation(view)


DESK_SAYS_YES = ScriptedConversationObserver(
    {
        "<m2@customer.test>": (
            Observation(
                kind=ObservationKind.RFQ_REQUEST,
                message_id="<m2@customer.test>",
                span="500 kg Chennai to Singapore",
            ),
        )
    }
)
RFQ_SAYS_YES = ScriptedConversationObserver(
    {M1: (_span(ObservationKind.RFQ_REQUEST, "Can you help us with a shipment next month?"),)}
)


# ------------------------------------------------ regex stays authoritative


def test_the_live_reading_is_regex_on_every_fixture_whatever_the_candidate_says() -> None:
    legacy = LegacyIntentDecider()
    for observer in (RFQ_SAYS_YES, _Failing(TransientFailure("down")), _Failing(RuntimeError("x"))):
        shadow, _ = _shadow(observer, scope="all")
        for subject, body in _corpus():
            email = _email(body, subject=subject)
            assert _read(shadow, email) == _read(legacy, email)


def test_a_disagreement_is_recorded_and_the_reading_is_not_changed() -> None:
    shadow, records = _shadow(RFQ_SAYS_YES)
    reading = _read(shadow, _email(VAGUE))
    assert reading.intent is MailIntent.UNCERTAIN, "regex still holds it for a person"
    [rec] = records
    assert (rec.regex_intent, rec.candidate_kind, rec.model_outcome) == (
        "uncertain",
        "admit_rfq",
        "ok",
    )
    assert rec.disagrees and rec.evidence and rec.evidence[0].kind == "rfq_request"


def test_only_what_regex_could_not_decide_reaches_the_model() -> None:
    observer = _Counting(RFQ_SAYS_YES)
    shadow, records = _shadow(observer)
    _read(shadow, _email("Please quote 500 kg BOM to FRA."))  # regex: quotation
    _read(shadow, _email("Booking confirmed, please arrange pickup tomorrow."))  # operational
    assert (observer.calls, records) == (0, [])
    _read(shadow, _email(VAGUE))
    assert observer.calls == 1 and len(records) == 1


# --------------------------------------------------------- failure safety


@pytest.mark.parametrize(
    ("failure", "outcome"),
    [
        (TransientFailure("down"), "unavailable"),
        (ContractViolation("bad json"), "contract_violation"),
        (RuntimeError("boom"), "error"),
    ],
)
def test_a_model_failure_leaves_routing_alone(failure: Exception, outcome: str) -> None:
    shadow, records = _shadow(_Failing(failure))
    reading = _read(shadow, _email(VAGUE))
    assert reading == _read(LegacyIntentDecider(), _email(VAGUE))
    assert records[0].model_outcome in {outcome, "error", "unavailable", "contract_violation"}


def test_a_failing_record_sink_cannot_stop_a_message() -> None:
    def broken(_: IntentShadowRecord) -> None:
        raise OSError("redis down")

    shadow, _ = _shadow(RFQ_SAYS_YES, sink=broken)
    assert _read(shadow, _email(VAGUE)) == _read(LegacyIntentDecider(), _email(VAGUE))


def test_the_daily_model_budget_is_respected_without_stopping_routing() -> None:
    observer = _Counting(RFQ_SAYS_YES)
    shadow, records = _shadow(observer, budget=1)
    for _ in range(3):
        assert _read(shadow, _email(VAGUE)).intent is MailIntent.UNCERTAIN
    assert observer.calls == 1
    assert [r.model_outcome for r in records] == ["ok", "budget_exhausted", "budget_exhausted"]


# ------------------------------------------------------ telemetry, no content


class _Transport:
    def __init__(self, body: dict[str, Any] | Exception) -> None:
        self.body = body

    def post_chat_completion(self, payload: dict[str, Any]) -> dict[str, Any]:
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


def test_the_meter_counts_tokens_and_latency_and_holds_no_text() -> None:
    ticks = iter([0.0, 0.25, 1.0, 1.5])
    meter = UsageMeter()
    ok = MeteredTransport(
        _Transport(
            {"usage": {"prompt_tokens": 120, "completion_tokens": 30}, "choices": ["SECRET"]}
        ),
        meter,
        clock=lambda: next(ticks),
    )
    ok.post_chat_completion({"messages": [{"content": "SECRET customer text"}]})
    bad = MeteredTransport(_Transport(TransientFailure("down")), meter, clock=lambda: next(ticks))
    with pytest.raises(TransientFailure):
        bad.post_chat_completion({})
    snap = meter.snapshot()
    assert (snap.calls, snap.failures, snap.prompt_tokens, snap.completion_tokens) == (
        2,
        1,
        120,
        30,
    )
    assert snap.latency_ms == 250 + 500
    assert "SECRET" not in repr(snap) and "SECRET" not in repr(vars(meter))


def test_a_malformed_usage_block_counts_as_zero() -> None:
    meter = UsageMeter()
    MeteredTransport(
        _Transport({"usage": {"prompt_tokens": "many", "completion_tokens": -4}}), meter
    ).post_chat_completion({})
    assert (meter.snapshot().prompt_tokens, meter.snapshot().completion_tokens) == (0, 0)


def test_a_record_carries_usage_numbers_for_its_own_call() -> None:
    meter = UsageMeter()

    class Metered:
        model_id = "m"

        def observe_conversation(self, view: Any) -> Any:
            meter.record(prompt=200, completion=40, latency_ms=900, failed=False)
            return RFQ_SAYS_YES.observe_conversation(view)

    shadow, records = _shadow(Metered(), meter=meter)
    _read(shadow, _email(VAGUE))
    assert (records[0].model_calls, records[0].prompt_tokens, records[0].completion_tokens) == (
        1,
        200,
        40,
    )
    assert records[0].latency_ms == 900


# ----------------------------------------- the live desk: state, sends, Redis

ACCOUNT = GmailAccount(
    account_id="g", address="g@translog.invalid", read_token_path=Path("/dev/null"),
    send_token_path=Path("/dev/null"), credential_source="hosted",
)  # fmt: skip
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def _mails() -> list[RawEmail]:
    def mail(n: int, subject: str, body: str) -> RawEmail:
        return RawEmail(
            message_id=f"<m{n}@customer.test>", from_address="buyer@customer.test",
            subject=subject, body_text=body, received_at=NOW,
        )  # fmt: skip

    return [
        mail(1, "Rate request", "Please quote 500 kg ex Chennai to Singapore."),
        mail(2, "Shipment", "500 kg Chennai to Singapore, 10 pieces."),
        mail(3, "Pickup", "Booking confirmed, please arrange pickup tomorrow."),
    ]


class _CountingRedis(FakeRedis):
    def __init__(self) -> None:
        super().__init__()
        self.commands: list[str] = []

    def __getattribute__(self, name: str) -> Any:
        attr = super().__getattribute__(name)
        if callable(attr) and not name.startswith("_") and name != "commands":

            def counted(*a: Any, **k: Any) -> Any:
                self.commands.append(name)
                return attr(*a, **k)

            return counted
        return attr


def _desk(mode: str, monkeypatch: pytest.MonkeyPatch) -> tuple[LiveSession, Any, _CountingRedis]:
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
    redis = _CountingRedis()
    sink = CollectingEmailSink()
    session = LiveSession(
        settings,
        source=StubSource(*_mails()),  # type: ignore[arg-type]
        sink=sink,
        extractor=ProviderExtractor({m.body_text: PARTIAL for m in _mails()}),  # type: ignore[arg-type]
        clock=FixedClock(),
        durable=RedisStore(redis, account_id="g"),
        account=ACCOUNT,
    )
    session.poll()
    return session, sink, redis


def _state(session: Any) -> dict[str, str]:
    return {
        rid: r.request.state.value if hasattr(r, "request") else str(r)
        for rid, r in session.requests.items()
    }


def test_shadow_changes_no_request_sends_nothing_and_writes_only_its_own_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    off, off_sink, off_redis = _desk("off", monkeypatch)
    on, on_sink, on_redis = _desk("shadow", monkeypatch)
    assert on._conversation_mode == "shadow" and off._conversation_mode == "off"
    assert _state(on) == _state(off), "same requests in the same states"
    assert [m.to_address for m in on_sink.sent] == [m.to_address for m in off_sink.sent] == []
    keys = lambda r: set(r._hashes)  # noqa: E731
    extra = keys(on_redis) - keys(off_redis)
    assert extra == {"translog:store:g:ci:intent-shadow"}, extra
    rows = on_redis._hashes["translog:store:g:ci:intent-shadow"]
    assert len(rows) == 1, "one row: only the message regex could not decide"
    record = IntentShadowRecord.model_validate_json(next(iter(rows.values())))
    assert record.disagrees and record.model_outcome == "ok"
    assert not any(on.shadow_usage().values())  # a scripted observer bypasses the transport


def test_redis_overhead_is_one_hset_per_undecided_message_and_zero_when_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, off_redis = _desk("off", monkeypatch)
    _, _, on_redis = _desk("shadow", monkeypatch)
    assert not any("intent" in c for c in off_redis.commands)
    assert on_redis.commands.count("hset") - off_redis.commands.count("hset") == 1
    # Measured on this three-message poll with #41 merged: 11 commands off, 13 in
    # shadow (#41 added one HGETALL of intent-confirmations to both). Shadow's two
    # are this slice's HSET and the HGETALL of ci:status in LiveSession.__init__
    # (_restore_reconciliations, run again once the M5 engine is built).
    assert (len(off_redis.commands), len(on_redis.commands)) == (11, 13)


def test_shadow_runs_are_repeatable(monkeypatch: pytest.MonkeyPatch) -> None:
    def rows() -> list[dict[str, Any]]:
        _, _, redis = _desk("shadow", monkeypatch)
        return [json.loads(v) for v in redis._hashes["translog:store:g:ci:intent-shadow"].values()]

    first, second = rows(), rows()
    assert first == second

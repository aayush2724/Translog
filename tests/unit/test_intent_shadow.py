"""M5 intent shadow: the candidate engine watches beside regex and changes nothing.

Synthetic data and scripted observers only; nothing here measures a model.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tests.unit.test_intent_decider import (
    _corpus,
    _email,
    _Failing,
    _span,
)

from translog_quote.adapters.extraction.observer import ScriptedConversationObserver
from translog_quote.config import Settings
from translog_quote.domain.conversation.intent import MailIntent
from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord
from translog_quote.domain.conversation.observation import Observation, ObservationKind
from translog_quote.domain.email import NO_FACTS, RawEmail
from translog_quote.errors import ContractViolation, TransientFailure
from translog_quote.pipeline.intent_decider import (
    CandidateIntentDecider,
    LegacyIntentDecider,
    ShadowIntentDecider,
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
    assert [r.model_outcome for r in records] == [outcome]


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


# ------------------------------------------------ S1 isolation: nothing live uses it


def test_conversation_mode_is_still_only_off() -> None:
    assert Settings(_env_file=None).conversation.mode == "off"  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        Settings(_env_file=None, conversation={"mode": "shadow"})  # type: ignore[call-arg]


def test_only_the_offline_evaluation_constructs_the_shadow_decider() -> None:
    src = Path(__file__).resolve().parents[2] / "src" / "translog_quote"
    users = {
        str(p.relative_to(src))
        for p in src.rglob("*.py")
        if "ShadowIntentDecider" in p.read_text(encoding="utf-8")
        or "build_intent_shadow_decider" in p.read_text(encoding="utf-8")
    }
    assert users == {
        "bootstrap.py",
        "pipeline/intent_decider.py",
        "evaluation/conversation/intent_shadow.py",
    }


def test_the_shadow_has_no_store_network_or_send_dependency() -> None:
    text = (
        Path(__file__).resolve().parents[2] / "src/translog_quote/pipeline/intent_decider.py"
    ).read_text(encoding="utf-8")
    for forbidden in ("redis", "httpx", "ports.store", "EmailSink", "os.environ"):
        assert forbidden not in text


# ------------------------------------------------ review polish


def test_a_shadow_failure_is_logged_by_class_name_only(caplog: pytest.LogCaptureFixture) -> None:
    def broken(_: IntentShadowRecord) -> None:
        raise OSError("SECRET customer text and token")

    shadow, _ = _shadow(RFQ_SAYS_YES, sink=broken)
    with caplog.at_level("WARNING", logger="translog.pipeline.intent_decider"):
        _read(shadow, _email(VAGUE))
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "OSError" in text and "SECRET" not in text
    assert all(r.exc_info is None for r in caplog.records)


def test_the_equivalence_check_compares_the_whole_replay() -> None:
    from translog_quote.evaluation.conversation.intent_shadow import COMPARED_FIELDS, same_run
    from translog_quote.evaluation.conversation.replay import CaseRun

    base = CaseRun(case_id="c")
    assert set(COMPARED_FIELDS) == {
        "inbound",
        "requests",
        "outcomes",
        "transport_calls",
        "extraction_calls",
    }
    assert same_run(base, dataclasses.replace(base))
    for change in (
        {"transport_calls": 1},
        {"extraction_calls": 1},
        {"requests": {"R": object()}},
        {"inbound": {"m": object()}},
        {"outcomes": {}},
    ):
        assert not same_run(base, dataclasses.replace(base, **change)), change

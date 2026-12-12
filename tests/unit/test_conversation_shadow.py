"""M5 shadow mode (plan M5): the analyzer records, nothing is applied or shown.

Synthetic data only. Reuses the engine and desk harnesses.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from tests.unit.test_conversation_engine import (
    ACCEPT,
    QUOTE_T2,
    RFQ,
    Observation,
    ObservationKind,
    Observer,
    Source,
    _analyzer,
    _store,
)
from tests.unit.test_conversation_live import _engine_on, _session, _StubEngine
from tests.unit.test_live_browser_bridge import _settings

from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.adapters.store import InMemoryStore
from translog_quote.config import Settings, WebCargoMode
from translog_quote.config.settings import ConversationSettings
from translog_quote.domain.conversation.observation import normalise_message_id
from translog_quote.domain.workflow import RequestState
from translog_quote.pipeline.audit import AuditEvent, AuditEventType
from translog_quote.pipeline.conversation.invariants import shadow_state_changes

REGISTRY = Path(__file__).resolve().parents[2] / "deploy/conversation-registry.example.json"
ACCEPTED = Observation(
    kind=ObservationKind.QUOTE_ACCEPTED,
    message_id=ACCEPT.message_id,
    span="We accept your offer",
)


def _shadow_run() -> tuple[InMemoryStore, Any]:
    store = _store()
    source = Source(RFQ, QUOTE_T2, ACCEPT)
    analysis, outcome = _analyzer(
        store, source, observer=Observer(ACCEPTED), max_model_calls=5
    ).run("r1", thread_id="t1")
    assert outcome.result == "shadow_recorded"
    return store, analysis


# --- shadow records and applies nothing --------------------------------------


def test_shadow_writes_only_the_shadow_ledger_and_changes_no_request() -> None:
    store = _store()
    before_request = store.get_request("r1")
    before_threads = store.all_threads()
    store, _ = _shadow_run()
    assert store.get_request("r1") == before_request
    assert store.all_threads() == before_threads
    assert store.ci_all_status() == {}, "shadow never writes ci:status"
    assert set(store.ci_all_shadow()) == {"r1"}
    assert {d.level for d in store.ci_decisions()} == {"shadow"}
    assert store.ci_messages((RFQ.message_id, QUOTE_T2.message_id)) == {}, "no ci:messages"


def test_a_shadow_decision_traces_to_validated_evidence_in_the_conversation() -> None:
    store, analysis = _shadow_run()
    record = store.ci_shadow("r1")
    assert record.evidence, "a recommendation without evidence is not traceable"
    by_id = {normalise_message_id(m.message_id): m for m in analysis.conversation.messages}
    for ref in record.evidence:
        assert ref.message_id in by_id
        assert ref.span and ref.span in by_id[ref.message_id].current_text


# --- the audit invariant -----------------------------------------------------


def _event(kind: AuditEventType, **detail: Any) -> AuditEvent:
    from datetime import UTC, datetime

    return AuditEvent(
        request_id="r1", event=kind, at=datetime(2026, 12, 12, tzinfo=UTC), detail=detail
    )


def test_the_invariant_is_clean_after_a_shadow_run_and_catches_an_applied_shadow_decision() -> None:
    store, _ = _shadow_run()
    decisions = store.ci_decisions()
    shadow_id = decisions[0].decision_id
    unrelated = _event(AuditEventType.STATE_CHANGED, note="legacy transition")
    assert shadow_state_changes([unrelated], decisions) == []
    applied = _event(AuditEventType.STATE_CHANGED, decision_id=shadow_id, level="auto")
    flagged = _event(AuditEventType.MANUAL_REVIEW_RESOLVED, decision_id=shadow_id)
    leaked = _event(AuditEventType.STATE_CHANGED, level="shadow")
    other = _event(AuditEventType.STATE_CHANGED, decision_id="not-a-shadow-decision", level="auto")
    assert shadow_state_changes([unrelated, applied, flagged, leaked, other], decisions) == [
        applied,
        flagged,
        leaked,
    ]


# --- configuration fails closed ----------------------------------------------


def test_only_off_and_shadow_can_be_configured() -> None:
    assert Settings(_env_file=None, conversation={"mode": "shadow"}).conversation.mode == "shadow"  # type: ignore[call-arg]
    for mode in ("suggest", "auto"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, conversation={"mode": mode})  # type: ignore[call-arg]


def test_shadow_needs_an_allowed_account_and_a_registry() -> None:
    assert ConversationSettings(mode="shadow").shadow_missing() == (
        "shadow_accounts",
        "registry_path",
    )
    ready = ConversationSettings(mode="shadow", shadow_accounts=("g",), registry_path=REGISTRY)
    assert ready.shadow_missing() == ()


def _shadow_settings(**kw: Any) -> Settings:
    return _settings(WebCargoMode.MOCK).model_copy(
        update={"conversation": ConversationSettings(mode="shadow", **kw)}
    )


def test_a_mailbox_with_missing_prerequisites_stays_off_and_says_so(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.ERROR):
        session = _session(_shadow_settings(), InMemoryStore(), CollectingEmailSink())
    assert session._conversation_mode == "off" and session._engine is None
    assert "missing shadow_accounts, registry_path" in caplog.text


def test_shadow_applies_only_to_an_allowed_slot() -> None:
    settings = _shadow_settings(shadow_accounts=("g",), registry_path=REGISTRY)
    session = _session(settings, InMemoryStore(), CollectingEmailSink())
    session.account = SimpleNamespace(account_id="f", state_id="f")  # type: ignore[assignment]
    assert session._conversation_mode == "off"
    session.account = SimpleNamespace(account_id="g", state_id="g")  # type: ignore[assignment]
    assert session._conversation_mode == "shadow"


# --- the desk shows nothing and applies nothing ------------------------------


def test_in_shadow_the_desk_surface_and_actions_stay_off() -> None:
    store = InMemoryStore()
    session = _session(
        _engine_on(_settings(WebCargoMode.MOCK), mode="shadow"), store, CollectingEmailSink()
    )
    session.poll()
    session._engine = _StubEngine(store)
    assert session._engine_surfaces is False
    assert session.conversation_enabled is False, "confirm, reject, override stay 409"
    assert session.conversation_rows() is None
    assert session.conversation_decisions() == ()
    assert session._business_status("anything") is None


def test_the_same_engine_surfaces_when_not_in_shadow() -> None:
    session = _session(
        _engine_on(_settings(WebCargoMode.MOCK), mode="suggest"),
        InMemoryStore(),
        CollectingEmailSink(),
    )
    session._engine = _StubEngine(InMemoryStore())
    assert session.conversation_enabled is True


def test_the_shadow_poll_never_enqueues_sends_or_moves_a_request() -> None:
    sink = CollectingEmailSink()
    store = InMemoryStore()
    session = _session(_engine_on(_settings(WebCargoMode.MOCK), mode="shadow"), store, sink)
    session.poll()
    request = next(iter(session.requests.values()))
    state = request.state
    sent_before = len(sink.sent)
    session._source.enquiry_thread = lambda _mid: "t1"  # type: ignore[attr-defined]
    session._engine = _StubEngine(store)  # records nothing, settles nothing
    session._analyse_conversations()
    assert request.state is state
    assert len(sink.sent) == sent_before
    assert request.state is not RequestState.RESOLVED

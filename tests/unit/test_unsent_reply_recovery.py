"""Recover one hosted operations reply with no Gmail sends or live jobs."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest
from tests.unit.fake_redis import FakeRedis
from tests.unit.test_gmail_thread import (
    ENQUIRY,
    ENQUIRY_EXTRACTION,
    REPLY,
    REPLY_EXTRACTION,
    ScriptedExtractor,
    StubSource,
)
from tests.unit.test_live_browser_bridge import _RESOLVABLE_ENQUIRY, _completed_status
from tests.unit.test_manual_review_escalation import PoisonExtractor
from tests.unit.test_redis_backend import _base_settings

from translog_quote.adapters.clock import FixedClock
from translog_quote.config import Settings, WebCargoMode
from translog_quote.config.settings import GmailAccount
from translog_quote.domain.email import RawEmail
from translog_quote.domain.extraction import ExtractedValue, ExtractionResult
from translog_quote.domain.workflow import RequestState
from translog_quote.interface.jobs import RateSearchJobRequest
from translog_quote.interface.web.live_serialize import snapshot
from translog_quote.interface.web.live_session import LiveSession
from translog_quote.pipeline.audit import AuditEventType


def recovery_settings(reply: RawEmail) -> Settings:
    settings = _base_settings(backend="redis")
    return settings.model_copy(
        update={
            "demo": settings.demo.model_copy(
                update={
                    "unsent_reply_recovery": f"f:{sha256(reply.message_id.encode()).hexdigest()}"
                }
            ),
            "gmail": settings.gmail.model_copy(update={"send_enabled": False}),
            "webcargo": settings.webcargo.model_copy(update={"mode": WebCargoMode.BROWSER}),
        }
    )


def hosted_session(
    settings: Settings,
    source: StubSource,
    extractor: ScriptedExtractor,
    *,
    slot: str = "f",
) -> LiveSession:
    session = LiveSession(
        settings,
        account=GmailAccount(
            account_id=slot,
            address=f"{slot}@example.com",
            credential_source="hosted",
            read_token_path=Path("unused"),
            send_token_path=Path("unused"),
        ),
        source=source,  # type: ignore[arg-type]
        extractor=extractor,
        clock=FixedClock(datetime(2026, 9, 1, tzinfo=UTC)),
    )
    session.resume_operations()
    return session


@pytest.mark.parametrize("whole_roster", [False, True])
def test_recovery_enqueues_one_search_and_builds_review_without_sending(
    monkeypatch: pytest.MonkeyPatch,
    whole_roster: bool,
) -> None:
    redis = FakeRedis()
    monkeypatch.setattr("translog_quote.bootstrap.build_redis_client", lambda _: redis)
    monkeypatch.setattr(
        "translog_quote.interface.web.live_session.worker_liveness", lambda _: "online"
    )
    jobs: list[RateSearchJobRequest] = []
    settings = recovery_settings(REPLY)
    if whole_roster:
        settings.demo.unsent_reply_recovery = "all"

    def enqueue(job: RateSearchJobRequest, _: Settings) -> tuple[str, bool]:
        jobs.append(job)
        return "synthetic-job", True

    monkeypatch.setattr("translog_quote.interface.web.live_session.enqueue_rate_search", enqueue)
    monkeypatch.setattr(
        "translog_quote.interface.web.live_session.fetch_job_status",
        lambda *_: _completed_status(is_simulated=False, departure_label="15 September"),
    )
    initial = hosted_session(settings, StubSource(ENQUIRY), ScriptedExtractor(_RESOLVABLE_ENQUIRY))
    initial.poll()
    identity = next(iter(initial.requests))
    assert initial.requests[identity].awaiting_clarification_approval

    extractor = ScriptedExtractor(REPLY_EXTRACTION)
    recovered = hosted_session(settings, StubSource(ENQUIRY, REPLY), extractor)
    recovered.poll()
    assert len(jobs) == 1
    assert tuple(recovered.requests) == (identity,)
    assert recovered._durable.all_drafts() == ()
    recovered.poll()
    assert len(jobs) == 1
    request = recovered.requests[identity]
    assert request.awaiting_quotation_decision
    assert request.rates is not None and not request.rates.uses_mock_data
    assert not request.clarification_sent_by
    assert not any(e.event == AuditEventType.CLARIFICATION_SENT for e in recovered.audit.events)
    assert extractor.calls == [REPLY.body_text]
    mode = snapshot(recovered)["mode"]
    assert isinstance(mode, dict) and mode["banner"] is None


@pytest.mark.parametrize("mismatch", ["sender", "mailbox", "selector", "claimed"])
def test_unverified_recovery_keeps_draft(
    monkeypatch: pytest.MonkeyPatch,
    mismatch: str,
) -> None:
    redis = FakeRedis()
    monkeypatch.setattr("translog_quote.bootstrap.build_redis_client", lambda _: redis)
    monkeypatch.setattr(
        "translog_quote.interface.web.live_session.worker_liveness", lambda _: "online"
    )
    reply = (
        REPLY.model_copy(update={"from_address": "stranger@example.com"})
        if mismatch == "sender"
        else REPLY
    )
    settings = recovery_settings(ENQUIRY if mismatch == "selector" else reply)
    slot = "g" if mismatch == "mailbox" else "f"
    initial = hosted_session(
        settings, StubSource(ENQUIRY), ScriptedExtractor(_RESOLVABLE_ENQUIRY), slot=slot
    )
    initial.poll()
    (draft,) = initial._durable.all_drafts()
    if mismatch == "claimed":
        assert initial._durable.claim_draft(draft)
    extractor = ScriptedExtractor()
    reopened = hosted_session(settings, StubSource(reply), extractor, slot=slot)
    reopened.poll()
    assert extractor.calls == []
    assert reopened._durable.all_drafts() == (draft,)


def check_partial_recovery(
    monkeypatch: pytest.MonkeyPatch,
    reply: RawEmail,
    extraction: ExtractionResult,
) -> tuple[set[str], set[str]]:
    redis = FakeRedis()
    monkeypatch.setattr("translog_quote.bootstrap.build_redis_client", lambda _: redis)
    monkeypatch.setattr(
        "translog_quote.interface.web.live_session.worker_liveness", lambda _: "online"
    )
    settings = recovery_settings(reply)
    first_extraction = ExtractionResult(
        weight_kg=ExtractedValue[float].invalid(note="An initial weight could not be used."),
    )
    initial = hosted_session(settings, StubSource(ENQUIRY), ScriptedExtractor(first_extraction))
    initial.poll()
    (original,) = initial._durable.all_drafts()
    extractor = ScriptedExtractor(extraction)
    reopened = hosted_session(settings, StubSource(reply), extractor)
    reopened.poll()
    (replacement,) = reopened._durable.all_drafts()
    assert replacement.request.state is RequestState.NEEDS_INFO
    assert replacement.round_number == original.round_number
    assert replacement.checkpoint_at == original.checkpoint_at
    assert replacement.thread is not None and replacement.thread.message_ids[-1] == reply.message_id
    assert not any(e.event == AuditEventType.CLARIFICATION_SENT for e in reopened.audit.events)
    restarted = hosted_session(settings, StubSource(reply), ScriptedExtractor())
    restarted.poll()
    assert restarted._durable.all_drafts() == (replacement,)
    assert extractor.calls == [reply.body_text]
    return (
        {u.field.value for u in original.draft.message.unresolved},
        {u.field.value for u in replacement.draft.message.unresolved},
    )


def test_partial_recovery_updates_one_draft_and_deduplicates_on_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extraction = ENQUIRY_EXTRACTION.model_copy(
        update={
            "origin": ExtractionResult().origin,
            "destination": ExtractionResult().destination,
            "cargo_type": ExtractionResult().cargo_type,
        }
    )
    _, remaining = check_partial_recovery(monkeypatch, REPLY, extraction)
    assert "dimensions_in" not in remaining
    assert {"ship_date", "is_chemical", "delivery_type"} <= remaining


def test_legacy_snapshot_without_conversation_context_recovers_on_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = FakeRedis()
    monkeypatch.setattr("translog_quote.bootstrap.build_redis_client", lambda _: redis)
    settings = recovery_settings(REPLY)
    initial = hosted_session(settings, StubSource(ENQUIRY), ScriptedExtractor(ENQUIRY_EXTRACTION))
    initial.poll()
    (draft,) = initial._durable.all_drafts()
    draft_key = next(key for key in redis._hashes if key.endswith(":clarification-drafts"))
    saved = redis.hget(draft_key, draft.request.request_id)
    assert saved is not None and draft.thread is not None
    payload = json.loads(saved)
    del payload["enquiry"]["conversation_message_ids"]
    redis.hset(draft_key, draft.request.request_id, json.dumps(payload, indent=2))

    restarted = hosted_session(settings, StubSource(REPLY), ScriptedExtractor(REPLY_EXTRACTION))
    restarted.poll()
    (replacement,) = restarted._durable.all_drafts()
    assert replacement.thread is not None
    assert replacement.thread.message_ids == (*draft.thread.message_ids, REPLY.message_id)
    assert replacement.request.client_address == draft.request.client_address
    assert restarted.message_seen(REPLY.message_id)
    raw = redis.hget(draft_key, draft.request.request_id)
    restarted.poll()
    assert redis.hget(draft_key, draft.request.request_id) == raw


def test_invalid_reply_extraction_does_not_consume_the_draft_or_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = FakeRedis()
    monkeypatch.setattr("translog_quote.bootstrap.build_redis_client", lambda _: redis)
    monkeypatch.setattr(
        "translog_quote.interface.web.live_session.worker_liveness", lambda _: "online"
    )
    settings = recovery_settings(REPLY)
    initial = hosted_session(settings, StubSource(ENQUIRY), ScriptedExtractor(_RESOLVABLE_ENQUIRY))
    initial.poll()
    (draft,) = initial._durable.all_drafts()
    reopened = hosted_session(settings, StubSource(REPLY), ScriptedExtractor())
    monkeypatch.setattr(
        reopened._extractor, "extract_shipment", PoisonExtractor(REPLY.body_text).extract_shipment
    )
    reopened.poll()
    assert reopened._durable.all_drafts() == (draft,)
    assert not reopened.message_seen(REPLY.message_id)
    assert reopened.last_poll_error == "ExtractionUnavailable"


def test_conflicting_reply_survives_redis_restart_and_is_not_processed_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from translog_quote.domain.shipment import FieldName

    redis = FakeRedis()
    monkeypatch.setattr("translog_quote.bootstrap.build_redis_client", lambda _: redis)
    monkeypatch.setattr(
        "translog_quote.interface.web.live_session.worker_liveness", lambda _: "online"
    )
    reply = REPLY.model_copy(update={"body_text": "The total weight is 700 kg."})
    settings = recovery_settings(reply)
    initial = hosted_session(settings, StubSource(ENQUIRY), ScriptedExtractor(ENQUIRY_EXTRACTION))
    initial.poll()
    (old,) = initial._durable.all_drafts()
    extractor = ScriptedExtractor(
        ExtractionResult(weight_kg=ExtractedValue[float].stated(700.0, evidence="700 kg"))
    )
    first = hosted_session(settings, StubSource(reply), extractor)
    first.poll()
    (saved,) = first._durable.all_drafts()
    assert saved.request.record.weight_kg == old.request.record.weight_kg == 500.0
    assert saved.thread is not None and saved.thread.message_ids.count(reply.message_id) == 1
    assert len(saved.request.unresolved_conflicts) == 1
    conflict = saved.request.unresolved_conflicts[0]
    assert conflict.field is FieldName.WEIGHT_KG
    assert (conflict.existing_value, conflict.new_value) == (500.0, 700.0)
    assert conflict.evidence_message_id == reply.message_id and conflict.evidence_text == "700 kg"
    assert conflict.prior_message_ids == (ENQUIRY.message_id,)
    second = hosted_session(settings, StubSource(reply), ScriptedExtractor())
    second.poll()
    assert second._durable.all_drafts() == (saved,)
    assert second.requests[saved.request.request_id].state is RequestState.NEEDS_INFO
    assert extractor.calls == [reply.body_text]

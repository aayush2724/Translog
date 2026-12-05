"""Real Redis transactions preserve preimages and never manufacture delivery."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from tests.unit.test_active_exit_paths import _live
from tests.unit.test_redis_store import _request, _thread
from tests.unit.test_reply_gate_and_extraction_isolation import _ops_browser

from translog_quote.adapters.store.redis import RedisStore
from translog_quote.domain.clarification.model import ClarificationMessage
from translog_quote.domain.clarification.pending import DraftSnapshot, PendingDraft
from translog_quote.domain.conversation.reconciliation import Reconciliation, review_revision
from translog_quote.domain.shipment import FieldConflict, FieldName
from translog_quote.domain.workflow import QuotationRequest, RequestState
from translog_quote.errors import IllegalTransition
from translog_quote.interface.web.live_serialize import add_to_desk_counts, empty_desk_counts
from translog_quote.interface.web.live_session import LiveSequenceError
from translog_quote.pipeline.audit import AuditEvent, AuditEventType


@pytest.fixture
def store(tmp_path):
    proc = None
    if url := os.environ.get("TRANSLOG_RECONCILIATION_TEST_REDIS"):
        assert url == "redis://127.0.0.1:16389/0", "Only the disposable local test Redis is allowed"
        client = Redis.from_url(url)
    else:
        binary = shutil.which("redis-server")
        if not binary:
            pytest.skip("disposable Redis binary unavailable")
        socket = str(tmp_path / "review.sock")
        proc = subprocess.Popen(
            [binary, "--port", "0", "--unixsocket", socket, "--save", "", "--appendonly", "no"],
            stdout=subprocess.DEVNULL,
        )
        client = Redis(unix_socket_path=socket)
        for _ in range(100):
            try:
                client.ping()
                break
            except RedisConnectionError:
                time.sleep(0.02)
    namespace = "review-test-" + uuid4().hex
    result = RedisStore(client, account_id=namespace)
    yield result
    for key in client.scan_iter("translog:store:" + namespace + ":*"):
        client.delete(key)
    client.close()
    if proc:
        proc.terminate()
        proc.wait(timeout=5)


def decision(kind="non_quotation", **kwargs):
    return Reconciliation(
        kind=kind,
        by="Reviewed operator",
        at=datetime.now(UTC),
        note="Individually verified Gmail conversation",
        evidence_ids=kwargs.pop("evidence_ids", ("<original>",)),
        **kwargs,
    )


def seed(store, rid="f:original", state=RequestState.MANUAL_REVIEW):
    store.save_request(_request(rid, state=state))
    store.save_thread(_thread(rid, "<original>"))


def apply(store, rid="f:original", review=None, revision=None):
    review = review or decision()
    event = AuditEvent(
        request_id=rid,
        event=AuditEventType.REQUEST_RECONCILED,
        at=review.at,
        detail=review.model_dump(mode="json"),
    )
    return store.reconcile_request(
        rid,
        revision or review_revision(store.reconciliation_snapshot(rid)),
        review,
        event.model_dump_json(),
    )


def test_atomic_archive_restart_and_unchanged_worker_schema(store):
    seed(store)
    before = store.reconciliation_snapshot("f:original")
    original, thread = apply(store)
    assert original.state is RequestState.RESOLVED
    assert original.record.model_dump() == before["request"]["record"]
    assert thread.message_ids == ("<original>",)
    history = json.loads(store._client.hget(store._requests_key + ":review-history", "f:original"))
    assert history == before
    assert store._client.llen(store._audit_key) == 1
    assert "reconciliation" not in json.loads(store._client.hget(store._requests_key, "f:original"))
    assert QuotationRequest.model_validate_json(original.model_dump_json()) == original
    restarted = RedisStore(store._client, account_id=store._requests_key.split(":")[2])
    assert restarted.all_reconciliations()["f:original"].kind == "non_quotation"
    with pytest.raises(IllegalTransition):
        apply(store)
    assert store._client.llen(store._audit_key) == 1


@pytest.mark.parametrize("failure", ["stale", "claimed", "wrong_type"])
def test_refusal_changes_no_record_or_audit(store, failure):
    seed(store)
    before = store.reconciliation_snapshot("f:original")
    if failure == "claimed":
        store._client.hset(store._claims_key, "f:original", "claim")
    if failure == "wrong_type":
        store._client.set(store._audit_key, "wrong-type")
    with pytest.raises(IllegalTransition):
        apply(store, revision="0" * 64 if failure == "stale" else None)
    assert store.reconciliation_snapshot("f:original") == before
    assert not store._client.hgetall(store._requests_key + ":reviews")
    assert not store._client.hgetall(store._requests_key + ":review-history")


def test_review_projection_and_restart_never_claim_automatic_send(store):
    seed(store)
    session, sink = _live(_ops_browser(), store)
    review = decision("manual_quotation", employee_response="Actual employee quotation: USD 3/kg")
    session.reconcile_request(
        "f:original",
        expected_revision=session.reconciliation_revision("f:original"),
        decision=review,
    )
    request = session.requests["f:original"]
    assert not request.quotation_sent
    counts = empty_desk_counts()
    add_to_desk_counts(counts, request, {})
    assert counts["quoted"] == 1 and counts["pending"] == 0
    assert not sink.sent
    restored, sink = _live(_ops_browser(), store)
    assert restored.requests["f:original"].reconciliation.kind == "manual_quotation"
    assert restored.requests["f:original"].final_reply_text == review.employee_response
    assert not restored.requests["f:original"].quotation_sent


def test_confirmed_exclusion_removes_even_resolved_record_from_kpis(store):
    seed(store)
    session, _ = _live(_ops_browser(), store)
    session.reconcile_request(
        "f:original",
        expected_revision=session.reconciliation_revision("f:original"),
        decision=decision(),
    )
    counts = empty_desk_counts()
    add_to_desk_counts(counts, session.requests["f:original"], {})
    assert counts["received"] == counts["closed"] == counts["pending"] == 0
    assert "f:original" in session.requests


def test_cross_mailbox_followup_is_refused_before_any_write(store):
    seed(store)
    seed(store, "g:other")
    session, _ = _live(_ops_browser(), store)
    review = decision("followup", canonical_request_id="g:other")
    with pytest.raises(LiveSequenceError, match="mailbox"):
        session.reconcile_request(
            "f:original",
            expected_revision=session.reconciliation_revision("f:original"),
            decision=review,
        )
    assert not store.all_reconciliations()


def test_exact_draft_and_original_email_are_preserved_after_review_and_restart(store):
    from tests.unit.test_gmail_thread import (
        ENQUIRY,
        ENQUIRY_EXTRACTION,
        ScriptedExtractor,
        StubSource,
    )

    session, sink = _live(
        _ops_browser(),
        store,
        source=StubSource(ENQUIRY),
        extractor=ScriptedExtractor(ENQUIRY_EXTRACTION),
    )
    session.poll()
    rid = next(iter(session.requests))
    before = store.reconciliation_snapshot(rid)
    assert before["draft"] is not None
    session.reconcile_request(
        rid,
        expected_revision=session.reconciliation_revision(rid),
        decision=decision(evidence_ids=(ENQUIRY.message_id,)),
    )
    assert not store.all_drafts()
    assert store.all_reconciliation_history()[rid] == before
    restored, _ = _live(_ops_browser(), store)
    assert restored.requests[rid].enquiry == ENQUIRY
    assert restored.requests[rid].reconciliation.kind == "non_quotation"
    assert not sink.sent


def test_followup_alias_restores_and_routes_to_original_without_combining_records(store):
    from tests.unit.test_inbound_router import reply

    seed(store)
    seed(store, "f:child")
    store.save_thread(_thread("f:child", "<child>"))
    session, _ = _live(_ops_browser(), store)
    session.reconcile_request(
        "f:child",
        expected_revision=session.reconciliation_revision("f:child"),
        decision=decision(
            "followup", canonical_request_id="f:original", evidence_ids=("<original>", "<child>")
        ),
    )
    original_before = store.get_request("f:original")
    restored, sink = _live(_ops_browser(), store)
    routed = restored._router.route(
        reply().model_copy(
            update={"in_reply_to": "<child>", "references": ("<child>", "<original>")}
        )
    )
    assert routed.request_id == "f:original"
    assert restored._working.get_request("f:original") == original_before
    assert store.get_request("f:child").state is RequestState.RESOLVED
    assert not sink.sent


def test_concurrent_change_aborts_the_entire_review(store, monkeypatch):
    seed(store)
    factory = store._client.pipeline

    def racing_pipeline(*args, **kwargs):
        pipe = factory(*args, **kwargs)
        execute = pipe.execute

        def race():
            changed = store.get_request("f:original").model_copy(
                update={"manual_review_notes": ("Concurrent update",)}
            )
            store._client.hset(store._requests_key, "f:original", changed.model_dump_json())
            return execute()

        pipe.execute = race
        return pipe

    monkeypatch.setattr(store._client, "pipeline", racing_pipeline)
    with pytest.raises(IllegalTransition, match="Concurrent"):
        apply(store)
    assert not store.all_reconciliations()
    assert not store.all_reconciliation_history()
    assert store._client.llen(store._audit_key) == 0


def test_stale_draft_cannot_overwrite_a_newer_committed_record(store):
    from tests.unit.test_gmail_thread import (
        ENQUIRY,
        ENQUIRY_EXTRACTION,
        ScriptedExtractor,
        StubSource,
    )

    session, _ = _live(
        _ops_browser(),
        store,
        source=StubSource(ENQUIRY),
        extractor=ScriptedExtractor(ENQUIRY_EXTRACTION),
    )
    session.poll()
    rid = next(iter(session.requests))
    draft = store.all_drafts()[0]
    store.save_request(draft.request.model_copy(update={"state": RequestState.VALIDATED}))
    before = store.reconciliation_snapshot(rid)
    with pytest.raises(IllegalTransition, match="Stale draft"):
        apply(store, rid=rid)
    assert store.reconciliation_snapshot(rid) == before
    assert not store.all_reconciliations()


def test_dashboard_archive_and_admin_totals_agree_but_excluded_evidence_remains_accessible(store):
    from translog_quote.interface.web.live_serialize import (
        ArchiveQuery,
        admin_mailboxes_summary,
        archive,
    )

    seed(store)
    session, _ = _live(_ops_browser(), store)
    session.reconcile_request(
        "f:original",
        expected_revision=session.reconciliation_revision("f:original"),
        decision=decision(),
    )
    assert admin_mailboxes_summary(session)["totals"] == {"completed": 0, "pending": 0}
    assert archive(session, ArchiveQuery())["total"] == 0
    evidence = archive(session, ArchiveQuery(outcome="non_quotation"))
    assert evidence["total"] == 1
    assert evidence["items"][0]["request_id"] == "f:original"


def test_genuine_rfq_after_excluded_operations_starts_new_enquiry(store):
    from tests.unit.test_gmail_thread import ENQUIRY_EXTRACTION, ScriptedExtractor
    from tests.unit.test_inbound_router import enquiry

    seed(store)
    session, sink = _live(_ops_browser(), store, extractor=ScriptedExtractor(ENQUIRY_EXTRACTION))
    session.reconcile_request(
        "f:original",
        expected_revision=session.reconciliation_revision("f:original"),
        decision=decision(),
    )
    incoming = enquiry("<new-quotation>").model_copy(
        update={
            "in_reply_to": "<original>",
            "subject": "Re: Pickup instructions",
            "body_text": "Please share rates for 640 kg DEL to SIN.",
        }
    )
    result = session._router.route(incoming)
    assert result.request_id != "f:original"
    assert not result.is_reply
    assert session._working.get_request("f:original").state is RequestState.RESOLVED
    assert result.outcome.state is RequestState.NEEDS_INFO
    assert not sink.sent


def test_conflict_values_and_evidence_round_trip_through_real_redis(store):
    from datetime import date

    from translog_quote.domain.shipment import CargoDimensions, FieldConflict, FieldName

    original = CargoDimensions(length=10, width=20, height=30)
    alternative = CargoDimensions(length=11, width=20, height=30)
    conflicts = (
        FieldConflict(
            field=FieldName.DIMENSIONS_IN,
            existing_value=original,
            new_value=alternative,
            evidence_message_id="<reply>",
            evidence_text="11 x 20 x 30 inches",
            prior_message_ids=("<original>",),
        ),
        FieldConflict(
            field=FieldName.SHIP_DATE,
            existing_value=date(2027, 1, 1),
            new_value=date(2027, 1, 2),
            evidence_message_id="<reply>",
        ),
    )
    request = _request("f:conflict").model_copy(update={"unresolved_conflicts": conflicts})
    store.save_request(request)
    restored = RedisStore(store._client, account_id=store._requests_key.split(":")[2])
    saved = restored.get_request("f:conflict")
    assert saved is not None and saved.unresolved_conflicts == conflicts
    assert isinstance(saved.unresolved_conflicts[0].new_value, CargoDimensions)
    assert isinstance(saved.unresolved_conflicts[1].new_value, date)


def test_conflicts_keep_legacy_redis_request_and_draft_shape(store):
    seed(store)
    request = store.get_request("f:original")
    raw_before = store._client.hget(store._requests_key, request.request_id)
    assert "unresolved_conflicts" not in json.loads(raw_before)
    conflict = FieldConflict(
        field=FieldName.SHIP_DATE,
        existing_value=date(2027, 1, 3),
        new_value=date(2027, 1, 4),
        evidence_message_id="<reply>",
        evidence_text="Correction, Jan 4 instead of Jan 3.",
        prior_message_ids=("<original>",),
    )
    request = request.model_copy(
        update={"unresolved_conflicts": (conflict,), "manual_review_notes": ("Operator note",)}
    )
    store.save_request(request)
    message = ClarificationMessage(
        request_id=request.request_id, subject="Re: Shipment", body_text="Confirm?", unresolved=()
    )
    snapshot = DraftSnapshot(
        request=request,
        thread=store.all_threads()[0],
        draft=PendingDraft(
            message=message,
            to_address=request.client_address,
            subject=message.subject,
            in_reply_to="<reply>",
        ),
        round_number=2,
        subject=message.subject,
    )
    store.save_draft(snapshot)
    raw_request = json.loads(store._client.hget(store._requests_key, request.request_id))
    raw_draft = json.loads(store._client.hget(store._drafts_key, request.request_id))
    assert raw_request.keys() == json.loads(raw_before).keys()
    assert raw_draft["request"] == raw_request
    assert raw_request["manual_review_notes"][0] == "Operator note"

    restarted = RedisStore(store._client, account_id=store._requests_key.split(":")[2])
    assert restarted.get_request(request.request_id) == request
    assert restarted.all_drafts() == (snapshot,)
    assert restarted.get_request(request.request_id).manual_review_notes == ("Operator note",)

    # Closing the draft preserves the hold on the request itself.
    restarted.finish_draft(request, snapshot.thread)
    assert restarted.all_drafts() == ()
    assert restarted.get_request(request.request_id).unresolved_conflicts == (conflict,)

    corrected = request.model_copy(update={"unresolved_conflicts": ()})
    restarted.save_request(corrected)
    raw_corrected = json.loads(store._client.hget(store._requests_key, request.request_id))
    assert raw_corrected["manual_review_notes"] == ["Operator note"]
    assert "unresolved_conflicts" not in raw_corrected
    assert restarted.get_request(request.request_id) == corrected


def test_invalid_persisted_conflict_hold_fails_closed():
    raw = json.loads(_request("f:original").model_dump_json())
    raw["manual_review_notes"] = ["Shipment conflict hold (v1): []"]
    with pytest.raises(ValueError, match="Empty persisted shipment conflict envelope"):
        QuotationRequest.model_validate(raw)

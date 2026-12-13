# ruff: noqa: F811
"""Needs Confirmation: "Not an enquiry" beside "Confirm as enquiry", one decision per message.

Decisions run against a real disposable Redis through the production store, so the atomic
guards are exercised, not only the in-process checks. Routing cases use the real router over
the real workflow with only the model scripted. All data is synthetic.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tests.unit.test_active_exit_paths import _live
from tests.unit.test_backlog_reconciliation import store  # noqa: F401
from tests.unit.test_inbound_router import build, enquiry, reply
from tests.unit.test_intent_confirmation import NOTE, RID, confirm, desk, handler, seed
from tests.unit.test_reply_gate_and_extraction_isolation import _ops_browser

from translog_quote.domain.conversation.reconciliation import IntentConfirmation, Reconciliation
from translog_quote.domain.conversation.successor import successor_id
from translog_quote.domain.email import InboundFacts, RawEmail
from translog_quote.domain.email.facts import AttachmentInfo
from translog_quote.domain.extraction import ExtractedValue, ExtractionResult
from translog_quote.domain.workflow import RequestState
from translog_quote.errors import IllegalTransition
from translog_quote.interface.web import server
from translog_quote.interface.web.live_serialize import (
    ArchiveQuery,
    archive,
    desk_chains,
    request_detail,
    snapshot,
    stage_of,
)
from translog_quote.interface.web.live_session import LiveSequenceError
from translog_quote.pipeline.audit import AuditEventType
from translog_quote.pipeline.inbound import INTENT_REVIEW_PHRASE

WHO = "sam@example.test"


def reject(session: Any, rid: str = RID, by: str = WHO) -> None:
    session.reject_enquiry(rid, by=by, expected_revision=session.reconciliation_revision(rid))


def reviews(session: Any) -> int:
    return sum(e.event is AuditEventType.REQUEST_RECONCILED for e in session.audit.events)


# --- the decision ---------------------------------------------------------------------------


def test_not_an_enquiry_settles_it_uncounted_kept_and_audited(store) -> None:
    seed(store)
    session, sink = _live(_ops_browser(), store)
    reject(session)
    request = session.requests[RID]
    assert request.state is RequestState.RESOLVED and request.resolved_by == WHO
    assert request.reconciliation is not None and request.reconciliation.kind == "non_quotation"
    assert request.reconciliation.evidence_ids == ("<held@x>",)
    assert desk(session) == {"received": 0, "pending": 0, "quoted": 0, "closed": 0}
    assert stage_of(request) == "completed"  # leaves Needs Confirmation, kept in Completed
    assert NOTE in request.manual_review_notes  # the original record is kept
    assert reviews(session) == 1 and not sink.sent
    assert [t.message_ids for t in store.all_threads() if t.request_id == RID] == [("<held@x>",)]


def test_the_rejection_survives_a_restart(store) -> None:
    seed(store)
    session, _ = _live(_ops_browser(), store)
    reject(session)
    restored, _ = _live(_ops_browser(), store)
    assert restored.requests[RID].reconciliation.kind == "non_quotation"
    assert restored.requests[RID].intent_confirmation is None
    assert desk(restored) == {"received": 0, "pending": 0, "quoted": 0, "closed": 0}
    durable = [
        e for e in store._client.lrange(store._audit_key, 0, -1) if b"request_reconciled" in e
    ]
    assert len(durable) == 1


@pytest.mark.parametrize(
    ("first", "second"),
    [(confirm, confirm), (reject, reject), (confirm, reject), (reject, confirm)],
    ids=["confirm-confirm", "reject-reject", "confirm-reject", "reject-confirm"],
)
def test_exactly_one_decision_per_message(store, first, second) -> None:  # type: ignore[no-untyped-def]
    seed(store)
    session, sink = _live(_ops_browser(), store)
    first(session)
    counts, audited = desk(session), reviews(session)
    with pytest.raises(LiveSequenceError):
        second(session)
    assert (desk(session), reviews(session)) == (counts, audited)
    restored, _ = _live(_ops_browser(), store)
    assert desk(restored) == counts and not sink.sent


def test_a_stale_session_cannot_reject_what_another_confirmed(store) -> None:
    """Confirming changes no request key, so the revision still matches: only the atomic
    check of the confirmation ledger stops the second decision."""
    seed(store)
    first, _ = _live(_ops_browser(), store)
    stale, _ = _live(_ops_browser(), store)
    confirm(first)
    with pytest.raises(LiveSequenceError, match="confirmed"):
        reject(stale)
    restored, _ = _live(_ops_browser(), store)
    assert restored.requests[RID].reconciliation is None
    assert desk(restored) == {"received": 1, "pending": 1, "quoted": 0, "closed": 0}


def test_a_stale_session_cannot_confirm_what_another_rejected(store) -> None:
    seed(store)
    first, _ = _live(_ops_browser(), store)
    stale, _ = _live(_ops_browser(), store)
    revision = stale.reconciliation_revision(RID)
    reject(first)
    with pytest.raises(LiveSequenceError):
        stale.confirm_enquiry(RID, by=WHO, expected_revision=revision)
    assert store.all_intent_confirmations() == {}


def test_the_store_refuses_a_confirmation_after_a_review_whatever_the_revision(store) -> None:
    seed(store)
    session, _ = _live(_ops_browser(), store)
    reject(session)
    with pytest.raises(IllegalTransition):
        store.confirm_intent(
            RID,
            session.reconciliation_revision(RID),
            IntentConfirmation(by=WHO, at=datetime.now(UTC), evidence_ids=("<held@x>",)),
        )


def test_a_stale_revision_is_refused_and_writes_nothing(store) -> None:
    seed(store)
    session, _ = _live(_ops_browser(), store)
    with pytest.raises(LiveSequenceError):
        session.reject_enquiry(RID, by=WHO, expected_revision="stale")
    assert store.all_reconciliations() == {} and reviews(session) == 0


def test_only_a_message_awaiting_intent_review_can_be_rejected(store) -> None:
    seed(store, note=False)
    session, _ = _live(_ops_browser(), store)
    with pytest.raises(LiveSequenceError):
        reject(session)


def test_a_nameless_rejection_is_refused(store) -> None:
    seed(store)
    session, _ = _live(_ops_browser(), store)
    with pytest.raises(LiveSequenceError):
        reject(session, by="  ")


def test_an_attachment_only_hold_can_be_rejected_or_confirmed(store) -> None:
    note = INTENT_REVIEW_PHRASE + ": an attachment was not read. Open it in Gmail."
    for rid, decide, counted in (("f:pdf-a", reject, 0), ("f:pdf-b", confirm, 1)):
        seed(store, rid)
        stored = store.get_request(rid)
        store.save_request(stored.model_copy(update={"manual_review_notes": (note,)}))
        session, _ = _live(_ops_browser(), store)
        decide(session, rid)
        assert desk(session)["received"] == counted


def test_the_backlog_review_cannot_take_the_held_decision_by_a_typed_name(store) -> None:
    """``request/reconcile`` accepts the shared token and a name from the body; a message held
    for intent review is only ever decided "Not an enquiry" by a signed-in individual."""
    seed(store)
    session, _ = _live(_ops_browser(), store)
    with pytest.raises(LiveSequenceError, match="Not an enquiry"):
        session.reconcile_request(
            RID,
            expected_revision=session.reconciliation_revision(RID),
            decision=Reconciliation(
                kind="non_quotation",
                by="Typed Name",
                at=datetime.now(UTC),
                note="Not a quotation",
                evidence_ids=("<held@x>",),
            ),
        )
    assert store.all_reconciliations() == {}


def test_a_rejected_message_leaves_needs_confirmation_and_stays_findable(store) -> None:
    seed(store)
    session, _ = _live(_ops_browser(), store)

    def active() -> list[dict[str, Any]]:
        return [r for r in snapshot(session)["requests"] if r["request_id"] == RID]

    assert [r["uncertain"] for r in active()] == [True]
    reject(session)
    assert active() == []
    # Uncounted, so not in the default Completed list; found there by its outcome, as every
    # existing "non-quotation correspondence" review is.
    assert RID not in json.dumps(archive(session, ArchiveQuery(stage="completed"))["items"])
    assert RID in json.dumps(archive(session, ArchiveQuery(outcome="non_quotation"))["items"])


# --- reopened conversations take neither decision ------------------------------------------

REOPENED = successor_id(RID, 1)


@pytest.mark.parametrize("decide", [confirm, reject], ids=["confirm", "reject"])
def test_a_reopened_conversation_cannot_be_confirmed_or_rejected(store, decide) -> None:  # type: ignore[no-untyped-def]
    """It is the same business as its original and never a new enquiry: no decision applies,
    and its record, the counts and the audit stay exactly as they were."""
    seed(store, REOPENED)
    session, sink = _live(_ops_browser(), store)
    before = (desk(session), reviews(session), store.get_request(REOPENED).model_dump_json())
    with pytest.raises(LiveSequenceError):
        decide(session, REOPENED)
    restored, _ = _live(_ops_browser(), store)
    after = (desk(restored), reviews(restored), store.get_request(REOPENED).model_dump_json())
    assert after == before
    assert store.all_intent_confirmations() == {} and store.all_reconciliations() == {}
    assert not sink.sent


def test_the_desk_offers_decisions_exactly_where_the_session_accepts_them(store) -> None:
    seed(store)
    seed(store, REOPENED)
    session, _ = _live(_ops_browser(), store)
    open_ = {
        rid: request_detail(session, session.requests[rid])["intent_decision_open"]
        for rid in (RID, REOPENED)
    }
    assert open_ == {RID: True, REOPENED: False}
    confirm(session)
    assert request_detail(session, session.requests[RID])["intent_decision_open"] is False


# --- reopening never counts a rejection -----------------------------------------------------


def test_a_rejected_message_cannot_be_marked_unresolved(store) -> None:
    seed(store)
    session, _ = _live(_ops_browser(), store)
    reject(session)
    assert RID not in desk_chains(session.requests.values()).markable
    with pytest.raises(LiveSequenceError):
        session.mark_unresolved(RID, by=WHO, reason="Customer called")
    assert desk(session)["received"] == 0


def _row(rid: str, *, rejected: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        request_id=rid,
        state=RequestState.RESOLVED,
        is_settled=True,
        history=False,
        subject="Synthetic",
        manual_review_notes=(NOTE,),
        reconciliation=SimpleNamespace(kind="non_quotation") if rejected else None,
        intent_confirmation=None,
        looks_like_an_enquiry=True,
    )


def test_no_later_link_of_a_rejected_conversation_can_be_marked_unresolved() -> None:
    """The customer wrote again, a person settled that reply: reopening it from the desk would
    count the conversation whose first message was rejected."""
    rows = [_row(RID, rejected=True), _row(successor_id(RID, 1))]
    chains = desk_chains(rows)  # type: ignore[arg-type]
    assert chains.markable == frozenset() and chains.counted == frozenset()
    other = [_row("f:other"), _row(successor_id("f:other", 1))]
    assert desk_chains(other).markable == {successor_id("f:other", 1)}  # type: ignore[arg-type]


# --- who may decide: the handler ------------------------------------------------------------


def _post_reject(username: str | None, *, slot: str | None = None):  # type: ignore[no-untyped-def]
    stub, sent, done = handler(username, slot=slot)
    stub._demo.live.reject_enquiry = lambda rid, **kw: done.append({"id": rid, **kw})
    server.DemoRequestHandler._do_live_post(stub, "request/reject-enquiry")
    return sent, done


def test_the_rejecting_reviewer_is_the_signed_in_individual_not_the_body() -> None:
    sent, done = _post_reject(WHO)
    assert done and done[0]["by"] == WHO  # the body claimed "Mallory"


def test_the_shared_token_session_cannot_reject() -> None:
    sent, done = _post_reject(None)
    assert not done and sent[0][1] == 403


def test_an_operator_cannot_reject_another_mailboxs_request() -> None:
    sent, done = _post_reject(WHO, slot="f")  # the request is g:R-1
    assert not done and sent == [({"error": "unauthorized"}, 403)]


# --- what reaches Needs Confirmation (unchanged routing, pinned) ----------------------------

UNCERTAIN = "Hello team, details as discussed."


def _first(body: str, sender: str = "client@example.com", **extra: object) -> RawEmail:
    return RawEmail(
        message_id=f"<{abs(hash((body, sender)))}@mail.example.com>",
        from_address=sender,
        subject="Hello",
        body_text=body,
        received_at=datetime(2026, 9, 1, 10, 0, tzinfo=UTC),
        **extra,  # type: ignore[arg-type]
    )


def _held(router_store: Any, routed: Any) -> bool:
    request = router_store.get_request(routed.request_id)
    return (
        request is not None
        and request.state is RequestState.MANUAL_REVIEW
        and any(INTENT_REVIEW_PHRASE in n for n in request.manual_review_notes)
    )


@pytest.mark.parametrize(
    "result",
    [
        ExtractionResult(commodity=ExtractedValue[str].stated("machine parts")),
        ExtractionResult(is_chemical=ExtractedValue[bool].stated(True)),  # goods type
        ExtractionResult(weight_kg=ExtractedValue[float].invalid(note="negative weight")),
    ],
    ids=["one-stated-field", "goods-type-only", "invalid-field-only"],
)
def test_one_extracted_field_is_enough_for_review_but_never_counts(result) -> None:  # type: ignore[no-untyped-def]
    router, sink, shared = build(result)
    routed = router.route(_first(UNCERTAIN))
    assert routed.needs_manual_review and _held(shared, routed)
    assert not sink.sent


def test_empty_extraction_is_not_held() -> None:
    router, sink, shared = build(ExtractionResult())
    routed = router.route(_first(UNCERTAIN))
    assert routed.ignored and shared.get_request(routed.request_id) is None
    assert not sink.sent


@pytest.mark.parametrize(
    ("body", "sender", "subject"),
    [
        (
            "Kindly arrange pickup. 640 kg, 4 cartons, Delhi to Singapore.",
            "client@example.com",
            "Hello",
        ),
        ("640 kg, 4 cartons, Delhi to Singapore.", "no-reply@carrier.example", "Hello"),
        ("640 kg, 4 cartons.", "client@example.com", "Status notification for AWB 176-1"),
    ],
    ids=["operational", "automated-sender", "shipment-status"],
)
def test_exclusions_hold_even_with_shipment_details_and_never_call_the_model(
    body: str, sender: str, subject: str
) -> None:
    router, sink, shared = build()  # any model call would fail: no scripted result
    routed = router.route(_first(body, sender).model_copy(update={"subject": subject}))
    assert routed.ignored and shared.get_request(routed.request_id) is None


def test_attachment_only_is_held_without_calling_the_model() -> None:
    router, _, shared = build()
    pdf = InboundFacts(
        attachments=(AttachmentInfo("rfq.pdf", "application/pdf", 900, "unsupported"),)
    )
    routed = router.route(_first(""), facts=pdf)
    assert routed.needs_manual_review and _held(shared, routed)


def test_a_reply_with_shipment_details_is_never_sent_to_intent_review() -> None:
    first = ExtractionResult(commodity=ExtractedValue[str].stated("machine parts"))
    router, _, shared = build(first, ExtractionResult())
    opened = router.route(enquiry())
    assert opened.request_id is not None
    router.approve(opened.request_id, by="Test operator")  # the clarification goes out first
    followed = router.route(reply().model_copy(update={"body_text": "640 kg, 4 cartons."}))
    assert followed.request_id == opened.request_id
    notes = shared.get_request(opened.request_id).manual_review_notes
    assert not any(INTENT_REVIEW_PHRASE in n for n in notes)

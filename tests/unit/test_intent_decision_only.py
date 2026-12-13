# ruff: noqa: F811
"""A message awaiting its intent decision is settled only by Confirm as enquiry or Not an enquiry.

The generic "Mark as resolved" and the backlog review (``request/reconcile``) are refused for it,
in the session and through the HTTP handler, whoever is signed in. Once confirmed it resolves like
any other request; ordinary pending requests and reopened conversations keep exactly the actions
they had. Runs against a real disposable Redis through the production store. Synthetic data only.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from tests.unit.test_active_exit_paths import _live
from tests.unit.test_backlog_reconciliation import store  # noqa: F401
from tests.unit.test_intent_confirmation import RID, confirm, desk, handler, seed
from tests.unit.test_reply_gate_and_extraction_isolation import _ops_browser

from translog_quote.domain.conversation.reconciliation import Reconciliation
from translog_quote.domain.conversation.successor import successor_id
from translog_quote.domain.workflow import RequestState
from translog_quote.interface.web import server
from translog_quote.interface.web.live_serialize import request_detail, request_summary
from translog_quote.interface.web.live_session import LiveSequenceError
from translog_quote.pipeline.audit import AuditEventType

WHO = "sam@example.test"
ONLY = "Use Confirm as enquiry or Not an enquiry"
KINDS = ("non_quotation", "followup", "manual_quotation", "completed")
REOPENED = successor_id(RID, 1)


def _decision(kind: str) -> Reconciliation:
    return Reconciliation(
        kind=kind,  # type: ignore[arg-type]
        by="Typed Name",
        at=datetime.now(UTC),
        note="Handled by phone",
        evidence_ids=("<held@x>",),
        canonical_request_id="f:original" if kind == "followup" else None,
        employee_response="Quoted USD 2.10/kg by phone"
        if kind in {"manual_quotation", "completed"}
        else None,
        manually_quoted=kind == "manual_quotation",
    )


def _footprint(session: Any, store: Any, rid: str = RID) -> tuple[object, ...]:
    """Everything a settle would change: the record, the counts, reviews, confirmations, audit."""
    return (
        store.get_request(rid).model_dump_json(),
        desk(session),
        dict(store.all_reconciliations()),
        dict(store.all_intent_confirmations()),
        sum(
            e.event in {AuditEventType.REQUEST_RECONCILED, AuditEventType.MANUAL_REVIEW_RESOLVED}
            for e in session.audit.events
        ),
    )


# --- the session refuses every generic settle -------------------------------------------------


def test_mark_as_resolved_cannot_settle_a_held_message(store) -> None:
    seed(store)
    session, sink = _live(_ops_browser(), store)
    before = _footprint(session, store)
    with pytest.raises(LiveSequenceError, match=ONLY):
        session.resolve_manual_review(RID, by=WHO, note="done")
    assert session.requests[RID].state is RequestState.MANUAL_REVIEW
    restored, _ = _live(_ops_browser(), store)
    assert _footprint(restored, store) == before
    assert not sink.sent


@pytest.mark.parametrize("kind", KINDS)
def test_no_backlog_review_of_any_kind_can_settle_a_held_message(store, kind) -> None:  # type: ignore[no-untyped-def]
    seed(store)
    session, sink = _live(_ops_browser(), store)
    before = _footprint(session, store)
    with pytest.raises(LiveSequenceError, match=ONLY):
        session.reconcile_request(
            RID,
            expected_revision=session.reconciliation_revision(RID),
            decision=_decision(kind),
        )
    restored, _ = _live(_ops_browser(), store)
    assert _footprint(restored, store) == before
    assert not sink.sent


# --- what keeps working exactly as before -----------------------------------------------------


def test_once_confirmed_it_resolves_like_any_other_request(store) -> None:
    seed(store)
    session, _ = _live(_ops_browser(), store)
    confirm(session)
    session.resolve_manual_review(RID, by=WHO, note="Quoted by phone")
    assert session.requests[RID].state is RequestState.RESOLVED
    assert desk(session)["received"] == 1  # counted once, as a confirmation always was


def test_an_ordinary_manual_review_still_resolves(store) -> None:
    seed(store, note=False)  # handed over for another reason: no intent decision
    session, _ = _live(_ops_browser(), store)
    session.resolve_manual_review(RID, by=WHO, note="done")
    assert session.requests[RID].state is RequestState.RESOLVED


def test_an_ordinary_manual_review_still_takes_a_backlog_review(store) -> None:
    seed(store, note=False)
    session, _ = _live(_ops_browser(), store)
    session.reconcile_request(
        RID,
        expected_revision=session.reconciliation_revision(RID),
        decision=_decision("completed"),
    )
    assert session.requests[RID].state is RequestState.RESOLVED


def test_a_reopened_conversation_keeps_its_actions(store) -> None:
    """Not awaiting an intent decision (it never takes one), so resolve stays as it was."""
    seed(store, REOPENED)
    session, _ = _live(_ops_browser(), store)
    with pytest.raises(LiveSequenceError):
        confirm(session, REOPENED)
    session.resolve_manual_review(REOPENED, by=WHO, note="Answered the follow-up")
    assert session.requests[REOPENED].state is RequestState.RESOLVED


# --- what the desk is told -------------------------------------------------------------------


def test_the_desk_flags_exactly_the_requests_the_session_refuses(store) -> None:
    seed(store)
    seed(store, REOPENED)
    session, _ = _live(_ops_browser(), store)
    for render in (request_summary, request_detail):
        flags = {
            rid: render(session, session.requests[rid])["intent_decision_open"]
            for rid in (RID, REOPENED)
        }
        assert flags == {RID: True, REOPENED: False}
    confirm(session)
    assert request_detail(session, session.requests[RID])["intent_decision_open"] is False


# --- the HTTP handler, whoever is signed in ---------------------------------------------------


def _post(session: Any, name: str, body: dict[str, object], username: str | None, slot: str):  # type: ignore[no-untyped-def]
    stub, sent, _ = handler(username, slot=slot)
    stub._demo.live = session
    stub._read_json = lambda: body
    server.DemoRequestHandler._do_live_post(stub, name)
    return sent


@pytest.mark.parametrize("username", [WHO, None], ids=["individual", "shared"])
@pytest.mark.parametrize("kind", ["resolve", *KINDS])
def test_the_endpoints_refuse_to_bypass_the_decision(store, username, kind) -> None:  # type: ignore[no-untyped-def]
    seed(store)
    session, sink = _live(_ops_browser(), store)
    before = _footprint(session, store)
    if kind == "resolve":
        name = "manual-review/resolve"
        body: dict[str, object] = {"request_id": RID, "by": "Typed Name", "note": "x"}
    else:
        name = "request/reconcile"
        body = {
            "request_id": RID,
            "expected_revision": session.reconciliation_revision(RID),
            "decision": _decision(kind).model_dump(mode="json"),
        }
    sent = _post(session, name, body, username, slot="f")
    assert sent[-1][1] == 409 and ONLY in str(sent[-1][0]["error"])
    restored, _ = _live(_ops_browser(), store)
    assert _footprint(restored, store) == before
    assert not sink.sent


def test_another_mailbox_is_refused_before_anything_else(store) -> None:
    seed(store)
    session, _ = _live(_ops_browser(), store)
    sent = _post(session, "manual-review/resolve", {"request_id": RID, "by": WHO}, WHO, slot="g")
    assert sent == [({"error": "unauthorized"}, 403)]


def test_the_endpoint_still_resolves_an_ordinary_request(store) -> None:
    seed(store, note=False)
    session, _ = _live(_ops_browser(), store)
    sent = _post(session, "manual-review/resolve", {"request_id": RID, "by": WHO}, WHO, slot="f")
    assert sent[-1][1] == 200
    assert session.requests[RID].state is RequestState.RESOLVED


# --- "Send email to client" on a held message -----------------------------------------------


def _sending(enabled: bool = True) -> Any:
    settings = _ops_browser()
    return settings.model_copy(
        update={"gmail": settings.gmail.model_copy(update={"send_enabled": enabled})}
    )


def test_a_manual_email_on_a_held_message_settles_and_counts_nothing(store) -> None:
    """Writing to the client is allowed, as on any manual review, but it is inert: the message
    stays held for its decision, uncounted, unpriced, and still refuses the generic resolve."""
    seed(store)
    session, sink = _live(_sending(), store)
    counts = desk(session)
    session.send_manual_email(RID, by=WHO, subject="Re: your message", body="Could you confirm?")
    request = session.requests[RID]
    assert [m.to_address for m in sink.sent] == ["client@example.com"]  # the client, once
    assert request.state is RequestState.MANUAL_REVIEW and not request.rate_job_id
    assert request.reconciliation is None and request.intent_confirmation is None
    assert desk(session) == counts
    assert request_detail(session, request)["intent_decision_open"] is True
    assert {e.event for e in session.audit.events} & {
        AuditEventType.REQUEST_RECONCILED,
        AuditEventType.MANUAL_REVIEW_RESOLVED,
    } == set()
    with pytest.raises(LiveSequenceError, match=ONLY):
        session.resolve_manual_review(RID, by=WHO)
    confirm(session)  # the decision is still the person's to take, at the new revision
    assert desk(session)["received"] == counts["received"] + 1


def test_a_manual_email_is_refused_while_sending_is_disabled(store) -> None:
    seed(store)
    session, sink = _live(_sending(enabled=False), store)  # production's setting
    with pytest.raises(LiveSequenceError, match="disabled"):
        session.send_manual_email(RID, by=WHO, subject="Re: x", body="Hello")
    assert not sink.sent and session.requests[RID].final_reply_text is None


def test_a_manual_email_goes_only_to_the_requests_own_client(store) -> None:
    seed(store)
    session, sink = _live(_sending(), store)
    sent = _post(
        session,
        "manual-review/send-email",
        {
            "request_id": RID,
            "by": WHO,
            "subject": "Re: x",
            "body": "Hello",
            "to": "attacker@evil.example",
        },
        WHO,
        slot="f",
    )
    assert sent[-1][1] == 200
    assert [m.to_address for m in sink.sent] == ["client@example.com"]  # the body's "to" ignored
    other = _post(
        session, "manual-review/send-email", {"request_id": RID, "by": WHO}, WHO, slot="g"
    )
    assert other == [({"error": "unauthorized"}, 403)] and len(sink.sent) == 1

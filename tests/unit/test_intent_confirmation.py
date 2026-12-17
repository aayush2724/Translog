# ruff: noqa: F811
"""A person confirms a held message is a genuine enquiry: counted once, no outcome claimed.

The persistence tests run against a real, disposable Redis (skipped without one; CI has it).
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tests.unit.test_active_exit_paths import _live
from tests.unit.test_backlog_reconciliation import store  # noqa: F401
from tests.unit.test_redis_store import _request, _thread
from tests.unit.test_reply_gate_and_extraction_isolation import _ops_browser

from translog_quote.domain.conversation.reconciliation import Reconciliation
from translog_quote.domain.workflow import RequestState
from translog_quote.interface.web import server
from translog_quote.interface.web.live_serialize import add_to_desk_counts, empty_desk_counts
from translog_quote.interface.web.live_session import LiveSequenceError

RID = "f:held"
NOTE = "Quotation intent or original conversation requires review: details unclear."


def seed(store: Any, rid: str = RID, *, note: bool = True) -> None:
    store.save_request(
        _request(
            rid,
            state=RequestState.MANUAL_REVIEW,
            manual_review_notes=(NOTE,) if note else ("Rates unavailable.",),
        )
    )
    store.save_thread(_thread(rid, "<held@x>"))


def desk(session: Any) -> dict[str, int]:
    counts = empty_desk_counts()
    for request in session.requests.values():
        add_to_desk_counts(counts, request, {})
    return {k: counts[k] for k in ("received", "pending", "quoted", "closed")}


def confirm(session: Any, rid: str = RID, by: str = "sam@example.test") -> None:
    session.confirm_enquiry(rid, by=by, expected_revision=session.reconciliation_revision(rid))


def test_a_held_message_is_not_counted_until_confirmed(store) -> None:
    seed(store)
    session, _ = _live(_ops_browser(), store)
    assert desk(session) == {"received": 0, "pending": 0, "quoted": 0, "closed": 0}


def test_confirmation_counts_it_once_as_pending_and_claims_no_outcome(store) -> None:
    seed(store)
    session, sink = _live(_ops_browser(), store)
    confirm(session)
    assert desk(session) == {"received": 1, "pending": 1, "quoted": 0, "closed": 0}
    request = session.requests[RID]
    assert request.state is RequestState.MANUAL_REVIEW and not request.final_reply_text
    assert request.intent_confirmation is not None and request.intent_confirmation.by == (
        "sam@example.test"
    )
    assert not sink.sent


def test_the_confirmation_survives_a_restart(store) -> None:
    seed(store)
    session, _ = _live(_ops_browser(), store)
    confirm(session)
    restored, _ = _live(_ops_browser(), store)
    assert desk(restored) == {"received": 1, "pending": 1, "quoted": 0, "closed": 0}
    assert restored.requests[RID].intent_confirmation.at == (
        session.requests[RID].intent_confirmation.at
    )


def test_a_second_confirmation_is_refused_even_from_a_stale_session(store) -> None:
    seed(store)
    first, _ = _live(_ops_browser(), store)
    second, _ = _live(_ops_browser(), store)  # loaded before the first confirmed
    confirm(first)
    with pytest.raises(LiveSequenceError):
        confirm(first)
    with pytest.raises(LiveSequenceError):
        confirm(second, by="someone.else@example.test")
    assert len(store._client.hgetall(store._intent_key)) == 1
    assert desk(first)["received"] == 1


def test_a_stale_revision_is_refused_and_writes_nothing(store) -> None:
    seed(store)
    session, _ = _live(_ops_browser(), store)
    with pytest.raises(LiveSequenceError):
        session.confirm_enquiry(RID, by="sam@example.test", expected_revision="0" * 64)
    assert not store._client.hgetall(store._intent_key)
    assert desk(session)["received"] == 0


def test_only_a_message_awaiting_intent_review_can_be_confirmed(store) -> None:
    seed(store, note=False)
    session, _ = _live(_ops_browser(), store)
    with pytest.raises(LiveSequenceError):
        confirm(session)
    assert not store._client.hgetall(store._intent_key)


def test_the_keys_older_releases_read_are_untouched(store) -> None:
    """Rollback safety: confirmation writes only its own ledger, which older releases never read."""
    seed(store)
    session, _ = _live(_ops_browser(), store)
    names = (
        store._requests_key,
        store._threads_key,
        store._requests_key + ":reviews",
        store._requests_key + ":review-history",
        store._drafts_key,
    )
    before = [store._client.hgetall(k) for k in names] + [
        store._client.lrange(store._audit_key, 0, -1)
    ]
    confirm(session)
    after = [store._client.hgetall(k) for k in names] + [
        store._client.lrange(store._audit_key, 0, -1)
    ]
    assert before == after
    assert store.all_reconciliations() == {}


def test_a_confirmed_enquiry_can_still_be_resolved_and_stays_counted(store) -> None:
    seed(store)
    session, _ = _live(_ops_browser(), store)
    confirm(session)
    session.resolve_manual_review(RID, by="sam@example.test", note="Handled by phone")
    assert desk(session) == {"received": 1, "pending": 0, "quoted": 0, "closed": 1}
    restored, _ = _live(_ops_browser(), store)
    assert desk(restored) == {"received": 1, "pending": 0, "quoted": 0, "closed": 1}


def test_a_confirmed_enquiry_can_still_be_quoted_through_the_normal_review(store) -> None:
    seed(store)
    session, _ = _live(_ops_browser(), store)
    confirm(session)
    session.reconcile_request(
        RID,
        expected_revision=session.reconciliation_revision(RID),
        decision=Reconciliation(
            kind="manual_quotation",
            by="sam@example.test",
            at=datetime.now(UTC),
            note="Quoted by phone",
            evidence_ids=("<held@x>",),
            employee_response="USD 3/kg",
        ),
    )
    assert desk(session) == {"received": 1, "pending": 0, "quoted": 1, "closed": 0}
    restored, _ = _live(_ops_browser(), store)
    assert desk(restored) == {"received": 1, "pending": 0, "quoted": 1, "closed": 0}


# --- who may confirm: the handler -------------------------------------------------------------

KEY = "signing-key-for-tests"


def handler(username: str | None, *, slot: str | None = None):
    sent: list[tuple[dict[str, object], int]] = []
    done: list[dict[str, object]] = []
    cookie = (
        f"{server._SESSION_COOKIE}={server._mint_user_session(KEY, username)}" if username else ""
    )
    live = SimpleNamespace(confirm_enquiry=lambda rid, **kw: done.append({"id": rid, **kw}))
    stub = SimpleNamespace(
        headers={"Cookie": cookie} if cookie else {},
        _demo=SimpleNamespace(
            live=live,
            poller=None,
            lock=__import__("threading").Lock(),
            server_address=("0.0.0.0", 8080),
            session_floor=lambda _user: 0,
        ),
        _dashboard_credential=lambda: SimpleNamespace(key=KEY),
        _roster_allows=lambda _user: (
            True
        ),  # the roster check is exercised in test_roster_session_revocation
        _floor_unavailable=False,
        _session_allows=lambda user, cookie: server.DemoRequestHandler._session_allows(
            stub, user, cookie
        ),
        _send_unauthorized=lambda: server.DemoRequestHandler._send_unauthorized(stub),
        _session_slot=lambda: slot,
        _read_json=lambda: {"request_id": "g:R-1", "by": "Mallory", "expected_revision": "r"},
        _require_individual=lambda body: server.DemoRequestHandler._require_individual(stub, body),
        _live_history_scope_allows=lambda *a: True,
        _send_json=lambda payload, status=200: sent.append((payload, status)),
    )
    return stub, sent, done


def post(stub: Any) -> None:
    server.DemoRequestHandler._do_live_post(stub, "request/confirm-enquiry")


def test_the_reviewer_is_the_signed_in_individual_not_the_body() -> None:
    stub, sent, done = handler("sam@example.test")
    post(stub)
    assert done and done[0]["by"] == "sam@example.test"


def test_the_shared_token_session_cannot_confirm() -> None:
    stub, sent, done = handler(None)
    post(stub)
    assert not done and sent[0][1] == 403


def test_an_operator_cannot_confirm_another_mailboxs_request() -> None:
    stub, sent, done = handler("sam@example.test", slot="f")  # the request is g:R-1
    post(stub)
    assert not done and sent == [({"error": "unauthorized"}, 403)]

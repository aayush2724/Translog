"""M4 §12.2 conversation endpoints over HTTP, with D3 identity (§12.5).

Owner decision (2026-12-09): conversation decisions always need an individually
signed-in operator; the shared desk login is refused. While the engine is off
every endpoint refuses and nothing is read or written. With it on (forced here
with a stand-in engine), an operator acts only in their own mailbox, an admin
across mailboxes only with a reason, and every decision is attributable and
reversible.
"""

from __future__ import annotations

from typing import Any

import pytest
from tests.unit.test_admin_all_accounts_view import ROSTER, _enquiry, _signup_cookie
from tests.unit.test_admin_routes import (
    call,
    desk_cookie,
    offline,  # noqa: F401 - autouse: desk/admin tokens and an offline bootstrap
    server,  # noqa: F401 - the two-account desk
)

from translog_quote.domain.conversation.status import BusinessStatus
from translog_quote.domain.shipment import RequestSource, ShipmentRecord
from translog_quote.domain.workflow import QuotationRequest, RequestState
from translog_quote.interface.web.server import USERS_VAR, DemoServer

A = "account-a:R-GMAIL-a"
A2 = "account-a:R-GMAIL-a2"
B = "account-b:R-GMAIL-b"
ROUTES = (
    "conversation/confirm",
    "conversation/reject",
    "conversation/override",
    "conversation/reverse",
    "conversation/link",
    "conversation/unlink",
    "excluded/restore",
)


class _Engine:
    """Stands in for the analyzer: only the in-memory rows the desk keeps."""

    def __init__(self) -> None:
        self.rows: dict[str, Any] = {}


def _seed(desk: DemoServer, *, engine: bool) -> None:
    for account, rids in (("account-a", (A, A2)), ("account-b", (B,))):
        session = desk.live.sessions[account]
        for rid in rids:
            session.requests[rid] = _enquiry(rid)
            session._durable.save_request(
                QuotationRequest(
                    request_id=rid,
                    state=RequestState.EXTRACTED,
                    record=ShipmentRecord(request_id=rid, source=RequestSource.EMAIL),
                    client_address="client@example.com",
                )
            )
        if engine:
            session._engine = _Engine()


def _ledger(desk: DemoServer) -> list[Any]:
    return [d for session in desk.live.sessions.values() for d in session._durable.ci_decisions()]


def _status(desk: DemoServer, rid: str) -> Any:
    return desk.live._owner(rid)._durable.ci_status(rid)


@pytest.fixture
def desk(server: DemoServer, monkeypatch: pytest.MonkeyPatch) -> DemoServer:  # noqa: F811
    monkeypatch.setenv(USERS_VAR, ROSTER)  # opa: account-a; boss: admin, account-b
    server.invalidate_roster_cache()
    return server


def _override(rid: str, **extra: Any) -> dict[str, Any]:
    return {
        "request_id": rid,
        "to_status": "DECLINED",
        "owner": "none",
        "note": "Customer declined by phone.",
        "reason_category": "phone",
        "expected_version": 0,
        **extra,
    }


@pytest.mark.parametrize("route", ROUTES)
def test_the_shared_desk_login_is_always_refused(desk: DemoServer, route: str) -> None:
    _seed(desk, engine=True)
    status, payload, _ = call(
        desk, "POST", f"/api/live/{route}", _override(A), cookie=desk_cookie(desk)
    )
    assert status == 401 and "own sign-in" in payload["error"]
    assert _ledger(desk) == []


@pytest.mark.parametrize("route", ROUTES)
def test_with_the_engine_off_every_route_refuses_and_changes_nothing(
    desk: DemoServer, route: str
) -> None:
    _seed(desk, engine=False)
    cookie = _signup_cookie(desk, "opa@example.com")
    before = {rid: r.state for rid, r in desk.live.requests.items()}
    status, payload, _ = call(desk, "POST", f"/api/live/{route}", _override(A), cookie=cookie)
    assert status == 409 and "engine is off" in payload["error"]
    assert _ledger(desk) == [] and _status(desk, A) is None
    assert {rid: r.state for rid, r in desk.live.requests.items()} == before


def test_an_operator_cannot_decide_in_another_mailbox(desk: DemoServer) -> None:
    _seed(desk, engine=True)
    cookie = _signup_cookie(desk, "opa@example.com")
    status, _, _ = call(
        desk, "POST", "/api/live/conversation/override", _override(B), cookie=cookie
    )
    assert status == 403 and _ledger(desk) == []


def test_by_must_be_the_signed_in_operator(desk: DemoServer) -> None:
    _seed(desk, engine=True)
    cookie = _signup_cookie(desk, "opa@example.com")
    status, _, _ = call(
        desk,
        "POST",
        "/api/live/conversation/override",
        _override(A, by="someone-else@example.com"),
        cookie=cookie,
    )
    assert status == 403 and _ledger(desk) == []


def test_an_operator_override_is_attributed_and_reversible(desk: DemoServer) -> None:
    _seed(desk, engine=True)
    cookie = _signup_cookie(desk, "opa@example.com")
    status, payload, _ = call(
        desk, "POST", "/api/live/conversation/override", _override(A), cookie=cookie
    )
    assert status == 200, payload
    (decision,) = _ledger(desk)
    assert decision.level == "human" and decision.by == "opa@example.com"
    assert decision.facts["actor_slot"] == "account-a"
    assert decision.facts["actor_role"] == "employee"
    assert decision.facts["cross_mailbox"] is False
    assert decision.note and decision.category == "override:phone"
    assert _status(desk, A).status is BusinessStatus.DECLINED
    # A stale version is refused and writes nothing.
    status, _, _ = call(
        desk, "POST", "/api/live/conversation/override", _override(A), cookie=cookie
    )
    assert status == 409 and len(_ledger(desk)) == 1
    status, _, _ = call(
        desk,
        "POST",
        "/api/live/conversation/reverse",
        {
            "decision_id": decision.decision_id,
            "note": "Wrong customer.",
            "expected_version": 1,
        },
        cookie=cookie,
    )
    assert status == 200
    row = _status(desk, A)
    assert row.status is not BusinessStatus.DECLINED and row.owner == "us"
    assert _ledger(desk)[-1].supersedes == decision.decision_id or any(
        d.supersedes == decision.decision_id for d in _ledger(desk)
    )


def test_an_admin_needs_a_reason_to_correct_another_mailbox(desk: DemoServer) -> None:
    _seed(desk, engine=True)
    cookie = _signup_cookie(desk, "boss@example.com")  # admin, slot account-b
    status, _, _ = call(
        desk, "POST", "/api/live/conversation/override", _override(A, note=""), cookie=cookie
    )
    assert status == 403 and _ledger(desk) == []
    status, payload, _ = call(
        desk,
        "POST",
        "/api/live/conversation/override",
        _override(A, reason="Operator on leave; customer called me."),
        cookie=cookie,
    )
    assert status == 200, payload
    (decision,) = _ledger(desk)
    assert decision.facts["actor_role"] == "admin"
    assert decision.facts["cross_mailbox"] is True
    assert decision.facts["request_slot"] == "account-a"
    assert decision.facts["reason"].startswith("Operator on leave")


def test_the_desk_body_works_for_an_operator_and_a_cross_mailbox_admin(desk: DemoServer) -> None:
    """The exact body live.js posts: no ``by`` (the sign-in is the identity)
    and one note, which is also the reason for a cross-mailbox correction."""
    _seed(desk, engine=True)
    ui_body = {"request_id": A, "note": "Customer declined by phone.", "expected_version": 0}
    operator = _signup_cookie(desk, "opa@example.com")
    status, payload, _ = call(
        desk,
        "POST",
        "/api/live/conversation/override",
        {**ui_body, "to_status": "DECLINED", "owner": "none", "reason_category": "phone"},
        cookie=operator,
    )
    assert status == 200, payload
    (first,) = _ledger(desk)
    assert first.by == "opa@example.com" and first.facts["cross_mailbox"] is False
    admin = _signup_cookie(desk, "boss@example.com")
    status, payload, _ = call(
        desk,
        "POST",
        "/api/live/conversation/reverse",
        {
            "request_id": A,
            "decision_id": first.decision_id,
            "note": "Wrong customer.",
            "expected_version": 1,
        },
        cookie=admin,
    )
    assert status == 200, payload
    second = _ledger(desk)[-1]
    assert second.by == "boss@example.com"
    assert second.facts["cross_mailbox"] is True and second.facts["actor_role"] == "admin"
    assert second.facts["reason"] == "Wrong customer."


def test_restore_and_its_reversal(desk: DemoServer) -> None:
    from translog_quote.domain.conversation.reconciliation import Reconciliation

    _seed(desk, engine=True)
    owner = desk.live._owner(A)
    # A legacy "not a quotation" review, so routing is blocked to begin with.
    owner.requests[A].reconciliation = Reconciliation(
        kind="non_quotation",
        by="Ana",
        at=owner._clock.now(),
        note="A newsletter.",
        evidence_ids=("<m@x>",),
    )
    owner._router.non_quotation_ids.add(A)
    cookie = _signup_cookie(desk, "opa@example.com")
    call(
        desk,
        "POST",
        "/api/live/conversation/override",
        _override(A, to_status="EXCLUDED", reason_category="newsletter"),
        cookie=cookie,
    )
    status, payload, _ = call(
        desk,
        "POST",
        "/api/live/excluded/restore",
        {"request_id": A, "note": "It is an enquiry.", "expected_version": 1},
        cookie=cookie,
    )
    assert status == 200, payload
    restored = _ledger(desk)[-1]
    assert _status(desk, A).status is BusinessStatus.NEW and restored.category == "restore"
    assert A not in owner._router.non_quotation_ids  # routes as an enquiry again
    status, _, _ = call(
        desk,
        "POST",
        "/api/live/conversation/reverse",
        {"decision_id": restored.decision_id, "note": "Was right.", "expected_version": 2},
        cookie=cookie,
    )
    assert status == 200 and _status(desk, A).status is BusinessStatus.EXCLUDED
    assert A in owner._router.non_quotation_ids  # the reversal re-blocks routing
    # Restoring what is not excluded is refused.
    status, _, _ = call(
        desk,
        "POST",
        "/api/live/excluded/restore",
        {"request_id": A2, "note": "x", "expected_version": 0},
        cookie=cookie,
    )
    assert status == 409


def test_link_and_unlink(desk: DemoServer) -> None:
    _seed(desk, engine=True)
    cookie = _signup_cookie(desk, "opa@example.com")
    status, payload, _ = call(
        desk,
        "POST",
        "/api/live/conversation/link",
        {
            "request_id": A2,
            "canonical_request_id": A,
            "note": "Same shipment.",
            "expected_version": 0,
        },
        cookie=cookie,
    )
    assert status == 200, payload
    assert _status(desk, A2).status is BusinessStatus.LINKED
    assert _status(desk, A2).canonical_request_id == A
    for target in (B, A2):  # another mailbox; itself
        status, _, _ = call(
            desk,
            "POST",
            "/api/live/conversation/link",
            {"request_id": A, "canonical_request_id": target, "note": "x", "expected_version": 0},
            cookie=cookie,
        )
        assert status == 409, target
    status, _, _ = call(
        desk,
        "POST",
        "/api/live/conversation/unlink",
        {"request_id": A2, "note": "Separate shipment.", "expected_version": 1},
        cookie=cookie,
    )
    assert status == 200
    row = _status(desk, A2)
    assert row.status is not BusinessStatus.LINKED and row.canonical_request_id is None


def test_an_unknown_suggestion_is_refused_without_a_write(desk: DemoServer) -> None:
    _seed(desk, engine=True)
    cookie = _signup_cookie(desk, "opa@example.com")
    for route in ("conversation/confirm", "conversation/reject"):
        status, _, _ = call(
            desk,
            "POST",
            f"/api/live/{route}",
            {"suggestion_id": "nope", "note": "x", "expected_version": 0},
            cookie=cookie,
        )
        assert status == 409
    assert _ledger(desk) == []


def test_mark_as_unresolved_reverses_a_closing_decision(desk: DemoServer) -> None:
    """The desk offers Mark as unresolved for a decision that closed the
    request; posting the reversal brings it back to Pending, attributed."""
    _seed(desk, engine=True)
    cookie = _signup_cookie(desk, "opa@example.com")
    status, payload, _ = call(
        desk, "POST", "/api/live/conversation/override", _override(A), cookie=cookie
    )
    assert status == 200, payload
    closing = _ledger(desk)[-1]
    entry = payload["business"]["statuses"][A]
    assert entry["closure"] == closing.decision_id
    status, payload, _ = call(
        desk,
        "POST",
        "/api/live/conversation/reverse",
        {
            "request_id": A,
            "decision_id": entry["closure"],
            "note": "The customer is still deciding.",
            "expected_version": entry["version"],
        },
        cookie=cookie,
    )
    assert status == 200, payload
    assert payload["business"]["statuses"][A]["closure"] is None
    row = next(r for r in payload["requests"] if r["request_id"] == A)
    assert row["stage"] == "pending"
    assert _ledger(desk)[-1].by == "opa@example.com"


def test_excluded_correspondence_pages_through_the_existing_archive(desk: DemoServer) -> None:
    _seed(desk, engine=True)
    cookie = _signup_cookie(desk, "opa@example.com")
    status, payload, _ = call(
        desk,
        "POST",
        "/api/live/conversation/override",
        _override(A, to_status="EXCLUDED", reason_category="newsletter"),
        cookie=cookie,
    )
    assert status == 200, payload
    assert payload["counts"]["received"] == 1  # A2 only: excluded is not an enquiry
    status, archive, _ = call(
        desk, "GET", "/api/live/archive?outcome=non_quotation&limit=1", cookie=cookie
    )
    assert status == 200
    assert archive["total"] == 1 and [i["request_id"] for i in archive["items"]] == [A]

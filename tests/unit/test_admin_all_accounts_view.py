"""The admin desk scope over HTTP — the convergence of the admin-role work.

A ``role=admin`` operator (TRANSLOG_USERS) reads only their OWN mailbox on the
live desk — its tiles, pending list and completed list — exactly like a normal
operator, so an admin is never handed another mailbox's pending to action and
``received = pending + quoted + closed`` holds per slot. The all-accounts
oversight is not lost: the archive still spans every mailbox for an admin, and
the handler column stays populated. A normal operator reads only their own slot
and no handler column. The roster-parse and snapshot-dedup unit tests do not
exercise the live path from a signed-in cookie through ``_is_admin_session`` to
the ``show_handler`` / ``account_filter`` the snapshot is built with — this does.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from tests.unit.test_admin_routes import (
    ENV_ADMIN,
    _cookie,
    call,
    offline,  # noqa: F401 - autouse fixture sets the desk/admin tokens and stubs bootstrap
    server,  # noqa: F401 - the two-account MultiAccountSession server fixture
)

from translog_quote.domain.shipment import RequestSource, ShipmentRecord
from translog_quote.domain.validation import ValidationResult
from translog_quote.domain.workflow import RequestState
from translog_quote.interface.web.live_poller import _make_frozen
from translog_quote.interface.web.live_session import LiveRequest
from translog_quote.interface.web.server import USERS_VAR, DemoServer
from translog_quote.pipeline.audit import AuditEvent, AuditEventType

GOOD_PASSWORD = "a-long-enough-pass"  # noqa: S105 - test value, clears the length floor
#: translogdemo-shaped admin (its own slot + role) and a plain operator.
ROSTER = (
    '{"boss@example.com": {"slot": "account-b", "role": "admin"}, '
    '"opa@example.com": {"slot": "account-a"}}'
)


def _enquiry(request_id: str) -> LiveRequest:
    """A request that looks like an enquiry (has shipment fields), so it counts."""
    return LiveRequest(
        request_id=request_id,
        client_address="client@example.com",
        state=RequestState.EXTRACTED,
        record=ShipmentRecord(
            request_id=request_id, source=RequestSource.EMAIL, origin="BLR", destination="DXB"
        ),
        validation=ValidationResult(),
    )


def _seed_two_accounts_with_a_handler(server: DemoServer) -> None:  # noqa: F811
    """One enquiry in each mailbox, each handled by a named operator, so the
    all-accounts totals carry both accounts and a populated handler column."""
    desk = server.live
    for account in ("account-a", "account-b"):
        request_id = f"{account}:R-GMAIL-{account[-1]}"
        desk.sessions[account].requests[request_id] = _enquiry(request_id)
        desk.sessions[account].audit.record(
            AuditEvent(
                request_id=request_id,
                event=AuditEventType.APPROVAL_DECIDED,
                at=datetime(2026, 11, 20, tzinfo=UTC),
                detail={"by": f"Operator {account[-1].upper()}"},
            )
        )


def _signup_cookie(server: DemoServer, email: str) -> str:  # noqa: F811
    status, payload, set_cookie = call(
        server, "POST", "/signup", {"username": email, "password": GOOD_PASSWORD}
    )
    assert status == 200, f"signup for {email} failed ({status}): {payload}"
    return _cookie(set_cookie)


def test_admin_desk_is_own_slot_while_the_archive_sees_every_mailbox(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, ROSTER)
    server.invalidate_roster_cache()
    _seed_two_accounts_with_a_handler(server)

    cookie = _signup_cookie(server, "boss@example.com")
    status, payload, _ = call(server, "GET", "/api/live/state", cookie=cookie)

    assert status == 200
    assert payload["is_admin"] is True
    # The live desk is scoped to the admin's OWN slot (account-b): only its own
    # enquiry is counted and listed, so the admin is never handed another
    # mailbox's pending to action, and received = pending + quoted + closed holds
    # per slot.
    assert payload["counts"]["received"] == 1
    assert {row["account"] for row in payload["requests"]} == {"account-b"}
    # The handler column is still populated for an admin — but only for the
    # mailbox the desk shows.
    assert payload["counts"]["handler"] == {"Operator B": 1}

    # The all-accounts oversight is not lost: the archive still spans every
    # mailbox for an admin.
    status, payload, _ = call(server, "GET", "/api/live/archive", cookie=cookie)
    assert status == 200
    assert payload["total"] == 2
    assert {row["account"] for row in payload["items"]} == {"account-a", "account-b"}


def test_a_normal_operator_reads_only_their_slot_and_no_handler_column(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, ROSTER)
    server.invalidate_roster_cache()
    _seed_two_accounts_with_a_handler(server)

    cookie = _signup_cookie(server, "opa@example.com")
    status, payload, _ = call(server, "GET", "/api/live/state", cookie=cookie)

    assert status == 200
    assert payload["is_admin"] is False
    # Scoped to account-a only — the other mailbox's enquiry is not counted…
    assert payload["counts"]["received"] == 1
    assert {row["account"] for row in payload["requests"]} == {"account-a"}
    # …and the handler column is cleared, so the facet never shows on the desk.
    assert payload["counts"]["handler"] == {}
    assert "admin_summary" not in payload

    status, archive, _ = call(server, "GET", "/api/live/archive?account=account-b", cookie=cookie)
    assert status == 200
    assert archive["total"] == 0


def test_maintenance_login_keeps_existing_roles_and_blocks_workflow_writes(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, ROSTER)
    _seed_two_accounts_with_a_handler(server)
    for name in ("opa@example.com", "boss@example.com"):
        _signup_cookie(server, name)
    server.maintenance_read_only = True

    missing = server.live.sessions.pop("account-b")
    status, _, header = call(
        server, "POST", "/login", {"username": "boss@example.com", "password": GOOD_PASSWORD}
    )
    assert status == 200
    for path in ("/api/live/state", "/api/live/archive"):
        status, result, _ = call(server, "GET", path, cookie=_cookie(header))
        assert status == 503 and result["mailbox_unavailable"] is True
        assert "counts" not in result and "items" not in result
    server.live.sessions["account-b"] = missing

    assert call(server, "GET", "/api/live/state")[0] == 401
    for name, expected_slot, allowed_archive in (
        ("opa@example.com", "account-a", {"account-a"}),
        ("boss@example.com", "account-b", {"account-a", "account-b"}),
    ):
        login = {"username": name, "password": GOOD_PASSWORD}
        assert call(server, "POST", "/login", login, content_type="text/plain")[0] == 403
        status, _, header = call(server, "POST", "/login", login)
        assert status == 200
        cookie = _cookie(header)
        status, payload, _ = call(server, "GET", "/api/live/state", cookie=cookie)
        assert status == 200
        assert {row["account"] for row in payload["requests"]} == {expected_slot}
        status, archive, _ = call(server, "GET", "/api/live/archive", cookie=cookie)
        assert status == 200
        assert {row["account"] for row in archive["items"]} == allowed_archive
        assert call(server, "GET", "/api/admin/state", cookie=cookie)[0] == 401
        page = call(server, "GET", "/", cookie=cookie)
        assert page[0] == 200 and "email delivery are paused" in page[1]["raw"]
        assert call(server, "POST", "/api/live/automation/resume", {}, cookie=cookie)[0] == 503
        status, _, header = call(server, "POST", "/logout", {}, cookie=cookie)
        assert status == 200 and "Max-Age=0" in (header or "")

    assert call(server, "POST", "/login", {"password": "invalid"})[0] == 401
    assert call(server, "POST", "/admin/login", {"password": "invalid"})[0] == 401
    status, _, header = call(server, "POST", "/admin/login", {"password": ENV_ADMIN})
    assert status == 200
    admin = _cookie(header)
    assert call(server, "GET", "/api/live/state", cookie=admin)[0] == 401
    for path in ("/api/admin/state", "/api/admin/users", "/api/admin/handlers"):
        assert call(server, "GET", path, cookie=admin)[0] == 200
    page = call(server, "GET", "/admin", cookie=admin)
    assert page[0] == 200 and "email delivery are paused" in page[1]["raw"]
    for path in (
        "/signup",
        "/api/admin/secrets/rotate",
        "/api/admin/users/add",
        "/api/admin/users/reset",
        "/api/admin/mailboxes/invite",
        "/onboard/start",
        "/api/live/clarification/approve",
        "/api/live/quotation/decide",
        "/api/live/manual-review/send-email",
    ):
        assert call(server, "POST", path, {}, cookie=admin)[0] == 503
    status, _, header = call(server, "POST", "/admin/logout", {}, cookie=admin)
    assert status == 200 and "Max-Age=0" in (header or "")


@pytest.mark.parametrize("frozen", [False, True])
def test_admin_mailbox_summary_reconciles_with_the_archive(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    frozen: bool,
) -> None:
    monkeypatch.setenv(USERS_VAR, ROSTER)
    server.invalidate_roster_cache()
    _seed_two_accounts_with_a_handler(server)
    desk = server.live
    for account in ("account-a", "account-b"):
        request_id = f"{account}:R-SETTLED"
        request = _enquiry(request_id)
        request.state = RequestState.CLOSED_NO_RATES
        desk.sessions[account].requests[request_id] = request
    pending_id = "account-a:R-UNSTAMPED"
    desk.sessions["account-a"].requests[pending_id] = _enquiry(pending_id)

    cookie = _signup_cookie(server, "boss@example.com")
    with monkeypatch.context() as patch:
        if frozen:
            patch.setattr(server, "poller", SimpleNamespace(frozen_session=_make_frozen(desk)))
        status, payload, _ = call(server, "GET", "/api/live/state", cookie=cookie)

    assert status == 200
    summary = payload["admin_summary"]
    assert summary == {
        "mailboxes": [
            {
                "account": "account-a",
                "mailbox": "account-a@example.com",
                "completed": 1,
                "pending": 2,
            },
            {
                "account": "account-b",
                "mailbox": "account-b@example.com",
                "completed": 1,
                "pending": 1,
            },
        ],
        "totals": {"completed": 2, "pending": 3},
    }
    assert payload["counts"]["pending"] == summary["mailboxes"][1]["pending"]

    for stage in ("completed", "pending"):
        status, archive, _ = call(server, "GET", f"/api/live/archive?stage={stage}", cookie=cookie)
        assert status == 200
        assert archive["total"] == summary["totals"][stage]

    status, archive, _ = call(
        server, "GET", "/api/live/archive?stage=completed&account=account-b", cookie=cookie
    )
    assert status == 200
    assert archive["total"] == 1
    assert [row["request_id"] for row in archive["items"]] == ["account-b:R-SETTLED"]


def test_marking_another_mailboxs_request_unresolved_is_refused(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, ROSTER)
    server.invalidate_roster_cache()
    _seed_two_accounts_with_a_handler(server)
    other = "account-b:R-GMAIL-b"
    server.live.sessions["account-b"].requests[other].state = RequestState.QUOTATION_SENT
    cookie = _signup_cookie(server, "opa@example.com")  # account-a only

    status, payload, _ = call(
        server,
        "POST",
        "/api/live/request/mark-unresolved",
        {"request_id": other, "by": "Op A", "reason": "not mine", "confirm": True},
        cookie=cookie,
    )
    assert status == 403
    assert not any("~r" in rid for rid in server.live.sessions["account-b"].requests)


def test_the_admin_archive_offers_mark_unresolved_only_on_their_own_mailbox(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The admin archive spans every mailbox, but actions are authorized against
    the admin's own slot: a button that can only answer 403 is not offered."""
    monkeypatch.setenv(USERS_VAR, ROSTER)
    server.invalidate_roster_cache()
    _seed_two_accounts_with_a_handler(server)
    for account in ("account-a", "account-b"):
        request = server.live.sessions[account].requests[f"{account}:R-GMAIL-{account[-1]}"]
        request.state = RequestState.QUOTATION_SENT
    cookie = _signup_cookie(server, "boss@example.com")  # admin, slot account-b

    status, archive, _ = call(server, "GET", "/api/live/archive?stage=completed", cookie=cookie)
    assert status == 200
    offered = {row["request_id"]: row["can_mark_unresolved"] for row in archive["items"]}
    assert offered == {"account-a:R-GMAIL-a": False, "account-b:R-GMAIL-b": True}

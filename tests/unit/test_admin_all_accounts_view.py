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
from typing import TYPE_CHECKING

from tests.unit.test_admin_routes import (
    _cookie,
    call,
    offline,  # noqa: F401 - autouse fixture sets the desk/admin tokens and stubs bootstrap
    server,  # noqa: F401 - the two-account MultiAccountSession server fixture
)

from translog_quote.domain.shipment import RequestSource, ShipmentRecord
from translog_quote.domain.validation import ValidationResult
from translog_quote.domain.workflow import RequestState
from translog_quote.interface.web.live_session import LiveRequest
from translog_quote.interface.web.server import USERS_VAR
from translog_quote.pipeline.audit import AuditEvent, AuditEventType

if TYPE_CHECKING:
    import pytest

    from translog_quote.interface.web.server import DemoServer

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
    # A normal operator's desk carries no cross-account admin summary.
    assert "admin_summary" not in payload


def _settle_handled_by(server: DemoServer, account: str, request_id: str, by: str) -> None:  # noqa: F811
    """A completed enquiry whose last operator action names ``by`` — so it lands
    in that person's Completed column, the headline the user asked for."""
    req = _enquiry(request_id)
    req.state = RequestState.QUOTATION_SENT
    server.live.sessions[account].requests[request_id] = req
    server.live.sessions[account].audit.record(
        AuditEvent(
            request_id=request_id,
            event=AuditEventType.APPROVAL_DECIDED,
            at=datetime(2026, 11, 21, tzinfo=UTC),
            detail={"by": by},
        )
    )


def test_the_admin_desk_carries_the_per_handler_summary(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, ROSTER)
    server.invalidate_roster_cache()
    # The seed gives each mailbox one pending enquiry, each last acted on by a
    # named operator ("Operator A" in account-a, "Operator B" in account-b).
    _seed_two_accounts_with_a_handler(server)
    # Operator A also completed one in account-a: they get a completed AND a pending.
    _settle_handled_by(server, "account-a", "account-a:R-DONE-a", "Operator A")

    cookie = _signup_cookie(server, "boss@example.com")
    status, payload, _ = call(server, "GET", "/api/live/state", cookie=cookie)

    assert status == 200
    assert payload["is_admin"] is True

    summary = payload["admin_summary"]
    # One row per person, keyed by the last operator to act, pooled across mailboxes.
    by_handler = {h["handler"]: h for h in summary["handlers"]}
    assert by_handler["Operator A"] == {"handler": "Operator A", "completed": 1, "pending": 1}
    assert by_handler["Operator B"] == {"handler": "Operator B", "completed": 0, "pending": 1}
    # The totals sum both columns across every mailbox.
    assert summary["totals"] == {"completed": 1, "pending": 2}

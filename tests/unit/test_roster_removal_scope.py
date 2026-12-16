"""An operator dropped from the roster while their cookie is still valid.

Synthetic fixtures only. What must hold: the leftover session resolves to no
mailbox, so it reads no request data and cannot act on, preview or open the
original of any request, its own former mailbox included. (Actions that name no
request, such as `poll` and the desk-wide automation pause, are not slot-scoped
and are out of scope here; see docs/releases/live-state-egress.md.)
"""

from __future__ import annotations

import pytest
from tests.unit.test_admin_all_accounts_view import (
    ROSTER,
    _seed_two_accounts_with_a_handler,
    _signup_cookie,
)
from tests.unit.test_admin_routes import (
    call,
    offline,  # noqa: F401 - autouse fixture sets the desk/admin tokens and stubs bootstrap
    server,  # noqa: F401 - the two-account MultiAccountSession server fixture
)

from translog_quote.interface.web.server import _LIVE_ACTIONS, USERS_VAR, DemoServer

FORMER = "account-a:R-GMAIL-a"
OTHER = "account-b:R-GMAIL-b"


@pytest.fixture
def removed(server: DemoServer, monkeypatch: pytest.MonkeyPatch) -> tuple[DemoServer, str]:  # noqa: F811
    monkeypatch.setenv(USERS_VAR, ROSTER)
    server.invalidate_roster_cache()
    _seed_two_accounts_with_a_handler(server)
    cookie = _signup_cookie(server, "opa@example.com")
    monkeypatch.setenv(USERS_VAR, '{"boss@example.com": {"slot": "account-b", "role": "admin"}}')
    server.invalidate_roster_cache()
    return server, cookie


def test_removed_operator_reads_no_request_data(removed: tuple[DemoServer, str]) -> None:
    desk, cookie = removed
    status, state, _ = call(desk, "GET", "/api/live/state", cookie=cookie)
    assert status == 200
    assert state["counts"]["received"] == 0
    assert state["requests"] == []
    for query in ("", "?account=account-a", "?account=account-b"):
        status, archive, _ = call(desk, "GET", f"/api/live/archive{query}", cookie=cookie)
        assert status == 200
        assert archive["total"] == 0


@pytest.mark.parametrize("request_id", [FORMER, OTHER])
def test_removed_operator_cannot_open_or_preview_a_request(
    removed: tuple[DemoServer, str], request_id: str
) -> None:
    desk, cookie = removed
    assert call(desk, "GET", f"/api/live/original?request_id={request_id}", cookie=cookie)[0] == 403
    body = {"request_id": request_id}
    assert call(desk, "POST", "/api/live/quotation/preview", body, cookie=cookie)[0] == 403


@pytest.mark.parametrize("request_id", [FORMER, OTHER])
def test_removed_operator_cannot_act_on_any_request(
    removed: tuple[DemoServer, str], request_id: str
) -> None:
    desk, cookie = removed
    for name in _LIVE_ACTIONS:
        body = {"by": "Removed Person", "request_id": request_id, "reason": "synthetic"}
        status, _, _ = call(desk, "POST", f"/api/live/{name}", body, cookie=cookie)
        assert status == 403, f"{name} on {request_id} returned {status}"

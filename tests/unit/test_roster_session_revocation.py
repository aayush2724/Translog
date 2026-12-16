"""Sessions follow the CURRENT roster, not the cookie.

An operator removed from the roster must lose every protected API at once, even
though their stateless cookie is still validly signed and unexpired. Active
operators, administrators, the shared dashboard-token session and mailbox scope
are unchanged. Synthetic fixtures only; no mailbox, Redis or Railway is touched.
"""

from __future__ import annotations

import pytest
from tests.unit.test_admin_all_accounts_view import (
    ROSTER,
    _seed_two_accounts_with_a_handler,
    _signup_cookie,
)
from tests.unit.test_admin_console import ENV_DESK
from tests.unit.test_admin_routes import (
    _cookie,
    call,
    offline,  # noqa: F401 - autouse fixture sets the desk/admin tokens and stubs bootstrap
    server,  # noqa: F401 - the two-account MultiAccountSession server fixture
)

from translog_quote.interface.web.server import (
    _LIVE_ACTIONS,
    SHARED_LOGIN_OFF_VAR,
    USERS_VAR,
    DemoServer,
)

OWN = "account-a:R-GMAIL-a"  # opa's mailbox
OTHER = "account-b:R-GMAIL-b"
REMOVED_ROSTER = '{"boss@example.com": {"slot": "account-b", "role": "admin"}}'
REQUEST_SPECIFIC = sorted(set(_LIVE_ACTIONS) - {"poll", "automation/pause", "automation/resume"})


def _set_roster(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    monkeypatch.setenv(USERS_VAR, value)
    server.invalidate_roster_cache()


@pytest.fixture
def desk(server: DemoServer, monkeypatch: pytest.MonkeyPatch) -> DemoServer:  # noqa: F811
    _set_roster(server, monkeypatch, ROSTER)
    _seed_two_accounts_with_a_handler(server)
    return server


def _all_protected_requests(cookie: str) -> list[tuple[str, str, dict[str, object] | None]]:
    """Every protected read and every live action, request-specific or not."""
    out: list[tuple[str, str, dict[str, object] | None]] = [
        ("GET", "/api/live/state", None),
        ("GET", f"/api/live/state?request_id={OWN}", None),
        ("GET", "/api/live/archive", None),
        ("GET", "/api/live/archive?account=account-a", None),
        ("GET", f"/api/live/original?request_id={OWN}", None),
        ("GET", "/api/state", None),
        ("POST", "/api/live/quotation/preview", {"request_id": OWN}),
    ]
    for name in sorted(_LIVE_ACTIONS):
        for request_id in (OWN, OTHER, None):
            body: dict[str, object] = {"by": "Removed Person", "reason": "synthetic"}
            if request_id:
                body["request_id"] = request_id
            out.append(("POST", f"/api/live/{name}", body))
    return out


def test_every_live_action_is_covered() -> None:
    assert len(REQUEST_SPECIFIC) == 14
    assert {"poll", "automation/pause", "automation/resume"} <= set(_LIVE_ACTIONS)
    assert len(_LIVE_ACTIONS) == 17


def test_removed_operator_is_refused_everywhere(
    desk: DemoServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    cookie = _signup_cookie(desk, "opa@example.com")
    assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 200
    _set_roster(desk, monkeypatch, REMOVED_ROSTER)
    for method, path, body in _all_protected_requests(cookie):
        status, payload, _ = call(desk, method, path, body, cookie=cookie)
        assert status == 401, f"{method} {path} {body} -> {status} {payload}"
        assert payload == {"error": "unauthorized"}


def test_removed_operator_cannot_pause_resume_or_poll(
    desk: DemoServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    cookie = _signup_cookie(desk, "opa@example.com")
    _set_roster(desk, monkeypatch, REMOVED_ROSTER)
    for name in ("poll", "automation/pause", "automation/resume"):
        status, _, _ = call(desk, "POST", f"/api/live/{name}", {"by": "Removed"}, cookie=cookie)
        assert status == 401, name
    # and the desk's automation was not left paused by anyone
    boss = _signup_cookie(desk, "boss@example.com")
    _, state, _ = call(desk, "GET", "/api/live/state", cookie=boss)
    assert state["automation"]["state"] != "paused"


def test_removal_takes_effect_on_the_next_request_and_re_adding_restores(
    desk: DemoServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    cookie = _signup_cookie(desk, "opa@example.com")
    _set_roster(desk, monkeypatch, REMOVED_ROSTER)
    assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 401
    _set_roster(desk, monkeypatch, ROSTER)
    status, state, _ = call(desk, "GET", "/api/live/state", cookie=cookie)
    assert status == 200
    assert {row["account"] for row in state["requests"]} == {"account-a"}


def test_a_roster_entry_that_lost_its_slot_is_refused_like_sign_in(
    desk: DemoServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    cookie = _signup_cookie(desk, "opa@example.com")
    _set_roster(desk, monkeypatch, '{"opa@example.com": {"slot": ""}}')
    assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 401


def test_active_operator_is_unchanged(desk: DemoServer) -> None:
    cookie = _signup_cookie(desk, "opa@example.com")
    status, state, _ = call(desk, "GET", "/api/live/state", cookie=cookie)
    assert status == 200
    assert state["is_admin"] is False
    assert {row["account"] for row in state["requests"]} == {"account-a"}
    assert call(desk, "POST", "/api/live/poll", {}, cookie=cookie)[0] == 200
    status, paused, _ = call(
        desk, "POST", "/api/live/automation/pause", {"by": "Opa", "reason": "t"}, cookie=cookie
    )
    assert status == 200
    assert paused["automation"]["state"] == "paused"
    assert call(desk, "POST", "/api/live/automation/resume", {"by": "Opa"}, cookie=cookie)[0] == 200


@pytest.mark.parametrize("name", REQUEST_SPECIFIC)
def test_active_operator_keeps_mailbox_scope_on_every_request_action(
    desk: DemoServer, name: str
) -> None:
    cookie = _signup_cookie(desk, "opa@example.com")
    body = {"by": "Opa", "reason": "synthetic"}
    # another mailbox's request: refused by scope, as before
    assert (
        call(desk, "POST", f"/api/live/{name}", {**body, "request_id": OTHER}, cookie=cookie)[0]
        == 403
    )
    # their own: passes the gate (the action itself may still say 409 on synthetic state)
    status, _, _ = call(
        desk, "POST", f"/api/live/{name}", {**body, "request_id": OWN}, cookie=cookie
    )
    assert status != 401, f"{name} -> {status}"
    if not name.startswith("ambiguous/"):
        # (ambiguous/* also needs a real ambiguous ref, so it may still say 403)
        assert status != 403, f"{name} -> {status}"


def test_administrator_is_unchanged_and_survives_another_removal(
    desk: DemoServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    boss = _signup_cookie(desk, "boss@example.com")
    opa = _signup_cookie(desk, "opa@example.com")
    _set_roster(desk, monkeypatch, REMOVED_ROSTER)
    assert call(desk, "GET", "/api/live/state", cookie=opa)[0] == 401
    status, state, _ = call(desk, "GET", "/api/live/state", cookie=boss)
    assert status == 200
    assert state["is_admin"] is True
    status, archive, _ = call(desk, "GET", "/api/live/archive", cookie=boss)
    assert status == 200
    assert {row["account"] for row in archive["items"]} == {"account-a", "account-b"}


def test_demoting_an_administrator_applies_at_once(
    desk: DemoServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    boss = _signup_cookie(desk, "boss@example.com")
    _set_roster(desk, monkeypatch, '{"boss@example.com": {"slot": "account-b"}}')
    status, state, _ = call(desk, "GET", "/api/live/state", cookie=boss)
    assert status == 200
    assert state["is_admin"] is False


def test_slot_change_rescopes_the_session_at_once(
    desk: DemoServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    cookie = _signup_cookie(desk, "opa@example.com")
    _set_roster(desk, monkeypatch, '{"opa@example.com": {"slot": "account-b"}}')
    status, state, _ = call(desk, "GET", "/api/live/state", cookie=cookie)
    assert status == 200
    assert {row["account"] for row in state["requests"]} == {"account-b"}
    assert (
        call(desk, "POST", "/api/live/clarification/close", {"request_id": OWN}, cookie=cookie)[0]
        == 403
    )


def test_shared_dashboard_session_is_not_tied_to_the_roster(
    desk: DemoServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    status, _, set_cookie = call(desk, "POST", "/login", {"password": ENV_DESK})
    assert status == 200
    shared = _cookie(set_cookie)
    _set_roster(desk, monkeypatch, REMOVED_ROSTER)
    # unchanged: the all-accounts recovery session still reads...
    status, state, _ = call(desk, "GET", "/api/live/state", cookie=shared)
    assert status == 200
    assert {row["account"] for row in state["requests"]} == {"account-a", "account-b"}
    # ...and is still refused for anything that needs an individual
    status, _, _ = call(
        desk,
        "POST",
        "/api/live/request/confirm-enquiry",
        {"request_id": OWN, "by": "x"},
        cookie=shared,
    )
    assert status == 403
    status, _, _ = call(desk, "GET", f"/api/live/original?request_id={OWN}", cookie=shared)
    assert status == 403


def test_shared_login_switch_is_unchanged(
    desk: DemoServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(SHARED_LOGIN_OFF_VAR, "true")
    assert call(desk, "POST", "/login", {"password": ENV_DESK})[0] == 401
    # a named operator still signs in, and a removed one cannot
    cookie = _signup_cookie(desk, "opa@example.com")
    assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 200
    _set_roster(desk, monkeypatch, REMOVED_ROSTER)
    assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 401
    status, _, _ = call(
        desk, "POST", "/login", {"username": "opa@example.com", "password": "a-long-enough-pass"}
    )
    assert status == 401


def test_tampered_forged_and_missing_cookies_are_still_refused(desk: DemoServer) -> None:
    cookie = _signup_cookie(desk, "opa@example.com")
    payload, signature = cookie.split("=", 1)[1].rsplit(".", 1)
    expiry = payload.split(".", 1)[0]
    # a valid signature for opa re-used under another (roster) identity
    forged = f"translog_session={expiry}.boss@example.com.{signature}"
    for bad in (forged, "translog_session=garbage", None):
        assert call(desk, "GET", "/api/live/state", cookie=bad)[0] == 401


class _MutableStore:
    """A stand-in for the dynamic roster store (email -> slot)."""

    def __init__(self) -> None:
        self.entries: dict[str, str] = {}

    def all(self) -> dict[str, str]:
        return dict(self.entries)

    def set_slot(self, email: str, slot: str) -> None:
        self.entries[email] = slot


def test_dynamic_roster_removal_applies_when_its_cache_turns_over(
    desk: DemoServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _MutableStore()
    store.entries["dyn@example.com"] = "account-a"
    desk.roster_store = store  # type: ignore[assignment]
    desk.invalidate_roster_cache()
    cookie = _signup_cookie(desk, "dyn@example.com")
    assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 200
    del store.entries["dyn@example.com"]
    # The dynamic roster is cached for at most 30 s (one Redis read per window,
    # not per request); inside that window the removal is not yet seen...
    assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 200
    # ...and the moment the cache turns over (or is invalidated) it is.
    desk.invalidate_roster_cache()
    assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 401
    store.entries["dyn@example.com"] = "account-a"
    desk.invalidate_roster_cache()
    assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 200


def test_a_failed_dynamic_roster_read_fails_closed_for_dynamic_operators(
    desk: DemoServer,
) -> None:
    class _Down(_MutableStore):
        def all(self) -> dict[str, str]:
            return {}  # the contract: reads never raise, a failure reads as empty

    store = _MutableStore()
    store.entries["dyn@example.com"] = "account-a"
    desk.roster_store = store  # type: ignore[assignment]
    desk.invalidate_roster_cache()
    cookie = _signup_cookie(desk, "dyn@example.com")
    desk.roster_store = _Down()  # type: ignore[assignment]
    desk.invalidate_roster_cache()
    assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 401
    # while a static (environment) operator is unaffected by the store being down
    opa = _signup_cookie(desk, "opa@example.com")
    assert call(desk, "GET", "/api/live/state", cookie=opa)[0] == 200

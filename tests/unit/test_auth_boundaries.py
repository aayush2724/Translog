"""Authentication boundaries around the closed signup and the session floors (synthetic).

Shared and admin cookies, route aliases, alternate methods, roster removal, malformed and
oversized cookie values, and clock edges."""

from __future__ import annotations

import hashlib
import http.client
import json
from typing import TYPE_CHECKING

import pytest
from tests.unit.seeded_login import SEED_PASSWORD, login_cookie, seed_password
from tests.unit.test_admin_routes import (
    ENV_DESK,
    admin_cookie,
    call,
    offline,  # noqa: F401 - autouse fixture: patches bootstrap, sets the tokens
    server,  # noqa: F401 - fixture
)

from translog_quote.interface.web import server as server_module
from translog_quote.interface.web.server import (
    _ADMIN_COOKIE,
    _SESSION_COOKIE,
    _SESSION_TTL_SECONDS,
    SHARED_LOGIN_OFF_VAR,
    USERS_VAR,
    DemoServer,
    _mint_session,
    _mint_user_session,
    _sign,
)
from translog_quote.interface.web.user_store import SESSION_FLOORS_FILE

if TYPE_CHECKING:
    from collections.abc import Iterator

ROSTER = json.dumps(
    {
        "boss@example.com": {"slot": "account-b", "role": "admin"},
        "opa@example.com": {"slot": "account-a"},
    }
)


@pytest.fixture(autouse=True)
def _roster(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv(USERS_VAR, ROSTER)
    monkeypatch.setattr(server_module, "_LOGIN_LIMITER", server_module._LoginLimiter())
    yield


def _snapshot(srv: DemoServer) -> dict[str, str]:
    assert srv.user_store is not None
    root = srv.user_store.path.parent  # type: ignore[attr-defined]
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _raw(srv: DemoServer, method: str, path: str, body: bytes = b"{}") -> tuple[int, str | None]:
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
    try:
        conn.request(method, path, body=body, headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        response.read()
        return response.status, response.getheader("Set-Cookie")
    finally:
        conn.close()


# --- signup and reset aliases / methods -------------------------------------------------

SIGNUP_ALIASES = [
    "/signup/",
    "/signup.html",
    "/Signup",
    "/SIGNUP",
    "//signup",
    "/signup;x=1",
    "/signup%2F",
    "/signup%00",
    "/./signup",
    "/api/signup",
    "/api/live/signup",
]


@pytest.mark.parametrize("path", SIGNUP_ALIASES)
def test_no_signup_alias_creates_an_account_or_a_session(
    server: DemoServer,  # noqa: F811
    path: str,
) -> None:
    seed_password(server, "opa@example.com")
    before = _snapshot(server)
    body = json.dumps({"username": "boss@example.com", "password": "a-long-enough-pass-1"}).encode()
    status, set_cookie = _raw(server, "POST", path, body)
    assert status not in (200, 201, 204)
    assert set_cookie is None
    assert _snapshot(server) == before


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"])
def test_signup_and_reset_ignore_other_methods(server: DemoServer, method: str) -> None:  # noqa: F811
    seed_password(server, "opa@example.com")
    before = _snapshot(server)
    admin = admin_cookie(server)
    for path in ("/signup", "/api/admin/users/reset"):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        try:
            conn.request(
                method,
                path,
                body=b'{"username":"opa@example.com"}',
                headers={"Content-Type": "application/json", "Cookie": admin},
            )
            response = conn.getresponse()
            response.read()
            assert response.status >= 400, (method, path, response.status)
            assert response.getheader("Set-Cookie") is None
        finally:
            conn.close()
    assert _snapshot(server) == before


@pytest.mark.parametrize(
    "path",
    [
        "/api/admin/users/reset/",
        "/api/admin/users/Reset",
        "/api/admin/users//reset",
        "/api/admin/users/reset?x=1",
        "/api/admin/users/reset%2F",
        "/api/admin/users/clear",
        "/api/admin/users/delete",
        "/api/admin/user/reset",
    ],
)
def test_no_reset_alias_clears_a_password(server: DemoServer, path: str) -> None:  # noqa: F811
    seed_password(server, "opa@example.com")
    assert server.user_store is not None
    stored = server.user_store.password("opa@example.com")
    admin = admin_cookie(server)
    call(server, "POST", path, {"username": "opa@example.com"}, cookie=admin)
    assert server.user_store.password("opa@example.com") == stored


def test_the_signup_page_get_is_the_closed_notice_and_nothing_else(server: DemoServer) -> None:  # noqa: F811
    status, payload, set_cookie = call(server, "GET", "/signup")
    assert status == 200 and set_cookie is None
    assert "temporarily closed" in payload["raw"]


# --- shared cookie ----------------------------------------


def _shared() -> str:
    return f"{_SESSION_COOKIE}={_mint_session(ENV_DESK)}"


def test_a_shared_cookie_cannot_pass_the_individual_only_routes(
    server: DemoServer,  # noqa: F811
) -> None:
    """With shared sign-in still allowed (the ff1db74 default) the shared cookie reads the
    desk but is refused wherever a named person is required."""
    cookie = _shared()
    assert call(server, "GET", "/api/live/state", cookie=cookie)[0] == 200
    status, payload, _ = call(
        server, "GET", "/api/live/original?request_id=account-a:R-X", cookie=cookie
    )
    assert status == 403 and payload.get("reason") == "individual_session_required"
    assert (
        call(
            server,
            "POST",
            "/api/live/request/confirm-enquiry",
            {"request_id": "account-a:R-X", "by": "Mallory"},
            cookie=cookie,
        )[0]
        == 403
    )


def test_disabled_shared_login_still_refuses_every_shared_cookie_and_reads_no_floor(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(SHARED_LOGIN_OFF_VAR, "true")
    reads: list[str] = []
    monkeypatch.setattr(DemoServer, "session_floor", lambda self, u: reads.append(u) or 0)
    cookie = _shared()
    for method, path in [
        ("GET", "/api/live/state"),
        ("GET", "/api/live/archive"),
        ("POST", "/api/live/poll"),
        ("POST", "/api/live/automation/pause"),
        ("POST", "/api/live/quotation/decide"),
    ]:
        assert call(server, method, path, {} if method == "POST" else None, cookie=cookie)[0] == 401
    # ...and the shared login itself is closed
    assert call(server, "POST", "/login", {"password": ENV_DESK})[0] == 401
    assert reads == []


# --- admin cookie ----------------------------------------


def test_the_admin_cookie_is_not_an_operator_session_and_vice_versa(
    server: DemoServer,  # noqa: F811
) -> None:
    admin = admin_cookie(server)  # "translog_admin=<value>"
    value = admin.partition("=")[2]
    # an admin cookie VALUE presented as the operator session cookie
    assert call(server, "GET", "/api/live/state", cookie=f"{_SESSION_COOKIE}={value}")[0] == 401
    # an operator cookie value presented as the admin cookie
    operator = login_cookie(server, "opa@example.com").partition("=")[2]
    assert call(server, "GET", "/api/admin/state", cookie=f"{_ADMIN_COOKIE}={operator}")[0] == 401
    shared = _mint_session(ENV_DESK)
    assert call(server, "GET", "/api/admin/state", cookie=f"{_ADMIN_COOKIE}={shared}")[0] == 401
    # the admin cookie opens none of the desk routes under its own name either
    assert call(server, "GET", "/api/live/state", cookie=admin)[0] == 401
    assert call(server, "POST", "/api/live/poll", {}, cookie=admin)[0] == 401


def test_the_admin_cookie_cannot_clear_or_register_anything_through_signup_or_reset(
    server: DemoServer,  # noqa: F811
) -> None:
    seed_password(server, "opa@example.com")
    before = _snapshot(server)
    admin = admin_cookie(server)
    assert call(server, "POST", "/signup", {"username": "boss@example.com"}, cookie=admin)[0] == 403
    assert (
        call(
            server, "POST", "/api/admin/users/reset", {"username": "opa@example.com"}, cookie=admin
        )[0]
        == 409
    )
    assert _snapshot(server) == before


# --- roster removal ----------------------------------------


def test_removing_an_operator_from_the_roster_ends_the_session_and_rejects_login(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cookie = login_cookie(server, "opa@example.com")
    assert call(server, "GET", "/api/live/state", cookie=cookie)[0] == 200
    monkeypatch.setenv(
        USERS_VAR, json.dumps({"boss@example.com": {"slot": "account-b", "role": "admin"}})
    )
    assert call(server, "GET", "/api/live/state", cookie=cookie)[0] == 401
    status, _, set_cookie = call(
        server, "POST", "/login", {"username": "opa@example.com", "password": SEED_PASSWORD}
    )
    assert status == 401 and set_cookie is None
    # The password survives removal (an owner decision), so re-adding restores access.
    monkeypatch.setenv(USERS_VAR, ROSTER)
    assert call(server, "GET", "/api/live/state", cookie=cookie)[0] == 200


# --- malformed, oversized and clock-edge cookies ----------------------------------------


def _signed(payload: str) -> str:
    return f"{_SESSION_COOKIE}={payload}.{_sign(payload, ENV_DESK)}"


@pytest.mark.parametrize(
    "payload",
    [
        "9" * 5000 + ".opa@example.com",  # int() refuses > 4300 digits
        "-1.opa@example.com",
        "1e9.opa@example.com",
        ".opa@example.com",
        "abc.opa@example.com",
        "0.opa@example.com",  # expired
        f"{2**63}.opa@example.com",  # beyond a signed 64-bit integer, still a valid int
        f"{2**200}.opa@example.com",
    ],
)
def test_signed_but_malformed_cookie_values_never_cause_a_500(
    server: DemoServer,  # noqa: F811
    payload: str,
) -> None:
    status, _, _ = call(server, "GET", "/api/live/state", cookie=_signed(payload))
    assert status in (200, 401), status  # huge-but-valid expiries are simply long sessions
    status, _, _ = call(server, "POST", "/api/live/poll", {}, cookie=_signed(payload))
    assert status != 500


def test_a_cookie_issued_in_the_future_is_not_stricter_than_a_floor_of_now(
    server: DemoServer,  # noqa: F811
) -> None:
    """Clock rollback: a session minted while the clock ran ahead looks issued in the future,
    so it clears a floor set 'now'. Fail-closed only for the opposite skew (floor ahead)."""
    import time

    seed_password(server, "opa@example.com")
    ahead = _mint_user_session(ENV_DESK, "opa@example.com", now=time.time() + 3600)
    floors = server.user_store.path.parent / SESSION_FLOORS_FILE  # type: ignore[union-attr]
    floors.write_text(json.dumps({"opa@example.com": int(time.time())}))
    assert call(server, "GET", "/api/live/state", cookie=f"{_SESSION_COOKIE}={ahead}")[0] == 200
    floors.write_text(json.dumps({"opa@example.com": int(time.time()) + 7200}))
    assert call(server, "GET", "/api/live/state", cookie=f"{_SESSION_COOKIE}={ahead}")[0] == 401


def test_the_session_lifetime_arithmetic_has_no_overflow_at_the_edges() -> None:
    from translog_quote.interface.web.server import _session_issued_at

    cookie = f"{2**100}.opa@example.com.sig"
    assert _session_issued_at(cookie) == 2**100 - _SESSION_TTL_SECONDS

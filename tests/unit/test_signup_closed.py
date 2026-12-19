"""Emergency closure of self-service registration, and of password reset.

Anyone who knew a roster email could claim that account through ``/signup``. Until the
permanent setup-code feature lands, ``/signup`` answers every request identically and
touches nothing, ``users/reset`` is disabled so a password is never cleared, and
registered operators keep signing in at ``/login``. Everything here is synthetic.
"""

from __future__ import annotations

import hashlib
import http.client
import json
from typing import TYPE_CHECKING, Any

import pytest
from tests.unit.seeded_login import SEED_PASSWORD, login_cookie, seed_password
from tests.unit.test_admin_routes import (
    admin_cookie,
    call,
    offline,  # noqa: F401 - autouse fixture: patches bootstrap, sets the tokens
    server,  # noqa: F401 - fixture
)

from translog_quote.interface.web import server as server_module
from translog_quote.interface.web.server import USERS_VAR, DemoServer

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

ROSTER = json.dumps(
    {
        "boss@example.com": {"slot": "account-b", "role": "admin"},
        "alice@example.com": {"slot": "account-a"},
        "bob@example.com": {"slot": "account-b"},
        "noslot@example.com": {},
    }
)


@pytest.fixture(autouse=True)
def _roster_and_limiter(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv(USERS_VAR, ROSTER)
    monkeypatch.setattr(server_module, "_LOGIN_LIMITER", server_module._LoginLimiter())
    yield


def _state_dir(srv: DemoServer) -> Path:
    assert srv.user_store is not None
    return srv.user_store.path.parent  # type: ignore[attr-defined,no-any-return]


def _state_snapshot(srv: DemoServer) -> dict[str, str]:
    """Every file in the state directory with its digest: any write shows up."""
    root = _state_dir(srv)
    if not root.exists():
        return {}
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _raw_post(srv: DemoServer, path: str, body: bytes, *, content_type: str) -> tuple[int, bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
    try:
        connection.request("POST", path, body=body, headers={"Content-Type": content_type})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


# --- signup is closed, uniformly ---------------------------------------------------

ADDRESSES = [
    "alice@example.com",  # registered operator (seeded below)
    "bob@example.com",  # on the roster, never registered
    "boss@example.com",  # administrator, never registered
    "noslot@example.com",  # on the roster with no mailbox slot
    "ALICE@Example.COM",  # case variant of a registered operator
    "stranger@evil.example",  # not on the roster
    "not-an-email",
    "",
]


def test_every_signup_gets_the_same_403_whoever_the_address_is(
    server: DemoServer,  # noqa: F811
) -> None:
    seed_password(server, "alice@example.com")
    seen = set()
    for address in ADDRESSES:
        status, body = _raw_post(
            server,
            "/signup",
            json.dumps({"username": address, "password": "a-long-enough-pass-1"}).encode(),
            content_type="application/json",
        )
        seen.add((status, body))
    assert len(seen) == 1, f"signup answers differ by address: {seen}"
    status, body = next(iter(seen))
    assert status == 403
    assert "temporarily closed" in json.loads(body)["error"]


@pytest.mark.parametrize(
    "body",
    [b"", b"{", b"[]", b'{"username": 5}', b'{"password": "x"}', b"\xff\xfe", b"{}"],
)
def test_the_body_is_never_parsed_so_malformed_bodies_get_the_same_answer(
    server: DemoServer,  # noqa: F811
    body: bytes,
) -> None:
    reference = _raw_post(server, "/signup", b"{}", content_type="application/json")
    assert _raw_post(server, "/signup", body, content_type="application/json") == reference
    assert reference[0] == 403


def test_a_rejected_signup_touches_no_store_and_hashes_nothing(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_password(server, "alice@example.com")
    before = _state_snapshot(server)

    def boom(*_: object, **__: object) -> Any:
        raise AssertionError("a closed signup must not do this")

    # No password hashing or verification, no roster lookup, and no user-store access of
    # any kind (read, write or clear).
    monkeypatch.setattr(hashlib, "scrypt", boom)
    monkeypatch.setattr(server_module, "verify_secret", boom)
    monkeypatch.setattr(DemoServer, "full_roster", boom)
    for name in ("password", "set_password", "clear", "session_floor"):
        monkeypatch.setattr(type(server.user_store), name, boom)

    for address in ADDRESSES:
        status, _, set_cookie = call(
            server,
            "POST",
            "/signup",
            {"username": address, "password": "a-long-enough-pass-1"},
        )
        assert status == 403
        assert set_cookie is None, "a closed signup must never set a session"
    assert _state_snapshot(server) == before


def test_a_cross_site_signup_is_still_refused_first(server: DemoServer) -> None:  # noqa: F811
    status, body = _raw_post(server, "/signup", b"{}", content_type="text/plain")
    assert (status, json.loads(body)) == (403, {"error": "forbidden"})


def test_repeated_signup_attempts_are_rate_limited(server: DemoServer) -> None:  # noqa: F811
    statuses = [
        call(server, "POST", "/signup", {"username": "bob@example.com", "password": "x"})[0]
        for _ in range(server_module._LOGIN_MAX_FAILURES + 2)
    ]
    assert statuses[0] == 403
    assert statuses[-1] == 429


def test_the_signup_limiter_does_not_lock_out_login(server: DemoServer) -> None:  # noqa: F811
    for _ in range(server_module._LOGIN_MAX_FAILURES + 2):
        call(server, "POST", "/signup", {"username": "alice@example.com", "password": "x"})
    seed_password(server, "alice@example.com")
    status, _, _ = call(
        server,
        "POST",
        "/login",
        {"username": "alice@example.com", "password": SEED_PASSWORD},
    )
    assert status == 200


def test_the_signup_page_says_registration_is_closed(server: DemoServer) -> None:  # noqa: F811
    status, payload, _ = call(server, "GET", "/signup")
    html = payload["raw"]
    assert status == 200
    assert "Registration is temporarily closed" in html
    assert '<form id="signup-form" novalidate hidden>' in html


# --- registered operators are unaffected -------------------------------------------


def test_a_registered_operator_still_signs_in_and_reads_the_desk(
    server: DemoServer,  # noqa: F811
) -> None:
    cookie = login_cookie(server, "alice@example.com")
    assert call(server, "GET", "/api/live/state", cookie=cookie)[0] == 200


def test_a_wrong_password_and_an_unregistered_address_still_fail_to_sign_in(
    server: DemoServer,  # noqa: F811
) -> None:
    seed_password(server, "alice@example.com")
    wrong = call(
        server, "POST", "/login", {"username": "alice@example.com", "password": "not-it-at-all"}
    )
    unregistered = call(
        server, "POST", "/login", {"username": "bob@example.com", "password": SEED_PASSWORD}
    )
    assert wrong[0] == 401 and unregistered[0] == 401
    assert wrong[2] is None and unregistered[2] is None


# --- password reset is disabled and clears nothing ---------------------------------


def test_admin_reset_is_refused_and_the_stored_credential_is_unchanged(
    server: DemoServer,  # noqa: F811
) -> None:
    cookie = login_cookie(server, "alice@example.com")
    assert server.user_store is not None
    stored = server.user_store.password("alice@example.com")
    assert stored is not None
    before = _state_snapshot(server)

    admin = admin_cookie(server)
    status, payload, _ = call(
        server, "POST", "/api/admin/users/reset", {"username": "alice@example.com"}, cookie=admin
    )

    assert status == 409
    assert "disabled" in payload["error"]
    assert server.user_store.password("alice@example.com") == stored
    assert _state_snapshot(server) == before
    # ...and the operator can still sign in, with the session they already hold too.
    assert call(server, "GET", "/api/live/state", cookie=cookie)[0] == 200
    assert (
        call(
            server,
            "POST",
            "/login",
            {"username": "alice@example.com", "password": SEED_PASSWORD},
        )[0]
        == 200
    )


@pytest.mark.parametrize("who", ["alice@example.com", "bob@example.com", "nobody@evil.example", ""])
def test_reset_never_calls_the_store_whoever_it_names(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    who: str,
) -> None:
    def boom(*_: object, **__: object) -> Any:
        raise AssertionError("a disabled reset must not touch the user store")

    for name in ("password", "set_password", "clear"):
        monkeypatch.setattr(type(server.user_store), name, boom)
    admin = admin_cookie(server)
    status, _, _ = call(server, "POST", "/api/admin/users/reset", {"username": who}, cookie=admin)
    assert status == 409


def test_reset_still_needs_an_admin_and_a_same_origin_request(
    server: DemoServer,  # noqa: F811
) -> None:
    assert (
        call(server, "POST", "/api/admin/users/reset", {"username": "alice@example.com"})[0] == 401
    )
    admin = admin_cookie(server)
    status, _, _ = call(
        server,
        "POST",
        "/api/admin/users/reset",
        {"username": "alice@example.com"},
        cookie=admin,
        content_type="text/plain",
    )
    assert status == 403

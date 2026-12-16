"""With TRANSLOG_DISABLE_SHARED_LOGIN set, no shared dashboard-token session works.

The switch used to stop only new shared sign-ins; a cookie already issued (or minted
by anyone holding the signing key) kept all-accounts read access, `poll` and the
desk-wide pause and resume until it expired. Individual operator sessions and the
admin console's own cookie must be unaffected. Synthetic fixtures only.
"""

from __future__ import annotations

import time

import pytest
from tests.unit.test_admin_all_accounts_view import _signup_cookie
from tests.unit.test_admin_console import ENV_ADMIN, ENV_DESK
from tests.unit.test_admin_routes import (
    _cookie,
    call,
    offline,  # noqa: F401 - autouse fixture sets the desk/admin tokens and stubs bootstrap
    server,  # noqa: F401 - the two-account MultiAccountSession server fixture
)
from tests.unit.test_live_state_egress import _get, desk  # noqa: F401 - desk is a fixture

from translog_quote.interface.web.server import (
    _LIVE_ACTIONS,
    _SESSION_COOKIE,
    _SESSION_TTL_SECONDS,
    SHARED_LOGIN_OFF_VAR,
    DemoServer,
    _mint_session,
)

READS = (
    ("GET", "/api/live/state"),
    ("GET", "/api/live/archive"),
    ("GET", "/api/live/original?request_id=account-a:R-GMAIL-a"),
    ("GET", "/api/state"),
)
DESK_WIDE = (
    ("POST", "/api/live/poll"),
    ("POST", "/api/live/automation/pause"),
    ("POST", "/api/live/automation/resume"),
)


def _shared_cookie(desk: DemoServer) -> str:  # noqa: F811
    status, _, set_cookie = call(desk, "POST", "/login", {"password": ENV_DESK})
    assert status == 200
    return _cookie(set_cookie)


def _minted(key: str = ENV_DESK, **kwargs: int) -> str:
    return f"{_SESSION_COOKIE}={_mint_session(key, **kwargs)}"


def _requests() -> list[tuple[str, str, dict[str, object] | None]]:
    out: list[tuple[str, str, dict[str, object] | None]] = [(m, p, None) for m, p in READS]
    out += [(m, p, {"by": "Shared"}) for m, p in DESK_WIDE]
    out.append(("POST", "/api/live/quotation/preview", {"request_id": "account-a:R-GMAIL-a"}))
    for name in sorted(set(_LIVE_ACTIONS) - {"poll", "automation/pause", "automation/resume"}):
        body: dict[str, object] = {"by": "Shared", "request_id": "account-a:R-GMAIL-a"}
        out.append(("POST", f"/api/live/{name}", body))
    return out


def test_switch_off_keeps_shared_sessions_working(desk: DemoServer) -> None:  # noqa: F811
    shared = _shared_cookie(desk)
    assert call(desk, "GET", "/api/live/state", cookie=shared)[0] == 200
    assert call(desk, "POST", "/api/live/poll", {}, cookie=shared)[0] == 200
    status, paused, _ = call(
        desk, "POST", "/api/live/automation/pause", {"by": "Shared"}, cookie=shared
    )
    assert status == 200
    assert paused["automation"]["state"] == "paused"
    assert (
        call(desk, "POST", "/api/live/automation/resume", {"by": "Shared"}, cookie=shared)[0] == 200
    )


def test_a_cookie_issued_before_the_switch_is_refused_everywhere(
    desk: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issued = _shared_cookie(desk)
    assert call(desk, "GET", "/api/live/state", cookie=issued)[0] == 200
    monkeypatch.setenv(SHARED_LOGIN_OFF_VAR, "true")
    for method, path, body in _requests():
        status, payload, _ = call(desk, method, path, body, cookie=issued)
        assert status == 401, f"{method} {path} -> {status} {payload}"
        assert payload == {"error": "unauthorized"}


@pytest.mark.parametrize("name", ["poll", "automation/pause", "automation/resume"])
def test_poll_pause_and_resume_are_refused_and_change_nothing(
    desk: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    issued = _shared_cookie(desk)
    monkeypatch.setenv(SHARED_LOGIN_OFF_VAR, "true")
    assert call(desk, "POST", f"/api/live/{name}", {"by": "Shared"}, cookie=issued)[0] == 401
    opa = _signup_cookie(desk, "opa@example.com")
    _, state, _ = call(desk, "GET", "/api/live/state", cookie=opa)
    assert state["automation"]["state"] != "paused"


def test_a_cookie_minted_with_the_signing_key_is_refused(
    desk: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(SHARED_LOGIN_OFF_VAR, "true")
    minted = _minted()
    for method, path, body in _requests():
        assert call(desk, method, path, body, cookie=minted)[0] == 401, (method, path)


def test_forged_tampered_expired_and_missing_cookies_are_401(
    desk: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good = _shared_cookie(desk)
    expiry, signature = good.split("=", 1)[1].split(".", 1)
    bad = (
        _minted("not-the-signing-key-" + "x" * 20),  # signed by the wrong key
        f"{_SESSION_COOKIE}={int(expiry) + 99999}.{signature}",  # expiry changed, signature kept
        f"{_SESSION_COOKIE}={expiry}.{signature[:-4]}beef",  # damaged signature
        f"{_SESSION_COOKIE}={expiry}",  # truncated
        f"{_SESSION_COOKIE}=",
        f"{_SESSION_COOKIE}=garbage",
        _minted(now=time.time() - _SESSION_TTL_SECONDS - 60),  # genuinely expired
        None,
    )
    for switch in ("", "true"):  # forged cookies fail with the switch off too
        monkeypatch.setenv(SHARED_LOGIN_OFF_VAR, switch)
        for cookie in bad:
            assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 401, (switch, cookie)
            assert call(desk, "POST", "/api/live/poll", {}, cookie=cookie)[0] == 401, (
                switch,
                cookie,
            )


def test_a_shared_tag_never_makes_a_304_once_the_switch_is_on(
    desk: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared = {"Cookie": _shared_cookie(desk), "Accept-Encoding": "gzip"}
    _, headers, _ = _get(desk, shared)
    assert _get(desk, {**shared, "If-None-Match": headers["etag"]})[0] == 304
    monkeypatch.setenv(SHARED_LOGIN_OFF_VAR, "true")
    status, bad, _ = _get(desk, {**shared, "If-None-Match": headers["etag"]})
    assert status == 401
    assert "etag" not in bad


def test_new_shared_sign_in_is_still_refused_with_the_switch_on(
    desk: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(SHARED_LOGIN_OFF_VAR, "true")
    assert call(desk, "POST", "/login", {"password": ENV_DESK})[0] == 401


def test_the_switch_is_a_runtime_switch_not_a_revocation_record(
    desk: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Documented behaviour: shared cookies are stateless, so switching the flag off
    again (a redeploy) makes still-unexpired ones valid again."""
    issued = _shared_cookie(desk)
    monkeypatch.setenv(SHARED_LOGIN_OFF_VAR, "true")
    assert call(desk, "GET", "/api/live/state", cookie=issued)[0] == 401
    monkeypatch.setenv(SHARED_LOGIN_OFF_VAR, "")
    assert call(desk, "GET", "/api/live/state", cookie=issued)[0] == 200


def test_individual_operators_are_unchanged_with_the_switch_on(
    desk: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opa = _signup_cookie(desk, "opa@example.com")
    monkeypatch.setenv(SHARED_LOGIN_OFF_VAR, "true")
    status, state, _ = call(desk, "GET", "/api/live/state", cookie=opa)
    assert status == 200
    assert {row["account"] for row in state["requests"]} == {"account-a"}
    assert call(desk, "POST", "/api/live/poll", {}, cookie=opa)[0] == 200
    assert call(desk, "POST", "/api/live/automation/pause", {"by": "Opa"}, cookie=opa)[0] == 200
    assert call(desk, "POST", "/api/live/automation/resume", {"by": "Opa"}, cookie=opa)[0] == 200
    forwarded = {"Cookie": opa, "Accept-Encoding": "gzip"}
    _, headers, _ = _get(desk, forwarded)
    assert _get(desk, {**forwarded, "If-None-Match": headers["etag"]})[0] == 304


def test_administrators_are_unchanged_with_the_switch_on(
    desk: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boss = _signup_cookie(desk, "boss@example.com")
    monkeypatch.setenv(SHARED_LOGIN_OFF_VAR, "true")
    status, state, _ = call(desk, "GET", "/api/live/state", cookie=boss)
    assert status == 200
    assert state["is_admin"] is True
    status, archive, _ = call(desk, "GET", "/api/live/archive", cookie=boss)
    assert status == 200
    assert {row["account"] for row in archive["items"]} == {"account-a", "account-b"}
    # and the separate admin console keeps its own cookie, key and routes
    status, _, set_cookie = call(desk, "POST", "/admin/login", {"password": ENV_ADMIN})
    assert status == 200
    admin = _cookie(set_cookie)
    assert call(desk, "GET", "/api/admin/mailboxes", cookie=admin)[0] == 200
    assert (
        call(desk, "GET", "/api/live/state", cookie=admin)[0] == 401
    )  # an admin cookie is not a desk session

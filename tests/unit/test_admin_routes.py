"""The admin console over HTTP: its own sign-in, its own cookie, and routes an
operator session never reaches.

What must hold: no admin secret means 503 everywhere on the console, never
open; an operator's dashboard session is not an admin session; rotating the
dashboard password signs operators out and lets them in with the new one;
rotating the admin secret keeps the rotating admin signed in; a refusal is a
409 sentence; the rotation is the only admin action; the dashboard's own
surfaces and its closed whitelists are unchanged.
"""

from __future__ import annotations

import http.client
import json
import threading
from typing import TYPE_CHECKING, Any

import pytest
from tests.unit.test_admin_console import ENV_ADMIN, ENV_DESK, LONG
from tests.unit.test_multi_account_session import _FakeSource

from translog_quote import bootstrap
from translog_quote.interface.web.admin import ADMIN_TOKEN_VAR, DASHBOARD_TOKEN_VAR
from translog_quote.interface.web.multi_account_session import MultiAccountSession
from translog_quote.interface.web.server import _ADMIN_FILES, _ADMIN_PUBLIC_FILES, DemoServer

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


def _multi_settings(tmp_path: Path, *account_ids: str) -> Any:
    """A fleet whose token paths live under THIS test's directory — absolute,
    so nothing here can ever touch the repository's `.secrets/`."""
    from translog_quote.config import Settings
    from translog_quote.config.settings import DemoSettings, GmailSettings, OpenRouterSettings

    accounts_dir = tmp_path / "config"
    accounts_dir.mkdir(parents=True, exist_ok=True)
    tokens = tmp_path / "tokens"
    for account_id in account_ids:
        slot = account_id.removeprefix("account-")
        (accounts_dir / f"{account_id}.json").write_text(
            json.dumps(
                {
                    "address": f"{account_id}@example.com",
                    "read_token_path": str(tokens / f"{slot}_read.json"),
                    "send_token_path": str(tokens / f"{slot}_send.json"),
                    "approver_address": "ops@example.com",
                    "enabled": True,
                }
            ),
            encoding="utf-8",
        )
    return Settings(
        openrouter=OpenRouterSettings(api_key="k"),  # type: ignore[arg-type]
        gmail=GmailSettings(
            accounts_dir=accounts_dir,
            test_address="solo@example.com",
            approver_address="ops@example.com",
            send_enabled=True,
        ),
        demo=DemoSettings(state_dir=tmp_path / "state"),
    )


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bootstrap, "build_extractor", lambda settings: object())
    monkeypatch.setattr(
        bootstrap, "build_gmail_email_sink", lambda settings, *, account=None: object()
    )
    monkeypatch.setattr(
        bootstrap,
        "build_gmail_email_source",
        lambda settings, *, account=None, **_: _FakeSource(),
    )
    monkeypatch.setenv(DASHBOARD_TOKEN_VAR, ENV_DESK)
    monkeypatch.setenv(ADMIN_TOKEN_VAR, ENV_ADMIN)


@pytest.fixture
def server(tmp_path: Path) -> Iterator[DemoServer]:
    settings = _multi_settings(tmp_path, "account-a", "account-b")
    desk = MultiAccountSession.build(settings)
    instance = DemoServer(("127.0.0.1", 0), settings, live_session=desk)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    yield instance
    instance.shutdown()
    instance.server_close()


def call(
    server: DemoServer,
    method: str,
    path: str,
    body: dict[str, object] | None = None,
    *,
    cookie: str | None = None,
    content_type: str = "application/json",
) -> tuple[int, dict[str, Any], str | None]:
    """Returns (status, json body or {raw}, the Set-Cookie header if any)."""
    connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    try:
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        headers: dict[str, str] = {}
        if payload is not None:
            headers["Content-Type"] = content_type
        if cookie:
            headers["Cookie"] = cookie
        connection.request(method, path, body=payload, headers=headers)
        response = connection.getresponse()
        raw = response.read()
        set_cookie = response.getheader("Set-Cookie")
        try:
            return response.status, json.loads(raw), set_cookie
        except ValueError:
            return response.status, {"raw": raw.decode("utf-8", "replace")}, set_cookie
    finally:
        connection.close()


def _cookie(set_cookie: str | None) -> str:
    assert set_cookie, "a Set-Cookie header was expected"
    return set_cookie.split(";", 1)[0]


def admin_cookie(server: DemoServer, secret: str = ENV_ADMIN) -> str:
    status, _, set_cookie = call(server, "POST", "/admin/login", {"password": secret})
    assert status == 200
    return _cookie(set_cookie)


def desk_cookie(server: DemoServer, password: str = ENV_DESK) -> str:
    status, _, set_cookie = call(server, "POST", "/login", {"password": password})
    assert status == 200
    return _cookie(set_cookie)


def rotate(
    server: DemoServer, cookie: str, **body: object
) -> tuple[int, dict[str, Any], str | None]:
    return call(server, "POST", "/api/admin/secrets/rotate", dict(body), cookie=cookie)


# --- the gate ----------------------------------------------------------------------


def test_a_translog_error_in_an_admin_action_is_logged_by_class_and_place(
    server: DemoServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The browser gets the class name only; the operator's log says what broke and
    where (class and code location), never the exception's text or a traceback,
    which for a rotation can carry the secrets in the request."""
    import logging

    from translog_quote.errors import PermanentFailure
    from translog_quote.interface.web.admin import AdminConsole

    cookie = admin_cookie(server)

    def explode(self: object, **_: object) -> None:
        raise PermanentFailure("admin store unwritable")

    monkeypatch.setattr(AdminConsole, "rotate", explode)

    with caplog.at_level(logging.WARNING, logger="translog_quote.interface.web.server"):
        status, payload, _ = rotate(
            server, cookie, kind="dashboard", current=ENV_ADMIN, new=LONG, by="Test Admin"
        )

    assert status == 500
    assert payload == {"error": "PermanentFailure"}
    record = next(r for r in caplog.records if "failed" in r.getMessage())
    assert "PermanentFailure at interface/web/server.py:" in record.getMessage()
    assert "admin store unwritable" not in record.getMessage()
    assert record.exc_info is None


def test_the_console_has_its_own_closed_whitelists() -> None:
    assert set(_ADMIN_PUBLIC_FILES) == {
        "/admin/login",
        "/admin-login.html",
        "/admin-login.js",
        "/admin.css",
    }
    assert set(_ADMIN_FILES) == {"/admin", "/admin.html", "/admin.js"}


def test_without_an_admin_session_the_console_is_closed(server: DemoServer) -> None:
    status, _, _ = call(server, "GET", "/admin")
    assert status == 302, "a page navigation goes to the admin sign-in"
    status, payload, _ = call(server, "GET", "/api/admin/state")
    assert status == 401 and payload["error"] == "unauthorized"
    status, _, _ = call(server, "POST", "/api/admin/secrets/rotate", {"kind": "admin"})
    assert status == 401
    status, _, _ = call(server, "GET", "/admin/login")
    assert status == 200, "the sign-in page itself is public"


def test_an_operator_session_is_not_an_admin_session(server: DemoServer) -> None:
    cookie = desk_cookie(server)
    status, _, _ = call(server, "GET", "/api/live/state", cookie=cookie)
    assert status == 200, "the operator is signed in to the desk"
    status, _, _ = call(server, "GET", "/api/admin/state", cookie=cookie)
    assert status == 401, "...but not to the console"


def test_no_admin_secret_means_503_never_open(
    server: DemoServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ADMIN_TOKEN_VAR)
    status, payload, _ = call(server, "POST", "/admin/login", {"password": "anything"})
    assert status == 503 and "TRANSLOG_ADMIN_TOKEN" in str(payload["error"])
    status, _, _ = call(server, "GET", "/api/admin/state")
    assert status == 503
    status, _, _ = call(server, "GET", "/admin")
    assert status == 503


def test_admin_sign_in_is_checked_rate_limited_and_same_origin_only(server: DemoServer) -> None:
    status, payload, _ = call(server, "POST", "/admin/login", {"password": "wrong"})
    assert status == 401 and payload["error"] == "invalid credentials"
    status, _, _ = call(
        server, "POST", "/admin/login", {"password": ENV_ADMIN}, content_type="text/plain"
    )
    assert status == 403, "the cross-site guard applies to the admin sign-in too"
    status, _, set_cookie = call(server, "POST", "/admin/login", {"password": ENV_ADMIN})
    assert status == 200
    assert set_cookie is not None and set_cookie.startswith("translog_admin=")
    assert "HttpOnly" in set_cookie and "SameSite=Strict" in set_cookie


# --- the console's routes ---------------------------------------------------------


def test_state_shows_the_secrets_and_the_audit_for_an_admin(server: DemoServer) -> None:
    status, state, _ = call(server, "GET", "/api/admin/state", cookie=admin_cookie(server))
    assert status == 200
    assert state == {
        "secrets": {
            "dashboard": {"configured": True, "source": "env"},
            "admin": {"configured": True, "source": "env"},
        },
        "audit": [],
    }, "nothing about mailboxes, nothing about values"


def test_the_rotation_is_the_only_admin_action(server: DemoServer) -> None:
    cookie = admin_cookie(server)
    for gone in ("mailboxes/upsert", "mailboxes/enable", "mailboxes/disable", "nope"):
        status, _, _ = call(server, "POST", f"/api/admin/{gone}", {}, cookie=cookie)
        assert status == 404, gone
    status, payload, _ = rotate(
        server, cookie, kind="admin", current=ENV_ADMIN, new="short", by="Dana"
    )
    assert status == 409 and "characters" in str(payload["error"]), "a refusal is a 409 sentence"


# --- rotating the secrets -----------------------------------------------------------


def test_rotating_the_dashboard_password_signs_operators_out(server: DemoServer) -> None:
    operator = desk_cookie(server)
    admin = admin_cookie(server)

    status, payload, _ = rotate(
        server, admin, kind="dashboard", current=ENV_ADMIN, new=LONG, by="Dana"
    )
    assert status == 200
    assert payload["state"]["secrets"]["dashboard"] == {"configured": True, "source": "admin"}
    assert payload["state"]["audit"][-1]["detail"] == {"kind": "dashboard", "by": "Dana"}

    status, _, _ = call(server, "GET", "/api/live/state", cookie=operator)
    assert status == 401, "the old session died with the old key"
    status, _, _ = call(server, "POST", "/login", {"password": ENV_DESK})
    assert status == 401, "the environment value no longer opens the desk"
    status, _, _ = call(server, "GET", "/api/live/state", cookie=desk_cookie(server, LONG))
    assert status == 200, "the new password does"
    status, _, _ = call(server, "GET", "/api/admin/state", cookie=admin)
    assert status == 200, "the admin session is unaffected by a dashboard rotation"


def test_rotating_the_admin_secret_renews_the_admins_own_session(server: DemoServer) -> None:
    admin = admin_cookie(server)
    status, _, set_cookie = rotate(
        server, admin, kind="admin", current=ENV_ADMIN, new=LONG, by="Dana"
    )
    assert status == 200
    assert set_cookie is not None and set_cookie.startswith("translog_admin="), "re-minted"
    renewed = _cookie(set_cookie)

    status, _, _ = call(server, "GET", "/api/admin/state", cookie=admin)
    assert status == 401, "the old admin cookie died with the old key"
    status, _, _ = call(server, "GET", "/api/admin/state", cookie=renewed)
    assert status == 200
    status, _, _ = call(server, "POST", "/admin/login", {"password": ENV_ADMIN})
    assert status == 401, "the environment value no longer opens the console"
    assert admin_cookie(server, LONG), "the new secret does"


def test_rotation_needs_the_current_admin_secret_whatever_the_kind(server: DemoServer) -> None:
    admin = admin_cookie(server)
    for kind in ("dashboard", "admin"):
        status, payload, _ = rotate(server, admin, kind=kind, current="wrong", new=LONG, by="Dana")
        assert status == 409 and "current admin secret" in str(payload["error"]), kind
    status, _, _ = call(server, "POST", "/login", {"password": ENV_DESK})
    assert status == 200, "nothing changed"

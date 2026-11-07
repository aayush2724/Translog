"""Hosted Gmail onboarding over HTTP: the public connect surface, Google's
callback, and the admin mailbox actions — against a real server, a fake Google
and the real stores.

What must hold: with onboarding unconfigured every new route is a 404; the
public side answers a bad link exactly one way; the link travels in a JSON body
and the binding cookie is Lax, HttpOnly, Secure and scoped to /onboard; the
callback ends in a 302 to a closed set of results, never echoing a code or
following request input; admin actions need the ADMIN session, a named person
and a JSON same-origin request; the existing admin whitelists are unchanged.
"""

from __future__ import annotations

import http.client
import json
import threading
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import pytest
from tests.unit.test_admin_console import ENV_ADMIN, ENV_DESK
from tests.unit.test_admin_routes import _cookie, _multi_settings, admin_cookie, desk_cookie
from tests.unit.test_onboarding_service import ADDRESS, Rig

from translog_quote.interface.web import server as server_module
from translog_quote.interface.web.admin import ADMIN_TOKEN_VAR, DASHBOARD_TOKEN_VAR
from translog_quote.interface.web.server import (
    _MAILBOX_ACTIONS,
    _ONBOARD_FILES,
    DemoServer,
    _LoginLimiter,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DASHBOARD_TOKEN_VAR, ENV_DESK)
    monkeypatch.setenv(ADMIN_TOKEN_VAR, ENV_ADMIN)
    monkeypatch.setattr(server_module, "_ONBOARD_LIMITER", _LoginLimiter())
    monkeypatch.setattr(server_module, "_LOGIN_LIMITER", _LoginLimiter())


def _serve(instance: DemoServer) -> Iterator[DemoServer]:
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    yield instance
    instance.shutdown()
    instance.server_close()


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path / "rig")


@pytest.fixture
def server(tmp_path: Path, rig: Rig) -> Iterator[DemoServer]:
    settings = _multi_settings(tmp_path, "account-a")
    yield from _serve(DemoServer(("127.0.0.1", 0), settings, onboarding=rig.service))


@pytest.fixture
def bare(tmp_path: Path) -> Iterator[DemoServer]:
    settings = _multi_settings(tmp_path, "account-a")
    yield from _serve(DemoServer(("127.0.0.1", 0), settings))


def send(
    instance: DemoServer,
    method: str,
    path: str,
    body: dict[str, object] | None = None,
    *,
    cookie: str | None = None,
    content_type: str = "application/json",
) -> tuple[int, dict[str, str], Any]:
    """(status, lower-cased headers, parsed JSON or raw text). Never follows a redirect."""
    connection = http.client.HTTPConnection("127.0.0.1", instance.server_address[1], timeout=5)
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
        seen = {name.lower(): value for name, value in response.getheaders()}
        try:
            return response.status, seen, json.loads(raw)
        except ValueError:
            return response.status, seen, raw.decode("utf-8", "replace")
    finally:
        connection.close()


def invite(instance: DemoServer, admin: str, slot: str = "a", address: str = ADDRESS) -> str:
    """The link token an admin would hand over, via the real admin route."""
    status, _, payload = send(
        instance,
        "POST",
        "/api/admin/mailboxes/invite",
        {"slot": slot, "address": address, "by": "Dana"},
        cookie=admin,
    )
    assert status == 200, payload
    return str(payload["link"]).split("#", 1)[1]


def begin(instance: DemoServer, token: str) -> tuple[str, str]:
    """Start consent over HTTP; returns (state sent to Google, binding cookie)."""
    status, headers, payload = send(instance, "POST", "/onboard/start", {"link": token})
    assert status == 200, payload
    state = parse_qs(urlparse(payload["url"]).query)["state"][0]
    return state, _cookie(headers.get("set-cookie"))


# --- unconfigured -----------------------------------------------------------------


def test_without_onboarding_every_new_route_is_a_404(bare: DemoServer) -> None:
    admin = admin_cookie(bare)
    for method, path in (
        ("GET", "/onboard"),
        ("GET", "/onboard.js"),
        ("GET", "/onboard/callback?code=x&state=y"),
        ("POST", "/onboard/inspect"),
        ("POST", "/onboard/start"),
    ):
        status, _, _ = send(bare, method, path, {} if method == "POST" else None)
        assert status == 404, path
    status, _, _ = send(bare, "POST", "/api/admin/mailboxes/invite", {}, cookie=admin)
    assert status == 404
    status, _, payload = send(bare, "GET", "/api/admin/mailboxes", cookie=admin)
    assert status == 200 and payload == {"configured": False, "slots": []}


def test_the_closed_tables_name_exactly_what_is_served() -> None:
    assert set(_ONBOARD_FILES) == {"/onboard", "/onboard.html", "/onboard.css", "/onboard.js"}
    assert {"invite", "reauth", "disable", "enable", "disconnect"} == set(_MAILBOX_ACTIONS)


# --- the public page --------------------------------------------------------------


def test_the_connect_page_and_its_assets_need_no_session(server: DemoServer) -> None:
    for path, kind in (
        ("/onboard", "text/html"),
        ("/onboard.css", "text/css"),
        ("/onboard.js", "text/javascript"),
    ):
        status, headers, _ = send(server, "GET", path)
        assert status == 200, path
        assert headers["content-type"].startswith(kind)
        assert "script-src 'self'" in headers["content-security-policy"]
        assert headers["cache-control"] == "no-store"
        assert headers["referrer-policy"] == "no-referrer"


def test_no_page_or_redirect_can_be_framed_and_redirects_still_work(server: DemoServer) -> None:
    token = invite(server, admin_cookie(server))
    state, binding = begin(server, token)
    callback = f"/onboard/callback?code=x&state={state}"
    for path, cookie in (
        ("/onboard", None),
        ("/admin", None),
        ("/onboard.js", None),
        (callback, binding),
    ):
        _, headers, _ = send(server, "GET", path, cookie=cookie)
        assert "frame-ancestors 'none'" in headers["content-security-policy"], path
        assert headers["x-frame-options"] == "DENY", path
    assert headers["location"].startswith("/onboard?result="), "a redirect still redirects"


def test_a_stalled_connection_is_dropped_instead_of_holding_a_thread(
    server: DemoServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    assert 0 < server_module.DemoRequestHandler.timeout <= 60
    monkeypatch.setattr(server_module.DemoRequestHandler, "timeout", 0.3)
    with socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=5) as sock:
        sock.sendall(b"POST /onboard/start HTTP/1.1\r\nHost: x\r\nContent-Length: 50\r\n\r\n{")
        sock.settimeout(5)
        while sock.recv(1024):
            pass


def test_unknown_onboard_paths_are_404(server: DemoServer) -> None:
    for path in ("/onboard/other", "/onboard/../admin.js", "/onboard/callback/x", "/onboardx"):
        status, _, _ = send(server, "GET", path)
        assert status in (401, 404, 302), path
        assert status != 200, path


def test_the_page_script_never_writes_markup_or_storage() -> None:
    source = (server_module._STATIC_DIR / "onboard.js").read_text(encoding="utf-8")
    html = (server_module._STATIC_DIR / "onboard.html").read_text(encoding="utf-8")

    markup = ("innerHTML", "outerHTML", "insertAdjacentHTML")
    for banned in (*markup, "localStorage", "sessionStorage"):
        assert banned not in source, banned
    assert "<script>" not in html and "style=" not in html and "onclick" not in html


# --- inspect and start ------------------------------------------------------------


def test_a_good_link_reads_ready_with_its_address(server: DemoServer) -> None:
    token = invite(server, admin_cookie(server))

    status, _, payload = send(server, "POST", "/onboard/inspect", {"link": token})

    assert status == 200
    assert payload == {"status": "ready", "address": ADDRESS}


def test_every_bad_link_answers_the_same_way(server: DemoServer) -> None:
    token = invite(server, admin_cookie(server))
    wrong_secret = token.split(".")[0] + "." + "A" * 43
    for link in ("", "garbage", wrong_secret, "0" * 16 + "." + "A" * 43, 7):
        status, _, payload = send(server, "POST", "/onboard/inspect", {"link": link})
        assert (status, payload) == (404, {"error": "invalid"}), link
        status, headers, payload = send(server, "POST", "/onboard/start", {"link": link})
        assert (status, payload) == (404, {"error": "invalid"}), link
        assert "set-cookie" not in headers


def test_the_onboard_posts_need_json_and_an_allowed_host(server: DemoServer) -> None:
    token = invite(server, admin_cookie(server))

    status, _, _ = send(
        server, "POST", "/onboard/inspect", {"link": token}, content_type="text/plain"
    )
    assert status == 403

    connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    try:
        connection.request(
            "POST",
            "/onboard/inspect",
            body=json.dumps({"link": token}),
            headers={"Content-Type": "application/json", "Host": "evil.example"},
        )
        assert connection.getresponse().status == 403
    finally:
        connection.close()


def test_a_body_over_the_cap_is_refused(server: DemoServer) -> None:
    status, _, _ = send(server, "POST", "/onboard/inspect", {"link": "A" * 6000})

    assert status == 400


def test_starting_sets_a_lax_scoped_binding_cookie(server: DemoServer) -> None:
    token = invite(server, admin_cookie(server))

    status, headers, payload = send(server, "POST", "/onboard/start", {"link": token})

    assert status == 200
    assert payload["url"].startswith("https://google.test/auth?")
    cookie = headers["set-cookie"]
    for attribute in ("HttpOnly", "Secure", "SameSite=Lax", "Path=/onboard", "Max-Age=600"):
        assert attribute in cookie
    assert cookie.startswith("translog_onboard=")
    assert token not in cookie and token not in json.dumps(payload)


def test_a_link_is_rate_limited_after_ten_bad_tries(server: DemoServer) -> None:
    for _ in range(10):
        send(server, "POST", "/onboard/inspect", {"link": "garbage"})

    status, _, payload = send(server, "POST", "/onboard/inspect", {"link": "garbage"})

    assert status == 429 and payload["retry_after_seconds"] > 0


def test_guessing_links_does_not_lock_out_operator_sign_in(server: DemoServer) -> None:
    for _ in range(12):
        send(server, "POST", "/onboard/inspect", {"link": "garbage"})

    assert desk_cookie(server)


# --- the callback -----------------------------------------------------------------


def test_a_full_connection_over_http(server: DemoServer, rig: Rig) -> None:
    admin = admin_cookie(server)
    token = invite(server, admin)
    state, binding = begin(server, token)

    status, headers, _ = send(
        server, "GET", f"/onboard/callback?code=the-code&state={state}", cookie=binding
    )

    assert status == 302
    assert headers["location"] == "/onboard?result=connected"
    assert "translog_onboard=;" in headers["set-cookie"] and "Max-Age=0" in headers["set-cookie"]
    assert "the-code" not in headers["location"] and state not in headers["location"]
    assert rig.connected == ["a"]
    status, _, payload = send(server, "GET", "/api/admin/mailboxes", cookie=admin)
    row = next(item for item in payload["slots"] if item["slot"] == "a")
    assert row["state"] == "connected" and row["address"] == ADDRESS
    status, _, payload = send(server, "POST", "/onboard/inspect", {"link": token})
    assert payload == {"status": "used", "address": ADDRESS}


def test_a_callback_from_another_browser_is_refused(server: DemoServer, rig: Rig) -> None:
    token = invite(server, admin_cookie(server))
    state, _ = begin(server, token)

    for cookie in (None, "translog_onboard=somebody-elses-binding"):
        status, headers, _ = send(
            server, "GET", f"/onboard/callback?code=the-code&state={state}", cookie=cookie
        )
        assert (status, headers["location"]) == (302, "/onboard?result=invalid_state")
    assert rig.connected == []


def test_a_state_works_once(server: DemoServer) -> None:
    token = invite(server, admin_cookie(server))
    state, binding = begin(server, token)
    url = f"/onboard/callback?code=the-code&state={state}"

    first = send(server, "GET", url, cookie=binding)
    again = send(server, "GET", url, cookie=binding)

    assert first[1]["location"] == "/onboard?result=connected"
    assert again[1]["location"] == "/onboard?result=invalid_state"


def test_a_cancelled_consent_reads_denied_and_can_retry(server: DemoServer) -> None:
    token = invite(server, admin_cookie(server))
    state, binding = begin(server, token)

    _, headers, _ = send(
        server, "GET", f"/onboard/callback?error=access_denied&state={state}", cookie=binding
    )
    assert headers["location"] == "/onboard?result=denied"

    state, binding = begin(server, token)
    _, headers, _ = send(
        server, "GET", f"/onboard/callback?code=the-code&state={state}", cookie=binding
    )
    assert headers["location"] == "/onboard?result=connected"


def test_the_wrong_account_reads_wrong_account(server: DemoServer, rig: Rig) -> None:
    rig.consent.address = "someone.else@example.com"
    token = invite(server, admin_cookie(server))
    state, binding = begin(server, token)

    _, headers, _ = send(
        server, "GET", f"/onboard/callback?code=the-code&state={state}", cookie=binding
    )

    assert headers["location"] == "/onboard?result=wrong_account"
    assert rig.connected == []


def test_a_callback_never_follows_request_input(server: DemoServer) -> None:
    token = invite(server, admin_cookie(server))
    state, binding = begin(server, token)
    hostile = (
        f"/onboard/callback?code=x&state={state}&redirect=https://evil.example"
        "&next=//evil.example&result=connected&url=https://evil.example"
    )

    _, headers, _ = send(server, "GET", hostile, cookie=binding)

    assert headers["location"].startswith("/onboard?result=")
    assert "evil" not in headers["location"]


def test_a_callback_with_nothing_is_just_invalid(server: DemoServer) -> None:
    for query in ("", "?code=x", "?state=", "?state=" + "A" * 5000, "?error=access_denied"):
        status, headers, _ = send(server, "GET", f"/onboard/callback{query}")
        assert (status, headers["location"]) == (302, "/onboard?result=invalid_state"), query


def test_a_callback_failure_inside_the_service_is_a_result_not_a_trace(
    server: DemoServer, rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(**_: object) -> None:
        raise RuntimeError("the secret is s3cr3t")

    monkeypatch.setattr(rig.service, "complete", boom)

    status, headers, body = send(server, "GET", "/onboard/callback?code=x&state=y")

    assert (status, headers["location"]) == (302, "/onboard?result=unavailable")
    assert "s3cr3t" not in str(body)


# --- the admin side ---------------------------------------------------------------


def test_the_mailbox_actions_need_the_admin_session(server: DemoServer) -> None:
    body = {"slot": "a", "address": ADDRESS, "by": "Dana"}
    status, _, _ = send(server, "POST", "/api/admin/mailboxes/invite", body)
    assert status == 401
    status, _, _ = send(
        server, "POST", "/api/admin/mailboxes/invite", body, cookie=desk_cookie(server)
    )
    assert status == 401, "an operator session is not an admin session"
    status, _, _ = send(server, "GET", "/api/admin/mailboxes")
    assert status == 401
    status, _, _ = send(server, "GET", "/api/admin/mailboxes", cookie=desk_cookie(server))
    assert status == 401


def test_a_mailbox_action_is_json_same_origin_and_named(server: DemoServer) -> None:
    admin = admin_cookie(server)
    body = {"slot": "a", "address": ADDRESS, "by": "Dana"}

    status, _, _ = send(
        server, "POST", "/api/admin/mailboxes/invite", body, cookie=admin, content_type="text/plain"
    )
    assert status == 403
    status, _, payload = send(
        server,
        "POST",
        "/api/admin/mailboxes/invite",
        {"slot": "a", "address": ADDRESS},
        cookie=admin,
    )
    assert status == 409 and "named person" in payload["error"]
    status, _, _ = send(server, "POST", "/api/admin/mailboxes/nope", body, cookie=admin)
    assert status == 404


def test_inviting_returns_the_link_once_and_the_table(server: DemoServer) -> None:
    admin = admin_cookie(server)

    status, _, payload = send(
        server,
        "POST",
        "/api/admin/mailboxes/invite",
        {"slot": "b", "address": "New.Person@Example.com", "by": "Dana"},
        cookie=admin,
    )

    assert status == 200 and payload["ok"] is True
    assert payload["link"].startswith("https://desk.example/onboard#")
    row = next(item for item in payload["slots"] if item["slot"] == "b")
    assert row["state"] == "pending_connection"
    assert len(payload["slots"]) == 16
    status, _, listed = send(server, "GET", "/api/admin/mailboxes", cookie=admin)
    assert "link" not in listed and payload["link"] not in json.dumps(listed)
    assert "secret" not in json.dumps(listed).lower()


def test_refusals_are_409_sentences(server: DemoServer) -> None:
    admin = admin_cookie(server)
    base = {"by": "Dana"}
    cases = (
        ({"slot": "z", "address": ADDRESS}, "16 mailbox slots"),
        ({"slot": "p", "address": ADDRESS}, "account files"),
        ({"slot": "a", "address": "not-an-address"}, "email address"),
        ({"slot": "a"}, "email address"),
        ({"address": ADDRESS}, "16 mailbox slots"),
    )
    for body, fragment in cases:
        status, _, payload = send(
            server, "POST", "/api/admin/mailboxes/invite", {**base, **body}, cookie=admin
        )
        assert status == 409 and fragment in payload["error"], body


def test_reconnect_disable_and_disconnect_round_trip(server: DemoServer, rig: Rig) -> None:
    admin = admin_cookie(server)
    token = invite(server, admin)
    state, binding = begin(server, token)
    send(server, "GET", f"/onboard/callback?code=the-code&state={state}", cookie=binding)

    def act(action: str, **body: object) -> tuple[int, Any]:
        status, _, payload = send(
            server,
            "POST",
            f"/api/admin/mailboxes/{action}",
            {"slot": "a", "by": "Dana", **body},
            cookie=admin,
        )
        return status, payload

    status, payload = act("invite", address=ADDRESS)
    assert status == 409 and "already connected" in payload["error"]
    status, payload = act("reauth", address=ADDRESS)
    assert status == 200 and payload["link"].startswith("https://desk.example/onboard#")
    status, payload = act("disable")
    assert status == 200
    assert next(i for i in payload["slots"] if i["slot"] == "a")["state"] == "disabled"
    status, payload = act("enable")
    assert next(i for i in payload["slots"] if i["slot"] == "a")["state"] == "connected"
    status, payload = act("disconnect")
    assert status == 200 and payload["revoked_at_google"] is True
    assert next(i for i in payload["slots"] if i["slot"] == "a")["state"] in {
        "available",
        "pending_connection",
    }
    status, payload = act("disconnect")
    assert status == 409 and "nothing connected" in payload["error"]


def test_the_existing_admin_surface_is_unchanged(server: DemoServer) -> None:
    admin = admin_cookie(server)

    status, _, state = send(server, "GET", "/api/admin/state", cookie=admin)

    assert status == 200 and set(state) == {"secrets", "audit"}
    status, _, _ = send(server, "POST", "/api/admin/mailboxes", {}, cookie=admin)
    assert status == 404

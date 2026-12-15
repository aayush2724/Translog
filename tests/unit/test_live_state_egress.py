"""HTTP contract of /api/live/state's egress controls: gzip, ETag, 304.

The properties that matter are the negative ones: a conditional request must
never turn an unauthenticated or differently-scoped caller into a 304, and a
tag must never be honoured for bytes it does not name.
"""

from __future__ import annotations

import gzip
import http.client
import json

import pytest
from tests.unit.test_admin_all_accounts_view import (
    ROSTER,
    _enquiry,
    _seed_two_accounts_with_a_handler,
    _signup_cookie,
)
from tests.unit.test_admin_routes import (
    offline,  # noqa: F401 - autouse fixture sets the desk/admin tokens and stubs bootstrap
    server,  # noqa: F401 - the two-account MultiAccountSession server fixture
)

from translog_quote.interface.web.server import USERS_VAR, DemoServer

PATH = "/api/live/state"


def _get(
    desk: DemoServer, headers: dict[str, str] | None = None, path: str = PATH
) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", desk.server_address[1], timeout=5)
    try:
        connection.request("GET", path, headers=headers or {})
        response = connection.getresponse()
        body = response.read()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, body
    finally:
        connection.close()


@pytest.fixture
def desk(server: DemoServer, monkeypatch: pytest.MonkeyPatch) -> DemoServer:  # noqa: F811
    monkeypatch.setenv(USERS_VAR, ROSTER)
    server.invalidate_roster_cache()
    _seed_two_accounts_with_a_handler(server)
    for extra in range(40):
        request_id = f"account-a:R-PAD-{extra}"
        server.live.sessions["account-a"].requests[request_id] = _enquiry(request_id)
    return server


def _as(desk: DemoServer, email: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    return {"Cookie": _signup_cookie(desk, email), **(extra or {})}


def test_gzip_body_decodes_to_the_identity_body(desk: DemoServer) -> None:
    cookie = _as(desk, "opa@example.com")
    _, plain_headers, plain = _get(desk, cookie)
    status, headers, packed = _get(desk, {**cookie, "Accept-Encoding": "gzip"})
    assert status == 200
    assert "content-encoding" not in plain_headers
    assert headers["content-encoding"] == "gzip"
    assert int(headers["content-length"]) == len(packed) < len(plain)
    assert "accept-encoding" in headers["vary"].lower()
    assert "cookie" in headers["vary"].lower()
    assert headers["cache-control"] == "no-store"
    assert json.loads(gzip.decompress(packed)) == json.loads(plain)


@pytest.mark.parametrize("value", ["identity", "gzip;q=0", "br", ""])
def test_gzip_is_only_used_when_the_client_accepts_it(desk: DemoServer, value: str) -> None:
    cookie = _as(desk, "opa@example.com", {"Accept-Encoding": value})
    status, headers, body = _get(desk, cookie)
    assert status == 200
    assert "content-encoding" not in headers
    json.loads(body)


def test_matching_tag_gets_an_empty_304_with_headers(desk: DemoServer) -> None:
    cookie = _as(desk, "opa@example.com")
    _, headers, _ = _get(desk, cookie)
    etag = headers["etag"]
    status, again, body = _get(desk, {**cookie, "If-None-Match": etag})
    assert status == 304
    assert body == b""
    assert again["etag"] == etag
    assert again["cache-control"] == "no-store"
    assert "content-encoding" not in again
    assert "x-content-type-options" in again
    assert _get(desk, {**cookie, "If-None-Match": f'"nope", W/{etag}'})[0] == 304


def test_stale_tag_gets_a_full_200(desk: DemoServer) -> None:
    cookie = _as(desk, "opa@example.com")
    _, headers, _ = _get(desk, cookie)
    desk.live.sessions["account-a"].requests["account-a:R-NEW"] = _enquiry("account-a:R-NEW")
    status, fresh, body = _get(desk, {**cookie, "If-None-Match": headers["etag"]})
    assert status == 200
    assert fresh["etag"] != headers["etag"]
    assert "R-NEW" in body.decode()


def test_tag_is_bound_to_the_encoding(desk: DemoServer) -> None:
    cookie = _as(desk, "opa@example.com")
    _, plain, _ = _get(desk, cookie)
    _, packed, _ = _get(desk, {**cookie, "Accept-Encoding": "gzip"})
    assert plain["etag"] != packed["etag"]
    gz = {**cookie, "Accept-Encoding": "gzip"}
    assert _get(desk, {**gz, "If-None-Match": plain["etag"]})[0] == 200
    assert _get(desk, {**cookie, "If-None-Match": packed["etag"]})[0] == 200
    assert _get(desk, {**gz, "If-None-Match": packed["etag"]})[0] == 304


def test_unauthenticated_conditional_request_is_401_never_304(desk: DemoServer) -> None:
    cookie = _as(desk, "opa@example.com")
    _, headers, _ = _get(desk, cookie)
    for extra in ({"If-None-Match": headers["etag"]}, {"If-None-Match": "*"}):
        status, bad, body = _get(desk, extra)
        assert status == 401
        assert "etag" not in bad
        assert json.loads(body) == {"error": "unauthorized"}
    forged = {"Cookie": "translog_session=forged", "If-None-Match": headers["etag"]}
    assert _get(desk, forged)[0] == 401


def test_a_tag_never_crosses_users_or_mailbox_scope(desk: DemoServer) -> None:
    opa = _as(desk, "opa@example.com", {"Accept-Encoding": "gzip"})
    boss = _as(desk, "boss@example.com", {"Accept-Encoding": "gzip"})
    _, opa_headers, opa_body = _get(desk, opa)
    status, boss_headers, boss_body = _get(desk, {**boss, "If-None-Match": opa_headers["etag"]})
    assert status == 200
    assert boss_headers["etag"] != opa_headers["etag"]
    assert b"account-b" in gzip.decompress(boss_body)
    assert b"account-b" not in gzip.decompress(opa_body)
    assert _get(desk, {**boss, "If-None-Match": boss_headers["etag"]})[0] == 304
    assert _get(desk, {**opa, "If-None-Match": boss_headers["etag"]})[0] == 200


def test_selected_request_has_its_own_tag(desk: DemoServer) -> None:
    cookie = _as(desk, "opa@example.com")
    _, home, _ = _get(desk, cookie)
    status, picked, _ = _get(
        desk,
        {**cookie, "If-None-Match": home["etag"]},
        PATH + "?request_id=account-a:R-PAD-1",
    )
    assert status == 200
    assert picked["etag"] != home["etag"]


def test_other_endpoints_are_untouched(desk: DemoServer) -> None:
    status, headers, _ = _get(desk, {"Accept-Encoding": "gzip"}, "/health")
    assert status == 200
    assert "etag" not in headers
    assert "content-encoding" not in headers

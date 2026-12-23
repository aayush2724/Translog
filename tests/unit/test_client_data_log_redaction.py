"""Client data stays out of logs and URLs: the send log and the desk search.

Each test plants a canary in the client data and checks every captured log
record (message, arguments and rendered text). Each also asserts the line that
should still be there, so a silently broken log capture fails rather than passes.
"""

from __future__ import annotations

import http.client
import json
import logging
from typing import Any

import pytest
from tests.unit.seeded_login import login_cookie
from tests.unit.test_admin_routes import (
    call,
    offline,  # noqa: F401 - autouse fixture sets the desk/admin tokens and stubs bootstrap
    server,  # noqa: F401 - the two-account MultiAccountSession server fixture
)

from translog_quote.adapters.email.gmail_send import GmailEmailSink
from translog_quote.domain.email import OutboundMessage
from translog_quote.domain.shipment import RequestSource, ShipmentRecord
from translog_quote.domain.validation import ValidationResult
from translog_quote.domain.workflow import RequestState
from translog_quote.interface.web.live_session import LiveRequest
from translog_quote.interface.web.server import USERS_VAR, DemoServer

CANARY = "canary-c7d41e"
CLIENT = f"{CANARY}@client.example.com"
PASSWORD = "a-long-enough-pass"  # noqa: S105 - test value
ROSTER = (
    '{"boss@example.com": {"slot": "account-b", "role": "admin"}, '
    '"opa@example.com": {"slot": "account-a"}}'
)


def _leaks(caplog: pytest.LogCaptureFixture) -> list[str]:
    found = []
    for record in caplog.records:
        rendered = record.getMessage()
        if CANARY in rendered or CANARY in repr(record.args) or CANARY in str(record.msg):
            found.append(rendered)
    return found


# --- item 1: the send log -------------------------------------------------------


class _Transport:
    def post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"id": "gmail-1900", "threadId": "gmail-1900"}


def test_send_log_names_ids_never_recipient_or_subject(caplog: pytest.LogCaptureFixture) -> None:
    message = OutboundMessage(
        request_id="account-a:R-GMAIL-1",
        to_address=CLIENT,
        subject=f"Air freight quotation for {CANARY}",
        body_text=f"Dear {CANARY},\n",
    )
    with caplog.at_level(logging.DEBUG):
        GmailEmailSink(_Transport(), sender_address="desk@example.com").send(message)
    assert _leaks(caplog) == []
    lines = [r.getMessage() for r in caplog.records if "Gmail send accepted" in r.getMessage()]
    assert lines == ["Gmail send accepted: request=account-a:R-GMAIL-1 gmail_id=gmail-1900"]


# --- item 2: the desk search ----------------------------------------------------


def _seed(server: DemoServer) -> None:  # noqa: F811
    for account, client in (("account-a", "plain@client.example.com"), ("account-b", CLIENT)):
        request_id = f"{account}:R-GMAIL-{account[-1]}"
        server.live.sessions[account].requests[request_id] = LiveRequest(
            request_id=request_id,
            client_address=client,
            state=RequestState.EXTRACTED,
            record=ShipmentRecord(
                request_id=request_id, source=RequestSource.EMAIL, origin="BLR", destination="DXB"
            ),
            validation=ValidationResult(),
        )


def _raw_post(
    server: DemoServer,  # noqa: F811
    path: str,
    body: bytes,
    headers: dict[str, str],
) -> int:
    connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    try:
        connection.request("POST", path, body=body, headers=headers)
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


@pytest.fixture
def desk(server: DemoServer, monkeypatch: pytest.MonkeyPatch) -> DemoServer:  # noqa: F811
    monkeypatch.setenv(USERS_VAR, ROSTER)
    server.invalidate_roster_cache()
    _seed(server)
    return server


def test_search_text_travels_in_a_post_body_and_finds_the_same_requests(
    desk: DemoServer, caplog: pytest.LogCaptureFixture
) -> None:
    boss = login_cookie(desk, "boss@example.com", PASSWORD)
    operator = login_cookie(desk, "opa@example.com", PASSWORD)
    with caplog.at_level(logging.DEBUG):
        status, found, _ = call(desk, "POST", "/api/live/archive", {"q": CANARY}, cookie=boss)
        assert status == 200 and found["total"] == 1
        assert [row["request_id"] for row in found["items"]] == ["account-b:R-GMAIL-b"]
        # The operator's own mailbox only, exactly as the GET search scoped it.
        status, scoped, _ = call(desk, "POST", "/api/live/archive", {"q": CANARY}, cookie=operator)
        assert status == 200 and scoped["total"] == 0
        # Filters without text: the POST answers what the GET does.
        for cookie in (boss, operator):
            by_post = call(
                desk, "POST", "/api/live/archive", {"offset": 0, "limit": 10}, cookie=cookie
            )
            by_get = call(desk, "GET", "/api/live/archive?offset=0&limit=10", cookie=cookie)
            assert by_post[0] == by_get[0] == 200 and by_post[1] == by_get[1]
        # Bounds and refusals come from the same parser.
        status, refused, _ = call(
            desk, "POST", "/api/live/archive", {"stage": "nonsense"}, cookie=boss
        )
        assert status == 400 and "stage must be one of" in refused["error"]
        assert call(desk, "POST", "/api/live/archive", {"q": ["x"]}, cookie=boss)[0] == 400
        assert call(desk, "POST", "/api/live/archive", {"q": True}, cookie=boss)[0] == 400
    assert _leaks(caplog) == []
    assert any("POST /api/live/archive" in r.getMessage() for r in caplog.records)


def test_search_text_in_a_url_is_refused_and_not_logged(
    desk: DemoServer, caplog: pytest.LogCaptureFixture
) -> None:
    boss = login_cookie(desk, "boss@example.com", PASSWORD)
    with caplog.at_level(logging.DEBUG):
        status, refused, _ = call(desk, "GET", f"/api/live/archive?q={CANARY}", cookie=boss)
        assert status == 400 and "POST" in refused["error"]
        assert call(desk, "GET", "/api/live/archive?q=", cookie=boss)[0] == 200
    assert _leaks(caplog) == []
    assert any("GET /api/live/archive " in r.getMessage() for r in caplog.records)


def test_search_post_keeps_the_sign_in_and_cross_site_checks(desk: DemoServer) -> None:
    body = json.dumps({"q": CANARY}).encode()
    assert call(desk, "POST", "/api/live/archive", {"q": CANARY})[0] == 401
    boss = login_cookie(desk, "boss@example.com", PASSWORD)
    json_headers = {"Content-Type": "application/json", "Cookie": boss}
    assert _raw_post(desk, "/api/live/archive", body, json_headers) == 200
    assert (
        _raw_post(desk, "/api/live/archive", body, {**json_headers, "Content-Type": "text/plain"})
        == 403
    )
    assert (
        _raw_post(desk, "/api/live/archive", body, {**json_headers, "Host": "evil.example"}) == 403
    )
    assert _raw_post(desk, "/api/live/archive", b"[1]", json_headers) == 400
    # JSON allows a lone surrogate, UTF-8 does not: a sentence, not a dropped connection.
    assert _raw_post(desk, "/api/live/archive", b'{"q": "\\ud800"}', json_headers) == 400


def test_search_post_is_a_read_that_maintenance_mode_still_serves(desk: DemoServer) -> None:
    boss = login_cookie(desk, "boss@example.com", PASSWORD)
    desk.maintenance_read_only = True
    try:
        status, found, _ = call(desk, "POST", "/api/live/archive", {"q": CANARY}, cookie=boss)
        assert status == 200 and found["total"] == 1
        # Writes stay refused.
        assert call(desk, "POST", "/api/live/poll", {}, cookie=boss)[0] == 503
    finally:
        desk.maintenance_read_only = False


# --- item 3: failures at the desk's boundaries -----------------------------------


def _boom_translog(*_args: object, **_kwargs: object) -> Any:
    from translog_quote.errors import PermanentFailure

    try:
        raise ValueError(f"inner {CANARY}")
    except ValueError as inner:
        raise PermanentFailure(f"provider said {CANARY}") from inner


def _boom_validation(*_args: object, **_kwargs: object) -> Any:
    # pydantic's text includes the offending input: here, the canary.
    OutboundMessage(to_address=f"not an address {CANARY}", subject="s", body_text="b")
    raise AssertionError("unreachable")


BOOMS = {"PermanentFailure": _boom_translog, "ValidationError": _boom_validation}


def _assert_clean_failure_log(caplog: pytest.LogCaptureFixture, expected: str) -> str:
    """No canary anywhere, no traceback attached, and the expected line present."""
    assert _leaks(caplog) == []
    assert CANARY not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
    lines = [r.getMessage() for r in caplog.records if expected in r.getMessage()]
    assert len(lines) == 1, [r.getMessage() for r in caplog.records]
    return lines[0]


def test_describe_failure_names_class_place_and_cause_never_the_text() -> None:
    from translog_quote.observability import describe_failure

    try:
        _boom_translog()
    except Exception as exc:  # noqa: BLE001
        described = describe_failure(exc)
    assert CANARY not in described
    assert described.startswith("PermanentFailure raised in test_client_data_log_redaction.py:")
    assert described.endswith("in _boom_translog (cause: ValueError)")
    try:
        _boom_validation()
    except Exception as exc:  # noqa: BLE001
        described = describe_failure(exc)
    assert CANARY not in described and described.startswith("ValidationError raised in pydantic/")
    assert describe_failure(RuntimeError(CANARY)) == "RuntimeError"


def test_safe_id_passes_desk_identifiers_only() -> None:
    from translog_quote.observability import safe_id

    for good in ("acct-e2e:R-GMAIL-4506296988", "R-DEMO-A", "account-b", "a"):
        assert safe_id(good) == good
    assert safe_id(None) == "-"
    key = "sk-or-v1-" + "0123456789abcdef" * 4
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"
    for bad in (CLIENT, f"two words {CANARY}", "", 7, "x" * 33, key, jwt, "a:b:R-1", "R-"):
        assert safe_id(bad) == "<invalid>"


@pytest.mark.parametrize("kind", sorted(BOOMS))
def test_a_failed_live_action_logs_request_class_and_place_only(
    desk: DemoServer, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from translog_quote.interface.web import server as server_module

    monkeypatch.setitem(server_module._LIVE_ACTIONS, "poll", BOOMS[kind])
    boss = login_cookie(desk, "boss@example.com", PASSWORD)
    with caplog.at_level(logging.DEBUG):
        status, answer, _ = call(
            desk, "POST", "/api/live/poll", {"request_id": "account-b:R-GMAIL-b"}, cookie=boss
        )
    assert status == 500 and answer == {"error": kind}
    line = _assert_clean_failure_log(caplog, "for request account-b:R-GMAIL-b")
    assert f": {kind} at interface/web/server.py:" in line and "live action poll" in line.lower()


@pytest.mark.parametrize("kind", sorted(BOOMS))
def test_a_failed_quotation_preview_logs_request_class_and_place_only(
    desk: DemoServer, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(desk.live, "preview_quotation", BOOMS[kind])
    boss = login_cookie(desk, "boss@example.com", PASSWORD)
    with caplog.at_level(logging.DEBUG):
        status, _, _ = call(
            desk,
            "POST",
            "/api/live/quotation/preview",
            {"request_id": "account-b:R-GMAIL-b", "client_note": CANARY},
            cookie=boss,
        )
    assert status == 500
    line = _assert_clean_failure_log(caplog, "quotation preview for request account-b:R-GMAIL-b")
    assert f": {kind} at interface/web/server.py:" in line


@pytest.mark.parametrize("kind", sorted(BOOMS))
def test_a_failed_secret_rotation_logs_class_and_place_only(
    desk: DemoServer, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from tests.unit.test_admin_routes import admin_cookie

    assert desk.admin is not None
    monkeypatch.setattr(desk.admin, "rotate", BOOMS[kind])
    cookie = admin_cookie(desk)
    with caplog.at_level(logging.DEBUG):
        status, _, _ = call(
            desk,
            "POST",
            "/api/admin/secrets/rotate",
            {"kind": "dashboard", "current": CANARY, "new": CANARY, "by": "Admin"},
            cookie=cookie,
        )
    assert status == 500
    line = _assert_clean_failure_log(caplog, "dmin action secrets/rotate")
    assert f": {kind} at interface/web/server.py:" in line


def test_a_failed_mailbox_action_logs_slot_placeholder_class_and_place_only(
    desk: DemoServer, caplog: pytest.LogCaptureFixture
) -> None:
    from types import SimpleNamespace

    from tests.unit.test_admin_routes import admin_cookie

    cookie = admin_cookie(desk)
    desk.onboarding = SimpleNamespace(create_invite=_boom_validation)  # type: ignore[assignment]
    try:
        with caplog.at_level(logging.DEBUG):
            status, _, _ = call(
                desk,
                "POST",
                "/api/admin/mailboxes/invite",
                {"by": "Admin", "slot": f"{CANARY} slot", "address": CLIENT},
                cookie=cookie,
            )
    finally:
        desk.onboarding = None
    assert status == 500
    line = _assert_clean_failure_log(caplog, "mailbox action invite for slot <invalid>")
    assert ": ValidationError at interface/web/server.py:" in line


def test_failed_onboarding_steps_log_class_and_place_only(
    desk: DemoServer, caplog: pytest.LogCaptureFixture
) -> None:
    from types import SimpleNamespace

    desk.onboarding = SimpleNamespace(  # type: ignore[assignment]
        complete=_boom_translog, inspect=_boom_validation
    )
    try:
        with caplog.at_level(logging.DEBUG):
            connection = http.client.HTTPConnection("127.0.0.1", desk.server_address[1], timeout=5)
            connection.request("GET", f"/onboard/callback?code={CANARY}&state={CANARY}")
            callback = connection.getresponse()
            callback.read()
            connection.close()
            inspected = call(desk, "POST", "/onboard/inspect", {"link": CANARY})[0]
    finally:
        desk.onboarding = None
    assert callback.status == 302 and inspected == 503
    assert _leaks(caplog) == [] and CANARY not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        m.startswith("Unhandled failure completing an onboarding callback: PermanentFailure at ")
        for m in messages
    ), messages
    assert any(
        m.startswith("Unhandled failure in onboarding inspect: ValidationError at ")
        for m in messages
    ), messages


def test_a_failed_live_pickup_after_connecting_logs_class_and_place_only(
    tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    from tests.unit.test_onboarding_service import Rig

    from translog_quote.interface.web.onboarding import Outcome

    rig = Rig(tmp_path)
    rig.service._on_connected = _boom_translog
    with caplog.at_level(logging.DEBUG):
        outcome, _ = rig.finish(rig.invite())
    assert outcome is Outcome.CONNECTED
    line = _assert_clean_failure_log(caplog, "Slot a connected but could not be picked up live")
    assert ": PermanentFailure at interface/web/onboarding.py:" in line

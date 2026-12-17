"""Who may decide an ambiguous message: individually named, and only in their mailbox."""

from __future__ import annotations

from types import SimpleNamespace

from translog_quote.interface.web import server
from translog_quote.interface.web.live_session import LiveSequenceError

KEY = "signing-key-for-tests"


class StubLive:
    def __init__(self, owner: dict[str, str]) -> None:
        self.owner = owner

    def ambiguous_account(self, ref: str) -> str:
        if ref not in self.owner:
            raise LiveSequenceError("There is no ambiguous message with that reference.")
        return self.owner[ref]


def handler(username: str | None, *, bind: str = "0.0.0.0"):
    sent: list[tuple[dict[str, object], int]] = []
    cookie = None
    if username is not None:
        cookie = f"{server._SESSION_COOKIE}={server._mint_user_session(KEY, username)}"
    stub = SimpleNamespace(
        headers={"Cookie": cookie} if cookie else {},
        _demo=SimpleNamespace(server_address=(bind, 8080), session_floor=lambda _user: 0),
        _dashboard_credential=lambda: SimpleNamespace(key=KEY),
        _roster_allows=lambda _user: (
            True
        ),  # the roster check is exercised in test_roster_session_revocation
        _floor_unavailable=False,
        _session_allows=lambda user, cookie: server.DemoRequestHandler._session_allows(
            stub, user, cookie
        ),
        _send_unauthorized=lambda: server.DemoRequestHandler._send_unauthorized(stub),
        _send_json=lambda payload, status=200: sent.append((payload, status)),
        _require_individual=lambda body: server.DemoRequestHandler._require_individual(stub, body),
    )
    return stub, sent


def authorize(stub, live, slot, body) -> bool:
    return server.DemoRequestHandler._authorize_ambiguous(stub, live, slot, body)


def test_the_audited_name_is_the_signed_in_person_not_the_one_in_the_body() -> None:
    stub, _ = handler("sam@example.test")
    body: dict[str, object] = {"ref": "r1", "by": "someone else"}
    assert authorize(stub, StubLive({"r1": "f"}), None, body)
    assert body["by"] == "sam@example.test"


def test_a_mailbox_operator_cannot_touch_another_mailboxs_message() -> None:
    stub, sent = handler("sam@example.test")
    live = StubLive({"r1": "g"})
    assert not authorize(stub, live, "f", {"ref": "r1"})
    assert sent == [({"error": "unauthorized"}, 403)]


def test_an_unknown_reference_reveals_nothing_to_a_scoped_operator() -> None:
    stub, sent = handler("sam@example.test")
    assert not authorize(stub, StubLive({}), "f", {"ref": "nope"})
    assert sent == [({"error": "unauthorized"}, 403)]


def test_a_scoped_operator_cannot_attach_to_a_request_of_another_mailbox() -> None:
    stub, sent = handler("sam@example.test")
    live = StubLive({"r1": "f"})
    body = {"ref": "r1", "action": "attach", "request_id": "g:R-1"}
    assert not authorize(stub, live, "f", body)
    assert sent[0][1] == 403
    assert authorize(stub, live, "f", {"ref": "r1", "action": "attach", "request_id": "f:R-1"})


def test_the_shared_dashboard_token_session_cannot_decide_even_with_a_typed_name() -> None:
    stub, sent = handler(None)  # credential configured, but no per-user session
    body: dict[str, object] = {"ref": "r1", "by": "Sam"}
    assert not authorize(stub, StubLive({"r1": "g"}), None, body)
    assert sent[0][1] == 403 and "own account" in str(sent[0][0]["error"])  # says what to do
    assert body["by"] == "Sam"  # nothing was rewritten on refusal


def test_a_forged_or_expired_session_cannot_decide() -> None:
    stub, sent = handler("sam@example.test")
    stub.headers = {"Cookie": f"{server._SESSION_COOKIE}=1.sam@example.test.deadbeef"}
    assert not authorize(stub, StubLive({"r1": "f"}), "f", {"ref": "r1"})
    assert sent[0][1] == 403


def test_an_expired_session_cannot_decide() -> None:
    stub, sent = handler(None)
    stale = server._mint_user_session(KEY, "sam@example.test", now=1_000)  # long expired
    stub.headers = {"Cookie": f"{server._SESSION_COOKIE}={stale}"}
    assert not authorize(stub, StubLive({"r1": "f"}), "f", {"ref": "r1"})
    assert sent[0][1] == 403


def test_authentication_off_never_means_anonymous_on_a_public_bind() -> None:
    stub, sent = handler(None, bind="0.0.0.0")
    stub._dashboard_credential = lambda: None
    assert not authorize(stub, StubLive({"r1": "g"}), None, {"ref": "r1", "by": "Sam"})
    assert sent == [({"error": "unauthorized"}, 403)]


def test_with_authentication_off_on_loopback_the_typed_name_is_used() -> None:
    stub, sent = handler(None, bind="127.0.0.1")
    stub._dashboard_credential = lambda: None
    body: dict[str, object] = {"ref": "r1", "by": "Sam"}
    assert authorize(stub, StubLive({"r1": "g"}), None, body)
    assert body["by"] == "Sam" and not sent

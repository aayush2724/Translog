"""401 versus 304: the egress controls and session revocation together.

A conditional request must never turn a signed-out, removed or re-scoped session
into a 304, whatever tag it presents. Synthetic fixtures only.
"""

from __future__ import annotations

import gzip
import json

import pytest
from tests.unit.test_admin_all_accounts_view import ROSTER, _signup_cookie
from tests.unit.test_admin_console import ENV_DESK
from tests.unit.test_admin_routes import (
    _cookie,
    call,
    offline,  # noqa: F401 - autouse fixture sets the desk/admin tokens and stubs bootstrap
    server,  # noqa: F401 - the two-account MultiAccountSession server fixture
)
from tests.unit.test_live_state_egress import PATH, _as, _get, desk  # noqa: F401 - desk is a fixture

from translog_quote.interface.web.server import USERS_VAR, DemoServer

REMOVED = '{"boss@example.com": {"slot": "account-b", "role": "admin"}}'
GZ = {"Accept-Encoding": "gzip"}


def _roster(desk: DemoServer, monkeypatch: pytest.MonkeyPatch, value: str) -> None:  # noqa: F811
    monkeypatch.setenv(USERS_VAR, value)
    desk.invalidate_roster_cache()


@pytest.mark.parametrize("accept", [{}, GZ])
def test_removed_operator_with_a_valid_tag_gets_401_not_304(
    desk: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    accept: dict[str, str],
) -> None:
    cookie = _as(desk, "opa@example.com", accept)
    status, headers, _ = _get(desk, cookie)
    assert status == 200
    tag = headers["etag"]
    assert _get(desk, {**cookie, "If-None-Match": tag})[0] == 304  # valid while on the roster
    _roster(desk, monkeypatch, REMOVED)
    for presented in (tag, f"W/{tag}", f'"other", {tag}', "*"):
        status, bad, body = _get(desk, {**cookie, "If-None-Match": presented})
        assert status == 401, presented
        assert json.loads(body) == {"error": "unauthorized"}
        assert "etag" not in bad
        assert "content-encoding" not in bad
        assert "x-content-type-options" in bad  # the standard security headers ride along


def test_every_protected_read_is_401_for_a_removed_operator_with_a_tag(
    desk: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cookie = _as(desk, "opa@example.com", GZ)
    _, headers, _ = _get(desk, cookie)
    _roster(desk, monkeypatch, REMOVED)
    sent = {**cookie, "If-None-Match": headers["etag"]}
    for path in (
        PATH,
        PATH + "?request_id=account-a:R-PAD-1",
        "/api/live/archive",
        "/api/live/original?request_id=account-a:R-PAD-1",
        "/api/state",
    ):
        assert _get(desk, sent, path)[0] == 401, path


def test_re_adding_the_operator_makes_the_same_tag_valid_again(
    desk: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cookie = _as(desk, "opa@example.com", GZ)
    _, headers, _ = _get(desk, cookie)
    _roster(desk, monkeypatch, REMOVED)
    assert _get(desk, {**cookie, "If-None-Match": headers["etag"]})[0] == 401
    _roster(desk, monkeypatch, ROSTER)
    assert _get(desk, {**cookie, "If-None-Match": headers["etag"]})[0] == 304


def test_a_mailbox_change_never_validates_the_old_tag(
    desk: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cookie = _as(desk, "opa@example.com", GZ)
    _, before, body_before = _get(desk, cookie)
    assert b"account-a" in gzip.decompress(body_before)
    _roster(desk, monkeypatch, '{"opa@example.com": {"slot": "account-b"}}')
    status, after, body = _get(desk, {**cookie, "If-None-Match": before["etag"]})
    assert status == 200
    assert after["etag"] != before["etag"]
    text = gzip.decompress(body).decode()
    assert "account-b" in text
    assert "R-PAD" not in text  # none of account-a's requests carry over
    assert _get(desk, {**cookie, "If-None-Match": after["etag"]})[0] == 304


def test_active_operator_and_administrator_keep_their_own_304s(
    desk: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opa = _as(desk, "opa@example.com", GZ)
    boss = _as(desk, "boss@example.com", GZ)
    _, opa_h, _ = _get(desk, opa)
    _, boss_h, boss_body = _get(desk, boss)
    assert opa_h["etag"] != boss_h["etag"]
    assert _get(desk, {**opa, "If-None-Match": opa_h["etag"]})[0] == 304
    assert _get(desk, {**boss, "If-None-Match": boss_h["etag"]})[0] == 304
    assert json.loads(gzip.decompress(boss_body))["is_admin"] is True
    # neither can borrow the other's tag
    assert _get(desk, {**opa, "If-None-Match": boss_h["etag"]})[0] == 200
    assert _get(desk, {**boss, "If-None-Match": opa_h["etag"]})[0] == 200
    # removing the operator leaves the administrator's conditional reads intact
    _roster(desk, monkeypatch, REMOVED)
    assert _get(desk, {**opa, "If-None-Match": opa_h["etag"]})[0] == 401
    assert _get(desk, {**boss, "If-None-Match": boss_h["etag"]})[0] == 304


def test_demoted_administrator_cannot_reuse_the_admin_tag(
    desk: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boss = _as(desk, "boss@example.com", GZ)
    _, headers, _ = _get(desk, boss)
    _roster(desk, monkeypatch, '{"boss@example.com": {"slot": "account-b"}}')
    status, after, body = _get(desk, {**boss, "If-None-Match": headers["etag"]})
    assert status == 200
    assert after["etag"] != headers["etag"]
    assert json.loads(gzip.decompress(body))["is_admin"] is False


def test_shared_session_keeps_conditional_reads_and_cannot_borrow_operator_tags(
    desk: DemoServer,  # noqa: F811
) -> None:
    status, _, set_cookie = call(desk, "POST", "/login", {"password": ENV_DESK})
    assert status == 200
    shared = {"Cookie": _cookie(set_cookie), **GZ}
    opa = _as(desk, "opa@example.com", GZ)
    _, opa_h, _ = _get(desk, opa)
    status, shared_h, _ = _get(desk, shared)
    assert status == 200
    assert _get(desk, {**shared, "If-None-Match": shared_h["etag"]})[0] == 304
    assert _get(desk, {**shared, "If-None-Match": opa_h["etag"]})[0] == 200


class _Store:
    """A stand-in for the dynamic roster store (email -> slot)."""

    def __init__(self) -> None:
        self.entries: dict[str, str] = {}

    def all(self) -> dict[str, str]:
        return dict(self.entries)

    def set_slot(self, email: str, slot: str) -> None:
        self.entries[email] = slot


def test_dynamic_roster_30_second_window_then_401_with_the_same_tag(
    desk: DemoServer,  # noqa: F811
) -> None:
    store = _Store()
    store.entries["dyn@example.com"] = "account-a"
    desk.roster_store = store  # type: ignore[assignment]
    desk.invalidate_roster_cache()
    cookie = {"Cookie": _signup_cookie(desk, "dyn@example.com"), **GZ}
    _, headers, _ = _get(desk, cookie)
    sent = {**cookie, "If-None-Match": headers["etag"]}
    assert _get(desk, sent)[0] == 304
    del store.entries["dyn@example.com"]
    # Documented bound: the dynamic store is read at most once per 30 s, so inside
    # that window the removal is not yet seen and the tag still matches...
    assert _get(desk, sent)[0] == 304
    # ...and once the cache turns over the same tag is a 401, never a 304.
    desk._roster_cache_at -= 31.0  # noqa: SLF001 - age the cache past its 30 s window
    assert _get(desk, sent)[0] == 401


def test_a_failed_dynamic_roster_read_is_401_not_304(desk: DemoServer) -> None:  # noqa: F811
    store = _Store()
    store.entries["dyn@example.com"] = "account-a"
    desk.roster_store = store  # type: ignore[assignment]
    desk.invalidate_roster_cache()
    cookie = {"Cookie": _signup_cookie(desk, "dyn@example.com"), **GZ}
    _, headers, _ = _get(desk, cookie)
    store.entries.clear()  # the contract: a failed read comes back empty
    desk.invalidate_roster_cache()
    assert _get(desk, {**cookie, "If-None-Match": headers["etag"]})[0] == 401

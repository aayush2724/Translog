"""Dynamic operator roster: runtime-writable email→slot map merged with TRANSLOG_USERS.

Security property: an email in the dynamic store can sign up and is scoped to
its slot; the static env-var entry still works; an email in neither is refused.
Merge property: env-var wins on conflict; dynamic-only entry appears.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from tests.unit.seeded_login import seed_password
from tests.unit.test_admin_routes import (
    admin_cookie,
    call,
    offline,  # noqa: F401 - autouse fixture
    server,  # noqa: F401 - fixture
)

from translog_quote.interface.web.roster_store import FileRosterStore
from translog_quote.interface.web.server import USERS_VAR

if TYPE_CHECKING:
    from translog_quote.interface.web.server import DemoServer

#: Static roster — only alice is here.
STATIC_ROSTER = '{"alice@acme.com": {"slot": "account-a"}}'
GOOD_PASSWORD = "a-long-enough-pass"  # noqa: S105 - test value


def sign_in(srv: DemoServer, email: str, password: str) -> tuple[int, dict[str, Any], str | None]:
    """Seed a synthetic password for ``email`` and sign in through ``/login``."""
    seed_password(srv, email, password)
    return call(srv, "POST", "/login", {"username": email, "password": password})


# --- FileRosterStore backend -------------------------------------------------------


def test_file_roster_store_round_trips_a_slot(tmp_path: Path) -> None:
    store = FileRosterStore(tmp_path)
    assert store.all() == {}

    store.set_slot("carol@acme.com", "account-c")
    assert store.all() == {"carol@acme.com": "account-c"}


def test_file_roster_store_overwrites_a_slot(tmp_path: Path) -> None:
    store = FileRosterStore(tmp_path)
    store.set_slot("carol@acme.com", "account-c")
    store.set_slot("carol@acme.com", "account-d")
    assert store.all() == {"carol@acme.com": "account-d"}


def test_file_roster_store_returns_empty_for_missing_file(tmp_path: Path) -> None:
    store = FileRosterStore(tmp_path / "nested" / "dir")
    assert store.all() == {}


def test_file_roster_store_returns_empty_for_corrupt_file(tmp_path: Path) -> None:
    path = tmp_path / "roster.json"
    path.write_text("not json", encoding="utf-8")
    store = FileRosterStore(tmp_path)
    assert store.all() == {}


# --- full_roster merge -------------------------------------------------------------


def test_dynamic_only_entry_appears_in_full_roster(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, STATIC_ROSTER)
    assert server.roster_store is not None
    server.roster_store.set_slot("carol@acme.com", "account-c")
    server.invalidate_roster_cache()

    roster = server.full_roster()
    assert roster.get("alice@acme.com") == {"slot": "account-a"}  # static still there
    assert roster.get("carol@acme.com") == {"slot": "account-c"}  # dynamic entry appears


def test_env_var_wins_on_conflict(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, STATIC_ROSTER)
    assert server.roster_store is not None
    # Dynamic entry claims alice should be on account-p — env-var must win.
    server.roster_store.set_slot("alice@acme.com", "account-p")
    server.invalidate_roster_cache()

    roster = server.full_roster()
    assert roster["alice@acme.com"] == {"slot": "account-a"}  # env var wins


def test_admin_role_is_parsed_only_from_the_static_roster(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # role=admin is carried through from TRANSLOG_USERS; a plain operator keeps
    # the minimal {"slot": ...} shape; a dynamically added operator is never an
    # admin (the dynamic store has no role to grant).
    monkeypatch.setenv(
        USERS_VAR,
        '{"boss@acme.com": {"slot": "account-b", "role": "admin"}, '
        '"alice@acme.com": {"slot": "account-a"}}',
    )
    assert server.roster_store is not None
    server.roster_store.set_slot("carol@acme.com", "account-c")
    server.invalidate_roster_cache()

    roster = server.full_roster()
    assert roster["boss@acme.com"] == {"slot": "account-b", "role": "admin"}
    assert roster["alice@acme.com"] == {"slot": "account-a"}  # no role key
    assert "role" not in roster["carol@acme.com"]  # dynamic entry is never admin


# --- signup gate with dynamic roster -----------------------------------------------


def test_dynamic_roster_email_can_sign_in(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, STATIC_ROSTER)
    assert server.roster_store is not None
    server.roster_store.set_slot("carol@acme.com", "account-b")
    server.invalidate_roster_cache()

    status, _, _ = sign_in(server, "carol@acme.com", GOOD_PASSWORD)
    assert status == 200


def test_email_in_neither_roster_cannot_sign_in(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, STATIC_ROSTER)
    server.invalidate_roster_cache()

    status, _, _ = sign_in(server, "stranger@evil.com", GOOD_PASSWORD)
    assert status == 401


# --- POST /api/admin/users/add -----------------------------------------------------


def test_roster_add_requires_admin_auth(
    server: DemoServer,  # noqa: F811
) -> None:
    status, _, _ = call(
        server,
        "POST",
        "/api/admin/users/add",
        {"email": "carol@acme.com", "by": "Admin"},
    )
    assert status == 401


def test_roster_add_rejects_static_roster_email(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, STATIC_ROSTER)
    cookie = admin_cookie(server)
    status, payload, _ = call(
        server,
        "POST",
        "/api/admin/users/add",
        {"email": "alice@acme.com", "by": "Admin"},
        cookie=cookie,
    )
    assert status == 409
    assert "static" in str(payload["error"])


def test_roster_add_auto_assigns_first_free_slot(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Static roster has account-a taken. First free slot should be account-b.
    monkeypatch.setenv(USERS_VAR, STATIC_ROSTER)
    cookie = admin_cookie(server)
    status, payload, _ = call(
        server,
        "POST",
        "/api/admin/users/add",
        {"email": "carol@acme.com", "by": "Admin"},
        cookie=cookie,
    )
    assert status == 200
    assert payload["email"] == "carol@acme.com"
    assert payload["slot"] == "account-b"  # account-a taken by static roster


def test_roster_add_then_signup_works(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, STATIC_ROSTER)
    cookie = admin_cookie(server)
    add_status, _, _ = call(
        server,
        "POST",
        "/api/admin/users/add",
        {"email": "carol@acme.com", "by": "Admin"},
        cookie=cookie,
    )
    assert add_status == 200

    # Cache is invalidated by the add route; carol should be able to sign in now.
    status, _, _ = sign_in(server, "carol@acme.com", GOOD_PASSWORD)
    assert status == 200


def test_roster_add_rejects_when_all_slots_taken(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fill all 16 slots in static roster.
    full = {f"op{i}@acme.com": {"slot": f"account-{c}"} for i, c in enumerate("abcdefghijklmnop")}
    import json

    monkeypatch.setenv(USERS_VAR, json.dumps(full))
    cookie = admin_cookie(server)
    status, payload, _ = call(
        server,
        "POST",
        "/api/admin/users/add",
        {"email": "newcomer@acme.com", "by": "Admin"},
        cookie=cookie,
    )
    assert status == 409
    assert "16" in str(payload["error"])


# --- GET /api/admin/users ----------------------------------------------------------


def test_roster_list_returns_static_and_dynamic_entries(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, STATIC_ROSTER)
    assert server.roster_store is not None
    server.roster_store.set_slot("carol@acme.com", "account-b")
    server.invalidate_roster_cache()

    cookie = admin_cookie(server)
    status, payload, _ = call(server, "GET", "/api/admin/users", cookie=cookie)
    assert status == 200
    entries = {e["email"]: e for e in payload["entries"]}
    assert entries["alice@acme.com"]["source"] == "static"
    assert entries["carol@acme.com"]["source"] == "dynamic"


def test_roster_list_requires_admin_auth(
    server: DemoServer,  # noqa: F811
) -> None:
    status, _, _ = call(server, "GET", "/api/admin/users")
    assert status == 401

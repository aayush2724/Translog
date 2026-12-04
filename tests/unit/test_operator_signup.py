"""Operators sign in with their own email + password.

The ``TRANSLOG_USERS`` roster decides who may sign in and which mailbox slot
each one sees; the password is not there. Each operator sets their own on
``/signup``, stored as a scrypt hash in the user store, and the shared dashboard
token is no longer typed — it only signs the session cookie.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from tests.unit.test_admin_routes import (
    ENV_DESK,
    admin_cookie,
    call,
    offline,  # noqa: F401 - autouse fixture: patches bootstrap, sets the tokens
    server,  # noqa: F401 - fixture
)

from translog_quote.interface.web.admin_store import hash_secret
from translog_quote.interface.web.server import USERS_VAR, _session_username
from translog_quote.interface.web.user_store import FileUserStore, UserRecord

if TYPE_CHECKING:
    from translog_quote.interface.web.server import DemoServer

#: A roster of two operators, each scoped to one of the fixture's mailboxes.
ROSTER = '{"alice@acme.com": {"slot": "account-a"}, "bob@acme.com": {"slot": "account-b"}}'
GOOD_PASSWORD = "a-long-enough-pass"  # noqa: S105 - test value, 18 chars


def signup(srv: DemoServer, email: str, password: str) -> tuple[int, dict[str, Any], str | None]:
    return call(srv, "POST", "/signup", {"username": email, "password": password})


def cookie_value(set_cookie: str | None) -> str:
    assert set_cookie, "a Set-Cookie header was expected"
    return set_cookie.split(";", 1)[0].partition("=")[2]


# --- the store ---------------------------------------------------------------------


def test_the_file_store_round_trips_a_password_and_clears_it(tmp_path: Path) -> None:
    store = FileUserStore(tmp_path)
    assert store.password("alice@acme.com") is None

    record = UserRecord(hash=hash_secret(GOOD_PASSWORD), created_at=datetime.now(UTC))
    store.set_password("alice@acme.com", record)
    assert store.password("alice@acme.com") == record

    store.clear("alice@acme.com")
    assert store.password("alice@acme.com") is None


# --- signup ------------------------------------------------------------------------


def test_signup_sets_a_password_and_signs_the_operator_in(
    server: DemoServer,  # noqa: F811 - imported pytest fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, ROSTER)
    status, payload, set_cookie = signup(server, "alice@acme.com", GOOD_PASSWORD)

    assert status == 200, payload
    # The cookie is a per-user session carrying the operator's email.
    assert _session_username(cookie_value(set_cookie), ENV_DESK) == "alice@acme.com"


def test_an_email_off_the_roster_cannot_sign_up(
    server: DemoServer,  # noqa: F811 - imported pytest fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, ROSTER)
    status, payload, _ = signup(server, "stranger@evil.com", GOOD_PASSWORD)

    assert status == 403
    assert "administrator" in str(payload["error"])


def test_a_second_signup_for_the_same_email_is_refused(
    server: DemoServer,  # noqa: F811 - imported pytest fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """First submit wins; a claimed email is not silently overwritten."""
    monkeypatch.setenv(USERS_VAR, ROSTER)
    assert signup(server, "alice@acme.com", GOOD_PASSWORD)[0] == 200

    status, payload, _ = signup(server, "alice@acme.com", "another-long-pass-x")
    assert status == 409
    assert "already set" in str(payload["error"])


def test_a_short_password_is_refused(
    server: DemoServer,  # noqa: F811 - imported pytest fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, ROSTER)
    status, payload, _ = signup(server, "alice@acme.com", "short")

    assert status == 400
    assert "at least" in str(payload["error"])


# --- login -------------------------------------------------------------------------


def test_an_operator_logs_in_with_the_password_they_set(
    server: DemoServer,  # noqa: F811 - imported pytest fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, ROSTER)
    assert signup(server, "alice@acme.com", GOOD_PASSWORD)[0] == 200

    status, _, set_cookie = call(
        server, "POST", "/login", {"username": "alice@acme.com", "password": GOOD_PASSWORD}
    )
    assert status == 200
    assert _session_username(cookie_value(set_cookie), ENV_DESK) == "alice@acme.com"


def test_a_wrong_password_is_rejected(
    server: DemoServer,  # noqa: F811 - imported pytest fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, ROSTER)
    assert signup(server, "alice@acme.com", GOOD_PASSWORD)[0] == 200

    status, _, _ = call(
        server, "POST", "/login", {"username": "alice@acme.com", "password": "not-the-password"}
    )
    assert status == 401


def test_a_roster_email_with_no_password_set_cannot_log_in(
    server: DemoServer,  # noqa: F811 - imported pytest fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A roster entry alone never signs anyone in — the password must be set."""
    monkeypatch.setenv(USERS_VAR, ROSTER)
    status, _, _ = call(
        server, "POST", "/login", {"username": "bob@acme.com", "password": GOOD_PASSWORD}
    )
    assert status == 401


def test_the_email_is_matched_case_insensitively(
    server: DemoServer,  # noqa: F811 - imported pytest fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, ROSTER)
    assert signup(server, "Alice@Acme.com", GOOD_PASSWORD)[0] == 200

    status, _, set_cookie = call(
        server, "POST", "/login", {"username": "ALICE@acme.COM", "password": GOOD_PASSWORD}
    )
    assert status == 200
    assert _session_username(cookie_value(set_cookie), ENV_DESK) == "alice@acme.com"


# --- fail closed on a missing slot -------------------------------------------------


def test_a_roster_email_with_no_slot_cannot_sign_up(
    server: DemoServer,  # noqa: F811 - imported pytest fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A roster typo that drops the slot must not admit an operator unscoped —
    an unscoped per-user session would see every mailbox, the exact leak this
    scoping prevents. Signup fails closed, the same refusal as an unknown email.
    """
    monkeypatch.setenv(USERS_VAR, '{"nobody@acme.com": {}}')
    status, payload, _ = signup(server, "nobody@acme.com", GOOD_PASSWORD)

    assert status == 403
    assert "administrator" in str(payload["error"])


def test_a_roster_email_with_no_slot_cannot_log_in(
    server: DemoServer,  # noqa: F811 - imported pytest fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if a password were already on file, losing the slot locks the
    operator out rather than widening them to the all-accounts view."""
    # Set the password under a good roster, then blank the slot underneath it.
    monkeypatch.setenv(USERS_VAR, ROSTER)
    assert signup(server, "alice@acme.com", GOOD_PASSWORD)[0] == 200

    monkeypatch.setenv(USERS_VAR, '{"alice@acme.com": {}}')
    status, _, _ = call(
        server, "POST", "/login", {"username": "alice@acme.com", "password": GOOD_PASSWORD}
    )
    assert status == 401


# --- admin reset -------------------------------------------------------------------


def test_admin_reset_lets_an_operator_sign_up_again(
    server: DemoServer,  # noqa: F811 - imported pytest fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, ROSTER)
    assert signup(server, "alice@acme.com", GOOD_PASSWORD)[0] == 200
    assert signup(server, "alice@acme.com", GOOD_PASSWORD)[0] == 409, "claimed"

    admin = admin_cookie(server)
    status, _, _ = call(
        server, "POST", "/api/admin/users/reset", {"username": "alice@acme.com"}, cookie=admin
    )
    assert status == 200

    # The email is free to be claimed again, with a new password.
    assert signup(server, "alice@acme.com", "a-fresh-long-pass")[0] == 200


def test_the_reset_endpoint_is_closed_without_an_admin_session(
    server: DemoServer,  # noqa: F811 - imported pytest fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(USERS_VAR, ROSTER)
    status, _, _ = call(server, "POST", "/api/admin/users/reset", {"username": "alice@acme.com"})
    assert status == 401

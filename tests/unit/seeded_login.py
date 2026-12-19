"""Synthetic credentials for tests: seed a password straight into the user store, then sign in
through the real ``/login`` route. Replaces driving the (now closed) ``/signup`` route."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from tests.unit.test_admin_routes import call

from translog_quote.interface.web.admin_store import hash_secret
from translog_quote.interface.web.user_store import UserRecord

if TYPE_CHECKING:
    from translog_quote.interface.web.server import DemoServer

SEED_PASSWORD = "a-long-enough-pass"  # noqa: S105 - synthetic test value


def seed_password(server: DemoServer, email: str, password: str = SEED_PASSWORD) -> None:
    """Store a scrypt hash for ``email`` directly (what an earlier signup used to do)."""
    assert server.user_store is not None
    server.user_store.set_password(
        email.strip().lower(),
        UserRecord(hash=hash_secret(password), created_at=datetime.now(UTC)),
    )


def login_cookie(server: DemoServer, email: str, password: str = SEED_PASSWORD) -> str:
    """Seed ``email``, sign in through ``POST /login``; returns the ``name=value`` cookie."""
    seed_password(server, email, password)
    status, payload, set_cookie = call(
        server, "POST", "/login", {"username": email, "password": password}
    )
    assert status == 200, f"login for {email} failed ({status}): {payload}"
    assert set_cookie, "a Set-Cookie header was expected"
    return set_cookie.split(";", 1)[0]

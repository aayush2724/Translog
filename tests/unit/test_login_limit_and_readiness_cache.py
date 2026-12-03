"""/login is throttled and /health/ready reuses its verdict (2026-10-24 review).

/login answered every guess at once, so the live 8-character dashboard token on
a public URL could be brute-forced. /health/ready is unauthenticated and opened
a new Redis connection per hit, so a loop could spend the Upstash quota.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import redis
from tests.unit.test_hosted_deployment import live_server, login  # noqa: F401 - fixture

from translog_quote.interface.web import server
from translog_quote.interface.web.server import DASHBOARD_TOKEN_VAR, _LoginLimiter

if TYPE_CHECKING:
    from translog_quote.interface.web.server import DemoServer


@pytest.fixture(autouse=True)
def _fresh_limiter_and_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_LOGIN_LIMITER", _LoginLimiter())
    monkeypatch.setattr(server, "_readiness_cache", None)


def test_the_limiter_blocks_after_the_allowed_failures_then_reopens() -> None:
    limiter = _LoginLimiter()
    for i in range(server._LOGIN_MAX_FAILURES):
        assert limiter.retry_after("1.2.3.4", now=1000.0 + i) == 0
        limiter.failed("1.2.3.4", now=1000.0 + i)

    assert limiter.retry_after("1.2.3.4", now=1010.0) > 0
    assert limiter.retry_after("5.6.7.8", now=1010.0) == 0, "per address"
    assert limiter.retry_after("1.2.3.4", now=1000.0 + server._LOGIN_WINDOW_SECONDS + 10) == 0


def test_a_success_clears_the_failures() -> None:
    limiter = _LoginLimiter()
    for i in range(server._LOGIN_MAX_FAILURES - 1):
        limiter.failed("ip", now=float(i))
    limiter.succeeded("ip")
    limiter.failed("ip", now=20.0)
    assert limiter.retry_after("ip", now=21.0) == 0


def test_login_answers_429_after_repeated_wrong_passwords_even_for_the_right_one(
    live_server: DemoServer,  # noqa: F811 - pytest fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DASHBOARD_TOKEN_VAR, "s3cret")
    for _ in range(server._LOGIN_MAX_FAILURES):
        assert login(live_server, password="wrong")[0] == 401

    assert login(live_server, password="wrong")[0] == 429
    assert login(live_server, password="s3cret")[0] == 429, "locked out, not guessable"


class _CountingRedis:
    pings = 0

    def ping(self) -> bool:
        type(self).pings += 1
        return True


def test_readiness_pings_redis_once_per_window(monkeypatch: pytest.MonkeyPatch) -> None:
    from translog_quote.config import Settings, WebCargoMode

    base = Settings(_env_file=None)  # type: ignore[call-arg]
    browser = base.model_copy(
        update={"webcargo": base.webcargo.model_copy(update={"mode": WebCargoMode.BROWSER})}
    )
    monkeypatch.setattr("translog_quote.config.load_settings", lambda: browser)
    _CountingRedis.pings = 0
    monkeypatch.setattr(redis.Redis, "from_url", lambda *a, **k: _CountingRedis())

    handler = server.DemoRequestHandler.__new__(server.DemoRequestHandler)
    results = [handler._readiness() for _ in range(25)]

    assert _CountingRedis.pings == 1
    assert all(r == ({"status": "ready", "mode": "browser", "redis": "ok"}, 200) for r in results)

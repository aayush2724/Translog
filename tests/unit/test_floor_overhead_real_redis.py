"""Floor enforcement against a REAL Redis (isolated unix-socket instance, synthetic data):
the Redis commands each authenticated route adds, under the production-style ACL, and the
latency the check costs. Skipped when no ``redis-server`` binary exists."""

from __future__ import annotations

import json
import statistics
import time

import pytest
from tests.unit.seeded_login import login_cookie
from tests.unit.test_admin_routes import (
    call,
    offline,  # noqa: F401 - autouse fixture
    server,  # noqa: F401 - fixture
)
from tests.unit.test_mailbox_intake_progress import redis_client  # noqa: F401 - fixture

from translog_quote.interface.web import server as server_module
from translog_quote.interface.web.server import USERS_VAR, DemoServer
from translog_quote.interface.web.user_store import USER_SESSION_FLOORS_KEY, RedisUserStore

#: What production's Upstash user refuses; HGET on the floors hash must still work.
RESTRICTED = ["on", ">pw", "~*", "&*", "+@all", "-type", "-scan", "-hkeys", "-acl", "-keys"]
ROSTER = json.dumps({"opa@example.com": {"slot": "account-a"}})


def _hget_calls(client: object) -> int:
    stats = client.info("commandstats")  # type: ignore[attr-defined]
    return int(stats.get("cmdstat_hget", {}).get("calls", 0))


@pytest.fixture
def redis_desk(server: DemoServer, redis_client, monkeypatch: pytest.MonkeyPatch):  # noqa: F811
    from redis import Redis

    monkeypatch.setenv(USERS_VAR, ROSTER)
    monkeypatch.setattr(server_module, "_LOGIN_LIMITER", server_module._LoginLimiter())
    redis_client.execute_command("ACL", "SETUSER", "appuser", *RESTRICTED)
    path = redis_client.connection_pool.connection_kwargs["path"]
    client = Redis(unix_socket_path=path, username="appuser", password="pw")
    server.user_store = RedisUserStore(client)
    return server, client, redis_client


ROUTES = [
    ("GET", "/api/live/state", None, 1),
    ("GET", "/api/live/archive", None, 1),
    ("GET", "/", None, 1),
    ("POST", "/api/live/poll", {}, 1),
    ("POST", "/api/live/quotation/preview", {"request_id": "account-a:R-X"}, 1),
    ("POST", "/api/live/request/confirm-enquiry", {"request_id": "account-a:R-X", "by": "x"}, 2),
    ("GET", "/api/live/original?request_id=account-a:R-X", None, 2),
]


@pytest.mark.parametrize(("method", "path", "body", "expected"), ROUTES)
def test_floor_reads_added_per_route(redis_desk, method, path, body, expected) -> None:
    desk, client, admin = redis_desk
    cookie = login_cookie(desk, "opa@example.com")
    admin.config_resetstat()
    call(desk, method, path, body, cookie=cookie)
    assert _hget_calls(admin) == expected, f"{method} {path}"
    assert not admin.execute_command("ACL", "LOG"), "a command the production ACL refuses"


def test_floor_reads_use_only_hget_and_work_under_the_production_acl(redis_desk) -> None:
    desk, client, admin = redis_desk
    cookie = login_cookie(desk, "opa@example.com")
    admin.config_resetstat()
    for _ in range(5):
        assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 200
    stats = admin.info("commandstats")
    names = {k.removeprefix("cmdstat_") for k in stats} - {
        "config|resetstat",
        "info",
        "acl|setuser",
    }
    assert "hget" in names and not ({"hset", "hdel", "hgetall", "set", "del"} & names), names


def test_a_floor_written_to_real_redis_revokes_at_once_and_an_outage_fails_closed(
    redis_desk,
) -> None:
    desk, client, admin = redis_desk
    cookie = login_cookie(desk, "opa@example.com")
    assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 200
    admin.hset(USER_SESSION_FLOORS_KEY, "opa@example.com", str(2**40))
    assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 401
    admin.hset(USER_SESSION_FLOORS_KEY, "opa@example.com", "garbage")
    assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 401
    admin.hdel(USER_SESSION_FLOORS_KEY, "opa@example.com")
    assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 200
    # a wrong-type key is a read failure, not "no floor": fail closed, then recover
    admin.delete(USER_SESSION_FLOORS_KEY)
    admin.set(USER_SESSION_FLOORS_KEY, "not-a-hash")
    assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 503
    admin.delete(USER_SESSION_FLOORS_KEY)
    assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 200


def test_latency_with_and_without_the_floor_read(
    redis_desk, capsys: pytest.CaptureFixture[str]
) -> None:
    desk, client, admin = redis_desk
    cookie = login_cookie(desk, "opa@example.com")
    real = DemoServer.session_floor

    def timed(n: int) -> list[float]:
        out = []
        for _ in range(n):
            t = time.perf_counter()
            assert call(desk, "GET", "/api/live/state", cookie=cookie)[0] == 200
            out.append((time.perf_counter() - t) * 1000)
        return out

    timed(20)
    with_floor = timed(200)
    DemoServer.session_floor = lambda self, u: 0  # type: ignore[method-assign,assignment]
    try:
        timed(20)
        without = timed(200)
    finally:
        DemoServer.session_floor = real  # type: ignore[method-assign]
    with capsys.disabled():
        print(
            "\nLATENCY GET /api/live/state (ms, 200 requests, unix-socket Redis, loopback HTTP): "
            f"with floor read median {statistics.median(with_floor):.2f} p95 "
            f"{sorted(with_floor)[189]:.2f}; no floor read median {statistics.median(without):.2f} "
            f"p95 {sorted(without)[189]:.2f}"
        )

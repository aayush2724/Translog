# ruff: noqa: F811
"""M5-S3: the reviewer on a server configured as production is: Redis as the durable backend,
so the operator passwords, session floors and the reviewer's own data all live in a real Redis,
reached as a user with production's denials. Synthetic accounts, users and records only; the
Redis is a throwaway local server inside the sandbox (skipped without a ``redis-server``)."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.unit.review_support import NOW, freeze_reviewer_clock, record
from tests.unit.seeded_login import login_cookie
from tests.unit.test_admin_all_accounts_view import GOOD_PASSWORD
from tests.unit.test_admin_routes import (  # noqa: F401 - offline is autouse
    _multi_settings,
    desk_cookie,
    offline,
)
from tests.unit.test_mailbox_intake_progress import redis_client  # noqa: F401 - fixture
from tests.unit.test_shadow_review_http import DAY, ROSTER, jget, post_verdict, req

from translog_quote.adapters.store import intent_shadow_keys as keys
from translog_quote.adapters.store.intent_shadow_redis import RedisIntentShadowStore
from translog_quote.config.settings import IntentShadowSettings
from translog_quote.interface.web.multi_account_session import MultiAccountSession
from translog_quote.interface.web.server import USERS_VAR, DemoServer
from translog_quote.interface.web.user_store import USER_PASSWORDS_KEY, USER_SESSION_FLOORS_KEY

RESTRICTED = ["on", ">pw", "~*", "&*", "+@all", "-type", "-scan", "-hkeys", "-acl", "-keys"]


@pytest.fixture
def wired(
    redis_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> Iterator[tuple[DemoServer, Any]]:
    from redis import Redis

    freeze_reviewer_clock(monkeypatch)
    redis_client.execute_command("ACL", "SETUSER", "appuser", *RESTRICTED)
    path = redis_client.connection_pool.connection_kwargs["path"]
    client = Redis(unix_socket_path=path, username="appuser", password="pw")
    monkeypatch.setattr("translog_quote.bootstrap.build_redis_client", lambda _s: client)
    monkeypatch.setattr("translog_quote.interface.jobs.shared_redis", lambda _s: client)
    monkeypatch.setenv(USERS_VAR, ROSTER)
    base = _multi_settings(tmp_path, "account-a", "account-b")
    settings = base.model_copy(
        update={
            "intent_shadow": IntentShadowSettings(
                enabled=True,
                accounts=frozenset({"account-a"}),
                max_inspections_per_account_per_day=100,
                review_enabled=True,
            ),
            "demo": base.demo.model_copy(update={"durable_backend": "redis"}),
        }
    )
    desk = MultiAccountSession.build(settings)
    instance = DemoServer(("127.0.0.1", 0), settings, live_session=desk)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    instance.invalidate_roster_cache()
    yield instance, client
    instance.shutdown()
    instance.server_close()


def _put(client: Any, account: str, *ids: str) -> list[str]:
    store = RedisIntentShadowStore(
        client, account_id=account, daily_inspections=100, retention_days=14, persist_evidence=False
    )
    for i, message_id in enumerate(ids):
        store.put(record(message_id, at=NOW + timedelta(seconds=i)))
    return [keys.message_digest(m) for m in ids]


def test_the_user_store_really_is_redis_and_the_reviewer_works_end_to_end(wired) -> None:
    server, client = wired
    assert type(server.user_store).__name__ == "RedisUserStore"
    a = _put(client, "account-a", "<a1@customer.test>", "<a2@customer.test>")
    b = _put(client, "account-b", "<b1@customer.test>")
    cookie = login_cookie(server, "opa@example.com", GOOD_PASSWORD)
    assert client.hexists(USER_PASSWORDS_KEY, "opa@example.com"), "the password hash is in Redis"
    status, data = jget(server, "/api/live/shadow/records?limit=50", cookie)
    assert status == 200 and {r["digest"] for r in data["rows"]} == set(a)
    assert data["config"]["mailbox_shadowed"] is True
    assert (
        post_verdict(
            server, cookie, day=DAY, digest=a[0], verdict="unclear", basis="telemetry_only"
        )[0]
        == 201
    )
    assert (
        post_verdict(
            server, cookie, day=DAY, digest=a[0], verdict="both_wrong", basis="telemetry_only"
        )[0]
        == 200
    )
    assert (
        post_verdict(
            server, cookie, day=DAY, digest=b[0], verdict="unclear", basis="telemetry_only"
        )[0]
        == 404
    )
    key = keys.verdicts_key("account-a", DAY)
    assert client.hlen(key) == 1 and 0 < client.ttl(key) <= 90 * 86400
    other = login_cookie(server, "bea@example.com", GOOD_PASSWORD)
    _, mine = jget(server, "/api/live/shadow/records?limit=50", other)
    assert {r["digest"] for r in mine["rows"]} == set(b) and mine["config"][
        "mailbox_shadowed"
    ] is False


def test_the_session_floor_and_roster_gates_hold_with_redis_state(wired) -> None:
    server, client = wired
    digests = _put(client, "account-a", "<a1@customer.test>")
    cookie = login_cookie(server, "opa@example.com", GOOD_PASSWORD)
    body = {"day": DAY, "digest": digests[0], "verdict": "unclear", "basis": "telemetry_only"}
    assert jget(server, "/api/live/shadow/records", cookie)[0] == 200
    # a revocation written to the real store voids the session on the very next request
    client.hset(USER_SESSION_FLOORS_KEY, "opa@example.com", int(time.time()) + 60)
    assert jget(server, "/api/live/shadow/records", cookie)[0] == 401
    assert post_verdict(server, cookie, **body)[0] == 401
    # a malformed stored floor voids it too, rather than being read as "no floor"
    client.hset(USER_SESSION_FLOORS_KEY, "opa@example.com", "garbage")
    assert jget(server, "/api/live/shadow/records", cookie)[0] == 401
    client.hdel(USER_SESSION_FLOORS_KEY, "opa@example.com")
    assert jget(server, "/api/live/shadow/records", cookie)[0] == 200, "clearing it restores access"
    assert client.exists(keys.verdicts_key("account-a", DAY)) == 0, "no verdict slipped through"
    # a forged cookie and the shared dashboard token never open a reviewer route
    assert (
        req(server, "GET", "/api/live/shadow/records", cookie="translog_session=forged")[0] == 401
    )
    assert jget(server, "/api/live/shadow/records", desk_cookie(server))[0] == 403


def test_origin_and_scoping_rules_hold_on_the_redis_backed_server(wired) -> None:
    server, client = wired
    digests = _put(client, "account-a", "<a1@customer.test>")
    cookie = login_cookie(server, "opa@example.com", GOOD_PASSWORD)
    body = {"day": DAY, "digest": digests[0], "verdict": "unclear", "basis": "telemetry_only"}
    status, _, text = req(
        server, "POST", "/api/live/shadow/verdict", cookie=cookie, body=body,
        headers={"Origin": "https://evil.example"}, same_origin=False,
    )  # fmt: skip
    assert (status, json.loads(text)) == (403, {"error": "forbidden"})
    assert client.exists(keys.verdicts_key("account-a", DAY)) == 0
    boss = login_cookie(server, "boss@example.com", GOOD_PASSWORD)
    _, summary = jget(server, "/api/live/shadow/summary?scope=all", boss)
    assert [m["mailbox"] for m in summary["mailboxes"]] == ["account-a", "account-b"]
    assert "digest" not in json.dumps(summary["mailboxes"])


def test_a_hosted_mailbox_and_an_empty_state_id_on_the_redis_backed_server(wired) -> None:
    server, client = wired
    session = server.live.sessions["account-a"]
    bare = _put(client, "account-a", "<bare@customer.test>")
    session.account = session.account.model_copy(update={"credential_source": "hosted"})
    state_id = session.account.state_id
    assert state_id != "account-a"
    own = _put(client, state_id, "<hosted@customer.test>")
    cookie = login_cookie(server, "opa@example.com", GOOD_PASSWORD)
    _, data = jget(server, "/api/live/shadow/records", cookie)
    assert [r["digest"] for r in data["rows"]] == own and bare[0] not in json.dumps(data)
    _put(client, "default", "<default@customer.test>")
    session.account = None
    assert jget(server, "/api/live/shadow/records", cookie) == (403, {"error": "forbidden"})

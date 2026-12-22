# ruff: noqa: F811
"""M5-S3 reviewer routes, exercised on the real server with synthetic data only.

Covers the authorization matrix, account isolation, privacy of every response, CSRF and
malformed input, Redis failure, command counts, and that Stage A behaviour (the desk's
live state, sign-in, the admin console) is exactly what it was with review switched off.
"""

from __future__ import annotations

import http.client
import json
import logging
from datetime import timedelta
from typing import Any

import pytest
from tests.unit.review_support import CANARY, NOW, FakeClock, KVRedis, record
from tests.unit.seeded_login import login_cookie, seed_password
from tests.unit.test_admin_all_accounts_view import GOOD_PASSWORD, _enquiry
from tests.unit.test_admin_routes import (
    admin_cookie,
    desk_cookie,
    offline,  # noqa: F401 - autouse fixture sets the desk/admin tokens and stubs bootstrap
    server,  # noqa: F401 - the two-account MultiAccountSession server fixture
)

from translog_quote import bootstrap
from translog_quote.adapters.store import intent_shadow_keys as keys
from translog_quote.adapters.store.intent_shadow_redis import RedisIntentShadowStore
from translog_quote.adapters.store.intent_shadow_review_redis import RedisShadowReviewStore
from translog_quote.config.settings import IntentShadowSettings, Settings
from translog_quote.interface.web import shadow_review
from translog_quote.interface.web.live_session import LiveRequest
from translog_quote.interface.web.server import USERS_VAR, DemoServer
from translog_quote.interface.web.user_store import SessionFloorUnavailableError

DAY = NOW.strftime("%Y%m%d")
ROSTER = json.dumps(
    {
        "boss@example.com": {"slot": "account-b", "role": "admin"},
        "opa@example.com": {"slot": "account-a"},
        "bea@example.com": {"slot": "account-b"},
        "zed@example.com": {"slot": "account-z"},
    }
)
HELD_MESSAGE = "<held@customer.test>"
NOTE = "Quotation intent or original conversation requires review: details unclear."
ROW_KEYS = {
    "digest", "at", "regex_intent", "candidate_kind", "candidate_rule", "model_outcome",
    "failure", "disagrees", "latency_ms", "model_calls", "prompt_tokens", "completion_tokens",
    "model_id", "rules_version", "evidence_state", "request_id", "bases", "my_verdict",
    "reason", "evidence",
}  # fmt: skip


def req(
    desk: DemoServer,
    method: str,
    path: str,
    *,
    cookie: str | None = None,
    body: Any = None,
    raw: bytes | None = None,
    headers: dict[str, str] | None = None,
    content_type: str | None = "application/json",
    same_origin: bool = True,
) -> tuple[int, dict[str, str], str]:
    connection = http.client.HTTPConnection("127.0.0.1", desk.server_address[1], timeout=5)
    try:
        sent = dict(headers or {})
        if method == "POST" and same_origin:  # what a browser's fetch from the page sends
            sent.setdefault("Origin", f"http://127.0.0.1:{desk.server_address[1]}")
        payload = (
            raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        )
        if payload is not None and content_type:
            sent.setdefault("Content-Type", content_type)
        if cookie:
            sent["Cookie"] = cookie
        connection.request(method, path, body=payload, headers=sent)
        response = connection.getresponse()
        text = response.read().decode("utf-8", "replace")
        return response.status, {k.lower(): v for k, v in response.getheaders()}, text
    finally:
        connection.close()


def jget(desk: DemoServer, path: str, cookie: str | None) -> tuple[int, Any]:
    status, _, text = req(desk, "GET", path, cookie=cookie)
    return status, json.loads(text)


def post_verdict(desk: DemoServer, cookie: str | None, **fields: Any) -> tuple[int, Any]:
    status, _, text = req(desk, "POST", "/api/live/shadow/verdict", cookie=cookie, body=fields)
    return status, json.loads(text)


class Rig:
    def __init__(
        self, desk: DemoServer, kv: KVRedis, clock: FakeClock, digests: dict[str, list[str]]
    ) -> None:
        self.desk, self.kv, self.clock, self.digests = desk, kv, clock, digests

    def cookie(self, email: str) -> str:
        return login_cookie(self.desk, email, GOOD_PASSWORD)

    def configure(self, **overrides: Any) -> None:
        settings = IntentShadowSettings(
            enabled=True,
            accounts=frozenset({"account-a"}),
            max_inspections_per_account_per_day=100,
            review_enabled=True,
            **overrides,
        )
        self.desk.review = shadow_review.ShadowReviewService(
            lambda account: RedisShadowReviewStore(
                self.kv, account_id=account, verdict_retention_days=90
            ),
            settings,
            clock=self.clock,
        )


@pytest.fixture
def rig(server: DemoServer, monkeypatch: pytest.MonkeyPatch) -> Rig:  # noqa: F811
    monkeypatch.setenv(USERS_VAR, ROSTER)
    server.invalidate_roster_cache()
    clock, kv = FakeClock(), None
    kv = KVRedis(clock)
    digests: dict[str, list[str]] = {"account-a": [], "account-b": []}
    for account, persisted in (("account-a", False), ("account-b", False)):
        store = RedisIntentShadowStore(
            kv,
            account_id=account,
            daily_inspections=100,
            retention_days=14,
            persist_evidence=persisted,
        )
        for i in range(3):
            message_id = f"<{account}-{i}@customer.test>"
            store.put(
                record(
                    message_id,
                    at=NOW + timedelta(seconds=i),
                    kind="admit_rfq" if i != 1 else "exclude",
                    regex="quotation" if i == 2 else "uncertain",
                )
            )
            digests[account].append(keys.message_digest(message_id))
    # account A also holds one record WITH persisted evidence, and a held request for another
    RedisIntentShadowStore(
        kv, account_id="account-a", daily_inspections=100, retention_days=14, persist_evidence=True
    ).put(record("<persisted@customer.test>", at=NOW + timedelta(seconds=9), persisted=True))
    digests["account-a"].append(keys.message_digest("<persisted@customer.test>"))
    RedisIntentShadowStore(
        kv, account_id="account-a", daily_inspections=100, retention_days=14
    ).put(record(HELD_MESSAGE, at=NOW + timedelta(seconds=5)))
    digests["account-a"].append(keys.message_digest(HELD_MESSAGE))
    held = _enquiry("account-a:R-HELD")
    held.manual_review_notes = (NOTE,)
    held.messages = [HELD_MESSAGE]
    server.live.sessions["account-a"].requests["account-a:R-HELD"] = held
    server.live.sessions["account-a"].requests["account-a:R-PLAIN"] = _enquiry("account-a:R-PLAIN")
    kv.reset()
    built = Rig(server, kv, clock, digests)
    built.configure()
    return built


# ---------------------------------------------------------------- switched off


def test_review_is_off_by_default_and_costs_nothing(server: DemoServer) -> None:  # noqa: F811
    assert server.review is None
    settings = Settings()
    assert settings.intent_shadow.review_enabled is False
    assert settings.intent_shadow.review_show_evidence is False
    assert bootstrap.build_intent_shadow_review_stores(settings) is None
    assert shadow_review.build_service(settings) is None
    assert shadow_review.build_service(None) is None


def test_when_review_is_disabled_every_route_is_404_and_no_redis_command_exists(rig: Rig) -> None:
    rig.desk.review = None
    cookie = rig.cookie("opa@example.com")
    for method, path in (
        ("GET", "/shadow-review"),
        ("GET", "/shadow-review.js"),
        ("GET", "/shadow-review.css"),
        ("GET", "/api/live/shadow/records"),
        ("GET", "/api/live/shadow/summary"),
        ("POST", "/api/live/shadow/verdict"),
    ):
        status, _, text = req(
            rig.desk, method, path, cookie=cookie, body={} if method == "POST" else None
        )
        assert (status, json.loads(text)) == (404, {"error": "not found"}), path
    assert rig.kv.commands == []


def test_review_enabled_without_redis_builds_no_stores(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(intent_shadow={"review_enabled": True})  # type: ignore[arg-type]
    assert settings.demo.durable_backend != "redis"
    assert bootstrap.build_intent_shadow_review_stores(settings) is None


def test_building_the_stores_opens_no_connection_until_a_reviewer_asks() -> None:
    calls: list[int] = []
    settings = Settings(
        intent_shadow={"review_enabled": True},
        demo={"durable_backend": "redis"},  # type: ignore[arg-type]
    )
    stores = bootstrap.build_intent_shadow_review_stores(
        settings, redis_factory=lambda: calls.append(1) or KVRedis()
    )
    assert stores is not None and calls == []
    stores("account-a")
    assert calls == [1]


# ---------------------------------------------------------------- authentication


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/shadow-review"),
        ("GET", "/shadow-review.js"),
        ("GET", "/api/live/shadow/records"),
        ("GET", "/api/live/shadow/summary"),
        ("POST", "/api/live/shadow/verdict"),
    ],
)
def test_unauthenticated_callers_get_the_existing_401_and_touch_nothing(
    rig: Rig, method: str, path: str
) -> None:
    status, headers, text = req(rig.desk, method, path, body={} if method == "POST" else None)
    assert status == 401 and json.loads(text) == {"error": "unauthorized"}
    assert "www-authenticate" not in headers
    status, _, _ = req(
        rig.desk,
        method,
        path,
        cookie="translog_session=forged",
        body={} if method == "POST" else None,
    )
    assert status == 401
    assert rig.kv.commands == []


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/shadow-review"),
        ("GET", "/api/live/shadow/records"),
        ("GET", "/api/live/shadow/summary?scope=all"),
        ("POST", "/api/live/shadow/verdict"),
    ],
)
def test_the_shared_dashboard_token_session_is_refused_everywhere(
    rig: Rig, method: str, path: str
) -> None:
    cookie = desk_cookie(rig.desk)
    body = {
        "day": DAY,
        "digest": rig.digests["account-a"][0],
        "verdict": "unclear",
        "basis": "telemetry_only",
    }
    status, _, text = req(
        rig.desk, method, path, cookie=cookie, body=body if method == "POST" else None
    )
    assert (status, json.loads(text)) == (403, {"error": "forbidden"})
    assert rig.kv.commands == []


def test_the_admin_console_cookie_never_opens_a_reviewer_route(rig: Rig) -> None:
    cookie = admin_cookie(rig.desk)
    for method, path in (
        ("GET", "/shadow-review"),
        ("GET", "/api/live/shadow/records"),
        ("POST", "/api/live/shadow/verdict"),
    ):
        status, _, _ = req(
            rig.desk, method, path, cookie=cookie, body={} if method == "POST" else None
        )
        assert status == 401, path
    assert rig.kv.commands == []


def test_a_desk_with_authentication_off_never_reaches_a_reviewer(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TRANSLOG_DASHBOARD_TOKEN", raising=False)
    status, _, text = req(rig.desk, "GET", "/api/live/shadow/records")
    assert (status, json.loads(text)) == (403, {"error": "forbidden"})
    status, _ = post_verdict(
        rig.desk,
        None,
        day=DAY,
        digest=rig.digests["account-a"][0],
        verdict="unclear",
        basis="telemetry_only",
    )
    assert status == 403
    assert rig.kv.commands == []


def test_a_roster_entry_whose_mailbox_is_not_running_gets_no_mailbox(rig: Rig) -> None:
    cookie = rig.cookie("zed@example.com")
    for path in ("/api/live/shadow/records", "/api/live/shadow/summary"):
        status, payload = jget(rig.desk, path, cookie)
        assert (status, payload) == (403, {"error": "forbidden"}), path
    status, _ = post_verdict(
        rig.desk,
        cookie,
        day=DAY,
        digest=rig.digests["account-a"][0],
        verdict="unclear",
        basis="telemetry_only",
    )
    assert status == 403
    assert rig.kv.commands == []


def test_a_removed_operator_loses_access_on_the_very_next_request(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    cookie = rig.cookie("opa@example.com")
    assert jget(rig.desk, "/api/live/shadow/records", cookie)[0] == 200
    monkeypatch.setenv(
        USERS_VAR, json.dumps({"boss@example.com": {"slot": "account-b", "role": "admin"}})
    )
    rig.desk.invalidate_roster_cache()
    rig.kv.reset()
    assert jget(rig.desk, "/api/live/shadow/records", cookie)[0] == 401
    status, _ = post_verdict(
        rig.desk,
        cookie,
        day=DAY,
        digest=rig.digests["account-a"][0],
        verdict="unclear",
        basis="telemetry_only",
    )
    assert status == 401
    assert rig.kv.commands == []


def test_a_revoked_session_floor_refuses_reads_and_verdicts(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    cookie = rig.cookie("opa@example.com")
    monkeypatch.setattr(DemoServer, "session_floor", lambda self, user: 2**40)
    assert jget(rig.desk, "/api/live/shadow/records", cookie)[0] == 401
    status, _ = post_verdict(
        rig.desk,
        cookie,
        day=DAY,
        digest=rig.digests["account-a"][0],
        verdict="unclear",
        basis="telemetry_only",
    )
    assert status == 401
    assert rig.kv.commands == []


def test_an_unreadable_session_floor_fails_closed_with_503(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    cookie = rig.cookie("opa@example.com")

    def boom(self: DemoServer, user: str) -> int:
        raise SessionFloorUnavailableError

    monkeypatch.setattr(DemoServer, "session_floor", boom)
    assert jget(rig.desk, "/api/live/shadow/records", cookie)[0] == 503
    assert rig.kv.commands == []


def test_ownership_is_rechecked_when_the_verdict_is_filed(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cookie passed the request gate, then the roster changed before the handler ran:
    the handler asks again (it never trusts what an earlier step concluded)."""
    cookie = rig.cookie("opa@example.com")
    asked: list[str] = []
    original = DemoServer.full_roster

    def counting(self: DemoServer) -> dict[str, dict[str, str]]:
        asked.append("roster")
        return original(self)

    monkeypatch.setattr(DemoServer, "full_roster", counting)
    status, _ = post_verdict(
        rig.desk,
        cookie,
        day=DAY,
        digest=rig.digests["account-a"][0],
        verdict="unclear",
        basis="telemetry_only",
    )
    assert status == 201
    assert len(asked) >= 3, "the gate, the caller and the mailbox each read the roster"


# ---------------------------------------------------------------- scoping and privacy


def test_an_operator_sees_only_their_own_mailbox_and_never_a_message_id(rig: Rig) -> None:
    cookie = rig.cookie("opa@example.com")
    status, headers, text = req(rig.desk, "GET", "/api/live/shadow/records?limit=50", cookie=cookie)
    assert status == 200
    data = json.loads(text)
    assert {r["digest"] for r in data["rows"]} == set(rig.digests["account-a"])
    assert not set(rig.digests["account-b"]) & {r["digest"] for r in data["rows"]}
    assert all(set(r) == ROW_KEYS for r in data["rows"])
    for needle in ("customer.test", "message_id", "account-b", CANARY):
        assert needle not in text, needle
    assert headers["cache-control"] == "no-store"
    assert "default-src 'none'" in headers["content-security-policy"]
    rows = {r["digest"]: r for r in data["rows"]}
    held_row = rows[keys.message_digest(HELD_MESSAGE)]
    assert held_row["request_id"] == "account-a:R-HELD"
    assert held_row["bases"] == ["telemetry_only", "original_message"]
    assert all(
        r["request_id"] is None for d, r in rows.items() if d != keys.message_digest(HELD_MESSAGE)
    )
    assert data["config"] == {
        "shadow_enabled": True, "mailbox_shadowed": True, "show_evidence": False, "is_admin": False,
    }  # fmt: skip


def test_the_other_mailboxs_operator_sees_only_theirs(rig: Rig) -> None:
    _, data = jget(rig.desk, "/api/live/shadow/records", rig.cookie("bea@example.com"))
    assert {r["digest"] for r in data["rows"]} == set(rig.digests["account-b"])
    assert data["config"]["mailbox_shadowed"] is False, "account-b is not on the allowlist"


def test_the_mailbox_can_never_be_chosen_by_the_request(rig: Rig) -> None:
    cookie = rig.cookie("opa@example.com")
    for query in ("account=account-b", "slot=account-b", "scope=all", "state_id=account-b"):
        assert jget(rig.desk, f"/api/live/shadow/records?{query}", cookie)[0] == 400, query
    status, payload = jget(rig.desk, "/api/live/shadow/summary?scope=all", cookie)
    assert (status, payload) == (403, {"error": "forbidden"}), "scope=all is the administrator's"


def test_evidence_and_reason_stay_hidden_by_default_even_when_the_record_holds_them(
    rig: Rig,
) -> None:
    digest = keys.message_digest("<persisted@customer.test>")
    assert CANARY in rig.kv._strings[keys.record_key("account-a", DAY, digest)].decode()
    _, headers, text = req(
        rig.desk, "GET", "/api/live/shadow/records?limit=50", cookie=rig.cookie("opa@example.com")
    )
    assert CANARY not in text
    row = next(r for r in json.loads(text)["rows"] if r["digest"] == digest)
    assert row["evidence_state"] == "persisted"
    assert row["reason"] is None and row["evidence"] == []
    assert row["bases"] == ["telemetry_only"]


def test_evidence_is_shown_only_when_the_owner_turns_it_on_and_the_record_holds_it(
    rig: Rig,
) -> None:
    rig.configure(review_show_evidence=True)
    _, data = jget(rig.desk, "/api/live/shadow/records?limit=50", rig.cookie("opa@example.com"))
    rows = {r["digest"]: r for r in data["rows"]}
    shown = rows[keys.message_digest("<persisted@customer.test>")]
    assert CANARY in shown["reason"] and shown["evidence"][0]["span"] == CANARY
    assert set(shown["evidence"][0]) == {"kind", "source", "span"}, "no message id inside evidence"
    assert shown["bases"] == ["telemetry_only", "persisted_evidence"]
    others = [r for d, r in rows.items() if d != keys.message_digest("<persisted@customer.test>")]
    assert all(r["evidence"] == [] and r["reason"] is None for r in others)
    assert data["config"]["show_evidence"] is True


def test_an_administrator_sees_aggregates_across_mailboxes_and_nothing_identifying(
    rig: Rig,
) -> None:
    status, headers, text = req(
        rig.desk, "GET", "/api/live/shadow/summary?scope=all", cookie=rig.cookie("boss@example.com")
    )
    assert status == 200
    data = json.loads(text)
    assert [m["mailbox"] for m in data["mailboxes"]] == ["account-a", "account-b"]
    assert (
        data["mailboxes"][0]["summary"]["records"] == 5
        and data["mailboxes"][1]["summary"]["records"] == 3
    )
    for entry in data["mailboxes"]:
        assert set(entry["summary"]) == {
            "records", "truncated", "agree", "disagree", "no_definite_candidate", "by_outcome",
            "by_failure", "latency_ms", "model_calls", "prompt_tokens", "completion_tokens",
        }  # fmt: skip
    body = json.dumps(data["mailboxes"])  # the config block legitimately names show_evidence
    for needle in (
        "digest",
        "customer.test",
        "message_id",
        "request_id",
        "evidence",
        "reason",
        CANARY,
        "R-HELD",
    ):
        assert needle not in body, needle
    assert data["config"]["is_admin"] is True


def test_the_administrators_all_mailbox_view_has_a_hard_command_ceiling(rig: Rig) -> None:
    rig.kv.reset()
    jget(rig.desk, "/api/live/shadow/summary?scope=all", rig.cookie("boss@example.com"))
    assert rig.kv.names.count("zrevrangebylex") == 2
    assert len(rig.kv.commands) <= 3 * 2, "at most 3 commands per mailbox, however many records"


def test_an_administrator_has_no_row_level_view_of_another_mailbox(rig: Rig) -> None:
    cookie = rig.cookie("boss@example.com")
    _, data = jget(rig.desk, "/api/live/shadow/records?limit=50", cookie)
    assert {r["digest"] for r in data["rows"]} == set(rig.digests["account-b"]), (
        "the admin's own mailbox only"
    )
    assert jget(rig.desk, "/api/live/shadow/records?account=account-a", cookie)[0] == 400
    digest_a = rig.digests["account-a"][0]
    status, _ = post_verdict(
        rig.desk, cookie, day=DAY, digest=digest_a, verdict="unclear", basis="telemetry_only"
    )
    assert status == 404, "another mailbox's digest does not exist for this administrator"


def test_an_operator_can_not_judge_a_record_that_belongs_to_another_mailbox(rig: Rig) -> None:
    rig.kv.reset()
    status, payload = post_verdict(
        rig.desk,
        rig.cookie("opa@example.com"),
        day=DAY,
        digest=rig.digests["account-b"][0],
        verdict="unclear",
        basis="telemetry_only",
    )
    assert (status, payload) == (404, {"error": "not found"})
    assert rig.kv.names == ["get"], "one read, no write"
    assert not any(k.endswith("ishadow-verdicts:" + DAY) for k in rig.kv.keys_now())


# ---------------------------------------------------------------- verdicts


def valid(rig: Rig, **over: Any) -> dict[str, Any]:
    return {
        "day": DAY,
        "digest": rig.digests["account-a"][0],
        "verdict": "candidate_correct",
        "basis": "telemetry_only",
        **over,
    }


def test_a_verdict_is_filed_once_per_reviewer_and_the_reviewer_is_the_session(rig: Rig) -> None:
    cookie = rig.cookie("opa@example.com")
    rig.kv.reset()
    assert post_verdict(rig.desk, cookie, **valid(rig)) == (201, {"status": "recorded"})
    assert rig.kv.names == ["get", "hsetnx", "expire"]
    assert post_verdict(rig.desk, cookie, **valid(rig, verdict="both_wrong")) == (
        200,
        {"status": "already_recorded"},
    )
    [stored] = rig.kv._hashes[keys.verdicts_key("account-a", DAY)].values()
    data = json.loads(stored)
    assert data["reviewer"] == "opa@example.com" and data["verdict"] == "candidate_correct"
    assert data["basis"] == "telemetry_only" and data["evidence_state"] == "not_persisted"
    assert set(data) == {
        "schema_version", "verdict", "basis", "reviewer", "at", "day", "digest", "evidence_state",
        "regex_intent", "candidate_kind", "model_id", "rules_version",
    }  # fmt: skip
    _, page = jget(rig.desk, "/api/live/shadow/records?limit=50", cookie)
    mine = next(r for r in page["rows"] if r["digest"] == rig.digests["account-a"][0])
    assert mine["my_verdict"]["verdict"] == "candidate_correct"
    _, other = jget(rig.desk, "/api/live/shadow/records?limit=50", rig.cookie("boss@example.com"))
    assert all(r["my_verdict"] is None for r in other["rows"]), (
        "a verdict is private to its reviewer"
    )


def test_a_client_can_not_name_the_reviewer_the_mailbox_or_add_anything(rig: Rig) -> None:
    cookie = rig.cookie("opa@example.com")
    for extra in (
        {"reviewer": "boss@example.com"},
        {"account": "account-b"},
        {"by": "x"},
        {"note": "free text"},
    ):
        assert post_verdict(rig.desk, cookie, **valid(rig), **extra)[0] == 400
    assert not [k for k in rig.kv.keys_now() if "verdicts" in k]


@pytest.mark.parametrize(
    "bad",
    [
        {"verdict": "REGEX_CORRECT"}, {"verdict": "approve"}, {"verdict": ""}, {"verdict": 1},
        {"basis": "original_message"}, {"basis": "persisted_evidence"}, {"basis": "anything"},
        {"digest": "A" * 24}, {"digest": "a" * 23}, {"digest": "../" + "a" * 21}, {"digest": None},
        {"day": "2026-12-20"}, {"day": "20261340"}, {"day": "20261221"}, {"day": "20261201"},
        {"day": "2020120"}, {"day": 20261220},
    ],
)  # fmt: skip
def test_malformed_or_unavailable_verdict_fields_are_refused_without_a_write(
    rig: Rig, bad: dict[str, Any]
) -> None:
    rig.kv.reset()
    status, payload = post_verdict(rig.desk, rig.cookie("opa@example.com"), **valid(rig, **bad))
    assert status == 400 and payload == {"error": "bad request"}
    assert "hsetnx" not in rig.kv.names


def test_the_original_message_basis_needs_a_held_request_the_reviewer_can_open(rig: Rig) -> None:
    cookie = rig.cookie("opa@example.com")
    held = keys.message_digest(HELD_MESSAGE)
    assert (
        post_verdict(rig.desk, cookie, **valid(rig, digest=held, basis="original_message"))[0]
        == 201
    )
    other = rig.digests["account-a"][1]
    assert (
        post_verdict(rig.desk, cookie, **valid(rig, digest=other, basis="original_message"))[0]
        == 400
    )
    # once the request is decided it no longer awaits a decision, so the basis disappears
    rig.desk.live.sessions["account-a"].requests["account-a:R-HELD"].manual_review_notes = ()
    again = keys.message_digest("<persisted@customer.test>")
    assert (
        post_verdict(rig.desk, cookie, **valid(rig, digest=again, basis="original_message"))[0]
        == 400
    )


def test_the_persisted_evidence_basis_needs_evidence_the_owner_has_made_visible(rig: Rig) -> None:
    cookie = rig.cookie("opa@example.com")
    persisted = keys.message_digest("<persisted@customer.test>")
    assert (
        post_verdict(rig.desk, cookie, **valid(rig, digest=persisted, basis="persisted_evidence"))[
            0
        ]
        == 400
    )
    rig.configure(review_show_evidence=True)
    assert (
        post_verdict(rig.desk, cookie, **valid(rig, digest=persisted, basis="persisted_evidence"))[
            0
        ]
        == 201
    )
    [stored] = rig.kv._hashes[keys.verdicts_key("account-a", DAY)].values()
    assert (
        json.loads(stored)["basis"] == "persisted_evidence"
        and json.loads(stored)["evidence_state"] == "persisted"
    )
    assert post_verdict(rig.desk, cookie, **valid(rig, basis="persisted_evidence"))[0] == 400, (
        "no evidence on this record"
    )


def test_a_verdict_on_an_expired_record_is_not_found(rig: Rig) -> None:
    rig.clock.advance(days=14, hours=2)
    rig.kv.clock = rig.clock
    status, payload = post_verdict(
        rig.desk,
        rig.cookie("opa@example.com"),
        **valid(rig, day=(NOW + timedelta(days=0)).strftime("%Y%m%d")),
    )
    assert (status, payload) == (404, {"error": "not found"})


def test_a_verdict_changes_nothing_the_desk_routes_counts_audits_or_sends(rig: Rig) -> None:
    sessions = rig.desk.live.sessions
    cookie = rig.cookie("opa@example.com")
    before_state = req(rig.desk, "GET", "/api/live/state", cookie=cookie)[2]
    before_requests = {
        k: repr(sorted(s.requests.items(), key=lambda kv: kv[0])) for k, s in sessions.items()
    }
    before_audit = {
        k: s.audit.path.read_bytes() if s.audit.path.exists() else b"" for k, s in sessions.items()
    }
    redis_keys_before = set(rig.kv.keys_now())
    assert not any("verdicts" in k for k in redis_keys_before)
    for digest in rig.digests["account-a"]:
        assert (
            post_verdict(rig.desk, cookie, **valid(rig, digest=digest, verdict="both_wrong"))[0]
            == 201
        )
    assert req(rig.desk, "GET", "/api/live/state", cookie=cookie)[2] == before_state
    assert {
        k: repr(sorted(s.requests.items(), key=lambda kv: kv[0])) for k, s in sessions.items()
    } == before_requests
    assert {
        k: s.audit.path.read_bytes() if s.audit.path.exists() else b"" for k, s in sessions.items()
    } == before_audit
    created = set(rig.kv.keys_now()) - redis_keys_before
    assert created and all("ishadow-verdicts" in k for k in created), "verdict hashes only"


# ---------------------------------------------------------------- CSRF, hosts, bodies


def test_a_verdict_must_be_json_from_an_allowed_host(rig: Rig) -> None:
    cookie = rig.cookie("opa@example.com")
    body = json.dumps(valid(rig)).encode()
    for content_type in (
        "text/plain",
        "application/x-www-form-urlencoded",
        "multipart/form-data",
        None,
    ):
        status, _, _ = req(
            rig.desk,
            "POST",
            "/api/live/shadow/verdict",
            cookie=cookie,
            raw=body,
            content_type=content_type,
        )
        assert status == 403, content_type
    status, _, _ = req(
        rig.desk,
        "POST",
        "/api/live/shadow/verdict",
        cookie=cookie,
        raw=body,
        headers={"Host": "evil.example"},
    )
    assert status == 403
    evil = {"Host": "evil.example"}
    state_status, _, _ = req(rig.desk, "GET", "/api/live/state", cookie=cookie, headers=evil)
    status, _, _ = req(rig.desk, "GET", "/api/live/shadow/records", cookie=cookie, headers=evil)
    assert status == state_status, "a read treats a foreign Host exactly as the desk's own does"
    assert not [k for k in rig.kv.keys_now() if "verdicts" in k]


@pytest.mark.parametrize(
    "raw", [b"", b"{", b"[]", b'"x"', b"null", b"\xff\xfe", b"{" + b'"a":"b",' * 2000 + b'"z":1}']
)
def test_malformed_verdict_bodies_are_a_fixed_400(rig: Rig, raw: bytes) -> None:
    status, _, text = req(
        rig.desk, "POST", "/api/live/shadow/verdict", cookie=rig.cookie("opa@example.com"), raw=raw
    )
    assert status == 400 and json.loads(text) == {"error": "bad request"}
    assert not [k for k in rig.kv.keys_now() if "verdicts" in k]


@pytest.mark.parametrize(
    "query",
    [
        "day=2026-12-20", "day=20261340", "day=20261221", "day=20261101", "day=", "day=abc",
        "day=" + "9" * 400,
        "limit=0", "limit=51", "limit=-1", "limit=abc", "limit=1.5",
        "limit=%EF%BC%91%EF%BC%92", "limit=",
        "cursor=x", "cursor=1234567890123:" + "G" * 24, "cursor=" + "1" * 13 + ":" + "a" * 23,
        "day=20261220&day=20261219", "limit=5&limit=6", "unknown=1", "scope=all", "=", "a",
    ],
)  # fmt: skip
def test_malformed_queries_are_a_fixed_400_and_cost_no_redis_command(rig: Rig, query: str) -> None:
    rig.kv.reset()
    status, payload = jget(
        rig.desk, f"/api/live/shadow/records?{query}", rig.cookie("opa@example.com")
    )
    assert (status, payload) == (400, {"error": "bad request"}), query
    assert rig.kv.commands == []


def test_every_error_body_is_a_fixed_string(rig: Rig) -> None:
    cookie = rig.cookie("opa@example.com")
    seen = set()
    for path in ("/api/live/shadow/records?day=x", "/api/live/shadow/summary?scope=zz"):
        seen.add(json.dumps(jget(rig.desk, path, cookie)[1]))
    assert seen == {json.dumps({"error": "bad request"})}


# ---------------------------------------------------------------- empty, failing, limited


def test_shadow_off_and_no_records_is_a_clean_empty_page(rig: Rig) -> None:
    rig.configure()
    rig.desk.review._shadow = IntentShadowSettings(review_enabled=True)  # type: ignore[union-attr]
    rig.kv._zsets.clear()
    rig.kv._strings.clear()
    rig.kv.reset()
    cookie = rig.cookie("opa@example.com")
    status, data = jget(rig.desk, "/api/live/shadow/records", cookie)
    assert status == 200 and data["rows"] == [] and data["next_cursor"] is None
    assert data["config"]["shadow_enabled"] is False and data["config"]["mailbox_shadowed"] is False
    assert rig.kv.names == ["zrevrangebylex"], "one command for an empty day"
    status, data = jget(rig.desk, "/api/live/shadow/summary", cookie)
    assert status == 200 and data["summary"]["records"] == 0
    assert data["summary"]["latency_ms"] == {"p50": 0, "p95": 0}


def test_a_redis_outage_is_a_fixed_503_and_the_desk_keeps_working(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    cookie = rig.cookie("opa@example.com")
    rig.kv.fail = True
    with caplog.at_level(logging.DEBUG):
        status, _, text = req(rig.desk, "GET", "/api/live/shadow/records", cookie=cookie)
        v_status, _, v_text = req(
            rig.desk, "POST", "/api/live/shadow/verdict", cookie=cookie, body=valid(rig)
        )
    assert (status, json.loads(text)) == (503, {"error": "unavailable"})
    assert (v_status, json.loads(v_text)) == (503, {"error": "unavailable"})
    assert "redis is down" not in text + v_text + caplog.text
    assert "ConnectionError" in caplog.text, "only the exception's class name is logged"
    assert req(rig.desk, "GET", "/api/live/state", cookie=cookie)[0] == 200
    assert req(rig.desk, "GET", "/health", cookie=None)[0] == 200


def test_nothing_customer_derived_reaches_a_log_on_any_path(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    rig.configure(review_show_evidence=True)
    cookie = rig.cookie("opa@example.com")
    with caplog.at_level(logging.DEBUG):
        jget(rig.desk, "/api/live/shadow/records?limit=50", cookie)
        jget(rig.desk, "/api/live/shadow/summary", cookie)
        post_verdict(
            rig.desk,
            cookie,
            **valid(
                rig,
                digest=keys.message_digest("<persisted@customer.test>"),
                basis="persisted_evidence",
            ),
        )
        rig.kv.fail = True
        jget(rig.desk, "/api/live/shadow/records", cookie)
        post_verdict(rig.desk, cookie, **valid(rig))
    for needle in (CANARY, "customer.test", "<persisted@", HELD_MESSAGE):
        assert needle not in caplog.text, needle


def test_reads_and_verdicts_are_rate_limited_per_reviewer(rig: Rig) -> None:
    ticks = [0.0]
    rig.desk.review._throttle = shadow_review._Throttle(lambda: ticks[0])  # type: ignore[union-attr]
    cookie = rig.cookie("opa@example.com")
    other = rig.cookie("bea@example.com")
    codes = [
        jget(rig.desk, "/api/live/shadow/records?limit=1", cookie)[0]
        for _ in range(shadow_review.READS_PER_MINUTE + 1)
    ]
    assert codes[:-1] == [200] * shadow_review.READS_PER_MINUTE and codes[-1] == 429
    assert jget(rig.desk, "/api/live/shadow/records?limit=1", other)[0] == 200, (
        "limits are per person"
    )
    ticks[0] = 61.0
    assert jget(rig.desk, "/api/live/shadow/records?limit=1", cookie)[0] == 200
    verdicts = [
        post_verdict(rig.desk, cookie, **valid(rig, digest=d))[0]
        for d in (rig.digests["account-a"] * 10)[: shadow_review.VERDICTS_PER_MINUTE + 1]
    ]
    assert verdicts[-1] == 429


def test_a_page_costs_at_most_three_redis_commands(rig: Rig) -> None:
    rig.kv.reset()
    jget(rig.desk, "/api/live/shadow/records?limit=50", rig.cookie("opa@example.com"))
    assert rig.kv.names == ["zrevrangebylex", "mget", "hmget"]
    rig.kv.reset()
    jget(rig.desk, "/api/live/shadow/summary", rig.cookie("opa@example.com"))
    assert rig.kv.names == ["zrevrangebylex", "mget"]


def test_pagination_through_the_route_is_complete_and_bounded(rig: Rig) -> None:
    cookie = rig.cookie("opa@example.com")
    seen, cursor, calls = [], None, 0
    while True:
        query = "limit=2" + (f"&cursor={cursor}" if cursor else "")
        _, data = jget(rig.desk, f"/api/live/shadow/records?{query}", cookie)
        seen += [r["digest"] for r in data["rows"]]
        calls += 1
        cursor = data["next_cursor"]
        if not cursor:
            break
    assert sorted(seen) == sorted(rig.digests["account-a"]) and len(seen) == len(set(seen))
    assert calls == 3


# ---------------------------------------------------------------- the page itself


def test_the_page_and_its_assets_are_served_to_a_named_operator_with_the_standard_headers(
    rig: Rig,
) -> None:
    cookie = rig.cookie("opa@example.com")
    status, headers, html = req(rig.desk, "GET", "/shadow-review", cookie=cookie)
    assert status == 200 and headers["content-type"].startswith("text/html")
    assert '<script src="/shadow-review.js" defer></script>' in html
    assert "<script>" not in html and " style=" not in html and "onclick" not in html.lower()
    assert (
        "script-src 'self'" in headers["content-security-policy"]
        and "'unsafe-inline'" not in headers["content-security-policy"]
    )
    assert headers["x-frame-options"] == "DENY" and headers["x-content-type-options"] == "nosniff"
    status, headers, script = req(rig.desk, "GET", "/shadow-review.js", cookie=cookie)
    assert status == 200 and headers["content-type"].startswith("text/javascript")
    assert (
        "innerHTML" not in script.replace("no innerHTML", "") and "insertAdjacentHTML" not in script
    )
    assert "eval(" not in script and "document.write" not in script
    assert req(rig.desk, "GET", "/shadow-review.css", cookie=cookie)[0] == 200


# ---------------------------------------------------------------- Stage A is untouched


def test_the_desks_live_state_is_identical_with_review_on_and_off(rig: Rig) -> None:
    cookie = rig.cookie("opa@example.com")
    boss = rig.cookie("boss@example.com")
    review = rig.desk.review
    on = [req(rig.desk, "GET", "/api/live/state", cookie=c)[2] for c in (cookie, boss)]
    rig.desk.review = None
    off = [req(rig.desk, "GET", "/api/live/state", cookie=c)[2] for c in (cookie, boss)]
    rig.desk.review = review
    assert on == off
    assert "shadow" not in on[0].lower() and "digest" not in on[0]


def test_sign_in_signup_and_the_admin_console_behave_as_before(rig: Rig) -> None:
    status, _, _ = req(
        rig.desk, "POST", "/signup", body={"username": "new@example.com", "password": GOOD_PASSWORD}
    )
    assert status == 403, "self-signup stays closed"
    assert req(
        rig.desk,
        "POST",
        "/login",
        body={"username": "opa@example.com", "password": "wrong-password-xx"},
    )[0] in (401, 403)
    assert req(rig.desk, "GET", "/api/admin/state", cookie=rig.cookie("opa@example.com"))[0] in (
        401,
        403,
    )
    assert req(rig.desk, "GET", "/api/admin/state", cookie=admin_cookie(rig.desk))[0] == 200


def test_maintenance_mode_blocks_verdicts_but_not_reads(rig: Rig) -> None:
    cookie = rig.cookie("opa@example.com")
    rig.desk.maintenance_read_only = True
    status, payload = post_verdict(rig.desk, cookie, **valid(rig))
    assert (status, payload["error"]) == (503, "maintenance mode: writes are disabled")
    assert jget(rig.desk, "/api/live/shadow/records", cookie)[0] == 200
    assert not [k for k in rig.kv.keys_now() if "verdicts" in k]


def test_the_held_request_lookup_is_read_only_and_skips_decided_requests() -> None:
    from tests.unit.test_admin_all_accounts_view import _enquiry as enquiry

    held = enquiry("x:R-1")
    held.manual_review_notes = (NOTE,)
    held.messages = ["<a@c.test>"]
    plain = enquiry("x:R-2")
    plain.messages = ["<b@c.test>"]
    from translog_quote.interface.web.live_session import LiveSession

    shell = LiveSession.__new__(LiveSession)
    shell.requests = {"x:R-1": held, "x:R-2": plain}  # type: ignore[assignment]
    assert shell.held_message_requests() == {"<a@c.test>": "x:R-1"}
    assert isinstance(held, LiveRequest)


# ---------------------------------------------------------------- mailbox mapping (advisor gaps)


def _hosted(rig: Rig, slot: str = "account-a") -> str:
    """Make the slot's mailbox a hosted one, so its state id differs from its slot string, and
    return that state id (``<account_id>-<sha12(address)>``, the real derivation)."""
    session = rig.desk.live.sessions[slot]
    session.account = session.account.model_copy(update={"credential_source": "hosted"})
    state_id = session.account.state_id
    assert state_id != slot and state_id.startswith(slot + "-")
    return state_id


def test_a_hosted_mailbox_reads_and_judges_its_state_id_namespace_never_its_slot(rig: Rig) -> None:
    state_id = _hosted(rig)
    writer = RedisIntentShadowStore(
        rig.kv,
        account_id=state_id,
        daily_inspections=100,
        retention_days=14,
        persist_evidence=False,
    )
    mine = []
    for i in range(2):
        writer.put(record(f"<hosted-{i}@customer.test>", at=NOW + timedelta(seconds=i)))
        mine.append(keys.message_digest(f"<hosted-{i}@customer.test>"))
    decoys = rig.digests["account-a"]  # written under the bare slot "account-a" by the fixture
    cookie = rig.cookie("opa@example.com")
    _, data = jget(rig.desk, "/api/live/shadow/records?limit=50", cookie)
    assert {r["digest"] for r in data["rows"]} == set(mine)
    assert not {r["digest"] for r in data["rows"]} & set(decoys)
    assert post_verdict(rig.desk, cookie, **valid(rig, digest=decoys[0]))[0] == 404
    assert post_verdict(rig.desk, cookie, **valid(rig, digest=mine[0]))[0] == 201
    assert [k for k in rig.kv.keys_now() if "verdicts" in k] == [keys.verdicts_key(state_id, DAY)]
    _, summary = jget(rig.desk, "/api/live/shadow/summary", cookie)
    assert summary["summary"]["records"] == 2
    _, boss = jget(rig.desk, "/api/live/shadow/summary?scope=all", rig.cookie("boss@example.com"))
    assert [m["summary"]["records"] for m in boss["mailboxes"]] == [2, 3]


def test_a_mailbox_with_no_state_id_is_refused_and_costs_no_redis_command(rig: Rig) -> None:
    """An unresolved mapping must not fall through to the shared ``default`` namespace."""
    rig.desk.live.sessions["account-a"].account = None
    writer = RedisIntentShadowStore(
        rig.kv,
        account_id="default",
        daily_inspections=100,
        retention_days=14,
        persist_evidence=False,
    )
    writer.put(record("<default-owner@customer.test>"))
    default_digest = keys.message_digest("<default-owner@customer.test>")
    rig.kv.reset()
    cookie = rig.cookie("opa@example.com")
    for path in ("/api/live/shadow/records", "/api/live/shadow/summary"):
        assert jget(rig.desk, path, cookie) == (403, {"error": "forbidden"}), path
    status, payload = post_verdict(rig.desk, cookie, **valid(rig, digest=default_digest))
    assert (status, payload) == (403, {"error": "forbidden"})
    assert rig.kv.commands == []


def test_the_administrator_summary_skips_a_mailbox_with_no_state_id_without_reading_it(
    rig: Rig,
) -> None:
    rig.desk.live.sessions["account-a"].account = None
    rig.kv.reset()
    _, data = jget(rig.desk, "/api/live/shadow/summary?scope=all", rig.cookie("boss@example.com"))
    assert data["mailboxes"][0] == {"mailbox": "account-a", "error": "unavailable"}
    assert data["mailboxes"][1]["summary"]["records"] == 3
    assert rig.kv.names.count("zrevrangebylex") == 1, "only the resolved mailbox was read"


# ---------------------------------------------------------------- cross-site posture


def test_the_cross_site_defence_is_cookie_json_host_and_no_cors_not_the_origin_header(
    rig: Rig,
) -> None:
    """``_rejects_cross_site`` checks Host and Content-Type only; it has no Origin check, and
    this task adds none (it may not change Stage A behaviour). What stops a cross-site write is
    the SameSite=Strict session cookie, the JSON-only body, the Host allow-list, and that no
    response grants cross-origin access, so a browser never sends a non-simple preflight."""
    seed_password(rig.desk, "opa@example.com", GOOD_PASSWORD)
    status, headers, _ = req(
        rig.desk, "POST", "/login", body={"username": "opa@example.com", "password": GOOD_PASSWORD}
    )
    assert status == 200
    cookie_header = headers.get("set-cookie", "")
    assert {"HttpOnly", "Secure", "SameSite=Strict"} <= {
        p.strip() for p in cookie_header.split(";")
    }
    cookie = rig.cookie("opa@example.com")
    foreign = {"Origin": "https://evil.example"}
    status, headers, _ = req(
        rig.desk,
        "POST",
        "/api/live/shadow/verdict",
        cookie=cookie,
        body=valid(rig),
        headers=foreign,
    )
    assert not [h for h in headers if h.startswith("access-control-")], "no CORS grant"
    for method, path in (
        ("OPTIONS", "/api/live/shadow/verdict"),
        ("OPTIONS", "/api/live/shadow/records"),
    ):
        status, headers, _ = req(rig.desk, method, path, cookie=cookie, headers=foreign)
        assert not 200 <= status < 300 and not [
            h for h in headers if h.startswith("access-control-")
        ]
    status, headers, _ = req(rig.desk, "GET", "/api/live/shadow/records", cookie=cookie)
    assert not [h for h in headers if h.startswith("access-control-")]


# ---------------------------------------------------------------- production wiring


def test_the_server_builds_the_reviewer_from_settings_and_serves_the_mailboxs_records(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No injection: ``review_enabled`` plus a Redis backend in the settings is the only thing
    that makes the routes exist, through ``DemoState`` -> ``build_service`` -> the bootstrap
    factory -> ``shared_redis`` (replaced here by a synthetic Redis)."""
    import threading

    from tests.unit.review_support import freeze_reviewer_clock
    from tests.unit.test_admin_routes import _multi_settings

    freeze_reviewer_clock(monkeypatch)

    from translog_quote.interface.web.multi_account_session import MultiAccountSession

    monkeypatch.setenv(USERS_VAR, ROSTER)
    kv = KVRedis()
    asked: list[str] = []
    monkeypatch.setattr(
        "translog_quote.interface.jobs.shared_redis", lambda _settings: asked.append("client") or kv
    )
    base = _multi_settings(tmp_path, "account-a", "account-b")
    desk_session = MultiAccountSession.build(base)
    wired = base.model_copy(
        update={
            "intent_shadow": IntentShadowSettings(
                enabled=True,
                accounts=frozenset({"account-a"}),
                max_inspections_per_account_per_day=10,
                review_enabled=True,
            ),
            "demo": base.demo.model_copy(update={"durable_backend": "redis"}),
        }
    )
    # A Redis backend would also move the user store onto Redis, which the offline sandbox
    # cannot reach. So the desk keeps its file state and only the settings DemoState hands to
    # the reviewer builder are the Redis-backed ones; everything from there on is production's.
    real_build = shadow_review.build_service
    monkeypatch.setattr(shadow_review, "build_service", lambda _settings: real_build(wired))
    assert real_build(base) is None, "the same settings without the switches build nothing"
    instance = DemoServer(("127.0.0.1", 0), base, live_session=desk_session)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    try:
        assert instance.review is not None and asked == [], "built lazily: no client at startup"
        RedisIntentShadowStore(
            kv,
            account_id="account-a",
            daily_inspections=10,
            retention_days=14,
            persist_evidence=False,
        ).put(record("<wired@customer.test>"))
        kv.reset()
        cookie = login_cookie(instance, "opa@example.com", GOOD_PASSWORD)
        status, data = jget(instance, "/api/live/shadow/records", cookie)
        assert status == 200
        assert [r["digest"] for r in data["rows"]] == [keys.message_digest("<wired@customer.test>")]
        assert data["config"]["mailbox_shadowed"] is True
        assert asked == ["client"] and kv.names == ["zrevrangebylex", "mget", "hmget"]
        assert (
            jget(
                instance,
                "/api/live/shadow/records",
                login_cookie(instance, "bea@example.com", GOOD_PASSWORD),
            )[1]["rows"]
            == []
        ), "the other mailbox sees none of it"
    finally:
        instance.shutdown()
        instance.server_close()

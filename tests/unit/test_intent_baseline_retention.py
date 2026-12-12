# ruff: noqa: F811  (pytest fixtures are imported, then named as parameters)
"""M5: approved drift baselines, the retention dry run, reviewer navigation and
access logging. Synthetic data only; the Redis cases use a disposable server."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from tests.unit.fake_redis_watch import WatchingRedis
from tests.unit.test_admin_all_accounts_view import _signup_cookie
from tests.unit.test_admin_routes import call, desk_cookie, offline, server  # noqa: F401
from tests.unit.test_conversation_commit import real_redis  # noqa: F401
from tests.unit.test_conversation_endpoints import desk  # noqa: F401
from tests.unit.test_intent_review import (
    ADMIT,
    ALL,
    EXCLUDE_1,
    EXCLUDE_2,
    SPAN,
    _assess,
    _rec,
    _store,
    armed,  # noqa: F401
)

from translog_quote.adapters.store import InMemoryStore, JsonFileStore
from translog_quote.adapters.store.redis import RedisStore
from translog_quote.domain.conversation.intent_baseline import CURRENT_FIELD, DriftBaseline
from translog_quote.domain.conversation.observation import OBSERVATION_PROMPT_VERSION
from translog_quote.errors import IllegalTransition
from translog_quote.interface.web.server import DemoServer
from translog_quote.pipeline.conversation import intent_drift as drift
from translog_quote.pipeline.conversation import intent_review as review

NOW = datetime(2026, 12, 13, tzinfo=UTC)
VIEW, ASSESS, BASELINE = (
    "/api/live/shadow/intent-view",
    "/api/live/shadow/assess-intent",
    "/api/live/shadow/baseline",
)


def _baseline(version: str = "v1", supersedes: str | None = None) -> DriftBaseline:
    return drift.build_baseline(
        ALL, {}, version=version, supersedes=supersedes, since=None, until=None,
        approved_by="boss@example.com", reason="First week of synthetic shadow", now=NOW,
    )  # fmt: skip


# ---------------------------------------------------------------- the ledger


@pytest.fixture(params=["memory", "json", "redis_fake", "redis_real"])
def ledger(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    if request.param == "memory":
        return InMemoryStore()
    if request.param == "json":
        return JsonFileStore(tmp_path)
    if request.param == "redis_fake":
        return RedisStore(WatchingRedis(), account_id="acct")
    client = request.getfixturevalue("real_redis")
    return RedisStore(client, account_id="ci-test-" + uuid4().hex)


def test_a_baseline_is_appended_and_never_overwritten(ledger: Any) -> None:
    assert ledger.ci_intent_baselines() == {}
    first = _baseline().model_dump_json()
    ledger.add_ci_intent_baseline("v1", first, None)
    with pytest.raises(IllegalTransition):
        ledger.add_ci_intent_baseline("v1", "{}", "v1")  # the same version again
    with pytest.raises(IllegalTransition):
        ledger.add_ci_intent_baseline("v2", "{}", None)  # stale: v1 is now current
    with pytest.raises(IllegalTransition):
        ledger.add_ci_intent_baseline(CURRENT_FIELD, "{}", "v1")
    ledger.add_ci_intent_baseline("v2", _baseline("v2", "v1").model_dump_json(), "v1")
    stored = ledger.ci_intent_baselines()
    assert stored[CURRENT_FIELD] == "v2" and stored["v1"] == first
    assert drift.current_baseline(stored).supersedes == "v1"  # type: ignore[union-attr]


def test_a_baseline_records_its_provenance_and_no_content() -> None:
    record = _rec(
        "m-p1", "admit_rfq", "I8", model_outcome="ok", model_id="qwen/qwen3.7-flash",
        evidence=ADMIT.evidence,
    )  # fmt: skip
    since, until = NOW - timedelta(days=7), NOW
    made = drift.build_baseline(
        [record, EXCLUDE_1], {}, version="v1", supersedes=None, since=since, until=until,
        approved_by="boss@example.com", reason="Week 1", now=NOW,
    )  # fmt: skip
    assert (made.window_since, made.window_until, made.created_at) == (since, until, NOW)
    assert (made.model_id, made.prompt_version) == (
        "qwen/qwen3.7-flash",
        OBSERVATION_PROMPT_VERSION,
    )
    assert made.approved_by == "boss@example.com" and made.readings == 2
    assert set(made.metrics) == set(drift.WATCHED)
    assert made.classes == {"m-p1": "quotation", "m-x1": "operational"}
    assert SPAN not in made.model_dump_json()


def test_no_baseline_is_reported_as_such() -> None:
    assert drift.current_baseline({}) is None
    assert drift.baseline_summary(None) is None
    alerts = drift.alerts(drift.metrics(ALL, {}), {})
    assert set(alerts.values()) <= {"no_baseline", "no_data"}


# ----------------------------------------------------------------- retention


def _aged(record: Any, days: int) -> Any:
    return record.model_copy(update={"at": NOW - timedelta(days=days)})


def test_the_retention_dry_run_names_what_would_be_redacted_and_holds_unreviewed() -> None:
    old_reviewed = _aged(EXCLUDE_1.model_copy(update={"evidence": ADMIT.evidence}), 120)
    old_unreviewed = _aged(EXCLUDE_2.model_copy(update={"evidence": ADMIT.evidence}), 120)
    old_agreement = _aged(ADMIT.model_copy(update={"message_id": "m-old"}), 91)
    recent = _aged(ADMIT, 10)
    bare = _aged(_rec("m-bare", "exclude", "I2"), 200)
    undated = _rec("m-undated", "admit_rfq", "I8", evidence=ADMIT.evidence)
    store = _store(old_reviewed, old_unreviewed, old_agreement, recent, bare, undated)
    _assess(store, old_reviewed)
    _assess(store, old_agreement)
    reviews = review.parse_reviews(store.ci_reviews())
    before = dict(store.ci_intent_shadow()), dict(store.ci_reviews())
    plan = drift.retention_plan(
        [old_reviewed, old_unreviewed, old_agreement, recent, bare, undated], reviews, now=NOW
    )
    assert plan["dry_run"] is True and plan["approved"] is False and plan["retention_days"] == 90
    assert plan["eligible"] == ["m-old", "m-x1"]
    assert plan["held_unreviewed"] == ["m-x2"], "its reviewer still needs the evidence"
    assert (plan["already_redacted"], plan["undated"], plan["reviews_kept"]) == (1, 1, 2)
    assert (dict(store.ci_intent_shadow()), dict(store.ci_reviews())) == before, "nothing changed"


def test_redaction_keeps_every_metric_coverage_and_review_link() -> None:
    store = _store(*ALL)
    _assess(store, EXCLUDE_1)
    _assess(store, ADMIT, verdict="incorrect")
    reviews = review.parse_reviews(store.ci_reviews())
    kept = [drift.redacted(r) for r in ALL]
    assert all(not r.evidence for r in kept)
    assert drift.metrics(kept, reviews) == drift.metrics(ALL, reviews)
    assert review.coverage(kept, reviews) == review.coverage(ALL, reviews)
    assert [review.decision_id(r) for r in kept] == [review.decision_id(r) for r in ALL]


# --------------------------------------------------------------- over HTTP


def test_http_only_an_admin_with_a_reason_approves_a_baseline(armed: DemoServer) -> None:
    opa = _signup_cookie(armed, "opa@example.com")  # account-a, not admin
    boss = _signup_cookie(armed, "boss@example.com")  # admin
    body = {"account": "account-a", "expected_current": None, "reason": "Week 1 synthetic"}
    assert call(armed, "POST", BASELINE, body, cookie=desk_cookie(armed))[0] == 401
    assert call(armed, "POST", BASELINE, body, cookie=opa)[0] == 403
    assert call(armed, "POST", BASELINE, {**body, "reason": ""}, cookie=boss)[0] == 403
    status, view, _ = call(armed, "POST", VIEW, {}, cookie=opa)
    assert view["drift"]["baseline"] is None
    assert set(view["drift"]["alerts"].values()) <= {"no_baseline", "no_data"}

    status, view, _ = call(armed, "POST", BASELINE, body, cookie=boss)
    assert status == 200 and view["drift"]["baseline"]["version"] == "v1"
    assert view["drift"]["baseline"]["approved_by"] == "boss@example.com"
    assert "no_baseline" not in {
        v for k, v in view["drift"]["alerts"].items() if k == "disagreement_rate"
    }
    assert call(armed, "POST", BASELINE, body, cookie=boss)[0] == 409, "stale: v1 is current"
    status, view, _ = call(armed, "POST", BASELINE, {**body, "expected_current": "v1"}, cookie=boss)
    assert view["drift"]["baseline"]["version"] == "v2"
    assert view["drift"]["baseline"]["supersedes"] == "v1"
    stored = armed.live.sessions["account-a"]._durable.ci_intent_baselines()
    assert set(stored) == {"v1", "v2", CURRENT_FIELD}


def test_http_a_baseline_needs_the_version_it_replaces(armed: DemoServer) -> None:
    boss = _signup_cookie(armed, "boss@example.com")
    status, payload, _ = call(
        armed, "POST", BASELINE, {"account": "account-a", "reason": "x"}, cookie=boss
    )
    assert status == 409 and "replacing" in payload["error"]


def test_http_the_shadow_link_is_offered_only_to_individual_reviewers(armed: DemoServer) -> None:
    def offered(cookie: str) -> Any:
        status, snap, _ = call(armed, "GET", "/api/live/state", cookie=cookie)
        assert status == 200
        return snap.get("shadow_review")

    assert offered(desk_cookie(armed)) is False, "never for the shared login"
    assert offered(_signup_cookie(armed, "opa@example.com")) is True  # account-a is in shadow
    assert offered(_signup_cookie(armed, "boss@example.com")) is True  # admin: any mailbox


def test_http_access_is_logged_without_any_evidence_or_note(
    armed: DemoServer, caplog: pytest.LogCaptureFixture
) -> None:
    opa = _signup_cookie(armed, "opa@example.com")
    note = "PRIVATE reviewer note"
    with caplog.at_level(logging.DEBUG):
        call(armed, "POST", VIEW, {}, cookie=opa)
        call(
            armed, "POST", ASSESS,
            {"message_id": ADMIT.message_id, "decision_id": review.decision_id(ADMIT),
             "verdict": "correct", "evidence": [ADMIT.message_id], "note": note},
            cookie=opa,
        )  # fmt: skip
        status, payload, _ = call(
            armed, "POST", ASSESS,
            {"message_id": ADMIT.message_id, "decision_id": "intent:stale",
             "verdict": "correct", "evidence": [ADMIT.message_id]},
            cookie=opa,
        )  # fmt: skip
    assert "shadow review intent-view by opa@example.com for mailbox account-a" in caplog.text
    assert "shadow review assess-intent by opa@example.com" in caplog.text
    assert SPAN not in caplog.text and note not in caplog.text
    assert status == 409 and SPAN not in json.dumps(payload)

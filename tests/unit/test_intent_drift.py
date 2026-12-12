# ruff: noqa: F811  (pytest fixtures are imported, then named as parameters)
"""M5 drift monitors and the shadow review page. Synthetic data only."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tests.unit.test_admin_all_accounts_view import _signup_cookie
from tests.unit.test_admin_routes import call, desk_cookie, offline, server  # noqa: F401
from tests.unit.test_conversation_endpoints import desk  # noqa: F401
from tests.unit.test_intent_review import (  # noqa: F401
    ADMIT,
    AGREE,
    ALL,
    DEFERRED,
    EXCLUDE_1,
    EXCLUDE_2,
    SPAN,
    SPENT,
    _assess,
    _rec,
    _store,
    armed,
)

from translog_quote.interface.web.server import DemoServer
from translog_quote.pipeline.conversation import intent_drift as drift
from translog_quote.pipeline.conversation import intent_review as review
from translog_quote.pipeline.conversation.shadow_review import ReviewRefusedError

T0 = datetime(2026, 12, 1, tzinfo=UTC)
TIMEOUT = _rec("m-t1", "defer", "DEFER", model_outcome="unavailable", failure="timeout")
THROTTLED = _rec("m-r1", "defer", "DEFER", model_outcome="unavailable", failure="rate_limited")
BROKEN = _rec("m-e1", "review", "I3", model_outcome="contract_violation")
ABSTAIN = _rec("m-n1", "review", "I13", model_outcome="ok")


# --------------------------------------------------------------- states


def test_every_reading_gets_one_distinct_state_with_failures_first() -> None:
    got = {r.message_id: review.state_of(r) for r in (*ALL, TIMEOUT, THROTTLED, BROKEN, ABSTAIN)}
    assert got == {
        "m-x1": "exclusion",
        "m-x2": "exclusion",
        "m-a1": "disagreement",
        "m-g1": "agreement",
        "m-d1": "timeout",  # deferred because the model timed out
        "m-s1": "budget_exhausted",
        "m-t1": "timeout",
        "m-r1": "rate_limited",
        "m-e1": "model_error",
        "m-n1": "abstained",
    }
    plain_defer = _rec("m-d2", "defer", "DEFER", model_outcome="unavailable")
    assert review.state_of(plain_defer) == "deferred"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("all", {"m-x1", "m-x2", "m-a1", "m-g1", "m-d1", "m-s1"}),
        ("needs_review", {"m-x1", "m-x2", "m-a1"}),
        ("outstanding", {"m-x2", "m-a1"}),
        ("exclusion", {"m-x1", "m-x2"}),
        ("timeout", {"m-d1"}),
        ("agreement", {"m-g1"}),
    ],
)
def test_filters(name: str, expected: set[str]) -> None:
    store = _store(*ALL)
    _assess(store, EXCLUDE_1)
    reviews = review.parse_reviews(store.ci_reviews())
    assert {r.message_id for r in ALL if review.matches(r, name, reviews)} == expected


# ------------------------------------------------------ duplicate verdicts


def test_the_same_verdict_twice_is_refused_and_a_changed_one_replaces_it() -> None:
    store = _store(ADMIT)
    _assess(store, ADMIT, verdict="incorrect", note="not an RFQ")
    with pytest.raises(ReviewRefusedError) as dup:
        _assess(store, ADMIT, verdict="incorrect", note="not an RFQ")
    assert dup.value.status == 409 and "already recorded" in str(dup.value)
    _assess(store, ADMIT, verdict="correct", note="on reflection")
    [only] = review.reviews_of(ADMIT, review.parse_reviews(store.ci_reviews()))
    assert (only.verdict, only.note) == ("correct", "on reflection")
    _assess(store, ADMIT, "someone-else@x", verdict="correct", note="on reflection")
    assert len(review.reviews_of(ADMIT, review.parse_reviews(store.ci_reviews()))) == 2


# ------------------------------------------------------------- metrics


def test_metrics_on_a_known_synthetic_set() -> None:
    rows = (
        *ALL,
        TIMEOUT,
        BROKEN,
        ABSTAIN,
        _rec("m-c1", "admit_rfq", "I8", model_outcome="ok", model_calls=1, prompt_tokens=800,
             completion_tokens=90, latency_ms=1000),
        _rec("m-c2", "admit_rfq", "I8", model_outcome="ok", model_calls=1, prompt_tokens=820,
             completion_tokens=100, latency_ms=3000),
    )  # fmt: skip
    m = drift.metrics(rows, {})
    assert m["readings"] == 11
    assert m["predictions"] == 8  # all but the two deferrals and the spent budget
    #   disagreeing predictions: m-x1, m-x2, m-a1, m-c1, m-c2 (BROKEN and ABSTAIN abstain)
    assert m["disagreement_rate"] == round(5 / 8, 6)
    assert m["defer_rate"] == round(2 / 11, 6)
    assert m["needs_review_rate"] == round(2 / 11, 6)
    assert m["failure_rate"] == round(3 / 11, 6)  # two timeouts and one contract violation
    assert m["timeout_rate"] == round(2 / 11, 6)
    assert (m["prompt_tokens"], m["completion_tokens"], m["model_calls"]) == (1620, 190, 2)
    assert (m["latency_ms_mean"], m["latency_ms_p95"]) == (2000, 3000)
    assert m["redis_commands"] == {"hset_intent_shadow": 11, "hgetall_per_reviewer_view": 3}
    assert m["terminal_coverage"] == 0.0 and m["outstanding_reviews"] == 5
    assert m["flip_rate"] is None, "no earlier period, no flip rate"


def test_an_empty_window_reports_no_rates_rather_than_zero() -> None:
    m = drift.metrics([], {})
    for name in ("disagreement_rate", "defer_rate", "failure_rate", "timeout_rate"):
        assert m[name] is None
    assert m["latency_ms_mean"] is None and m["terminal_coverage"] is None


def test_flip_rate_compares_messages_read_in_both_periods() -> None:
    before = drift.classes([EXCLUDE_1, ADMIT, AGREE, DEFERRED])
    assert before == {"m-x1": "operational", "m-a1": "quotation", "m-g1": "quotation"}
    later = [
        _rec("m-x1", "admit_rfq", "I8", model_outcome="ok"),  # flipped
        ADMIT,  # same
        _rec("m-new", "exclude", "I2"),  # not in the earlier period
    ]
    assert drift.flips(before, later) == (1, 2)
    assert drift.metrics(later, {}, previous=before)["flip_rate"] == 0.5


def test_alerts_fire_above_twice_the_baseline_and_say_when_there_is_none() -> None:
    current = {"disagreement_rate": 0.5, "defer_rate": 0.2, "needs_review_rate": None,
               "failure_rate": 0.05, "timeout_rate": 0.0, "flip_rate": 0.3}  # fmt: skip
    baseline = {"disagreement_rate": 0.2, "defer_rate": 0.1, "failure_rate": 0.0,
                "timeout_rate": 0.01, "flip_rate": 0.1}  # fmt: skip
    assert drift.alerts(current, baseline) == {
        "disagreement_rate": "alert",  # 0.5 > 2 x 0.2
        "defer_rate": "ok",  # exactly twice is not above
        "needs_review_rate": "no_data",
        "failure_rate": "no_baseline",
        "timeout_rate": "ok",
        "flip_rate": "alert",
    }


def test_a_window_keeps_only_readings_inside_it() -> None:
    timed = [ADMIT.model_copy(update={"at": T0 + timedelta(days=d)}) for d in range(3)]
    assert len(drift.in_window(timed, T0 + timedelta(days=1), None)) == 2
    assert len(drift.in_window(timed, None, T0 + timedelta(days=1))) == 1
    assert drift.in_window([ADMIT], T0, None) == [], "an undated reading is outside any window"


# ------------------------------------------------------- no content exposed


def test_monitoring_carries_no_evidence_text(caplog: pytest.LogCaptureFixture) -> None:
    secret = "SECRET customer wording"
    record = _rec(
        "m-s9", "admit_rfq", "I8", model_outcome="ok",
        evidence=(ADMIT.evidence[0].model_copy(update={"span": secret}),),
    )  # fmt: skip
    with caplog.at_level(logging.DEBUG):
        m = drift.metrics([record], {})
        drift.alerts(m, {})
        classes = drift.classes([record])
    assert secret not in json.dumps(m) and secret not in json.dumps(classes)
    assert secret not in caplog.text


# ------------------------------------------------------------- over HTTP

VIEW, ASSESS = "/api/live/shadow/intent-view", "/api/live/shadow/assess-intent"


def test_the_review_page_is_separate_and_gated(armed: DemoServer) -> None:
    status, body, _ = call(armed, "GET", "/shadow")
    assert status in (302, 303), "signed out: sent to the sign-in page"
    opa = _signup_cookie(armed, "opa@example.com")
    status, body, _ = call(armed, "GET", "/shadow", cookie=opa)
    assert status == 200 and "/shadow.js" in body["raw"] and "/live.js" not in body["raw"]
    status, body, _ = call(armed, "GET", "/", cookie=opa)
    desk_page = body["raw"]
    assert 'href="/shadow" hidden>' in desk_page, "the desk carries only a hidden link"
    assert "shadow.js" not in desk_page and "shadow-list" not in desk_page


def test_http_the_reviewers_own_mailbox_is_the_default(armed: DemoServer) -> None:
    opa = _signup_cookie(armed, "opa@example.com")  # account-a
    status, payload, _ = call(armed, "POST", VIEW, {}, cookie=opa)
    assert status == 200 and payload["account"] == "account-a"
    assert payload["filter"] == "all" and len(payload["readings"]) == len(ALL)


def test_http_filter_window_and_baseline(armed: DemoServer) -> None:
    opa = _signup_cookie(armed, "opa@example.com")
    status, payload, _ = call(armed, "POST", VIEW, {"filter": "exclusion"}, cookie=opa)
    assert {r["message_id"] for r in payload["readings"]} == {"m-x1", "m-x2"}
    assert payload["coverage"]["terminal_targets"] == 2, "coverage is over every reading"
    assert call(armed, "POST", VIEW, {"filter": "bogus"}, cookie=opa)[0] == 409
    assert call(armed, "POST", VIEW, {"since": "yesterday"}, cookie=opa)[0] == 409
    status, payload, _ = call(
        armed, "POST", VIEW,
        {"previous": {"m-x1": "quotation"}, "baseline": {"disagreement_rate": 0.1}},
        cookie=opa,
    )  # fmt: skip
    assert payload["drift"]["metrics"]["flips"] == {"flipped": 1, "compared": 1}
    assert payload["drift"]["alerts"]["disagreement_rate"] == "alert"


def test_http_a_duplicate_verdict_is_refused(armed: DemoServer) -> None:
    opa = _signup_cookie(armed, "opa@example.com")
    body = {
        "account": "account-a",
        "message_id": EXCLUDE_2.message_id,
        "decision_id": review.decision_id(EXCLUDE_2),
        "verdict": "incorrect",
        "evidence": [EXCLUDE_2.message_id],
    }
    assert call(armed, "POST", ASSESS, body, cookie=opa)[0] == 200
    status, payload, _ = call(armed, "POST", ASSESS, body, cookie=opa)
    assert status == 409 and "already recorded" in payload["error"]


def test_http_a_review_changes_no_request_and_sends_nothing(armed: DemoServer) -> None:
    def business() -> Any:
        out = []
        for session in armed.live.sessions.values():
            store = session._durable
            out.append(
                (
                    sorted(session.requests),
                    {r: store.get_request(r) for r in session.requests},
                    store.all_threads(),
                    store.ci_all_status(),
                    store.ci_decisions(),
                    store.ci_intent_shadow(),
                    len(session.audit.events),
                )
            )
        return out

    before = business()
    opa = _signup_cookie(armed, "opa@example.com")
    for rec in (EXCLUDE_1, EXCLUDE_2, ADMIT):
        body = {
            "message_id": rec.message_id,
            "decision_id": review.decision_id(rec),
            "verdict": "correct",
            "evidence": [rec.message_id],
        }
        assert call(armed, "POST", ASSESS, body, cookie=opa)[0] == 200
    assert business() == before
    for session in armed.live.sessions.values():
        assert not getattr(session._sink, "sent", [])


def test_http_the_shared_desk_login_cannot_open_the_review(armed: DemoServer) -> None:
    assert call(armed, "POST", VIEW, {}, cookie=desk_cookie(armed))[0] == 401

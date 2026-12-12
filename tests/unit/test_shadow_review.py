# ruff: noqa: F811  (pytest fixtures are imported, then named as parameters)
"""M5 shadow review over HTTP: assess a recommendation, change nothing else.

Synthetic data only. A reviewer must sign in individually, may act only in their own
mailbox (an admin across mailboxes only with a reason), must name evidence taken from
the recommendation itself, and the assessment is stored apart from every business
record. Even a ``correct`` verdict applies nothing.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from tests.unit.test_admin_all_accounts_view import _signup_cookie
from tests.unit.test_admin_routes import call, desk_cookie, offline, server  # noqa: F401
from tests.unit.test_conversation_endpoints import A, B, _seed, desk  # noqa: F401

from translog_quote.domain.conversation.decision import DecisionRecord, EvidenceRef
from translog_quote.interface.web.server import DemoServer
from translog_quote.pipeline.conversation.invariants import shadow_state_changes

ASSESS = "/api/live/shadow/assess"
EVIDENCE = (
    EvidenceRef(message_id="m1", kind="quote_accepted", span="We accept your offer"),
    EvidenceRef(message_id="m2", kind="rate_question", span="Is the rate firm?"),
)


class _Shadow:
    """Stands in for the analyzer in shadow: its held recommendations and reviews."""

    mode = "shadow"

    def __init__(
        self, store: Any, rid: str, *, evidence: tuple[EvidenceRef, ...] = EVIDENCE
    ) -> None:
        self._store = store
        self.rows: dict[str, Any] = {}
        self.reviews: dict[str, Any] = {}
        self.shadow_records = {
            rid: DecisionRecord(
                decision_id="d-1", request_id=rid, evidence=evidence, level="shadow"
            )
        }

    def record_review(self, review: Any) -> None:
        self._store.set_ci_review(review.field, review.model_dump_json())
        self.reviews[review.field] = review


def _arm(desk: DemoServer, rid: str = A, **kwargs: Any) -> _Shadow:
    _seed(desk, engine=False)
    session = desk.live._owner(rid)
    engine = _Shadow(session._durable, rid, **kwargs)
    session._engine = engine
    return engine


def _body(rid: str = A, **extra: Any) -> dict[str, Any]:
    return {
        "request_id": rid,
        "decision_id": "d-1",
        "verdict": "correct",
        "evidence": ["m1"],
        **extra,
    }


def _business(desk: DemoServer) -> Any:
    out = []
    for session in desk.live.sessions.values():
        store = session._durable
        out.append(
            (
                {r: store.get_request(r) for r in ("R-GMAIL-a", "R-GMAIL-a2", "R-GMAIL-b")},
                store.ci_decisions(),
                store.ci_all_status(),
                store.ci_all_shadow(),
                store.ci_messages(("m1", "m2")),
                sorted(session.requests),
            )
        )
    return out


def test_the_shared_login_is_refused(desk: DemoServer) -> None:
    _arm(desk)
    status, payload, _ = call(desk, "POST", ASSESS, _body(), cookie=desk_cookie(desk))
    assert status == 401 and "own sign-in" in payload["error"]


def test_another_mailbox_and_an_unexplained_admin_cross_over_are_refused(desk: DemoServer) -> None:
    _arm(desk)
    opa = _signup_cookie(desk, "opa@example.com")  # account-a
    boss = _signup_cookie(desk, "boss@example.com")  # admin, account-b
    assert call(desk, "POST", ASSESS, _body(B), cookie=opa)[0] == 403
    assert call(desk, "POST", ASSESS, _body(), cookie=boss)[0] == 403
    status, _, _ = call(desk, "POST", ASSESS, _body(reason="Covering for the owner."), cookie=boss)
    assert status == 200


@pytest.mark.parametrize("engine", ["off", "none"])
def test_without_shadow_mode_it_refuses_and_stays_silent(desk: DemoServer, engine: str) -> None:
    armed = _arm(desk)
    if engine == "off":
        armed.mode = "off"
    else:
        desk.live._owner(A)._engine = None
    before = _business(desk)
    opa = _signup_cookie(desk, "opa@example.com")
    assert call(desk, "POST", ASSESS, _body(), cookie=opa)[0] == 409
    assert _business(desk) == before
    assert desk.live._owner(A)._durable.ci_reviews() == {}


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"decision_id": "d-old"}, 409),
        ({"verdict": "maybe"}, 400),
        ({"evidence": []}, 400),
        ({"evidence": ["m-elsewhere"]}, 400),
        ({"evidence": ["m1", "m-elsewhere"]}, 400),
        ({"note": "x" * 501}, 400),
    ],
)
def test_a_stale_or_malformed_assessment_is_refused(
    desk: DemoServer,
    change: dict,
    expected: int,
) -> None:
    _arm(desk)
    opa = _signup_cookie(desk, "opa@example.com")
    assert call(desk, "POST", ASSESS, _body(**change), cookie=opa)[0] == expected
    assert desk.live._owner(A)._durable.ci_reviews() == {}


def test_a_recommendation_without_evidence_cannot_be_assessed(desk: DemoServer) -> None:
    _arm(desk, evidence=())
    opa = _signup_cookie(desk, "opa@example.com")
    assert call(desk, "POST", ASSESS, _body(), cookie=opa)[0] == 400
    state = call(desk, "GET", f"/api/live/state?request_id={A}", cookie=opa)[1]
    assert "shadow" not in state


def test_a_correct_verdict_stores_one_review_and_applies_nothing(
    desk: DemoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _arm(desk)
    for session in desk.live.sessions.values():  # nothing may ever be applied
        monkeypatch.setattr(
            session, "conversation_action", lambda *a, **k: pytest.fail("a decision was applied")
        )
    before = _business(desk)
    opa = _signup_cookie(desk, "opa@example.com")
    status, payload, _ = call(desk, "POST", ASSESS, _body(note="Clear acceptance."), cookie=opa)
    assert status == 200
    assert payload["shadow"]["reviews"][0]["verdict"] == "correct"
    assert _business(desk) == before, "no request, thread, status, message or decision moved"
    stored = desk.live._owner(A)._durable.ci_reviews()
    assert list(stored) == ["d-1|opa@example.com"]
    assert '"verdict":"correct"' in stored["d-1|opa@example.com"].replace(" ", "")
    assert shadow_state_changes([], tuple(desk.live._owner(A)._durable.ci_decisions())) == []
    # A later assessment by the same reviewer replaces theirs; it is not a second record.
    assert call(desk, "POST", ASSESS, _body(verdict="uncertain"), cookie=opa)[0] == 200
    assert len(desk.live._owner(A)._durable.ci_reviews()) == 1


def test_the_recommendation_is_visible_only_to_its_mailbox_and_never_in_lists(
    desk: DemoServer,
) -> None:
    _arm(desk)
    opa = _signup_cookie(desk, "opa@example.com")
    boss = _signup_cookie(desk, "boss@example.com")
    own = call(desk, "GET", f"/api/live/state?request_id={A}", cookie=opa)[1]
    assert (
        own["shadow"]["decision_id"] == "d-1" and own["shadow"]["evidence"][0]["message_id"] == "m1"
    )
    assert "shadow" not in call(desk, "GET", "/api/live/state", cookie=opa)[1], "never unless open"
    assert (
        "shadow"
        not in call(desk, "GET", f"/api/live/state?request_id={A}", cookie=desk_cookie(desk))[1]
    )
    assert "shadow" in call(desk, "GET", f"/api/live/state?request_id={A}", cookie=boss)[1]
    assert "d-1" not in str({k: v for k, v in own.items() if k != "shadow"}), "nowhere else"


def test_a_review_is_a_valid_frozen_record() -> None:
    from pydantic import ValidationError

    from translog_quote.domain.conversation.review import ShadowReview

    review = ShadowReview(
        decision_id="d", request_id="r", reviewer="x", verdict="uncertain", at=datetime.now(UTC)
    )
    with pytest.raises(ValidationError):
        review.verdict = "correct"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        ShadowReview(decision_id="d", request_id="r", reviewer="x", verdict="agree")  # type: ignore[arg-type]
    assert ShadowReview.model_validate_json(review.model_dump_json()) == review

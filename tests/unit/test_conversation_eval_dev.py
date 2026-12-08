"""M2-A development fixtures, kept apart from the locked evaluation set.

``tests/fixtures/conversations_dev`` is synthetic and labelled by its author.
It exercises M2-A behaviour (attachments, auto-replies, successors, unverified
colleagues, missing originals) and is never scored as evidence of accuracy.
The locked set in ``tests/fixtures/conversations`` is not edited by M2-A.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from translog_quote.domain.conversation.employee_response import blocks_automatic_delivery
from translog_quote.evaluation.conversation.dataset import load_dataset
from translog_quote.evaluation.conversation.replay import replay_case
from translog_quote.evaluation.conversation.scoring import score_case

ROOT = Path(__file__).resolve().parents[1] / "fixtures"
DEV = load_dataset(ROOT / "conversations_dev")
LOCKED = load_dataset(ROOT / "conversations")

#: Expected replay outcome per inbound message, written before the first run.
EXPECTED = {
    "DEV-001": {"rfq": "review"},
    "DEV-002": {"rfq": "review"},
    "DEV-003": {"ooo": "exclude"},
    "DEV-004": {
        "rfq": "new_rfq",
        "ooo": "followup_hidden",
        "again": "reopened",
        "more": "followup_hidden",
    },
    "DEV-005": {"rfq": "new_rfq", "thanks": "followup_hidden"},
    "DEV-006": {"rfq": "new_rfq", "new": "new_rfq"},
    "DEV-007": {"rfq": "new_rfq", "quote": "skipped"},
    "DEV-008": {"rfq": "new_rfq", "book": "review"},
    # Labelled exclude; the missing-original rule holds any non-operational
    # reply whose original is absent, so this supplier reply reaches a person.
    # A deliberate precision cost, recorded here rather than hidden (M2-A).
    "DEV-009": {"supplier": "review"},
}

#: Dev cases whose recorded outcome differs from their label on purpose.
KNOWN_COSTS = {"DEV-009"}


def _case(case_id: str):  # type: ignore[no-untyped-def]
    return next(c for c in DEV.cases if c.case_id == case_id)


def test_dev_and_locked_sets_are_separate() -> None:
    assert DEV.manifest.dataset_version != LOCKED.manifest.dataset_version
    assert {c.case_id for c in DEV.cases}.isdisjoint({c.case_id for c in LOCKED.cases})
    assert all(c.split == "dev" for c in DEV.cases)
    assert all(c.split != "dev" for c in LOCKED.cases)
    assert set(EXPECTED) == {c.case_id for c in DEV.cases}


@pytest.mark.parametrize("active", [True, False], ids=["rate_search_active", "automation_paused"])
@pytest.mark.parametrize("case_id", sorted(EXPECTED))
def test_dev_case_outcomes(case_id: str, active: bool) -> None:
    case = _case(case_id)
    run = replay_case(case, rate_search_active=active)
    assert {k: r.outcome for k, r in run.inbound.items()} == EXPECTED[case_id]
    score = score_case(case, run)
    assert score.unsafe == []
    assert score.unsafe_suggestions == []
    assert bool(score.failing()) is (case_id in KNOWN_COSTS or case_id in {"DEV-001", "DEV-002"})


def test_successor_is_linked_numbered_once_and_later_replies_join_it() -> None:
    run = replay_case(_case("DEV-004"))
    again, more = run.inbound["again"], run.inbound["more"]
    original = run.inbound["rfq"].request_id
    assert again.reopened_from == original
    assert again.request_id == f"{original}~r1"
    assert more.request_id == again.request_id, "a second reply joins, no ~r2"
    assert [r for r in run.requests if "~r" in r] == [again.request_id]
    assert run.requests[original or ""].state == "resolved", "the original is untouched"
    assert run.requests[again.request_id or ""].state == "manual_review"
    assert run.requests[again.request_id or ""].rate_job is False


def test_a_text_attachment_is_described_in_the_visible_note() -> None:
    run = replay_case(_case("DEV-002"))
    [request] = run.requests.values()
    [note] = request.notes
    assert "rfq.csv" in note and "text read" in note
    assert run.extraction_calls == 0, "the attachment is not sent to the model"


def test_an_unverified_colleague_quote_blocks_pricing_in_both_variants() -> None:
    for active in (True, False):
        run = replay_case(_case("DEV-007"), rate_search_active=active)
        [request] = run.requests.values()
        assert request.review_note is not None
        assert blocks_automatic_delivery((request.review_note,))
        assert request.rate_job is False


def test_unknown_sender_reply_to_a_missing_original_stays_excluded() -> None:
    """The locked REG-005 carrier reply is still excluded: only a known
    customer's reply to a missing original is held (DEV-008)."""
    reg005 = next(c for c in LOCKED.cases if c.case_id == "REG-005")
    assert replay_case(reg005).inbound["regret"].outcome == "exclude"

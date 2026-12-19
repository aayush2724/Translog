"""The intent-shadow evaluation: reproducible, labelled synthetic, and content-free."""

from __future__ import annotations

import json
from pathlib import Path

from translog_quote.evaluation.conversation import intent_shadow
from translog_quote.evaluation.conversation.dataset import load_dataset

ROOT = Path(__file__).resolve().parents[2]
DATASETS = (ROOT / "tests/fixtures/conversations", ROOT / "tests/fixtures/conversations_dev")


def test_the_report_is_reproducible() -> None:
    first, second = intent_shadow.evaluate(DATASETS), intent_shadow.evaluate(DATASETS)
    assert first == second
    assert first["sha256"] == second["sha256"]


def test_shadow_routes_every_case_exactly_as_regex_alone() -> None:
    report = intent_shadow.evaluate(DATASETS)
    cases = report["cases"]
    assert cases == 35
    assert report["routing_identical_with_shadow"] == f"{cases}/{cases}"
    assert report["compared_fields"] == [
        "inbound",
        "requests",
        "outcomes",
        "transport_calls",
        "extraction_calls",
    ]


def test_results_are_labelled_synthetic_and_never_meet_the_sample_minimum() -> None:
    report = intent_shadow.evaluate(DATASETS)
    assert report["label"].startswith("SYNTHETIC REGRESSION DATA")
    assert report["model"].startswith("none")
    assert set(report["scores"]) == {"regex", "regex_then_ai", "candidate"}
    for score in report["scores"].values():
        assert score["meets_18_3_sample_minimum"] is False
        for metric in ("A1_rfq_recall", "A2_exclusion_precision", "A3_exclusion_coverage"):
            assert score[metric]["n"] < 313


def test_the_report_carries_no_message_content() -> None:
    text = json.dumps(intent_shadow.evaluate(DATASETS))
    for root in DATASETS:
        for case in load_dataset(root).cases:
            for message in case.messages:
                lines = [line for line in message.body.splitlines() if len(line) > 12]
                assert len(message.subject) < 12 or message.subject not in text
                assert not lines or lines[0] not in text

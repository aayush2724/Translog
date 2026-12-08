"""Permanent regression coverage for conversation handling (plan M1-A).

Every (variant, case, metric) unit in the synthetic dataset is one test.
Behaviour the current implementation gets right must stay right. Behaviour it
gets wrong today is recorded in ``baseline_observed.json`` with the gap that
explains it, and runs as ``xfail(strict=True)``: a fix makes the test XPASS,
which fails the suite until the record is updated together with the fix.
"""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

import pytest

from translog_quote.evaluation.conversation.__main__ import VARIANTS, observed_baseline
from translog_quote.evaluation.conversation.dataset import load_dataset
from translog_quote.evaluation.conversation.replay import replay_case
from translog_quote.evaluation.conversation.scoring import CaseScore, score_case

DATASET = Path(__file__).resolve().parents[1] / "fixtures" / "conversations"
RECORD: dict[str, Any] = json.loads((DATASET / "baseline_observed.json").read_text())
_CASES = load_dataset(DATASET).cases
_SCORES: dict[tuple[str, str], CaseScore] = {}


def _score(variant: str, case_id: str) -> CaseScore:
    key = (variant, case_id)
    if key not in _SCORES:
        active = dict(VARIANTS)[variant]
        case = next(c for c in _CASES if c.case_id == case_id)
        _SCORES[key] = score_case(case, replay_case(case, rate_search_active=active))
    return _SCORES[key]


def _params() -> list[Any]:
    params = []
    for variant, active in VARIANTS:
        failing = RECORD[variant]["failing_metrics"]
        for case in _CASES:
            score = score_case(case, replay_case(case, rate_search_active=active))
            for metric in sorted({o.metric for o in score.outcomes}):
                marks = []
                if metric in failing.get(case.case_id, []):
                    gaps = ", ".join(RECORD["gaps"].get(case.case_id, ["UNANNOTATED"]))
                    marks.append(
                        pytest.mark.xfail(strict=True, reason=f"open defect {gaps}: {case.title}")
                    )
                params.append(
                    pytest.param(
                        variant,
                        case.case_id,
                        metric,
                        marks=marks,
                        id=f"{variant}-{case.case_id}-{metric}",
                    )
                )
    return params


@pytest.mark.parametrize(("variant", "case_id", "metric"), _params())
def test_conversation_behaviour(variant: str, case_id: str, metric: str) -> None:
    failed = [o for o in _score(variant, case_id).outcomes if o.metric == metric and not o.ok]
    assert not failed, [f"{o.unit}: expected {o.expected}, got {o.predicted}" for o in failed]


def test_the_recorded_baseline_is_exactly_what_the_code_does_now() -> None:
    observed = observed_baseline(DATASET)
    for variant, _ in VARIANTS:
        assert observed[variant] == RECORD[variant], variant  # type: ignore[index]
    assert observed["dataset_digest"] == RECORD["dataset_digest"]


def test_every_recorded_failure_names_its_gap() -> None:
    failing_cases = {
        case_id for variant, _ in VARIANTS for case_id in RECORD[variant]["failing_metrics"]
    }
    assert failing_cases == set(RECORD["gaps"])


def test_every_open_gap_is_assigned_to_a_milestone() -> None:
    """M2-A: a failure kept as an expected failure must say which milestone owns it."""
    open_gaps = {gap for gaps in RECORD["gaps"].values() for gap in gaps}
    assert open_gaps <= set(RECORD["milestones"])


def test_the_locked_dataset_is_unchanged() -> None:
    """The frozen labels are not edited to improve a score (M2-A)."""
    assert RECORD["dataset_digest"] == (
        "0bf4c14e6c891753ccb812637c4cf69af464bb6c317373c49b2f22dcf8c737b0"
    )


def test_replay_never_touches_the_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("network access during an offline replay")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    for case in _CASES:
        for _, active in VARIANTS:
            replay_case(case, rate_search_active=active)


def test_replay_reads_only_message_and_thread_paths() -> None:
    from translog_quote.evaluation.conversation.gmail_payload import (
        OfflineGmailTransport,
        OfflineTransportError,
    )

    transport = OfflineGmailTransport(_CASES[0])
    with pytest.raises(OfflineTransportError):
        transport.get_json("messages/x/modify")
    with pytest.raises(OfflineTransportError):
        transport.get_json("labels")


def test_the_report_is_deterministic(tmp_path: Path) -> None:
    from translog_quote.evaluation.conversation.__main__ import main

    main(["--dataset", str(DATASET), "--out", str(tmp_path / "a")])
    main(["--dataset", str(DATASET), "--out", str(tmp_path / "b")])
    for name in ("report.json", "report.md"):
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes()

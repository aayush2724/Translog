"""Offline conversation evaluation.

    python -m translog_quote.evaluation.conversation [--dataset DIR] [--out DIR]

Replays every case of a manifest-checked dataset through the current
implementation, with no network, model, mailbox or Redis, and writes
``report.json`` and ``report.md``. The default output directory is under the
git-ignored ``evaluation/reports/``.

Two production configurations are scored, both with the conversation engine
``off`` as production runs it. ``rate_search_active``: a VALIDATED request
that the General Cargo rule decides gets a rate job. ``automation_paused``: no
rate job. Which one production runs at a given time depends on the automation
pause flag, which this offline tool cannot see.

A third variant, ``engine_candidate`` (harness 1.3.0), is *not* production: it
adds the M3 outcome engine in shadow mode, with deterministic readings only (no
model), to measure what the engine would propose.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from translog_quote.evaluation.conversation.dataset import load_dataset
from translog_quote.evaluation.conversation.replay import CaseRun, replay_case
from translog_quote.evaluation.conversation.report import build_report, render_markdown, to_json
from translog_quote.evaluation.conversation.scoring import Aggregate, aggregate, score_case

if TYPE_CHECKING:
    from translog_quote.evaluation.conversation.schema import ConversationCase

DEFAULT_DATASET = Path("tests/fixtures/conversations")
DEFAULT_OUT = Path("evaluation/reports/conversation")
#: Production configurations: the conversation engine is ``off``.
VARIANTS = (("rate_search_active", True), ("automation_paused", False))
#: Not production: the M3 outcome engine in shadow (no model).
CANDIDATE_VARIANTS = (("engine_candidate", True),)
ALL_VARIANTS = VARIANTS + CANDIDATE_VARIANTS


def replay_variant(case: ConversationCase, name: str) -> CaseRun:
    active = dict(ALL_VARIANTS)[name]
    return replay_case(case, rate_search_active=active, engine=name in dict(CANDIDATE_VARIANTS))


def evaluate(dataset_dir: Path, *, run_label: str) -> dict[str, object]:
    dataset = load_dataset(dataset_dir)
    scored: list[tuple[str, Aggregate]] = []
    for name, _ in ALL_VARIANTS:
        agg = aggregate(score_case(c, replay_variant(c, name)) for c in dataset.cases)
        agg.engine = name in dict(CANDIDATE_VARIANTS)
        scored.append((name, agg))
    return build_report(dataset, scored, run_label=run_label)


def observed_baseline(dataset_dir: Path) -> dict[str, object]:
    """What the current implementation actually fails, per variant and case.

    Recorded to ``baseline_observed.json`` beside the dataset and checked by the
    regression tests, so a behaviour change (a fix or a new failure) cannot pass
    unnoticed. Gap annotations live in the same file and are maintained by hand.
    """
    dataset = load_dataset(dataset_dir)
    out: dict[str, object] = {"dataset_digest": dataset.digest}
    for name, _ in ALL_VARIANTS:
        failures: dict[str, list[str]] = {}
        unsafe: list[str] = []
        for case in dataset.cases:
            score = score_case(case, replay_variant(case, name))
            if score.failing():
                failures[case.case_id] = sorted(score.failing())
            unsafe += score.unsafe + score.unsafe_suggestions
        out[name] = {"failing_metrics": failures, "unsafe": unsafe}
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m translog_quote.evaluation.conversation")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--label", default="baseline")
    parser.add_argument(
        "--print-observed",
        action="store_true",
        help="print the observed failures as JSON (to refresh baseline_observed.json)",
    )
    args = parser.parse_args(argv)
    if args.print_observed:
        print(json.dumps(observed_baseline(args.dataset), indent=2, sort_keys=True))
        return 0
    report = evaluate(args.dataset, run_label=args.label)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(to_json(report))
    (args.out / "report.md").write_text(render_markdown(report))
    print(f"wrote {args.out / 'report.json'} and {args.out / 'report.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

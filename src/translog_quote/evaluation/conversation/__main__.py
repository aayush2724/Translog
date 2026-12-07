"""Offline conversation evaluation.

    python -m translog_quote.evaluation.conversation [--dataset DIR] [--out DIR]

Replays every case of a manifest-checked dataset through the current
implementation, with no network, model, mailbox or Redis, and writes
``report.json`` and ``report.md``. The default output directory is under the
git-ignored ``evaluation/reports/``.

Two configurations are scored. ``rate_search_active``: a VALIDATED request
that the General Cargo rule decides gets a rate job, and the employee-response
review skips it. ``automation_paused``: every eligible request is reviewed.
Which one production runs at a given time depends on the automation pause flag,
which this offline tool cannot see.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from translog_quote.evaluation.conversation.dataset import load_dataset
from translog_quote.evaluation.conversation.replay import replay_case
from translog_quote.evaluation.conversation.report import build_report, render_markdown, to_json
from translog_quote.evaluation.conversation.scoring import Aggregate, aggregate, score_case

DEFAULT_DATASET = Path("tests/fixtures/conversations")
DEFAULT_OUT = Path("evaluation/reports/conversation")
VARIANTS = (("rate_search_active", True), ("automation_paused", False))


def evaluate(dataset_dir: Path, *, run_label: str) -> dict[str, object]:
    dataset = load_dataset(dataset_dir)
    scored: list[tuple[str, Aggregate]] = []
    for name, active in VARIANTS:
        scores = [score_case(c, replay_case(c, rate_search_active=active)) for c in dataset.cases]
        scored.append((name, aggregate(scores)))
    return build_report(dataset, scored, run_label=run_label)


def observed_baseline(dataset_dir: Path) -> dict[str, object]:
    """What the current implementation actually fails, per variant and case.

    Recorded to ``baseline_observed.json`` beside the dataset and checked by the
    regression tests, so a behaviour change (a fix or a new failure) cannot pass
    unnoticed. Gap annotations live in the same file and are maintained by hand.
    """
    dataset = load_dataset(dataset_dir)
    out: dict[str, object] = {"dataset_digest": dataset.digest}
    for name, active in VARIANTS:
        failures: dict[str, list[str]] = {}
        unsafe: list[str] = []
        for case in dataset.cases:
            score = score_case(case, replay_case(case, rate_search_active=active))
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

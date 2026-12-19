"""Offline scoring of the intent shadow: regex, regex-then-AI, and the candidate alone.

    python -m translog_quote.evaluation.conversation.intent_shadow [--dataset DIR ...] [--out FILE]

Every dataset case is replayed twice through the real router: once with regex
alone and once with the shadow decider beside it. The two must route
identically, which this report states as a count. The shadow records then give
the candidate engine's reading of each message, scored against the case labels.

**Synthetic regression data, not real-world accuracy.** Labels are written by the
case author and the cases are few. Nothing here measures a model: without one the
candidate runs on deterministic readings (no observer, so a message regex cannot
decide is deferred). A recorded model run plugs in through ``observer``; until
the M1-B dataset exists no such result may be quoted as accuracy.

Three systems are scored on the same labelled messages:

* ``regex``: today. Quotation admits, operational excludes, uncertain is held.
* ``regex_then_ai``: regex first; the candidate's reading replaces only
  "uncertain" (plan option 2).
* ``candidate``: the candidate engine on every message (plan option 3).

A1 recall: labelled new RFQs that were admitted. A2 precision: automatic
exclusions whose label is ``exclude``. A3 coverage: labelled exclusions that
were excluded. Bounds are the exact one-sided 95% Clopper-Pearson of
``metrics.Proportion``. The §18.3 sample minimums are far above these counts, so
no result meets them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from translog_quote import bootstrap
from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord, implied_intent
from translog_quote.domain.conversation.observation import normalise_message_id
from translog_quote.evaluation.conversation.dataset import load_dataset
from translog_quote.evaluation.conversation.metrics import Proportion
from translog_quote.evaluation.conversation.replay import replay_case

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from translog_quote.evaluation.conversation.replay import CaseRun
    from translog_quote.evaluation.conversation.schema import ConversationCase

REPORT_VERSION = "1.0.0"
LABEL = "SYNTHETIC REGRESSION DATA - not a population estimate and not real-world accuracy"
DEFAULT_DATASETS = (Path("tests/fixtures/conversations"), Path("tests/fixtures/conversations_dev"))
ADMIT, EXCLUDE, HOLD = "admit", "exclude", "hold"
_RFQ = {"new_rfq", "new_rfq_in_thread"}
_CLASS = {"quotation": ADMIT, "operational": EXCLUDE, "uncertain": HOLD}


def _decision(intent: str) -> str:
    return _CLASS[intent]


def _systems(record: IntentShadowRecord) -> dict[str, str]:
    regex = _decision(record.regex_intent)
    candidate = _decision(
        implied_intent(record.candidate_kind).value if record.candidate_kind else "uncertain"
    )
    return {
        "regex": regex,
        "regex_then_ai": candidate if regex == HOLD else regex,
        "candidate": candidate,
    }


COMPARED_FIELDS = ("inbound", "requests", "outcomes", "transport_calls", "extraction_calls")


def same_run(plain: CaseRun, watched: CaseRun) -> bool:
    """Whether the two replays agree on everything a replay records: every inbound
    decision, every request, the outcome rows, and the transport and extraction call
    counts. Not only routing: shadow must change none of them."""
    return all(getattr(plain, f) == getattr(watched, f) for f in COMPARED_FIELDS)


def _case_run(
    case: ConversationCase, observer: Any
) -> tuple[dict[str, Any], dict[str, IntentShadowRecord], bool]:
    plain = replay_case(case)
    records: dict[str, IntentShadowRecord] = {}

    def keep(record: IntentShadowRecord) -> None:
        records[record.message_id] = record

    shadow = bootstrap.build_intent_shadow_decider(
        observer=observer,
        sink=keep,
        clock=bootstrap.build_fixed_clock(case.messages[0].at),
        max_model_calls_per_day=10_000,
        scope="all",
    )
    watched = replay_case(case, intent_decider=shadow)
    return plain.inbound, records, same_run(plain, watched)


def evaluate(datasets: Sequence[Path], *, observer: Any = None) -> dict[str, Any]:
    outcomes: dict[str, list[tuple[str, str, str]]] = {}  # system -> (unit, label, class)
    disagreements: list[dict[str, str]] = []
    identical = total = unread = 0
    digests: dict[str, str] = {}
    for root in datasets:
        dataset = load_dataset(root)
        digests[str(root)] = dataset.digest
        for case in dataset.cases:
            _, records, same = _case_run(case, observer)
            total += 1
            identical += int(same)
            by_message = {normalise_message_id(m.message_id): m.key for m in case.messages}
            for item in case.expected.inbound:
                key = item.key
                record = next((r for mid, r in records.items() if by_message.get(mid) == key), None)
                if record is None:
                    unread += 1
                    continue
                unit = f"{case.case_id}/{key}"
                for system, decision in _systems(record).items():
                    outcomes.setdefault(system, []).append((unit, item.intake, decision))
                regex, candidate = _systems(record)["regex"], _systems(record)["candidate"]
                if regex != candidate:
                    disagreements.append(
                        {
                            "unit": unit,
                            "label": item.intake,
                            "regex": regex,
                            "candidate": candidate,
                            "rule": record.candidate_rule,
                            "model": record.model_outcome,
                        }
                    )
    scores = {system: _score(rows) for system, rows in sorted(outcomes.items())}
    report = {
        "report_version": REPORT_VERSION,
        "label": LABEL,
        "datasets": digests,
        "model": "none (deterministic floor)"
        if observer is None
        else str(getattr(observer, "model_id", "observer")),
        "cases": total,
        "routing_identical_with_shadow": f"{identical}/{total}",
        "compared_fields": list(COMPARED_FIELDS),
        "labelled_messages_never_read_by_intent": unread,
        "scores": scores,
        "disagreements_regex_vs_candidate": sorted(disagreements, key=lambda d: d["unit"]),
    }
    report["sha256"] = hashlib.sha256(
        json.dumps(report, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return report


def _score(rows: Iterable[tuple[str, str, str]]) -> dict[str, Any]:
    rows = list(rows)
    rfq = [r for r in rows if r[1] in _RFQ]
    excluded = [r for r in rows if r[2] == EXCLUDE]
    labelled_excl = [r for r in rows if r[1] == "exclude"]
    a1 = Proportion(sum(r[2] == ADMIT for r in rfq), len(rfq))
    a2 = Proportion(sum(r[1] == "exclude" for r in excluded), len(excluded))
    a3 = Proportion(sum(r[2] == EXCLUDE for r in labelled_excl), len(labelled_excl))
    return {
        "A1_rfq_recall": a1.as_json(),
        "A2_exclusion_precision": a2.as_json(),
        "A3_exclusion_coverage": a3.as_json(),
        "false_exclusions": sorted(r[0] for r in excluded if r[1] != "exclude"),
        "missed_rfqs": sorted(r[0] for r in rfq if r[2] != ADMIT),
        "meets_18_3_sample_minimum": False,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--dataset", type=Path, action="append")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    report = evaluate(tuple(args.dataset or DEFAULT_DATASETS))
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    else:
        sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

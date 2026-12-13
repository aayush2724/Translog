"""Evaluation reports: one JSON document and a Markdown rendering of it.

Reports are deterministic. The same dataset, code and options give byte-identical
output, so a report can be diffed and its digest cited as evidence. No wall-clock
time is written; the caller names the run.

Every report carries the versions that decide its numbers (plan §18.5):
dataset version and digest, schema, harness and scoring versions, the model and
prompt (none for the baseline, whose extraction is scripted), and a per-module
hash of the deterministic rules that ran.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from translog_quote.evaluation.conversation.metrics import Proportion
from translog_quote.evaluation.conversation.replay import HARNESS_VERSION, NOT_MODELLED
from translog_quote.evaluation.conversation.schema import DATASET_SCHEMA_VERSION
from translog_quote.evaluation.conversation.scoring import ERROR_KIND, SCORING_VERSION, Aggregate

if TYPE_CHECKING:
    from collections.abc import Sequence

    from translog_quote.evaluation.conversation.dataset import Dataset

#: The deterministic rule modules whose behaviour the baseline measures.
RULE_MODULES = (
    "translog_quote.domain.conversation.intent",
    "translog_quote.domain.conversation.correlation",
    "translog_quote.domain.conversation.employee_response",
    "translog_quote.domain.goods_type",
    "translog_quote.pipeline.inbound",
    "translog_quote.pipeline.clarification_loop",
    "translog_quote.adapters.email.gmail",
    # M3: the outcome engine (scored in the engine_candidate variant only).
    "translog_quote.domain.conversation.outcome",
    "translog_quote.domain.conversation.matrix",
    "translog_quote.domain.conversation.lexical",
    "translog_quote.domain.conversation.relevance",
    "translog_quote.domain.conversation.status",
    "translog_quote.domain.conversation.decision",
    "translog_quote.pipeline.conversation.reconstructor",
    "translog_quote.pipeline.conversation.analyzer",
)

_TITLES = {
    "rfq_detection_visible": "RFQ detection: visible to a person (Q11 recall target)",
    "rfq_detection_automatic": "RFQ detection: admitted automatically",
    "rfq_detection_counted": "RFQ detection: counted as received by the desk",
    "exclusion_precision": "Non-quotation exclusion: precision",
    "exclusion_recall": "Non-quotation exclusion: recall",
    "thread_association": "Thread association",
    "employee_quote_recognition": "Employee quotation recognition (suggestion): recall",
    "employee_quote_precision": "Employee quotation recognition (suggestion): precision",
    "completion_precision": "Automatic completion: precision",
    "reopening": "Reopening: closed enquiry visible again",
    "abstention_recall": "Abstention: review where review is correct",
    "business_status": "Outcome engine: business status (non-abstained)",
    "outstanding_owner": "Outcome engine: outstanding-action owner (non-abstained)",
    "outcome_abstention_recall": "Outcome engine: review where review is correct",
    "completion_suggested_precision": "Outcome engine: suggested completion precision",
}


def rule_hashes() -> dict[str, str]:
    hashes = {}
    for name in RULE_MODULES:
        spec = importlib.util.find_spec(name)
        if spec is None or spec.origin is None:
            raise ValueError(f"rule module {name} not found")
        source = Path(spec.origin).read_bytes()
        hashes[name] = hashlib.sha256(source).hexdigest()[:16]
    return hashes


def _pct(value: float | None) -> str:
    return "not measured" if value is None else f"{100 * value:.1f}%"


def build_report(
    dataset: Dataset, variants: Sequence[tuple[str, Aggregate]], *, run_label: str
) -> dict[str, Any]:
    cases = dataset.cases
    return {
        "run_label": run_label,
        "versions": {
            "dataset_version": dataset.manifest.dataset_version,
            "dataset_digest": dataset.digest,
            "schema_version": DATASET_SCHEMA_VERSION,
            "harness_version": HARNESS_VERSION,
            "scoring_version": SCORING_VERSION,
            "model_id": None,
            "prompt_version": None,
            "extraction": "scripted fixture stubs (no model call)",
            "rules": rule_hashes(),
        },
        "dataset": {
            "cases": len(cases),
            "messages": sum(len(c.messages) for c in cases),
            "by_split": _count(c.split for c in cases),
            "by_provenance": _count(c.provenance.kind for c in cases),
            "by_label_source": _count(c.provenance.label_source for c in cases),
            "counterparty_groups": len({c.counterparty_group for c in cases}),
        },
        "caveats": [
            "All cases are synthetic and labelled by their author by construction. "
            "No independent human review has taken place.",
            "Synthetic cases are a regression suite chosen to exercise known defects. "
            "Their proportions are not estimates of production performance and cannot "
            "meet the plan's section 18.3 sample minimums.",
            "Bounds are exact one-sided 95% Clopper-Pearson, which assumes independent "
            "units. Units in one case are not independent.",
            *(f"Not modelled: {item}" for item in NOT_MODELLED),
        ],
        "variants": {name: _variant(agg) for name, agg in variants},
    }


def _count(values: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items()))


def _variant(agg: Aggregate) -> dict[str, Any]:
    coverage = Proportion(agg.inbound_total - agg.abstained, agg.inbound_total)
    return {
        "metrics": {name: p.as_json() for name, p in agg.proportions.items()},
        "automatic_decision_coverage": coverage.as_json(),
        "abstentions": agg.abstained,
        "inbound_messages": agg.inbound_total,
        "errors": {
            kind: {
                name: [
                    {"unit": o.unit, "expected": o.expected, "predicted": o.predicted}
                    for o in outcomes
                ]
                for name, outcomes in agg.failures.items()
                if outcomes and ERROR_KIND[name] == kind
            }
            for kind in ("false_positive", "false_negative", "misassociation")
        },
        "unsafe_automatic_decisions": agg.unsafe,
        "unsafe_suggestions": agg.unsafe_suggestions,
        "handled_but_still_waiting": agg.waiting_after_handled,
        "unnecessary_abstentions": agg.unnecessary_abstentions,
        "outcome_engine": agg.engine,
        "engine_abstentions": agg.engine_abstentions,
        "terminal_outcomes_held_for_review": agg.held_candidates,
    }


def render_markdown(report: dict[str, Any]) -> str:
    v = report["versions"]
    d = report["dataset"]
    lines = [
        f"# Conversation evaluation: {report['run_label']}",
        "",
        f"Dataset `{v['dataset_version']}` (digest `{v['dataset_digest'][:16]}`), "
        f"schema {v['schema_version']}, harness {v['harness_version']}, "
        f"scoring {v['scoring_version']}. Extraction: {v['extraction']}.",
        "",
        f"{d['cases']} cases, {d['messages']} messages, "
        f"{d['counterparty_groups']} counterparty groups. Splits: {d['by_split']}. "
        f"Label source: {d['by_label_source']}.",
        "",
        "## Caveats",
        "",
        *(f"- {c}" for c in report["caveats"]),
    ]
    for name, variant in report["variants"].items():
        lines += [
            "",
            f"## Variant: {name}",
            "",
            "| Metric | n | Errors | Point | One-sided 95% lower bound |",
            "|---|---|---|---|---|",
        ]
        for metric, m in variant["metrics"].items():
            lines.append(
                f"| {_TITLES[metric]} | {m['n']} | {m['errors']} | {_pct(m['point'])} "
                f"| {_pct(m['lower_bound_95_one_sided'])} |"
            )
        cov = variant["automatic_decision_coverage"]
        lines += [
            "",
            f"Automatic-decision coverage: {cov['successes']}/{cov['n']} inbound messages "
            f"({_pct(cov['point'])}); {variant['abstentions']} abstentions.",
        ]
        for title, key in (
            ("Unsafe automatic decisions", "unsafe_automatic_decisions"),
            ("Unsafe suggestions", "unsafe_suggestions"),
            ("Handled but still waiting on the desk", "handled_but_still_waiting"),
            ("Unnecessary abstentions", "unnecessary_abstentions"),
            ("Outcome engine: abstentions (NEEDS_REVIEW)", "engine_abstentions"),
            (
                "Outcome engine: terminal outcomes held for review",
                "terminal_outcomes_held_for_review",
            ),
        ):
            if key.startswith(("engine_", "terminal_")) and not variant["outcome_engine"]:
                continue
            lines += ["", f"### {title}", ""]
            lines += [f"- {item}" for item in variant[key]] or ["- none"]
        for kind, heading in (
            ("false_positive", "False positives"),
            ("false_negative", "False negatives"),
            ("misassociation", "Thread misassociations"),
        ):
            lines += ["", f"### {heading}", ""]
            by_metric = variant["errors"][kind]
            if not by_metric:
                lines.append("- none")
            for metric, errors in by_metric.items():
                lines.append(f"- **{metric}**")
                lines += [
                    f"  - {e['unit']}: expected {e['expected']}, got {e['predicted']}"
                    for e in errors
                ]
    lines += ["", "## Rule hashes", ""]
    lines += [f"- `{name}`: `{digest}`" for name, digest in v["rules"].items()]
    return "\n".join(lines) + "\n"


def to_json(report: dict[str, Any]) -> str:
    return json.dumps(report, indent=2, sort_keys=True) + "\n"

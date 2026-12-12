"""Drift monitors for the intent shadow (plan §18.4), from its own records only.

Every figure is a count, a rate or milliseconds. No span, subject or body is
read here, so nothing this module returns or logs can carry message content.
A rate over an empty set is ``None``, never 0.

Alerts follow §18.4: a rate that moves to more than twice its baseline. A rate
with no baseline (or a baseline of zero) raises no alert; it is reported as
``no_baseline`` so a missing baseline is visible rather than silently fine.
"""

from __future__ import annotations

import math
from collections import Counter
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from translog_quote.domain.conversation.intent_baseline import CURRENT_FIELD, DriftBaseline
from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord, implied_intent
from translog_quote.domain.conversation.observation import OBSERVATION_PROMPT_VERSION
from translog_quote.domain.conversation.rules import IntentKind
from translog_quote.pipeline.conversation import intent_review as review

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from translog_quote.domain.conversation.review import ShadowReview

#: Rates watched for drift. Each is a share of readings in the window.
WATCHED = (
    "disagreement_rate",
    "defer_rate",
    "needs_review_rate",
    "failure_rate",
    "timeout_rate",
    "flip_rate",
)
#: Redis commands the intent shadow adds, from its code (asserted in tests).
HSET_PER_READING = 1
HGETALL_PER_REVIEWER_VIEW = 3  # readings, reviews, baselines
#: Proposed, subject to company approval; nothing deletes or redacts yet.
RETENTION_DAYS_PROPOSED = 90


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 6) if whole else None


def in_window(
    records: Iterable[IntentShadowRecord], since: datetime | None, until: datetime | None
) -> list[IntentShadowRecord]:
    return [
        r
        for r in records
        if (since is None or (r.at is not None and r.at >= since))
        and (until is None or (r.at is not None and r.at < until))
    ]


def classes(records: Iterable[IntentShadowRecord]) -> dict[str, str]:
    """Each message's candidate reading in the router's vocabulary: a baseline
    a later period can be compared with for flips."""
    return {
        r.message_id: implied_intent(r.candidate_kind).value
        for r in records
        if review.is_prediction(r)
    }


def flips(previous: Mapping[str, str], records: Iterable[IntentShadowRecord]) -> tuple[int, int]:
    """(flipped, compared) over messages read in both periods."""
    now = classes(records)
    shared = [m for m in now if m in previous]
    return sum(now[m] != previous[m] for m in shared), len(shared)


def _p95(values: list[int]) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


def metrics(
    records: Iterable[IntentShadowRecord],
    reviews: Mapping[str, ShadowReview],
    *,
    previous: Mapping[str, str] | None = None,
) -> dict[str, object]:
    rows = list(records)
    n = len(rows)
    predictions = [r for r in rows if review.is_prediction(r)]
    states = [review.state_of(r) for r in rows]
    called = [r for r in rows if r.model_calls]
    flipped, compared = flips(previous, rows) if previous is not None else (0, 0)
    cover = review.coverage(rows, reviews)
    return {
        "readings": n,
        "predictions": len(predictions),
        "disagreement_rate": _rate(sum(r.disagrees for r in predictions), len(predictions)),
        "defer_rate": _rate(sum(r.candidate_kind == IntentKind.DEFER.value for r in rows), n),
        "needs_review_rate": _rate(
            sum(r.candidate_kind == IntentKind.REVIEW.value for r in rows), n
        ),
        "failure_rate": _rate(
            sum(s in {"timeout", "rate_limited", "model_error"} for s in states), n
        ),
        "timeout_rate": _rate(states.count("timeout"), n),
        "states": {s: states.count(s) for s in review.STATES},
        "flip_rate": _rate(flipped, compared) if previous is not None else None,
        "flips": {"flipped": flipped, "compared": compared},
        "terminal_coverage": cover.terminal_coverage,
        "outstanding_reviews": cover.outstanding,
        "model_calls": sum(r.model_calls for r in rows),
        "prompt_tokens": sum(r.prompt_tokens for r in rows),
        "completion_tokens": sum(r.completion_tokens for r in rows),
        "latency_ms_mean": round(sum(r.latency_ms for r in called) / len(called))
        if called
        else None,
        "latency_ms_p95": _p95([r.latency_ms for r in called]),
        "redis_commands": {
            "hset_intent_shadow": n * HSET_PER_READING,
            "hgetall_per_reviewer_view": HGETALL_PER_REVIEWER_VIEW,
        },
    }


def alerts(current: Mapping[str, object], baseline: Mapping[str, object]) -> dict[str, str]:
    """For each watched rate: ``alert`` (above twice its baseline), ``ok``,
    ``no_baseline`` or ``no_data``."""
    out: dict[str, str] = {}
    for name in WATCHED:
        now, then = current.get(name), baseline.get(name)
        if not isinstance(now, int | float):
            out[name] = "no_data"
        elif not isinstance(then, int | float) or then <= 0:
            out[name] = "no_baseline"
        else:
            out[name] = "alert" if now > 2 * then else "ok"
    return out


# ------------------------------------------------------------------ baselines


def current_baseline(raw: Mapping[str, str]) -> DriftBaseline | None:
    version = raw.get(CURRENT_FIELD)
    return (
        DriftBaseline.model_validate_json(raw[version])
        if version is not None and version in raw
        else None
    )


def next_version(raw: Mapping[str, str]) -> str:
    return f"v{sum(1 for k in raw if k != CURRENT_FIELD) + 1}"


def build_baseline(
    records: Iterable[IntentShadowRecord],
    reviews: Mapping[str, ShadowReview],
    *,
    version: str,
    supersedes: str | None,
    since: datetime | None,
    until: datetime | None,
    approved_by: str,
    reason: str,
    now: datetime,
) -> DriftBaseline:
    rows = list(records)
    m = metrics(rows, reviews)
    models = Counter(r.model_id for r in rows if r.model_id)
    return DriftBaseline(
        version=version,
        supersedes=supersedes,
        window_since=since,
        window_until=until,
        model_id=models.most_common(1)[0][0] if models else None,
        prompt_version=OBSERVATION_PROMPT_VERSION,
        created_at=now,
        approved_by=approved_by,
        reason=reason,
        readings=len(rows),
        metrics={
            k: float(v) if isinstance(v, int | float) else None
            for k, v in m.items()
            if k in WATCHED
        },
        classes=classes(rows),
    )


def baseline_summary(baseline: DriftBaseline | None) -> dict[str, object] | None:
    if baseline is None:
        return None
    return {
        "version": baseline.version,
        "supersedes": baseline.supersedes,
        "window_since": baseline.window_since.isoformat() if baseline.window_since else None,
        "window_until": baseline.window_until.isoformat() if baseline.window_until else None,
        "model_id": baseline.model_id,
        "prompt_version": baseline.prompt_version,
        "created_at": baseline.created_at.isoformat(),
        "approved_by": baseline.approved_by,
        "readings": baseline.readings,
        "metrics": dict(baseline.metrics),
    }


# ------------------------------------------------------------------ retention


def redacted(record: IntentShadowRecord) -> IntentShadowRecord:
    """What retention would keep: the reading without its quoted evidence. Every
    metric and the review link (``decision_id``) depend only on what remains."""
    return record.model_copy(update={"evidence": ()})


def retention_plan(
    records: Iterable[IntentShadowRecord],
    reviews: Mapping[str, ShadowReview],
    *,
    now: datetime,
    days: int = RETENTION_DAYS_PROPOSED,
) -> dict[str, object]:
    """A dry run: which readings' quoted evidence would be removed. Nothing is
    changed. A reading that still needs a review is held, because removing its
    evidence would leave the reviewer nothing to judge. Reviews, audit and the
    content-free reading itself are kept, so no review is orphaned and coverage
    and drift are unchanged."""
    cutoff = now - timedelta(days=days)
    rows = list(records)
    old = [r for r in rows if r.at is not None and r.at < cutoff]
    with_evidence = [r for r in old if r.evidence]
    held = [
        r for r in with_evidence if review.needs_review(r) and not review.reviews_of(r, reviews)
    ]
    eligible = [r for r in with_evidence if r not in held]
    return {
        "dry_run": True,
        "policy": "Remove quoted evidence from intent-shadow readings older than the "
        "retention period; keep the content-free reading and every review.",
        "retention_days": days,
        "approved": False,
        "cutoff": cutoff.isoformat(),
        "eligible": sorted(r.message_id for r in eligible),
        "held_unreviewed": sorted(r.message_id for r in held),
        "already_redacted": sum(1 for r in old if not r.evidence),
        "undated": sum(1 for r in rows if r.at is None),
        "reviews_kept": sum(len(review.reviews_of(r, reviews)) for r in eligible),
    }

"""Reviewing the intent shadow: which readings need a person, and how many got one.

A reading needs review when the candidate engine would have dropped the message
(a *terminal target*: ``EXCLUDE``) or reached a definite reading that differs
from regex (a *disagreement*). A person assesses it through the same
``ci:reviews`` ledger the outcome shadow uses, under an ``intent:`` decision id,
and nothing else is written: no request, thread, status or message changes.
Coverage is the share of terminal-target readings with at least one review; the
M5 gate (plan §18.4) is 100%.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord
from translog_quote.domain.conversation.review import (
    REVIEW_NOTE_MAX,
    VERDICTS,
    ShadowReview,
    review_field,
)
from translog_quote.domain.conversation.rules import IntentKind
from translog_quote.pipeline.conversation.shadow_review import ReviewRefusedError

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from datetime import datetime

    from translog_quote.ports.conversation_store import ConversationStorePort

INTENT_PREFIX = "intent:"


def decision_id(record: IntentShadowRecord) -> str:
    """Names the reading, not just the message: a re-read that decides differently
    is a new thing to review."""
    rule, kind = record.candidate_rule or "-", record.candidate_kind or "-"
    return f"{INTENT_PREFIX}{record.message_id}|{rule}|{kind}"


def is_prediction(record: IntentShadowRecord) -> bool:
    """A reading that decided something. A deferral, a spent budget or a crash
    decided nothing: it is counted as unanswered, never reviewed as an answer."""
    return bool(record.candidate_kind) and record.candidate_kind != IntentKind.DEFER.value


def is_terminal_target(record: IntentShadowRecord) -> bool:
    return is_prediction(record) and record.candidate_kind == IntentKind.EXCLUDE.value


def needs_review(record: IntentShadowRecord) -> bool:
    return is_terminal_target(record) or (is_prediction(record) and record.disagrees)


def state_of(record: IntentShadowRecord) -> str:
    """One label per reading, so a reviewer can tell a disagreement from a model
    that was down. Failures first: a timeout that deferred a message is a timeout."""
    if record.model_outcome == "budget_exhausted":
        return "budget_exhausted"
    if record.failure == "timeout":
        return "timeout"
    if record.failure == "rate_limited":
        return "rate_limited"
    if record.model_outcome in {"error", "contract_violation"} or record.failure:
        return "model_error"
    if record.candidate_kind == IntentKind.DEFER.value:
        return "deferred"
    if is_terminal_target(record):
        return "exclusion"
    if is_prediction(record) and record.disagrees:
        return "disagreement"
    return "abstained" if record.candidate_kind == IntentKind.REVIEW.value else "agreement"


STATES = (
    "exclusion", "disagreement", "agreement", "abstained",
    "deferred", "timeout", "rate_limited", "model_error", "budget_exhausted",
)  # fmt: skip
FILTERS = ("all", "needs_review", "outstanding", *STATES)


def matches(record: IntentShadowRecord, name: str, reviews: Mapping[str, ShadowReview]) -> bool:
    if name == "all":
        return True
    if name == "needs_review":
        return needs_review(record)
    if name == "outstanding":
        return needs_review(record) and not reviews_of(record, reviews)
    return state_of(record) == name


def reviews_of(
    record: IntentShadowRecord, reviews: Mapping[str, ShadowReview]
) -> tuple[ShadowReview, ...]:
    wanted = decision_id(record)
    return tuple(r for _, r in sorted(reviews.items()) if r.decision_id == wanted)


def parse_reviews(raw: Mapping[str, str]) -> dict[str, ShadowReview]:
    return {
        field: ShadowReview.model_validate_json(value)
        for field, value in raw.items()
        if field.startswith(INTENT_PREFIX)
    }


@dataclass(frozen=True, slots=True)
class IntentCoverage:
    readings: int
    predictions: int
    unanswered: int
    terminal_targets: int
    terminal_reviewed: int
    disagreements: int
    disagreements_reviewed: int
    #: Of reviewed disagreements, the reviewer's latest-per-reviewer verdicts.
    verdicts: Mapping[str, int]
    #: Readings that need review (terminal target or disagreement) and have none.
    outstanding: int = 0

    @property
    def terminal_coverage(self) -> float | None:
        """Reviewed terminal targets over all of them; ``None`` with none to review
        (no coverage is claimed from an empty set)."""
        return self.terminal_reviewed / self.terminal_targets if self.terminal_targets else None

    @property
    def meets_full_terminal_coverage(self) -> bool:
        return self.terminal_targets > 0 and self.terminal_reviewed == self.terminal_targets

    def as_json(self) -> dict[str, object]:
        return {
            "readings": self.readings,
            "predictions": self.predictions,
            "unanswered": self.unanswered,
            "terminal_targets": self.terminal_targets,
            "terminal_reviewed": self.terminal_reviewed,
            "terminal_coverage": self.terminal_coverage,
            "meets_full_terminal_coverage": self.meets_full_terminal_coverage,
            "disagreements": self.disagreements,
            "disagreements_reviewed": self.disagreements_reviewed,
            "disagreement_verdicts": dict(self.verdicts),
            "outstanding": self.outstanding,
        }


def coverage(
    records: Iterable[IntentShadowRecord], reviews: Mapping[str, ShadowReview]
) -> IntentCoverage:
    rows = list(records)
    verdicts = dict.fromkeys(VERDICTS, 0)
    terminal = terminal_done = disagree = disagree_done = outstanding = 0
    for record in rows:
        mine = reviews_of(record, reviews)
        outstanding += int(needs_review(record) and not mine)
        if is_terminal_target(record):
            terminal += 1
            terminal_done += int(bool(mine))
        if is_prediction(record) and record.disagrees:
            disagree += 1
            disagree_done += int(bool(mine))
            for review in mine:
                verdicts[review.verdict] += 1
    predictions = sum(is_prediction(r) for r in rows)
    return IntentCoverage(
        len(rows), predictions, len(rows) - predictions, terminal, terminal_done,
        disagree, disagree_done, verdicts, outstanding,
    )  # fmt: skip


def assess(
    store: ConversationStorePort,
    *,
    message_id: str,
    decision: str,
    reviewer: str,
    verdict: str,
    evidence_ids: tuple[str, ...],
    note: str,
    attribution: dict[str, str | bool | int],
    now: datetime,
) -> ShadowReview:
    raw = store.ci_intent_shadow().get(message_id)
    if raw is None:
        raise ReviewRefusedError(409, "There is no intent shadow reading to assess.")
    record = IntentShadowRecord.model_validate_json(raw)
    if decision != decision_id(record):
        raise ReviewRefusedError(409, "That reading has been replaced; reload it.")
    if not needs_review(record):
        raise ReviewRefusedError(409, "That reading is not a prediction that needs review.")
    if verdict not in VERDICTS:
        raise ReviewRefusedError(400, "The verdict must be correct, incorrect or uncertain.")
    allowed = {record.message_id} | {e.message_id for e in record.evidence if e.message_id}
    chosen = tuple(dict.fromkeys(evidence_ids))
    if not chosen or any(m not in allowed for m in chosen):
        raise ReviewRefusedError(400, "Name the message (or evidence) this reading rests on.")
    clean = " ".join(note.split())
    if len(clean) > REVIEW_NOTE_MAX:
        raise ReviewRefusedError(400, f"The note is limited to {REVIEW_NOTE_MAX} characters.")
    evidence = tuple(e for e in record.evidence if e.message_id in chosen)
    previous = parse_reviews(store.ci_reviews()).get(review_field(decision, reviewer))
    if previous is not None and (previous.verdict, previous.note, previous.evidence) == (
        verdict,
        clean,
        evidence,
    ):
        raise ReviewRefusedError(409, "You have already recorded this verdict.")
    review = ShadowReview(
        decision_id=decision,
        request_id=record.message_id,
        reviewer=reviewer,
        verdict=verdict,  # type: ignore[arg-type]
        evidence=evidence,
        note=clean,
        at=now,
        attribution=attribution,
    )
    store.set_ci_review(review.field, review.model_dump_json())
    return review

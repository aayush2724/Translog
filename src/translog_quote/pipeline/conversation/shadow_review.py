"""Assessing a shadow recommendation: write one review, change nothing else.

The only write is ``ci:reviews`` (through the analyzer's held copy). No request,
thread, ``ci:status``, ``ci:messages`` or ``ci:decisions`` is touched, nothing is
enqueued or sent, and a ``correct`` verdict applies nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from translog_quote.domain.conversation.review import (
    REVIEW_NOTE_MAX,
    VERDICTS,
    ShadowReview,
)

if TYPE_CHECKING:
    from datetime import datetime

    from translog_quote.pipeline.conversation.analyzer import ConversationAnalyzer


class ReviewRefusedError(Exception):
    """A refusal with the HTTP status the desk answers with."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def reviewable(analyzer: ConversationAnalyzer, request_id: str) -> bool:
    """A recommendation is shown and assessable only with evidence behind it."""
    record = analyzer.shadow_records.get(request_id)
    return record is not None and bool(record.evidence)


def assess(
    analyzer: ConversationAnalyzer,
    *,
    request_id: str,
    decision_id: str,
    reviewer: str,
    verdict: str,
    evidence_ids: tuple[str, ...],
    note: str,
    attribution: dict[str, str | bool | int],
    now: datetime,
) -> ShadowReview:
    record = analyzer.shadow_records.get(request_id)
    if analyzer.mode != "shadow" or record is None:
        raise ReviewRefusedError(409, "There is no shadow recommendation to assess.")
    if record.decision_id != decision_id:
        raise ReviewRefusedError(409, "That recommendation has been replaced; reload it.")
    if verdict not in VERDICTS:
        raise ReviewRefusedError(400, "The verdict must be correct, incorrect or uncertain.")
    by_message = {e.message_id: e for e in record.evidence if e.message_id}
    chosen = tuple(dict.fromkeys(evidence_ids))
    if not chosen or any(m not in by_message for m in chosen):
        raise ReviewRefusedError(
            400, "Choose the evidence from this recommendation that supports it."
        )
    clean = " ".join(note.split())
    if len(clean) > REVIEW_NOTE_MAX:
        raise ReviewRefusedError(400, f"The note is limited to {REVIEW_NOTE_MAX} characters.")
    review = ShadowReview(
        decision_id=decision_id,
        request_id=request_id,
        reviewer=reviewer,
        verdict=verdict,  # type: ignore[arg-type]
        evidence=tuple(by_message[m] for m in chosen),
        note=clean,
        at=now,
        attribution=attribution,
    )
    analyzer.record_review(review)
    return review

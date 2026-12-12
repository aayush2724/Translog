"""A reviewer's assessment of one shadow recommendation (plan §M5).

Kept apart from every business record: it lives in its own ``ci:reviews`` ledger,
is read by nothing that applies a decision, and a ``correct`` verdict is only a
stored value. Frozen, ``extra="forbid"``, every field defaulted except identity.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from translog_quote.domain.conversation.decision import EvidenceRef

REVIEW_SCHEMA_VERSION = 1
REVIEW_NOTE_MAX = 500
Verdict = Literal["correct", "incorrect", "uncertain"]
VERDICTS: tuple[str, ...] = ("correct", "incorrect", "uncertain")


class ShadowReview(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = REVIEW_SCHEMA_VERSION
    decision_id: str
    request_id: str
    reviewer: str
    verdict: Verdict
    evidence: tuple[EvidenceRef, ...] = ()
    note: str = Field(default="", max_length=REVIEW_NOTE_MAX)
    at: datetime | None = None
    attribution: dict[str, str | bool | int] = {}

    @property
    def field(self) -> str:
        """One review per reviewer per recommendation; a later one replaces it."""
        return review_field(self.decision_id, self.reviewer)


def review_field(decision_id: str, reviewer: str) -> str:
    return f"{decision_id}|{reviewer}"

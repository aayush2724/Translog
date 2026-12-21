"""What a reviewer may say about an M5-S2 shadow record, and the shapes that carry it.

A verdict is a label about the shadow candidate, kept in its own ledger. Nothing here
(or anything that reads it) routes, counts, drafts, approves or sends: the router never
sees a verdict, and a verdict never switches a model or a mailbox on. The vocabulary is
closed and holds no free text, so a verdict cannot carry customer correspondence.

``basis`` says what the reviewer had in front of them, because judgements made from
telemetry alone, from the original message, and from persisted evidence are not
interchangeable when pooled (plan section 18.4). The server decides which bases are
possible for a record; the client only picks among them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime  # noqa: TC003 - pydantic resolves the annotations at runtime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from translog_quote.domain.conversation.intent_shadow import (
    IntentShadowRecord,  # noqa: TC001 - used at runtime by the dataclasses below
)

REVIEW_SCHEMA_VERSION = 1

Verdict = Literal["regex_correct", "candidate_correct", "both_wrong", "unclear"]
VERDICTS: tuple[str, ...] = ("regex_correct", "candidate_correct", "both_wrong", "unclear")

ReviewBasis = Literal["telemetry_only", "original_message", "persisted_evidence"]
BASES: tuple[str, ...] = ("telemetry_only", "original_message", "persisted_evidence")

EvidenceState = Literal["persisted", "not_persisted"]

PAGE_DEFAULT = 25
PAGE_MAX = 50
#: The most records one summary reads for the reviewer's own mailbox.
SUMMARY_MAX_RECORDS = 500
#: The most records one summary reads per mailbox in the administrator's all-mailbox view.
ADMIN_SUMMARY_MAX_RECORDS = 200

_DAY = re.compile(r"[0-9]{8}")
_DIGEST = re.compile(r"[0-9a-f]{24}")
_CURSOR = re.compile(r"[0-9]{13}:[0-9a-f]{24}")


def valid_digest(value: str) -> bool:
    return _DIGEST.fullmatch(value) is not None


def valid_cursor(value: str) -> bool:
    return _CURSOR.fullmatch(value) is not None


def parse_day(value: str, *, today: date, retention_days: int) -> str | None:
    """``value`` if it is a real calendar day inside the retention window, else ``None``.

    A day outside the window can hold nothing (records expire), so asking for it is
    refused rather than answered with an empty page that would cost a Redis command."""
    if _DAY.fullmatch(value) is None:
        return None
    try:
        parsed = datetime.strptime(value, "%Y%m%d").date()  # noqa: DTZ007 - a calendar day
    except ValueError:
        return None
    age = (today - parsed).days
    return value if 0 <= age <= max(1, retention_days) else None


def evidence_state(record: IntentShadowRecord) -> EvidenceState:
    """Whether the stored record still holds anything derived from the customer's text."""
    return "persisted" if (record.evidence or record.candidate_reason) else "not_persisted"


class ShadowVerdict(BaseModel):
    """One reviewer's immutable verdict on one record. Frozen, ``extra="forbid"``, defaulted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = REVIEW_SCHEMA_VERSION
    verdict: Verdict
    basis: ReviewBasis = "telemetry_only"
    reviewer: str = Field(min_length=1, max_length=200)
    at: datetime
    day: str
    digest: str
    evidence_state: EvidenceState = "not_persisted"
    # Fixed-vocabulary copies, so a verdict stays usable after its record has expired.
    regex_intent: str = ""
    candidate_kind: str = ""
    model_id: str | None = None
    rules_version: str = ""


@dataclass(frozen=True)
class StoredRecord:
    day: str
    digest: str
    record: IntentShadowRecord


@dataclass(frozen=True)
class ReviewPage:
    items: tuple[StoredRecord, ...] = ()
    #: This reviewer's own verdicts on the page's records, by digest.
    mine: dict[str, ShadowVerdict] = field(default_factory=dict)
    #: The last index member scanned (not the last row returned), or ``None`` at the end.
    next_cursor: str | None = None
    #: Index members scanned; ``scanned - len(items)`` were expired or unreadable and skipped.
    scanned: int = 0

"""Named, evidence-backed review decisions, separate from delivery claims."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from translog_quote.domain.clarification.pending import DraftSnapshot
from translog_quote.domain.conversation.model import Thread
from translog_quote.domain.workflow import QuotationRequest


class Reconciliation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["non_quotation", "followup", "manual_quotation", "completed"]
    by: str = Field(min_length=1, max_length=200)
    at: datetime
    note: str = Field(min_length=1, max_length=4000)
    evidence_ids: tuple[str, ...] = Field(min_length=1, max_length=20)
    canonical_request_id: str | None = Field(default=None, max_length=200)
    employee_response: str | None = Field(default=None, max_length=32000)
    manually_quoted: bool = False

    @model_validator(mode="after")
    def evidence_required(self) -> Reconciliation:
        if (
            not self.by.strip()
            or not self.note.strip()
            or any(not x.strip() for x in self.evidence_ids)
        ):
            raise ValueError("A named reviewer and concrete evidence are required")
        if (self.kind == "followup") != bool(self.canonical_request_id):
            raise ValueError("Only a follow-up must identify its original request")
        if (self.kind in {"manual_quotation", "completed"} or self.manually_quoted) and (
            not self.employee_response or not self.employee_response.strip()
        ):
            raise ValueError("A manual quotation must preserve the actual employee response")
        return self


class IntentConfirmation(BaseModel):
    """A named person's confirmation that a held message is a genuine quotation enquiry.

    It claims no commercial outcome: the request stays open, now counted as received, and can
    still be resolved or quoted. Kept in its own ledger, apart from :class:`Reconciliation`, so a
    release that does not know it never reads it."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    by: str = Field(min_length=1, max_length=200)
    at: datetime
    note: str = Field(default="", max_length=4000)
    evidence_ids: tuple[str, ...] = Field(min_length=1, max_length=20)


def normalized_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    result = {}
    for name, model in (
        ("request", QuotationRequest),
        ("thread", Thread),
        ("draft", DraftSnapshot),
    ):
        raw = snapshot.get(name)
        result[name] = model.model_validate(raw).model_dump(mode="json") if raw else None
    return result


def review_revision(snapshot: dict[str, Any]) -> str:
    data = json.dumps(normalized_snapshot(snapshot), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()

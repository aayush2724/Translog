"""What the candidate intent engine would have decided, beside what regex did.

A record is observation only: the router has already acted on the regex reading
by the time one is written, and nothing here is read back to route, count,
draft or send. Telemetry fields are counts and milliseconds, never text.
"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 - pydantic resolves the annotation at runtime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from translog_quote.domain.conversation.decision import EvidenceRef
from translog_quote.domain.conversation.intent import MailIntent
from translog_quote.domain.conversation.rules import IntentKind

INTENT_SHADOW_SCHEMA_VERSION = 1

FailureKind = Literal["", "timeout", "rate_limited", "other"]
ModelOutcome = Literal[
    "ok", "not_called", "unavailable", "contract_violation", "budget_exhausted", "error"
]

_ADMITS = frozenset(
    {IntentKind.ADMIT_RFQ, IntentKind.ADMIT_RFQ_REVIEW, IntentKind.NEW_ENQUIRY_IN_THREAD}
)


def implied_intent(kind: str) -> MailIntent:
    """The router's vocabulary for a candidate decision: admits are quotation,
    an exclusion is operational, everything else stays uncertain."""
    if kind in {k.value for k in _ADMITS}:
        return MailIntent.QUOTATION
    if kind == IntentKind.EXCLUDE.value:
        return MailIntent.OPERATIONAL
    return MailIntent.UNCERTAIN


class IntentShadowRecord(BaseModel):
    """One ``ci:intent-shadow`` row. Frozen, ``extra="forbid"``, defaulted (S-6)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = INTENT_SHADOW_SCHEMA_VERSION
    message_id: str
    regex_intent: str
    candidate_kind: str = ""
    candidate_rule: str = ""
    candidate_reason: str = ""
    model_outcome: ModelOutcome = "not_called"
    evidence: tuple[EvidenceRef, ...] = ()
    rules_version: str = ""
    model_id: str | None = None
    at: datetime | None = None
    failure: FailureKind = ""
    """Why a model call failed, as a fixed label (never the provider's message)."""
    model_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0

    @property
    def disagrees(self) -> bool:
        """The candidate reached a definite reading that differs from regex."""
        if not self.candidate_kind:
            return False
        implied = implied_intent(self.candidate_kind)
        return implied is not MailIntent.UNCERTAIN and implied.value != self.regex_intent

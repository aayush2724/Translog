"""Decision records, revisions and the mode/ceiling plan (plan §10.2 mode
table, §11.2, §11.3).

A :class:`DecisionRecord` is the append-only, auditable unit of the programme:
what the system (or a named person) decided about one enquiry, from which
evidence, against which input revision, under which rule versions, at which
level. Records live only in ``ci:decisions`` (S-3), are written with
``HSETNX`` (never overwritten, never deleted, §11.5), and a reversal is a new
record that ``supersedes`` the old one.

:func:`plan_decision` turns an outcome proposal into what a commit may do in a
given mode: record only (``shadow``), record a suggestion, apply a visibility
change, or (``auto``, M6 only) apply an automatic change with a legal workflow
edge. It is pure; the store re-checks every gate inside its transaction.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from translog_quote.domain.conversation.matrix import Gates, workflow_effect
from translog_quote.domain.conversation.observation import normalise_message_id
from translog_quote.domain.conversation.outcome import (
    RULES_FINGERPRINT,
    OutcomeProposal,
)
from translog_quote.domain.conversation.rules import INTENT_RULES_VERSION
from translog_quote.domain.conversation.status import (
    BusinessStatus,
    ConversationStatus,
    Owner,
)
from translog_quote.domain.workflow import RequestState

DECISION_SCHEMA_VERSION = 1
#: Version of the automation policy (ceilings and evidence classes, §9.4).
POLICY_VERSION = "m3-policy-1"
RULES_VERSIONS = (INTENT_RULES_VERSION, RULES_FINGERPRINT, POLICY_VERSION)
#: Spans are bounded (§13.2): no message body is copied into Redis.
EVIDENCE_SPAN_MAX = 400

Mode = Literal["off", "shadow", "suggest", "auto"]
DecisionLevel = Literal["shadow", "suggest", "auto", "human"]


class EvidenceRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: str = ""
    kind: str = ""
    span: str = Field(default="", max_length=EVIDENCE_SPAN_MAX)
    source: str = ""
    reasons: tuple[str, ...] = ()


class DecisionRecord(BaseModel):
    """One ``ci:decisions`` row (§11.3). Frozen, ``extra="forbid"``, every
    field defaulted except identity (S-6)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = DECISION_SCHEMA_VERSION
    decision_id: str
    request_id: str
    account_id: str = ""
    level: DecisionLevel = "shadow"
    from_status: BusinessStatus | None = None
    to_status: BusinessStatus = BusinessStatus.NEEDS_REVIEW
    workflow_effect: RequestState | None = None
    category: str | None = None
    owner: Owner = "unknown"
    evidence: tuple[EvidenceRef, ...] = ()
    facts: dict[str, str | bool | int] = {}
    input_revision: str = ""
    rules_version: str = "+".join(RULES_VERSIONS)
    prompt_version: str | None = None
    model_id: str | None = None
    by: str = "system"
    at: datetime | None = None
    supersedes: str | None = None
    note: str = ""

    @model_validator(mode="after")
    def _human_needs_a_note(self) -> DecisionRecord:
        if self.level == "human" and (not self.note.strip() or self.by == "system"):
            raise ValueError("A human decision needs a named person and a note")
        return self


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def conversation_revision(request_revision: str, messages_digest: str, status_version: int) -> str:
    """§11.2. Any change to the request, thread or draft, to a message's current
    text, role or completeness, to the status row, or to a rule version gives a
    new revision, so an earlier decision can never be re-applied to it."""
    return hashlib.sha256(
        canonical(
            {
                "request": request_revision,
                "messages": messages_digest,
                "status_version": status_version,
                "rules": list(RULES_VERSIONS),
            }
        ).encode()
    ).hexdigest()


def decision_id(
    request_id: str, input_revision: str, to_status: str, level: str, by: str, *, extra: str = ""
) -> str:
    """Deterministic: the same analysis of the same revision is the same id,
    which is what makes a re-run a no-op (§11.4 step 6)."""
    return hashlib.sha256(
        canonical(
            [request_id, input_revision, "+".join(RULES_VERSIONS), to_status, level, by, extra]
        ).encode()
    ).hexdigest()


@dataclass(frozen=True, slots=True)
class DecisionPlan:
    """What a commit of this proposal may do."""

    record: bool
    level: DecisionLevel
    #: Write the new business status to ``ci:status``.
    apply_status: bool
    workflow_effect: RequestState | None
    gates_closed: tuple[str, ...]
    #: ``ci:shadow`` only (shadow mode, non-visibility decisions).
    shadow_only: bool = False


_NOTHING = DecisionPlan(False, "shadow", False, None, ())


def plan_decision(
    proposal: OutcomeProposal,
    *,
    mode: Mode,
    state: RequestState,
    gates: Gates,
    ceilings: dict[str, str] | None = None,
    visibility_writes: bool = False,
) -> DecisionPlan:
    """The §10.2 mode table applied to one proposal.

    ``off`` does nothing at all. ``shadow`` records; it writes a status only for
    a visibility change and only with ``visibility_writes``. ``suggest`` applies
    visibility changes and records suggestions. ``auto`` additionally applies an
    ``auto_eligible`` change whose category ceiling is ``auto``, with every gate
    clear, and then only along a legal workflow edge (§10.3). Before M6 every
    ceiling defaults to ``shadow``.
    """
    if mode == "off" or proposal.level == "none":
        return _NOTHING
    closed = gates.closed()
    if proposal.level == "visibility":
        if mode == "shadow" and not visibility_writes:
            return DecisionPlan(True, "shadow", False, None, closed, shadow_only=True)
        level: DecisionLevel = "shadow" if mode == "shadow" else "auto"
        return DecisionPlan(True, level, True, None, closed)
    if mode == "shadow":
        return DecisionPlan(True, "shadow", False, None, closed, shadow_only=True)
    ceiling = (ceilings or {}).get(proposal.category or "", "shadow")
    automatic = (
        mode == "auto"
        and proposal.level == "auto_eligible"
        and ceiling == "auto"
        and not [g for g in closed if g != "G-MODE"]
    )
    if not automatic:
        return DecisionPlan(True, "suggest", False, None, closed)
    effect = workflow_effect(state, proposal.to_status, employee_quoted=proposal.employee_quoted)
    return DecisionPlan(True, "auto", True, effect, closed)


def evidence_refs(proposal: OutcomeProposal) -> tuple[EvidenceRef, ...]:
    refs: list[EvidenceRef] = []
    for step in proposal.steps:
        event = step.event
        if not event.message_id and not event.reasons:
            continue
        refs.append(
            EvidenceRef(
                message_id=normalise_message_id(event.message_id),
                kind=event.kind.value,
                span=event.span[:EVIDENCE_SPAN_MAX],
                source=event.source,
                reasons=event.reasons,
            )
        )
    return tuple(refs)


def build_record(
    proposal: OutcomeProposal,
    plan: DecisionPlan,
    *,
    account_id: str,
    input_revision: str,
    at: datetime,
    by: str = "system",
    prompt_version: str | None = None,
    model_id: str | None = None,
    analysis_key: str = "",
    analysed_through: datetime | None = None,
    request_revision: str = "",
    message_count: int = 0,
) -> DecisionRecord:
    to_status = proposal.to_status.value
    return DecisionRecord(
        decision_id=decision_id(proposal.request_id, input_revision, to_status, plan.level, by),
        request_id=proposal.request_id,
        account_id=account_id,
        level=plan.level,
        from_status=proposal.from_status,
        to_status=proposal.to_status,
        workflow_effect=plan.workflow_effect,
        category=proposal.category,
        owner=proposal.owner,
        evidence=evidence_refs(proposal),
        facts={
            "history_complete": proposal.history_complete,
            "conflicting_quotes": proposal.conflicting_quotes,
            "delivery_unverified": proposal.delivery_unverified,
            "evidence_class": proposal.evidence.value,
            "proposal_level": proposal.level,
            "owner_reason": proposal.owner_reason,
            "gates": ",".join(plan.gates_closed),
            "reasons": ",".join(proposal.reasons),
            "candidates": ",".join(c.value for c in proposal.candidates),
            "analysis_key": analysis_key,
            "request_revision": request_revision,
            "message_count": message_count,
            "analysed_through": analysed_through.isoformat() if analysed_through else "",
        },
        input_revision=input_revision,
        prompt_version=prompt_version,
        model_id=model_id,
        by=by,
        at=at,
    )


def next_status(
    current: ConversationStatus | None,
    proposal: OutcomeProposal,
    record: DecisionRecord,
    *,
    analysed_revision: str,
    count_identity: str,
    analysed_through: datetime | None = None,
) -> ConversationStatus:
    """The ``ci:status`` row after ``record`` applies (version + 1)."""
    base = current or ConversationStatus(request_id=proposal.request_id)
    return base.model_copy(
        update={
            "request_id": proposal.request_id,
            "status": proposal.to_status,
            "owner": proposal.owner,
            "owner_reason": proposal.owner_reason,
            "history_complete": proposal.history_complete,
            "conflicting_quotes": proposal.conflicting_quotes,
            "delivery_unverified": proposal.delivery_unverified,
            "current_quote_message_id": proposal.current_quote_message_id,
            "count_identity": base.count_identity or count_identity,
            "last_decision_id": record.decision_id,
            "analysed_revision": analysed_revision,
            "analysed_through": analysed_through or base.analysed_through,
            "version": base.version + 1,
        }
    )


CommitResult = Literal["applied", "already_applied", "stale", "refused", "shadow_recorded"]


@dataclass(frozen=True, slots=True)
class CommitOutcome:
    result: CommitResult
    reason: str = ""


@dataclass(frozen=True, slots=True)
class DecisionCommit:
    """Everything one atomic decision commit writes (§11.4), computed before the
    transaction. The store re-reads and re-checks inside it."""

    record: DecisionRecord
    plan: DecisionPlan
    #: The ``ci:status`` row to write, or ``None``. Without ``plan.apply_status``
    #: it is bookkeeping only: the status is unchanged and only
    #: ``analysed_revision`` (the §11.7 restart key) and ``version`` move.
    status: ConversationStatus | None = None
    #: ``review_revision`` of the request, thread and draft at analysis.
    expected_request_revision: str = ""
    #: ``ci:status`` version at analysis (0 when the request had no row).
    expected_status_version: int = 0
    #: The request after its legal workflow edge, when ``plan.workflow_effect``.
    workflow_request: Any = None
    #: New requests written in the same transaction (a reversal successor).
    new_requests: tuple[Any, ...] = ()
    #: One serialised ``AuditEvent`` of an existing type, or ``None``.
    audit_event: str | None = None

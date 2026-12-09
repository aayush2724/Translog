"""The rollback fence and older-writer detection (plan §13.7).

A release that does not understand ``ci:*`` must never act on a request in a
way a newer decision forbids. The procedure (``docs/railway-deployment.md``):
pause automation, deploy the older SHA read-only, confirm sending is disabled,
and record the fence in ``ci:meta``. This module records it, assesses it on
start, and lifts it on a named person's authority.

``ci:meta`` holds one record::

    {"kind": "fence" | "checkpoint", "at": ..., "by": ...,
     "audit_len": int, "request_revisions_digest": str,
     "revisions": {request_id: review_revision}, "lifted_at": ..., "stale": [...]}

* ``fence``: written before rolling back (rule 2d). Until a person lifts it,
  automatic decisions are refused (the ``G-FENCE`` gate).
* ``checkpoint``: what the newer release last left behind (at a lift, an
  acknowledgement, or a clean stop with the engine on). A change against it
  that the newer release did not make is an unfenced older writer (rule 4):
  automatic decisions are refused until a person acknowledges.
* No record at all: there is nothing to compare against, so automatic mode is
  refused until a person records a checkpoint. A false alarm only blocks
  ``auto``; ``shadow`` and ``suggest`` are never blocked (rule 5).

Lifting (rule 3) re-derives every request that changed while fenced, as a
human decision by the person lifting, and clears its analysis key so it is
analysed again. Earlier suggestions cannot be confirmed afterwards, because
their request revision no longer matches (``ConversationActions.confirm``).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from translog_quote.domain.conversation.integrity import check_ci_integrity
from translog_quote.errors import IllegalTransition
from translog_quote.pipeline.conversation.actions import ConversationActions

if TYPE_CHECKING:
    from translog_quote.ports.clock import ClockPort

FenceState = Literal["clean", "fenced", "older_writer", "no_checkpoint"]


@dataclass
class FenceAssessment:
    state: FenceState
    changed: tuple[str, ...] = ()
    audit_grew_by: int = 0
    record: dict[str, Any] | None = None

    @property
    def auto_allowed(self) -> bool:
        return self.state == "clean" and not bool(self.record and self.record.get("auto_blocked"))


@dataclass
class LiftReport:
    stale: list[str] = field(default_factory=list)
    rederived: list[str] = field(default_factory=list)
    integrity_problems: list[str] = field(default_factory=list)

    @property
    def auto_allowed(self) -> bool:
        return not self.integrity_problems


def revisions(store: Any) -> dict[str, str]:
    return {
        r.request_id: store.request_revision(r.request_id)
        for r in sorted(store.all_requests(), key=lambda r: r.request_id)
    }


def _digest(revs: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(revs, sort_keys=True).encode()).hexdigest()


#: ``ci:meta`` fields that are not the fence's, kept across fence writes.
CARRIED_META_KEYS = frozenset({"history_cursor"})


def _record(
    kind: str, store: Any, *, by: str, audit_len: int, clock: ClockPort, **extra: Any
) -> dict[str, Any]:
    revs = revisions(store)
    carried = {k: v for k, v in (store.ci_meta() or {}).items() if k in CARRIED_META_KEYS}
    return {
        **carried,
        "kind": kind,
        "at": clock.now().isoformat(),
        "by": by,
        "audit_len": audit_len,
        "request_revisions_digest": _digest(revs),
        "revisions": revs,
        **extra,
    }


def plan_fence(store: Any, *, by: str, audit_len: int, clock: ClockPort) -> dict[str, Any]:
    """The fence record (rule 2d), not yet written."""
    if not by.strip():
        raise IllegalTransition("A fence is recorded by a named person.")
    record = _record("fence", store, by=by.strip(), audit_len=audit_len, clock=clock)
    record["fenced_at"] = record["at"]
    return record


def record_fence(store: Any, *, by: str, audit_len: int, clock: ClockPort) -> dict[str, Any]:
    record = plan_fence(store, by=by, audit_len=audit_len, clock=clock)
    store.set_ci_meta(record)
    return record


def write_checkpoint(
    store: Any, *, by: str, audit_len: int, clock: ClockPort, **extra: Any
) -> dict[str, Any]:
    """What this release leaves behind, for rule 4 on the next start."""
    record = _record("checkpoint", store, by=by, audit_len=audit_len, clock=clock, **extra)
    store.set_ci_meta(record)
    return record


def assess(store: Any, *, audit_len: int) -> FenceAssessment:
    """Compare the store with ``ci:meta``. Read-only."""
    meta = store.ci_meta()
    if not meta:
        return FenceAssessment("no_checkpoint")
    before: dict[str, str] = dict(meta.get("revisions") or {})
    now = revisions(store)
    changed = tuple(
        sorted(rid for rid in set(before) | set(now) if before.get(rid) != now.get(rid))
    )
    grew = audit_len - int(meta.get("audit_len", 0))
    if meta.get("kind") == "fence" and not meta.get("lifted_at"):
        return FenceAssessment("fenced", changed, grew, meta)
    if changed or grew != 0:
        return FenceAssessment("older_writer", changed, grew, meta)
    return FenceAssessment("clean", (), 0, meta)


def lift(
    store: Any,
    *,
    by: str,
    note: str,
    audit_len: int,
    clock: ClockPort,
    account_id: str = "",
) -> LiftReport:
    """Lift a fence (rule 3) or acknowledge an older writer (rule 4).

    Every request that changed and has a status row is re-derived from its
    workflow state, as a human decision by ``by``. Then a checkpoint is
    written. Automatic mode stays blocked (``auto_blocked``) while the
    integrity check reports a problem; a person then lifts the pause."""
    assessment = assess(store, audit_len=audit_len)
    if assessment.state == "clean":
        raise IllegalTransition("There is no fence or older change to lift.")
    actions = ConversationActions(store, clock, account_id=account_id)
    report = LiftReport(stale=list(assessment.changed))
    for rid in assessment.changed:
        row = store.ci_status(rid)
        if row is None or store.get_request(rid) is None:
            continue
        actions.rederive(rid, by=by, note=note, expected_version=row.version)
        report.rederived.append(rid)
    requests = {r.request_id: r for r in store.all_requests()}
    report.integrity_problems = check_ci_integrity(store.ci_dump(), requests).problems
    write_checkpoint(
        store,
        by=by.strip(),
        audit_len=audit_len,
        clock=clock,
        lifted_at=clock.now().isoformat(),
        lifted_state=assessment.state,
        stale=report.stale,
        auto_blocked=not report.auto_allowed,
    )
    return report

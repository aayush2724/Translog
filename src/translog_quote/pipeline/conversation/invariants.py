"""The M5 audit invariant: shadow mode changes no request (plan M5, acceptance).

Pure. ``shadow_state_changes`` returns the audit events that applied a decision
recorded at level ``shadow``; the production check is that this is empty.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from translog_quote.pipeline.audit import AuditEvent, AuditEventType

if TYPE_CHECKING:
    from collections.abc import Iterable

    from translog_quote.domain.conversation.decision import DecisionRecord

_APPLYING = frozenset({AuditEventType.STATE_CHANGED, AuditEventType.MANUAL_REVIEW_RESOLVED})


def shadow_state_changes(
    events: Iterable[AuditEvent], decisions: Iterable[DecisionRecord]
) -> list[AuditEvent]:
    shadow_ids = {d.decision_id for d in decisions if d.level == "shadow"}
    return [
        e
        for e in events
        if e.event in _APPLYING
        and (e.detail.get("decision_id") in shadow_ids or e.detail.get("level") == "shadow")
    ]

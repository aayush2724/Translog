"""How far an intent decision may act on its own (plan §8.3 ceilings, §18).

A decision is a recommendation until this policy says otherwise. Every
category except ``automated`` (which acts today, unchanged) is capped at
``suggest`` until its activation evidence is recorded (M6, §18.5), and an
activation set is configuration a person changes, never something a model or
an evaluation run turns on. E1 evidence never acts alone.
"""

from __future__ import annotations

from enum import StrEnum

from translog_quote.domain.conversation.rules import (
    EvidenceClass,
    ExclusionCategory,
    IntentDecision,
    IntentKind,
)


class AutomationLevel(StrEnum):
    AUTO = "auto"
    SUGGEST = "suggest"
    REVIEW = "review"


#: Categories that act automatically today, before this programme.
ALWAYS_AUTOMATIC = frozenset({ExclusionCategory.AUTOMATED})


def automation_level(
    decision: IntentDecision,
    *,
    activated: frozenset[ExclusionCategory] = frozenset(),
) -> AutomationLevel:
    kind = decision.kind
    if kind in (IntentKind.REVIEW, IntentKind.ADMIT_RFQ_REVIEW, IntentKind.DEFER):
        return AutomationLevel.REVIEW
    if kind is IntentKind.SUGGEST_LINK:
        return AutomationLevel.SUGGEST
    if kind is IntentKind.EXCLUDE:
        category = decision.category
        if category in ALWAYS_AUTOMATIC and decision.evidence is EvidenceClass.E3:
            return AutomationLevel.AUTO
        if (
            category is not None
            and category in activated
            and decision.evidence in (EvidenceClass.E2, EvidenceClass.E3)
        ):
            return AutomationLevel.AUTO
        return AutomationLevel.SUGGEST
    if decision.evidence is EvidenceClass.E1:
        return AutomationLevel.SUGGEST
    # Admission, header links and a new enquiry in a thread act today.
    return AutomationLevel.AUTO

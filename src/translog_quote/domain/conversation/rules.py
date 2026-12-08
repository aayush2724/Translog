"""Quotation intent rules I1–I13 (plan §8.4). Deterministic; first match wins.

The input is hard facts (correlation, role, the existing regex reading, the
shipment fields the existing extraction found) plus the *validated*
observations from :mod:`.evidence`. The model never sees these rules and its
output cannot name a decision (§16).

Two guards make the table's first-match order mean what the table says:

* I7 and I8 do not admit when the existing regex reads OPERATIONAL. That is the
  I11 conflict, and it goes to a person rather than to whichever rule is
  listed first.
* I10 does not exclude when the regex reads QUOTATION. Today such a message is
  admitted; a model disagreeing with it is again I11.

Invariants (property-tested):

* No EXCLUDE while the focus messages carry any customer RFQ-kind observation,
  of any polarity or validity. A negated or hypothetical RFQ goes to review.
* No path from model unavailability to EXCLUDE: without usable observations
  only I1, I2, I5, I9, I12 and I13 can fire, or DEFER.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from translog_quote.domain.conversation.intent import MailIntent
from translog_quote.domain.conversation.observation import (
    RFQ_KINDS,
    CheckedObservation,
    ObservationKind,
    Polarity,
    Role,
    Validity,
)

if TYPE_CHECKING:
    from translog_quote.domain.conversation.evidence import EvidenceReport

INTENT_RULES_VERSION = "m2b-intent-1"


class IntentKind(StrEnum):
    ADMIT_RFQ = "admit_rfq"
    ADMIT_RFQ_REVIEW = "admit_rfq_review"
    LINK_FOLLOWUP = "link_followup"
    SUGGEST_LINK = "suggest_link"
    NEW_ENQUIRY_IN_THREAD = "new_enquiry_in_thread"
    EXCLUDE = "exclude"
    REVIEW = "review"
    DEFER = "defer"


class ExclusionCategory(StrEnum):
    AUTOMATED = "automated"
    CARRIER_STATUS = "carrier_status"
    SUPPLIER_OFFER = "supplier_offer"
    SUPPLIER_RESPONSE = "supplier_response"
    OPERATIONAL = "operational"
    MARKETING = "marketing"
    INTERNAL = "internal"
    ACKNOWLEDGEMENT_ONLY = "acknowledgement_only"


class EvidenceClass(StrEnum):
    E1 = "E1"  # validated model observation alone
    E2 = "E2"  # validated model observation with deterministic support
    E3 = "E3"  # deterministic fact (headers, role, configured data)
    E3_TEXT = "E3-text"  # the existing regex alone
    NONE = "n/a"


class Correlation(StrEnum):
    AMBIGUOUS = "ambiguous"
    LINKED = "linked"
    NONE = "none"


class ModelStatus(StrEnum):
    OK = "ok"
    NOT_CALLED = "not_called"  # a prefilter decided, or mode off
    UNAVAILABLE = "unavailable"
    BUDGET_EXHAUSTED = "budget_exhausted"
    CONTRACT_VIOLATION = "contract_violation"


#: The validated observation that an I10 exclusion needs, per category.
EXCLUSION_KINDS: dict[ObservationKind, ExclusionCategory] = {
    ObservationKind.SUPPLIER_OFFER: ExclusionCategory.SUPPLIER_OFFER,
    ObservationKind.BOOKING_OR_EXECUTION: ExclusionCategory.OPERATIONAL,
    ObservationKind.MARKETING_OR_NOTICE: ExclusionCategory.MARKETING,
    ObservationKind.ACKNOWLEDGEMENT: ExclusionCategory.ACKNOWLEDGEMENT_ONLY,
}


@dataclass(frozen=True, slots=True)
class IntentInput:
    correlation: Correlation
    focus_role: Role
    regex: MailIntent
    model: ModelStatus = ModelStatus.NOT_CALLED
    report: EvidenceReport | None = None
    carrier_status: bool = False
    #: The linked enquiry's lane (origin, destination) and commodity, normalised.
    enquiry_lane: tuple[str, str] | None = None
    enquiry_commodity: str | None = None
    observed_commodity: str | None = None
    #: An open enquiry of the same customer sharing an exact reference token.
    shared_reference_with: str | None = None
    #: Shipment fields the existing extraction found in the focus message.
    shipment_fields: int = 0
    body_empty: bool = False
    document_attachments: int = 0
    #: Categories whose §8.3 deterministic support is present.
    exclusion_support: frozenset[ExclusionCategory] = frozenset()


@dataclass(frozen=True, slots=True)
class IntentDecision:
    kind: IntentKind
    rule: str
    evidence: EvidenceClass = EvidenceClass.NONE
    category: ExclusionCategory | None = None
    reason: str = ""
    multi_shipment: bool = False
    link_to: str | None = None


def decide(facts: IntentInput) -> IntentDecision:
    report = facts.report
    checked = report.checked if report is not None else ()
    usable = report.usable if report is not None else ()
    customer = facts.focus_role is Role.CUSTOMER
    any_rfq = any(c.observation.kind in RFQ_KINDS for c in checked)
    affirmed_rfq = tuple(
        c
        for c in usable
        if c.validity is Validity.VALID
        and c.observation.kind in RFQ_KINDS
        and c.observation.polarity is Polarity.AFFIRMED
        and c.author_role is Role.CUSTOMER
    )
    capped = any("split_uncertain" in c.reasons for c in affirmed_rfq)

    if facts.correlation is Correlation.AMBIGUOUS:
        return IntentDecision(IntentKind.REVIEW, "I1", EvidenceClass.E3, reason="ambiguous_headers")
    if (facts.focus_role is Role.AUTOMATED or facts.carrier_status) and not any_rfq:
        category = (
            ExclusionCategory.CARRIER_STATUS
            if facts.carrier_status
            else ExclusionCategory.AUTOMATED
        )
        return IntentDecision(IntentKind.EXCLUDE, "I2", EvidenceClass.E3, category=category)
    if facts.model is ModelStatus.CONTRACT_VIOLATION or (
        report is not None and report.suspected_injection
    ):
        return IntentDecision(IntentKind.REVIEW, "I3", reason="injection_or_contract")
    if facts.correlation is Correlation.LINKED:
        if customer and affirmed_rfq and _differs(facts, affirmed_rfq):
            return IntentDecision(IntentKind.NEW_ENQUIRY_IN_THREAD, "I4", EvidenceClass.E2)
        return IntentDecision(IntentKind.LINK_FOLLOWUP, "I5", EvidenceClass.E3)
    if customer and affirmed_rfq and facts.shared_reference_with is not None:
        return IntentDecision(
            IntentKind.SUGGEST_LINK,
            "I6",
            EvidenceClass.E2,
            link_to=facts.shared_reference_with,
            reason="shared_reference_token",
        )
    multi = _multi_shipment(affirmed_rfq)
    if customer and affirmed_rfq and facts.regex is MailIntent.QUOTATION:
        return _admit("I7", EvidenceClass.E1 if capped else EvidenceClass.E2, multi)
    if (
        customer
        and facts.regex is not MailIntent.OPERATIONAL
        and (
            any(c.observation.kind is ObservationKind.RFQ_REQUEST for c in affirmed_rfq)
            or (
                any(c.observation.kind is ObservationKind.RFQ_DETAILS for c in affirmed_rfq)
                and facts.shipment_fields >= 2
            )
        )
    ):
        strong = facts.shipment_fields >= 2 and not capped
        return _admit("I8", EvidenceClass.E2 if strong else EvidenceClass.E1, multi)
    if customer and facts.body_empty and facts.document_attachments >= 1:
        return IntentDecision(
            IntentKind.ADMIT_RFQ_REVIEW,
            "I9",
            EvidenceClass.E1,
            reason="details_likely_in_attachment",
        )
    if not any_rfq and facts.regex is not MailIntent.QUOTATION:
        for c in usable:
            found = EXCLUSION_KINDS.get(c.observation.kind)
            if (
                found is not None
                and c.validity is Validity.VALID
                and c.observation.polarity is Polarity.AFFIRMED
                and found in facts.exclusion_support
                and (
                    found is not ExclusionCategory.SUPPLIER_OFFER or c.author_role is Role.SUPPLIER
                )
            ):
                return IntentDecision(IntentKind.EXCLUDE, "I10", EvidenceClass.E2, category=found)
    if (facts.regex is MailIntent.OPERATIONAL and affirmed_rfq) or (
        facts.regex is MailIntent.QUOTATION
        and any(
            c.validity is Validity.VALID and c.observation.kind in EXCLUSION_KINDS for c in usable
        )
        and not affirmed_rfq
    ):
        return IntentDecision(IntentKind.REVIEW, "I11", reason="conflicting_evidence")
    if facts.regex is MailIntent.QUOTATION:
        # Reached only when I7 (model agrees) and I11 (model contradicts) did
        # not fire, so the observations add nothing: today's admission stands.
        return IntentDecision(IntentKind.ADMIT_RFQ, "I12", EvidenceClass.E3_TEXT)
    if facts.model in (ModelStatus.UNAVAILABLE, ModelStatus.BUDGET_EXHAUSTED):
        return IntentDecision(IntentKind.DEFER, "DEFER", reason=facts.model.value)
    return IntentDecision(IntentKind.REVIEW, "I13", reason="uncertain")


def _admit(rule: str, evidence: EvidenceClass, multi: bool) -> IntentDecision:
    if multi:
        # §8.6: one record cannot be quoted as though it covered both shipments.
        return IntentDecision(
            IntentKind.ADMIT_RFQ_REVIEW,
            rule,
            evidence,
            reason="multi_shipment",
            multi_shipment=True,
        )
    return IntentDecision(IntentKind.ADMIT_RFQ, rule, evidence)


def _norm(value: str) -> str:
    return " ".join(value.casefold().split())


def _differs(facts: IntentInput, rfq: tuple[CheckedObservation, ...]) -> bool:
    """I4: the observed lane or commodity contradicts the linked enquiry."""
    if facts.enquiry_lane is not None:
        known = tuple(_norm(part) for part in facts.enquiry_lane)
        for c in rfq:
            lane = c.observation.lane
            if lane is not None and tuple(_norm(part) for part in lane) != known:
                return True
    return (
        facts.enquiry_commodity is not None
        and facts.observed_commodity is not None
        and _norm(facts.enquiry_commodity) != _norm(facts.observed_commodity)
    )


def _multi_shipment(rfq: tuple[CheckedObservation, ...]) -> bool:
    lanes: dict[int, tuple[str, ...]] = {}
    for c in rfq:
        ref, lane = c.observation.shipment_ref, c.observation.lane
        if ref is not None and lane is not None:
            lanes.setdefault(ref, tuple(_norm(part) for part in lane))
    return len(lanes) >= 2 and len(set(lanes.values())) >= 2

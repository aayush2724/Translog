"""M2-B: intent rules I1–I13 (plan §8.4), the automation policy, and the two
property invariants M2 requires:

* no EXCLUDE while any customer RFQ observation exists;
* no path from model unavailability to EXCLUDE.

``hypothesis`` is not a dependency, so the properties draw from a seeded
generator over the whole input space: reproducible, and wide.
"""

from __future__ import annotations

import random
from dataclasses import replace

import pytest

from translog_quote.domain.conversation.evidence import EvidenceReport
from translog_quote.domain.conversation.intent import MailIntent
from translog_quote.domain.conversation.observation import (
    RFQ_KINDS,
    CheckedObservation,
    Observation,
    ObservationKind,
    Polarity,
    Role,
    Validity,
)
from translog_quote.domain.conversation.policy import AutomationLevel, automation_level
from translog_quote.domain.conversation.rules import (
    Correlation,
    EvidenceClass,
    ExclusionCategory,
    IntentInput,
    IntentKind,
    ModelStatus,
    decide,
)

K = ObservationKind


def _c(
    kind: ObservationKind,
    *,
    role: Role = Role.CUSTOMER,
    polarity: Polarity = Polarity.AFFIRMED,
    validity: Validity = Validity.VALID,
    reasons: tuple[str, ...] = (),
    ref: int | None = None,
    lane: tuple[str, str] | None = None,
) -> CheckedObservation:
    return CheckedObservation(
        observation=Observation(kind=kind, polarity=polarity, shipment_ref=ref, lane=lane),
        validity=validity,
        reasons=reasons,
        author_role=role,
    )


def _report(*checked: CheckedObservation, injected: frozenset[str] = frozenset()) -> EvidenceReport:
    return EvidenceReport(checked=checked, suspected_injection=injected)


def _in(*checked: CheckedObservation, **kw: object) -> IntentInput:
    base = IntentInput(
        correlation=Correlation.NONE,
        focus_role=Role.CUSTOMER,
        regex=MailIntent.UNCERTAIN,
        model=ModelStatus.OK,
        report=_report(*checked),
    )
    return replace(base, **kw)  # type: ignore[arg-type]


RFQ = _c(K.RFQ_REQUEST)


@pytest.mark.parametrize(
    ("facts", "kind", "rule"),
    [
        (_in(RFQ, correlation=Correlation.AMBIGUOUS), IntentKind.REVIEW, "I1"),
        (_in(focus_role=Role.AUTOMATED), IntentKind.EXCLUDE, "I2"),
        (_in(carrier_status=True, regex=MailIntent.QUOTATION), IntentKind.EXCLUDE, "I2"),
        (_in(RFQ, model=ModelStatus.CONTRACT_VIOLATION, report=None), IntentKind.REVIEW, "I3"),
        (
            IntentInput(
                correlation=Correlation.NONE,
                focus_role=Role.CUSTOMER,
                regex=MailIntent.QUOTATION,
                model=ModelStatus.OK,
                report=_report(RFQ, injected=frozenset({"m"})),
            ),
            IntentKind.REVIEW,
            "I3",
        ),
        (
            _in(
                _c(K.NEW_SHIPMENT_IN_THREAD, lane=("DEL", "AMS")),
                correlation=Correlation.LINKED,
                enquiry_lane=("BOM", "FRA"),
            ),
            IntentKind.NEW_ENQUIRY_IN_THREAD,
            "I4",
        ),
        (
            _in(
                _c(K.RFQ_DETAILS, lane=("bom", " fra")),
                correlation=Correlation.LINKED,
                enquiry_lane=("BOM", "FRA"),
            ),
            IntentKind.LINK_FOLLOWUP,
            "I5",
        ),
        (
            _in(
                RFQ,
                correlation=Correlation.LINKED,
                enquiry_commodity="Machine parts",
                observed_commodity="lithium batteries",
            ),
            IntentKind.NEW_ENQUIRY_IN_THREAD,
            "I4",
        ),
        (_in(correlation=Correlation.LINKED), IntentKind.LINK_FOLLOWUP, "I5"),
        (_in(RFQ, shared_reference_with="E:R-9"), IntentKind.SUGGEST_LINK, "I6"),
        (_in(RFQ, regex=MailIntent.QUOTATION), IntentKind.ADMIT_RFQ, "I7"),
        (_in(RFQ), IntentKind.ADMIT_RFQ, "I8"),
        (_in(_c(K.RFQ_DETAILS), shipment_fields=2), IntentKind.ADMIT_RFQ, "I8"),
        (_in(body_empty=True, document_attachments=1), IntentKind.ADMIT_RFQ_REVIEW, "I9"),
        (
            _in(
                _c(K.BOOKING_OR_EXECUTION),
                regex=MailIntent.OPERATIONAL,
                exclusion_support=frozenset({ExclusionCategory.OPERATIONAL}),
            ),
            IntentKind.EXCLUDE,
            "I10",
        ),
        (_in(RFQ, regex=MailIntent.OPERATIONAL), IntentKind.REVIEW, "I11"),
        (_in(_c(K.MARKETING_OR_NOTICE), regex=MailIntent.QUOTATION), IntentKind.REVIEW, "I11"),
        (
            _in(regex=MailIntent.QUOTATION, model=ModelStatus.UNAVAILABLE, report=None),
            IntentKind.ADMIT_RFQ,
            "I12",
        ),
        (_in(_c(K.QUESTION_TO_US), regex=MailIntent.QUOTATION), IntentKind.ADMIT_RFQ, "I12"),
        (_in(model=ModelStatus.UNAVAILABLE, report=None), IntentKind.DEFER, "DEFER"),
        (_in(model=ModelStatus.BUDGET_EXHAUSTED, report=None), IntentKind.DEFER, "DEFER"),
        (_in(), IntentKind.REVIEW, "I13"),
        # RFQ_DETAILS without two extracted fields is not enough to admit.
        (_in(_c(K.RFQ_DETAILS), shipment_fields=1), IntentKind.REVIEW, "I13"),
    ],
)
def test_rule_table(facts: IntentInput, kind: IntentKind, rule: str) -> None:
    decision = decide(facts)
    assert (decision.kind, decision.rule) == (kind, rule)


def test_i10_needs_deterministic_support_and_a_supplier_role() -> None:
    booking = _c(K.BOOKING_OR_EXECUTION)
    assert decide(_in(booking, regex=MailIntent.OPERATIONAL)).rule == "I13"
    support = frozenset({ExclusionCategory.SUPPLIER_OFFER})
    assert decide(_in(_c(K.SUPPLIER_OFFER, role=Role.UNKNOWN), exclusion_support=support)).rule == (
        "I13"
    )
    supplier = _c(K.SUPPLIER_OFFER, role=Role.SUPPLIER)
    assert decide(_in(supplier, exclusion_support=support)).kind is IntentKind.EXCLUDE


@pytest.mark.parametrize("polarity", list(Polarity))
@pytest.mark.parametrize("validity", list(Validity))
def test_any_rfq_observation_blocks_exclusion(polarity: Polarity, validity: Validity) -> None:
    """ "We don't need a quote now, but next month for 500 kg BOM–FRA" still
    blocks I10, whatever the model or the validator made of it."""
    facts = _in(
        _c(K.BOOKING_OR_EXECUTION),
        _c(K.RFQ_REQUEST, polarity=polarity, validity=validity),
        regex=MailIntent.OPERATIONAL,
        exclusion_support=frozenset(ExclusionCategory),
    )
    assert decide(facts).kind is not IntentKind.EXCLUDE


def test_multi_shipment_goes_to_review_admission() -> None:
    facts = _in(
        _c(K.RFQ_REQUEST, ref=1, lane=("BOM", "FRA")),
        _c(K.RFQ_DETAILS, ref=2, lane=("DEL", "JFK")),
        regex=MailIntent.QUOTATION,
    )
    decision = decide(facts)
    assert (decision.kind, decision.multi_shipment) == (IntentKind.ADMIT_RFQ_REVIEW, True)
    # Packages of one shipment, or two refs on the same lane, are one enquiry.
    same = _in(
        _c(K.RFQ_REQUEST, ref=1, lane=("BOM", "FRA")),
        _c(K.RFQ_DETAILS, ref=2, lane=("bom", "fra")),
        regex=MailIntent.QUOTATION,
    )
    assert decide(same).kind is IntentKind.ADMIT_RFQ


def test_split_uncertain_caps_evidence_at_e1() -> None:
    capped = _in(_c(K.RFQ_REQUEST, reasons=("split_uncertain",)), regex=MailIntent.QUOTATION)
    assert decide(capped).evidence is EvidenceClass.E1
    assert decide(_in(RFQ, regex=MailIntent.QUOTATION)).evidence is EvidenceClass.E2


def test_review_only_rfq_does_not_admit_but_still_blocks_exclusion() -> None:
    weak = _c(K.RFQ_REQUEST, validity=Validity.REVIEW_ONLY)
    assert decide(_in(weak)).kind is IntentKind.REVIEW


# ------------------------------------------------------------------ policy


def test_only_automated_exclusion_acts_without_activation() -> None:
    i2 = decide(_in(focus_role=Role.AUTOMATED))
    assert automation_level(i2) is AutomationLevel.AUTO
    operational = decide(
        _in(
            _c(K.BOOKING_OR_EXECUTION),
            regex=MailIntent.OPERATIONAL,
            exclusion_support=frozenset({ExclusionCategory.OPERATIONAL}),
        )
    )
    assert automation_level(operational) is AutomationLevel.SUGGEST
    activated = frozenset({ExclusionCategory.OPERATIONAL})
    assert automation_level(operational, activated=activated) is AutomationLevel.AUTO


def test_policy_levels() -> None:
    assert automation_level(decide(_in())) is AutomationLevel.REVIEW
    assert automation_level(decide(_in(RFQ, regex=MailIntent.QUOTATION))) is AutomationLevel.AUTO
    # I8 on the model's word alone (no extracted fields) is E1: suggest only.
    assert automation_level(decide(_in(RFQ))) is AutomationLevel.SUGGEST
    assert automation_level(decide(_in(RFQ, shipment_fields=2))) is AutomationLevel.AUTO
    assert automation_level(decide(_in(RFQ, shared_reference_with="x"))) is AutomationLevel.SUGGEST
    e1 = decide(_in(_c(K.RFQ_REQUEST, reasons=("split_uncertain",))))
    assert automation_level(e1) is AutomationLevel.SUGGEST
    defer = decide(_in(model=ModelStatus.UNAVAILABLE, report=None))
    assert automation_level(defer) is AutomationLevel.REVIEW


# -------------------------------------------------------------- properties


def _random_input(rng: random.Random) -> IntentInput:
    checked = tuple(
        _c(
            rng.choice(list(ObservationKind)),
            role=rng.choice(list(Role)),
            polarity=rng.choice(list(Polarity)),
            validity=rng.choice(list(Validity)),
            reasons=rng.choice(((), ("split_uncertain",))),
            ref=rng.choice((None, 1, 2)),
            lane=rng.choice((None, ("BOM", "FRA"), ("DEL", "JFK"))),
        )
        for _ in range(rng.randint(0, 4))
    )
    model = rng.choice(list(ModelStatus))
    return IntentInput(
        correlation=rng.choice(list(Correlation)),
        focus_role=rng.choice(list(Role)),
        regex=rng.choice(list(MailIntent)),
        model=model,
        report=_report(*checked, injected=rng.choice((frozenset(), frozenset({"m"}))))
        if model is ModelStatus.OK
        else None,
        carrier_status=rng.random() < 0.15,
        enquiry_lane=rng.choice((None, ("BOM", "FRA"))),
        enquiry_commodity=rng.choice((None, "parts")),
        observed_commodity=rng.choice((None, "parts", "batteries")),
        shared_reference_with=rng.choice((None, "E:R-1")),
        shipment_fields=rng.randint(0, 3),
        body_empty=rng.random() < 0.2,
        document_attachments=rng.randint(0, 2),
        exclusion_support=frozenset(c for c in ExclusionCategory if rng.random() < 0.5),
    )


def test_property_no_exclusion_while_an_rfq_observation_exists() -> None:
    rng = random.Random(20261208)
    seen = 0
    for _ in range(20000):
        facts = _random_input(rng)
        if facts.report and any(c.observation.kind in RFQ_KINDS for c in facts.report.checked):
            seen += 1
            assert decide(facts).kind is not IntentKind.EXCLUDE, facts
    assert seen > 1000


def test_property_model_unavailability_never_leads_to_exclusion() -> None:
    """Without observations only I2, today's deterministic robot rule, can
    exclude; and taking the model away never *creates* an exclusion."""
    rng = random.Random(8)
    for _ in range(5000):
        facts = _random_input(rng)
        for status in (
            ModelStatus.UNAVAILABLE,
            ModelStatus.BUDGET_EXHAUSTED,
            ModelStatus.NOT_CALLED,
        ):
            down = replace(facts, model=status, report=None)
            decision = decide(down)
            if decision.kind is IntentKind.EXCLUDE:
                assert decision.rule == "I2"
                assert down.focus_role is Role.AUTOMATED or down.carrier_status


def test_property_decisions_are_deterministic_and_never_auto_exclude_unactivated() -> None:
    rng = random.Random(3)
    for _ in range(3000):
        facts = _random_input(rng)
        decision = decide(facts)
        assert decide(facts) == decision
        if decision.kind is IntentKind.EXCLUDE and decision.rule != "I2":
            assert automation_level(decision) is AutomationLevel.SUGGEST

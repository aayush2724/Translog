"""Cargo plausibility: weight against size, as WARNINGs for a person to check.

The live case (2026-10-19) was "300 kg, 3 pieces, 5 x 5 x 5 cm": every field
present, every rule passed, and the quotation went out on cargo denser than any
material. These tests pin the rules, their documented limits, the unit-slip
hints, and — just as important — that nothing about the warnings blocks,
rewrites or questions an otherwise valid request.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from tests.unit import test_web_live as web
from tests.unit.test_quotation_stage import APPROVER, CLOCK, packet_for
from tests.unit.test_validation import _complete_record

from translog_quote.domain.clarification.compose import identify_unresolved
from translog_quote.domain.quotation import (
    Approved,
    build_quotation,
    compose_review_body,
    quotation_message,
)
from translog_quote.domain.shipment import CargoDimensions
from translog_quote.domain.shipment.units import to_inches
from translog_quote.domain.shipment.weight import CBM_PER_CUBIC_INCH
from translog_quote.domain.validation import (
    DEFAULT_LIMITS,
    PlausibilityLimits,
    ValidationRuleId,
    ValidationSeverity,
    plausibility_warnings,
    validate_shipment,
)
from translog_quote.domain.workflow import RequestState
from translog_quote.interface.web import live_serialize

if TYPE_CHECKING:
    from translog_quote.adapters.email import CollectingEmailSink
    from translog_quote.config import Settings

CM = 2.54  # centimetres per inch


def _cm(length: float, width: float, height: float) -> CargoDimensions:
    """Dimensions stated in centimetres, held in inches as the record holds them."""
    return CargoDimensions(length=length / CM, width=width / CM, height=height / CM)


def _record(weight_kg: float | None, dims: CargoDimensions | None, pcs: int | None) -> Any:
    return _complete_record(weight_kg=weight_kg, dimensions_in=dims, pcs=pcs)


def _rules(record: Any) -> list[ValidationRuleId]:
    return [issue.rule_id for issue in plausibility_warnings(record)]


def _weight_for(density: float, dims: CargoDimensions, pcs: int) -> float:
    """The weight that gives exactly ``density`` for these pieces."""
    cubic_inches = dims.length * dims.width * dims.height
    return density * cubic_inches * CBM_PER_CUBIC_INCH * pcs


# --- the live case ------------------------------------------------------------------


def test_300_kg_in_three_5_cm_boxes_is_flagged_as_impossible() -> None:
    result = validate_shipment(_record(300.0, _cm(5, 5, 5), 3))

    assert result.is_valid  # a warning never makes the shipment invalid
    [warning] = result.warnings
    assert warning.rule_id is ValidationRuleId.CARGO_DENSITY_IMPOSSIBLE
    assert warning.severity is ValidationSeverity.WARNING
    assert "300 kg in 3 pieces" in warning.message
    assert "5 x 5 x 5 cm" in warning.message
    assert "800,000 kg/m³" in warning.message
    assert "client's email" in warning.message  # says what to do
    # The one slip that makes it ordinary: sides 10x larger (50 cm) → 800 kg/m³,
    # offered as a condition, never as what the client wrote.
    assert "Possible explanation, not confirmed: if each side were 10 times larger" in (
        warning.message
    )
    assert "the density would be 800 kg/m³" in warning.message


def test_live_t3_through_the_real_conversion_reports_what_was_recorded() -> None:
    """Regression: the live request stored "5 x 5 x 5 cm" via `to_inches`, which
    rounds UP to 0.1 in (1.9685 → 2.0 in = 5.08 cm). The warning must report
    the density of what was recorded — 762,797 kg/m³, checked by hand below —
    and say so, rather than the 800,000 of the client's literal 5 cm."""
    side = to_inches(5, "cm")
    assert side == 2.0
    record = _record(300.0, CargoDimensions(length=side, width=side, height=side), 3)

    [warning] = plausibility_warnings(record)

    by_hand = 300 / (3 * (5.08 / 100) ** 3)  # 3 boxes of 5.08 cm, in m³
    assert round(by_hand) == 762_797
    assert "762,797 kg/m³" in warning.message
    assert "2 x 2 x 2 in (5.08 x 5.08 x 5.08 cm) each, as recorded" in warning.message
    assert "the density would be 763 kg/m³" in warning.message  # 50.8 cm sides


def test_every_hint_is_a_condition_not_a_finding() -> None:
    """The hint describes what *would* make the figures ordinary. It never says
    what the client actually wrote or meant."""
    cases = [
        _record(300.0, _cm(5, 5, 5), 3),
        _record(400.0, _cm(20, 20, 20), 1),
        _record(50.0, _cm(600, 400, 400), 1),
        _record(20.0, _cm(100, 80, 60), 10),
        _record(2.0, _cm(100, 100, 100), 1),
    ]
    for record in cases:
        message = plausibility_warnings(record)[-1].message
        hint = message.split("Possible explanation, not confirmed: ", 1)[1]
        assert hint.startswith("if ")
        assert ", the density would be " in hint
        for assertion in (" is in ", " are in ", " were read as ", " is 10 times", " is for "):
            assert assertion not in hint


def test_the_warning_never_changes_the_record() -> None:
    record = _record(300.0, _cm(5, 5, 5), 3)
    before = record.model_copy()

    validate_shipment(record)

    assert record == before


# --- plausible cargo stays quiet ----------------------------------------------------------


@pytest.mark.parametrize(
    ("weight", "dims", "pcs"),
    [
        (160.0, _cm(60, 40, 40), 3),  # live T1: cotton garments, ~556 kg/m³
        (95.0, _cm(50, 40, 30), 2),  # live T2: spare parts, ~792 kg/m³
        (500.0, CargoDimensions(length=34, width=24, height=6), 20),  # the reference thread
        (500.0, CargoDimensions(length=34, width=24, height=6), 1),  # one piece: ~6,234
        (780.0, _cm(50, 40, 50), 1),  # a solid steel block, 7,800 kg/m³
        (15.0, _cm(100, 100, 100), 1),  # packing foam, 15 kg/m³
        (1_000.0, _cm(120, 100, 150), 1),  # an ordinary pallet, ~556 kg/m³
    ],
)
def test_ordinary_and_dense_but_real_cargo_raises_nothing(
    weight: float, dims: CargoDimensions, pcs: int
) -> None:
    assert plausibility_warnings(_record(weight, dims, pcs)) == ()


def test_lead_is_unusual_not_impossible() -> None:
    [warning] = plausibility_warnings(_record(1_100.0, _cm(50, 40, 50), 1))  # 11,000 kg/m³

    assert warning.rule_id is ValidationRuleId.CARGO_DENSITY_HIGH
    assert "possible only for lead, tungsten or similar" in warning.message


# --- units: the same cargo is the same cargo, whatever unit it was written in ------------


def test_the_same_shipment_in_inches_or_centimetres_gives_the_same_answer() -> None:
    in_cm = _record(300.0, _cm(5.08, 5.08, 5.08), 3)
    in_inches = _record(300.0, CargoDimensions(length=2, width=2, height=2), 3)

    assert _rules(in_cm) == _rules(in_inches) == [ValidationRuleId.CARGO_DENSITY_IMPOSSIBLE]


def test_millimetres_read_as_centimetres_is_flagged_and_named() -> None:
    # A 600 x 400 x 400 mm carton of 50 kg, read as centimetres: 1,000x the volume.
    warnings = plausibility_warnings(_record(50.0, _cm(600, 400, 400), 1))

    assert [w.rule_id for w in warnings] == [
        ValidationRuleId.PIECE_TOO_LARGE_FOR_FREIGHTER,
        ValidationRuleId.CARGO_DENSITY_LOW,
    ]
    assert "if each side were 10 times smaller (millimetres and centimetres" in warnings[1].message
    assert "the density would be 521 kg/m³" in warnings[1].message
    assert "a unit or typing error is more likely" in warnings[0].message
    assert "Outsize charter aircraft can take such pieces" in warnings[0].message


def test_inches_read_as_centimetres_is_suggested_when_that_is_the_fix() -> None:
    # 400 kg in one 20 x 20 x 20 cm box is 50,000 kg/m³; in inches it would be ~3,051.
    [warning] = plausibility_warnings(_record(400.0, _cm(20, 20, 20), 1))

    assert warning.rule_id is ValidationRuleId.CARGO_DENSITY_IMPOSSIBLE
    assert "if each side were 2.54 times larger (inches and centimetres" in warning.message


def test_a_per_piece_weight_taken_as_the_total_is_suggested() -> None:
    # 20 kg "each" for 10 big cartons, recorded as 20 kg in total: 4.17 kg/m³.
    [warning] = plausibility_warnings(_record(20.0, _cm(100, 80, 60), 10))

    assert warning.rule_id is ValidationRuleId.CARGO_DENSITY_LOW
    assert "if the weight were for one piece rather than the whole shipment" in warning.message
    assert "the density would be 41.7 kg/m³" in warning.message


def test_the_per_piece_hint_needs_more_than_one_piece() -> None:
    [warning] = plausibility_warnings(_record(2.0, _cm(100, 100, 100), 1))

    assert "one piece rather than the whole shipment" not in warning.message
    assert "if each side were 2.54 times smaller" in warning.message


def test_no_hint_when_no_common_slip_explains_it() -> None:
    # 10 tonnes in a 1 cm cube: no single slip brings it anywhere near ordinary.
    [warning] = plausibility_warnings(_record(10_000.0, _cm(1, 1, 1), 1))

    assert warning.rule_id is ValidationRuleId.CARGO_DENSITY_IMPOSSIBLE
    assert "Possible explanation" not in warning.message


# --- missing or invalid values: nothing to compare, nothing said -----------------------


@pytest.mark.parametrize(
    ("weight", "dims", "pcs"),
    [
        (None, _cm(5, 5, 5), 3),
        (300.0, None, 3),
        (300.0, _cm(5, 5, 5), None),
        (0.0, _cm(5, 5, 5), 3),
        (-300.0, _cm(5, 5, 5), 3),
        (300.0, _cm(5, 5, 5), 0),
        (300.0, _cm(5, 5, 5), -3),
    ],
)
def test_missing_or_invalid_figures_produce_no_density_warning(
    weight: float | None, dims: CargoDimensions | None, pcs: int | None
) -> None:
    assert plausibility_warnings(_record(weight, dims, pcs)) == ()


def test_missing_weight_is_still_asked_for_and_not_warned_about() -> None:
    result = validate_shipment(_record(None, _cm(5, 5, 5), 3))

    assert not result.is_valid
    assert [i.rule_id for i in result.issues] == [ValidationRuleId.WEIGHT_REQUIRED]


def test_an_oversized_piece_is_flagged_even_without_a_weight() -> None:
    assert _rules(_record(None, _cm(600, 400, 400), 1)) == [
        ValidationRuleId.PIECE_TOO_LARGE_FOR_FREIGHTER
    ]


# --- boundaries: the documented limits themselves -------------------------------------


@pytest.mark.parametrize(
    ("density", "expected"),
    [
        (DEFAULT_LIMITS.low_density_kg_per_cbm * 0.99, [ValidationRuleId.CARGO_DENSITY_LOW]),
        (DEFAULT_LIMITS.low_density_kg_per_cbm * 1.0001, []),
        (DEFAULT_LIMITS.high_density_kg_per_cbm * 0.9999, []),
        (DEFAULT_LIMITS.high_density_kg_per_cbm * 1.01, [ValidationRuleId.CARGO_DENSITY_HIGH]),
        (
            DEFAULT_LIMITS.impossible_density_kg_per_cbm * 0.9999,
            [ValidationRuleId.CARGO_DENSITY_HIGH],
        ),
        (
            DEFAULT_LIMITS.impossible_density_kg_per_cbm * 1.01,
            [ValidationRuleId.CARGO_DENSITY_IMPOSSIBLE],
        ),
    ],
)
def test_each_density_limit_is_where_it_is_documented(
    density: float, expected: list[ValidationRuleId]
) -> None:
    dims = _cm(50, 40, 30)

    assert _rules(_record(_weight_for(density, dims, 2), dims, 2)) == expected


def test_the_documented_limits_are_the_physical_facts() -> None:
    assert DEFAULT_LIMITS.impossible_density_kg_per_cbm == 22_600.0  # osmium
    assert DEFAULT_LIMITS.high_density_kg_per_cbm == 8_000.0  # just above solid steel
    assert DEFAULT_LIMITS.low_density_kg_per_cbm == 10.0  # below packing foam
    assert (DEFAULT_LIMITS.door_width_cm, DEFAULT_LIMITS.door_height_cm) == (373.0, 315.0)  # 777F


@pytest.mark.parametrize(
    ("dims", "fits"),
    [
        (_cm(315, 373, 2_000), True),  # exactly the door, very long: goes in lengthways
        (_cm(373, 315, 100), True),  # turned the other way
        (_cm(1_200, 300, 250), True),  # a long pipe or rotor blade
        (_cm(350, 350, 100), True),  # too big for a 747-8F door, fits the 777F's
        (_cm(316, 374, 100), True),  # over the door both ways, but fits turned on its side
        (_cm(316, 374, 374), False),  # its two smallest sides a centimetre over the door
        (_cm(380, 380, 100), False),  # flat, but too wide whichever way up
        (_cm(320, 320, 320), False),  # a cube too big whichever face is down
    ],
)
def test_a_piece_must_pass_the_777f_door_in_some_orientation(
    dims: CargoDimensions, fits: bool
) -> None:
    rules = _rules(_record(None, dims, 1))

    assert (ValidationRuleId.PIECE_TOO_LARGE_FOR_FREIGHTER not in rules) is fits


def test_limits_can_be_overridden_without_editing_the_rules() -> None:
    record = _record(1_100.0, _cm(50, 40, 50), 1)  # 11,000 kg/m³
    lenient = PlausibilityLimits(high_density_kg_per_cbm=12_000.0)

    assert _rules(record) == [ValidationRuleId.CARGO_DENSITY_HIGH]
    assert plausibility_warnings(record, limits=lenient) == ()
    assert validate_shipment(record, plausibility=lenient).warnings == ()


# --- the workflow is unchanged: no question, no block, but the approver is told ----------


def test_a_warning_is_never_turned_into_a_question_for_the_client() -> None:
    validation = validate_shipment(_record(300.0, _cm(5, 5, 5), 3))

    assert validation.warnings
    assert identify_unresolved(validation).needs_clarification is False


def test_the_approver_review_email_puts_the_warning_first() -> None:
    body = compose_review_body(packet_for(_record(300.0, _cm(5, 5, 5), 3)), is_simulated=True)

    assert "CHECK BEFORE APPROVING" in body
    assert body.index("CHECK BEFORE APPROVING") < body.index("SHIPMENT")
    assert "800,000 kg/m³" in body


def test_a_plausible_shipment_has_no_check_block() -> None:
    assert "CHECK BEFORE APPROVING" not in compose_review_body(packet_for(), is_simulated=True)


def test_the_client_quotation_never_carries_the_warning() -> None:
    packet = packet_for(_record(300.0, _cm(5, 5, 5), 3))
    quotation = build_quotation(packet, Approved(by=APPROVER, at=CLOCK.now()), is_simulated=True)

    body = quotation_message(quotation, to_address="client@example.test", in_reply_to=None)

    assert "kg/m³" not in body.body_text
    assert "CHECK BEFORE APPROVING" not in body.body_text


def test_the_dashboard_lists_the_warnings_for_the_operator() -> None:
    request = SimpleNamespace(validation=validate_shipment(_record(300.0, _cm(5, 5, 5), 3)))

    [text] = live_serialize.cargo_warnings(request)  # type: ignore[arg-type]

    assert text.startswith("Check weight against size: 300 kg in 3 pieces")


# --- end to end through a real dashboard session ---------------------------------------

#: The live-view suite's offline settings and collecting sink, reused as-is.
settings = web.settings
sink = web.sink


def test_a_live_session_shows_the_warning_and_still_lets_the_quote_go_out(
    settings: Settings, sink: CollectingEmailSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real enquiry → clarification → reply → rates → approval flow, with
    the T3 figures as extraction would record them (2 x 2 x 2 in, 300 kg, 3
    pieces). The warning reaches the dashboard and the approver; it asks the
    client nothing, changes no figure, and does not stop the approval."""
    from tests.unit.test_gmail_thread import (
        ENQUIRY,
        ENQUIRY_EXTRACTION,
        REPLY,
        REPLY_EXTRACTION,
        ScriptedExtractor,
    )
    from tests.unit.test_rate_strategy_options import CHEAP, FAST, _FixedRates, _review

    from translog_quote import bootstrap
    from translog_quote.domain.extraction import ExtractedValue
    from translog_quote.interface.web.live_session import LiveSession

    monkeypatch.setattr(bootstrap, "build_demo_rate_provider", lambda: _FixedRates((FAST, CHEAP)))
    t3_side = to_inches(5, "cm")
    enquiry = ENQUIRY_EXTRACTION.model_copy(
        update={
            "weight_kg": ExtractedValue[float].stated(300.0),
            "dimensions_in": ExtractedValue[CargoDimensions].stated(
                CargoDimensions(length=t3_side, width=t3_side, height=t3_side)
            ),
        }
    )
    reply = REPLY_EXTRACTION.model_copy(update={"pcs": ExtractedValue[int].stated(3)})
    session = LiveSession(
        settings,
        source=web.GrowingSource((ENQUIRY,), (ENQUIRY, REPLY)),  # type: ignore[arg-type]
        sink=sink,
        extractor=ScriptedExtractor(enquiry, reply),  # type: ignore[arg-type]
    )
    session.poll()
    session.approve_clarification(by=APPROVER)
    session.poll()
    request = web.only_request(session)

    assert request.state is RequestState.RATE_SELECTED  # not held, not re-asked
    assert (request.record.weight_kg, request.record.pcs) == (300.0, 3)  # untouched
    assert request.record.dimensions_in == CargoDimensions(length=2.0, width=2.0, height=2.0)
    snap = live_serialize.snapshot(session, selected=request.request_id)
    [summary] = snap["requests"]  # type: ignore[misc]
    detail = snap["selected"]
    assert summary["cargo_warnings"] == detail["cargo_warnings"]  # type: ignore[index]
    assert "762,797 kg/m³" in summary["cargo_warnings"][0]  # type: ignore[index]
    assert detail["validation"]["is_valid"] is True  # type: ignore[index]

    session.decide(request.request_id, choice="approve", by=APPROVER)

    assert request.quotation_sent is True  # the warning did not block the approval
    assert "CHECK BEFORE APPROVING" in _review(sink)
    for client_email in web.to_client(sink):  # the clarification and the quotation
        assert "kg/m³" not in client_email.body_text  # type: ignore[attr-defined]
        assert "CHECK" not in client_email.body_text  # type: ignore[attr-defined]

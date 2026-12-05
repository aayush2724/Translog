"""Shipment record merging (BR-8) — fill, confirm, and conflict.

Covers Part 5 items U, V, W, X, Y, and the two named scenarios from the brief:
the R-1002-shaped clarification flow, and the weight conflict.
"""

from __future__ import annotations

from datetime import date

from translog_quote.domain.shipment import (
    CargoDimensions,
    DeliveryType,
    ExtractedFields,
    FieldName,
    RequestSource,
    ShipmentRecord,
    build_initial_record,
    merge_shipment,
)


def _blank_record(request_id: str = "R-TEST") -> ShipmentRecord:
    return ShipmentRecord(request_id=request_id, source=RequestSource.EMAIL)


# --- U. Merge missing values from a client reply -----------------------------


def test_u_fills_a_missing_field_from_a_reply() -> None:
    existing = _blank_record()
    reply = ExtractedFields(origin="Ahmedabad")

    result = merge_shipment(existing, reply)

    assert result.record.origin == "Ahmedabad"
    assert result.changed == (FieldName.ORIGIN,)
    assert result.unchanged == ()
    assert result.conflicts == ()


def test_u_fills_only_the_fields_the_reply_actually_states() -> None:
    existing = _blank_record().model_copy(update={"origin": "Ahmedabad"})
    reply = ExtractedFields(destination="Bahrain")

    result = merge_shipment(existing, reply)

    assert result.record.origin == "Ahmedabad"  # untouched, and not reported
    assert result.record.destination == "Bahrain"
    assert result.changed == (FieldName.DESTINATION,)


# --- V. Merge identical values -------------------------------------------


def test_v_confirming_an_identical_value_is_reported_as_unchanged() -> None:
    existing = _blank_record().model_copy(update={"weight_kg": 500.0})
    reply = ExtractedFields(weight_kg=500.0)

    result = merge_shipment(existing, reply)

    assert result.record.weight_kg == 500.0
    assert result.unchanged == (FieldName.WEIGHT_KG,)
    assert result.changed == ()
    assert result.conflicts == ()


def test_v_identical_dimensions_are_unchanged_not_a_conflict() -> None:
    dims = CargoDimensions(length=34, width=24, height=6)
    existing = _blank_record().model_copy(update={"dimensions_in": dims})
    reply = ExtractedFields(dimensions_in=CargoDimensions(length=34, width=24, height=6))

    result = merge_shipment(existing, reply)

    assert result.unchanged == (FieldName.DIMENSIONS_IN,)
    assert result.conflicts == ()


# --- W. Detect conflicting values -----------------------------------------


def test_w_conflicting_weight_is_reported_not_resolved() -> None:
    """The named conflict scenario: 500 kg, then a reply claiming 700 kg."""
    existing = _blank_record().model_copy(update={"weight_kg": 500.0})
    reply = ExtractedFields(weight_kg=700.0)

    result = merge_shipment(existing, reply)

    # The original shipment is not silently overwritten...
    assert result.record.weight_kg == 500.0
    # ...but the conflict is surfaced, naming the field and carrying both values,
    # so a later, explicit handling layer has what it needs.
    assert len(result.conflicts) == 1
    conflict = result.conflicts[0]
    assert conflict.field is FieldName.WEIGHT_KG
    assert conflict.existing_value == 500.0
    assert conflict.new_value == 700.0
    # Neither "silently choose 500" nor "silently choose 700": the field is
    # reported as a conflict, not as a change or a confirmation.
    assert result.changed == ()
    assert result.unchanged == ()


def test_w_conflict_does_not_prevent_other_fields_from_filling() -> None:
    existing = _blank_record().model_copy(update={"weight_kg": 500.0})
    reply = ExtractedFields(weight_kg=700.0, commodity="Polyisobutylene Additive")

    result = merge_shipment(existing, reply)

    assert result.record.commodity == "Polyisobutylene Additive"
    assert result.changed == (FieldName.COMMODITY,)
    assert len(result.conflicts) == 1


def test_w_multiple_conflicts_are_all_reported() -> None:
    existing = _blank_record().model_copy(update={"weight_kg": 500.0, "cargo_type": "Non Haz"})
    reply = ExtractedFields(weight_kg=700.0, cargo_type="Haz")

    result = merge_shipment(existing, reply)

    fields_in_conflict = {c.field for c in result.conflicts}
    assert fields_in_conflict == {FieldName.WEIGHT_KG, FieldName.CARGO_TYPE}


# --- the shipment date fills and conflicts like any other field ---------------


def test_a_missing_ship_date_is_filled_from_a_reply() -> None:
    existing = _blank_record()
    reply = ExtractedFields(ship_date=date(2026, 9, 15))

    result = merge_shipment(existing, reply)

    assert result.record.ship_date == date(2026, 9, 15)
    assert result.changed == (FieldName.SHIP_DATE,)
    assert result.conflicts == ()


def test_a_disagreeing_ship_date_is_reported_as_a_conflict_not_resolved() -> None:
    """A client who first says the 15th and then the 20th has not corrected the
    date — neither value wins, and both are surfaced for explicit handling."""
    existing = _blank_record().model_copy(update={"ship_date": date(2026, 9, 15)})
    reply = ExtractedFields(ship_date=date(2026, 9, 20))

    result = merge_shipment(existing, reply)

    assert result.record.ship_date == date(2026, 9, 15)  # not silently overwritten
    assert len(result.conflicts) == 1
    conflict = result.conflicts[0]
    assert conflict.field is FieldName.SHIP_DATE
    assert conflict.existing_value == date(2026, 9, 15)
    assert conflict.new_value == date(2026, 9, 20)
    assert result.changed == ()
    assert result.unchanged == ()


# --- X. Do not create a new shipment during a merge -----------------------


def test_x_merge_returns_a_record_not_a_new_shipment_identity() -> None:
    existing = _blank_record(request_id="R-1002").model_copy(update={"origin": "Ahmedabad"})
    reply = ExtractedFields(destination="Bahrain")

    result = merge_shipment(existing, reply)

    assert result.record.request_id == existing.request_id
    assert result.record.source == existing.source


def test_x_a_reply_with_no_new_information_leaves_the_record_equal() -> None:
    existing = _blank_record().model_copy(update={"origin": "Ahmedabad"})
    reply = ExtractedFields()

    result = merge_shipment(existing, reply)

    assert result.record == existing
    assert result.changed == ()
    assert result.unchanged == ()
    assert result.conflicts == ()


# --- Y. Preserve request/thread correlation -------------------------------


def test_y_request_id_survives_repeated_merges() -> None:
    record = build_initial_record(
        "R-2002", RequestSource.EMAIL, ExtractedFields(origin="Ahmedabad")
    )
    record = merge_shipment(record, ExtractedFields(destination="Bahrain")).record
    record = merge_shipment(record, ExtractedFields(commodity="Chemicals")).record

    assert record.request_id == "R-2002"
    assert record.source == RequestSource.EMAIL


# --- build_initial_record --------------------------------------------------


def test_initial_record_is_a_merge_into_a_blank_record() -> None:
    fields = ExtractedFields(origin="Ahmedabad", destination="Bahrain", weight_kg=500.0)
    record = build_initial_record("R-1001", RequestSource.EMAIL, fields)

    assert record.request_id == "R-1001"
    assert record.origin == "Ahmedabad"
    assert record.destination == "Bahrain"
    assert record.weight_kg == 500.0
    assert record.commodity is None


def test_initial_record_normalizes_incoming_text() -> None:
    fields = ExtractedFields(origin="  Ahmedabad  ")
    record = build_initial_record("R-1003", RequestSource.EMAIL, fields)

    assert record.origin == "Ahmedabad"


# --- The named clarification-flow scenario --------------------------------


def test_the_r1002_clarification_reply_fills_exactly_the_stated_fields() -> None:
    """The brief's own worked example, reproduced field for field.

    Initial: origin, destination, weight, dimensions known; commodity, pcs,
    is_chemical, delivery_type null. Reply states exactly those four. After the
    merge, all four must be populated and nothing else disturbed.
    """
    initial = build_initial_record(
        "R-1002",
        RequestSource.EMAIL,
        ExtractedFields(
            origin="Ahmedabad",
            destination="Bahrain",
            weight_kg=500.0,
            dimensions_in=CargoDimensions(length=34, width=24, height=6),
        ),
    )
    assert initial.commodity is None
    assert initial.pcs is None
    assert initial.is_chemical is None
    assert initial.delivery_type is None

    reply = ExtractedFields(
        commodity="Polyisobutylene Additive",
        pcs=20,
        is_chemical=True,
        delivery_type=DeliveryType.DOOR,
    )
    result = merge_shipment(initial, reply)
    merged = result.record

    assert merged.commodity == "Polyisobutylene Additive"
    assert merged.pcs == 20
    assert merged.is_chemical is True
    assert merged.delivery_type is DeliveryType.DOOR
    assert set(result.changed) == {
        FieldName.COMMODITY,
        FieldName.PCS,
        FieldName.IS_CHEMICAL,
        FieldName.DELIVERY_TYPE,
    }
    assert result.conflicts == ()
    # Fields the reply never mentioned are carried over untouched.
    assert merged.origin == "Ahmedabad"
    assert merged.weight_kg == 500.0


# --- a description restated in other words is the same answer --------------------


def _with(**fields: object) -> ShipmentRecord:
    return _blank_record().model_copy(update=fields)


def test_a_restated_commodity_is_not_a_conflict_and_keeps_the_fuller_wording() -> None:
    """Live 2026-10-20 (P5): the reply's "lithium ion batteries packed with
    equipment" was raised as a conflict with the enquiry's "lithium ion
    batteries (UN3481, packed with equipment)", and the client was asked to
    pick between two wordings of the same thing."""
    existing = _with(commodity="lithium ion batteries (UN3481, packed with equipment)")

    result = merge_shipment(
        existing, ExtractedFields(commodity="lithium ion batteries packed with equipment")
    )

    assert result.conflicts == ()
    assert result.record.commodity == "lithium ion batteries (UN3481, packed with equipment)"
    assert FieldName.COMMODITY in result.unchanged


def test_a_plural_restatement_is_not_a_conflict() -> None:
    """Live 2026-10-24 (F3): a cargo-type reply of "pharmaceuticals" was also
    read as the commodity and raised as a conflict with the enquiry's
    "Vaccines (pharmaceutical, temperature controlled)"; the client was then
    asked to choose between two wordings of the same cargo."""
    existing = _with(commodity="Vaccines (pharmaceutical, temperature controlled)")

    result = merge_shipment(existing, ExtractedFields(commodity="pharmaceuticals"))

    assert result.conflicts == ()
    assert result.record.commodity == "Vaccines (pharmaceutical, temperature controlled)"
    assert FieldName.COMMODITY in result.unchanged


def test_a_reply_adding_detail_to_the_commodity_keeps_the_detail() -> None:
    result = merge_shipment(
        _with(commodity="batteries"), ExtractedFields(commodity="Lithium-ion batteries, UN3481")
    )

    assert result.conflicts == ()
    assert result.record.commodity == "Lithium-ion batteries, UN3481"
    assert FieldName.COMMODITY in result.changed


def test_a_negated_description_is_still_a_conflict() -> None:
    for before, after in (
        ("hazardous chemicals", "non hazardous chemicals"),
        ("hazardous", "non-hazardous"),
        ("chemical", "not chemical"),
    ):
        result = merge_shipment(_with(cargo_type=before), ExtractedFields(cargo_type=after))
        assert [c.field for c in result.conflicts] == [FieldName.CARGO_TYPE], (before, after)
        assert result.record.cargo_type == before


def test_a_genuinely_different_commodity_is_still_a_conflict() -> None:
    result = merge_shipment(_with(commodity="garments"), ExtractedFields(commodity="shoes"))

    assert [c.field for c in result.conflicts] == [FieldName.COMMODITY]
    assert result.record.commodity == "garments"


def test_places_are_not_folded_like_descriptions() -> None:
    result = merge_shipment(_with(origin="Mumbai"), ExtractedFields(origin="Navi Mumbai"))

    assert [c.field for c in result.conflicts] == [FieldName.ORIGIN]


def test_explicit_airport_code_preserves_original_destination() -> None:
    existing = ShipmentRecord(
        request_id="R",
        source=RequestSource.EMAIL,
        destination="London Heathrow (LHR) airport (UNITED KINGDOM)",
    )
    result = merge_shipment(existing, ExtractedFields(destination="LHR"))
    assert result.record.destination == existing.destination
    assert not result.conflicts


def test_different_airport_code_remains_a_conflict() -> None:
    existing = ShipmentRecord(
        request_id="R", source=RequestSource.EMAIL, destination="London Heathrow (LHR)"
    )
    result = merge_shipment(existing, ExtractedFields(destination="LGW"))
    assert result.record.destination == existing.destination
    assert len(result.conflicts) == 1

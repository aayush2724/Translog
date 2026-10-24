"""Dimensions written with a leading piece count are read past the count.

Reproduced from a live test (2026-10-24, T8): "Dimensions: 3 x 50x40x40 cm" with
3 pieces came back from the model as length 3, width 50, height 40 and was
stored as 1.2 x 19.7 x 15.8 in — wrong dimensions that reached the record with
nothing flagged. The leading number is now checked against the stated piece
count: equal, the last three are the sides; different or unknown, the client is
asked.
"""

from __future__ import annotations

import json

import pytest
from tests.unit.test_openrouter_adapter import adapter_for, envelope

from translog_quote.domain.extraction import ExtractionResult, FieldStatus
from translog_quote.domain.shipment import CargoDimensions
from translog_quote.domain.shipment.units import PIECE_PREFIX_MARKER, piece_prefixed_dims

FIFTY_FORTY_FORTY = CargoDimensions(length=19.7, width=15.8, height=15.8)


def _extract(payload: dict[str, object]) -> ExtractionResult:
    adapter, _ = adapter_for(envelope(json.dumps(payload)))
    return adapter.extract_shipment("body")


def _dims(length: float, width: float, height: float, evidence: str) -> dict[str, object]:
    return {
        "status": "stated",
        "value": {"length": length, "width": width, "height": height},
        "unit": "cm",
        "evidence": evidence,
    }


def _pcs(value: int) -> dict[str, object]:
    return {"status": "stated", "value": value}


# --- the parser ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Dimensions: 3 x 50x40x40 cm", (3, 50, 40, 40)),
        ("2 × 50 × 40 × 40 cm", (2, 50, 40, 40)),
        ("5*40*30*30 cm", (5, 40, 30, 30)),
        ("4 x 45.5x35x35 cm", (4, 45.5, 35, 35)),
    ],
)
def test_a_count_and_three_sides_are_recognised(
    text: str, expected: tuple[float, float, float, float]
) -> None:
    assert piece_prefixed_dims(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "50 x 40 x 40 cm",  # three numbers: an ordinary L x W x H
        "1 x 2 x 3 x 4 x 5",  # a longer chain is not this shape
        "2.5 x 50 x 40 x 40 cm",  # not a whole piece count
        "",
        None,
    ],
)
def test_other_shapes_are_left_alone(text: str | None) -> None:
    assert piece_prefixed_dims(text) is None


# --- the adapter --------------------------------------------------------------


def test_the_live_misread_is_corrected_when_the_count_matches_the_pieces() -> None:
    result = _extract(
        {
            "dimensions_in": _dims(3, 50, 40, "Dimensions: 3 x 50x40x40 cm"),
            "pcs": _pcs(3),
        }
    )

    assert result.dimensions_in.is_stated
    assert result.dimensions_in.value == FIFTY_FORTY_FORTY


def test_a_correct_reading_of_the_same_text_is_unchanged() -> None:
    result = _extract(
        {
            "dimensions_in": _dims(50, 40, 40, "Dimensions: 2 x 50x40x40 cm"),
            "pcs": _pcs(2),
        }
    )

    assert result.dimensions_in.value == FIFTY_FORTY_FORTY


def test_a_count_that_differs_from_the_pieces_is_asked_never_guessed() -> None:
    result = _extract(
        {
            "dimensions_in": _dims(2, 50, 40, "2 x 50x40x40 cm"),
            "pcs": _pcs(3),
        }
    )

    assert result.dimensions_in.status is FieldStatus.AMBIGUOUS
    assert PIECE_PREFIX_MARKER in (result.dimensions_in.note or "")
    assert "2 x 50 x 40 x 40" in (result.dimensions_in.note or "")


def test_without_a_stated_piece_count_the_dimensions_are_asked() -> None:
    result = _extract({"dimensions_in": _dims(3, 50, 40, "3 x 50x40x40 cm")})

    assert result.dimensions_in.status is FieldStatus.AMBIGUOUS


def test_plain_dimensions_are_unaffected() -> None:
    result = _extract({"dimensions_in": _dims(50, 40, 40, "50 x 40 x 40 cm"), "pcs": _pcs(7)})

    assert result.dimensions_in.value == FIFTY_FORTY_FORTY

"""Deterministic year resolution for an extracted shipment date.

Production case: a client replied "26th september" (no year anywhere) on
2026-09-23, the model returned 2024-09-26, and the past date reached WebCargo.
`resolve_ship_date` keeps the month and day and moves a past date to its nearest
occurrence on or after today — unless the client wrote the year themselves (the
evidence names it), in which case the date is not moved: it is marked INVALID
and the client is asked for a current date (live case, 2026-10-19: "3 October
2026" had been rolled to 2027 and answered "unable to quote").
"""

from __future__ import annotations

from datetime import date

import pytest

from translog_quote.domain.extraction import (
    ExtractedValue,
    ExtractionResult,
    resolve_ship_date,
    roll_forward_to_today,
)
from translog_quote.domain.extraction.ship_date import (
    date_from_past_note,
    is_past_date_note,
    past_date_note,
    year_is_written,
)

TODAY = date(2026, 9, 23)


# --- roll_forward_to_today ------------------------------------------------------


@pytest.mark.parametrize(
    ("stated", "today", "expected"),
    [
        # The production case: model-invented year, same month/day this year.
        (date(2024, 9, 26), TODAY, date(2026, 9, 26)),
        # Month/day already passed this year -> next year.
        (date(2024, 3, 1), TODAY, date(2027, 3, 1)),
        (date(2026, 9, 22), TODAY, date(2027, 9, 22)),
        # Same month/day as today -> today (>= today, not strictly after).
        (date(2025, 9, 23), TODAY, TODAY),
        # Year-end boundary.
        (date(2025, 12, 31), TODAY, date(2026, 12, 31)),
        (date(2025, 1, 1), date(2026, 12, 31), date(2027, 1, 1)),
    ],
)
def test_a_past_date_moves_to_the_nearest_same_month_and_day(
    stated: date, today: date, expected: date
) -> None:
    assert roll_forward_to_today(stated, today) == expected


@pytest.mark.parametrize("stated", [TODAY, date(2026, 9, 24), date(2027, 1, 5)])
def test_today_or_a_future_date_is_unchanged(stated: date) -> None:
    assert roll_forward_to_today(stated, TODAY) == stated


@pytest.mark.parametrize(
    ("today", "expected"),
    [
        (TODAY, date(2028, 2, 29)),  # 2027 has no 29 Feb
        (date(2028, 2, 29), date(2028, 2, 29)),  # it is 29 Feb today
        (date(2028, 3, 1), date(2032, 2, 29)),  # just missed -> next leap year
        (date(2099, 3, 1), date(2104, 2, 29)),  # 2100 is not a leap year
    ],
)
def test_29_february_moves_to_the_next_leap_year_never_to_another_day(
    today: date, expected: date
) -> None:
    assert roll_forward_to_today(date(2024, 2, 29), today) == expected


# --- resolve_ship_date ------------------------------------------------------------


def _with_ship_date(value: ExtractedValue[date]) -> ExtractionResult:
    return ExtractionResult(origin=ExtractedValue[str].stated("Chennai"), ship_date=value)


def test_a_past_stated_date_is_rolled_forward_keeping_status_and_evidence() -> None:
    extraction = _with_ship_date(
        ExtractedValue[date].stated(date(2024, 9, 26), evidence="26th september")
    )

    resolved = resolve_ship_date(extraction, today=TODAY)

    assert resolved.ship_date.is_stated
    assert resolved.ship_date.value == date(2026, 9, 26)
    assert resolved.ship_date.evidence == "26th september"
    assert resolved.origin == extraction.origin  # nothing else touched
    assert extraction.ship_date.value == date(2024, 9, 26)  # input not mutated


def test_a_current_stated_date_returns_the_same_object() -> None:
    extraction = _with_ship_date(ExtractedValue[date].stated(date(2026, 9, 26)))

    assert resolve_ship_date(extraction, today=TODAY) is extraction


@pytest.mark.parametrize(
    "value",
    [
        ExtractedValue[date].not_stated(),
        ExtractedValue[date].ambiguous(note="at the earliest", evidence="at the earliest"),
        ExtractedValue[date].denied(evidence="no fixed date"),
    ],
    ids=["not_stated", "ambiguous", "denied"],
)
def test_a_field_without_a_stated_date_is_left_alone(value: ExtractedValue[date]) -> None:
    extraction = _with_ship_date(value)

    assert resolve_ship_date(extraction, today=TODAY) is extraction


# --- an explicit past year is asked about, never rolled --------------------------------


@pytest.mark.parametrize(
    ("stated", "evidence"),
    [
        (date(2026, 9, 3), "Shipment date: 3 September 2026"),
        (date(2024, 9, 26), "26 September 2024"),
        (date(2026, 9, 3), "ship on 03/09/26"),
        (date(2026, 9, 3), "ETD 3.9.2026"),
    ],
)
def test_a_past_date_written_with_its_year_is_invalid_not_rolled(
    stated: date, evidence: str
) -> None:
    extraction = _with_ship_date(ExtractedValue[date].stated(stated, evidence=evidence))

    resolved = resolve_ship_date(extraction, today=TODAY)

    assert resolved.ship_date.status.value == "invalid"
    assert resolved.ship_date.value is None  # the record holds no date
    assert resolved.ship_date.evidence == evidence  # the client's words kept
    assert is_past_date_note(resolved.ship_date.note)
    assert date_from_past_note(resolved.ship_date.note or "") == stated
    assert resolved.origin == extraction.origin


@pytest.mark.parametrize(
    "evidence",
    [None, "", "26th september", "Sept 26", "26/09", "ship around end of september"],
)
def test_a_past_date_without_its_year_in_the_evidence_is_still_rolled(
    evidence: str | None,
) -> None:
    extraction = _with_ship_date(ExtractedValue[date].stated(date(2024, 9, 26), evidence=evidence))

    resolved = resolve_ship_date(extraction, today=TODAY)

    assert resolved.ship_date.is_stated
    assert resolved.ship_date.value == date(2026, 9, 26)


def test_a_different_year_in_the_text_does_not_count_as_written() -> None:
    """The model returned 2024; the text mentions 2025 for something else. The
    stated year (2024) is not in the text, so it is the model's guess: rolled."""
    extraction = _with_ship_date(
        ExtractedValue[date].stated(date(2024, 9, 26), evidence="26 Sept (as in our 2025 order)")
    )

    assert resolve_ship_date(extraction, today=TODAY).ship_date.value == date(2026, 9, 26)


def test_a_future_date_with_its_year_is_untouched() -> None:
    extraction = _with_ship_date(
        ExtractedValue[date].stated(date(2026, 10, 3), evidence="3 October 2026")
    )

    assert resolve_ship_date(extraction, today=TODAY) is extraction


@pytest.mark.parametrize(
    ("text", "stated", "written"),
    [
        ("3 October 2026", date(2026, 10, 3), True),
        ("03/10/26", date(2026, 10, 3), True),
        ("03-10-2026", date(2026, 10, 3), True),
        ("3 October", date(2026, 10, 3), False),
        ("12026 units", date(2026, 10, 3), False),  # not a year on its own
        (None, date(2026, 10, 3), False),
    ],
)
def test_year_is_written(text: str | None, stated: date, written: bool) -> None:
    assert year_is_written(text, stated) is written


def test_the_note_round_trips_the_date() -> None:
    note = past_date_note(date(2026, 10, 3))

    assert note == "2026-10-03 written with its year, and that date has already passed"
    assert is_past_date_note(note)
    assert date_from_past_note(note) == date(2026, 10, 3)
    assert not is_past_date_note(None)
    assert not is_past_date_note("at the earliest")


def test_the_client_is_asked_for_a_current_date_quoting_theirs() -> None:
    from translog_quote.domain.clarification.compose import identify_unresolved
    from translog_quote.domain.shipment import RequestSource, ShipmentRecord
    from translog_quote.domain.validation import validate_shipment

    resolved = resolve_ship_date(
        _with_ship_date(
            ExtractedValue[date].stated(date(2026, 10, 3), evidence="Shipment date: 3 October 2026")
        ),
        today=date(2026, 10, 19),
    )
    validation = validate_shipment(
        ShipmentRecord(request_id="R-1", source=RequestSource.EMAIL), today=date(2026, 10, 19)
    )

    analysis = identify_unresolved(validation, extraction=resolved)

    [field] = [u for u in analysis.unresolved if u.field.value == "ship_date"]
    assert field.reason.value == "invalid"
    assert field.question.startswith(
        "Shipment date — the date we have, 3 October 2026, is already in the past."
    )

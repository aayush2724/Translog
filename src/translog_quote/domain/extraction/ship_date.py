"""Resolve the year of an extracted shipment date against today.

A client writes "26th September" and means the next 26 September. The model has
to hand back a full calendar date, and with no year in the text it sometimes
picks one from its own sense of "now" — which is not ours — and returns a date
in the past. Production case: "26th september" extracted as 2024-09-26 on
2026-09-23, which then reached WebCargo as a past departure date.

This is the deterministic correction: a stated date that is already in the past
keeps its month and day and moves to the nearest occurrence on or after today.
Pure — ``today`` is passed in (from the injected clock), never read here.

A year the client wrote themselves is never moved. The extraction keeps the
client's own words as evidence, so "Shipment date: 3 October 2026" can be told
apart from a yearless "26th September": when the evidence names the stated
year (four digits, or a numeric date such as 03/10/26) and that date has passed,
the field is marked INVALID with a past-date note and the client is asked for a
current date. Live case, 2026-10-19: "3 October 2026" was rolled to 2027-10-03,
WebCargo had no rates that far out, and the client was told "unable to quote"
instead of being asked. With no evidence, or evidence without the year, the
date is rolled forward exactly as before. VR-13 (SHIP_DATE_IN_PAST) remains
the backstop for a past date that reaches validation any other way.
"""

from __future__ import annotations

import re
from datetime import date
from typing import TYPE_CHECKING

from translog_quote.domain.extraction.model import ExtractedValue

if TYPE_CHECKING:
    from translog_quote.domain.extraction.model import ExtractionResult


def roll_forward_to_today(stated: date, today: date) -> date:
    """Return ``stated`` if it is on or after ``today``; otherwise the nearest
    date on or after ``today`` with the same month and day.

    29 February only exists in leap years, so it moves to the next leap year's
    29 February. It is never shifted to 28 February or 1 March, because that
    would be a different day from the one the client named.
    """
    if stated >= today:
        return stated
    year = today.year
    while True:
        try:
            candidate = stated.replace(year=year)
        except ValueError:  # 29 February in a non-leap year
            year += 1
            continue
        if candidate >= today:
            return candidate
        year += 1


def resolve_ship_date(extraction: ExtractionResult, *, today: date) -> ExtractionResult:
    """Return ``extraction`` with a past STATED ``ship_date`` rolled forward —
    unless its evidence names that year, in which case it comes back INVALID
    with a `past_date_note` (the client asked for a date that has passed).

    Every other case comes back unchanged, and is the same object: a date on or
    after today, and any ``ship_date`` that is not STATED (NOT_STATED, AMBIGUOUS,
    DENIED, INVALID). Evidence is kept, so the audit trail still shows the text
    the date came from.
    """
    stated = extraction.ship_date
    if not stated.is_stated or stated.value is None:
        return extraction
    if stated.value < today and year_is_written(stated.evidence, stated.value):
        # The client wrote this year themselves ("3 October 2026"), so it was
        # not the model's guess, and moving it to next year would quote a date
        # nobody asked for. Mark it INVALID: the record then holds no date, the
        # client is asked for a current one (`past_ship_date_question`), and
        # their answer fills the field instead of conflicting with the old one.
        return extraction.model_copy(
            update={
                "ship_date": ExtractedValue[date].invalid(
                    note=past_date_note(stated.value), evidence=stated.evidence
                )
            }
        )
    resolved = roll_forward_to_today(stated.value, today)
    if resolved == stated.value:
        return extraction
    return extraction.model_copy(
        update={"ship_date": stated.model_copy(update={"value": resolved})}
    )


#: A numeric date whose first two parts are both 12 or less ("05/11/2026") reads
#: as 5 November day-first and 11 May month-first. Day-first is the Indian
#: default, but a client who writes month-first would be quoted for the wrong
#: day with no warning, so such a date is confirmed with the client instead.
DATE_ORDER_MARKER = "written with day and month that could be either way round"

_NUMERIC_DATE = re.compile(r"(?<!\d)(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4}|\d{2})(?!\d)")


def full_year(year: int) -> int:
    """A two-digit year ("26" in 05/11/26) is this century's."""
    return year + 2000 if year < 100 else year


#: A stated shipment date the client wrote WITH its year that has already
#: passed ("3 October 2026" on 2026-10-19). Not rolled forward — the client
#: named that year — so the field is INVALID with this note and the client is
#: asked for a current date. The note starts with the date in ISO form.
PAST_DATE_MARKER = "written with its year, and that date has already passed"


def year_is_written(text: str | None, stated: date) -> bool:
    """Whether ``text`` itself names ``stated``'s year: as four digits
    ("3 October 2026"), or as the year of a numeric date ("03/10/26")."""
    if not text:
        return False
    if re.search(rf"(?<!\d){stated.year}(?!\d)", text):
        return True
    return any(
        full_year(int(match.group(3))) == stated.year for match in _NUMERIC_DATE.finditer(text)
    )


def past_date_note(stated: date) -> str:
    """The INVALID note for an explicit past date, e.g.
    "2026-10-03 written with its year, and that date has already passed"."""
    return f"{stated.isoformat()} {PAST_DATE_MARKER}"


def is_past_date_note(note: str | None) -> bool:
    return note is not None and note.endswith(PAST_DATE_MARKER)


def date_from_past_note(note: str) -> date:
    """The date a `past_date_note` was written for."""
    return date.fromisoformat(note.split(" ", 1)[0])


def ambiguous_day_month(text: str | None, stated: date) -> tuple[str, date, date] | None:
    """When ``text`` holds a numeric date that could be either order and one of
    its readings is ``stated``, return (as written, day-first, month-first)."""
    if not text:
        return None
    for match in _NUMERIC_DATE.finditer(text):
        first, second, year = (int(g) for g in match.groups())
        year = full_year(year)
        if first > 12 or second > 12 or first == second:
            continue
        try:
            day_first = date(year, second, first)
            month_first = date(year, first, second)
        except ValueError:
            continue
        if stated in (day_first, month_first):
            return match.group(0), day_first, month_first
    return None


#: "Monday, 29 October 2026" — but 29 October 2026 is a Thursday. One of the two
#: is a slip, and quoting for the wrong one is a missed flight, so the client is
#: asked which they meant.
WEEKDAY_MARKER = "written with a weekday that does not fall on that date"

_WEEKDAYS = (
    ("monday", "mon"),
    ("tuesday", "tue", "tues"),
    ("wednesday", "wed"),
    ("thursday", "thu", "thur", "thurs"),
    ("friday", "fri"),
    ("saturday", "sat"),
    ("sunday", "sun"),
)
_WEEKDAY_WORD = re.compile(
    r"\b(" + "|".join(name for names in _WEEKDAYS for name in names) + r")\b\.?", re.IGNORECASE
)


def weekday_mismatch(text: str | None, stated: date) -> str | None:
    """The weekday ``text`` names when it is not ``stated``'s weekday, or ``None``.

    Only checked when the text carries the year itself (four digits, or a
    numeric date): with no year written, the model chose one, and the date is
    rolled to the right year later — a mismatch then means nothing."""
    if not text:
        return None
    if str(stated.year) not in text and _NUMERIC_DATE.search(text) is None:
        return None
    named = [m.group(1).lower() for m in _WEEKDAY_WORD.finditer(text)]
    if not named:
        return None
    days = {idx for word in named for idx, names in enumerate(_WEEKDAYS) if word in names}
    if stated.weekday() in days:
        return None
    return _WEEKDAYS[min(days)][0].capitalize()


def either_way_date(text: str | None) -> str | None:
    """A numeric date in ``text`` that reads validly both ways round
    ("05/11/26"), as written; ``None`` when there is none. For a date the model
    itself already called ambiguous, so the client can be asked the precise
    two-reading question rather than a generic one."""
    if not text:
        return None
    for match in _NUMERIC_DATE.finditer(text):
        first, second, year = (int(g) for g in match.groups())
        if first > 12 or second > 12 or first == second:
            continue
        try:
            date(full_year(year), second, first)
            date(full_year(year), first, second)
        except ValueError:
            continue
        return match.group(0)
    return None

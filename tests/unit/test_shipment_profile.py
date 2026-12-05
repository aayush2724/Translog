"""The owner's bifurcation (Import/Export, Sea/Air, LCL/FCL) and the desk totals.

Direction is relative to India and decided from reviewed data only; a request
that cannot be placed positively is "not determined", never the nearest bucket.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from translog_quote.adapters.routing.canonical import CanonicalLocationResolver
from translog_quote.domain.shipment_profile import (
    direction_of,
    load_from_markers,
    profile_of,
)
from translog_quote.domain.workflow import RequestState
from translog_quote.errors import UnresolvedLocation
from translog_quote.interface.web.live_serialize import (
    add_to_desk_counts,
    empty_desk_counts,
    sea_markers_by_request,
)
from translog_quote.pipeline.audit import AuditEvent, AuditEventType

_RESOLVER = CanonicalLocationResolver()


def _code(place: str) -> str | None:
    try:
        return _RESOLVER.resolve(place).code
    except UnresolvedLocation:
        return None


def test_an_indian_origin_and_a_foreign_destination_is_an_export() -> None:
    assert direction_of("Mumbai (BOM)", "Frankfurt (FRA)", _code) == "export"
    assert direction_of("Delhi", "Dubai", _code) == "export"


def test_a_foreign_origin_and_an_indian_destination_is_an_import() -> None:
    assert direction_of("Singapore", "Chennai", _code) == "import"
    assert direction_of("Jebel Ali", "Nhava Sheva", _code) == "import"


def test_two_indian_ends_is_domestic() -> None:
    assert direction_of("Delhi", "Mumbai", _code) == "domestic"


def test_a_country_suffix_places_an_otherwise_unknown_city() -> None:
    assert direction_of("Coimbatore, India", "Leeds, UK", _code) == "export"


def test_an_unplaced_end_is_not_determined_rather_than_guessed() -> None:
    assert direction_of("Mumbai", "Zzyzx", _code) is None
    assert direction_of("Zzyzx", "Qwerty", _code) is None
    assert direction_of(None, "Dubai", _code) is None
    assert direction_of("Mumbai", "", _code) is None


def test_two_foreign_ends_are_not_an_import_or_an_export() -> None:
    assert direction_of("Singapore", "London", _code) is None


def test_load_is_lcl_or_fcl_and_blank_when_neither_or_both() -> None:
    assert load_from_markers(["LCL"]) == "lcl"
    assert load_from_markers(["FCL"]) == "fcl"
    assert load_from_markers(["TEU"]) == "fcl"
    assert load_from_markers(["container size"]) == "fcl"
    assert load_from_markers(["sea freight"]) is None
    assert load_from_markers(["LCL", "FCL"]) is None


def test_a_request_with_no_sea_term_is_air_and_has_no_load() -> None:
    profile = profile_of(origin="Delhi", destination="London", sea_markers=(), code_of=_code)
    assert (profile.direction, profile.mode, profile.load) == ("export", "air", None)


def test_a_sea_request_carries_its_load() -> None:
    profile = profile_of(
        origin="Nhava Sheva",
        destination="Jebel Ali",
        sea_markers=("FCL", "container size"),
        code_of=_code,
    )
    assert (profile.direction, profile.mode, profile.load) == ("export", "sea", "fcl")


def _event(request_id: str, reason: str, markers: list[str]) -> AuditEvent:
    return AuditEvent(
        request_id=request_id,
        event=AuditEventType.MANUAL_REVIEW_ESCALATED,
        at=datetime(2026, 11, 7, tzinfo=UTC),
        detail={"reason": reason, "markers": markers},
    )


def test_sea_markers_come_only_from_the_sea_escalation_event() -> None:
    found = sea_markers_by_request(
        [
            _event("R-1", "out_of_scope_sea_freight", ["LCL"]),
            _event("R-2", "domestic_lane", []),
        ]
    )
    assert found == {"R-1": ("LCL",)}


_SETTLED = frozenset(
    {
        RequestState.QUOTATION_SENT,
        RequestState.MAKER_REJECTED,
        RequestState.CLOSED_NO_RATES,
        RequestState.RESOLVED,
    }
)


def _request(
    request_id: str, state: RequestState, origin: str, destination: str, enquiry: bool = True
) -> Any:
    return SimpleNamespace(
        reconciliation=None,
        is_settled=state in _SETTLED,
        history=False,
        request_id=request_id,
        state=state,
        record=SimpleNamespace(origin=origin, destination=destination),
        looks_like_an_enquiry=enquiry,
    )


def test_desk_totals_add_up_and_cover_every_bifurcation() -> None:
    markers = {"R-4": ("LCL",), "R-5": ("sea freight",)}
    requests = [
        _request("R-1", RequestState.QUOTATION_SENT, "Delhi", "London"),
        _request("R-2", RequestState.PENDING_APPROVAL, "Singapore", "Mumbai"),
        _request("R-3", RequestState.MAKER_REJECTED, "Delhi", "Dubai"),
        _request("R-4", RequestState.MANUAL_REVIEW, "Nhava Sheva", "Jebel Ali"),
        _request("R-5", RequestState.NEEDS_INFO, "Mumbai", "Zzyzx"),
        _request("R-6", RequestState.RECEIVED, "Delhi", "London", enquiry=False),
    ]
    counts = empty_desk_counts()
    for request in requests:
        add_to_desk_counts(counts, request, markers)

    assert counts["received"] == 5, "a non-enquiry is not counted"
    assert (counts["pending"], counts["quoted"], counts["closed"]) == (3, 1, 1)
    assert counts["received"] == counts["pending"] + counts["quoted"] + counts["closed"]
    assert counts["direction"] == {"import": 1, "export": 3, "domestic": 0, "undetermined": 1}
    assert counts["mode"] == {"sea": 2, "air": 3}
    assert counts["load"] == {"lcl": 1, "fcl": 0, "undetermined": 1}, "load counts sea only"


def test_a_state_or_town_after_a_comma_is_not_a_foreign_country() -> None:
    assert direction_of("Delhi", "Mumbai, Maharashtra", _code) == "domestic"
    assert direction_of("Plot 4, MIDC, Pune", "Delhi", _code) is None
    assert direction_of("Delhi", "Sector 18, Noida", _code) is None


def test_a_passed_through_code_does_not_make_an_end_foreign() -> None:
    assert direction_of("Delhi", "Gurgaon (NCR)", _code) is None
    assert direction_of("Dehradun (DED)", "Delhi", _code) is None


def test_every_non_indian_place_in_the_reviewed_airport_table_is_a_listed_foreign_hub() -> None:
    from translog_quote.adapters.routing.canonical import CANONICAL_IATA
    from translog_quote.domain.scope import INDIAN_AIRPORTS
    from translog_quote.domain.shipment_profile import FOREIGN_PLACES

    unlisted = [
        place
        for place, code in CANONICAL_IATA.items()
        if code not in INDIAN_AIRPORTS and place not in FOREIGN_PLACES
    ]
    assert unlisted == []


def test_a_listed_foreign_airport_code_places_an_end_on_its_own() -> None:
    assert direction_of("Chennai", "FRA", _code) == "export"
    assert direction_of("JFK", "Mumbai (BOM)", _code) == "import"
    assert (
        direction_of("Delhi", "Gurgaon (NCR)", _code) is None
    )  # a code nobody reviewed says nothing

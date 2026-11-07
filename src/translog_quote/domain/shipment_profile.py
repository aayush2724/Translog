"""How a request is bifurcated on the desk: direction, mode and load.

The business owner reads the dashboard as Import/Export, Sea/Air and LCL/FCL.
Each of the three is decided here from reviewed data and fixed wording only:
nothing is guessed, and a request that cannot be placed positively is reported
as undetermined rather than put in the nearest bucket.

- **mode** and **load** come from the sea-freight terms recorded when the desk
  handed an enquiry to a person (``domain.scope``). The desk quotes air only, so
  a request with no sea term is air; a sea request is counted, not quoted.
- **direction** is relative to India, the desk's home market: an Indian origin
  and a foreign destination is an export, the reverse an import.

Pure: no I/O. The caller supplies the place-to-airport-code lookup.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from translog_quote.domain.scope import INDIAN_AIRPORTS

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

Direction = Literal["import", "export", "domestic"]
Mode = Literal["sea", "air"]
Load = Literal["lcl", "fcl"]

#: Sea markers (the labels ``sea_freight_markers`` records) that say how the
#: cargo is loaded. A full container is FCL whatever its size is written as.
_LCL_MARKERS = frozenset({"LCL"})
_FCL_MARKERS = frozenset({"FCL", "TEU", "container size"})

#: Indian seaports and inland depots a sea enquiry names. Reviewed data, never
#: inferred; adding one is one entry. Airports are not listed here: the
#: resolver's code is checked against ``INDIAN_AIRPORTS``.
INDIAN_PLACES: frozenset[str] = frozenset(
    {
        "nhava sheva", "jnpt", "jawaharlal nehru port", "mundra", "kandla",
        "deendayal port", "pipavav", "hazira", "mumbai port", "chennai port",
        "ennore", "kattupalli", "krishnapatnam", "visakhapatnam", "vizag",
        "kolkata port", "haldia", "paradip", "cochin port", "kochi port",
        "vallarpadam", "tuticorin", "v o chidambaranar port", "mangalore",
        "new mangalore", "mormugao", "tughlakabad", "icd tughlakabad",
        "icd patparganj", "icd dadri", "icd khodiyar", "icd nagpur",
    }
)  # fmt: skip

#: Common foreign cargo hubs and ports, so "Mumbai to Dubai" is placed without an
#: airport code or country. Reviewed data, never inferred: a place not listed
#: here (and not coded or country-qualified) stays undetermined.
FOREIGN_PLACES: frozenset[str] = frozenset(
    {
        "dubai", "jebel ali", "abu dhabi", "sharjah", "doha", "riyadh", "jeddah",
        "dammam", "muscat", "kuwait", "bahrain", "singapore", "hong kong",
        "shanghai", "shenzhen", "guangzhou", "beijing", "ningbo", "qingdao",
        "tianjin", "xiamen", "busan", "seoul", "tokyo", "yokohama", "osaka",
        "taipei", "bangkok", "laem chabang", "kuala lumpur", "port klang",
        "jakarta", "manila", "ho chi minh", "colombo", "dhaka", "chittagong",
        "karachi", "london", "felixstowe", "southampton", "manchester",
        "frankfurt", "hamburg", "rotterdam", "antwerp", "amsterdam", "paris",
        "le havre", "milan", "genoa", "barcelona", "madrid", "istanbul",
        "new york", "los angeles", "chicago", "houston", "miami", "atlanta",
        "toronto", "sydney", "melbourne", "johannesburg", "durban", "nairobi",
        "mombasa", "lagos", "cairo",
    }
)  # fmt: skip

#: Countries a cargo place is qualified with ("Leeds, UK"). A trailing segment is
#: a country only if it is listed here: "Mumbai, Maharashtra" or "Plot 4, MIDC,
#: Pune" end in a state or a town, which is not evidence of a foreign place.
FOREIGN_COUNTRIES: frozenset[str] = frozenset(
    {
        "uk", "u k", "united kingdom", "england", "scotland", "wales", "usa",
        "u s a", "us", "u s", "united states", "united states of america",
        "uae", "u a e", "united arab emirates", "saudi arabia", "ksa", "qatar",
        "oman", "kuwait", "bahrain", "germany", "france", "italy", "spain",
        "netherlands", "holland", "belgium", "switzerland", "turkey", "china",
        "prc", "hong kong", "japan", "south korea", "korea", "taiwan",
        "thailand", "vietnam", "malaysia", "indonesia", "philippines",
        "singapore", "sri lanka", "bangladesh", "pakistan", "nepal", "canada",
        "australia", "new zealand", "south africa", "kenya", "nigeria", "egypt",
    }
)  # fmt: skip

#: Indian states and union territories, so "Mumbai, Maharashtra" is placed.
INDIAN_STATES: frozenset[str] = frozenset(
    {
        "andhra pradesh", "arunachal pradesh", "assam", "bihar", "chhattisgarh",
        "goa", "gujarat", "haryana", "himachal pradesh", "jharkhand",
        "karnataka", "kerala", "madhya pradesh", "maharashtra", "manipur",
        "meghalaya", "mizoram", "nagaland", "odisha", "orissa", "punjab",
        "rajasthan", "sikkim", "tamil nadu", "telangana", "tripura",
        "uttar pradesh", "uttarakhand", "west bengal", "delhi", "new delhi",
        "chandigarh", "puducherry", "pondicherry", "jammu and kashmir",
        "ladakh",
    }
)  # fmt: skip

#: Foreign airports by IATA code, so "Chennai → FRA" is placed when the client
#: writes only the code. Reviewed data, never inferred: a code not listed here
#: (and not an Indian airport) says nothing about where the place is.
FOREIGN_AIRPORT_CODES: frozenset[str] = frozenset(
    {
        "DXB", "DWC", "AUH", "SHJ", "DOH", "RUH", "JED", "DMM", "MCT", "KWI", "BAH",
        "SIN", "HKG", "PVG", "PEK", "CAN", "SZX", "NRT", "HND", "KIX", "ICN", "TPE",
        "BKK", "KUL", "CGK", "MNL", "SGN", "HAN", "CMB", "DAC", "KHI", "LHE",
        "LHR", "LGW", "STN", "MAN", "FRA", "MUC", "CDG", "AMS", "BRU", "ZRH", "VIE",
        "MXP", "FCO", "MAD", "BCN", "IST", "CPH", "ARN", "OSL", "HEL", "DUB", "LIS",
        "JFK", "EWR", "ORD", "LAX", "SFO", "IAD", "ATL", "DFW", "IAH", "MIA", "BOS",
        "YYZ", "YVR", "SYD", "MEL", "AKL", "JNB", "CPT", "NBO", "LOS", "CAI", "ADD",
    }
)  # fmt: skip

_INDIA_NAMES = frozenset({"india", "in", "ind"})
_COUNTRY_SUFFIX = re.compile(r",\s*([^,]+)$")
_NOISE = re.compile(r"[^a-z0-9 ]+")
_PARENTHESISED = re.compile(r"\([^)]*\)")


@dataclass(frozen=True)
class ShipmentProfile:
    """The three bifurcations of one request. ``None`` means not determined."""

    direction: Direction | None
    mode: Mode
    load: Load | None

    def as_json(self) -> dict[str, str | None]:
        return {"direction": self.direction, "mode": self.mode, "load": self.load}


def load_from_markers(markers: Iterable[str]) -> Load | None:
    """LCL or FCL when the enquiry says so; ``None`` when it does not, or when it
    names both (a person has to read that one)."""
    found = set(markers)
    lcl = bool(found & _LCL_MARKERS)
    fcl = bool(found & _FCL_MARKERS)
    if lcl == fcl:
        return None
    return "lcl" if lcl else "fcl"


def _normal(text: str) -> str:
    return " ".join(_NOISE.sub(" ", text.casefold()).split())


def _name_of(place: str) -> str:
    """The place's own name: no country segment, no parenthesised code."""
    return _normal(_PARENTHESISED.sub(" ", _COUNTRY_SUFFIX.sub("", place)))


def _country_of(place: str) -> str | None:
    suffix = _COUNTRY_SUFFIX.search(place)
    return _normal(suffix.group(1)) if suffix is not None else None


def _is_indian(place: str, code: str | None) -> bool:
    if code is not None and code in INDIAN_AIRPORTS:
        return True
    country = _country_of(place)
    if country in _INDIA_NAMES or country in INDIAN_STATES:
        return True
    return _name_of(place) in INDIAN_PLACES


def _is_foreign(place: str, code: str | None) -> bool:
    """Positive evidence only: a listed foreign airport code, a listed foreign
    hub, or a place qualified with a listed foreign country. A bare unknown
    name, or a code the resolver passed through unchecked ("Gurgaon (NCR)"),
    is neither."""
    if code is not None and code in FOREIGN_AIRPORT_CODES:
        return True
    if _name_of(place) in FOREIGN_PLACES:
        return True
    return _country_of(place) in FOREIGN_COUNTRIES


def direction_of(
    origin: str | None,
    destination: str | None,
    code_of: Callable[[str], str | None],
) -> Direction | None:
    """Import, export or domestic relative to India; ``None`` unless both ends
    are positively placed."""
    if not origin or not destination:
        return None
    origin_code, destination_code = code_of(origin), code_of(destination)
    origin_india = _is_indian(origin, origin_code)
    destination_india = _is_indian(destination, destination_code)
    if origin_india and destination_india:
        return "domestic"
    if origin_india and _is_foreign(destination, destination_code):
        return "export"
    if destination_india and _is_foreign(origin, origin_code):
        return "import"
    return None


def profile_of(
    *,
    origin: str | None,
    destination: str | None,
    sea_markers: Iterable[str],
    code_of: Callable[[str], str | None],
) -> ShipmentProfile:
    """Load is reported for sea only: LCL/FCL has no meaning on an air quote."""
    markers = tuple(sea_markers)
    sea = bool(markers)
    return ShipmentProfile(
        direction=direction_of(origin, destination, code_of),
        mode="sea" if sea else "air",
        load=load_from_markers(markers) if sea else None,
    )

"""Deterministic first-contact scope checks for sea freight and non-RFQ mail.

The desk quotes AIR freight: rates come from WebCargo's air search. An ocean
enquiry used to go through the air pipeline unchanged (live, 2026-10-20: "1 x
20ft FCL, Nhava Sheva to Jebel Ali" was asked for carton dimensions and
airports, and "12 tonnes" became 12,000,000 kg). Nothing here can price it, so
the caller hands such an enquiry to a person instead of clarifying or searching.

Deterministic and conservative: an email that names sea freight AND anything air
("air freight", "by air", "airport", an AWB) is left alone — the desk can still
quote the air part, and a person sees the request either way.

Pure: it reads the subject and body and returns fixed labels, never the client's
own text, so the result is safe to put in an audit event.
"""

from __future__ import annotations

import re

#: (label, pattern) — a sea-freight term, by the label recorded in the audit.
_SEA_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sea freight", re.compile(r"\bsea[\s-]*freight\b")),
    ("ocean freight", re.compile(r"\bocean[\s-]*freight\b")),
    ("by sea", re.compile(r"\bby\s+sea\b")),
    ("FCL", re.compile(r"\bfcl\b")),
    ("LCL", re.compile(r"\blcl\b")),
    ("TEU", re.compile(r"\bteus?\b")),
    (
        "container size",
        re.compile(
            r"\b(?:20|40|45)\s*(?:ft|feet|foot|'|’)\s*"
            r"(?:hc|hq|high[\s-]*cube|gp|dv|dry)?\s*(?:container|box|fcl)\b"
            r"|\b(?:20|40|45)\s*(?:gp|hc|hq|dv)\b"
        ),
    ),
    ("port to port", re.compile(r"\bport[\s-]+to[\s-]+port\b")),
    ("vessel", re.compile(r"\bvessels?\b")),
    ("bill of lading", re.compile(r"\bbill\s+of\s+lading\b")),
)

#: Anything that says the client wants (or also wants) air freight.
_AIR_MARKER = re.compile(
    r"\bair[\s-]*freight\b|\bairfreight\b|\bby\s+air\b|\bair[\s-]*cargo\b"
    r"|\bair[\s-]*shipment\b|\bairports?\b|\bawb\b|\bair[\s-]*way[\s-]*bill\b"
)


def sea_freight_markers(subject: str, body: str) -> tuple[str, ...]:
    """The sea-freight terms in this email, when it never mentions air.

    Empty when the email is not a sea enquiry — no sea term, or an air term
    alongside one. Labels are fixed strings in a stable order, never the
    client's wording.
    """
    text = f"{subject}\n{body}".casefold()
    if _AIR_MARKER.search(text):
        return ()
    return tuple(label for label, pattern in _SEA_MARKERS if pattern.search(text))


#: Indian airports with scheduled cargo service — the desk's home market.
#: Reviewed data, never inferred. Used only to recognise a domestic Indian
#: lane, which WebCargo's international air search did not price in testing
#: (live 2026-10-24: DEL->BOM twice failed with "could not reach the Full list
#: view" and left the request stuck). Adding an airport is one entry.
INDIAN_AIRPORTS: frozenset[str] = frozenset(
    {
        "AMD", "ATQ", "BBI", "BDQ", "BLR", "BOM", "CCJ", "CCU", "CJB", "COK",
        "DEL", "GAU", "GOI", "GOX", "HYD", "IDR", "IXB", "IXC", "IXE", "IXM",
        "IXR", "IXZ", "JAI", "LKO", "MAA", "NAG", "PAT", "PNQ", "RPR", "SXR",
        "STV", "TRV", "TRZ", "UDR", "VGA", "VNS", "VTZ", "IXJ",
    }
)  # fmt: skip


def is_domestic_india(origin_code: str | None, destination_code: str | None) -> bool:
    """Whether both ends of a lane are Indian airports (and not the same one,
    which is asked about separately)."""
    if not origin_code or not destination_code or origin_code == destination_code:
        return False
    return origin_code in INDIAN_AIRPORTS and destination_code in INDIAN_AIRPORTS


def domestic_note(origin: str, destination: str) -> str:
    """The operator-facing reason for handing a domestic Indian lane to a person."""
    return (
        f"Domestic lane within India ({origin} to {destination}). WebCargo's search "
        "did not return usable results for domestic lanes in testing, so no rate "
        "was searched and no client email was sent. Reply to the client yourself."
    )


def sea_freight_note(markers: tuple[str, ...]) -> str:
    """The operator-facing reason for handing a sea enquiry to a person."""
    return (
        f"Sea-freight enquiry ({', '.join(markers)}). This desk quotes air freight "
        "only: no clarification was drafted and no rate was searched. Reply to the "
        "client yourself."
    )


# Specific instructions only. Generic confirmation requests, AWB references,
# buying/selling words and prospective booking-rate enquiries remain in scope.
_BOOKING_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("please book", re.compile(r"\b(?:please|kindly)\s+book\b")),
    ("book on", re.compile(r"\bbook\s+on\b")),
    ("provide AWB", re.compile(r"\b(?:provide|issue)\s+(?:the\s+)?awb\b")),
    ("proceed with shipment", re.compile(r"\bproceed\s+with\s+(?:the\s+)?shipment\b")),
    ("booking confirmation", re.compile(r"\bbooking\s+(?:confirmation|confirmed)\b")),
)
_AWB_NUMBER = re.compile(r"\b\d{3}-\d{8}\b")
_BOOKING_TITLE = re.compile(r"^(?:(?:re|fw|fwd):\s*)*booking\s*(?://|:)")


def booking_markers(subject: str, body: str) -> tuple[str, ...]:
    """Fixed audit labels for first-contact booking/confirmation instructions.

    An AWB number alone can be a reference in a new RFQ. Require a booking
    title with it. Similarly, rates-valid wording needs an explicit request
    to confirm, and internal margin labels must appear together.
    """
    text = f"{subject}\n{body}".casefold()
    labels = [label for label, pattern in _BOOKING_MARKERS if pattern.search(text)]
    if _BOOKING_TITLE.search(subject.strip().casefold()) and _AWB_NUMBER.search(text):
        labels.append("booking AWB number")
    if re.search(r"\brates\s+are\s+valid\b", text) and re.search(
        r"\b(?:kindly|please)\s+confirm\b", text
    ):
        labels.append("rate acceptance confirmation")
    if all(
        re.search(pattern, text) for pattern in (r"\blead\s+no\b", r"\bbuying\b", r"\bselling\b")
    ):
        labels.append("internal buying/selling margins")
    return tuple(labels)


def booking_note(markers: tuple[str, ...]) -> str:
    """Operator handover reason, built from fixed detector labels."""
    return (
        f"Booking or confirmation ({', '.join(markers)}). This needs a person's "
        "review: no clarification was drafted and no rate was searched. "
        "Review the message and handle it yourself."
    )

"""Cargo plausibility: does the stated weight fit the stated size?

A shipment can pass every required-field rule and still be physically
impossible. A live test (2026-10-19) quoted "300 kg, 3 pieces, 5 x 5 x 5 cm"
without anyone being told: 100 kg in a 5 cm cube is denser than any material
that exists. It was harmless there — WebCargo charges dense cargo on its gross
weight — but the same arithmetic is what a unit slip looks like ("5" written,
"50" meant; millimetres read as centimetres), and a quote built on a slip goes
out wrong without anyone noticing.

So the weight is compared with the volume it occupies, and a shipment whose
density no real cargo could have is flagged **for a person to check**. These
are ``WARNING`` findings: the shipment stays valid, nothing is changed,
nothing is asked of the client, and nothing is blocked. An operator reading
the warning goes back to the client's email; only they can tell a typo from an
unusual but genuine shipment.

The inputs, as the canonical record holds them:

- ``weight_kg`` — the whole shipment's gross weight (a per-piece weight is
  multiplied out at extraction, see ``units.times_pieces``);
- ``dimensions_in`` — ONE piece, in inches (WebCargo multiplies by Pieces);
- ``pcs`` — how many pieces.

So density = weight_kg / (volume of one piece x pcs). If any of the three is
missing or not positive there is nothing to compare: the required-field rules
already report that, and this module stays silent rather than guessing.

Every limit below is a documented physical or equipment fact, not a tuned
number, and all of them live in `PlausibilityLimits` so a caller can tighten or
relax them without editing the rules.

Deterministic and local: no model call, no network, no clock.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from translog_quote.domain.shipment.model import FieldName
from translog_quote.domain.shipment.weight import volume_cbm
from translog_quote.domain.validation.model import (
    ValidationIssue,
    ValidationRuleId,
    ValidationSeverity,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from translog_quote.domain.shipment.model import CargoDimensions, ShipmentRecord

_CM_PER_INCH = 2.54


@dataclass(frozen=True, slots=True)
class PlausibilityLimits:
    """The limits the plausibility rules compare against. See each field."""

    impossible_density_kg_per_cbm: float = 22_600.0
    """Above this, no packed cargo can exist. Osmium, the densest element, is
    about 22,590 kg/m3; a carton, crate or pallet with any packaging or air in
    it is lighter still. A density above this is a typo or a unit slip."""

    high_density_kg_per_cbm: float = 8_000.0
    """Above this, the cargo is denser than solid steel (~7,850 kg/m3). Real
    shipments of lead (~11,340), tungsten (~19,300) or precious metals can
    exceed it, so this is "unusual — check", never "impossible". Ordinary
    machinery, parts and metal goods in packaging sit far below it."""

    low_density_kg_per_cbm: float = 10.0
    """Below this, the cargo is lighter than expanded polystyrene foam
    (~15-30 kg/m3) — about as light as an empty carton. Genuine shipments this
    light are rare; dimensions in millimetres read as centimetres (1,000 times
    the volume) are the common cause."""

    door_width_cm: float = 373.0
    door_height_cm: float = 315.0
    """The largest main-deck side cargo door on the common scheduled widebody
    freighters: the Boeing 777F's, about 373 x 315 cm (147 x 124 in). The
    747-8F's is smaller (about 340 x 305 cm). An assumption, not a carrier
    rule: many WebCargo rates fly in passenger-aircraft bellies with far
    smaller doors, and outsize charter aircraft (An-124 and similar) take far
    larger pieces. It is a warning ceiling only — a piece that cannot pass even
    this door in any orientation is far more often a unit or typing error than
    a real shipment for a scheduled freighter."""


#: The limits `validate_shipment` uses unless told otherwise.
DEFAULT_LIMITS = PlausibilityLimits()


def plausibility_warnings(
    record: ShipmentRecord, *, limits: PlausibilityLimits = DEFAULT_LIMITS
) -> tuple[ValidationIssue, ...]:
    """Every plausibility warning for ``record``; empty when it all fits.

    Pure: the same record and limits always give the same warnings, and the
    record is never modified.
    """
    dims = record.dimensions_in
    if dims is None:
        return ()
    issues: list[ValidationIssue] = []
    oversize = _oversize_warning(dims, limits)
    if oversize is not None:
        issues.append(oversize)
    density = _density_warning(record, dims, limits)
    if density is not None:
        issues.append(density)
    return tuple(issues)


# --- density -----------------------------------------------------------------------


def _density_warning(
    record: ShipmentRecord, dims: CargoDimensions, limits: PlausibilityLimits
) -> ValidationIssue | None:
    weight, pcs = record.weight_kg, record.pcs
    if weight is None or weight <= 0 or pcs is None or pcs <= 0:
        return None  # nothing to compare; the required-field rules speak here
    volume = volume_cbm(dims) * pcs
    density = weight / volume

    if density > limits.impossible_density_kg_per_cbm:
        rule = ValidationRuleId.CARGO_DENSITY_IMPOSSIBLE
        verdict = (
            f"denser than any material (the densest, osmium, is about "
            f"{_n(limits.impossible_density_kg_per_cbm)} kg/m³), so a figure or unit is wrong"
        )
    elif density > limits.high_density_kg_per_cbm:
        rule = ValidationRuleId.CARGO_DENSITY_HIGH
        verdict = (
            f"denser than solid steel (over {_n(limits.high_density_kg_per_cbm)} kg/m³); "
            "possible only for lead, tungsten or similar"
        )
    elif density < limits.low_density_kg_per_cbm:
        rule = ValidationRuleId.CARGO_DENSITY_LOW
        verdict = (
            f"lighter than packing foam (under {_n(limits.low_density_kg_per_cbm)} kg/m³), "
            "which usually means the dimensions are too large"
        )
    else:
        return None

    message = (
        f"Check weight against size: {_n(weight)} kg in {pcs} "
        f"{'piece' if pcs == 1 else 'pieces'} of {_dims_text(dims)} each, as recorded, is "
        f"{_n(density)} kg/m³ — {verdict}. Verify the weight, the dimensions and their "
        "units in the client's email."
    )
    hint = _likely_slip(weight, volume, pcs, density, limits)
    if hint is not None:
        message += f" Possible explanation, not confirmed: {hint}."
    return ValidationIssue(
        rule_id=rule,
        field=FieldName.WEIGHT_KG,
        severity=ValidationSeverity.WARNING,
        message=message,
    )


@dataclass(frozen=True, slots=True)
class _Slip:
    """One common slip: the condition under which the figures would be
    ordinary, and how much it changes the weight and the volume.
    ``needs_pieces`` marks the per-piece/total slip, which only exists when
    there are two or more pieces."""

    condition: str
    weight: Callable[[int], float]
    volume: Callable[[int], float]
    needs_pieces: bool = False


_CUBE_2_54 = _CM_PER_INCH**3

#: Tried in order, smallest change first; the first that brings the density
#: back into the ordinary range is offered as a *possible* explanation, worded
#: as a condition ("if ... were ..."), never as a finding. Never applied.
#: A weight in grams (x0.001) or tonnes (x1,000) moves the density exactly as
#: far as sides 10x off (volume x1,000), so those slips share one entry each.
_TOO_DENSE: tuple[_Slip, ...] = (
    _Slip(
        "each side were 2.54 times larger (inches and centimetres mixed up)",
        weight=lambda _p: 1.0,
        volume=lambda _p: _CUBE_2_54,
    ),
    _Slip(
        "each side were 10 times larger (a missing digit such as 5 for 50, millimetres "
        "and centimetres mixed up, or the weight given in grams)",
        weight=lambda _p: 1.0,
        volume=lambda _p: 1_000.0,
    ),
    _Slip(
        "each side were 100 times larger (metres and centimetres mixed up)",
        weight=lambda _p: 1.0,
        volume=lambda _p: 1_000_000.0,
    ),
)

_TOO_LIGHT: tuple[_Slip, ...] = (
    _Slip(
        "the weight were for one piece rather than the whole shipment (or the dimensions "
        "for the whole shipment rather than one piece)",
        weight=lambda p: float(p),
        volume=lambda _p: 1.0,
        needs_pieces=True,
    ),
    _Slip(
        "each side were 2.54 times smaller (inches and centimetres mixed up)",
        weight=lambda _p: 1.0,
        volume=lambda _p: 1 / _CUBE_2_54,
    ),
    _Slip(
        "each side were 10 times smaller (millimetres and centimetres mixed up, or the "
        "weight given in tonnes)",
        weight=lambda _p: 1.0,
        volume=lambda _p: 1 / 1_000.0,
    ),
)


def _likely_slip(
    weight: float, volume: float, pcs: int, density: float, limits: PlausibilityLimits
) -> str | None:
    """The first common slip that would make the density ordinary, as a condition."""
    slips = _TOO_LIGHT if density < limits.low_density_kg_per_cbm else _TOO_DENSE
    for slip in slips:
        if slip.needs_pieces and pcs < 2:  # noqa: PLR2004 - "more than one piece"
            continue
        corrected = (weight * slip.weight(pcs)) / (volume * slip.volume(pcs))
        if limits.low_density_kg_per_cbm <= corrected <= limits.high_density_kg_per_cbm:
            return f"if {slip.condition}, the density would be {_n(corrected)} kg/m³"
    return None


# --- size --------------------------------------------------------------------------


def _oversize_warning(dims: CargoDimensions, limits: PlausibilityLimits) -> ValidationIssue | None:
    """A piece whose two smaller sides cannot pass the door in `PlausibilityLimits`.

    The longest side goes through lengthways, so only the cross-section of the
    two shorter sides must fit the door, turned whichever way fits best.
    """
    sides_cm = sorted(side * _CM_PER_INCH for side in (dims.length, dims.width, dims.height))
    short, middle = sides_cm[0], sides_cm[1]
    door_small = min(limits.door_width_cm, limits.door_height_cm)
    door_large = max(limits.door_width_cm, limits.door_height_cm)
    if short <= door_small and middle <= door_large:
        return None
    return ValidationIssue(
        rule_id=ValidationRuleId.PIECE_TOO_LARGE_FOR_FREIGHTER,
        field=FieldName.DIMENSIONS_IN,
        severity=ValidationSeverity.WARNING,
        message=(
            f"Check the dimensions: one piece of {_dims_text(dims)}, as recorded, cannot pass "
            f"a {_n(limits.door_width_cm)} x {_n(limits.door_height_cm)} cm cargo door in any "
            "orientation — larger than the main-deck door of common scheduled freighters "
            "(e.g. Boeing 777F). Outsize charter aircraft can take such pieces, but a unit or "
            "typing error is more likely. Verify the figures and their units in the client's "
            "email."
        ),
    )


# --- formatting --------------------------------------------------------------------


def _n(value: float) -> str:
    """A readable figure: thousands separators and whole numbers from 100 up,
    at most 3 significant digits below."""
    if value >= 100:  # noqa: PLR2004 - whole numbers from here up
        return f"{value:,.0f}"
    return f"{value:.3g}"


def _dims_text(dims: CargoDimensions) -> str:
    """'2 x 2 x 2 in (5.08 x 5.08 x 5.08 cm)' — inches as held, centimetres to read."""
    sides = (dims.length, dims.width, dims.height)
    inches = " x ".join(_n(side) for side in sides)
    cm = " x ".join(_n(side * _CM_PER_INCH) for side in sides)
    return f"{inches} in ({cm} cm)"

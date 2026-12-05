"""Merging a new extraction into an existing shipment record (BR-8).

    INITIAL EMAIL -> PARTIAL SHIPMENT -> CLARIFICATION REPLY
        -> NEW EXTRACTION -> MERGE INTO EXISTING SHIPMENT

A reply never starts a new shipment. Thread correlation (``domain.conversation``)
has already decided, before this module runs, that an incoming email belongs to
an existing ``request_id`` — merging only combines the data once that identity
question is settled, and it preserves ``request_id`` and ``source`` by construction
(they are never touched by the field loop below).

Three rules, applied independently per field:

    1. existing is missing, new is present   -> fill it.        (changed)
    2. existing and new are both present and equal -> keep it.  (unchanged)
    3. existing and new are both present and differ -> conflict. Neither value is
       chosen. The merged record keeps the existing value untouched — recording a
       conflict is not the same as resolving one, and no resolution policy is
       invented here (that is a human or a later, explicit decision).
       One exception, for the free-text descriptions only (commodity, cargo
       type): a wording that merely restates the other — every word of one in
       the other, no negation among the extra words — is the same answer, not a
       disagreement, and the fuller wording is kept (``_restated``).

A fourth case is not one of the three business rules but follows directly from
BR-8: if the new extraction says nothing about a field (``None``), the existing
value is carried forward as-is, whether that value is known or still missing.
Nothing is reported for it — reporting every untouched field on every merge would
bury the two or three fields that actually changed.
"""

from __future__ import annotations

import re
from datetime import date

from pydantic import BaseModel, ConfigDict, model_validator

from translog_quote.domain.shipment.model import (
    CargoDimensions,
    DeliveryType,
    ExtractedFields,
    FieldName,
    RequestSource,
    ShipmentRecord,
)
from translog_quote.domain.shipment.normalize import normalize_extracted_fields

FieldValue = object
"""A shipment field's value. Left loosely typed deliberately: the eleven fields
span ``str``, ``float``, ``int``, ``bool`` and two value types, and no single
narrower alias reads better than the field-specific types already declared on
``ShipmentRecord`` and ``ExtractedFields`` themselves.
"""


#: Free-text descriptions where a client restating the same thing in other words
#: ("lithium ion batteries (UN3481, packed with equipment)", then "lithium ion
#: batteries packed with equipment") is not a disagreement. Places, numbers,
#: dates, booleans and addresses are deliberately not here: a different word in
#: a place or an address is a different place.
_DESCRIPTIVE_FIELDS = frozenset({FieldName.COMMODITY, FieldName.CARGO_TYPE})

#: Words whose presence in the extra wording turns a restatement into a real
#: change of meaning ("hazardous" vs "non hazardous", "chemical" vs "not chemical").
#: Hyphenated forms ("non-hazardous") are single words already, so they never
#: look like a subset of the plain form.
_NEGATIONS = frozenset({"no", "non", "not", "without", "nil"})

_WORD = re.compile(r"[0-9a-z]+(?:-[0-9a-z]+)*")


def _words(text: str) -> frozenset[str]:
    """The words of a description, folded so a plural restates its singular.

    "pharmaceuticals" answers "Vaccines (pharmaceutical, temperature
    controlled)" with the same thing (live 2026-10-24: raised as a conflict and
    the client was asked to choose between the two). A trailing "s" is dropped
    from every word on both sides, so the comparison is between stems; the
    negation words are untouched by it.
    """
    return frozenset(_stem(w) for w in _WORD.findall(text.casefold()))


def _stem(word: str) -> str:
    return word[:-1] if len(word) > 3 and word.endswith("s") else word


def _restated(existing: str, incoming: str) -> str | None:
    """The more detailed of two descriptions when one only restates the other.

    One wording restates the other when all its words appear in the other,
    punctuation and brackets aside, and the extra words carry no negation.
    Returns the fuller wording (so nothing the client said is dropped), or
    ``None`` when they genuinely differ.
    """
    old, new = _words(existing), _words(incoming)
    if not old or not new:
        return None
    if new <= old and not (old - new) & _NEGATIONS:
        return existing
    if old <= new and not (new - old) & _NEGATIONS:
        return incoming
    return None


def _same_explicit_airport(existing: str, incoming: str) -> bool:
    """Match a standalone IATA code against the same explicitly parenthesized code."""

    def code_and_label(value: str) -> tuple[str, bool] | None:
        value = value.strip()
        if re.fullmatch(r"[A-Z]{3}", value):
            return value, False
        codes = re.findall(r"\(([A-Z]{3})\)", value)
        if len(codes) == 1:
            return codes[0], True
        return None

    left, right = code_and_label(existing), code_and_label(incoming)
    return bool(left and right and left[0] == right[0] and left[1] != right[1])


def _same_value(existing: object, incoming: object) -> bool:
    """Equal, treating free text case- and whitespace-insensitively.

    "pharmaceutical samples" then "Pharmaceutical samples" is the client saying
    the same thing twice, not a disagreement, and must not raise a conflict
    that blocks the request. Only text is folded: numbers, dates, booleans and
    dimensions must match exactly.
    """
    if isinstance(existing, str) and isinstance(incoming, str):
        return " ".join(existing.casefold().split()) == " ".join(incoming.casefold().split())
    return existing == incoming


class FieldConflict(BaseModel):
    """One field where the existing and incoming values disagree.

    Both values are kept so a later, explicit handling layer (not built here) has
    what it needs to resolve the conflict. This type carries no opinion about
    which value is right.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    field: FieldName
    existing_value: FieldValue
    new_value: FieldValue
    evidence_message_id: str = ""
    evidence_text: str = ""
    prior_message_ids: tuple[str, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def restore_typed_values(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        restored = dict(data)
        field = restored.get("field")
        for key in ("existing_value", "new_value"):
            value = restored.get(key)
            if field == FieldName.DIMENSIONS_IN and isinstance(value, dict):
                restored[key] = CargoDimensions.model_validate(value)
            elif field == FieldName.SHIP_DATE and isinstance(value, str):
                restored[key] = date.fromisoformat(value)
            elif field == FieldName.DELIVERY_TYPE and isinstance(value, str):
                restored[key] = DeliveryType(value)
        return restored


class MergeResult(BaseModel):
    """What happened when an extraction was merged into a shipment record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    record: ShipmentRecord
    changed: tuple[FieldName, ...] = ()
    """Fields that went from missing to present, or a description the client
    restated in fuller words (see ``_restated``)."""

    unchanged: tuple[FieldName, ...] = ()
    """Fields where the new extraction confirmed the existing value exactly."""

    conflicts: tuple[FieldConflict, ...] = ()

    @property
    def has_conflicts(self) -> bool:
        return bool(self.conflicts)


def merge_shipment(existing: ShipmentRecord, incoming: ExtractedFields) -> MergeResult:
    """Merge a new extraction into an existing record. Never raises.

    ``incoming`` is normalized before comparison, so whitespace differences never
    register as a change or a conflict.
    """
    incoming = normalize_extracted_fields(incoming)

    updates: dict[str, object] = {}
    changed: list[FieldName] = []
    unchanged: list[FieldName] = []
    conflicts: list[FieldConflict] = []

    for field in FieldName:
        existing_value = getattr(existing, field.value)
        new_value = getattr(incoming, field.value)

        if new_value is None:
            continue  # nothing stated; existing value (known or not) carries over

        if existing_value is None:
            updates[field.value] = new_value
            changed.append(field)
        elif _same_value(existing_value, new_value) or (
            field in {FieldName.ORIGIN, FieldName.DESTINATION}
            and isinstance(existing_value, str)
            and isinstance(new_value, str)
            and _same_explicit_airport(existing_value, new_value)
        ):
            unchanged.append(field)
        elif (
            field in _DESCRIPTIVE_FIELDS
            and isinstance(existing_value, str)
            and isinstance(new_value, str)
            and (fuller := _restated(existing_value, new_value)) is not None
        ):
            # The client said the same thing in other words. Not a conflict to
            # ask them about; the fuller wording is kept so no detail is lost.
            if fuller is existing_value:
                unchanged.append(field)
            else:
                updates[field.value] = fuller
                changed.append(field)
        else:
            conflicts.append(
                FieldConflict(field=field, existing_value=existing_value, new_value=new_value)
            )
            # Rule 3: neither value is chosen. The field is left out of `updates`,
            # so the existing value passes through `model_copy` unchanged.

    merged_record = existing.model_copy(update=updates) if updates else existing

    return MergeResult(
        record=merged_record,
        changed=tuple(changed),
        unchanged=tuple(unchanged),
        conflicts=tuple(conflicts),
    )


def build_initial_record(
    request_id: str, source: RequestSource, fields: ExtractedFields
) -> ShipmentRecord:
    """The first canonical record for a request, from its first extraction.

    Defined as a merge into a blank record: every field the extraction states is
    "filled", by the same Rule 1 that later replies use, so a request's first and
    every subsequent email are handled by one code path.
    """
    blank = ShipmentRecord(request_id=request_id, source=source)
    return merge_shipment(blank, fields).record

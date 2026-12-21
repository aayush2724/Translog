"""The OpenRouter extraction adapter — the one place a language model is called.

Implements `ports.ExtractionPort` using the Phase 4 contract unchanged: the
prompt comes from `domain.extraction.prompt`, and the response is validated
against `domain.extraction.ExtractionResult`. Nothing provider-shaped crosses
back out — callers receive an `ExtractionResult` or an exception from the
project's own taxonomy.

**Structured output.** OpenRouter's live model metadata reports
``qwen/qwen3.7-flash`` as supporting ``response_format`` but **not**
``structured_outputs``. So this adapter asks for JSON mode
(``{"type": "json_object"}``) rather than sending a ``json_schema``, and does
the schema enforcement itself against `ExtractionResult`. That is strictly
safer than trusting an unsupported parameter to be honoured: the model is asked
for JSON, and the contract is enforced here regardless of what comes back.
"""

from __future__ import annotations

import json
import re
from datetime import date
from typing import TYPE_CHECKING, Any

from translog_quote.domain.extraction import (
    ExtractionResult,
    FieldStatus,
    build_extraction_messages,
    to_extracted_fields,
)
from translog_quote.domain.extraction.prompt import with_reply_context
from translog_quote.domain.extraction.ship_date import (
    DATE_ORDER_MARKER,
    WEEKDAY_MARKER,
    ambiguous_day_month,
    either_way_date,
    weekday_mismatch,
)
from translog_quote.domain.shipment import units
from translog_quote.errors import ContractViolation
from translog_quote.observability import get_logger

if TYPE_CHECKING:
    from translog_quote.adapters.extraction.transport import ChatTransport
    from translog_quote.domain.decision import ClientIntent

_log = get_logger("adapters.extraction.openrouter")

_JSON_FENCE = "```"


class OpenRouterExtractionAdapter:
    """Extracts shipment fields from one email via a chat-completions model.

    ``temperature=0`` and a fixed ``seed`` because extraction is not a creative
    task: the same email should yield the same fields on Tuesday as it did on
    Monday, and a demo that drifts is not a demonstration. Neither makes the
    model deterministic in the strict sense, but both remove the variation we
    are able to remove.
    """

    def __init__(
        self,
        *,
        transport: ChatTransport,
        model: str,
        temperature: float = 0.0,
        seed: int | None = 1,
        max_tokens: int = 2048,
    ) -> None:
        if not model:
            raise ContractViolation(
                "No extraction model configured. Set TRANSLOG_OPENROUTER__MODEL."
            )
        self._transport = transport
        self._model = model
        self._temperature = temperature
        self._seed = seed
        self._max_tokens = max_tokens

    # ---------------------------------------------------------------- port --

    def close(self) -> None:
        """Release the transport's pooled connection, if it has one.

        Duck-typed rather than declared on `ChatTransport`: that protocol describes
        one operation, and widening it to a lifecycle would oblige every test
        double and fixture in the suite to grow a method none of them need.
        """
        closer = getattr(self._transport, "close", None)
        if callable(closer):
            closer()

    def extract_shipment(
        self,
        text: str,
        *,
        asked_about: tuple[str, ...] = (),
        subject: str | None = None,
    ) -> ExtractionResult:
        payload = self._build_payload(with_reply_context(asked_about, text), subject=subject)
        body = self._transport.post_chat_completion(payload)
        try:
            content = self._content_of(body)
            return self._parse(content, source_text=text)
        except ContractViolation as exc:
            # Logged here, once and in full. The pipeline hands the message to a
            # person with only the violation's kind, so without this line a live
            # failure left no trace of what the model got wrong (2026-10-31: a
            # clarification reply escalated with no recorded reason).
            # Fixed kind only: the detail can quote the model's output and so the client's words.
            _log.warning("extraction contract violation: %s", _violation_kind(exc))
            raise

    def read_client_intent(self, text: str) -> ClientIntent:
        """Not implemented — deliberately, and not a stub that guesses.

        Phase 4 defined an extraction contract for shipment fields only. There is
        no prompt, no schema and no agreed semantics for reading accept/reject
        intent, and inventing them here would put an undefined contract in front
        of a commercial decision. Client ACCEPT/REJECT is Phase 12.
        """
        raise NotImplementedError(
            "read_client_intent is not implemented. The client accept/reject "
            "contract is defined in Phase 12; see docs/extraction-contract.md §16."
        )

    # ------------------------------------------------------------- request --

    def _build_payload(self, email_body: str, *, subject: str | None = None) -> dict[str, Any]:
        """Assemble the request. The email never leaves its own user turn.

        `build_extraction_messages` (Phase 4) returns the instructions as system
        turns and the fenced email as a single user turn. This method only
        renames the tuple fields into the provider's wire shape — it does not
        merge, reorder or reformat them, because the separation between
        instruction and untrusted content is the injection defence.
        """
        messages = [
            {"role": role, "content": content}
            for role, content in build_extraction_messages(email_body, subject)
        ]

        payload: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "temperature": self._temperature,
            "max_tokens": self._max_tokens,
            # JSON mode. Not `json_schema`: the model does not advertise
            # `structured_outputs`, and asking for an unsupported enforcement
            # mode would be worse than enforcing it ourselves, which we do.
            #
            # The instructions must name JSON for this to be accepted at all --
            # the provider rejects a JSON-mode request whose messages never say
            # the word. `domain.extraction.prompt` says it, and a test keeps it
            # said.
            "response_format": {"type": "json_object"},
            # Qwen 3.7 Flash is a reasoning model, and reasoning tokens are
            # charged against `max_tokens`. Left on, it spends the entire budget
            # thinking and returns `finish_reason=length` with empty content --
            # observed at exactly 2048 reasoning tokens and 0 characters of
            # answer. Extraction is mechanical transcription, not a problem to
            # reason about, so reasoning is off: the same request then returns a
            # complete JSON object in ~440 completion tokens.
            #
            # `{"effort": "minimal"}` does not help -- it still spent the full
            # 2048. Only disabling outright works.
            "reasoning": {"enabled": False},
        }
        if self._seed is not None:
            payload["seed"] = self._seed

        return payload

    # ------------------------------------------------------------ response --

    def _content_of(self, body: dict[str, Any]) -> str:
        """Pull the assistant message text out of a chat-completions envelope."""
        error = body.get("error")
        if error is not None:
            # The provider's message is never copied into the exception (it is logged and shown).
            raise ContractViolation("OpenRouter reported an error in the response body")

        choices = body.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ContractViolation("Model response contained no choices")

        first = choices[0]
        if not isinstance(first, dict):
            raise ContractViolation("Model response choice was not an object")

        finish_reason = first.get("finish_reason")
        if finish_reason == "length":
            # Truncated JSON parses as malformed or, worse, as a smaller valid
            # object. Either way the extraction is incomplete and must not be
            # treated as an email that simply said less.
            raise ContractViolation(
                "Model response was truncated (finish_reason=length); "
                "extraction is incomplete and cannot be trusted"
            )

        message = first.get("message")
        if not isinstance(message, dict):
            raise ContractViolation("Model response choice carried no message")

        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ContractViolation("Model returned empty content")

        return content

    def _parse(self, content: str, *, source_text: str = "") -> ExtractionResult:
        """Strict validation against the Phase 4 contract.

        A response that does not satisfy the schema is a failure of the model,
        not an email that stated nothing. It raises rather than returning an
        empty result, because an empty result is indistinguishable from a
        genuinely uninformative email and would send a pointless clarification
        to a client who had already told us everything.
        """
        raw = _strip_code_fence(content)

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ContractViolation(
                f"Model did not return valid JSON: {exc.msg} at position {exc.pos}"
            ) from exc

        if not isinstance(payload, dict):
            raise ContractViolation(
                f"Model returned a JSON {type(payload).__name__}, expected an object"
            )

        _recover_labelled_pickup_origin(payload, source_text)
        _move_cargo_type_out_of_commodity(payload)
        delivery = payload.get("delivery_type")
        if isinstance(delivery, dict) and delivery.get("status") == FieldStatus.STATED:
            value = delivery.get("value")
            if isinstance(value, str):
                wording = " ".join(value.casefold().replace("-", " ").split())
                codes = {
                    "airport": "airport",
                    "a2a": "airport",
                    "airport to airport": "airport",
                    "door": "door",
                    "d2d": "door",
                    "door to door": "door",
                }
                if wording in codes:
                    delivery["value"] = codes[wording]
        # Normalising untrusted model numbers must never crash the caller's
        # poll loop: an unexpected parse error becomes a ContractViolation, the
        # same contract `model_validate` failures use below, so `handle` can
        # isolate this one message instead of the error wedging the mailbox.
        unreadable: str | None = None
        try:
            _normalise_units(payload)
        except ContractViolation:
            raise
        except Exception as exc:  # noqa: BLE001 - malformed model output stays inside the extraction contract
            unreadable = type(exc).__name__
        if unreadable is not None:
            # Raised outside the handler: no cause and no context, because the original
            # message can hold the model's text.
            raise ContractViolation(f"Model output could not be normalised: {unreadable}")
        _flag_ambiguous_day_month(payload)
        _flag_weekday_mismatch(payload)
        _mark_impossible_values_invalid(payload)

        invalid: str | None = None
        try:
            result = ExtractionResult.model_validate(payload)
        except Exception as exc:
            invalid = _error_locations(exc)
        if invalid is not None:  # outside the handler: pydantic's error quotes the model's input
            raise ContractViolation(
                f"Model output did not satisfy the extraction contract: {invalid}"
            )

        _log.debug(
            "extraction complete: %d field(s) stated",
            len(result.fields_by_status(FieldStatus.STATED)),
        )
        _fields = to_extracted_fields(result)
        # Names only: the values are the client's shipment (places, commodity, dates).
        _log.info(
            "extraction fields stated: %s",
            [
                f
                for f in (
                    "pcs",
                    "weight_kg",
                    "dimensions_in",
                    "origin",
                    "destination",
                    "ship_date",
                    "commodity",
                    "cargo_type",
                    "is_chemical",
                    "delivery_type",
                )
                if getattr(_fields, f) is not None
            ],
        )
        return result


_VIOLATION_KINDS = (
    "OpenRouter reported an error",
    "Model response",
    "Model returned",
    "Model did not return valid JSON",
    "Model output could not be normalised",
    "Model output did not satisfy the extraction contract",
    "Conflicting dimension units",
    "No extraction model configured",
)


def _violation_kind(exc: ContractViolation) -> str:
    """A fixed phrase for a violation, safe to log; anything unknown is unclassified."""
    text = str(exc)
    return next((k for k in _VIOLATION_KINDS if text.startswith(k)), "unclassified")


_NESTED_NAMES = frozenset(
    {"value", "unit", "status", "evidence", "note", "length", "width", "height"}
)


def _location(loc: object) -> str:
    """A validation path with every model-controlled part withheld. A path element can be a key
    the model invented (``extra_forbidden``), so only the contract's own field names and a
    fixed set of nested names are kept."""
    parts = loc if isinstance(loc, tuple) else ()
    top = ExtractionResult.model_fields
    kept = [
        str(p)
        if (i == 0 and p in top) or (i > 0 and (p in _NESTED_NAMES or isinstance(p, int)))
        else "?"
        for i, p in enumerate(parts)
    ]
    return ".".join(kept)


def _error_locations(exc: Exception) -> str:
    """Where a validation failed (field paths and error types), never the offending value:
    pydantic's own text quotes the input, which is the model's output."""
    errors = getattr(exc, "errors", None)
    if not callable(errors):
        return type(exc).__name__
    try:
        found = [
            f"{_location(e.get('loc', ()))}:{e.get('type', '?')}"
            for e in errors(include_input=False, include_url=False)
        ]
    except Exception:  # noqa: BLE001 - a diagnostic must not replace the real failure
        return type(exc).__name__
    return "; ".join(found[:10]) or type(exc).__name__


def _recover_labelled_pickup_origin(payload: dict[str, Any], text: str) -> None:
    """Recover a single explicit origin missed by the model on a labelled RFQ."""
    from translog_quote.domain.conversation.intent import current_message

    origin = payload.get("origin")
    if not isinstance(origin, dict) or origin.get("status") != FieldStatus.NOT_STATED:
        return
    labels = re.findall(
        r"(?im)^\s*(?:\*{1,2}origin\*{1,2}\s*:?|origin\s*:)\s+([^\n]{1,160})$",
        current_message(text),
    )
    if len(labels) != 1:
        return
    written = labels[0].strip()
    pickup = re.fullmatch(r"EXW pickup,\s*(.+?)", written, re.IGNORECASE)
    if pickup and re.fullmatch(r"[\w][\w ,.'’/-]{1,119}", pickup[1]):
        payload["origin"] = {
            "status": "stated",
            "value": pickup[1],
            "evidence": written,
        }


#: Internal notes recorded on a field rewritten to INVALID. Client-facing wording
#: lives in the clarification layer (``invalid_question``); this is evidence.
_IMPOSSIBLE_NOTES = {
    "weight_kg": "stated gross weight is not greater than 0",
    "pcs": "stated number of pieces is not greater than 0",
    "dimensions_in": "a stated dimension is not greater than 0",
}


#: Spellings the model may use for "the email gave no unit".
_NO_UNIT = {"", "none", "null", "unknown", "unspecified", "not stated", "n/a"}

_SIDES = ("length", "width", "height")


def _number_text(value: object) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _normalise_units(payload: dict[str, Any]) -> None:
    """Convert a stated weight or set of dimensions to kilograms / inches, in
    place, before the contract is validated.

    The model reports measurements exactly as written plus the unit it saw, in a
    ``unit`` key on the field (for dimensions it may also sit inside ``value``).
    This step does the arithmetic in code (`domain.shipment.units`) — never the
    model — and removes the ``unit`` key so the contract sees only canonical
    values. A value with no unit, or a unit that cannot be converted, becomes an
    INVALID field carrying a unit note: the client knows the unit, so it is
    asked for in a clarification instead of being guessed or handed to a person.

    A field with no ``unit`` key at all is left untouched: that is the original
    contract (kilograms / inches only), so older-format output still parses.
    Anything malformed is also left untouched and still fails ``model_validate``.

    Some responses put an explicit null placeholder on unrelated field
    envelopes. Only that placeholder is removed. A non-null unit outside a
    stated measurement remains subject to strict validation.
    """
    for field in ExtractionResult.model_fields:
        cell = payload.get(field)
        if not isinstance(cell, dict):
            continue
        measurement = field in {"weight_kg", "dimensions_in"}
        if (not measurement or cell.get("status") != "stated") and cell.get("unit") is None:
            cell.pop("unit", None)

    weight = payload.get("weight_kg")
    if isinstance(weight, dict) and weight.get("status") == "stated" and "unit" in weight:
        raw = weight.pop("unit")
        value = weight.get("value")
        if isinstance(value, int | float) and not isinstance(value, bool):
            seen = _number_text(value)
            canon = units.weight_unit(raw) if isinstance(raw, str) else None
            thousand = False
            if canon is None and isinstance(raw, str):
                # The model sometimes puts the "k" of "1.5k kg" into the unit.
                canon = units.thousand_weight_unit(raw)
                thousand = canon is not None
            written = units.dot_thousands_in(weight.get("evidence"), float(value))
            if written is not None:
                # "1.200 kg" read as 1.2: maybe 1,200. Asked, never guessed.
                payload["weight_kg"] = {
                    "status": "invalid",
                    "evidence": weight.get("evidence"),
                    "note": units.unit_note("Weight", units.SEPARATOR_MARKER, written),
                }
            elif canon is not None and units.is_chargeable_only(weight.get("evidence")):
                # The airline's billing figure, not the actual weight. Asked.
                payload["weight_kg"] = {
                    "status": "invalid",
                    "evidence": weight.get("evidence"),
                    "note": units.unit_note("Weight", units.CHARGEABLE_MARKER, f"{seen} {raw}"),
                }
            elif canon is not None:
                if thousand or units.kilo_suffix_in(weight.get("evidence"), float(value)):
                    value = value * 1000  # "1.5k kg" is 1,500 kg
                    _log.info("extraction: weight thousands suffix applied")
                figure = units.preconverted_weight(weight.get("evidence"), float(value), canon)
                if figure is not None:
                    # "12 tonnes" reported as 12000 tonne: the model converted
                    # once already. The written figure is converted instead.
                    _log.info("extraction: weight already converted by the model")
                    value = figure
                    seen = _number_text(value)
                if units.is_per_piece(weight.get("evidence")):
                    # Multiplied in the client's unit, then converted once, so a
                    # per-piece rounding is not multiplied up with it.
                    _total_per_piece_weight(payload, weight, value, canon, f"{seen} {raw}")
                else:
                    payload["weight_kg"] = {**weight, "value": units.to_kg(value, canon)}
                if canon != "kg":
                    _log.info("extraction: weight converted from %s to kg", canon)
            else:
                missing = raw is None or (isinstance(raw, str) and raw.strip().lower() in _NO_UNIT)
                marker = units.UNIT_MISSING_MARKER if missing else units.UNIT_UNSUPPORTED_MARKER
                shown = seen if missing else f"{seen} {raw}"
                payload["weight_kg"] = {
                    "status": "invalid",
                    "evidence": weight.get("evidence"),
                    "note": units.unit_note("Weight", marker, shown),
                }

    dims = payload.get("dimensions_in")
    if not (isinstance(dims, dict) and dims.get("status") == "stated"):
        return
    value = dims.get("value")
    if not isinstance(value, dict):
        return
    if "unit" in dims:
        raw = dims.pop("unit")
        if "unit" in value:
            inner_unit = value.pop("unit")
            if raw is None:
                raw = inner_unit
            elif (
                inner_unit is not None
                and inner_unit != raw
                and (
                    not isinstance(raw, str)
                    or not isinstance(inner_unit, str)
                    or units.length_unit(raw) is None
                    or units.length_unit(raw) != units.length_unit(inner_unit)
                )
            ):
                raise ContractViolation("Conflicting dimension units in the model response")
    elif "unit" in value:
        raw = value.pop("unit")
    else:
        return
    raw_sides = [value.get(side) for side in _SIDES]
    if (isinstance(raw, str) and units.is_feet_inches(raw)) or any(
        isinstance(s, str) for s in raw_sides
    ):
        _convert_feet_inches(payload, dims, raw_sides, raw)
        return
    if not all(isinstance(s, int | float) and not isinstance(s, bool) for s in raw_sides):
        return  # malformed — left for model_validate to reject
    sides = [float(s) for s in raw_sides]  # type: ignore[arg-type]  # checked just above
    seen = " x ".join(_number_text(s) for s in raw_sides)
    chained = units.piece_prefixed_dims(dims.get("evidence"))
    if chained is not None and sides != list(chained[1:]):
        # "3 x 50x40x40 cm": the leading 3 is the piece count, not a side. Taken
        # as the last three only when it IS the stated piece count; otherwise
        # the client is asked, never guessed.
        pcs = payload.get("pcs")
        stated_pcs = isinstance(pcs, dict) and pcs.get("status") == "stated"
        count = pcs.get("value") if stated_pcs else None  # type: ignore[union-attr]
        if count == chained[0]:
            _log.info("extraction: dimensions read past the piece count")
            sides = list(chained[1:])
            seen = " x ".join(_number_text(s) for s in sides)
        else:
            written = " x ".join(_number_text(n) for n in chained)
            payload["dimensions_in"] = {
                "status": "ambiguous",
                "evidence": dims.get("evidence"),
                "note": units.unit_note("Dimensions", units.PIECE_PREFIX_MARKER, written),
            }
            return
    canon = units.length_unit(raw) if isinstance(raw, str) else None
    if canon is not None:
        converted = {side: units.to_inches(s, canon) for side, s in zip(_SIDES, sides, strict=True)}
        payload["dimensions_in"] = {**dims, "value": converted}
        if canon != "in":
            _log.info("extraction: dimensions converted from %s to inches", canon)
        return
    missing = raw is None or (isinstance(raw, str) and raw.strip().lower() in _NO_UNIT)
    marker = units.UNIT_MISSING_MARKER if missing else units.UNIT_UNSUPPORTED_MARKER
    shown = seen if missing else f"{seen} {raw}"
    payload["dimensions_in"] = {
        "status": "invalid",
        "evidence": dims.get("evidence"),
        "note": units.unit_note("Dimensions", marker, shown),
    }


def _total_per_piece_weight(
    payload: dict[str, Any], weight: dict[str, Any], value: float, unit: str, shown: str
) -> None:
    """A weight given per piece ("50 kg each"): multiplied by the stated piece
    count, or — with no usable count — asked for as the shipment total."""
    pcs = payload.get("pcs")
    count = pcs.get("value") if isinstance(pcs, dict) and pcs.get("status") == "stated" else None
    if isinstance(count, int) and not isinstance(count, bool) and count > 0:
        payload["weight_kg"] = {**weight, "value": units.times_pieces(value, unit, count)}
        _log.info("extraction: per-piece weight multiplied by the piece count")
        return
    payload["weight_kg"] = {
        "status": "invalid",
        "evidence": weight.get("evidence"),
        "note": units.unit_note("Weight", units.PER_PIECE_MARKER, shown),
    }


def _convert_feet_inches(
    payload: dict[str, Any], dims: dict[str, Any], raw_sides: list[object], raw: object
) -> None:
    """Dimensions with a side written as text: feet and inches ("2'6\" x 1'8\"
    x 1'4\""), or a fraction under an ordinary unit ("1 1/2 ft"). Each side is
    parsed in code. A bare number under the feet-and-inches unit is whole feet.
    Any side that does not parse makes the field INVALID with the client's
    wording, so it is asked about — never guessed."""
    seen = " x ".join(_number_text(s) for s in raw_sides)
    feet_inches = isinstance(raw, str) and units.is_feet_inches(raw)
    canon = None if feet_inches else (units.length_unit(raw) if isinstance(raw, str) else None)
    inches: list[float] = []
    for side in raw_sides:
        parsed: float | None = None
        number = isinstance(side, int | float) and not isinstance(side, bool) and side > 0
        if canon is not None:
            if isinstance(side, str):
                parsed = units.parse_side(side, canon)
            elif number:
                parsed = units.to_inches(float(side), canon)  # type: ignore[arg-type]
        elif isinstance(side, str):
            parsed = units.parse_feet_inches(side)
        elif number and feet_inches:
            parsed = float(side) * 12  # type: ignore[arg-type]
        if parsed is None:
            payload["dimensions_in"] = {
                "status": "invalid",
                "evidence": dims.get("evidence"),
                "note": units.unit_note("Dimensions", units.UNIT_UNSUPPORTED_MARKER, seen),
            }
            return
        inches.append(parsed)
    payload["dimensions_in"] = {
        **dims,
        "value": dict(zip(_SIDES, inches, strict=True)),
    }
    _log.info("extraction: dimensions converted from feet and inches to inches")


def _flag_ambiguous_day_month(payload: dict[str, Any]) -> None:
    """Turn a stated numeric date that could be either day/month order
    ("05/11/2026") into an AMBIGUOUS field, in place.

    The model reads such dates day-first, which is right for most clients and
    silently wrong for one who writes month-first. An ambiguous shipment date is
    re-asked (never handed to a person), and the clarification quotes both
    readings so the client only has to pick one.
    """
    cell = payload.get("ship_date")
    if isinstance(cell, dict) and cell.get("status") == "ambiguous":
        # The model saw the problem itself; give it the note that asks the
        # client to pick between the two readings.
        written = either_way_date(cell.get("evidence")) or either_way_date(cell.get("note"))
        if written is not None:
            cell["note"] = f"Ship date {DATE_ORDER_MARKER}: {written}"
        return
    if not (isinstance(cell, dict) and cell.get("status") == "stated"):
        return
    value = cell.get("value")
    if not isinstance(value, str):
        return
    try:
        stated = date.fromisoformat(value)
    except ValueError:
        return
    found = ambiguous_day_month(cell.get("evidence"), stated)
    if found is None:
        return
    written, _day_first, _month_first = found
    payload["ship_date"] = {
        "status": "ambiguous",
        "evidence": cell.get("evidence"),
        "note": f"Ship date {DATE_ORDER_MARKER}: {written}",
    }


def _flag_weekday_mismatch(payload: dict[str, Any]) -> None:
    """Turn a stated date whose written weekday is wrong ("Monday, 29 October
    2026", a Thursday) into an AMBIGUOUS field, in place, so the client is asked
    which of the two they meant."""
    cell = payload.get("ship_date")
    if not (isinstance(cell, dict) and cell.get("status") == "stated"):
        return
    value = cell.get("value")
    if not isinstance(value, str):
        return
    try:
        stated = date.fromisoformat(value)
    except ValueError:
        return
    named = weekday_mismatch(cell.get("evidence"), stated)
    if named is None:
        return
    payload["ship_date"] = {
        "status": "ambiguous",
        "evidence": cell.get("evidence"),
        "note": f"Ship date {WEEKDAY_MARKER}: {named}, {stated.isoformat()}",
    }


#: Phrases that describe the cargo's *type*, never what it is. The model reads
#: a short reply such as "general cargo, chemical: no" as naming the commodity;
#: recorded there it conflicts with the real commodity and the client is asked
#: a nonsensical question ("Printed books or general cargo?").
_CARGO_TYPE_PHRASES = frozenset(
    {
        "general cargo",
        "general",
        "gc",
        "gen cargo",
        "non haz",
        "nonhaz",
        "non hazardous",
        "non hazardous cargo",
        "non haz cargo",
        "ndg",
        "non dg",
        "non dangerous goods",
        "dg",
        "dangerous goods",
        "haz",
        "hazardous",
        "hazardous cargo",
    }
)


def _move_cargo_type_out_of_commodity(payload: dict[str, Any]) -> None:
    """A stated commodity that is only a cargo-type phrase is moved to
    ``cargo_type`` (when that is not already stated) and the commodity left
    not stated, in place."""
    commodity = payload.get("commodity")
    if not (isinstance(commodity, dict) and commodity.get("status") == "stated"):
        return
    value = commodity.get("value")
    if not isinstance(value, str):
        return
    key = " ".join(value.lower().replace("-", " ").replace(".", " ").split())
    if key not in _CARGO_TYPE_PHRASES:
        return
    cargo = payload.get("cargo_type")
    if not (isinstance(cargo, dict) and cargo.get("status") == "stated"):
        payload["cargo_type"] = dict(commodity)
    payload["commodity"] = {"status": "not_stated", "value": None}


def _is_nonpositive_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and value <= 0


def _mark_impossible_values_invalid(payload: dict[str, Any]) -> None:
    """Rewrite a *stated* out-of-range weight/pieces/dimension to an ``INVALID``
    field, in place, before the contract is validated.

    This is the whole "invalid but understandable" boundary: a value the client
    clearly stated but that is out of range (``-5`` pieces, ``0`` kg, a ``0``
    dimension) is understood and correctable, so it becomes an ``INVALID`` field
    that drives a clarification asking for a valid value. It is *not* a malformed
    extraction: everything else — bad JSON, a wrong shape, a non-numeric value —
    is left untouched and still fails ``ContractViolation`` at ``model_validate``,
    so an extraction that cannot be trusted to name a field still hands over to a
    person, exactly as before.
    """
    for field in ("weight_kg", "pcs"):
        cell = payload.get(field)
        if (
            isinstance(cell, dict)
            and cell.get("status") == "stated"
            and _is_nonpositive_number(cell.get("value"))
        ):
            payload[field] = {"status": "invalid", "note": _IMPOSSIBLE_NOTES[field]}

    dims = payload.get("dimensions_in")
    if isinstance(dims, dict) and dims.get("status") == "stated":
        value = dims.get("value")
        if isinstance(value, dict) and any(
            _is_nonpositive_number(value.get(side)) for side in ("length", "width", "height")
        ):
            payload["dimensions_in"] = {
                "status": "invalid",
                "note": _IMPOSSIBLE_NOTES["dimensions_in"],
            }


def _strip_code_fence(content: str) -> str:
    """Unwrap ```json ... ``` if the model wrapped its output in one.

    JSON mode usually prevents this, but not every model honours it perfectly,
    and a fenced-but-otherwise-perfect response is a formatting quirk rather
    than a contract breach. Anything still malformed after unwrapping fails
    loudly in `_parse`.
    """
    text = content.strip()
    if not text.startswith(_JSON_FENCE):
        return text

    without_open = text[len(_JSON_FENCE) :]
    if without_open.lower().startswith("json"):
        without_open = without_open[4:]

    closing = without_open.rfind(_JSON_FENCE)
    if closing != -1:
        without_open = without_open[:closing]

    return without_open.strip()

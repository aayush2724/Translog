# Shipment rules

See the [contributor guide](../CONTRIBUTING.md) for where these rules run.

## Validation

Deterministic, pure, and **never uses a language model**. `validate_shipment()`
takes a `ShipmentRecord` and returns a `ValidationResult` without mutating its
input; calling it twice on an unchanged record returns an equal result. It reports
*every* applicable failure in one pass — it never stops at the first — because a
later phase turns one result into one batched clarification message.

`ValidationResult` carries a tuple of `ValidationIssue`, each with:

| Field | Meaning |
|---|---|
| `rule_id` | stable machine-readable identifier (`ValidationRuleId`) |
| `field` | which shipment field the issue concerns (`FieldName`) |
| `severity` | `MISSING`, `INVALID`, or `WARNING` (`ValidationSeverity`) |
| `message` | human-readable explanation |

with derived views: `is_valid`, `missing_fields`, `invalid_fields`, `warnings`.

Cargo plausibility rules produce `WARNING` findings. They flag combinations
worth checking, such as an implausible weight for the stated dimensions. A
result carrying only warnings is still `is_valid`.

### Required shipment fields

Always required:

| # | Business rule | Rule identifier(s) in code |
|---|---|---|
| 1 | Origin required | `ORIGIN_REQUIRED` |
| 2 | Destination required | `DESTINATION_REQUIRED` |
| 3 | Weight required, and must be a positive number | `WEIGHT_REQUIRED`, `WEIGHT_INVALID` |
| 4 | Dimensions required | `DIMENSIONS_REQUIRED` |
| 5 | Commodity required | `COMMODITY_REQUIRED` |
| 6 | Cargo type required | `CARGO_TYPE_REQUIRED` |
| 7 | Chemical status required | `CHEMICAL_STATUS_REQUIRED` |
| 8 | Pieces required, and must be a positive count | `PCS_REQUIRED`, `PCS_INVALID` |
| 9 | Delivery type required | `DELIVERY_TYPE_REQUIRED` |
| 12 | Shipment date required | `SHIP_DATE_REQUIRED` |

Checked when applicable:

| # | Condition | Then required | Rule identifier |
|---|---|---|---|
| 10 | `is_chemical = true` | MSDS information | `MSDS_REQUIRED_FOR_CHEMICAL` |
| 11 | `delivery_type = DOOR` | Delivery address | `ADDRESS_REQUIRED_FOR_DOOR` |
| 13 | Validator is given a reference date | Shipment date on or after that date | `SHIP_DATE_IN_PAST` |

Two notes on exact semantics as implemented:

- **MSDS means "known", not "true".** `is_chemical = true` with
  `msds_attached = false` is **valid** — the client answered the question. Only
  `msds_attached = None` (never asked) triggers rule 10.
- **There is no `DIMENSIONS_INVALID`.** `CargoDimensions` enforces positive
  length, width and height at construction, so a non-positive dimension cannot
  exist inside a `ShipmentRecord`; it is rejected at the type boundary, and the
  validator only ever sees "present" or "absent".

## Merge behaviour

`merge_shipment(existing, incoming)` folds a new extraction into an existing
record and returns a `MergeResult` — the updated `record`, plus `changed`,
`unchanged` and `conflicts`. Three rules, applied independently per field:

| Existing | Incoming | Result |
|---|---|---|
| missing | present | fill the value → reported in `changed` |
| present | identical | retain the value → reported in `unchanged` |
| present | **different** | **conflict** → reported in `conflicts`; the record is not modified |

A fourth case follows from the first three: if the incoming extraction says
nothing about a field, the existing value carries over untouched and nothing is
reported for it.

**A conflict never silently overwrites.** `FieldConflict` records the `field`,
the `existing_value` and the `new_value`, and the merged record keeps the
existing value unchanged. Retaining is not deciding — the merge makes no claim
that the older value is correct, only that it will not discard data on its own.

The merge function does not resolve conflicts. The workflow can turn an
unresolved conflict into a clarification for the operator to review.

## Rate selection requirement

The dashboard uses the validated shipment date for its rate search.

The current stakeholder requirement, superseding the older reference document's
cheapest-wins example:

1. **Filter for eligibility** — hard rules only, no scoring.
2. **Select the fastest eligible transit time.**
3. **Use total price as the tie-breaker** where transit times are equal.
4. **Apply `carrier_code` as a final deterministic tie-breaker** — not a business
   rule, only a guarantee that two identical offers always produce the same winner.

Encoded as data in `domain/rates/strategy.py` (`FASTEST_ELIGIBLE`), so switching
the business to cheapest-wins is a reordering of keys rather than a code change.

This ordering can produce a counter-intuitive result: the winner may be the
*most expensive* survivor, because filtering runs before ranking and the
cheapest option can be excluded by a hard rule. The operator may still choose
the cheapest eligible rate, or any eligible rate, at the approval gate. Every exclusion carries its
reason, and the review packet shows them — silence there would be
indistinguishable from a bug.

## Unresolved business questions

These block specific future phases. None blocks work that is already done, and
none has been resolved by guessing.

| Question | Status | Blocks |
|---|---|---|
| **WebCargo API transit-time source.** The browser worker reads transit from the search results; the API adapter has no verified source and does not invent one. | Resolved for the browser worker | API adapter only |
| **Carrier eligibility rules and their input data.** The one documented restriction concerns liquid products, but nothing maps a commodity to its physical form. `cargo_is_liquid` is therefore a required argument that is never derived from a commodity name. | Unresolved | Real adapter |
| **Does client rejection loop back to selection?** Built as terminal; the loop edge is specified but not wired. | Unresolved | Client ACCEPT / REJECT |

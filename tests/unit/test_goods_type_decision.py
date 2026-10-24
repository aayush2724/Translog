"""The goods-type decision: General Cargo only when unambiguous, else an
operator hold. Never a silent default. Pure domain logic, no I/O.
"""

from __future__ import annotations

from translog_quote.domain.goods_type import (
    catalog_configured,
    dangerous_goods_declared,
    decide_goods_type,
    effective_catalog,
    record_fingerprint,
)

_LABEL = "0000 - General Cargo"
_SPECIAL = ("battery", "lithium", "fresh", "perishable", "dry ice")


def _decide(
    *,
    commodity: str = "Cotton garments",
    cargo_type: str | None = "general cargo",
    is_chemical: bool | None = False,
    special: tuple[str, ...] = _SPECIAL,
):
    return decide_goods_type(
        commodity=commodity,
        cargo_type=cargo_type,
        is_chemical=is_chemical,
        general_cargo_label=_LABEL,
        special_handling=special,
    )


# --- General Cargo acceptance -----------------------------------------------------


def test_both_live_cases_resolve_to_general_cargo() -> None:
    # The two enquiries that failed live: general/non-haz cargo, not chemical.
    a = _decide(commodity="Cotton garments (general cargo)", cargo_type="general cargo")
    b = _decide(commodity="Auto spare parts", cargo_type="non hazardous")
    assert a.goods_type == _LABEL and a.source == "rule"
    assert b.goods_type == _LABEL and b.source == "rule"


def test_general_cargo_non_hazardous_phrasing_is_accepted() -> None:
    """Item-2 normalisation: '-,()/' flatten to spaces before exact membership."""
    assert _decide(cargo_type="General cargo (non-hazardous)").goods_type == _LABEL
    assert _decide(cargo_type="non-hazardous").goods_type == _LABEL
    assert _decide(cargo_type="Non Hazardous / General Cargo").goods_type == _LABEL


# --- holds (never a silent default) -----------------------------------------------


def test_chemical_true_or_unknown_holds() -> None:
    assert _decide(is_chemical=True).held
    assert _decide(is_chemical=None).held  # None is not good enough


def test_unclear_or_absent_cargo_type_holds() -> None:
    assert _decide(cargo_type=None).held
    assert _decide(cargo_type="").held
    assert _decide(cargo_type="machinery").held


def test_near_miss_cargo_type_is_not_general_cargo() -> None:
    """Exact membership only — no substring/keyword guessing."""
    assert _decide(cargo_type="general cargonx").held
    assert _decide(cargo_type="gen").held
    assert _decide(cargo_type="general").held  # dropped from the accept set
    assert _decide(cargo_type="hazardous general cargo").held


def test_special_handling_word_hit_holds() -> None:
    assert _decide(commodity="lithium battery pack").held
    assert _decide(commodity="assorted dry ice shipment").held


def test_special_handling_is_word_matching_not_substring() -> None:
    """'fresh' hits 'fresh mangoes' but not 'freshly pressed'."""
    assert _decide(commodity="fresh mangoes").held
    assert _decide(commodity="freshly pressed juice concentrate").goods_type == _LABEL


def test_fresh_mangoes_with_fresh_listed_holds() -> None:
    # User case: special word on the commodity holds even when cargo_type is fine.
    assert _decide(
        commodity="Fresh mangoes (non-hazardous)", cargo_type="non hazardous"
    ).held


def test_empty_special_list_still_resolves_unambiguous_general_cargo() -> None:
    # Live case 2026-10-04: General Cargo, not chemical, cotton garments, and no
    # list on the deployment — it held for an operator. It must not.
    decision = _decide(
        commodity="Cotton textile garments (shirts and trousers), packed in cartons",
        cargo_type="General cargo, non-hazardous",
        special=(),
    )
    assert decision.goods_type == _LABEL and decision.source == "rule"


def test_empty_special_list_falls_back_to_the_default_words() -> None:
    assert _decide(commodity="lithium battery pack", special=()).held
    assert _decide(commodity="frozen fish", special=()).held
    assert _decide(commodity="perfume bottles", special=()).held
    assert _decide(is_chemical=None, special=()).held
    assert _decide(cargo_type="machinery", special=()).held


def test_configured_list_replaces_the_default_words() -> None:
    assert _decide(commodity="perfume bottles", special=("battery",)).goods_type == _LABEL
    assert _decide(commodity="spare battery", special=("battery",)).held


# --- catalog helpers --------------------------------------------------------------


def test_effective_catalog_includes_general_cargo_first_and_skips_blanks() -> None:
    assert effective_catalog((), _LABEL) == (_LABEL,)
    assert effective_catalog(("1234 - Machinery",), _LABEL) == (_LABEL, "1234 - Machinery")
    # de-dupes the general-cargo label if the business also listed it
    assert effective_catalog((_LABEL, "9 - X"), _LABEL) == (_LABEL, "9 - X")
    # a blank general-cargo label is never offered; catalog entries still are
    assert effective_catalog(("1234 - Machinery",), "") == ("1234 - Machinery",)
    assert effective_catalog((), "   ") == ()


def test_catalog_configured_is_true_whenever_a_valid_label_exists() -> None:
    # The general-cargo label alone is enough — the effective catalog contains
    # it, so the picker is configured even before the business adds a catalog.
    assert catalog_configured((), _LABEL) is True
    assert catalog_configured(("1234 - Machinery",), _LABEL) is True
    # 'not configured' only when there is nothing valid to offer at all:
    assert catalog_configured((), "") is False
    assert catalog_configured((), "   ") is False
    # a catalog entry alone still configures it, even with a blank label:
    assert catalog_configured(("1234 - Machinery",), "") is True


# --- fingerprint ------------------------------------------------------------------


def test_fingerprint_changes_when_cargo_facts_change() -> None:
    base = record_fingerprint("Auto spare parts", "general cargo", False)
    assert base == record_fingerprint("auto spare parts", "GENERAL CARGO", False)  # normalised
    assert base != record_fingerprint("Auto spare parts", "hazardous", False)
    assert base != record_fingerprint("Cotton garments", "general cargo", False)
    assert base != record_fingerprint("Auto spare parts", "general cargo", True)


# --- a single-option catalog (applied automatically) ------------------------------


def test_only_option_is_the_label_when_nothing_else_is_configured() -> None:
    from translog_quote.domain.goods_type import only_option

    assert only_option((), "0000 - General Cargo") == "0000 - General Cargo"
    assert only_option(("0000 - General Cargo",), "0000 - General Cargo") == "0000 - General Cargo"
    assert only_option(("1234 - Machinery",), "0000 - General Cargo") is None
    assert only_option((), "") is None


def test_hold_reasons_say_why_the_rule_would_hold() -> None:
    from translog_quote.domain.goods_type import hold_reasons

    reasons = hold_reasons(
        commodity="Lithium batteries",
        cargo_type="DG class 9",
        is_chemical=None,
        special_handling=(),
    )
    assert reasons == (
        "the client has not said whether the cargo is a chemical",
        'the cargo type ("DG class 9") is not plainly general cargo',
        "the commodity mentions special handling (lithium)",
    )
    assert (
        hold_reasons(
            commodity="Printed books",
            cargo_type="General Cargo",
            is_chemical=False,
            special_handling=(),
        )
        == ()
    )


# --- dangerous goods declared in the client's own words ---------------------------


def test_the_live_lithium_declaration_is_dangerous_goods() -> None:
    assert dangerous_goods_declared(
        "lithium ion batteries (UN3481, packed with equipment)",
        "dangerous goods, lithium ion batteries packed with equipment, UN3481, Class 9",
    ) == ("UN3481", "dangerous goods", "Class 9")


def test_explicit_dg_wordings_are_recognised() -> None:
    assert dangerous_goods_declared("paint", "hazardous") == ("hazardous",)
    assert dangerous_goods_declared("DG cargo", None) == ("DG",)
    assert dangerous_goods_declared("solvent, hazmat", "class 3") == ("hazmat", "Class 3")
    assert dangerous_goods_declared("resin UN 1866", "IMO") == ("UN1866", "IMO")


def test_non_hazardous_and_plain_cargo_are_not_dangerous_goods() -> None:
    for commodity, cargo_type in (
        ("garments", "General Cargo"),
        ("machine parts", "non-hazardous"),
        ("machine parts", "Non Haz"),
        ("books", "general cargo (non hazardous)"),
        ("lithium batteries", None),  # special handling, held by the rule, not declared DG
        ("first class seats", "general cargo"),
    ):
        assert dangerous_goods_declared(commodity, cargo_type) == (), (commodity, cargo_type)


# --- a word that ends a sentence still counts (2026-10-24 review) ----------------


def test_a_special_handling_word_followed_by_a_full_stop_still_holds() -> None:
    """The commodity "Electronics with lithium." kept its stop and was auto-searched as
    General Cargo; without the stop it held. Sentence punctuation no longer
    hides a word."""
    for commodity in ("Electronics with lithium.", "Mangoes, fresh!", "Dry ice; 5 kg"):
        assert _decide(commodity=commodity).goods_type is None, commodity


def test_a_dangerous_goods_word_ending_a_sentence_is_still_declared() -> None:
    assert dangerous_goods_declared("Dangerous goods.", None) == ("dangerous goods",)
    assert dangerous_goods_declared("Hazmat:", None) == ("hazmat",)
    assert dangerous_goods_declared(None, "Hazardous.") == ("hazardous",)
    assert dangerous_goods_declared("Non hazardous.", None) == ()


def test_the_operator_pick_fingerprint_is_unchanged_by_the_token_fix() -> None:
    """Persisted operator picks are keyed by the fingerprint; it still reads
    the punctuation, so existing picks keep matching their records."""
    assert record_fingerprint("Lithium.", "GC", False) != record_fingerprint("Lithium", "GC", False)

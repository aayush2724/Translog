from datetime import UTC, datetime, timedelta

import pytest

from translog_quote.ops.rollback_floor import SAFETY_MARGIN, rollback_watermark

NOW = datetime(2026, 12, 10, 12, tzinfo=UTC)


def test_the_floor_is_before_the_oldest_held_reply() -> None:
    oldest = NOW - timedelta(days=5)
    got = rollback_watermark(NOW, [NOW - timedelta(days=1), oldest])
    assert got == oldest - SAFETY_MARGIN


def test_a_watermark_already_behind_the_ledger_is_left_alone() -> None:
    early = NOW - timedelta(days=9)
    assert rollback_watermark(early, [NOW - timedelta(days=1)]) == early


def test_an_empty_ledger_needs_no_change() -> None:
    assert rollback_watermark(NOW, []) == NOW


def test_an_unplaceable_record_refuses_instead_of_guessing() -> None:
    with pytest.raises(ValueError, match="rollback floor is unknown"):
        rollback_watermark(NOW, [NOW, None])


def test_an_unset_watermark_stays_unset() -> None:
    assert rollback_watermark(None, [NOW]) is None


def test_ambiguous_records_an_older_release_cannot_see_set_the_floor() -> None:
    from translog_quote.ops.rollback_floor import ambiguous_floor_stamps

    old, mid = NOW - timedelta(days=7), NOW - timedelta(days=3)
    stamps = ambiguous_floor_stamps(
        [
            (old, None),  # waiting for a person
            (mid, "dismissed"),  # an older release has no memory of the dismissal
            (NOW - timedelta(days=20), "attached:f:R1"),  # applied: its thread is durable
            (NOW - timedelta(days=30), "new_enquiry"),
        ]
    )
    assert stamps == [old, mid]
    assert rollback_watermark(NOW, stamps) == old - SAFETY_MARGIN


def test_an_ambiguous_record_with_no_timestamp_refuses_the_floor() -> None:
    from translog_quote.ops.rollback_floor import ambiguous_floor_stamps

    with pytest.raises(ValueError, match="rollback floor is unknown"):
        rollback_watermark(NOW, ambiguous_floor_stamps([(None, None)]))

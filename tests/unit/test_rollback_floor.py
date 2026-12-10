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

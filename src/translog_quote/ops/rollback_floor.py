"""Read-only: the watermark an OLDER release needs so it cannot overlook held replies.

The hotfix lets a mailbox's discovery watermark move past replies that wait behind an
unsent draft, because those replies are recorded in the ``held-replies`` ledger. A release
without the ledger reads only the watermark, so after a rollback it would never list
them again. Before a rollback the owner sets the watermark no later than
:func:`rollback_watermark`; the older release then re-reads those messages itself (it
de-duplicates by message id) and pins behind them exactly as it always did.

This module only computes. It never writes: changing a watermark is an owner action.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

#: The reader looks back this far from the watermark, so the floor sits an hour before
#: the oldest held reply to survive clock skew between Gmail and this host.
SAFETY_MARGIN = timedelta(hours=1)


def rollback_watermark(
    current: datetime | None, held_internal_ts: Iterable[datetime | None]
) -> datetime | None:
    """The latest watermark safe to roll back with; ``None`` means "leave it unset".

    ``held_internal_ts`` is each held reply's Gmail ``internalDate``. A record with no
    timestamp cannot be placed, so no watermark is safe and the caller must refuse:
    that is signalled by raising, never by guessing.
    """
    stamps: list[datetime] = []
    for stamp in held_internal_ts:
        if stamp is None:
            raise ValueError("a held reply has no internal_ts; the rollback floor is unknown")
        stamps.append(stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC))
    if not stamps:
        return current
    floor = min(stamps) - SAFETY_MARGIN
    if current is None:
        return None
    return min(current if current.tzinfo else current.replace(tzinfo=UTC), floor)


def ambiguous_floor_stamps(
    records: Iterable[tuple[datetime | None, str | None]],
) -> list[datetime | None]:
    """Timestamps of ambiguous-message records an older release could overlook.

    ``records`` is ``(internal_ts, resolution)`` per record of the ``ambiguous-messages``
    hash. An older release never reads that hash, so it relies on the watermark alone.
    A message still waiting for a person (``None``), dismissed, or in any state this
    release cannot prove was applied is re-read by the older release from the floor.
    One attached or started as a new enquiry is applied before it is recorded, so its
    durable thread already tells the older release it was handled. A crash between
    applying and recording leaves ``None``, which is included: conservative, never lost.
    """
    return [
        stamp for stamp, resolution in records if resolution is None or resolution == "dismissed"
    ]

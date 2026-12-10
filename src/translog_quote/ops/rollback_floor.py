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

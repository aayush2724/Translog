"""Where M5-S3 reviewers read shadow records and file verdicts.

Read-and-label only: nothing read or written through this port routes, counts, drafts,
approves or sends. Every method raises on a store failure; the web layer turns that
into a fixed "unavailable" answer and never copies the store's message anywhere.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord
    from translog_quote.domain.conversation.intent_shadow_review import (
        ReviewPage,
        ShadowVerdict,
        StoredRecord,
    )


class ShadowReviewStore(Protocol):
    """The shadow records and verdicts of ONE account."""

    def page(self, day: str, cursor: str | None, limit: int, reviewer: str) -> ReviewPage: ...

    def records(self, day: str, cap: int) -> tuple[tuple[StoredRecord, ...], bool]:
        """Up to ``cap`` newest records of the day, and whether more were left unread."""
        ...

    def record(self, day: str, digest: str) -> IntentShadowRecord | None: ...

    def add_verdict(self, verdict: ShadowVerdict) -> bool:
        """File the verdict. ``False`` when this reviewer already judged this record."""
        ...

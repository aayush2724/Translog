"""Mailbox change feed: a prototype (plan §14.2, decided in M4).

``users.history.list`` from a cursor in ``ci:meta`` reports every message added
to the mailbox since the cursor, Sent and Inbox, in one call per check. If it
works in production it replaces most per-thread Sent checks. Nothing in the
desk calls this module yet: M4 measures it and decides.

On a 404 (Gmail no longer holds that history) or a page bound, the cursor is
dropped and ``None`` is returned: the caller uses the bounded per-thread check
and seeds a new cursor from the mailbox profile.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from translog_quote.ports.conversation_source import MailboxChangeFeed


def seed_cursor(store: Any, history_id: str) -> None:
    """Start the feed at the mailbox's current ``historyId``."""
    if not history_id.isdecimal():
        return
    store.set_ci_meta({**(store.ci_meta() or {}), "history_cursor": history_id})


def read_changes(store: Any, feed: MailboxChangeFeed) -> tuple[str, ...] | None:
    """Gmail ids added since the stored cursor, advancing it; ``None`` means
    fall back to the per-thread check (no cursor, expired or paged out)."""
    meta = store.ci_meta() or {}
    cursor = str(meta.get("history_cursor", ""))
    if not cursor:
        return None
    changes = feed.history_changes(cursor)
    if changes is None or changes.truncated:
        store.set_ci_meta({k: v for k, v in meta.items() if k != "history_cursor"})
        return None
    if changes.history_id != cursor:
        store.set_ci_meta({**meta, "history_cursor": changes.history_id})
    return changes.added

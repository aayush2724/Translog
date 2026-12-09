"""One business projection for the desk's KPIs (plan §15.1, §15.2, M4).

``business_view(facts, row)`` is the single source for business status, owner
and KPI tile. With a ``ci:status`` row it reads the row and nothing else. With
none it uses the §10.1 legacy derivation, the one function allowed to read
``manual_review_notes`` (K-5). Pure: no store, mailbox or clock.

``kpis(views, ...)`` aggregates views into the §15.2 tiles. Tiles are exclusive,
so the K-1 conservation identity holds by construction. Every count is the
length of the list it opens (K-2). One enquiry seen in several mailboxes, or
continued by a reopen successor, counts once (K-3, §10.6). Counts are a function
of the inputs only (K-4).

While the engine is off, the desk does not render these tiles (owner decision,
2026-12-09). Its existing labels and counts are unchanged. This module is built
and tested in M4 and shown from M5.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from translog_quote.domain.conversation.status import (
    BusinessStatus,
    ConversationStatus,
    Owner,
    derive_legacy_status,
)
from translog_quote.domain.conversation.successor import is_reopen_successor, root_of

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

    from translog_quote.domain.conversation.decision import DecisionRecord
    from translog_quote.domain.workflow import RequestState

Freight = Literal["air", "sea", "domestic"]

#: The exclusive tiles of Received (K-1), in representative-priority order:
#: when one enquiry has several rows (mailboxes), the most actionable wins.
RECEIVED_TILES: tuple[str, ...] = (
    "needs_action",
    "awaiting_customer",
    "won",
    "lost",
    "closed_without_quotation",
    "other_closed",
)
#: Outside Received, and disjoint from it.
OUTSIDE_TILES: tuple[str, ...] = ("excluded", "linked")
TILES = RECEIVED_TILES + OUTSIDE_TILES


@dataclass(frozen=True)
class RequestFacts:
    """What the projection needs from a desk request. No message text, and the
    notes are read only by the legacy derivation."""

    request_id: str
    state: RequestState
    account_id: str = ""
    legacy_reconciliation: str | None = None
    notes: tuple[str, ...] = ()
    #: The first customer message's time (the Received window, §15.2).
    received_at: datetime | None = None
    freight: Freight = "air"
    #: A split parent counts zero; its children count once each (K-1).
    split_parent: bool = False


@dataclass(frozen=True)
class BusinessView:
    request_id: str
    account_id: str
    status: BusinessStatus
    owner: Owner
    tile: str
    #: Identity the KPIs count by (§10.6): one per enquiry, across mailboxes
    #: and reopen successors.
    count_key: str
    counted: bool
    freight: Freight
    received_at: datetime | None
    #: "ci" when a status row was read, "legacy" when derived.
    source: Literal["ci", "legacy"]
    category: str | None = None


def base_id(request_id: str) -> str:
    """The account-independent id (``account-b:R-1`` → ``R-1``)."""
    return request_id.split(":", 1)[-1]


def tile_of(status: BusinessStatus, owner: Owner) -> str:
    """The one tile a status belongs to (§15.2). "Needs our action" is checked
    first: ACCEPTED or AWAITING with owner us is ours to act on (R-VIS-3)."""
    if status is BusinessStatus.EXCLUDED:
        return "excluded"
    if status is BusinessStatus.LINKED:
        return "linked"
    if owner == "us" or status in {
        BusinessStatus.NEW,
        BusinessStatus.OPEN,
        BusinessStatus.NEEDS_REVIEW,
    }:
        return "needs_action"
    if status in {BusinessStatus.AWAITING_CUSTOMER, BusinessStatus.QUOTED}:
        return "awaiting_customer"
    if status is BusinessStatus.ACCEPTED:
        return "won"
    if status in {BusinessStatus.DECLINED, BusinessStatus.CANCELLED}:
        return "lost"
    if status is BusinessStatus.CLOSED_WITHOUT_QUOTATION:
        return "closed_without_quotation"
    return "other_closed"


def business_view(facts: RequestFacts, row: ConversationStatus | None) -> BusinessView:
    if row is not None:
        status, owner, source = row.status, row.owner, "ci"
        freight: Freight = row.out_of_scope_mode or facts.freight
        identity = row.count_identity
        split_parent = facts.split_parent or row.multi_shipment
    else:
        status, owner = derive_legacy_status(facts.state, facts.legacy_reconciliation, facts.notes)
        source, freight, identity, split_parent = "legacy", facts.freight, "", facts.split_parent
    tile = tile_of(status, owner)
    successor = is_reopen_successor(base_id(facts.request_id))
    # A successor is the same business as its original (§10.6) unless a
    # decision gave it its own count identity.
    count_key = identity or root_of(base_id(facts.request_id))
    counted = (
        tile not in OUTSIDE_TILES
        and not split_parent
        and (not successor or bool(identity and identity != root_of(base_id(facts.request_id))))
    )
    return BusinessView(
        request_id=facts.request_id,
        account_id=facts.account_id,
        status=status,
        owner=owner,
        tile=tile,
        count_key=count_key,
        counted=counted,
        freight=freight,
        received_at=facts.received_at,
        source=source,  # type: ignore[arg-type]
        category=facts.legacy_reconciliation if tile == "excluded" else None,
    )


@dataclass(frozen=True)
class Kpis:
    """Each tile's list; a count is always ``len`` of its list (K-2)."""

    lists: dict[str, tuple[str, ...]]
    received: tuple[str, ...]
    by_freight: dict[str, dict[str, int]] = field(default_factory=dict)
    excluded_by_category: dict[str, int] = field(default_factory=dict)
    quoted: tuple[str, ...] = ()

    def count(self, tile: str) -> int:
        return len(self.lists.get(tile, ()))


def _in_window(at: datetime | None, since: datetime | None, until: datetime | None) -> bool:
    if since is None and until is None:
        return True
    if at is None:
        return False
    return (since is None or at >= since) and (until is None or at < until)


def kpis(
    views: Iterable[BusinessView],
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    decisions: Iterable[DecisionRecord] = (),
) -> Kpis:
    """The §15.2 tiles over the views whose enquiry arrived in the window.

    One representative per ``count_key`` (K-3): the most actionable tile, then
    the smallest request id, so the choice is deterministic. Excluded and
    linked rows are listed per row (they are not enquiries).
    """
    reps: dict[str, BusinessView] = {}
    outside: dict[str, list[str]] = {t: [] for t in OUTSIDE_TILES}
    excluded: dict[str, int] = {}
    for view in views:
        if not _in_window(view.received_at, since, until):
            continue
        if view.tile in OUTSIDE_TILES:
            outside[view.tile].append(view.request_id)
            if view.tile == "excluded":
                category = view.category or "unspecified"
                excluded[category] = excluded.get(category, 0) + 1
            continue
        if not view.counted:
            continue
        current = reps.get(view.count_key)
        rank = (RECEIVED_TILES.index(view.tile), view.request_id)
        if current is None or rank < (RECEIVED_TILES.index(current.tile), current.request_id):
            reps[view.count_key] = view
    lists: dict[str, tuple[str, ...]] = {
        tile: tuple(sorted(v.request_id for v in reps.values() if v.tile == tile))
        for tile in RECEIVED_TILES
    }
    for tile in OUTSIDE_TILES:
        lists[tile] = tuple(sorted(outside[tile]))
    by_freight: dict[str, dict[str, int]] = {}
    for view in reps.values():
        split = by_freight.setdefault(view.tile, {"air": 0, "sea": 0, "domestic": 0})
        split[view.freight] += 1
    received_keys = {v.count_key: v.request_id for v in reps.values()}
    quoted = sorted(
        {
            received_keys[root_of(base_id(d.request_id))]
            for d in decisions
            if d.to_status is BusinessStatus.QUOTED
            and d.level in ("auto", "human")
            and root_of(base_id(d.request_id)) in received_keys
        }
        | {v.request_id for v in reps.values() if v.status is BusinessStatus.QUOTED}
    )
    return Kpis(
        lists=lists,
        received=tuple(sorted(v.request_id for v in reps.values())),
        by_freight=by_freight,
        excluded_by_category=excluded,
        quoted=tuple(quoted),
    )

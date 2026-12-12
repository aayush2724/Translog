"""M4 §15: the business projection and the KPI invariants K-1 to K-5.

Property tests use seeded random desks (no new dependency): each seed builds
requests across mailboxes, with successors, split parents, legacy
reconciliations, manual-review notes and optional ``ci:status`` rows.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

import pytest

from translog_quote.domain.conversation.business_view import (
    OUTSIDE_TILES,
    RECEIVED_TILES,
    TILES,
    RequestFacts,
    business_view,
    kpis,
    tile_of,
)
from translog_quote.domain.conversation.decision import DecisionRecord
from translog_quote.domain.conversation.status import (
    BusinessStatus,
    ConversationStatus,
    derive_legacy_status,
)
from translog_quote.domain.conversation.successor import successor_id
from translog_quote.domain.workflow import RequestState

T0 = datetime(2026, 11, 1, tzinfo=UTC)
NOTES = (
    "Quotation intent or original conversation requires review: held",
    "Client asked for a call",
    "",
)
KINDS = (None, None, None, "non_quotation", "followup", "manual_quotation", "completed")
OWNERS = ("us", "customer", "none", "unknown")


def _desk(seed: int) -> list[tuple[RequestFacts, ConversationStatus | None]]:
    rng = random.Random(seed)
    desk: list[tuple[RequestFacts, ConversationStatus | None]] = []
    for n in range(rng.randint(1, 40)):
        base = f"R-{n}"
        if rng.random() < 0.2:
            base = successor_id(base, rng.randint(1, 2))
        for slot in rng.sample(("account-a", "account-b", "account-c"), rng.randint(1, 3)):
            facts = RequestFacts(
                request_id=f"{slot}:{base}",
                account_id=slot,
                state=rng.choice(list(RequestState)),
                legacy_reconciliation=rng.choice(KINDS),
                notes=tuple(rng.sample(NOTES, rng.randint(0, 2))),
                received_at=T0 + timedelta(hours=rng.randint(0, 24 * 30)),
                freight=rng.choice(("air", "air", "sea", "domestic")),
                split_parent=rng.random() < 0.05,
            )
            row = None
            if rng.random() < 0.5:
                row = ConversationStatus(
                    request_id=facts.request_id,
                    status=rng.choice(list(BusinessStatus)),
                    owner=rng.choice(OWNERS),  # type: ignore[arg-type]
                    count_identity=rng.choice(("", "", f"new-{n}")),
                )
            desk.append((facts, row))
    return desk


SEEDS = range(200)


@pytest.mark.parametrize("seed", SEEDS)
def test_k1_received_is_conserved_and_disjoint_from_excluded_and_linked(seed: int) -> None:
    views = [business_view(f, r) for f, r in _desk(seed)]
    result = kpis(views)
    assert sum(result.count(t) for t in RECEIVED_TILES) == len(result.received)
    received = set(result.received)
    for tile in OUTSIDE_TILES:
        assert received.isdisjoint(result.lists[tile]), tile
    for tile in RECEIVED_TILES:  # tiles are exclusive
        for other in RECEIVED_TILES:
            if tile != other:
                assert set(result.lists[tile]).isdisjoint(result.lists[other])


@pytest.mark.parametrize("seed", SEEDS)
def test_k2_every_tile_count_is_the_length_of_its_list(seed: int) -> None:
    result = kpis([business_view(f, r) for f, r in _desk(seed)])
    for tile in TILES:
        assert result.count(tile) == len(result.lists[tile])
    for tile, split in result.by_freight.items():
        assert sum(split.values()) == result.count(tile)


@pytest.mark.parametrize("seed", SEEDS)
def test_k3_one_enquiry_counts_once_across_mailboxes(seed: int) -> None:
    views = [business_view(f, r) for f, r in _desk(seed)]
    result = kpis(views)
    keys = [next(v.count_key for v in views if v.request_id == rid) for rid in result.received]
    assert len(keys) == len(set(keys))
    # Adding the same enquiry in a further mailbox never changes Received.
    copies = [
        business_view(
            RequestFacts(
                request_id="account-z:" + f.request_id.split(":", 1)[1],
                account_id="account-z",
                state=f.state,
                legacy_reconciliation=f.legacy_reconciliation,
                notes=f.notes,
                received_at=f.received_at,
                freight=f.freight,
                split_parent=f.split_parent,
            ),
            r,
        )
        for f, r in _desk(seed)
    ]
    assert len(kpis(views + copies).received) == len(result.received)


@pytest.mark.parametrize("seed", SEEDS)
def test_k4_counts_are_a_function_of_storage_only(seed: int) -> None:
    """Recomputed from the same stored facts and rows ("after a restart"),
    in any order, the numbers are identical."""
    desk = _desk(seed)
    first = kpis([business_view(f, r) for f, r in desk])
    shuffled = list(desk)
    random.Random(seed + 1).shuffle(shuffled)
    again = kpis([business_view(f, r) for f, r in shuffled])
    assert again == first


@pytest.mark.parametrize("seed", SEEDS)
def test_k5_no_kpi_depends_on_notes_once_a_row_exists(seed: int) -> None:
    desk = _desk(seed)
    rowed = [(f, r) for f, r in desk if r is not None]
    base = kpis([business_view(f, r) for f, r in rowed])
    rewritten = [
        (
            RequestFacts(
                request_id=f.request_id,
                account_id=f.account_id,
                state=f.state,
                legacy_reconciliation=f.legacy_reconciliation,
                notes=("Quotation intent or original conversation requires review: x",),
                received_at=f.received_at,
                freight=f.freight,
                split_parent=f.split_parent,
            ),
            r,
        )
        for f, r in rowed
    ]
    assert kpis([business_view(f, r) for f, r in rewritten]) == base


def test_k5_without_a_row_notes_are_read_only_by_the_legacy_derivation() -> None:
    """Notes change a legacy view only where §10.1 says so: MANUAL_REVIEW."""
    for state in RequestState:
        plain = business_view(RequestFacts("r", state), None)
        noted = business_view(
            RequestFacts(
                "r",
                state,
                notes=("Quotation intent or original conversation requires review: x",),
            ),
            None,
        )
        if state is not RequestState.MANUAL_REVIEW:
            assert noted == plain, state


@pytest.mark.parametrize("state", list(RequestState))
@pytest.mark.parametrize("kind", KINDS[2:] + (None,))
def test_the_legacy_view_is_the_derivation_table(state: RequestState, kind: str | None) -> None:
    view = business_view(RequestFacts("r", state, legacy_reconciliation=kind), None)
    status, owner = derive_legacy_status(state, kind, ())
    assert (view.status, view.owner, view.source) == (status, owner, "legacy")
    assert view.tile == tile_of(status, owner)


def test_a_row_wins_over_the_workflow_state() -> None:
    row = ConversationStatus(request_id="r", status=BusinessStatus.ACCEPTED, owner="none")
    view = business_view(RequestFacts("r", RequestState.RECEIVED), row)
    assert (view.status, view.tile, view.source) == (BusinessStatus.ACCEPTED, "won", "ci")


def test_ours_to_act_on_is_never_hidden() -> None:
    """R-VIS-3: anything with owner us is under Needs our action."""
    for status in BusinessStatus:
        if status not in {BusinessStatus.EXCLUDED, BusinessStatus.LINKED}:
            assert tile_of(status, "us") == "needs_action", status


def test_successors_and_split_parents_follow_the_counting_rules() -> None:
    original = business_view(RequestFacts("a:R-1", RequestState.QUOTATION_SENT), None)
    successor = business_view(
        RequestFacts(f"a:{successor_id('R-1', 1)}", RequestState.RECEIVED), None
    )
    parent = business_view(RequestFacts("a:R-2", RequestState.RECEIVED, split_parent=True), None)
    assert original.counted and not successor.counted and not parent.counted
    new_business = business_view(
        RequestFacts(f"a:{successor_id('R-1', 1)}", RequestState.RECEIVED),
        ConversationStatus(request_id="x", status=BusinessStatus.NEW, count_identity="R-1/new"),
    )
    assert new_business.counted
    result = kpis([original, successor, parent, new_business])
    assert len(result.received) == 2


def test_the_window_and_the_quoted_history() -> None:
    inside = business_view(
        RequestFacts("a:R-1", RequestState.DECLINED, received_at=T0 + timedelta(days=1)), None
    )
    outside = business_view(
        RequestFacts("a:R-2", RequestState.RECEIVED, received_at=T0 - timedelta(days=1)), None
    )
    quoted_then_lost = DecisionRecord(
        decision_id="d1",
        request_id="a:R-1",
        level="human",
        to_status=BusinessStatus.QUOTED,
        at=T0,
        by="Ada",
        note="Quoted by phone.",
    )
    result = kpis(
        [inside, outside], since=T0, until=T0 + timedelta(days=7), decisions=[quoted_then_lost]
    )
    assert result.received == ("a:R-1",)
    assert result.lists["lost"] == ("a:R-1",)
    assert result.quoted == ("a:R-1",)  # from history, not the current status


def test_excluded_rows_are_listed_by_category_and_not_received() -> None:
    views = [
        business_view(
            RequestFacts(f"a:R-{n}", RequestState.RECEIVED, legacy_reconciliation="non_quotation"),
            None,
        )
        for n in range(3)
    ]
    result = kpis(views)
    assert result.received == () and result.count("excluded") == 3
    assert result.excluded_by_category == {"non_quotation": 3}

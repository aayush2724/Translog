"""The Pending tile and the Pending list count by one rule (production discrepancy).

Production showed Received 293 = Pending 272 + Quotes sent 6 + Closed 15, while
the Pending section header said 299. The tiles count ``counts_as_enquiry``
(one copy per enquiry across mailboxes). The section counted every listed row,
which also included (a) correspondence held for a person to confirm intent,
listed but deliberately uncounted, and (b) other mailboxes' copies of an
enquiry the tiles count once. Those 27 rows are now listed in their own
"Needs confirmation" group, or noted as copies, and the Pending count is the
tile's count.

Also fixed here: on the all-mailbox desk the first copy of an email used to
claim its base id even when that copy was not itself counted, so a genuine copy
in a later mailbox was never counted at all.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.unit.test_multi_account_session import _live_request, _multi_settings
from tests.unit.test_multi_account_session import offline_builders as offline_builders  # noqa: F401  (autouse fixture)

from translog_quote.domain.conversation.reconciliation import Reconciliation
from translog_quote.domain.shipment import ShipmentRecord
from translog_quote.domain.workflow import RequestState
from translog_quote.interface.web import live_serialize
from translog_quote.interface.web.live_serialize import ArchiveQuery
from translog_quote.interface.web.multi_account_session import MultiAccountSession
from translog_quote.pipeline.audit import AuditEvent, AuditEventType

HOLD = "Quotation intent or original conversation requires review: attachments not read."
AUG = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)
SEP = datetime(2026, 9, 10, 9, 0, tzinfo=UTC)


def _enquiry(request_id: str, state: RequestState = RequestState.EXTRACTED) -> Any:
    request = _live_request(request_id)
    request.record = request.record.model_copy(update={"origin": "BOM", "destination": "FRA"})
    request.state = state
    return request


def _hold(request_id: str) -> Any:
    request = _live_request(request_id)
    request.state = RequestState.MANUAL_REVIEW
    request.manual_review_notes = (HOLD,)
    return request


def _desk(tmp_path: Path) -> MultiAccountSession:
    desk = MultiAccountSession.build(_multi_settings(tmp_path, ("a", True), ("b", True)))
    for sess in desk.sessions.values():
        sess.requests.clear()
    return desk


def _put(desk: MultiAccountSession, account: str, request: Any, at: datetime = SEP) -> None:
    sess = desk.sessions[account]
    sess.requests[request.request_id] = request
    sess.audit.record(
        AuditEvent(
            request_id=request.request_id,
            event=AuditEventType.EMAIL_RECEIVED,
            at=at,
            detail={"message_id": f"<{request.request_id}>"},
        )
    )


def _pending_list_count(rows: list[Any], *, one_mailbox: bool) -> int:
    """What the page's Pending header shows (live.js tallyPending)."""
    return sum(1 for r in rows if r["counted"] and (one_mailbox or not r["duplicate_of"]))


def _populated(tmp_path: Path) -> MultiAccountSession:
    desk = _desk(tmp_path)
    for n in range(4):
        _put(desk, "a", _enquiry(f"a:R-P{n}"))
    _put(desk, "b", _enquiry("b:R-P9"))
    _put(desk, "b", _enquiry("b:R-P0"))  # the same email as a:R-P0, in mailbox b
    for n in range(3):
        _put(desk, "a", _hold(f"a:R-H{n}"))
    _put(desk, "b", _hold("b:R-H9"))
    successor = _enquiry("a:R-Q~r1", RequestState.MANUAL_REVIEW)
    successor.manual_review_notes = (HOLD.replace("attachments not read", "reopened"),)
    _put(desk, "a", successor)
    quoted = _enquiry("a:R-Q", RequestState.QUOTATION_SENT)
    _put(desk, "a", quoted, AUG)
    _put(desk, "b", _enquiry("b:R-C", RequestState.CLOSED_NO_RATES), AUG)
    return desk


def test_the_pending_tile_and_the_pending_list_agree(tmp_path: Path) -> None:
    desk = _populated(tmp_path)
    snap = live_serialize.snapshot(desk)
    counts, rows = snap["counts"], snap["requests"]

    assert counts["received"] == counts["pending"] + counts["quoted"] + counts["closed"]
    assert (counts["pending"], counts["quoted"], counts["closed"]) == (5, 1, 1)
    assert _pending_list_count(rows, one_mailbox=False) == counts["pending"]

    uncertain = sorted(r["request_id"] for r in rows if r["uncertain"])
    assert uncertain == ["a:R-H0", "a:R-H1", "a:R-H2", "a:R-Q~r1", "b:R-H9"]
    assert not any(r["counted"] and r["uncertain"] for r in rows), "one group per row"
    listed = [r for r in rows if r["counted"] or r["uncertain"]]
    assert len(listed) == len(rows), "nothing on the desk is hidden"
    # The reproduction of the production shape: listed = tile + uncounted rows.
    extra = len(listed) - counts["pending"]
    assert extra == len(uncertain) + sum(1 for r in rows if r["duplicate_of"])
    [copy] = [r for r in rows if r["duplicate_of"]]
    assert (copy["request_id"], copy["duplicate_of"]) == ("b:R-P0", "a:R-P0")


def test_a_copy_that_is_not_an_enquiry_never_takes_a_genuine_copys_place(
    tmp_path: Path,
) -> None:
    desk = _desk(tmp_path)
    _put(desk, "a", _hold("a:R-SAME"))  # mailbox a held the email for review
    _put(desk, "b", _enquiry("b:R-SAME"))  # mailbox b read it as an enquiry

    snap = live_serialize.snapshot(desk)
    assert snap["counts"]["received"] == 1, "before the fix: 0"
    assert snap["counts"]["pending"] == 1
    assert _pending_list_count(snap["requests"], one_mailbox=False) == 1


@pytest.mark.parametrize("account", ["a", "b"])
def test_one_mailbox_counts_agree_with_its_list_and_its_total(tmp_path: Path, account: str) -> None:
    desk = _populated(tmp_path)
    snap = live_serialize.snapshot(desk, account_filter=account)
    summary = live_serialize.admin_mailboxes_summary(desk)
    [mailbox] = [m for m in summary["mailboxes"] if m["account"] == account]

    assert snap["counts"]["pending"] == mailbox["pending"]
    assert _pending_list_count(snap["requests"], one_mailbox=True) == mailbox["pending"]
    completed = live_serialize.archive(desk, ArchiveQuery(stage="completed", account=account))
    assert completed["total"] == mailbox["completed"]
    assert completed["total"] == snap["counts"]["quoted"] + snap["counts"]["closed"]


def test_the_archive_lists_what_the_completed_tiles_count_by_date(tmp_path: Path) -> None:
    desk = _populated(tmp_path)
    settled_hold = _hold("a:R-HOLD-DONE")
    settled_hold.state = RequestState.RESOLVED
    _put(desk, "a", settled_hold, AUG)  # uncertain correspondence, closed by a person
    counts = live_serialize.snapshot(desk)["counts"]

    for bucket in ("quoted", "closed"):
        found = live_serialize.archive(desk, ArchiveQuery(bucket=bucket))
        assert found["total"] == counts[bucket], bucket
    august = live_serialize.archive(
        desk,
        ArchiveQuery(
            stage="completed", since=AUG - timedelta(days=1), until=AUG + timedelta(days=1)
        ),
    )
    assert sorted(r["request_id"] for r in august["items"]) == ["a:R-Q", "b:R-C"]
    september = live_serialize.archive(
        desk, ArchiveQuery(stage="completed", since=SEP - timedelta(days=1))
    )
    assert september["total"] == 0
    found = live_serialize.archive(desk, ArchiveQuery(text="a:R-HOLD-DONE"))
    assert [r["request_id"] for r in found["items"]] == ["a:R-HOLD-DONE"], "findable by reference"


def test_a_settled_reopened_successor_stays_in_the_completed_archive(tmp_path: Path) -> None:
    """M2-A keeps successors findable in Completed (they are never counted, so
    the archive may list more than the tiles; that is outside this fix)."""
    desk = _desk(tmp_path)
    _put(desk, "a", _enquiry("a:R-Q", RequestState.QUOTATION_SENT))
    successor = _hold("a:R-Q~r1")
    successor.state = RequestState.RESOLVED
    _put(desk, "a", successor)

    counts = live_serialize.snapshot(desk)["counts"]
    assert counts["quoted"] + counts["closed"] == 1
    archive = live_serialize.archive(desk, ArchiveQuery(stage="completed"))
    assert sorted(r["request_id"] for r in archive["items"]) == ["a:R-Q", "a:R-Q~r1"]


def _reconciliation(kind: str) -> Reconciliation:
    quoted = kind in {"manual_quotation", "completed"}
    return Reconciliation(
        kind=kind,  # type: ignore[arg-type]
        by="Reviewer",
        at=SEP,
        note="reviewed",
        evidence_ids=("<m@x>",),
        canonical_request_id="R-ORIGINAL" if kind == "followup" else None,
        employee_response="Rate attached." if quoted else None,
    )


@pytest.mark.parametrize("state", list(RequestState))
@pytest.mark.parametrize(
    "kind", [None, "non_quotation", "followup", "manual_quotation", "completed"]
)
@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("successor", [False, True])
def test_every_row_the_pending_list_showed_is_still_shown_exactly_once(
    state: RequestState, kind: str | None, held: bool, successor: bool
) -> None:
    request = _enquiry("R-1~r1" if successor else "R-1", state)
    if kind is not None:
        request.reconciliation = _reconciliation(kind)
    if held:
        request.manual_review_notes = (HOLD,)
    counted = live_serialize.counts_as_enquiry(request)
    uncertain = live_serialize.uncertain_correspondence(request)
    previously_listed = request.looks_like_an_enquiry or held
    assert not (counted and uncertain)
    assert (counted or uncertain) == previously_listed


def test_an_empty_record_hold_is_still_a_hold() -> None:
    request = _live_request("R-1")
    request.record = ShipmentRecord(request_id="R-1", source=request.record.source)
    request.manual_review_notes = (HOLD,)
    assert live_serialize.uncertain_correspondence(request)
    assert not live_serialize.counts_as_enquiry(request)


def _marked(request_id: str) -> Any:
    from translog_quote.domain.conversation.successor import MARKED_UNRESOLVED_PREFIX

    request = _enquiry(request_id, RequestState.MANUAL_REVIEW)
    request.manual_review_notes = (MARKED_UNRESOLVED_PREFIX + "A. Operator: disputed.",)
    return request


@pytest.mark.parametrize("reopened_in", ["a", "b"])
def test_a_person_reopened_copy_moves_the_one_count_to_pending(
    tmp_path: Path, reopened_in: str
) -> None:
    desk = _desk(tmp_path)
    for account in ("a", "b"):
        quoted = _enquiry(f"{account}:R-X", RequestState.QUOTATION_SENT)
        _put(desk, account, quoted, AUG)
    _put(desk, reopened_in, _marked(f"{reopened_in}:R-X~r1"))

    snap = live_serialize.snapshot(desk)
    counts = snap["counts"]
    assert (counts["received"], counts["pending"], counts["quoted"]) == (1, 1, 0)
    assert _pending_list_count(snap["requests"], one_mailbox=False) == 1

    for account in ("a", "b"):
        own = live_serialize.snapshot(desk, account_filter=account)
        [mailbox] = [
            m
            for m in live_serialize.admin_mailboxes_summary(desk)["mailboxes"]
            if m["account"] == account
        ]
        expected = (1, 0) if account == reopened_in else (0, 1)
        assert (own["counts"]["pending"], own["counts"]["quoted"]) == expected
        assert (mailbox["pending"], mailbox["completed"]) == expected
        assert _pending_list_count(own["requests"], one_mailbox=True) == expected[0]

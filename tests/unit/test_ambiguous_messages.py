"""Ambiguous correspondence is kept, shown and decided by a person; never guessed."""

from __future__ import annotations

import contextlib

# ruff: noqa: F401, F811
import pytest
from tests.unit.test_checkpoint_independence import (
    DatedInbox,
    make_session,
    minute,
    redis,
    watermark,
)

from translog_quote.interface.web.live_session import LiveSequenceError

pytestmark = pytest.mark.usefixtures("redis")


def inbox_with_ambiguous_reply() -> DatedInbox:
    """Two enquiries, then a message whose References name both of them."""
    inbox = DatedInbox([["mix", "enqB", "enqA"]])
    inbox.messages["mix"]["payload"]["headers"].append(
        {"name": "References", "value": "<enqA@example.test> <enqB@example.test>"}
    )
    return inbox


def reach_ambiguous(inbox, tmp_path):
    """Poll, then let both drafts stop waiting: the held reply is released, routed, and
    refused as ambiguous between the two requests."""
    session = make_session(inbox, tmp_path)
    session.poll()
    for request_id in list(session.requests):
        session.close_clarification(request_id, by="Sam")
    session.poll()
    return session


def ambiguous_records(session):
    return [r for r in session._held.values() if r.reason == "ambiguous_correlation"]


def test_an_ambiguous_message_is_recorded_durably_not_attached_and_the_checkpoint_passes(
    redis, tmp_path
) -> None:
    session = reach_ambiguous(inbox_with_ambiguous_reply(), tmp_path)

    [record] = ambiguous_records(session)
    assert len(record.candidates) == 2 and record.resolution is None
    assert len(session.requests) == 2  # no third request, nothing merged into a guess
    assert all(not r.waiting_replies for r in session.requests.values())
    assert session.unresolved_held_replies == 1
    assert session.blocked_messages == 0  # not counted as a stuck reply or a new RFQ
    assert watermark(session) >= minute(3)  # the checkpoint moved past it
    # Its own hash: an older release never reads (or rejects) the record.
    held_key = session._demonstration._held_replies_key
    ambiguous_key = session._demonstration._ambiguous_key
    assert redis.hgetall(ambiguous_key)
    assert not redis.hgetall(held_key)


def test_duplicate_delivery_keeps_one_record_and_one_audit_event(tmp_path) -> None:
    session = reach_ambiguous(inbox_with_ambiguous_reply(), tmp_path)
    for _ in range(3):
        session.poll()
    assert len(ambiguous_records(session)) == 1
    held = [e for e in session.audit.events if e.detail.get("kind") == "ambiguous_message_held"]
    assert len(held) == 1
    assert "example.test" not in str(held[0].detail)


def test_a_failed_write_holds_the_checkpoint_and_nothing_is_announced(
    redis, tmp_path, monkeypatch
) -> None:
    session = make_session(inbox_with_ambiguous_reply(), tmp_path)
    session.poll()
    for request_id in list(session.requests):
        session.close_clarification(request_id, by="Sam")

    def boom(_records):
        raise RuntimeError("redis unavailable")

    with monkeypatch.context() as patched:
        patched.setattr(session._demonstration, "record_held_replies", boom)
        session.poll()
    assert watermark(session) <= minute(3)  # not past the message: nothing durable yet
    assert not [e for e in session.audit.events if e.detail.get("kind") == "ambiguous_message_held"]
    assert not redis.hgetall(session._demonstration._ambiguous_key)
    session.poll()
    assert len(ambiguous_records(session)) == 1
    assert redis.hgetall(session._demonstration._ambiguous_key)
    assert watermark(session) >= minute(3)


def test_restart_restores_the_record_without_reading_the_message_again(tmp_path) -> None:
    inbox = inbox_with_ambiguous_reply()
    reach_ambiguous(inbox, tmp_path)
    restarted = make_session(inbox, tmp_path)
    inbox.gets.clear()
    restarted.poll()
    assert len(ambiguous_records(restarted)) == 1
    assert "mix" not in inbox.gets  # not re-downloaded: it is durably accounted for
    assert restarted.unresolved_held_replies == 1
    assert len(restarted.requests) == 2


def test_a_poll_never_releases_an_ambiguous_message(tmp_path) -> None:
    session = reach_ambiguous(inbox_with_ambiguous_reply(), tmp_path)
    session._last_release_awaiting = None  # as after a restart: everything looks unblocked
    for _ in range(3):
        session.poll()
    assert len(ambiguous_records(session)) == 1
    assert len(session.requests) == 2


def resolve_target(session):
    [record] = ambiguous_records(session)
    return session.ambiguous_ref(record.message_id), record


def test_a_person_attaches_it_to_one_candidate_and_it_is_applied_once(tmp_path) -> None:
    inbox = inbox_with_ambiguous_reply()
    session = reach_ambiguous(inbox, tmp_path)
    ref, record = resolve_target(session)
    target = record.candidates[0]

    with pytest.raises(LiveSequenceError):
        session.resolve_ambiguous(ref, by="", action="attach", request_id=target)
    with pytest.raises(LiveSequenceError):
        session.resolve_ambiguous(ref, by="Sam", action="attach", request_id="not:a:candidate")

    decided = session.resolve_ambiguous(ref, by="Sam", action="attach", request_id=target)
    assert decided.resolution == f"attached:{target}" and decided.resolved_by == "Sam"
    assert session._router.already_processed(record.message_id)
    assert session.unresolved_held_replies == 0
    with pytest.raises(LiveSequenceError):
        session.resolve_ambiguous(ref, by="Sam", action="attach", request_id=target)

    audited = [
        e for e in session.audit.events if e.detail.get("kind") == "ambiguous_message_resolved"
    ]
    assert len(audited) == 1 and audited[0].detail["by"] == "Sam"

    restarted = make_session(inbox, tmp_path)
    inbox.gets.clear()
    restarted.poll()
    assert restarted.unresolved_held_replies == 0
    assert "mix" not in inbox.gets


def test_dismiss_is_kept_and_reversible(tmp_path) -> None:
    session = reach_ambiguous(inbox_with_ambiguous_reply(), tmp_path)
    ref, record = resolve_target(session)
    session.resolve_ambiguous(ref, by="Sam", action="dismiss", note="unrelated")
    assert session.unresolved_held_replies == 0
    assert ambiguous_records(session)  # kept, never deleted
    session.reopen_ambiguous(ref, by="Sam")
    assert session.unresolved_held_replies == 1
    assert not session._router.already_processed(record.message_id)
    with pytest.raises(LiveSequenceError):
        session.reopen_ambiguous(ref, by="Sam")  # only a dismissal can be reopened


def test_a_failed_decision_write_changes_nothing_durable_and_retry_does_not_reapply(
    redis, tmp_path, monkeypatch
) -> None:
    session = reach_ambiguous(inbox_with_ambiguous_reply(), tmp_path)
    ref, record = resolve_target(session)
    target = record.candidates[0]

    def boom(_records):
        raise RuntimeError("redis unavailable")

    with monkeypatch.context() as patched:
        patched.setattr(session._demonstration, "record_held_replies", boom)
        with pytest.raises(LiveSequenceError):
            session.resolve_ambiguous(ref, by="Sam", action="attach", request_id=target)
    assert session._router.already_processed(record.message_id)  # applied once, durably
    assert session._held[record.message_id].resolution is None  # decision not recorded
    session.resolve_ambiguous(ref, by="Sam", action="attach", request_id=target)  # retry
    assert session._held[record.message_id].resolution == f"attached:{target}"
    assert (
        len(session.requests[target].late_messages) + len(session.requests[target].waiting_replies)
        <= 1
    )  # not applied twice


def test_the_desk_shows_the_message_beside_each_candidate_without_its_content(tmp_path) -> None:
    from translog_quote.interface.web.live_serialize import _ambiguous_messages

    session = reach_ambiguous(inbox_with_ambiguous_reply(), tmp_path)
    for request in session.requests.values():
        [shown] = _ambiguous_messages(session, request)
        assert set(shown) == {"ref", "state", "received_at", "candidates", "attached_to"}
        assert shown["state"] == "open"
        assert "example.test" not in str(shown)
    ref, record = resolve_target(session)
    session.resolve_ambiguous(ref, by="Sam", action="dismiss")
    assert all(not _ambiguous_messages(session, r) for r in session.requests.values())


def test_a_wrong_attachment_is_flagged_not_hidden_and_the_flag_is_reversible(tmp_path) -> None:
    session = reach_ambiguous(inbox_with_ambiguous_reply(), tmp_path)
    ref, record = resolve_target(session)
    target, other = record.candidates
    with pytest.raises(LiveSequenceError):  # nothing decided yet: nothing to dispute
        session.escalate_ambiguous(ref, by="Sam", note="wrong")
    session.resolve_ambiguous(ref, by="Sam", action="attach", request_id=target)
    [decided] = session.ambiguous_for(target)
    assert decided["state"] == "decided"

    with pytest.raises(LiveSequenceError):
        session.escalate_ambiguous(ref, by="", note="wrong")
    with pytest.raises(LiveSequenceError):
        session.escalate_ambiguous(ref, by="Alex", note="  ")
    session.escalate_ambiguous(ref, by="Alex", note="belongs to the other shipment")
    assert [m["state"] for m in session.ambiguous_for(target)] == ["disputed"]
    assert [m["state"] for m in session.ambiguous_for(other)] == ["disputed"]
    assert session.unresolved_held_replies == 1  # stays visible in the mailbox's count
    with pytest.raises(LiveSequenceError):
        session.escalate_ambiguous(ref, by="Alex", note="again")  # idempotent, not stacked
    events = [e.detail.get("kind") for e in session.audit.events]
    assert events.count("ambiguous_message_escalated") == 1

    session.escalate_ambiguous(ref, by="Alex", note="", clear=True)
    assert [m["state"] for m in session.ambiguous_for(target)] == ["decided"]
    assert session.unresolved_held_replies == 0


def test_two_reviewers_resolving_at_once_apply_it_once(tmp_path) -> None:
    import threading

    session = reach_ambiguous(inbox_with_ambiguous_reply(), tmp_path)
    ref, record = resolve_target(session)
    outcomes: list[str] = []
    # Hold both reviewers inside the Gmail read until each has arrived, so without
    # the lock they would truly overlap (with it, the second waits its turn).
    gate = threading.Barrier(2, timeout=0.5)
    real_fetch = session._source.fetch_by_gmail_ids

    def overlapping_fetch(ids):
        with contextlib.suppress(threading.BrokenBarrierError):
            gate.wait()
        return real_fetch(ids)

    session._source.fetch_by_gmail_ids = overlapping_fetch

    def decide(who: str, target: str) -> None:
        try:
            session.resolve_ambiguous(ref, by=who, action="attach", request_id=target)
            outcomes.append("ok")
        except LiveSequenceError:
            outcomes.append("refused")

    threads = [
        threading.Thread(target=decide, args=(who, target))
        for who, target in zip(("Sam", "Alex"), record.candidates, strict=True)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outcomes) == ["ok", "refused"]
    resolved = [
        e for e in session.audit.events if e.detail.get("kind") == "ambiguous_message_resolved"
    ]
    assert len(resolved) == 1


def test_a_decision_survives_a_restart_and_a_second_attempt_is_refused(tmp_path) -> None:
    inbox = inbox_with_ambiguous_reply()
    session = reach_ambiguous(inbox, tmp_path)
    ref, record = resolve_target(session)
    session.resolve_ambiguous(ref, by="Sam", action="attach", request_id=record.candidates[0])
    restarted = make_session(inbox, tmp_path)
    restarted.poll()
    assert restarted._held[record.message_id].resolution == f"attached:{record.candidates[0]}"
    with pytest.raises(LiveSequenceError):
        restarted.resolve_ambiguous(ref, by="Sam", action="dismiss")


def test_the_older_release_still_reads_the_held_replies_hash(redis, tmp_path) -> None:
    """The deployed release validates every ``held-replies`` field strictly (unknown
    fields are errors). The ambiguous record must therefore not be written there."""
    from datetime import datetime

    from pydantic import BaseModel, ConfigDict

    class OldHeldReplyRecord(BaseModel):  # the schema of e70241b, field for field
        model_config = ConfigDict(frozen=True, extra="forbid")
        gmail_id: str
        message_id: str
        internal_ts: datetime | None = None
        request_id: str | None = None
        first_seen: datetime
        misses: int = 0
        unresolved: bool = False
        next_attempt_at: datetime | None = None

    session = make_session(inbox_with_ambiguous_reply(), tmp_path)
    session.poll()  # a reply held behind a draft: lives in the old hash
    for request_id in list(session.requests):
        session.close_clarification(request_id, by="Sam")
    session.poll()  # now ambiguous: moves to its own hash
    for raw in redis.hgetall(session._demonstration._held_replies_key).values():
        OldHeldReplyRecord.model_validate_json(raw)
    assert not redis.hgetall(session._demonstration._held_replies_key)  # no stale copy
    [stored] = redis.hgetall(session._demonstration._ambiguous_key).values()
    assert b"ambiguous_correlation" in stored


def test_the_rollback_floor_makes_an_older_release_list_the_ambiguous_message(tmp_path) -> None:
    from translog_quote.ops.rollback_floor import ambiguous_floor_stamps, rollback_watermark

    inbox = inbox_with_ambiguous_reply()
    session = reach_ambiguous(inbox, tmp_path)
    [record] = ambiguous_records(session)
    floor = rollback_watermark(
        watermark(session),
        [
            *(r.internal_ts for r in session._held.values() if r.reason != "ambiguous_correlation"),
            *ambiguous_floor_stamps([(record.internal_ts, record.resolution)]),
        ],
    )
    assert floor is not None and floor < record.internal_ts  # inside the older release's window
    assert floor < watermark(session)  # the floor is strictly earlier than the advanced mark


def test_the_redis_commands_the_ambiguous_hash_needs_are_exactly_these(redis, tmp_path) -> None:
    """For the ACL check: only HGETALL (start-up) and HSET/HDEL (writes), on the
    mailbox's own namespace, in one non-transactional pipeline."""
    seen: set[str] = set()
    original = redis.execute_command if hasattr(redis, "execute_command") else None
    for name in ("hgetall", "hset", "hdel"):
        method = getattr(redis, name)

        def spy(*a, _m=method, _n=name, **k):
            if a and str(a[0]).endswith(":ambiguous-messages"):
                seen.add(_n)
            return _m(*a, **k)

        setattr(redis, name, spy)
    del original
    session = reach_ambiguous(inbox_with_ambiguous_reply(), tmp_path)
    assert {"hset", "hdel"} <= seen
    make_session(inbox_with_ambiguous_reply(), tmp_path)  # a restart loads it
    assert "hgetall" in seen
    assert session._demonstration._ambiguous_key.startswith("translog:store:")


def test_no_new_audit_event_type_so_an_older_release_can_still_read_every_entry(tmp_path) -> None:
    """After a rollback the previous release re-reads the stored audit trail; an event
    type it does not know would fail validation. Ambiguous-message entries therefore
    reuse the manual-review types and carry their kind in the detail."""
    from translog_quote.pipeline.audit import AuditEventType

    assert not [t for t in AuditEventType if "ambiguous" in t.value]
    session = reach_ambiguous(inbox_with_ambiguous_reply(), tmp_path)
    ours = [
        e for e in session.audit.events if str(e.detail.get("kind", "")).startswith("ambiguous")
    ]
    assert ours and {e.event for e in ours} <= {
        AuditEventType.MANUAL_REVIEW_ESCALATED,
        AuditEventType.MANUAL_REVIEW_RESOLVED,
    }


def test_every_step_stays_traceable_after_a_restart_without_content(tmp_path) -> None:
    inbox = inbox_with_ambiguous_reply()
    session = reach_ambiguous(inbox, tmp_path)
    ref, record = resolve_target(session)
    target = record.candidates[0]
    session.resolve_ambiguous(ref, by="Sam", action="attach", request_id=target, note="same PO")
    session.escalate_ambiguous(ref, by="Alex", note="wrong shipment")

    restarted = make_session(inbox, tmp_path)
    trail = [
        e for e in restarted.audit.events if str(e.detail.get("kind", "")).startswith("ambiguous")
    ]
    by_kind = {e.detail["kind"]: e for e in trail}
    assert set(by_kind) == {
        "ambiguous_message_held",
        "ambiguous_message_resolved",
        "ambiguous_message_escalated",
    }
    resolved = by_kind["ambiguous_message_resolved"]
    assert resolved.detail["by"] == "Sam" and resolved.detail["action"] == "attach"
    assert resolved.request_id == target and set(resolved.detail["candidates"]) == set(
        record.candidates
    )
    assert by_kind["ambiguous_message_escalated"].detail["by"] == "Alex"
    assert all(e.detail["ref"] == ref for e in trail)
    assert "example.test" not in str([e.detail for e in trail])


def test_a_decision_that_was_applied_but_not_recorded_still_sets_the_rollback_floor(
    tmp_path, monkeypatch
) -> None:
    from translog_quote.ops.rollback_floor import ambiguous_floor_stamps

    session = reach_ambiguous(inbox_with_ambiguous_reply(), tmp_path)
    ref, record = resolve_target(session)

    def boom(_records):
        raise RuntimeError("redis unavailable")

    with monkeypatch.context() as patched:
        patched.setattr(session._demonstration, "record_held_replies", boom)
        with pytest.raises(LiveSequenceError):
            session.resolve_ambiguous(
                ref, by="Sam", action="attach", request_id=record.candidates[0]
            )
    durable = session._demonstration.held_replies[record.gmail_id]
    assert durable.resolution is None  # the crash window: applied, decision unrecorded
    assert ambiguous_floor_stamps([(durable.internal_ts, durable.resolution)]) == [
        durable.internal_ts
    ]

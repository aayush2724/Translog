"""Discovery checkpoints are independent of business workflow completion.

Production (account g, 2026-12): 233 unsent clarification drafts and 41 replies
waiting behind them held the Gmail checkpoint at 2026-11-23, so every poll
re-listed ~2,300 messages for 16 days. Drafts and held replies are durable, so a
person taking time to approve them must not keep the mailbox re-scanning.

These tests run on ``FakeRedis`` (the durable backend production uses) and need
no Redis binary, Gmail or model.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from tests.unit.fake_redis import FakeRedis
from tests.unit.test_gmail_get_budget import INCOMPLETE
from tests.unit.test_mailbox_intake_progress import START, Inbox, source
from tests.unit.test_operations_restart import _base_settings, _operations
from tests.unit.test_operations_starvation import AlwaysExtractor

from translog_quote.adapters.clock import FixedClock
from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.errors import ContractViolation
from translog_quote.interface.web.demonstration import HeldReplyRecord
from translog_quote.interface.web.live_session import LiveSession


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> FakeRedis:
    client = FakeRedis()
    monkeypatch.setattr("translog_quote.bootstrap.build_redis_client", lambda _: client)
    return client


def make_session(inbox: Inbox, tmp_path, *, cap: int = 25, budget: int = 50) -> LiveSession:
    settings = _operations(_base_settings(tmp_path), since=START)
    settings = settings.model_copy(
        update={"demo": settings.demo.model_copy(update={"durable_backend": "redis"})}
    )
    gmail = source(inbox, budget=budget)
    gmail._max_results = cap
    session = LiveSession(
        settings,
        source=gmail,
        extractor=AlwaysExtractor(INCOMPLETE),
        sink=CollectingEmailSink(),
        clock=FixedClock(START + timedelta(days=1)),
    )
    gmail._seen = session._seen_message
    session.resume_operations()
    return session


def reply_to(inbox: Inbox, gid: str, parent: str) -> None:
    inbox.messages[gid]["payload"]["headers"].append(
        {"name": "In-Reply-To", "value": f"<{parent}@example.test>"}
    )


def watermark(session: LiveSession):
    return session.demonstration.last_poll_watermark


def minute(n: int):
    return START + timedelta(minutes=n)


def test_unsent_drafts_do_not_pin_the_checkpoint(redis, tmp_path) -> None:
    # Oldest first: three enquiries that each leave an unsent draft, then newer mail.
    inbox = Inbox([["new2", "new1", "draft3", "draft2", "draft1"]])
    session = make_session(inbox, tmp_path)
    session.poll()

    drafts = [r for r in session.requests.values() if r.awaiting_clarification_approval]
    assert len(drafts) == 5  # every enquiry is a clarification awaiting a person
    # The checkpoint moved through all of them although nothing was approved.
    assert watermark(session) >= minute(5)


def test_replies_behind_a_draft_are_ledgered_and_the_checkpoint_passes_them(
    redis, tmp_path
) -> None:
    inbox = Inbox([["reply2", "reply1", "enquiry"]])
    for gid in ("reply1", "reply2"):
        reply_to(inbox, gid, "enquiry")
    session = make_session(inbox, tmp_path)
    session.poll()

    assert session.blocked_messages == 2
    ledger = session._demonstration.held_replies
    assert {r.message_id for r in ledger.values()} == {
        "<reply1@example.test>",
        "<reply2@example.test>",
    }
    assert redis.get("translog:store:default:held-replies") is not None
    assert watermark(session) >= minute(3)


def test_restart_after_the_checkpoint_passed_keeps_replies_and_skips_downloads(
    redis, tmp_path
) -> None:
    inbox = Inbox([["reply2", "reply1", "enquiry"]])
    for gid in ("reply1", "reply2"):
        reply_to(inbox, gid, "enquiry")
    make_session(inbox, tmp_path).poll()

    inbox.gets.clear()
    restarted = make_session(inbox, tmp_path)
    restarted.poll()

    assert restarted.blocked_messages == 2
    # The replies are never downloaded again. (The enquiry may be read once inside
    # the overlap window, then is skipped as already processed.)
    assert "reply1" not in inbox.gets and "reply2" not in inbox.gets
    assert len(restarted._demonstration.held_replies) == 2
    assert len(restarted.requests) == 1  # the draft survived the restart


def test_reply_is_released_by_id_after_the_draft_closes_and_applied_once(redis, tmp_path) -> None:
    inbox = Inbox([["reply1", "enquiry"]])
    reply_to(inbox, "reply1", "enquiry")
    session = make_session(inbox, tmp_path)
    session.poll()
    assert len(session._demonstration.held_replies) == 1
    assert watermark(session) >= minute(2)

    request_id = next(iter(session.requests))
    session.close_clarification(request_id, by="Operator")
    inbox.gets.clear()
    session.poll()

    assert inbox.gets == ["reply1"]  # fetched by id although the checkpoint is past it
    assert not session._demonstration.held_replies
    reply_message = "<reply1@example.test>"
    # Durably recorded against exactly one request, not merely absent from the ledger.
    assert session.message_seen(reply_message)
    assert sum(reply_message in r.messages for r in session.requests.values()) == 1
    inbox.gets.clear()
    session.poll()
    assert inbox.gets == []  # not fetched or routed a second time


def test_new_mail_behind_hundreds_of_unsent_drafts_is_ingested(redis, tmp_path) -> None:
    drafts = [f"draft{i:03d}" for i in range(300, 0, -1)]
    inbox = Inbox([["fresh", *drafts]])
    session = make_session(inbox, tmp_path, cap=100, budget=100)
    for _ in range(5):
        session.poll()

    ingested = {r.enquiry.message_id for r in session.requests.values() if r.enquiry}
    assert "<fresh@example.test>" in ingested
    assert len(session.requests) == 301
    assert watermark(session) >= minute(301)


def test_ledger_write_failure_holds_the_checkpoint_and_loses_nothing(
    redis, tmp_path, monkeypatch
) -> None:
    inbox = Inbox([["reply1", "enquiry"]])
    reply_to(inbox, "reply1", "enquiry")
    session = make_session(inbox, tmp_path)

    def boom(_records):
        raise RuntimeError("redis unavailable")

    monkeypatch.setattr(session._demonstration, "record_held_replies", boom)
    session.poll()
    assert watermark(session) is not None and watermark(session) <= minute(2)
    assert not session._demonstration.held_replies

    monkeypatch.undo()
    session.poll()
    assert len(session._demonstration.held_replies) == 1


def test_upgrade_converges_on_the_second_poll_when_the_first_exhausts_the_budget(
    redis, tmp_path
) -> None:
    # Production on deploy day: drafts are saved but there is no held-reply ledger yet,
    # and a fresh process has no memory of what was deferred. The first poll re-reads
    # the replies and spends its budget; the second must skip them and move on.
    inbox = Inbox([["new", "reply3", "reply2", "reply1", "enquiry"]])
    for gid in ("reply1", "reply2", "reply3"):
        reply_to(inbox, gid, "enquiry")
    seed = make_session(inbox, tmp_path)
    seed.poll()
    redis.delete("translog:store:default:held-replies")  # the pre-upgrade state

    first = make_session(inbox, tmp_path, budget=2)
    first.poll()
    assert 1 <= len(first._demonstration.held_replies) < 3  # all the budget allowed
    assert watermark(first) <= minute(5)  # incomplete scan: not advanced past unread mail

    # Each restart-or-poll converges: ledgered replies are skipped, so the budget
    # reaches the rest. It never loops on the same messages.
    seen_before: set[str] = set()
    for _ in range(4):
        session = make_session(inbox, tmp_path, budget=2)
        inbox.gets.clear()
        session.poll()
        assert not (seen_before & set(inbox.gets) & {"reply1", "reply2", "reply3"})
        seen_before |= set(session._demonstration.held_replies)
    assert len(session._demonstration.held_replies) == 3
    assert watermark(session) >= minute(5)


def test_held_reply_record_round_trip_and_cap(tmp_path) -> None:
    from translog_quote.interface.web import demonstration as demo

    store = demo.DemonstrationFile(tmp_path)
    record = HeldReplyRecord(
        gmail_id="g1",
        message_id="<m@x>",
        internal_ts=minute(1),
        request_id="R-1",
        first_seen=minute(2),
    )
    store.record_held_replies((record,))
    assert demo.DemonstrationFile(tmp_path).held_replies == {"g1": record}
    with pytest.raises(ContractViolation, match="limit"):
        store.record_held_replies((record,) * (demo.MAX_HELD_REPLY_RECORDS + 1))


def test_unreadable_ledger_fails_closed_instead_of_reading_as_empty(tmp_path) -> None:
    from translog_quote.interface.web import demonstration as demo

    (tmp_path / demo.HELD_REPLIES_FILE).write_text("{not json", encoding="utf-8")
    with pytest.raises(ContractViolation, match="held reply"):
        demo.DemonstrationFile(tmp_path)


class FlakyInbox(Inbox):
    """An inbox whose by-id reads of chosen messages answer 404 a set number of times."""

    def __init__(self, pages, *, not_found: dict[str, int]) -> None:
        super().__init__(pages)
        self.not_found = not_found

    def get_json(self, path, params=None):
        from translog_quote.adapters.email.gmail import _NotFound

        gid = path.removeprefix("messages/")
        if path.startswith("messages/") and self.not_found.get(gid, 0) > 0:
            self.not_found[gid] -= 1
            self.gets.append(gid)
            raise _NotFound(path)
        return super().get_json(path, params)


def held_then_closed(inbox: Inbox, tmp_path, *, cap: int = 25):
    session = make_session(inbox, tmp_path, cap=cap)
    session.poll()
    session.close_clarification(next(iter(session.requests)), by="Operator")
    return session


def test_a_transient_404_keeps_the_reply_and_it_is_applied_once_when_it_returns(
    redis, tmp_path
) -> None:
    inbox = FlakyInbox([["reply1", "enquiry"]], not_found={})
    reply_to(inbox, "reply1", "enquiry")
    session = make_session(inbox, tmp_path)
    session.poll()
    session.close_clarification(next(iter(session.requests)), by="Operator")
    inbox.not_found["reply1"] = 1  # Gmail answers 404 once, then the message is back

    session.poll()
    ledger = session._demonstration.held_replies
    assert [r.misses for r in ledger.values()] == [1]  # kept, not dropped
    assert not session.message_seen("<reply1@example.test>")

    session.poll()
    assert not session._demonstration.held_replies
    assert session.message_seen("<reply1@example.test>")
    assert sum("<reply1@example.test>" in r.messages for r in session.requests.values()) == 1


def test_a_reply_that_stays_missing_is_given_up_on_only_after_repeated_misses(
    redis, tmp_path, caplog
) -> None:
    inbox = FlakyInbox([["reply1", "enquiry"]], not_found={})
    reply_to(inbox, "reply1", "enquiry")
    session = make_session(inbox, tmp_path)
    session.poll()
    session.close_clarification(next(iter(session.requests)), by="Operator")
    inbox.not_found["reply1"] = 99

    remaining = []
    for _ in range(session._MAX_VANISHED_MISSES):
        session.poll()
        remaining.append(len(session._demonstration.held_replies))

    assert remaining[:-1] == [1] * (session._MAX_VANISHED_MISSES - 1)  # held until the last
    assert remaining[-1] == 0
    assert "not found in Gmail" in caplog.text  # and it says so


def test_a_failed_by_id_fetch_does_not_strand_replies_with_no_named_blocker(
    redis, tmp_path, monkeypatch
) -> None:
    inbox = Inbox([["reply1", "enquiry"]])
    reply_to(inbox, "reply1", "enquiry")
    session = make_session(inbox, tmp_path)
    session.poll()
    (held,) = session._held.values()
    # The IllegalTransition path holds with no named blocker.
    session._held[held.message_id] = held.model_copy(update={"request_id": None})
    session._deferred_replies.pop(held.message_id, None)
    session.close_clarification(next(iter(session.requests)), by="Operator")

    real = session._source.fetch_by_gmail_ids
    calls = {"n": 0}

    def flaky(ids):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("gmail 500")
        return real(ids)

    monkeypatch.setattr(session._source, "fetch_by_gmail_ids", flaky)
    with pytest.raises(RuntimeError):
        session.poll()
    session.poll()  # nothing has changed, yet it must still be retried

    assert calls["n"] == 2
    assert session.message_seen("<reply1@example.test>")


def test_a_new_draft_does_not_trigger_re_downloads_of_unblocked_looking_replies(
    redis, tmp_path
) -> None:
    inbox = Inbox([["reply1", "enquiry"]])
    reply_to(inbox, "reply1", "enquiry")
    session = make_session(inbox, tmp_path)
    session.poll()
    (held,) = session._held.values()
    session._held[held.message_id] = held.model_copy(update={"request_id": None})
    session._deferred_replies.pop(held.message_id, None)
    session.poll()  # the post-restart style first attempt happens here
    inbox.gets.clear()

    # A brand new enquiry arrives and becomes another awaiting draft.
    inbox.messages["fresh"] = inbox.mail("fresh", 9)
    inbox.pages[0].insert(0, "fresh")
    session.poll()
    inbox.gets.clear()
    session.poll()
    assert "reply1" not in inbox.gets  # still waiting behind a draft: left alone


def test_more_than_the_per_poll_cap_drains_over_several_polls_without_loss(redis, tmp_path) -> None:
    ids = [f"reply{i:02d}" for i in range(30, 0, -1)]
    inbox = Inbox([[*ids, "enquiry"]])
    for gid in ids:
        reply_to(inbox, gid, "enquiry")
    session = make_session(inbox, tmp_path, cap=60, budget=100)
    session.poll()
    assert len(session._demonstration.held_replies) == 30
    session.close_clarification(next(iter(session.requests)), by="Operator")

    for _ in range(3):
        session.poll()

    assert not session._demonstration.held_replies
    wanted = [f"<{gid}@example.test>" for gid in ids]
    assert all(session.message_seen(m) for m in wanted)  # every reply durably recorded
    recorded = [
        m.message_id
        for r in session.requests.values()
        for m in r.late_messages
        if m.message_id in set(wanted)
    ]
    assert sorted(recorded) == sorted(wanted)  # each exactly once: none lost, none doubled


def test_a_failed_ledger_write_shows_as_a_failing_mailbox_not_a_healthy_one(
    redis, tmp_path, monkeypatch
) -> None:
    inbox = Inbox([["reply1", "enquiry"]])
    reply_to(inbox, "reply1", "enquiry")
    session = make_session(inbox, tmp_path)

    def boom(_records):
        raise RuntimeError("NOPERM held-replies")

    monkeypatch.setattr(session._demonstration, "record_held_replies", boom)
    session.poll()

    assert session.last_poll_error == "CheckpointPersistenceFailed"
    assert session.mailbox_health == "polling_failed"

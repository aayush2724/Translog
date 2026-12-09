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


class DatedInbox(Inbox):
    """An inbox that honours Gmail's ``after:``/``before:`` window, as the real API does.

    The shared ``Inbox`` stub lists every message on every poll, which would let a
    reply be "recovered" by being re-listed rather than fetched by id."""

    def get_json(self, path, params=None):
        import re

        if path == "messages":
            query = (params or {}).get("q", "")
            after = re.search(r"after:(\d+)", query)
            before = re.search(r"before:(\d+)", query)

            def inside(gid: str) -> bool:
                stamp = int(self.messages[gid]["internalDate"]) // 1000
                return (not after or stamp > int(after.group(1))) and (
                    not before or stamp < int(before.group(1))
                )

            data = super().get_json(path, params)
            data["messages"] = [m for m in data.get("messages", []) if inside(m["id"])]
            return data
        return super().get_json(path, params)


def watermark(session: LiveSession):
    return session.demonstration.last_poll_watermark


def minute(n: int):
    return START + timedelta(minutes=n)


def test_unsent_drafts_do_not_pin_the_checkpoint(redis, tmp_path) -> None:
    # Oldest first: three enquiries that each leave an unsent draft, then newer mail.
    inbox = DatedInbox([["new2", "new1", "draft3", "draft2", "draft1"]])
    session = make_session(inbox, tmp_path)
    session.poll()

    drafts = [r for r in session.requests.values() if r.awaiting_clarification_approval]
    assert len(drafts) == 5  # every enquiry is a clarification awaiting a person
    # The checkpoint moved through all of them although nothing was approved.
    assert watermark(session) >= minute(5)


def test_replies_behind_a_draft_are_ledgered_and_the_checkpoint_passes_them(
    redis, tmp_path
) -> None:
    inbox = DatedInbox([["reply2", "reply1", "enquiry"]])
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
    assert set(redis.hgetall("translog:store:default:held-replies")) == {b"reply1", b"reply2"}
    assert watermark(session) >= minute(3)


def test_restart_after_the_checkpoint_passed_keeps_replies_and_skips_downloads(
    redis, tmp_path
) -> None:
    inbox = DatedInbox([["reply2", "reply1", "enquiry"]])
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
    inbox = DatedInbox([["reply1", "enquiry"]])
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
    inbox = DatedInbox([["fresh", *drafts]])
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
    inbox = DatedInbox([["reply1", "enquiry"]])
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
    inbox = DatedInbox([["new", "reply3", "reply2", "reply1", "enquiry"]])
    for gid in ("reply1", "reply2", "reply3"):
        reply_to(inbox, gid, "enquiry")
    seed = make_session(inbox, tmp_path)
    seed.poll()
    redis.delete("translog:store:default:held-replies")  # the pre-upgrade state
    redis.delete("translog:store:default:watermark")  # old code left it pinned behind them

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


class FlakyInbox(DatedInbox):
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


def test_a_reply_that_stays_missing_is_kept_as_unresolved_never_dropped(
    redis, tmp_path, caplog
) -> None:
    inbox = FlakyInbox([["reply1", "enquiry"]], not_found={})
    reply_to(inbox, "reply1", "enquiry")
    session = make_session(inbox, tmp_path)
    session.poll()
    session.close_clarification(next(iter(session.requests)), by="Operator")
    inbox.not_found["reply1"] = 99

    for _ in range(session._MAX_VANISHED_MISSES + 3):
        session.poll()

    (record,) = session._demonstration.held_replies.values()
    assert record.unresolved and record.misses >= session._MAX_VANISHED_MISSES  # still there
    assert session.unresolved_held_replies == 1
    assert session.mailbox_health == "limited_progress"  # shown, not hidden
    assert "kept as unresolved" in caplog.text
    gets_before = inbox.gets.count("reply1")
    session.poll()
    assert inbox.gets.count("reply1") == gets_before  # slow retry, not every poll

    # Gmail comes back much later: it is picked up and applied once.
    inbox.not_found["reply1"] = 0
    session._clock = type("C", (), {"now": lambda self: session._clock_at})()  # type: ignore
    session._clock_at = START + timedelta(days=3)
    session.poll()
    assert session.message_seen("<reply1@example.test>")
    assert not session._demonstration.held_replies


def test_a_failed_by_id_fetch_does_not_strand_replies_with_no_named_blocker(
    redis, tmp_path, monkeypatch
) -> None:
    inbox = DatedInbox([["reply1", "enquiry"]])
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
    inbox = DatedInbox([["reply1", "enquiry"]])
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
    inbox = DatedInbox([[*ids, "enquiry"]])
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
    inbox = DatedInbox([["reply1", "enquiry"]])
    reply_to(inbox, "reply1", "enquiry")
    session = make_session(inbox, tmp_path)

    def boom(_records):
        raise RuntimeError("NOPERM held-replies")

    monkeypatch.setattr(session._demonstration, "record_held_replies", boom)
    session.poll()

    assert session.last_poll_error == "CheckpointPersistenceFailed"
    assert session.mailbox_health == "polling_failed"


# --- ledger crash safety, idempotency and ordering --------------------------------


class CountingRedis(FakeRedis):
    """Records every mutating command so idempotency is observable."""

    def __init__(self) -> None:
        super().__init__()
        self.writes: list[tuple[str, str]] = []

    def hset(self, name, key, value):
        self.writes.append(("hset", name))
        return super().hset(name, key, value)

    def hdel(self, name, *keys):
        self.writes.append(("hdel", name))
        return super().hdel(name, *keys)


def held_writes(client: CountingRedis) -> int:
    return sum(1 for _, name in client.writes if name.endswith(":held-replies"))


def test_the_ledger_is_written_before_the_checkpoint_moves(redis, tmp_path, monkeypatch) -> None:
    inbox = DatedInbox([["reply1", "enquiry"]])
    reply_to(inbox, "reply1", "enquiry")
    session = make_session(inbox, tmp_path)
    order: list[str] = []
    ledger = session._demonstration.record_held_replies
    mark = session._demonstration.record_watermark
    monkeypatch.setattr(
        session._demonstration, "record_held_replies", lambda r: (order.append("ledger"), ledger(r))
    )
    monkeypatch.setattr(
        session._demonstration, "record_watermark", lambda a: (order.append("mark"), mark(a))
    )
    session.poll()
    assert order.index("ledger") < order.index("mark")


def test_a_crash_between_the_ledger_write_and_the_checkpoint_loses_nothing(
    redis, tmp_path, monkeypatch
) -> None:
    inbox = DatedInbox([["reply2", "reply1", "enquiry"]])
    for gid in ("reply1", "reply2"):
        reply_to(inbox, gid, "enquiry")
    crashed = make_session(inbox, tmp_path)

    def die(_in_scope):
        raise SystemExit("process killed after the ledger write")

    with monkeypatch.context() as patched:
        patched.setattr(crashed, "_advance_watermark", die)
        with pytest.raises(SystemExit):
            crashed.poll()
    assert len(crashed._demonstration.held_replies) == 2  # durable

    restarted = make_session(inbox, tmp_path)
    inbox.gets.clear()
    restarted.poll()
    assert len(restarted._demonstration.held_replies) == 2  # same records, not doubled
    assert "reply1" not in inbox.gets and "reply2" not in inbox.gets
    assert len(restarted.requests) == 1  # one draft, no duplicate request
    assert watermark(restarted) >= minute(3)  # and the checkpoint did move


def test_a_steady_ledger_costs_no_redis_writes(tmp_path, monkeypatch) -> None:
    client = CountingRedis()
    monkeypatch.setattr("translog_quote.bootstrap.build_redis_client", lambda _: client)
    inbox = DatedInbox([["reply1", "enquiry"]])
    reply_to(inbox, "reply1", "enquiry")
    session = make_session(inbox, tmp_path)
    session.poll()
    after_first = held_writes(client)
    assert after_first == 1  # one HSET for the one held reply
    for _ in range(4):
        session.poll()
    assert held_writes(client) == after_first  # idempotent: nothing rewritten


def test_a_crash_after_the_reply_is_applied_but_before_the_ledger_is_updated_applies_it_once(
    redis, tmp_path, monkeypatch
) -> None:
    inbox = DatedInbox([["reply1", "enquiry"]])
    reply_to(inbox, "reply1", "enquiry")
    first = make_session(inbox, tmp_path)
    first.poll()
    first.close_clarification(next(iter(first.requests)), by="Operator")

    def die() -> bool:
        raise SystemExit("killed after routing, before the ledger update")

    with monkeypatch.context() as patched:
        patched.setattr(first, "_persist_held_replies", die)
        with pytest.raises(SystemExit):
            first.poll()
    assert len(first._demonstration.held_replies) == 1  # still recorded durably

    second = make_session(inbox, tmp_path)
    second.poll()
    assert not second._demonstration.held_replies
    assert second.message_seen("<reply1@example.test>")
    # The durable thread is the record of "applied": the reply is in it exactly once.
    recorded = [
        mid
        for thread in second._durable.all_threads()
        for mid in thread.message_ids
        if mid == "<reply1@example.test>"
    ]
    assert recorded == ["<reply1@example.test>"]


def test_an_aborted_poll_does_not_strand_a_released_reply_in_the_same_process(
    redis, tmp_path, monkeypatch
) -> None:
    # A newer message plus no overlap window put the checkpoint genuinely past the
    # reply, so only the ledger (not a re-listing) can bring it back.
    inbox = DatedInbox([["newer", "reply1", "enquiry"]])
    inbox.messages["newer"] = inbox.mail("newer", 60 * 24 * 5)  # days later
    reply_to(inbox, "reply1", "enquiry")
    session = make_session(inbox, tmp_path)
    session._source._overlap_seconds = 0
    session.poll()
    assert watermark(session) > minute(60 * 24)  # far past the reply
    session.close_clarification(next(iter(session.requests)), by="Operator")

    real_route = session._route
    calls = {"n": 0}

    def explode_once(email, **kw):
        calls["n"] += 1
        if calls["n"] == 1 and email.message_id == "<reply1@example.test>":
            raise RuntimeError("unexpected route failure")
        return real_route(email, **kw)

    monkeypatch.setattr(session, "_route", explode_once)
    with pytest.raises(RuntimeError):
        session.poll()
    session.poll()  # same process, no restart

    assert session.message_seen("<reply1@example.test>")
    assert not session._demonstration.held_replies


def test_two_writers_cannot_clobber_each_others_ledger_records() -> None:
    from translog_quote.interface.web.redis_state import RedisDemonstrationStore

    client = FakeRedis()
    a = RedisDemonstrationStore(client, account_id="acct")
    b = RedisDemonstrationStore(client, account_id="acct")  # loaded before A wrote

    def rec(g: str) -> HeldReplyRecord:
        return HeldReplyRecord(
            gmail_id=g, message_id=f"<{g}@x>", internal_ts=minute(1), first_seen=minute(2)
        )

    a.record_held_replies((rec("x"),))
    b.record_held_replies((rec("y"),))  # B never saw x
    assert set(client.hgetall("translog:store:acct:held-replies")) == {b"x", b"y"}
    b.record_held_replies(())  # B releases only what it knew about
    assert set(client.hgetall("translog:store:acct:held-replies")) == {b"x"}
    assert set(RedisDemonstrationStore(client, account_id="acct").held_replies) == {"x"}


def test_a_corrupt_ledger_record_fails_closed_rather_than_loading_as_empty() -> None:
    from translog_quote.interface.web.redis_state import RedisDemonstrationStore

    client = FakeRedis()
    client.hset("translog:store:acct:held-replies", "x", "{not json")
    with pytest.raises(ContractViolation, match="held reply"):
        RedisDemonstrationStore(client, account_id="acct")


# --- a mailbox whose Redis user may not use the new key ---------------------------


class NoLedgerRedis(FakeRedis):
    """Per-key ACL granted before the ledger existed: everything but held-replies."""

    def _deny(self, name: str) -> None:
        from redis.exceptions import NoPermissionError

        if str(name).endswith(":held-replies"):
            raise NoPermissionError("this user has no permissions to access one of the keys")

    def hgetall(self, name):
        self._deny(name)
        return super().hgetall(name)

    def hset(self, name, key=None, value=None, *a, **kw):
        self._deny(name)
        return super().hset(name, key, value, *a, **kw)

    def hdel(self, name, *keys):
        self._deny(name)
        return super().hdel(name, *keys)


def test_a_mailbox_not_permitted_the_ledger_still_starts_and_keeps_the_old_safe_pinning(
    tmp_path, monkeypatch
) -> None:
    client = NoLedgerRedis()
    monkeypatch.setattr("translog_quote.bootstrap.build_redis_client", lambda _: client)
    inbox = DatedInbox([["reply1", "enquiry"]])
    reply_to(inbox, "reply1", "enquiry")

    session = make_session(inbox, tmp_path)  # must not raise at construction
    for _ in range(3):
        session.poll()

    assert session.requests  # the enquiry was ingested
    assert session.held_ledger_degraded
    assert session.mailbox_health == "limited_progress"  # visible, not hidden
    assert session.last_poll_error is None  # not reported as a failing mailbox
    assert not session._demonstration.held_replies
    # No ledger means the previous behaviour: the reply is not passed by the checkpoint.
    assert watermark(session) <= minute(2)
    assert not any(k.endswith(":held-replies") for k in client._hashes)


def test_a_write_refused_mid_run_degrades_instead_of_failing_every_poll(
    tmp_path, monkeypatch
) -> None:
    client = FakeRedis()
    monkeypatch.setattr("translog_quote.bootstrap.build_redis_client", lambda _: client)
    inbox = DatedInbox([["reply1", "enquiry"]])
    reply_to(inbox, "reply1", "enquiry")
    session = make_session(inbox, tmp_path)

    from redis.exceptions import NoPermissionError

    real_hset = client.hset

    def refuse(name, key=None, value=None, *a, **k):
        if str(name).endswith(":held-replies"):
            raise NoPermissionError("no permissions")
        return real_hset(name, key, value, *a, **k)

    monkeypatch.setattr(client, "hset", refuse)
    session.poll()  # may report one failed poll
    session.poll()
    session.poll()

    assert session.held_ledger_degraded
    assert session.last_poll_error is None  # converged to the legacy behaviour
    assert session.mailbox_health == "limited_progress"


def test_after_rollback_floor_an_older_release_can_still_list_every_held_reply(
    redis, tmp_path
) -> None:
    from translog_quote.ops.rollback_floor import rollback_watermark

    inbox = DatedInbox([["newer", "reply2", "reply1", "enquiry"]])
    inbox.messages["newer"] = inbox.mail("newer", 60 * 24 * 5)
    for gid in ("reply1", "reply2"):
        reply_to(inbox, gid, "enquiry")
    session = make_session(inbox, tmp_path)
    session._source._overlap_seconds = 0
    session.poll()
    advanced = watermark(session)
    records = tuple(session._demonstration.held_replies.values())
    assert len(records) == 2 and advanced > max(r.internal_ts for r in records)

    floor = rollback_watermark(advanced, [r.internal_ts for r in records])

    # An older release lists everything strictly after its watermark (minus its overlap,
    # zero here), so every held reply must fall after the floor.
    assert floor is not None and floor < min(r.internal_ts for r in records)
    # And the older release's own listing, built from that watermark, returns them.
    window = [
        gid
        for gid, m in inbox.messages.items()
        if int(m["internalDate"]) / 1000 > floor.timestamp()
    ]
    assert {"reply1", "reply2"} <= set(window)

"""Bounded Gmail intake regression tests with a pinned replay window."""

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest
from tests.unit.test_gmail_email_source import MAILBOX, dated

from translog_quote.adapters.email import GmailEmailSource
from translog_quote.errors import ContractViolation, TransientFailure

START = datetime(2026, 9, 1, tzinfo=UTC)


class Inbox:
    def __init__(self, pages: list[list[str]]) -> None:
        self.pages = pages
        order = list(dict.fromkeys(gid for page in reversed(pages) for gid in reversed(page)))
        self.messages = {gid: self.mail(gid, i) for i, gid in enumerate(order, 1)}
        self.gets: list[str] = []
        self.lists: list[dict[str, str]] = []
        self.fail_page: int | None = None
        self.repeat_token = False

    @staticmethod
    def mail(gid: str, minute: int) -> dict:
        when = START + timedelta(minutes=minute)
        mail = dated(gid, format_datetime(when), f"<{gid}@example.test>")
        mail["internalDate"] = str(int(when.timestamp() * 1000))
        return mail

    def get_json(self, path: str, params: dict[str, str] | None = None) -> dict:
        if path == "profile":
            return {"emailAddress": MAILBOX}
        if path == "messages":
            args = params or {}
            self.lists.append(args.copy())
            index = int(args.get("pageToken", "0"))
            if index == self.fail_page:
                raise TransientFailure("listing interrupted")
            page = self.pages[index]
            data = {"messages": [{"id": gid} for gid in page]} if page else {}
            if index + 1 < len(self.pages):
                data["nextPageToken"] = "1" if self.repeat_token else str(index + 1)
            return data
        if path.startswith("threads/"):
            return {"messages": []}
        gid = path.removeprefix("messages/")
        self.gets.append(gid)
        return self.messages[gid]


def source(inbox: Inbox, *, budget: int = 50) -> GmailEmailSource:
    return GmailEmailSource(
        inbox,
        mailbox_address=MAILBOX,
        max_results=25,
        get_budget=budget,
        is_internal=lambda mail: mail.message_id.startswith("<internal"),
    )


def test_131_internal_messages_do_not_starve_new_enquiries_in_a_pinned_window() -> None:
    internal = [f"internal{i}" for i in range(131, 0, -1)]
    inbox = Inbox([["client", *internal[:29]], internal[29:80], internal[80:]])
    gmail = source(inbox)
    outcomes = [gmail.fetch_new(since=START) for _ in range(4)]

    assert [mail.message_id for batch in outcomes for mail in batch][0] == "<client@example.test>"
    assert len([gid for gid in inbox.gets if gid.startswith("internal")]) == 131


def test_empty_filtered_pages_with_tokens_do_not_hide_later_pages() -> None:
    inbox = Inbox([[], [], ["client"]])
    assert [m.message_id for m in source(inbox).fetch_new(since=START)] == ["<client@example.test>"]
    assert [params.get("pageToken") for params in inbox.lists] == [None, "1", "2"]


def test_repeated_page_token_fails_closed() -> None:
    inbox = Inbox([["client"], [], []])
    inbox.repeat_token = True
    with pytest.raises(ContractViolation, match="page token"):
        source(inbox).fetch_new(since=START)
    assert inbox.gets == []


def test_restart_after_failed_listing_restarts_from_the_same_window() -> None:
    inbox = Inbox([["newer"], ["older"]])
    inbox.fail_page = 1
    with pytest.raises(TransientFailure, match="listing interrupted"):
        source(inbox).fetch_new(since=START)
    assert inbox.gets == []

    inbox.fail_page = None
    inbox.lists.clear()
    assert [m.message_id for m in source(inbox).fetch_new(since=START)] == [
        "<older@example.test>",
        "<newer@example.test>",
    ]
    assert inbox.lists[0].get("pageToken") is None


def test_terminal_internal_skips_survive_restart_in_isolated_redis(redis_client, tmp_path) -> None:
    internal = [f"internal{i}" for i in range(131, 0, -1)]
    inbox = Inbox([["client", *internal[:49]], *[internal[i : i + 50] for i in (49, 99)]])
    first, _ = live_session(inbox, tmp_path, budget=50)
    first.poll()
    first_gets = list(inbox.gets)
    assert len(first_gets) == 50
    # The newest message (the real enquiry) is read in the first poll through the slice
    # reserved for new mail, so 49 of the 50 gets are internal skips, not 50.
    assert len(first._demonstration.terminal_skips) == 49
    assert "client" in first_gets
    assert redis_client.ttl("translog:store:default:terminal-skips") > 0

    restarted, extractor = live_session(inbox, tmp_path, budget=50)
    restarted.poll()
    assert inbox.gets[50:100] != first_gets
    restarted.poll()
    assert any(
        request.enquiry is not None and request.enquiry.message_id == "<client@example.test>"
        for request in restarted.requests.values()
    )
    assert len(extractor.calls) == 0  # handled in the first poll; not extracted twice


def test_new_arrival_during_pagination_is_read_on_next_fixed_horizon(monkeypatch) -> None:
    from translog_quote.adapters.email import gmail as gmail_module

    class Clock(datetime):
        value = START + timedelta(minutes=3)

        @classmethod
        def now(cls, tz=None):
            return cls.value

    class WindowInbox(Inbox):
        def get_json(self, path, params=None):
            if path != "messages":
                return super().get_json(path, params)
            self.lists.append(params.copy())
            horizon = int(params["q"].split("before:")[1])
            page = int(params.get("pageToken", "0"))
            if page == 0:
                self.messages["arrival"] = self.mail("arrival", 4)
            ids = [
                gid
                for gid, mail in reversed(list(self.messages.items()))
                if int(mail["internalDate"]) < 1000 * horizon
            ]
            data = {"messages": [{"id": ids[page]}]}
            if page + 1 < len(ids):
                data["nextPageToken"] = str(page + 1)
            return data

    monkeypatch.setattr(gmail_module, "datetime", Clock)
    inbox = WindowInbox([["newer", "older"]])
    reader = source(inbox)
    assert [mail.message_id for mail in reader.fetch_new(since=START)] == [
        "<older@example.test>",
        "<newer@example.test>",
    ]
    assert len({params["q"] for params in inbox.lists}) == 1
    Clock.value += timedelta(minutes=2)
    assert reader.fetch_new(since=START)[-1].message_id == "<arrival@example.test>"


def test_duplicate_listing_ids_use_only_one_download() -> None:
    inbox = Inbox([["client"], ["client", "older"]])
    batch = source(inbox).fetch_new(since=START)

    assert [mail.message_id for mail in batch] == [
        "<older@example.test>",
        "<client@example.test>",
    ]
    assert inbox.gets == ["older", "client"]


@pytest.fixture
def redis_client(tmp_path, monkeypatch):
    import shutil
    import subprocess
    import time

    from redis import Redis
    from redis.exceptions import ConnectionError as RedisConnectionError

    service = shutil.which("redis-server")
    if service is None:
        pytest.skip("local Redis binary unavailable")
    socket = str(tmp_path / "intake.sock")
    args = [service, "--port", "0", "--unixsocket", socket, "--save", "", "--appendonly", "no"]
    with subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
        try:
            client = Redis(unix_socket_path=socket, socket_connect_timeout=1)
            for _ in range(60):
                try:
                    client.ping()
                    break
                except RedisConnectionError:
                    time.sleep(0.03)
            else:
                pytest.fail("isolated Redis did not start")
            monkeypatch.setattr("translog_quote.bootstrap.build_redis_client", lambda _: client)
            yield client
        finally:
            proc.terminate()
            proc.wait(timeout=5)


def live_session(inbox, tmp_path, *, cap=25, budget=50):
    from tests.unit.test_gmail_get_budget import INCOMPLETE
    from tests.unit.test_gmail_thread import ScriptedExtractor
    from tests.unit.test_operations_restart import _base_settings, _operations

    from translog_quote.adapters.clock import FixedClock
    from translog_quote.adapters.email import CollectingEmailSink
    from translog_quote.interface.web.live_session import LiveSession

    settings = _operations(_base_settings(tmp_path), since=START)
    settings = settings.model_copy(
        update={"demo": settings.demo.model_copy(update={"durable_backend": "redis"})}
    )
    gmail = source(inbox, budget=budget)
    gmail._max_results = cap
    extractor = ScriptedExtractor(*[INCOMPLETE] * 5)
    session = LiveSession(
        settings,
        source=gmail,
        extractor=extractor,
        sink=CollectingEmailSink(),
        clock=FixedClock(START + timedelta(days=1)),
    )
    gmail._seen = session._seen_message
    session.resume_operations()
    return session, extractor


def test_held_replies_release_the_download_budget_but_keep_replay_checkpoint(
    redis_client,
    tmp_path,
) -> None:
    inbox = Inbox([["unrelated", "reply2", "reply1", "enquiry"]])
    for gid in ("reply1", "reply2"):
        inbox.messages[gid]["payload"]["headers"].extend(
            [
                {"name": "In-Reply-To", "value": "<enquiry@example.test>"},
            ]
        )
    session, extractor = live_session(inbox, tmp_path, cap=2)

    session.poll()
    assert session.blocked_messages == 1 and len(extractor.calls) == 1
    session.poll()
    assert session.blocked_messages == 2 and len(extractor.calls) == 2
    assert len(session.requests) == 2
    inbox.gets.clear()
    original = session.demonstration.last_poll_watermark
    session.poll()
    assert session.blocked_messages == 2
    assert not inbox.gets
    assert session.demonstration.last_poll_watermark == original

    # Releasing the gate makes the replies eligible again without resetting a watermark.
    key = next(r.request_id for r in session.requests.values() if r.waiting_replies)
    session.close_clarification(by="Operator", request_id=key)
    session.poll()
    assert inbox.gets[:2] == ["reply1", "reply2"]


def test_failed_redis_commit_retries_only_persistence_and_keeps_pinned_watermark(
    redis_client,
    tmp_path,
    monkeypatch,
) -> None:
    inbox = Inbox([["client"]])
    headers = inbox.messages["client"]["payload"]["headers"]
    next(h for h in headers if h["name"] == "Subject")["value"] = "Ocean freight LCL enquiry"
    session, extractor = live_session(inbox, tmp_path)
    commit = session._durable.commit_request_and_thread
    calls = 0

    def fail_once(request, thread):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("simulated Redis failure")
        commit(request, thread)

    monkeypatch.setattr(session._durable, "commit_request_and_thread", fail_once)
    with pytest.raises(RuntimeError, match="Redis failure"):
        session.poll()
    assert session.demonstration.last_poll_watermark == START
    assert not session._durable.all_requests()
    assert len(extractor.calls) == 1

    session.poll()
    assert len(session._durable.all_requests()) == 1
    assert len(extractor.calls) == 1 and calls == 2
    assert inbox.gets == ["client"]

    second, second_extractor = live_session(inbox, tmp_path)
    second.poll()
    assert len(second._durable.all_requests()) == 1
    assert not second_extractor.calls


def test_restart_after_interrupted_pagination_keeps_redis_checkpoint(
    redis_client, tmp_path
) -> None:
    inbox = Inbox([["newer"], ["older"]])
    inbox.fail_page = 1
    session, _ = live_session(inbox, tmp_path)
    with pytest.raises(TransientFailure):
        session.poll()
    assert session.demonstration.last_poll_watermark == START and not inbox.gets

    inbox.fail_page = None
    second, extractor = live_session(inbox, tmp_path)
    second.poll()
    assert len(extractor.calls) == 2
    assert inbox.gets == ["older", "newer"]


def test_untrusted_date_header_cannot_move_gmail_checkpoint_past_unexamined_mail(
    redis_client,
    tmp_path,
) -> None:
    inbox = Inbox([["unexamined", "old"]])
    header = next(h for h in inbox.messages["old"]["payload"]["headers"] if h["name"] == "Date")
    header["value"] = format_datetime(START + timedelta(days=20))
    session, _ = live_session(inbox, tmp_path, budget=1)
    session.poll()

    assert session.demonstration.last_poll_watermark == START
    assert inbox.gets == ["old"]
    session.poll()
    # Both messages are now examined and the draft for the first is saved, so nothing
    # unaccounted holds the checkpoint any more (it used to wait behind the draft).
    assert session.demonstration.last_poll_watermark == START + timedelta(minutes=2)


def test_duplicate_rfc_message_in_one_batch_creates_one_draft(redis_client, tmp_path) -> None:
    inbox = Inbox([["copy", "client"]])
    header = next(
        h for h in inbox.messages["copy"]["payload"]["headers"] if h["name"] == "Message-ID"
    )
    header["value"] = "<client@example.test>"
    session, extractor = live_session(inbox, tmp_path)

    session.poll()

    assert len(extractor.calls) == len(session.requests) == 1
    assert next(iter(session.requests.values())).messages == ["<client@example.test>"]
    # The duplicate shares the draft's RFC id, so it is already accounted for and the
    # checkpoint moves through both rather than waiting behind the unsent draft.
    assert session.demonstration.last_poll_watermark == START + timedelta(minutes=2)
    assert session.last_poll_new == 1


def test_vanished_message_backoff_allows_progress_and_retry() -> None:
    from translog_quote.adapters.email.gmail import _NotFound

    class VanishingInbox(Inbox):
        missing = True

        def get_json(self, path, params=None):
            if path == "messages/missing" and self.missing:
                self.gets.append("missing")
                raise _NotFound("listed id temporarily unavailable")
            return super().get_json(path, params)

    inbox = VanishingInbox([["client", "missing"]])
    now = [0.0]
    reader = GmailEmailSource(
        inbox, mailbox_address=MAILBOX, max_results=2, get_budget=1, monotonic=lambda: now[0]
    )
    assert reader.fetch_new(since=START) == ()
    assert reader.last_checkpoint_unsafe
    assert reader.fetch_new(since=START)[0].message_id == "<client@example.test>"
    assert reader.last_checkpoint_unsafe
    assert inbox.gets == ["missing", "client"]
    inbox.missing = False
    now[0] = 61.0
    assert reader.fetch_new(since=START)[0].message_id == "<missing@example.test>"
    assert not reader.last_checkpoint_unsafe


def test_cached_terminal_skip_without_internal_date_keeps_checkpoint_unsafe() -> None:
    inbox = Inbox([["internal"]])
    inbox.messages["internal"].pop("internalDate")
    reader = source(inbox)

    assert reader.fetch_new(since=START) == ()
    assert reader.last_checkpoint_unsafe
    gets = list(inbox.gets)
    assert reader.fetch_new(since=START) == ()
    assert reader.last_checkpoint_unsafe
    assert inbox.gets == gets


def test_expired_terminal_skip_is_rechecked() -> None:
    from datetime import timedelta

    inbox = Inbox([["internal"]])
    reader = source(inbox)
    stale = datetime.now(UTC) - timedelta(days=31)
    reader.restore_terminal_skips(
        {"internal": ("internal", START, stale)}
    )

    assert reader.fetch_new(since=START) == ()
    assert inbox.gets == ["internal"]

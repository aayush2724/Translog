"""§14.2: the historyId probe and the change-feed prototype, offline."""

from __future__ import annotations

from typing import Any

from tests.unit.test_gmail_email_source import MAILBOX, FakeTransport

from translog_quote.adapters.email.gmail import GmailEmailSource, _NotFound
from translog_quote.adapters.store.memory import InMemoryStore
from translog_quote.domain.conversation.reconstruction import HistoryChanges
from translog_quote.pipeline.conversation.change_feed import read_changes, seed_cursor

THREAD = "18f0a1b2c3d4e5f6"
CLIENT = "buyer@client.example"


def _source(responses: dict[str, Any]) -> tuple[GmailEmailSource, FakeTransport]:
    transport = FakeTransport(responses)
    return GmailEmailSource(transport, mailbox_address=MAILBOX, query="in:inbox"), transport


def test_the_probe_reads_minimal_and_the_sent_ids_only() -> None:
    source, transport = _source(
        {
            f"threads/{THREAD}": {"id": THREAD, "historyId": "4242"},
            "messages": {"messages": [{"id": "18f0a1b2c3d4e5f7"}]},
        }
    )
    probe = source.conversation_probe(THREAD, client=CLIENT, after=100, budget=3)
    assert probe.history_id == "4242" and probe.sent_ids == ("18f0a1b2c3d4e5f7",)
    assert not probe.truncated
    assert transport.calls == [
        (f"threads/{THREAD}", {"format": "minimal"}),
        ("messages", {"q": f"in:sent {{to:{CLIENT} cc:{CLIENT}}} after:100", "maxResults": "3"}),
    ]


def test_any_doubt_in_the_probe_forces_a_full_read() -> None:
    paged, _ = _source(
        {
            f"threads/{THREAD}": {"id": THREAD, "historyId": "1"},
            "messages": {"messages": [], "nextPageToken": "x"},
        }
    )
    assert paged.conversation_probe(THREAD, client=CLIENT, after=0, budget=3).truncated
    gone, _ = _source({f"threads/{THREAD}": _NotFound("gone")})
    assert gone.conversation_probe(THREAD, client=CLIENT, after=0, budget=3).truncated
    bad, transport = _source({})
    assert bad.conversation_probe("not a gmail id", client=CLIENT, after=0, budget=3).truncated
    assert transport.calls == []


def test_the_change_feed_lists_added_messages_and_falls_back_on_404() -> None:
    source, transport = _source(
        {
            "history": {
                "historyId": "120",
                "history": [
                    {"messagesAdded": [{"message": {"id": "18f0a1b2c3d4e5f8"}}]},
                    {"messagesAdded": [{"message": {"id": "18f0a1b2c3d4e5f8"}}]},
                ],
            }
        }
    )
    assert source.history_changes("100") == HistoryChanges(
        history_id="120", added=("18f0a1b2c3d4e5f8",)
    )
    assert transport.calls == [
        ("history", {"startHistoryId": "100", "historyTypes": "messageAdded"})
    ]
    expired, _ = _source({"history": _NotFound("expired")})
    assert expired.history_changes("100") is None


class _Feed:
    def __init__(self, result: HistoryChanges | None) -> None:
        self.result = result
        self.starts: list[str] = []

    def history_changes(self, start_history_id: str) -> HistoryChanges | None:
        self.starts.append(start_history_id)
        return self.result


def test_the_cursor_lives_in_ci_meta_beside_the_fence() -> None:
    store = InMemoryStore()
    store.set_ci_meta({"kind": "checkpoint", "at": "t"})
    assert read_changes(store, _Feed(None)) is None  # no cursor yet
    seed_cursor(store, "100")
    feed = _Feed(HistoryChanges(history_id="130", added=("a",)))
    assert read_changes(store, feed) == ("a",)
    assert feed.starts == ["100"]
    assert store.ci_meta() == {"kind": "checkpoint", "at": "t", "history_cursor": "130"}
    # Expired: the cursor is dropped, the fence record kept; fall back.
    assert read_changes(store, _Feed(None)) is None
    assert store.ci_meta() == {"kind": "checkpoint", "at": "t"}


def test_a_fence_write_keeps_the_cursor() -> None:
    from datetime import UTC, datetime

    from translog_quote import bootstrap
    from translog_quote.pipeline.conversation.fence import record_fence

    store = InMemoryStore()
    seed_cursor(store, "100")
    clock = bootstrap.build_fixed_clock(datetime(2026, 1, 1, tzinfo=UTC))
    record_fence(store, by="Ada", audit_len=0, clock=clock)
    meta = store.ci_meta()
    assert meta is not None and meta["kind"] == "fence" and meta["history_cursor"] == "100"

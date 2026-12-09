"""M4 historical replay over synthetic Redis copies: read-only, shadow only.

No production Redis and no customer mail: every store here is built in the
test from synthetic data, and the only mailbox source is the synthetic one of
the engine tests.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.unit import test_conversation_engine as e
from tests.unit.fake_redis_watch import WatchingRedis
from tests.unit.test_conversation_commit import real_redis  # noqa: F401 - fixture

from translog_quote import bootstrap
from translog_quote.adapters.store.readonly_redis import ReadOnlyRedis, ReadOnlyViolationError
from translog_quote.adapters.store.redis import RedisStore
from translog_quote.domain.conversation import Thread
from translog_quote.domain.conversation.reconciliation import Reconciliation
from translog_quote.domain.conversation.status import BusinessStatus, ConversationStatus
from translog_quote.domain.shipment import RequestSource, ShipmentRecord
from translog_quote.domain.workflow import QuotationRequest, RequestState
from translog_quote.interface import conversation_replay
from translog_quote.pipeline.audit import AuditEvent, AuditEventType

NS = "a-synthetic"
CLOCK = bootstrap.build_fixed_clock(e.T0 + timedelta(days=1))


def _request(rid: str, state: RequestState) -> QuotationRequest:
    return QuotationRequest(
        request_id=rid,
        state=state,
        record=ShipmentRecord(
            request_id=rid, source=RequestSource.EMAIL, origin="FRA", destination="JFK"
        ),
        client_address=e.CLIENT,
    )


def _seed(client: Any) -> None:
    """A synthetic desk: an open enquiry (the engine fixture's r1), a quoted
    one, a legacy-excluded newsletter, a sea hand-over and one ci:status row."""
    store = RedisStore(client, account_id=NS)
    store.save_request(_request("r1", RequestState.VALIDATED))
    store.save_thread(Thread(request_id="r1", message_ids=(e.RFQ.message_id,)))
    store.save_request(_request("r2", RequestState.QUOTATION_SENT))
    store.save_thread(Thread(request_id="r2", message_ids=("<r2@client.example>",)))
    store.save_request(_request("r3", RequestState.RECEIVED))
    store.save_thread(Thread(request_id="r3", message_ids=("<r3@client.example>",)))
    store.save_request(_request("r4", RequestState.MANUAL_REVIEW))
    store.save_thread(Thread(request_id="r4", message_ids=("<r4@client.example>",)))
    client.hset(
        f"translog:store:{NS}:requests:reviews",
        "r3",
        Reconciliation(
            kind="non_quotation",
            by="Ana",
            at=e.T0,
            note="Newsletter.",
            evidence_ids=("<r3@client.example>",),
        ).model_dump_json(),
    )
    for rid in ("r1", "r2", "r3", "r4"):
        client.rpush(
            f"translog:store:{NS}:audit",
            AuditEvent(
                request_id=rid, event=AuditEventType.EMAIL_RECEIVED, at=e.T0
            ).model_dump_json(),
        )
    client.rpush(
        f"translog:store:{NS}:audit",
        AuditEvent(
            request_id="r4",
            event=AuditEventType.MANUAL_REVIEW_ESCALATED,
            at=e.T0,
            detail={"reason": "domestic_lane"},
        ).model_dump_json(),
    )
    client.hset(
        f"translog:store:{NS}:ci:status",
        "r2",
        ConversationStatus(
            request_id="r2", status=BusinessStatus.ACCEPTED, owner="none", version=1
        ).model_dump_json(),
    )


class _Source(e.Source):
    """The engine tests' synthetic mailbox, plus the anchor-thread lookup."""

    def enquiry_thread(self, message_id: str) -> str | None:
        return "t1" if message_id == e.RFQ.message_id else None


def _state(client: Any) -> Any:
    return (
        {k: dict(v) for k, v in client._hashes.items()},
        dict(client._strings),
        {k: list(v) for k, v in client._lists.items()},
    )


def test_the_replay_reads_the_copy_and_writes_nothing_to_it() -> None:
    fake = WatchingRedis()
    _seed(fake)
    before, writes_before = _state(fake), list(fake.commands)
    reader = ReadOnlyRedis(fake)
    report = conversation_replay.replay(
        reader, clock=CLOCK, source_for=lambda _ns: _Source(e.RFQ, e.QUOTE_T2)
    )
    reached = fake.commands[len(writes_before) :]
    assert _state(fake) == before
    assert reached and all(
        c.split()[0] in {"hgetall", "hget", "hmget", "lrange", "get"} for c in reached
    )
    assert set(reader.commands) <= {"hgetall", "hget", "lrange", "scan_iter", "hmget", "get"}
    (account,) = report["accounts"]
    assert account["account"] == NS and account["requests"] == 4
    assert report["read_only"] is True and "M1-B" in report["a1_a2"]
    # Current: the stored row (r2 ACCEPTED) and the legacy derivation.
    assert account["current"]["tiles"]["won"] == 1
    assert account["current"]["tiles"]["excluded"] == 1
    assert account["current"]["by_freight"]["needs_action"]["domestic"] == 1
    # Proposed: the synthetic mailbox shows r1 was quoted in another thread.
    assert {"request_id": "r1", "from": "OPEN", "to": "QUOTED", "owner": "customer"} in account[
        "changes"
    ]
    assert account["delta"]["awaiting_customer"] == 1
    assert account["delta"]["needs_action"] == -1
    assert account["mailbox_source"] == "supplied"


def test_without_a_mailbox_source_nothing_is_read_from_mail() -> None:
    fake = WatchingRedis()
    _seed(fake)
    report = conversation_replay.replay(ReadOnlyRedis(fake), clock=CLOCK)
    (account,) = report["accounts"]
    assert account["mailbox_source"] == "none" and account["analysed"] == {}
    assert account["changes"] == [] and all(d == 0 for d in account["delta"].values())


def test_the_read_only_client_refuses_every_write() -> None:
    reader = ReadOnlyRedis(WatchingRedis())
    for name in ("hset", "hdel", "set", "rpush", "delete", "eval", "pipeline", "hsetnx"):
        with pytest.raises(ReadOnlyViolationError):
            getattr(reader, name)
    assert reader.commands == []


@pytest.mark.parametrize(
    "url",
    [
        "redis://prod.example.com:6379/0",
        "rediss://default:x@eu1.upstash.io:6379",
        "redis://10.0.0.5:6379",
        "http://127.0.0.1:6379",
    ],
)
def test_the_command_refuses_anything_but_a_local_copy(url: str) -> None:
    assert conversation_replay.main(["--redis-url", url]) == 2


def test_the_command_writes_its_report_only_under_evaluation_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    fake = WatchingRedis()
    _seed(fake)
    assert (
        conversation_replay.main(
            ["--redis-url", "redis://127.0.0.1:6390/0", "--out", "elsewhere.json"], client=fake
        )
        == 2
    )
    assert not (tmp_path / "elsewhere.json").exists()
    out = "evaluation/reports/replay.json"
    before = _state(fake)
    assert (
        conversation_replay.main(
            ["--redis-url", "redis://127.0.0.1:6390/0", "--out", out], client=fake
        )
        == 0
    )
    report = json.loads((tmp_path / out).read_text())
    assert report["accounts"][0]["requests"] == 4
    assert set(report["source_commands"]) <= {"hgetall", "hget", "lrange", "scan_iter"}
    assert _state(fake) == before
    text = (tmp_path / out).read_text()
    assert e.CLIENT not in text  # ids, statuses and counts only


def test_the_replay_leaves_a_real_redis_copy_byte_identical(real_redis: Any) -> None:  # noqa: F811
    _seed(real_redis)

    def dump() -> dict[bytes, bytes]:
        return {key: real_redis.dump(key) for key in sorted(real_redis.scan_iter("*"))}

    before = dump()
    reader = ReadOnlyRedis(real_redis)
    report = conversation_replay.replay(
        reader, clock=CLOCK, source_for=lambda _ns: _Source(e.RFQ, e.QUOTE_T2)
    )
    assert dump() == before
    assert report["accounts"][0]["requests"] == 4

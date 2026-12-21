"""M5-S2 Redis persistence: exact command counts, atomic budget, redaction. Synthetic only."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

import pytest
from tests.unit.shadow_support import CANARY, RecordingRedis

from translog_quote.adapters.store.intent_shadow_redis import RedisIntentShadowStore
from translog_quote.domain.conversation.decision import EvidenceRef
from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord

NOW = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)


def _store(
    redis: RecordingRedis, *, limit: int = 3, account: str = "account-a", evidence: bool = False
) -> RedisIntentShadowStore:
    return RedisIntentShadowStore(
        redis,
        account_id=account,
        daily_inspections=limit,
        retention_days=14,
        persist_evidence=evidence,
    )


def _record(message_id: str = "<m1@customer.test>") -> IntentShadowRecord:
    return IntentShadowRecord(
        message_id=message_id,
        regex_intent="uncertain",
        candidate_kind="admit_rfq",
        candidate_rule="I8",
        candidate_reason=f"reason {CANARY}",
        model_outcome="ok",
        evidence=(
            EvidenceRef(
                message_id=message_id, kind="rfq_request", span=CANARY, source="intent_shadow"
            ),
        ),
        at=NOW,
    )


# ------------------------------------------------------------ command counts


def test_a_zero_budget_sends_no_command_at_all() -> None:
    redis = RecordingRedis()
    store = _store(redis, limit=0)
    assert store.charge_inspection(NOW) is False
    assert redis.commands == []


def test_first_message_of_the_day_costs_five_commands() -> None:
    """M5-S3: was three (incr, expire, set); the per-day index adds a zadd and its own expire."""
    redis = RecordingRedis()
    store = _store(redis)
    assert store.charge_inspection(NOW) is True
    store.put(_record())
    assert redis.names == ["incr", "expire", "set", "zadd", "expire"]


def test_later_messages_cost_four_commands() -> None:
    """M5-S3: was two (incr, set); the index adds a zadd and an expire that heals a lost TTL."""
    redis = RecordingRedis()
    store = _store(redis)
    store.charge_inspection(NOW)
    redis.reset()
    assert store.charge_inspection(NOW) is True
    store.put(_record("<m2@customer.test>"))
    assert redis.names == ["incr", "set", "zadd", "expire"]


def test_exhaustion_costs_one_command_then_none_for_the_rest_of_the_day() -> None:
    redis = RecordingRedis()
    store = _store(redis, limit=2)
    assert [store.charge_inspection(NOW), store.charge_inspection(NOW)] == [True, True]
    redis.reset()
    assert store.charge_inspection(NOW) is False
    assert redis.names == ["incr"]
    redis.reset()
    assert [store.charge_inspection(NOW) for _ in range(5)] == [False] * 5
    assert redis.commands == []


def test_a_new_day_starts_a_new_counter() -> None:
    redis = RecordingRedis()
    store = _store(redis, limit=1)
    store.charge_inspection(NOW)
    assert store.charge_inspection(NOW) is False
    redis.reset()
    assert store.charge_inspection(NOW + timedelta(days=1)) is True
    assert redis.names == ["incr", "expire"]


def test_a_failed_budget_command_raises_after_one_attempt_and_grants_nothing() -> None:
    redis = RecordingRedis()
    redis.fail = True
    store = _store(redis)
    with pytest.raises(ConnectionError):
        store.charge_inspection(NOW)
    assert redis.names == ["incr"]


def test_a_failed_record_write_is_one_attempted_command() -> None:
    redis = RecordingRedis()
    store = _store(redis)
    store.charge_inspection(NOW)
    redis.reset()
    redis.fail = True
    with pytest.raises(ConnectionError):
        store.put(_record())
    assert redis.names == ["set"]


# ------------------------------------------------------------ atomic budget


def test_the_budget_is_exact_across_threads() -> None:
    redis = RecordingRedis()
    store = _store(redis, limit=50)
    granted: list[bool] = []
    gate = threading.Barrier(8)

    def work() -> None:
        gate.wait()
        got = [store.charge_inspection(NOW) for _ in range(25)]
        granted.extend(got)

    threads = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sum(granted) == 50


def test_two_processes_and_a_restart_share_one_budget() -> None:
    redis = RecordingRedis()
    first, second = _store(redis, limit=4), _store(redis, limit=4)
    got = [
        first.charge_inspection(NOW),
        second.charge_inspection(NOW),
        first.charge_inspection(NOW),
    ]
    restarted = _store(redis, limit=4)  # a fresh process: in-memory state is gone
    got += [
        restarted.charge_inspection(NOW),
        restarted.charge_inspection(NOW),
        second.charge_inspection(NOW),
    ]
    assert got == [True, True, True, True, False, False]


def test_budgets_and_records_are_scoped_to_the_account() -> None:
    redis = RecordingRedis()
    a, b = _store(redis, limit=1, account="a"), _store(redis, limit=1, account="b")
    assert (
        a.charge_inspection(NOW),
        b.charge_inspection(NOW),
        a.charge_inspection(NOW),
        b.charge_inspection(NOW),
    ) == (True, True, False, False)
    a.put(_record())
    b.put(_record())
    assert len(set(redis.strings)) == 2
    assert len(set(redis.zsets)) == 2
    assert all(":a:ci:ishadow" in k or ":b:ci:ishadow" in k for k in [*redis.strings, *redis.zsets])


# ------------------------------------------------------------ keys and retention


def test_keys_stay_clear_of_every_ledger_the_fence_and_commit_read() -> None:
    redis = RecordingRedis()
    store = _store(redis)
    store.charge_inspection(NOW)
    store.put(_record())
    ledgers = ("ci:status", "ci:decisions", "ci:shadow", "ci:archive", "ci:meta")
    for key in [*redis.values, *redis.strings, *redis.zsets]:
        assert ":ci:ishadow" in key
        assert not key.endswith(ledgers)
        assert "customer.test" not in key, "a message id never appears in a key name"


def test_a_record_carries_its_own_ttl_and_the_counter_expires() -> None:
    redis = RecordingRedis()
    store = _store(redis)
    store.charge_inspection(NOW)
    store.put(_record())
    [(_, ttl)] = redis.strings.values()
    assert ttl == 14 * 86400
    budget = [v for k, v in redis.ttls.items() if "inspections" in k]
    index = [v for k, v in redis.ttls.items() if "ishadow-index" in k]
    assert budget == [2 * 86400]
    assert index == [15 * 86400], "the index outlives the records it names by one day"


# ------------------------------------------------------------ redaction


def test_nothing_derived_from_customer_text_is_stored_by_default() -> None:
    redis = RecordingRedis()
    _store(redis).put(_record())
    [(stored, _)] = redis.strings.values()
    assert CANARY not in stored
    assert IntentShadowRecord.model_validate_json(stored).candidate_reason == ""
    assert IntentShadowRecord.model_validate_json(stored).evidence == ()
    assert IntentShadowRecord.model_validate_json(stored).candidate_kind == "admit_rfq"


def test_the_canary_is_visible_when_evidence_persistence_is_on() -> None:
    """Proves the test above can fail: with persistence enabled the canary is stored."""
    redis = RecordingRedis()
    _store(redis, evidence=True).put(_record())
    [(stored, _)] = redis.strings.values()
    assert CANARY in stored

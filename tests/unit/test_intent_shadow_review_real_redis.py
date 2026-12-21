"""M5-S3 storage against a real Redis, as a user with production's denials.

The Redis double in ``review_support`` proves the logic; only a real server proves the
commands it models: lexicographic range syntax, the ``bytes`` replies of a client built
without ``decode_responses``, the refusal of an empty ``MGET``/``HMGET``, ``HSETNX`` and TTLs.
Skipped when no ``redis-server`` binary exists (CI has one)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from tests.unit.review_support import NOW, record
from tests.unit.test_mailbox_intake_progress import redis_client  # noqa: F401 - fixture

from translog_quote.adapters.store import intent_shadow_keys as keys
from translog_quote.adapters.store.intent_shadow_redis import RedisIntentShadowStore
from translog_quote.adapters.store.intent_shadow_review_redis import RedisShadowReviewStore
from translog_quote.domain.conversation.intent_shadow_review import ShadowVerdict

#: What production's Upstash user refuses (TYPE, SCAN, HKEYS, ACL, KEYS).
RESTRICTED = ["on", ">pw", "~*", "&*", "+@all", "-type", "-scan", "-hkeys", "-acl", "-keys"]
DAY = NOW.strftime("%Y%m%d")


@pytest.fixture
def client(redis_client):  # noqa: F811
    from redis import Redis

    redis_client.execute_command("ACL", "SETUSER", "appuser", *RESTRICTED)
    path = redis_client.connection_pool.connection_kwargs["path"]
    return Redis(unix_socket_path=path, username="appuser", password="pw")


def _writer(client, account="account-a"):
    return RedisIntentShadowStore(
        client,
        account_id=account,
        daily_inspections=1000,
        retention_days=14,
        persist_evidence=False,
    )


def _reader(client, account="account-a"):
    return RedisShadowReviewStore(client, account_id=account, verdict_retention_days=90)


def test_the_round_trip_works_under_the_production_acl(client) -> None:
    writer = _writer(client)
    digests = []
    for i in range(7):
        message_id = f"<m{i}@customer.test>"
        writer.put(record(message_id, at=NOW + timedelta(seconds=i)))
        digests.append(keys.message_digest(message_id))
    reader = _reader(client)
    seen, cursor = [], None
    while True:
        page = reader.page(DAY, cursor, 3, "opa@example.com")
        seen += [i.digest for i in page.items]
        cursor = page.next_cursor
        if cursor is None:
            break
    assert seen == list(reversed(digests))
    assert reader.record(DAY, digests[0]) is not None


def test_an_empty_day_and_an_all_expired_day_never_send_an_empty_multi_key_command(client) -> None:
    reader = _reader(client)
    assert reader.page(DAY, None, 25, "opa@example.com").items == ()
    _writer(client).put(record("<gone@customer.test>"))
    digest = keys.message_digest("<gone@customer.test>")
    client.delete(keys.record_key("account-a", DAY, digest))  # the record expires, the index stays
    page = reader.page(DAY, None, 25, "opa@example.com")
    assert page.items == () and page.scanned == 1


def test_the_cursor_excludes_exactly_what_was_scanned_on_a_real_server(client) -> None:
    writer = _writer(client)
    for i in range(5):
        writer.put(record(f"<m{i}@c.test>", at=NOW + timedelta(seconds=i)))
    reader = _reader(client)
    first = reader.page(DAY, None, 2, "x@y.test")
    second = reader.page(DAY, first.next_cursor, 2, "x@y.test")
    third = reader.page(DAY, second.next_cursor, 2, "x@y.test")
    ids = [i.digest for p in (first, second, third) for i in p.items]
    assert len(ids) == 5 == len(set(ids)) and third.next_cursor is None


def test_ttls_land_on_the_real_keys(client) -> None:
    writer = _writer(client)
    writer.put(record())
    digest = keys.message_digest("<m1@customer.test>")
    assert client.ttl(keys.record_key("account-a", DAY, digest)) == 14 * 86400
    assert client.ttl(keys.index_key("account-a", DAY)) == 15 * 86400
    verdict = ShadowVerdict(
        verdict="unclear", reviewer="opa@example.com", at=NOW, day=DAY, digest=digest,
        regex_intent="uncertain",
    )  # fmt: skip
    reader = _reader(client)
    assert reader.add_verdict(verdict) is True and reader.add_verdict(verdict) is False
    assert client.ttl(keys.verdicts_key("account-a", DAY)) == 90 * 86400
    assert reader.page(DAY, None, 5, "opa@example.com").mine[digest].verdict == "unclear"


def test_accounts_stay_apart_on_a_real_server(client) -> None:
    _writer(client, "account-a").put(record("<only-a@c.test>"))
    assert _reader(client, "account-b").page(DAY, None, 25, "x@y.test").items == ()
    assert _reader(client, "account-b").record(DAY, keys.message_digest("<only-a@c.test>")) is None


def test_concurrent_duplicate_verdicts_create_one_and_always_carry_an_expiry(client) -> None:
    import threading

    _writer(client).put(record("<race@customer.test>"))
    digest = keys.message_digest("<race@customer.test>")
    reader = _reader(client)
    kinds = ["regex_correct", "candidate_correct", "both_wrong", "unclear"]
    barrier = threading.Barrier(12)
    results: list[bool] = []

    def work(i: int) -> None:
        barrier.wait()
        results.append(
            reader.add_verdict(
                ShadowVerdict(
                    verdict=kinds[i % 4],
                    reviewer="opa@example.com",
                    at=NOW,
                    day=DAY,
                    digest=digest,
                    regex_intent="uncertain",
                )  # type: ignore[arg-type]  # fmt: skip
            )
        )

    threads = [threading.Thread(target=work, args=(i,)) for i in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    key = keys.verdicts_key("account-a", DAY)
    assert results.count(True) == 1 and client.hlen(key) == 1
    assert 0 < client.ttl(key) <= 90 * 86400


def test_a_missing_expiry_is_repaired_by_the_next_attempt_on_a_real_server(client) -> None:
    _writer(client).put(record("<heal@customer.test>"))
    digest = keys.message_digest("<heal@customer.test>")
    reader = _reader(client)
    verdict = ShadowVerdict(
        verdict="unclear", reviewer="opa@example.com", at=NOW, day=DAY, digest=digest,
        regex_intent="uncertain",
    )  # fmt: skip
    assert reader.add_verdict(verdict) is True
    key = keys.verdicts_key("account-a", DAY)
    client.persist(key)  # the state a crash between HSETNX and EXPIRE would leave
    assert client.ttl(key) == -1
    assert reader.add_verdict(verdict) is False
    assert 0 < client.ttl(key) <= 90 * 86400
    kept = client.ttl(key)
    assert reader.add_verdict(verdict) is False and client.ttl(key) <= kept, "no extension"

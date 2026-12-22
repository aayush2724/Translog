"""M5-S3 storage: the per-day index, retention, pagination, stale entries, verdicts, exact
command counts and account isolation. Synthetic only, on a Redis double with real semantics."""

from __future__ import annotations

from datetime import timedelta

import pytest
from tests.unit.review_support import CANARY, NOW, FakeClock, KVRedis, record

from translog_quote.adapters.store import intent_shadow_keys as keys
from translog_quote.adapters.store.intent_shadow_redis import RedisIntentShadowStore
from translog_quote.adapters.store.intent_shadow_review_redis import RedisShadowReviewStore
from translog_quote.domain.conversation.intent_shadow_review import ShadowVerdict

DAY = NOW.strftime("%Y%m%d")


def writer(
    redis: KVRedis, account: str = "account-a", *, evidence: bool = False, limit: int = 1000
):
    return RedisIntentShadowStore(
        redis,
        account_id=account,
        daily_inspections=limit,
        retention_days=14,
        persist_evidence=evidence,
    )


def reader(redis: KVRedis, account: str = "account-a") -> RedisShadowReviewStore:
    return RedisShadowReviewStore(redis, account_id=account, verdict_retention_days=90)


def fill(
    redis: KVRedis, n: int, account: str = "account-a", *, evidence: bool = False
) -> list[str]:
    store = writer(redis, account, evidence=evidence)
    digests = []
    for i in range(n):
        message_id = f"<m{i}@customer.test>"
        store.put(record(message_id, at=NOW + timedelta(seconds=i), persisted=evidence))
        digests.append(keys.message_digest(message_id))
    return digests


def verdict(digest: str, who: str = "opa@example.com", day: str = DAY) -> ShadowVerdict:
    return ShadowVerdict(
        verdict="regex_correct",
        reviewer=who,
        at=NOW,
        day=day,
        digest=digest,
        regex_intent="uncertain",
    )


# ------------------------------------------------------------------ the writer's index


def test_the_writer_indexes_every_record_it_stores() -> None:
    redis = KVRedis()
    digests = fill(redis, 3)
    members = redis._zsets[keys.index_key("account-a", DAY)]
    assert sorted(m.decode().split(":")[1] for m in members) == sorted(digests)
    assert all(score == 0 for score in members.values()), "all scores 0: ordering is the member's"


def test_index_failure_never_interrupts_the_writer_and_leaves_the_record_stored() -> None:
    redis = KVRedis()
    redis.fail_names = {"zadd"}
    writer(redis).put(record())  # does not raise
    assert redis.names == ["set", "zadd"], "the record is written first; the index is one attempt"
    assert len(redis.keys_now()) == 1
    redis.fail_names = set()
    page = reader(redis).page(DAY, None, 25, "opa@example.com")
    assert page.items == (), "an unindexed record is not listed (it simply expires on schedule)"


def test_a_failed_index_expiry_does_not_raise_either() -> None:
    redis = KVRedis()
    redis.fail_names = {"expire"}
    writer(redis).put(record())
    assert redis.names == ["set", "zadd", "expire"]


def test_a_failed_record_write_never_reaches_the_index() -> None:
    redis = KVRedis()
    redis.fail_names = {"set"}
    with pytest.raises(ConnectionError):
        writer(redis).put(record())
    assert redis.names == ["set"]


def test_writer_command_counts_are_exactly_five_then_four_and_the_budget_is_unchanged() -> None:
    redis = KVRedis()
    store = writer(redis, limit=3)
    assert store.charge_inspection(NOW) is True
    store.put(record("<a@c.test>"))
    assert redis.names == ["incr", "expire", "set", "zadd", "expire"]
    redis.reset()
    assert store.charge_inspection(NOW) is True
    store.put(record("<b@c.test>"))
    assert redis.names == ["incr", "set", "zadd", "expire"]
    redis.reset()
    assert [store.charge_inspection(NOW), store.charge_inspection(NOW)] == [True, False]
    assert redis.names == ["incr", "incr"], "exhaustion costs one command, then none"


def test_index_size_is_bounded_by_the_daily_budget() -> None:
    redis = KVRedis()
    store = writer(redis, limit=5)
    written = 0
    for i in range(40):
        if store.charge_inspection(NOW):
            store.put(record(f"<m{i}@c.test>"))
            written += 1
    assert written == 5
    assert len(redis._zsets[keys.index_key("account-a", DAY)]) == 5


def test_the_index_outlives_the_records_and_every_write_refreshes_its_ttl() -> None:
    redis = KVRedis()
    store = writer(redis)
    store.put(record("<a@c.test>"))
    index = keys.index_key("account-a", DAY)
    record_key = keys.record_key("account-a", DAY, keys.message_digest("<a@c.test>"))
    assert redis.ttl_of(record_key) == 14 * 86400
    assert redis.ttl_of(index) == 15 * 86400
    redis._expires.pop(index)  # a crash between ZADD and EXPIRE left the key with no TTL
    store.put(record("<b@c.test>"))
    assert redis.ttl_of(index) == 15 * 86400, "the next write heals a lost TTL"


def test_nothing_the_fence_or_commit_reads_is_touched() -> None:
    redis = KVRedis()
    fill(redis, 2)
    reader(redis).add_verdict(verdict(keys.message_digest("<m0@customer.test>")))
    for key in redis.keys_now():
        assert ":ci:ishadow" in key, key
        assert not key.endswith(("ci:status", "ci:decisions", "ci:shadow", "ci:archive", "ci:meta"))
        assert "customer.test" not in key


# ------------------------------------------------------------------ reading a page


def test_a_page_lists_newest_first_with_exact_command_cost() -> None:
    redis = KVRedis()
    digests = fill(redis, 3)
    redis.reset()
    page = reader(redis).page(DAY, None, 25, "opa@example.com")
    assert [i.digest for i in page.items] == list(reversed(digests))
    assert page.next_cursor is None and page.scanned == 3
    assert redis.names == ["zrevrangebylex", "mget", "hmget"], "three commands, however many rows"


def test_an_empty_day_costs_exactly_one_command_and_sends_no_empty_mget() -> None:
    redis = KVRedis()
    page = reader(redis).page(DAY, None, 25, "opa@example.com")
    assert page.items == () and page.next_cursor is None and page.scanned == 0
    assert redis.names == ["zrevrangebylex"]


def test_pagination_covers_every_record_once_in_order_without_repeats() -> None:
    redis = KVRedis()
    digests = fill(redis, 7)
    store, seen, cursor = reader(redis), [], None
    pages = 0
    while True:
        page = store.page(DAY, cursor, 3, "opa@example.com")
        seen += [i.digest for i in page.items]
        pages += 1
        cursor = page.next_cursor
        if cursor is None:
            break
    assert seen == list(reversed(digests))
    assert pages == 3


def test_a_cursor_is_validated_before_any_command_is_sent() -> None:
    redis = KVRedis()
    for bad in (
        "",
        "x",
        "1:2",
        "(+",
        "123456789012:" + "a" * 24,
        "1234567890123:" + "A" * 24,
        "1234567890123:" + "a" * 23,
    ):
        with pytest.raises(ValueError):
            reader(redis).page(DAY, bad, 25, "opa@example.com")
    assert redis.commands == []


def test_an_expired_or_missing_record_is_skipped_and_the_cursor_still_advances() -> None:
    redis = KVRedis()
    digests = fill(redis, 5)
    for gone in digests[2:]:  # the three newest records expire before their index entries do
        redis._strings.pop(keys.record_key("account-a", DAY, gone))
    store = reader(redis)
    first = store.page(DAY, None, 3, "opa@example.com")
    assert first.items == () and first.scanned == 3
    assert first.next_cursor is not None, "a page of nothing but stale entries must still advance"
    second = store.page(DAY, first.next_cursor, 3, "opa@example.com")
    assert [i.digest for i in second.items] == [digests[1], digests[0]]
    assert second.next_cursor is None


def test_a_stale_page_costs_two_commands_and_no_verdict_lookup() -> None:
    redis = KVRedis()
    [only] = fill(redis, 1)
    redis._strings.pop(keys.record_key("account-a", DAY, only))
    redis.reset()
    page = reader(redis).page(DAY, None, 25, "opa@example.com")
    assert page.items == ()
    assert redis.names == ["zrevrangebylex", "mget"]


def test_malformed_members_and_records_are_ignored_not_errors() -> None:
    redis = KVRedis()
    [good] = fill(redis, 1)
    index = keys.index_key("account-a", DAY)
    redis._zsets[index][b"not-a-member"] = 0
    redis._zsets[index][b"9999999999999:" + b"b" * 24] = 0
    redis._strings[keys.record_key("account-a", DAY, "b" * 24)] = b"{not json"
    page = reader(redis).page(DAY, None, 25, "opa@example.com")
    assert [i.digest for i in page.items] == [good]


def test_a_reinspected_message_with_two_index_members_is_listed_once() -> None:
    redis = KVRedis()
    store = writer(redis)
    store.put(record("<dup@c.test>", at=NOW))
    store.put(record("<dup@c.test>", at=NOW + timedelta(minutes=5)))
    assert len(redis._zsets[keys.index_key("account-a", DAY)]) == 2
    page = reader(redis).page(DAY, None, 25, "opa@example.com")
    assert len(page.items) == 1


def test_records_summary_read_is_bounded_and_flags_truncation() -> None:
    redis = KVRedis()
    fill(redis, 12)
    redis.reset()
    items, truncated = reader(redis).records(DAY, 5)
    assert len(items) == 5 and truncated is True
    assert redis.names == ["zrevrangebylex", "mget"]
    redis.reset()
    items, truncated = reader(redis).records(DAY, 50)
    assert len(items) == 12 and truncated is False


def test_a_large_summary_read_uses_chunked_mget_never_more_than_six_commands() -> None:
    redis = KVRedis()
    store = writer(redis)
    for i in range(500):
        store.put(record(f"<m{i}@c.test>", at=NOW + timedelta(seconds=i)))
    redis.reset()
    items, truncated = reader(redis).records(DAY, 500)
    assert len(items) == 500 and truncated is False
    assert redis.names == ["zrevrangebylex", *["mget"] * 5]


# ------------------------------------------------------------------ retention


def test_records_and_index_age_out_on_schedule() -> None:
    clock = FakeClock()
    redis = KVRedis(clock)
    fill(redis, 3)
    clock.advance(days=13, hours=23)
    assert len(reader(redis).page(DAY, None, 25, "x@y.test").items) == 3
    clock.advance(hours=2)  # 14 days and 1 hour: records gone, index (15 days) still there
    page = reader(redis).page(DAY, None, 25, "x@y.test")
    assert page.items == () and page.scanned == 3, "stale index entries are skipped safely"
    clock.advance(days=1)
    assert redis.keys_now() == [], "the index goes too: nothing is left behind"


# ------------------------------------------------------------------ account isolation


def test_one_account_never_sees_another_accounts_records_or_index() -> None:
    redis = KVRedis()
    [mine] = fill(redis, 1, "account-a")
    fill(redis, 2, "account-b")
    page_a = reader(redis, "account-a").page(DAY, None, 25, "x@y.test")
    page_b = reader(redis, "account-b").page(DAY, None, 25, "x@y.test")
    assert len(page_a.items) == 1 and len(page_b.items) == 2
    assert reader(redis, "account-b").record(DAY, mine) is not None, "same message id, own copy"
    assert reader(redis, "account-c").page(DAY, None, 25, "x@y.test").items == ()
    # a digest that exists only in account A cannot be read, or judged, through account B
    only_a = keys.message_digest("<only-a@c.test>")
    writer(redis, "account-a").put(record("<only-a@c.test>"))
    assert reader(redis, "account-b").record(DAY, only_a) is None


def test_the_reader_and_the_writer_derive_the_same_prefix_for_every_account_shape() -> None:
    for account in ("account-a", "account-a-0123456789ab", "default", ""):
        redis = KVRedis()
        writer(redis, account).put(record())
        assert len(reader(redis, account).page(DAY, None, 25, "x@y.test").items) == 1
    # an unset account is the single-account desk's "default", for writer and reader alike
    redis = KVRedis()
    writer(redis, "").put(record())
    assert len(reader(redis, "default").page(DAY, None, 25, "x@y.test").items) == 1


def test_a_hosted_slot_given_to_a_new_address_sees_none_of_the_old_records() -> None:
    redis = KVRedis()
    writer(redis, "account-k-aaaaaaaaaaaa").put(record())
    assert reader(redis, "account-k-aaaaaaaaaaaa").page(DAY, None, 25, "x@y.test").items
    assert not reader(redis, "account-k-bbbbbbbbbbbb").page(DAY, None, 25, "x@y.test").items


# ------------------------------------------------------------------ the single record


def test_reading_one_record_is_one_get_and_a_bad_digest_is_zero_commands() -> None:
    redis = KVRedis()
    [digest] = fill(redis, 1)
    redis.reset()
    assert reader(redis).record(DAY, digest) is not None
    assert redis.names == ["get"]
    redis.reset()
    for bad in ("", "short", "G" * 24, "a" * 25):
        assert reader(redis).record(DAY, bad) is None
    assert redis.commands == []


# ------------------------------------------------------------------ verdicts


def test_a_verdict_is_immutable_per_reviewer_and_a_duplicate_changes_nothing() -> None:
    redis = KVRedis()
    [digest] = fill(redis, 1)
    store = reader(redis)
    redis.reset()
    assert store.add_verdict(verdict(digest)) is True
    assert redis.names == ["hsetnx", "expire"]
    stored = dict(redis._hashes[keys.verdicts_key("account-a", DAY)])
    redis.reset()
    changed = verdict(digest).model_copy(update={"verdict": "both_wrong"})
    assert store.add_verdict(changed) is False
    assert redis.names == ["hsetnx", "ttl"], "a duplicate only checks that the hash can expire"
    assert dict(redis._hashes[keys.verdicts_key("account-a", DAY)]) == stored
    assert store.page(DAY, None, 5, "opa@example.com").mine[digest].verdict == "regex_correct"


def test_reviewers_judge_independently_and_each_sees_only_their_own() -> None:
    redis = KVRedis()
    [digest] = fill(redis, 1)
    store = reader(redis)
    assert store.add_verdict(verdict(digest, "opa@example.com"))
    assert store.add_verdict(
        verdict(digest, "boss@example.com").model_copy(update={"verdict": "unclear"})
    )
    assert store.page(DAY, None, 5, "opa@example.com").mine[digest].verdict == "regex_correct"
    assert store.page(DAY, None, 5, "boss@example.com").mine[digest].verdict == "unclear"
    assert store.page(DAY, None, 5, "nobody@example.com").mine == {}
    assert store.page(DAY, None, 5, "OPA@Example.com").mine, "reviewer identity is case-insensitive"


def test_verdict_ttl_is_the_verdict_retention_not_the_record_retention() -> None:
    redis = KVRedis()
    [digest] = fill(redis, 1)
    reader(redis).add_verdict(verdict(digest))
    assert redis.ttl_of(keys.verdicts_key("account-a", DAY)) == 90 * 86400


def test_a_verdict_holds_labels_only_never_customer_text() -> None:
    redis = KVRedis()
    store = writer(redis, evidence=True)
    store.put(record("<e@c.test>", persisted=True))
    digest = keys.message_digest("<e@c.test>")
    reader(redis).add_verdict(verdict(digest))
    stored = b"".join(redis._hashes[keys.verdicts_key("account-a", DAY)].values()).decode()
    assert CANARY not in stored and "customer.test" not in stored

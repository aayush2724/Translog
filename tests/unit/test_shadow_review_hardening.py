# ruff: noqa: F811
"""M5-S3 final review: Origin/Referer on the verdict POST, concurrent and failing verdict
writes, expired-record attempts, and the retention boundaries. Synthetic data only."""

from __future__ import annotations

import http.client
import json
import threading
from datetime import timedelta
from typing import Any

import pytest
from tests.unit.review_support import NOW, FakeClock, KVRedis, record
from tests.unit.test_shadow_review_http import (
    DAY,
    HELD_MESSAGE,  # noqa: F401
    ROSTER,  # noqa: F401
    Rig,
    jget,
    offline,  # noqa: F401
    post_verdict,
    req,
    rig,  # noqa: F401
    server,  # noqa: F401
    valid,
)

from translog_quote.adapters.store import intent_shadow_keys as keys
from translog_quote.adapters.store.intent_shadow_redis import RedisIntentShadowStore
from translog_quote.adapters.store.intent_shadow_review_redis import RedisShadowReviewStore
from translog_quote.domain.conversation.intent_shadow_review import ShadowVerdict, parse_day
from translog_quote.interface.web import shadow_review

HOST = "127.0.0.1:8080"
SAME = f"http://{HOST}"

# ---------------------------------------------------------------- the pure rule


@pytest.mark.parametrize(
    ("origins", "referers", "fetch", "ok"),
    [
        ([SAME], [], [], True),
        ([], [f"{SAME}/shadow-review"], [], True),
        ([SAME], [f"{SAME}/shadow-review?day=20261220"], ["same-origin"], True),
        ([f"HTTP://{HOST.upper()}"], [], [], True),  # scheme and host are case-insensitive
        ([f"https://{HOST}"], [], [], True),  # the proxy terminates TLS; Host is what must agree
        ([], [], [], False),  # neither header: not the page
        ([], [], ["same-origin"], False),
        (["null"], [], [], False),
        ([""], [], [], False),
        ([" " + SAME], [], [], False),
        ([SAME + " "], [], [], False),
        (["https://evil.example"], [], [], False),
        ([f"http://{HOST}.evil.example"], [], [], False),
        ([f"http://evil.example@{HOST}"], [], [], False),
        ([f"http://user:pw@{HOST}"], [], [], False),
        (["http://127.0.0.1:8081"], [], [], False),  # a different port is a different origin
        (["http://127.0.0.1"], [], [], False),
        (["ftp://127.0.0.1:8080"], [], [], False),
        (["javascript://127.0.0.1:8080"], [], [], False),
        (["//127.0.0.1:8080"], [], [], False),
        (["127.0.0.1:8080"], [], [], False),
        (["http://127.0.0.1:99999999"], [], [], False),
        (["http://[::1"], [], [], False),
        (["http://" + "a" * 600], [], [], False),
        ([SAME], ["https://evil.example/x"], [], False),  # every header present must agree
        (["https://evil.example"], [f"{SAME}/shadow-review"], [], False),
        ([SAME, SAME], [], [], False),  # a duplicated header
        ([SAME], [f"{SAME}/a", f"{SAME}/b"], [], False),
        ([SAME], [], ["cross-site"], False),
        ([SAME], [], ["same-site"], False),
        ([SAME], [], ["none"], False),
        ([SAME], [], ["same-origin", "same-origin"], False),
    ],
)
def test_the_same_origin_rule(
    origins: list[str], referers: list[str], fetch: list[str], ok: bool
) -> None:
    assert shadow_review.same_origin(HOST, origins, referers, fetch) is ok


@pytest.mark.parametrize("host", [None, "", "  "])
def test_a_request_with_no_host_is_never_same_origin(host: str | None) -> None:
    assert shadow_review.same_origin(host, [SAME], [], []) is False


# ---------------------------------------------------------------- the real route


def _post(rig: Rig, cookie: str | None, **kw: Any) -> tuple[int, dict[str, Any]]:
    status, _, text = req(
        rig.desk, "POST", "/api/live/shadow/verdict", cookie=cookie, body=valid(rig), **kw
    )
    return status, json.loads(text)


def _verdict_keys(rig: Rig) -> list[str]:
    return [k for k in rig.kv.keys_now() if "verdicts" in k]


def test_a_same_origin_post_is_accepted_by_origin_or_by_referer(rig: Rig) -> None:
    cookie = rig.cookie("opa@example.com")
    port = rig.desk.server_address[1]
    origin = f"http://127.0.0.1:{port}"
    assert _post(rig, cookie, headers={"Origin": origin})[0] == 201
    other = {"Referer": f"{origin}/shadow-review", "Sec-Fetch-Site": "same-origin"}
    # no Origin at all, as some privacy settings strip it: a same-origin Referer still counts
    status, _, text = req(
        rig.desk,
        "POST",
        "/api/live/shadow/verdict",
        cookie=rig.cookie("bea@example.com"),
        body=valid(rig, digest=rig.digests["account-b"][0]),
        headers=other,
        same_origin=False,
    )
    assert status == 201, text


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Origin": ""},
        {"Origin": "http://127.0.0.1:1"},
        {"Origin": "http://127.0.0.1.evil.example"},
        {"Origin": "not a url"},
        {"Origin": "http://[::1"},
        {"Referer": "https://evil.example/shadow-review"},
        {"Referer": "garbage"},
        {"Origin": "https://evil.example", "Referer": "http://127.0.0.1/"},
        {"Sec-Fetch-Site": "cross-site"},
    ],
)
def test_a_forged_malformed_or_foreign_origin_is_refused_before_anything_is_read(
    rig: Rig, headers: dict[str, str]
) -> None:
    cookie = rig.cookie("opa@example.com")
    rig.kv.reset()
    status, payload = _post(rig, cookie, headers=headers, same_origin=False)
    assert (status, payload) == (403, {"error": "forbidden"})
    assert rig.kv.commands == [] and not _verdict_keys(rig)


def test_a_post_with_neither_origin_nor_referer_is_refused(rig: Rig) -> None:
    rig.kv.reset()
    status, payload = _post(rig, rig.cookie("opa@example.com"), same_origin=False)
    assert (status, payload) == (403, {"error": "forbidden"})
    assert rig.kv.commands == []


def test_a_duplicated_origin_header_is_refused(rig: Rig) -> None:
    cookie = rig.cookie("opa@example.com")
    port = rig.desk.server_address[1]
    body = json.dumps(valid(rig)).encode()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.putrequest("POST", "/api/live/shadow/verdict")
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(len(body)))
        connection.putheader("Cookie", cookie)
        connection.putheader("Origin", f"http://127.0.0.1:{port}")
        connection.putheader("Origin", f"http://127.0.0.1:{port}")
        connection.endheaders(body)
        assert connection.getresponse().status == 403
    finally:
        connection.close()
    assert not _verdict_keys(rig)


def test_the_origin_rule_changes_only_the_verdict_post(rig: Rig) -> None:
    """Reads, the page, sign-in and every other desk POST behave exactly as before: none sends
    an Origin here, and none is refused for lacking one."""
    cookie = rig.cookie("opa@example.com")  # POST /login without an Origin header
    assert jget(rig.desk, "/api/live/shadow/records", cookie)[0] == 200
    assert req(rig.desk, "GET", "/shadow-review", cookie=cookie)[0] == 200
    status, _, _ = req(
        rig.desk, "POST", "/api/live/confirm", cookie=cookie, body={}, same_origin=False
    )
    assert status != 403, "an existing desk POST is not subject to the reviewer's Origin rule"
    out, _, _ = req(
        rig.desk, "POST", "/api/live/shadow/records", cookie=cookie, body={}, same_origin=False
    )
    assert out in (403, 404), "a POST to a read route never reaches the reader"


def test_an_unauthenticated_foreign_post_gets_the_existing_401_not_a_new_answer(rig: Rig) -> None:
    status, _, text = req(
        rig.desk,
        "POST",
        "/api/live/shadow/verdict",
        body={},
        headers={"Origin": "https://evil.example"},
        same_origin=False,
    )
    assert status == 401 and json.loads(text) == {"error": "unauthorized"}


def test_the_origin_rule_still_costs_nothing_when_review_is_off(rig: Rig) -> None:
    rig.desk.review = None
    rig.kv.reset()
    status, _, text = req(
        rig.desk, "POST", "/api/live/shadow/verdict", cookie=rig.cookie("opa@example.com"),
        body={}, same_origin=False,
    )  # fmt: skip
    assert (status, json.loads(text)) == (404, {"error": "not found"})
    assert rig.kv.commands == []


def test_the_page_script_posts_same_origin_through_fetch() -> None:
    """A browser adds Origin to a same-origin fetch POST by itself; the script must not try to
    set or override it (it cannot), and must not use a navigation-style form post."""
    from pathlib import Path

    script = (Path(shadow_review.__file__).parent / "static" / "shadow-review.js").read_text(
        encoding="utf-8"
    )
    assert 'credentials: "same-origin"' in script
    assert '"Origin"' not in script and '"Referer"' not in script
    assert (
        "<form"
        not in (Path(shadow_review.__file__).parent / "static/shadow-review.html").read_text()
    )


# ---------------------------------------------------------------- verdict writes


def _setup(clock: FakeClock | None = None) -> tuple[KVRedis, RedisShadowReviewStore, str]:
    kv = KVRedis(clock)
    RedisIntentShadowStore(
        kv, account_id="account-a", daily_inspections=100, retention_days=14, persist_evidence=False
    ).put(record("<c@customer.test>"))
    digest = keys.message_digest("<c@customer.test>")
    return kv, RedisShadowReviewStore(kv, account_id="account-a", verdict_retention_days=90), digest


def _verdict(digest: str, who: str = "opa@example.com", kind: str = "unclear") -> ShadowVerdict:
    return ShadowVerdict(
        verdict=kind, reviewer=who, at=NOW, day=DAY, digest=digest, regex_intent="uncertain"
    )  # type: ignore[arg-type]


def _no_verdict_lacks_expiry(kv: KVRedis) -> None:
    for key in kv.keys_now():
        if "ishadow-verdicts" in key:
            assert kv.ttl_of(key) is not None, f"{key} has no expiry"


def test_concurrent_duplicate_verdicts_create_exactly_one_and_keep_the_first() -> None:
    kv, store, digest = _setup()
    kinds = ["regex_correct", "candidate_correct", "both_wrong", "unclear"]
    barrier = threading.Barrier(16)
    results: list[bool] = []

    def work(i: int) -> None:
        barrier.wait()
        results.append(store.add_verdict(_verdict(digest, kind=kinds[i % 4])))

    threads = [threading.Thread(target=work, args=(i,)) for i in range(16)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count(True) == 1 and results.count(False) == 15
    [stored] = kv._hashes[keys.verdicts_key("account-a", DAY)].values()
    mine = store.page(DAY, None, 5, "opa@example.com").mine[digest]
    assert json.loads(stored)["verdict"] == mine.verdict
    assert kv.ttl_of(keys.verdicts_key("account-a", DAY)) == 90 * 86400
    _no_verdict_lacks_expiry(kv)


def test_concurrent_verdicts_from_different_reviewers_all_land() -> None:
    kv, store, digest = _setup()
    barrier = threading.Barrier(8)
    results: list[bool] = []

    def work(i: int) -> None:
        barrier.wait()
        results.append(store.add_verdict(_verdict(digest, f"person{i}@example.com")))

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results == [True] * 8
    assert len(kv._hashes[keys.verdicts_key("account-a", DAY)]) == 8
    _no_verdict_lacks_expiry(kv)


def test_concurrent_posts_through_the_server_record_one_verdict(rig: Rig) -> None:
    cookies = [rig.cookie("opa@example.com") for _ in range(8)]
    codes: list[int] = []
    barrier = threading.Barrier(8)

    def work(cookie: str) -> None:
        barrier.wait()
        codes.append(post_verdict(rig.desk, cookie, **valid(rig))[0])

    threads = [threading.Thread(target=work, args=(c,)) for c in cookies]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(codes) == [200] * 7 + [201]
    assert len(rig.kv._hashes[keys.verdicts_key("account-a", DAY)]) == 1
    _no_verdict_lacks_expiry(rig.kv)


def test_a_failed_expiry_takes_the_verdict_back_instead_of_leaving_it_forever() -> None:
    kv, store, digest = _setup()
    kv.fail_names = {"expire"}
    with pytest.raises(ConnectionError):
        store.add_verdict(_verdict(digest))
    assert not kv._hashes.get(keys.verdicts_key("account-a", DAY)), "rolled back"
    kv.fail_names = set()
    assert store.add_verdict(_verdict(digest)) is True, "the reviewer may simply file it again"
    _no_verdict_lacks_expiry(kv)


def test_a_failed_expiry_and_a_failed_rollback_still_surface_and_the_next_attempt_heals() -> None:
    kv, store, digest = _setup()
    kv.fail_names = {"expire", "hdel"}
    with pytest.raises(ConnectionError):
        store.add_verdict(_verdict(digest))
    key = keys.verdicts_key("account-a", DAY)
    assert kv._hashes[key] and kv.ttl_of(key) is None, "the worst case: a hash with no expiry"
    kv.fail_names = set()
    kv.reset()
    assert store.add_verdict(_verdict(digest)) is False, "the verdict itself stays immutable"
    assert kv.names == ["hsetnx", "ttl", "expire"], "a duplicate attempt repairs the missing expiry"
    assert kv.ttl_of(key) == 90 * 86400
    _no_verdict_lacks_expiry(kv)


def test_a_duplicate_does_not_extend_a_healthy_expiry() -> None:
    clock = FakeClock()
    kv, store, digest = _setup(clock)
    store.add_verdict(_verdict(digest))
    clock.advance(days=30)
    kv.reset()
    assert store.add_verdict(_verdict(digest)) is False
    assert kv.names == ["hsetnx", "ttl"]
    assert kv.ttl_of(keys.verdicts_key("account-a", DAY)) == 60 * 86400, "retention keeps counting"


def test_a_duplicate_on_a_key_that_just_expired_does_not_error() -> None:
    clock = FakeClock()
    kv, store, digest = _setup(clock)
    store.add_verdict(_verdict(digest))
    clock.advance(days=91)
    assert store.add_verdict(_verdict(digest)) is True, "a fresh hash, with its own expiry"
    _no_verdict_lacks_expiry(kv)


def test_a_verdict_for_an_expired_or_unknown_record_is_never_written(rig: Rig) -> None:
    cookie = rig.cookie("opa@example.com")
    unknown = "f" * 24
    rig.kv.reset()
    assert post_verdict(rig.desk, cookie, **valid(rig, digest=unknown))[0] == 404
    assert "hsetnx" not in rig.kv.names
    rig.clock.advance(days=14, hours=1)  # the records have expired; the index entries have not
    rig.kv.reset()
    status, payload = post_verdict(rig.desk, cookie, **valid(rig))
    assert (status, payload) == (404, {"error": "not found"})
    assert rig.kv.names == ["get"], "one read, no write"
    assert not _verdict_keys(rig)


def test_a_record_expiring_between_the_check_and_the_write_leaves_a_labels_only_expiring_verdict(
    rig: Rig,
) -> None:
    """The one residual race, pinned: Redis has no check-and-write across two keys without a
    script, so a record that expires in the instant between the read and ``HSETNX`` can still
    take a verdict. It is harmless: labels only, no customer text, and it carries an expiry."""
    cookie = rig.cookie("opa@example.com")
    target = rig.digests["account-a"][0]
    record_key = keys.record_key("account-a", DAY, target)
    original = rig.kv.get

    def vanishing(key: str) -> Any:
        value = original(key)
        if key == record_key:
            rig.kv._strings.pop(record_key, None)
        return value

    rig.kv.get = vanishing  # type: ignore[method-assign]
    assert post_verdict(rig.desk, cookie, **valid(rig, digest=target))[0] == 201
    [stored] = rig.kv._hashes[keys.verdicts_key("account-a", DAY)].values()
    assert "customer.test" not in stored.decode()
    _no_verdict_lacks_expiry(rig.kv)


# ---------------------------------------------------------------- retention boundaries


def test_the_retention_window_edges() -> None:
    today = NOW.date()
    oldest = (today - timedelta(days=14)).strftime("%Y%m%d")
    too_old = (today - timedelta(days=15)).strftime("%Y%m%d")
    tomorrow = (today + timedelta(days=1)).strftime("%Y%m%d")
    assert parse_day(oldest, today=today, retention_days=14) == oldest
    assert parse_day(DAY, today=today, retention_days=14) == DAY
    assert parse_day(too_old, today=today, retention_days=14) is None
    assert parse_day(tomorrow, today=today, retention_days=14) is None


def test_the_record_and_the_index_expire_at_their_own_exact_instants() -> None:
    clock = FakeClock()
    kv = KVRedis(clock)
    RedisIntentShadowStore(
        kv, account_id="account-a", daily_inspections=100, retention_days=14, persist_evidence=False
    ).put(record("<edge@customer.test>"))
    digest = keys.message_digest("<edge@customer.test>")
    rkey = keys.record_key("account-a", DAY, digest)
    ikey = keys.index_key("account-a", DAY)
    reader = RedisShadowReviewStore(kv, account_id="account-a", verdict_retention_days=90)
    clock.advance(days=14, seconds=-1)
    assert kv.get(rkey) is not None and len(reader.page(DAY, None, 5, "x@y.test").items) == 1
    clock.advance(seconds=1)  # exactly 14 days: the record is gone, the index still names it
    assert kv.get(rkey) is None
    page = reader.page(DAY, None, 5, "x@y.test")
    assert page.items == () and page.scanned == 1
    clock.advance(days=1, seconds=-1)
    assert kv._live(ikey) is True
    clock.advance(seconds=1)
    assert kv._live(ikey) is False and kv.keys_now() == []


def test_an_index_write_after_a_midnight_rollover_lands_under_the_records_own_day() -> None:
    kv = KVRedis()
    store = RedisIntentShadowStore(
        kv, account_id="account-a", daily_inspections=100, retention_days=14, persist_evidence=False
    )
    late = NOW.replace(hour=23, minute=59, second=59)
    store.put(record("<late@customer.test>", at=late))
    store.put(record("<early@customer.test>", at=late + timedelta(seconds=2)))
    days = sorted(k.rsplit(":", 1)[-1] for k in kv._zsets)
    assert days == [DAY, (NOW + timedelta(days=1)).strftime("%Y%m%d")]
    for key, members in kv._zsets.items():
        day = key.rsplit(":", 1)[-1]
        for member in members:
            assert kv._strings.get(keys.record_key("account-a", day, member.decode().split(":")[1]))


def test_the_writer_never_touches_authoritative_intake_keys() -> None:
    kv = KVRedis()
    RedisIntentShadowStore(
        kv, account_id="account-a", daily_inspections=100, retention_days=14, persist_evidence=False
    ).put(record("<x@customer.test>"))
    assert all(":ci:ishadow" in k for k in kv.keys_now())
    touched = set(kv.names)
    assert touched <= {"set", "zadd", "expire"}, touched

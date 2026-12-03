"""Invites, consents in flight and disabled slots, on both backends."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.unit.fake_redis import FakeRedis

from translog_quote.interface.web.onboarding_store import (
    PENDING_KEY,
    FileOnboardingStore,
    Invite,
    OnboardingRefused,
    OnboardingStore,
    PendingConsent,
    RedisOnboardingStore,
)

NOW = datetime(2026, 11, 7, 9, 0, tzinfo=UTC)


def make_invite(invite_id: str = "inv1", slot: str = "a", **overrides: Any) -> Invite:
    fields: dict[str, Any] = {
        "id": invite_id,
        "slot": slot,
        "address": "emp@example.com",
        "secret_hash": "hash-of-the-secret",
        "created_by": "admin",
        "created_at": NOW,
        "expires_at": NOW + timedelta(hours=72),
    }
    fields.update(overrides)
    return Invite(**fields)


def make_pending(**overrides: Any) -> PendingConsent:
    fields: dict[str, Any] = {
        "invite_id": "inv1",
        "code_verifier": "verifier-secret",
        "browser_binding": "binding-secret",
        "expires_at": datetime.now(UTC) + timedelta(minutes=10),
    }
    fields.update(overrides)
    return PendingConsent(**fields)


class BrokenRedis:
    def __getattr__(self, name: str) -> Any:
        def fail(*args: object, **kwargs: object) -> None:
            raise ConnectionError("down")

        return fail


@pytest.fixture(params=["redis", "file"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> OnboardingStore:
    if request.param == "redis":
        return RedisOnboardingStore(FakeRedis())
    return FileOnboardingStore(tmp_path)


def test_an_invite_round_trips(store: OnboardingStore) -> None:
    store.put_invite(make_invite())

    assert store.invite("inv1") == make_invite()


def test_an_unknown_invite_is_none(store: OnboardingStore) -> None:
    assert store.invite("nope") is None
    assert store.invite_for_slot("a") is None


def test_a_new_invite_replaces_the_slots_current_one(store: OnboardingStore) -> None:
    store.put_invite(make_invite("old"))
    store.put_invite(make_invite("new"))

    current = store.invite_for_slot("a")
    assert current is not None
    assert current.id == "new"
    assert store.invite("old") is not None


def test_an_invite_can_be_claimed_exactly_once(store: OnboardingStore) -> None:
    store.put_invite(make_invite())

    assert store.claim_invite("inv1", NOW) is True
    assert store.claim_invite("inv1", NOW) is False

    invite = store.invite("inv1")
    assert invite is not None
    assert invite.used_at == NOW


def test_the_invite_repr_hides_the_secret_hash() -> None:
    assert "hash-of-the-secret" not in repr(make_invite())


def test_a_pending_consent_is_taken_once(store: OnboardingStore) -> None:
    pending = make_pending()
    store.put_pending("state-hash", pending, 600)

    assert store.take_pending("state-hash") == pending
    assert store.take_pending("state-hash") is None


def test_an_unknown_state_takes_nothing(store: OnboardingStore) -> None:
    assert store.take_pending("never-issued") is None


def test_the_pending_repr_hides_the_verifier_and_binding() -> None:
    text = repr(make_pending())

    assert "verifier-secret" not in text
    assert "binding-secret" not in text


def test_slots_can_be_disabled_and_enabled(store: OnboardingStore) -> None:
    assert store.disabled_slots() == frozenset()

    store.set_disabled("b", disabled=True)
    store.set_disabled("c", disabled=True)
    assert store.disabled_slots() == frozenset({"b", "c"})

    store.set_disabled("b", disabled=False)
    assert store.disabled_slots() == frozenset({"c"})


def test_the_file_backend_refuses_an_expired_pending_consent(tmp_path: Path) -> None:
    store = FileOnboardingStore(tmp_path)
    store.put_pending("s", make_pending(expires_at=datetime.now(UTC) - timedelta(seconds=1)), 1)

    assert store.take_pending("s") is None


def test_the_file_backend_survives_a_restart(tmp_path: Path) -> None:
    FileOnboardingStore(tmp_path).put_invite(make_invite())
    FileOnboardingStore(tmp_path).set_disabled("d", disabled=True)

    again = FileOnboardingStore(tmp_path)
    assert again.invite("inv1") == make_invite()
    assert again.disabled_slots() == frozenset({"d"})


def test_the_file_backend_is_private(tmp_path: Path) -> None:
    FileOnboardingStore(tmp_path).put_invite(make_invite())

    assert (tmp_path / "onboarding.json").stat().st_mode & 0o777 == 0o600


def test_an_unreadable_file_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "onboarding.json").write_text("{not json", encoding="utf-8")
    store = FileOnboardingStore(tmp_path)

    assert store.invite("inv1") is None
    assert store.take_pending("s") is None
    assert store.disabled_slots() == frozenset()


def test_an_unreadable_file_is_never_overwritten_as_if_it_were_empty(tmp_path: Path) -> None:
    path = tmp_path / "onboarding.json"
    path.write_text("{not json", encoding="utf-8")
    store = FileOnboardingStore(tmp_path)

    with pytest.raises(OnboardingRefused, match="could not be read"):
        store.put_invite(make_invite())
    with pytest.raises(OnboardingRefused, match="could not be read"):
        store.claim_invite("inv1", datetime.now(UTC))
    with pytest.raises(OnboardingRefused, match="could not be read"):
        store.set_disabled("d", disabled=True)

    assert path.read_text(encoding="utf-8") == "{not json"


def test_the_redis_backend_restarts_with_the_same_state() -> None:
    redis = FakeRedis()
    RedisOnboardingStore(redis).put_invite(make_invite())

    assert RedisOnboardingStore(redis).invite("inv1") == make_invite()


def test_a_redis_pending_record_is_keyed_by_the_state_hash_only() -> None:
    redis = FakeRedis()
    RedisOnboardingStore(redis).put_pending("state-hash", make_pending(), 600)

    assert PENDING_KEY.format("state-hash") in redis._strings


def test_a_corrupt_redis_record_reads_as_missing() -> None:
    redis = FakeRedis()
    redis.set("translog:onboard:invite:bad", "{broken")
    redis.set(PENDING_KEY.format("bad"), "{broken")

    store = RedisOnboardingStore(redis)
    assert store.invite("bad") is None
    assert store.take_pending("bad") is None


def test_redis_reads_never_raise_and_writes_say_so() -> None:
    store = RedisOnboardingStore(BrokenRedis())

    assert store.invite("x") is None
    assert store.invite_for_slot("a") is None
    assert store.take_pending("s") is None
    assert store.disabled_slots() == frozenset()
    with pytest.raises(OnboardingRefused):
        store.put_invite(make_invite())
    with pytest.raises(OnboardingRefused):
        store.claim_invite("inv1", NOW)
    with pytest.raises(OnboardingRefused):
        store.put_pending("s", make_pending(), 60)
    with pytest.raises(OnboardingRefused):
        store.set_disabled("a", disabled=True)


def test_a_corrupt_used_marker_reads_as_used_not_as_a_crash(tmp_path: Path) -> None:
    store = FileOnboardingStore(tmp_path)
    store.put_invite(make_invite())
    store.claim_invite("inv1", NOW)
    path = tmp_path / "onboarding.json"
    path.write_text(path.read_text(encoding="utf-8").replace(NOW.isoformat(), "garbage"))

    invite = FileOnboardingStore(tmp_path).invite("inv1")

    assert invite is not None
    assert invite.used_at is not None


def test_a_malformed_pending_entry_is_dropped_instead_of_blocking_new_consents(
    tmp_path: Path,
) -> None:
    store = FileOnboardingStore(tmp_path)
    store.put_pending("old", make_pending(), 60)
    path = tmp_path / "onboarding.json"
    path.write_text(path.read_text(encoding="utf-8").replace("expires_at", "gone"), "utf-8")

    store.put_pending("new", make_pending(), 60)

    assert store.take_pending("new") is not None
    assert store.take_pending("old") is None

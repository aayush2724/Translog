"""The admin console: two rotatable secrets and the audit of their rotations.

What must hold: a rotated secret is stored only as a salted hash and signs the
sessions it protects, so a rotation signs everyone out; the current admin
secret alone authorises either rotation; a refusal stores nothing; the
environment values keep working untouched until a rotation, and again once a
stored hash is deleted (the recovery path); an unreachable shared store fails
closed; and every rotation is audited with a name and never with the secret.

No Google, no Redis: the file store in a temp dir and a fake Redis.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from tests.unit.fake_redis import FakeRedis
from tests.unit.test_multi_account_session import _single_settings

from translog_quote import bootstrap
from translog_quote.interface.jobs.automation import SYSTEM_REQUEST_ID
from translog_quote.interface.web.admin import (
    ADMIN_TOKEN_VAR,
    DASHBOARD_CREDENTIAL_TTL_SECONDS,
    DASHBOARD_TOKEN_VAR,
    AdminConsole,
)
from translog_quote.interface.web.admin_store import (
    MIN_SECRET_CHARS,
    AdminRefused,
    FileAdminStore,
    RedisAdminStore,
    SecretRecord,
    build_admin_store,
    hash_secret,
    verify_secret,
)
from translog_quote.pipeline.audit import AuditEvent, AuditEventType

if TYPE_CHECKING:
    from pathlib import Path

AT = datetime(2026, 10, 30, 9, 0, tzinfo=UTC)
LONG = "a-sufficiently-long-secret-value-01"
ENV_ADMIN = "admin-secret-from-the-environment"
ENV_DESK = "desk-password-from-the-environment"


@pytest.fixture(autouse=True)
def no_environment_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(DASHBOARD_TOKEN_VAR, raising=False)
    monkeypatch.delenv(ADMIN_TOKEN_VAR, raising=False)


@pytest.fixture(params=["file", "redis"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    if request.param == "file":
        return FileAdminStore(tmp_path / "admin")
    return RedisAdminStore(FakeRedis())


def _console(tmp_path: Path) -> AdminConsole:
    return AdminConsole(_single_settings(tmp_path), store=FileAdminStore(tmp_path / "admin"))


def _rotation(kind: str, by: str = "Dana") -> AuditEvent:
    return AuditEvent(
        request_id=SYSTEM_REQUEST_ID,
        event=AuditEventType.ADMIN_SECRET_ROTATED,
        at=AT,
        detail={"kind": kind, "by": by},
    )


class _BrokenRedis:
    """A client whose every call fails — the shared store being unreachable."""

    def __getattr__(self, name: str) -> Any:
        def fail(*_: Any, **__: Any) -> Any:
            raise ConnectionError("redis is down")

        return fail


# --- hashing -----------------------------------------------------------------------


def test_a_secret_hashes_with_a_fresh_salt_and_verifies_in_constant_time() -> None:
    first, second = hash_secret("correct horse battery"), hash_secret("correct horse battery")
    assert first != second, "a fresh salt every time"
    assert first.startswith("scrypt$")
    assert verify_secret("correct horse battery", first)
    assert verify_secret("correct horse battery", second)
    assert not verify_secret("wrong", first)
    assert not verify_secret("anything", "not-a-hash"), "an unreadable hash verifies nothing"


# --- the store ---------------------------------------------------------------------


def test_the_store_keeps_both_secrets_and_the_audit(store: Any) -> None:
    assert store.secret("dashboard") is None and store.secret("admin") is None
    record = SecretRecord(hash=hash_secret("x" * 24), rotated_by="Dana", rotated_at=AT)
    store.set_secret("dashboard", record)
    assert store.secret("dashboard") == record
    assert store.secret("admin") is None, "one kind never stands in for the other"

    assert store.history() == []
    store.record(_rotation("dashboard"))
    store.record(_rotation("admin", by="Ravi"))
    assert store.history() == [_rotation("dashboard"), _rotation("admin", by="Ravi")]
    assert store.history(limit=1) == [_rotation("admin", by="Ravi")], "the newest N"


def test_an_unreachable_shared_store_fails_closed() -> None:
    store = RedisAdminStore(_BrokenRedis())
    assert store.secret("admin") is None, "nothing readable: nothing is in force"
    assert store.history() == []
    with pytest.raises(AdminRefused, match="NOT rotated"):
        store.set_secret(
            "admin", SecretRecord(hash=hash_secret(LONG), rotated_by="Dana", rotated_at=AT)
        )
    store.record(_rotation("admin"))  # a lost audit line never aborts the action


def test_build_follows_the_durable_backend(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings = _single_settings(tmp_path)
    built = build_admin_store(settings)
    assert isinstance(built, FileAdminStore)
    fake = FakeRedis()
    monkeypatch.setattr(bootstrap, "build_redis_client", lambda _s: fake)
    on_redis = settings.model_copy(
        update={"demo": settings.demo.model_copy(update={"durable_backend": "redis"})}
    )
    assert isinstance(build_admin_store(on_redis), RedisAdminStore)


# --- credentials and rotation -------------------------------------------------------


def test_credentials_come_from_the_environment_until_rotated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    console = _console(tmp_path)
    assert console.dashboard_credential() is None
    assert console.admin_credential() is None

    monkeypatch.setenv(DASHBOARD_TOKEN_VAR, ENV_DESK)
    monkeypatch.setenv(ADMIN_TOKEN_VAR, ENV_ADMIN)
    dash = console.dashboard_credential()
    admin = console.admin_credential()
    assert dash is not None and dash.source == "env"
    assert dash.key == ENV_DESK
    assert dash.verify(f" {ENV_DESK} \n"), "whitespace-tolerant like /login"
    assert not dash.verify("nope")
    assert admin is not None and admin.source == "env"


def test_rotation_needs_the_admin_secret_a_name_and_a_long_new_value(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(ADMIN_TOKEN_VAR, ENV_ADMIN)
    console = _console(tmp_path)

    with pytest.raises(AdminRefused, match="current admin secret"):
        console.rotate(kind="dashboard", current="wrong", new=LONG, by="Dana")
    with pytest.raises(AdminRefused, match="named person"):
        console.rotate(kind="dashboard", current=ENV_ADMIN, new=LONG, by="")
    with pytest.raises(AdminRefused, match=f"{MIN_SECRET_CHARS} characters"):
        console.rotate(kind="dashboard", current=ENV_ADMIN, new="short", by="Dana")
    with pytest.raises(AdminRefused, match="kind"):
        console.rotate(kind="other", current=ENV_ADMIN, new=LONG, by="Dana")
    with pytest.raises(AdminRefused, match="differ"):
        console.rotate(kind="admin", current=ENV_ADMIN, new=ENV_ADMIN, by="Dana")
    assert console.dashboard_credential() is None, "nothing was stored by a refusal"
    assert console.store.history() == [], "and nothing was audited"


def test_rotating_the_dashboard_password_changes_the_signing_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(DASHBOARD_TOKEN_VAR, ENV_DESK)
    monkeypatch.setenv(ADMIN_TOKEN_VAR, ENV_ADMIN)
    console = _console(tmp_path)
    before = console.dashboard_credential()
    assert before is not None

    fresh = console.rotate(kind="dashboard", current=ENV_ADMIN, new=LONG, by="Dana")

    assert fresh.source == "admin"
    assert fresh.key != before.key, "sessions signed under the old key are now invalid"
    assert fresh.key.startswith("scrypt$"), "the key is the stored hash, never the secret"
    assert fresh.verify(LONG) and not fresh.verify(ENV_DESK)
    again = console.dashboard_credential()
    assert again is not None and again.key == fresh.key, "the rotation persisted"
    events = console.store.history()
    assert [e.event for e in events] == [AuditEventType.ADMIN_SECRET_ROTATED]
    assert events[0].detail == {"kind": "dashboard", "by": "Dana"}
    assert LONG not in json.dumps([e.detail for e in events]), "the audit never carries the secret"


def test_rotating_the_admin_secret_requires_the_old_one_and_takes_effect_at_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(ADMIN_TOKEN_VAR, ENV_ADMIN)
    console = _console(tmp_path)
    console.rotate(kind="admin", current=ENV_ADMIN, new=LONG, by="Dana")

    with pytest.raises(AdminRefused, match="current admin secret"):
        console.rotate(kind="admin", current=ENV_ADMIN, new=LONG + "x", by="Dana")
    console.rotate(kind="admin", current=LONG, new=LONG + "-second", by="Ravi")
    admin = console.admin_credential()
    assert admin is not None and admin.verify(LONG + "-second") and not admin.verify(LONG)


def test_deleting_the_stored_hash_falls_back_to_the_environment_value(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The documented recovery path when a rotated secret is lost."""
    monkeypatch.setenv(ADMIN_TOKEN_VAR, ENV_ADMIN)
    store = FileAdminStore(tmp_path / "admin")
    console = AdminConsole(_single_settings(tmp_path), store=store)
    console.rotate(kind="admin", current=ENV_ADMIN, new=LONG, by="Dana")
    rotated = console.admin_credential()
    assert rotated is not None and rotated.source == "admin"

    store.path.unlink()  # the operator deletes the stored hash

    admin = console.admin_credential()
    assert admin is not None and admin.source == "env"
    assert admin.verify(ENV_ADMIN) and not admin.verify(LONG)


class _CountingStore(FileAdminStore):
    """A file store that counts reads of the stored secrets and can be told to
    read as unreachable (``None``, as ``RedisAdminStore`` does on a blip)."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.reads = 0
        self.down = False

    def secret(self, kind: Any) -> Any:
        self.reads += 1
        return None if self.down else super().secret(kind)


def test_a_stored_desk_password_is_read_once_per_ttl(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every desk request checks the password; each store read is a billed
    Redis command, so a stored one is reused for a short while."""
    monkeypatch.setenv(ADMIN_TOKEN_VAR, ENV_ADMIN)
    store = _CountingStore(tmp_path / "admin")
    now = [1000.0]
    console = AdminConsole(_single_settings(tmp_path), store=store, monotonic=lambda: now[0])
    console.rotate(kind="dashboard", current=ENV_ADMIN, new=LONG, by="Dana")
    store.reads = 0

    for _ in range(5):
        credential = console.dashboard_credential()
        assert credential is not None and credential.verify(LONG)
    assert store.reads == 1

    now[0] += DASHBOARD_CREDENTIAL_TTL_SECONDS
    console.dashboard_credential()
    assert store.reads == 2, "read again once the TTL has passed"


def test_a_rotation_takes_effect_at_once_despite_the_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(ADMIN_TOKEN_VAR, ENV_ADMIN)
    store = _CountingStore(tmp_path / "admin")
    console = AdminConsole(_single_settings(tmp_path), store=store, monotonic=lambda: 1000.0)
    console.rotate(kind="dashboard", current=ENV_ADMIN, new=LONG, by="Dana")
    assert console.dashboard_credential() is not None  # now cached

    console.rotate(kind="dashboard", current=ENV_ADMIN, new=LONG + "-next", by="Ravi")

    after = console.dashboard_credential()
    assert after is not None and after.verify(LONG + "-next")
    assert not after.verify(LONG), "the old password stops working immediately"


def test_an_unreadable_or_absent_password_is_never_cached(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A blip reads as nothing stored; it must not stick for the TTL, and the
    first good read is used at once."""
    monkeypatch.setenv(ADMIN_TOKEN_VAR, ENV_ADMIN)
    store = _CountingStore(tmp_path / "admin")
    console = AdminConsole(_single_settings(tmp_path), store=store, monotonic=lambda: 1000.0)
    console.rotate(kind="dashboard", current=ENV_ADMIN, new=LONG, by="Dana")
    console._dashboard_cache = None  # as after the TTL
    store.down = True
    assert console.dashboard_credential() is None
    store.down = False
    credential = console.dashboard_credential()
    assert credential is not None and credential.verify(LONG)


def test_state_reports_each_secrets_source_and_the_audit_without_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(ADMIN_TOKEN_VAR, ENV_ADMIN)
    console = _console(tmp_path)
    assert console.state() == {
        "secrets": {
            "dashboard": {"configured": False, "source": None},
            "admin": {"configured": True, "source": "env"},
        },
        "audit": [],
    }

    console.rotate(kind="dashboard", current=ENV_ADMIN, new=LONG, by="Dana")

    state = console.state()
    assert state["secrets"]["dashboard"] == {"configured": True, "source": "admin"}
    assert [(e["event"], e["detail"]) for e in state["audit"]] == [
        ("admin_secret_rotated", {"kind": "dashboard", "by": "Dana"})
    ]
    rendered = json.dumps(state)
    assert LONG not in rendered and ENV_ADMIN not in rendered and "scrypt$" not in rendered


def test_sessions_issued_before_a_rotation_are_all_refused_afterwards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Both session shapes (all-accounts and per-user) signed with the old key die."""
    from translog_quote.interface.web.server import (
        _mint_session,
        _mint_user_session,
        _session_is_valid,
        _session_username,
    )

    monkeypatch.setenv(DASHBOARD_TOKEN_VAR, ENV_DESK)
    monkeypatch.setenv(ADMIN_TOKEN_VAR, ENV_ADMIN)
    console = _console(tmp_path)
    old = console.dashboard_credential()
    assert old is not None
    shared = _mint_session(old.key)
    person = _mint_user_session(old.key, "op@example.test")
    assert _session_is_valid(shared, old.key) and _session_username(person, old.key)

    new = console.rotate(kind="dashboard", current=ENV_ADMIN, new=LONG, by="Dana")

    assert not _session_is_valid(shared, new.key)
    assert not _session_is_valid(person, new.key)
    assert _session_username(person, new.key) is None
    # a session minted under the new key works, and the old password no longer verifies
    assert _session_is_valid(_mint_session(new.key), new.key)
    assert not new.verify(ENV_DESK)

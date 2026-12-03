"""Hosted Gmail mailboxes in the running service: how a connected slot becomes a
polled, sending account, and what stays exactly as it was.

Google is never contacted: the Gmail builders are replaced as in the
multi-account suite, and the encrypted store lives in a temporary directory with
a throwaway key.
"""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any

import pytest
from tests.unit.test_multi_account_session import _write_accounts

from translog_quote import bootstrap
from translog_quote.adapters.credentials import EncryptedFileCredentialStore, new_key
from translog_quote.config import Settings
from translog_quote.config.settings import (
    DemoSettings,
    GmailSettings,
    OnboardingSettings,
    OpenRouterSettings,
    resolve_gmail_accounts,
)
from translog_quote.errors import GmailAuthorizationRevoked
from translog_quote.interface.web.multi_account_session import MultiAccountSession
from translog_quote.interface.web.onboarding import SlotState, build_onboarding_service
from translog_quote.ports.mailbox_credentials import MailboxCredential

# Captured before the autouse fixture below replaces them.
_REAL_SOURCE = bootstrap.build_gmail_email_source
_REAL_SINK = bootstrap.build_gmail_email_sink

CONNECTED_AT = datetime.datetime(2026, 11, 7, 9, 0, tzinfo=datetime.UTC)
SCOPES = frozenset(
    {
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.send",
    }
)


class _Source:
    def fetch_new(self, *, since: Any = None) -> tuple[Any, ...]:
        return ()


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bootstrap, "build_extractor", lambda settings: object())
    monkeypatch.setattr(
        bootstrap, "build_gmail_email_sink", lambda settings, *, account=None: object()
    )
    monkeypatch.setattr(
        bootstrap, "build_gmail_email_source", lambda settings, *, account=None, **_: _Source()
    )
    monkeypatch.setenv(bootstrap.HOSTED_KEY_VAR, new_key(1))
    monkeypatch.delenv(bootstrap.HOSTED_PREVIOUS_KEY_VAR, raising=False)


def _settings(tmp_path: Path, *files: str, hosted: bool = True) -> Settings:
    accounts_dir = tmp_path / "config"
    _write_accounts(accounts_dir, *((name, True) for name in files))
    onboarding = (
        OnboardingSettings(
            public_base_url="https://desk.example",
            google_client_id="client-id",
            google_client_secret="client-secret",  # type: ignore[arg-type]
            credentials_dir=tmp_path / "credentials",
        )
        if hosted
        else OnboardingSettings()
    )
    return Settings(
        openrouter=OpenRouterSettings(api_key="k"),  # type: ignore[arg-type]
        gmail=GmailSettings(
            accounts_dir=accounts_dir,
            test_address="solo@example.com",
            approver_address="ops@example.com",
            send_enabled=True,
        ),
        demo=DemoSettings(state_dir=tmp_path / "state"),
        onboarding=onboarding,
    )


def _store(settings: Settings) -> EncryptedFileCredentialStore:
    store = bootstrap.build_hosted_credential_store(settings)
    assert isinstance(store, EncryptedFileCredentialStore)
    return store


def _connect(settings: Settings, slot: str, address: str | None = None) -> None:
    _store(settings).save(
        slot,
        MailboxCredential(
            address=address or f"{slot}@employees.example",
            refresh_token=f"refresh-{slot}",
            scopes=SCOPES,
            connected_at=CONNECTED_AT,
        ),
    )


def _quiet(session: MultiAccountSession) -> list[str]:
    polled: list[str] = []
    for account_id, live in session.sessions.items():
        live.poll = lambda account_id=account_id: polled.append(account_id)  # type: ignore[method-assign]
    return polled


def _hosted(settings: Settings) -> Any:
    return bootstrap.hosted_account(
        settings, "d", "dana@employees.example", connected_at=CONNECTED_AT
    )


# --- a file-only deployment is untouched ---------------------------------------


def test_without_onboarding_configured_only_file_accounts_are_built(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "alpha", "beta", hosted=False)

    session = MultiAccountSession.build(settings)

    assert list(session.sessions) == ["alpha", "beta"]
    assert {
        live.account.credential_source for live in session.sessions.values() if live.account
    } == {"file"}


def test_without_the_key_onboarding_is_off_and_nothing_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, "alpha")
    monkeypatch.delenv(bootstrap.HOSTED_KEY_VAR)

    session = MultiAccountSession.build(settings)

    assert bootstrap.build_hosted_credential_store(settings) is None
    assert list(session.sessions) == ["alpha"]
    assert build_onboarding_service(settings, session) is None


def test_a_malformed_key_is_refused_at_start_up_not_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, "alpha")
    monkeypatch.setenv(bootstrap.HOSTED_KEY_VAR, "not-a-key")

    with pytest.raises(Exception, match="encryption key"):
        bootstrap.build_hosted_credential_store(settings)


def test_a_file_account_wins_over_a_stored_credential_for_the_same_slot(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "a", "b")
    _connect(settings, "a")
    _connect(settings, "c")

    session = MultiAccountSession.build(settings)

    assert list(session.sessions) == ["a", "b", "c"]
    kinds = {
        slot: live.account.credential_source
        for slot, live in session.sessions.items()
        if live.account
    }
    assert kinds == {"a": "file", "b": "file", "c": "hosted"}


# --- hosted accounts at start-up ----------------------------------------------


def test_a_connected_slot_starts_as_a_hosted_account_reading_from_its_connection(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, "a")
    _connect(settings, "d", "dana@employees.example")

    account = MultiAccountSession.build(settings).sessions["d"].account

    assert account is not None
    assert account.credential_source == "hosted"
    assert account.address == "dana@employees.example"
    assert account.operations_since == CONNECTED_AT
    assert account.approver_address == "ops@example.com"
    assert account.read_token_path != account.send_token_path


def test_an_unreadable_record_leaves_that_slot_out_without_stopping_the_service(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, "a")
    _connect(settings, "d")
    _connect(settings, "e")
    sealed = tmp_path / "credentials" / "d.cred"
    assert sealed.exists(), "the store's file layout changed"
    sealed.write_bytes(b"not a sealed record")

    session = MultiAccountSession.build(settings)

    assert list(session.sessions) == ["a", "e"]


def test_a_hosted_session_that_cannot_be_built_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, "a")
    _connect(settings, "d")

    def refuse(settings: Settings, *, account: Any = None) -> object:
        if account is not None and account.account_id == "d":
            raise RuntimeError("boom")
        return object()

    monkeypatch.setattr(bootstrap, "build_gmail_email_sink", refuse)

    assert list(MultiAccountSession.build(settings).sessions) == ["a"]


# --- connecting while the service runs ----------------------------------------


def test_a_newly_connected_slot_joins_at_the_next_poll_and_not_before(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "a")
    session = MultiAccountSession.build(settings)
    polled = _quiet(session)
    _connect(settings, "d")

    session.connect_hosted("d")

    assert list(session.sessions) == ["a"], "nothing changes outside the poll"
    session.poll()
    assert list(session.sessions) == ["a", "d"]
    session.sessions["d"].poll = lambda: polled.append("d")  # type: ignore[method-assign]
    session.poll()
    assert polled[-2:] == ["a", "d"]


def test_connecting_the_same_slot_twice_adds_one_session(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "a")
    session = MultiAccountSession.build(settings)
    _quiet(session)
    _connect(settings, "d")

    session.connect_hosted("d")
    session.connect_hosted("d")
    session.poll()

    assert list(session.sessions) == ["a", "d"]


def test_connect_without_a_stored_credential_adds_nothing(tmp_path: Path) -> None:
    session = MultiAccountSession.build(_settings(tmp_path, "a"))
    _quiet(session)

    session.connect_hosted("d")
    session.poll()

    assert list(session.sessions) == ["a"]


def test_reconnecting_clears_the_old_refusals_without_rebuilding_the_session(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, "a")
    _connect(settings, "d")
    session = MultiAccountSession.build(settings)
    _quiet(session)
    live = session.sessions["d"]
    live.last_poll_error = "GmailAuthorizationRevoked"
    live._sink = type("Sink", (), {"authorization_revoked": True})()  # type: ignore[assignment]
    assert session.reauth_slots() == {"d"}

    session.connect_hosted("d")
    session.poll()

    assert session.sessions["d"] is live
    assert session.reauth_slots() == frozenset()
    assert live.last_poll_error is None


def test_a_slot_handed_to_a_different_mailbox_gets_a_fresh_session(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "a")
    _connect(settings, "d", "dana@employees.example")
    session = MultiAccountSession.build(settings)
    _quiet(session)
    old = session.sessions["d"]
    assert old.mailbox_address == "dana@employees.example"

    _connect(settings, "d", "erin@employees.example")
    session.connect_hosted("d")
    session.poll()

    assert session.sessions["d"] is not old
    assert session.sessions["d"].mailbox_address == "erin@employees.example"


def test_a_handed_over_slot_does_not_inherit_the_previous_persons_saved_state(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, "a")
    _connect(settings, "d", "dana@employees.example")
    session = MultiAccountSession.build(settings)
    _quiet(session)
    old = session.sessions["d"]

    _connect(settings, "d", "erin@employees.example")
    session.connect_hosted("d")
    session.poll()

    fresh = session.sessions["d"]
    assert old.account is not None and fresh.account is not None
    assert fresh.account.state_id != old.account.state_id
    assert fresh.account.account_id == old.account.account_id == "d"
    assert fresh._durable.directory != old._durable.directory  # type: ignore[attr-defined]
    assert not fresh._durable.all_requests()


def test_the_same_person_keeps_the_same_saved_state_in_any_letter_case(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "a")
    _connect(settings, "d", "dana@employees.example")
    _connect(settings, "e", "Dana@Employees.example")

    first, second = (
        bootstrap.resolve_hosted_accounts(settings, ["d"]),
        (bootstrap.resolve_hosted_accounts(settings, ["e"])),
    )

    assert first[0].state_id.split("-", 1)[1] == second[0].state_id.split("-", 1)[1]
    assert first[0].state_id.startswith("d-")


def test_a_file_account_keeps_its_slot_id_as_its_state_namespace(tmp_path: Path) -> None:
    accounts = resolve_gmail_accounts(_settings(tmp_path, "a"))

    assert accounts[0].state_id == accounts[0].account_id


def test_the_replaced_session_is_closed_so_its_connections_are_released(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "a")
    _connect(settings, "d", "dana@employees.example")
    session = MultiAccountSession.build(settings)
    _quiet(session)
    closed: list[str] = []
    old = session.sessions["d"]
    old.close = lambda: closed.append("old")  # type: ignore[method-assign]

    _connect(settings, "d", "erin@employees.example")
    session.connect_hosted("d")
    session.poll()

    assert closed == ["old"]


def test_a_hosted_mailbox_reads_mail_only_from_its_connection_not_from_the_desk_wide_cutoff(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, "a")
    settings = settings.model_copy(
        update={
            "demo": settings.demo.model_copy(
                update={"operations_since": CONNECTED_AT - datetime.timedelta(days=90)}
            )
        }
    )
    _connect(settings, "d", "dana@employees.example")
    session = MultiAccountSession.build(settings)

    hosted, file_account = session.sessions["d"], session.sessions["a"]
    hosted.resume_operations()
    file_account.resume_operations()

    assert hosted._demonstration.current.last_poll_watermark == CONNECTED_AT
    assert file_account._demonstration.current.last_poll_watermark == (
        CONNECTED_AT - datetime.timedelta(days=90)
    )


def test_the_same_mailbox_in_another_letter_case_keeps_its_session(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "a")
    _connect(settings, "d", "dana@employees.example")
    session = MultiAccountSession.build(settings)
    _quiet(session)
    old = session.sessions["d"]

    _connect(settings, "d", "Dana@Employees.example")
    session.connect_hosted("d")
    session.poll()

    assert session.sessions["d"] is old


def test_a_second_handover_before_the_poll_replaces_the_queued_session(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "a")
    session = MultiAccountSession.build(settings)
    _quiet(session)
    _connect(settings, "d", "dana@employees.example")
    session.connect_hosted("d")
    _connect(settings, "d", "erin@employees.example")
    session.connect_hosted("d")

    session.poll()

    assert session.sessions["d"].mailbox_address == "erin@employees.example"


def test_only_a_refused_grant_marks_a_slot_for_reconnection(tmp_path: Path) -> None:
    session = MultiAccountSession.build(_settings(tmp_path, "a", "b"))
    session.sessions["a"].last_poll_error = "TransientFailure"
    session.sessions["b"].last_poll_error = "GmailAuthorizationRevoked"

    assert session.reauth_slots() == {"b"}


# --- disabling ------------------------------------------------------------------


def test_a_disabled_slot_is_not_polled_but_keeps_its_session(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "a")
    _connect(settings, "d")
    disabled: set[str] = {"d"}
    session = MultiAccountSession.build(settings, disabled=lambda: frozenset(disabled))
    polled = _quiet(session)

    session.poll()
    assert polled == ["a"]
    assert "d" in session.sessions, "pending approvals must keep routing"

    disabled.clear()
    session.poll()
    assert polled[-2:] == ["a", "d"]


def test_an_unreadable_disabled_list_keeps_the_last_known_one(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "a")
    _connect(settings, "d")
    calls = {"n": 0}

    def flaky() -> frozenset[str]:
        calls["n"] += 1
        if calls["n"] > 1:
            raise OSError("redis down")
        return frozenset({"d"})

    session = MultiAccountSession.build(settings, disabled=flaky)
    polled = _quiet(session)

    session.poll()
    session.poll()

    assert polled == ["a", "a"]


def test_a_restart_during_a_redis_outage_holds_hosted_mailboxes_back(tmp_path: Path) -> None:
    # Nothing has ever been read in this process, so "not disabled" cannot be
    # told from "cannot tell": the hosted mailbox waits, the file one does not.
    settings = _settings(tmp_path, "a")
    _connect(settings, "d")
    outage = {"on": True}

    def source() -> frozenset[str]:
        if outage["on"]:
            raise OSError("redis down")
        return frozenset({"d"})

    session = MultiAccountSession.build(settings, disabled=source)
    polled = _quiet(session)

    session.poll()
    session.poll()
    assert polled == ["a", "a"], "a hosted mailbox must not be polled on an unknown state"

    outage["on"] = False
    session.poll()
    assert polled[-1:] == ["a"], "recovery reads the real list: d is disabled, so still skipped"


def test_recovery_after_the_outage_polls_the_enabled_hosted_mailbox(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "a")
    _connect(settings, "d")
    outage = {"on": True}

    def source() -> frozenset[str]:
        if outage["on"]:
            raise OSError("redis down")
        return frozenset()

    session = MultiAccountSession.build(settings, disabled=source)
    polled = _quiet(session)

    session.poll()
    outage["on"] = False
    session.poll()

    assert polled == ["a", "a", "d"]


def test_the_file_store_does_not_read_an_unreadable_file_as_nothing_disabled(
    tmp_path: Path,
) -> None:
    from translog_quote.interface.web.onboarding_store import ONBOARDING_FILE, FileOnboardingStore

    (tmp_path / ONBOARDING_FILE).write_text("{not json", encoding="utf-8")
    store = FileOnboardingStore(tmp_path)

    assert store.disabled_slots() == frozenset()
    with pytest.raises(ValueError):
        store.disabled_slots(strict=True)


# --- the real builders ---------------------------------------------------------


def test_a_hosted_account_with_no_credential_reads_as_revoked_not_as_a_crash(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, "a")

    source = _REAL_SOURCE(settings, account=_hosted(settings))

    with pytest.raises(GmailAuthorizationRevoked):
        source.fetch_new(since=None)


def test_a_hosted_account_builds_its_sink_without_any_token_file(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "a")

    assert _REAL_SINK(settings, account=_hosted(settings)) is not None


def test_a_hosted_account_on_a_service_without_onboarding_is_refused_plainly(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, "a", hosted=False)

    with pytest.raises(Exception, match="not configured"):
        _REAL_SOURCE(settings, account=_hosted(settings))


# --- the service the server attaches --------------------------------------------


def test_the_attached_service_knows_the_file_slots(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "a", "b")
    session = MultiAccountSession.build(settings)

    service = build_onboarding_service(settings, session)

    assert service is not None
    states = {row.slot: row.state for row in service.slot_table()}
    assert states["a"] is SlotState.FILE
    assert states["b"] is SlotState.FILE
    assert states["c"] is SlotState.AVAILABLE


def test_an_address_already_served_by_a_file_account_cannot_be_invited(tmp_path: Path) -> None:
    from translog_quote.interface.web.onboarding import OnboardingRefused

    settings = _settings(tmp_path, "a")
    service = build_onboarding_service(settings, MultiAccountSession.build(settings))
    assert service is not None

    with pytest.raises(OnboardingRefused, match="file-based account"):
        service.create_invite(slot="d", address="A@example.com", operator="admin")


def test_the_disabled_list_never_stops_a_file_account(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "a", "b")
    session = MultiAccountSession.build(settings, disabled=lambda: frozenset({"a"}))
    polled = _quiet(session)

    session.poll()

    assert polled == ["a", "b"]


def test_without_the_key_the_cryptography_package_is_never_imported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, "a")
    monkeypatch.delenv(bootstrap.HOSTED_KEY_VAR)
    monkeypatch.setitem(__import__("sys").modules, "translog_quote.adapters.credentials", None)

    assert bootstrap.build_hosted_credential_store(settings) is None
    assert list(MultiAccountSession.build(settings).sessions) == ["a"]


def test_no_service_for_a_single_account_deployment_or_a_disabled_feature(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, "a")
    plain = _settings(tmp_path / "plain", "a", hosted=False)

    assert build_onboarding_service(settings, object()) is None
    assert build_onboarding_service(plain, MultiAccountSession.build(plain)) is None

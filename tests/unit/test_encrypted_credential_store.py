"""The encrypted credential store and the provider that adapts it."""

from __future__ import annotations

import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from translog_quote.adapters.credentials import (
    EncryptedFileCredentialStore,
    KeyConfigurationError,
    key_ring_from,
    new_key,
    parse_key,
)
from translog_quote.adapters.email.hosted_token import hosted_token_provider
from translog_quote.errors import GmailAuthorizationRevoked, PermanentFailure
from translog_quote.ports.mailbox_credentials import MailboxCredential

SECRET = "1//refresh-token-that-must-never-leak"


def credential(token: str = SECRET) -> MailboxCredential:
    return MailboxCredential(
        address="emp@example.com",
        refresh_token=token,
        scopes=frozenset({"scope-a", "scope-b"}),
        connected_at=datetime(2026, 11, 7, 9, 30, tzinfo=UTC),
    )


@pytest.fixture
def store(tmp_path: Path) -> EncryptedFileCredentialStore:
    return EncryptedFileCredentialStore(tmp_path / "credentials", key_ring_from(new_key(1)))


def test_a_credential_round_trips(store: EncryptedFileCredentialStore) -> None:
    store.save("a", credential())

    assert store.load("a") == credential()


def test_a_slot_with_no_credential_loads_as_none(store: EncryptedFileCredentialStore) -> None:
    assert store.load("b") is None


def test_the_file_holds_no_plaintext_and_is_private(
    store: EncryptedFileCredentialStore, tmp_path: Path
) -> None:
    store.save("a", credential())

    path = tmp_path / "credentials" / "a.cred"
    raw = path.read_bytes()
    assert SECRET.encode() not in raw
    assert b"emp@example.com" not in raw
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert [p.name for p in path.parent.iterdir()] == ["a.cred"]


def test_saving_again_replaces_the_record(store: EncryptedFileCredentialStore) -> None:
    store.save("a", credential("old"))
    store.save("a", credential("new"))

    loaded = store.load("a")
    assert loaded is not None
    assert loaded.refresh_token == "new"


def test_each_record_uses_a_fresh_nonce(
    store: EncryptedFileCredentialStore, tmp_path: Path
) -> None:
    store.save("a", credential())
    first = (tmp_path / "credentials" / "a.cred").read_bytes()
    store.save("a", credential())
    second = (tmp_path / "credentials" / "a.cred").read_bytes()

    assert first != second


def test_a_tampered_record_is_refused_without_leaking(
    store: EncryptedFileCredentialStore, tmp_path: Path
) -> None:
    store.save("a", credential())
    path = tmp_path / "credentials" / "a.cred"
    raw = bytearray(path.read_bytes())
    raw[-1] ^= 0x01
    path.write_bytes(bytes(raw))

    with pytest.raises(PermanentFailure, match="integrity") as excinfo:
        store.load("a")

    assert SECRET not in str(excinfo.value)


def test_a_record_copied_to_another_slot_does_not_open(
    store: EncryptedFileCredentialStore, tmp_path: Path
) -> None:
    store.save("a", credential())
    directory = tmp_path / "credentials"
    (directory / "b.cred").write_bytes((directory / "a.cred").read_bytes())

    with pytest.raises(PermanentFailure):
        store.load("b")


def test_garbage_and_truncated_files_are_refused(
    store: EncryptedFileCredentialStore, tmp_path: Path
) -> None:
    directory = tmp_path / "credentials"
    (directory / "a.cred").write_bytes(b"not a credential")
    (directory / "b.cred").write_bytes(b"TLC1")

    for slot in ("a", "b"):
        with pytest.raises(PermanentFailure):
            store.load(slot)


def test_the_wrong_key_does_not_open_a_record(tmp_path: Path) -> None:
    directory = tmp_path / "credentials"
    EncryptedFileCredentialStore(directory, key_ring_from(new_key(1))).save("a", credential())

    with pytest.raises(PermanentFailure):
        EncryptedFileCredentialStore(directory, key_ring_from(new_key(1))).load("a")


def test_a_rotated_key_still_opens_old_records_until_they_are_rewritten(tmp_path: Path) -> None:
    directory = tmp_path / "credentials"
    old = new_key(1)
    EncryptedFileCredentialStore(directory, key_ring_from(old)).save("a", credential())

    rotated = EncryptedFileCredentialStore(directory, key_ring_from(new_key(2), previous=old))
    assert rotated.load("a") == credential()
    rotated.save("a", credential())

    # Now sealed under key 2: dropping the previous key loses nothing.
    only_new = key_ring_from(new_key(2))
    assert 1 not in only_new.keys
    raw = (directory / "a.cred").read_bytes()
    assert raw[4] == 2


def test_a_record_sealed_under_a_dropped_key_says_so(tmp_path: Path) -> None:
    directory = tmp_path / "credentials"
    EncryptedFileCredentialStore(directory, key_ring_from(new_key(1))).save("a", credential())

    with pytest.raises(PermanentFailure, match="no longer configured"):
        EncryptedFileCredentialStore(directory, key_ring_from(new_key(2))).load("a")


def test_delete_reports_whether_there_was_a_record(store: EncryptedFileCredentialStore) -> None:
    store.save("a", credential())

    assert store.delete("a") is True
    assert store.delete("a") is False
    assert store.load("a") is None


@pytest.mark.parametrize("slot", ["", "../a", "a/b", "A", ".hidden", "a" * 40, "a.cred"])
def test_a_slot_id_cannot_escape_the_directory(
    store: EncryptedFileCredentialStore, slot: str
) -> None:
    with pytest.raises(PermanentFailure, match="valid mailbox slot"):
        store.save(slot, credential())
    with pytest.raises(PermanentFailure, match="valid mailbox slot"):
        store.load(slot)


@pytest.mark.parametrize(
    "value",
    ["", "garbage", "1:", "1:short", "x:" + "A" * 43, "0:" + "A" * 43, "300:" + "A" * 43],
)
def test_a_malformed_key_is_refused_without_echoing_it(value: str) -> None:
    with pytest.raises(KeyConfigurationError) as excinfo:
        parse_key(value)

    assert value not in str(excinfo.value) or value == ""


def test_a_generated_key_parses_and_the_previous_key_must_differ_in_version() -> None:
    key = new_key(3)

    assert parse_key(key)[0] == 3
    with pytest.raises(KeyConfigurationError):
        key_ring_from(key, previous=new_key(3))


def test_the_credential_repr_hides_the_token() -> None:
    assert SECRET not in repr(credential())


# --- the provider ----------------------------------------------------------------


def test_the_provider_pairs_the_stored_token_with_the_current_client(
    store: EncryptedFileCredentialStore,
) -> None:
    store.save("a", credential())

    provide = hosted_token_provider(store, "a", client_id="cid", client_secret="csecret")
    token = provide()

    assert (token.refresh_token, token.client_id, token.client_secret) == (
        SECRET,
        "cid",
        "csecret",
    )


def test_the_provider_reads_a_reconnect_without_being_rebuilt(
    store: EncryptedFileCredentialStore,
) -> None:
    provide = hosted_token_provider(store, "a", client_id="cid", client_secret="cs")
    store.save("a", credential("first"))
    assert provide().refresh_token == "first"

    store.save("a", credential("second"))

    assert provide().refresh_token == "second"


def test_a_credential_for_another_address_is_refused_by_a_session_built_for_the_old_one(
    store: EncryptedFileCredentialStore,
) -> None:
    store.save("a", credential())
    provide = hosted_token_provider(
        store, "a", client_id="cid", client_secret="cs", expected_address="someone@else.example"
    )

    with pytest.raises(GmailAuthorizationRevoked, match="different address") as excinfo:
        provide()

    assert SECRET not in str(excinfo.value)


def test_the_address_check_ignores_letter_case_and_padding(
    store: EncryptedFileCredentialStore,
) -> None:
    store.save("a", credential())
    provide = hosted_token_provider(
        store, "a", client_id="cid", client_secret="cs", expected_address="  EMP@Example.com "
    )

    assert provide().refresh_token == SECRET


def test_a_missing_credential_reads_as_a_revoked_grant(
    store: EncryptedFileCredentialStore,
) -> None:
    provide = hosted_token_provider(store, "a", client_id="cid", client_secret="cs")

    with pytest.raises(GmailAuthorizationRevoked, match="not connected"):
        provide()


def test_an_unreadable_credential_reads_as_a_revoked_grant_without_the_token(
    store: EncryptedFileCredentialStore, tmp_path: Path
) -> None:
    store.save("a", credential())
    (tmp_path / "credentials" / "a.cred").write_bytes(b"corrupt")
    provide = hosted_token_provider(store, "a", client_id="cid", client_secret="cs")

    with pytest.raises(GmailAuthorizationRevoked) as excinfo:
        provide()

    assert SECRET not in str(excinfo.value)

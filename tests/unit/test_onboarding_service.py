"""The onboarding rules end to end, against a fake Google and the real stores."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from tests.unit.fake_redis import FakeRedis

from translog_quote.adapters.credentials import (
    EncryptedFileCredentialStore,
    key_ring_from,
    new_key,
)
from translog_quote.errors import PermanentFailure, TransientFailure
from translog_quote.interface.web.onboarding import (
    SLOT_IDS,
    InviteStatus,
    OnboardingService,
    Outcome,
    SlotState,
    parse_link,
)
from translog_quote.interface.web.onboarding_store import (
    OnboardingRefused,
    RedisOnboardingStore,
)
from translog_quote.pipeline.audit import AuditEvent, AuditEventType
from translog_quote.ports.mailbox_consent import ConsentGrant
from translog_quote.ports.mailbox_credentials import MailboxCredential

SCOPES = frozenset({"read-scope", "send-scope"})
ADDRESS = "emp@example.com"
REFRESH = "1//refresh-secret"
ACCESS = "ya29.access-secret"


class FakeConsent:
    def __init__(self) -> None:
        self.grant = ConsentGrant(access_token=ACCESS, refresh_token=REFRESH, scopes=SCOPES)
        self.address = ADDRESS
        self.exchange_error: Exception | None = None
        self.address_error: Exception | None = None
        self.revoked: list[str] = []
        self.exchanged: list[tuple[str, str]] = []

    def authorization_url(self, *, state: str, code_challenge: str, login_hint: str) -> str:
        return (
            "https://google.test/auth?"
            f"state={state}&code_challenge={code_challenge}&login_hint={login_hint}"
        )

    def exchange_code(self, *, code: str, code_verifier: str) -> ConsentGrant:
        self.exchanged.append((code, code_verifier))
        if self.exchange_error is not None:
            raise self.exchange_error
        return self.grant

    def mailbox_address(self, access_token: str) -> str:
        if self.address_error is not None:
            raise self.address_error
        return self.address

    def revoke(self, token: str) -> bool:
        self.revoked.append(token)
        return True


class RecordingAudit:
    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def record(self, event: AuditEvent) -> None:
        self.events.append(event)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 11, 7, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class Rig:
    def __init__(self, tmp_path: Path) -> None:
        self.clock = Clock()
        self.consent = FakeConsent()
        self.audit = RecordingAudit()
        self.credentials = EncryptedFileCredentialStore(
            tmp_path / "credentials", key_ring_from(new_key(1))
        )
        self.store = RedisOnboardingStore(FakeRedis())
        self.connected: list[str] = []
        self.reauth: frozenset[str] = frozenset()
        self.service = OnboardingService(
            store=self.store,
            credentials=self.credentials,
            consent=self.consent,
            audit=self.audit,  # type: ignore[arg-type]
            public_base_url="https://desk.example",
            required_scopes=SCOPES,
            file_slots=frozenset({"p"}),
            reauth_slots=lambda: self.reauth,
            on_connected=self.connected.append,
            clock=self.clock,
        )

    def invite(self, slot: str = "a", address: str = ADDRESS, *, reauth: bool = False) -> str:
        issued = self.service.create_invite(
            slot=slot, address=address, operator="admin", reauth=reauth
        )
        return issued.url.split("#", 1)[1]

    def begin(self, link: str) -> tuple[str, str]:
        started = self.service.start(link)
        assert started is not None
        state = parse_qs(urlparse(started.url).query)["state"][0]
        return state, started.browser_binding

    def finish(self, link: str, *, code: str = "the-code") -> tuple[Outcome, str | None]:
        state, binding = self.begin(link)
        result = self.service.complete(code=code, state=state, error=None, binding=binding)
        return result.outcome, result.slot

    def event_types(self) -> list[AuditEventType]:
        return [event.event for event in self.audit.events]


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


# --- issuing ------------------------------------------------------------------


def test_an_invite_link_carries_its_secret_in_the_fragment(rig: Rig) -> None:
    issued = rig.service.create_invite(slot="a", address="  Emp@Example.com ", operator="admin")

    base, _, token = issued.url.partition("#")
    assert base == "https://desk.example/onboard"
    assert parse_link(token) is not None
    stored = rig.store.invite_for_slot("a")
    assert stored is not None
    assert stored.address == ADDRESS
    assert token.split(".", 1)[1] not in stored.model_dump_json()
    assert rig.event_types() == [AuditEventType.ONBOARD_INVITED]


@pytest.mark.parametrize("slot", ["q", "", "A", "ab", "../a"])
def test_only_the_sixteen_slots_can_be_invited(rig: Rig, slot: str) -> None:
    with pytest.raises(OnboardingRefused, match="16 mailbox slots"):
        rig.service.create_invite(slot=slot, address=ADDRESS, operator="admin")


def test_a_file_account_slot_is_not_managed_here(rig: Rig) -> None:
    with pytest.raises(OnboardingRefused, match="account files"):
        rig.service.create_invite(slot="p", address=ADDRESS, operator="admin")


@pytest.mark.parametrize("address", ["", "nobody", "a@b", "a b@c.com", "x" * 260 + "@c.com"])
def test_a_bad_address_is_refused(rig: Rig, address: str) -> None:
    with pytest.raises(OnboardingRefused, match="email address"):
        rig.service.create_invite(slot="a", address=address, operator="admin")


def test_a_connected_slot_needs_reconnect_not_a_plain_invite(rig: Rig) -> None:
    rig.finish(rig.invite("a"))

    with pytest.raises(OnboardingRefused, match="already connected"):
        rig.service.create_invite(slot="a", address=ADDRESS, operator="admin")


def test_reconnect_needs_something_to_renew(rig: Rig) -> None:
    with pytest.raises(OnboardingRefused, match="no connection to renew"):
        rig.service.create_invite(slot="a", address=ADDRESS, operator="admin", reauth=True)


def test_one_address_cannot_hold_two_slots(rig: Rig) -> None:
    rig.finish(rig.invite("a"))

    with pytest.raises(OnboardingRefused, match="already connected on slot a"):
        rig.service.create_invite(slot="b", address=ADDRESS, operator="admin")


def test_one_address_cannot_have_two_open_invites(rig: Rig) -> None:
    rig.invite("a")

    with pytest.raises(OnboardingRefused, match="open invite on slot a"):
        rig.service.create_invite(slot="b", address=ADDRESS, operator="admin")


def test_an_expired_invite_does_not_block_the_address(rig: Rig) -> None:
    rig.invite("a")
    rig.clock.now += timedelta(hours=73)

    rig.service.create_invite(slot="b", address=ADDRESS, operator="admin")


# --- the public page ------------------------------------------------------------


def test_a_good_link_shows_the_intended_address(rig: Rig) -> None:
    view = rig.service.inspect(rig.invite())

    assert view is not None
    assert (view.status, view.address) == (InviteStatus.READY, ADDRESS)


@pytest.mark.parametrize("link", ["", "junk", "0123456789abcdef.short", "x.y.z", "."])
def test_a_malformed_link_is_invalid(rig: Rig, link: str) -> None:
    assert rig.service.inspect(link) is None
    assert rig.service.start(link) is None


def test_a_wrong_secret_is_indistinguishable_from_an_unknown_invite(rig: Rig) -> None:
    link = rig.invite()
    invite_id = link.split(".", 1)[0]

    assert rig.service.inspect(f"{invite_id}.{'A' * 43}") is None
    assert rig.service.inspect(f"{'0' * 16}.{'A' * 43}") is None


def test_a_newer_invite_kills_the_older_link(rig: Rig) -> None:
    old = rig.invite("a")
    rig.clock.now += timedelta(hours=73)

    rig.invite("a", address="new@example.com")

    assert rig.service.inspect(old) is None


def test_an_expired_link_says_expired_only_to_its_holder(rig: Rig) -> None:
    link = rig.invite()
    rig.clock.now += timedelta(hours=73)

    view = rig.service.inspect(link)
    assert view is not None
    assert view.status is InviteStatus.EXPIRED
    assert rig.service.start(link) is None


def test_start_hands_over_the_login_hint_a_challenge_and_a_binding(rig: Rig) -> None:
    started = rig.service.start(rig.invite())

    assert started is not None
    query = parse_qs(urlparse(started.url).query)
    assert query["login_hint"] == [ADDRESS]
    assert len(query["code_challenge"][0]) == 43
    assert started.browser_binding not in started.url


def test_existing_pending_invite_works_after_required_scopes_are_upgraded(rig: Rig) -> None:
    rig.service._required = frozenset({"read-scope"})
    link = rig.invite("a")
    invite_id = link.split(".", 1)[0]
    prior = rig.store.invite_for_slot("a")
    assert prior is not None and prior.id == invite_id

    rig.service._required = SCOPES
    outcome, _ = rig.finish(link)

    assert outcome is Outcome.CONNECTED
    current = rig.store.invite_for_slot("a")
    credential = rig.credentials.load("a")
    assert current is not None and current.id == prior.id
    assert credential is not None and credential.scopes == SCOPES


# --- the callback ---------------------------------------------------------------


def test_a_good_consent_connects_the_slot(rig: Rig) -> None:
    link = rig.invite()

    outcome, slot = rig.finish(link)

    assert (outcome, slot) == (Outcome.CONNECTED, "a")
    stored = rig.credentials.load("a")
    assert stored is not None
    assert (stored.address, stored.refresh_token, stored.scopes) == (ADDRESS, REFRESH, SCOPES)
    assert rig.connected == ["a"]
    assert rig.consent.revoked == []
    assert rig.event_types() == [AuditEventType.ONBOARD_INVITED, AuditEventType.ONBOARD_CONNECTED]


def test_the_code_verifier_matches_the_challenge_sent_to_google(rig: Rig) -> None:
    import base64
    import hashlib

    started = rig.service.start(rig.invite())
    assert started is not None
    query = parse_qs(urlparse(started.url).query)

    rig.service.complete(
        code="c", state=query["state"][0], error=None, binding=started.browser_binding
    )

    verifier = rig.consent.exchanged[0][1]
    digest = hashlib.sha256(verifier.encode()).digest()
    assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == query["code_challenge"][0]


def test_a_used_invite_cannot_be_used_again(rig: Rig) -> None:
    link = rig.invite()
    rig.finish(link)

    assert rig.service.start(link) is None
    view = rig.service.inspect(link)
    assert view is not None
    assert view.status is InviteStatus.USED


def test_the_wrong_mailbox_is_revoked_and_stores_nothing(rig: Rig) -> None:
    rig.consent.address = "someone.else@example.com"

    outcome, _ = rig.finish(rig.invite())

    assert outcome is Outcome.WRONG_ACCOUNT
    assert rig.credentials.load("a") is None
    assert rig.consent.revoked == [REFRESH]
    assert rig.connected == []


def test_a_wrong_account_leaves_the_invite_usable_for_a_retry(rig: Rig) -> None:
    link = rig.invite()
    rig.consent.address = "someone.else@example.com"
    rig.finish(link)

    rig.consent.address = ADDRESS
    outcome, _ = rig.finish(link)

    assert outcome is Outcome.CONNECTED


def test_a_missing_scope_is_refused_and_revoked(rig: Rig) -> None:
    rig.consent.grant = ConsentGrant(
        access_token=ACCESS, refresh_token=REFRESH, scopes=frozenset({"read-scope"})
    )

    outcome, _ = rig.finish(rig.invite())

    assert outcome is Outcome.MISSING_SCOPE
    assert rig.credentials.load("a") is None
    assert rig.consent.revoked == [REFRESH]


def test_no_refresh_token_is_refused_and_the_access_token_revoked(rig: Rig) -> None:
    rig.consent.grant = ConsentGrant(access_token=ACCESS, refresh_token=None, scopes=SCOPES)

    outcome, _ = rig.finish(rig.invite())

    assert outcome is Outcome.NO_REFRESH_TOKEN
    assert rig.credentials.load("a") is None
    assert rig.consent.revoked == [ACCESS]


def test_a_refused_profile_lookup_reads_as_a_missing_permission(rig: Rig) -> None:
    rig.consent.address_error = PermanentFailure("profile refused")

    outcome, _ = rig.finish(rig.invite())

    assert outcome is Outcome.MISSING_SCOPE
    # The account behind the grant is unknown, so it could be a live mailbox:
    # nothing is revoked (the token is simply dropped).
    assert rig.consent.revoked == []


def test_an_unreachable_google_leaves_the_invite_for_a_retry(rig: Rig) -> None:
    link = rig.invite()
    rig.consent.address_error = TransientFailure("down")
    first, _ = rig.finish(link)
    rig.consent.address_error = None
    second, _ = rig.finish(link)

    assert (first, second) == (Outcome.UNAVAILABLE, Outcome.CONNECTED)
    assert rig.consent.revoked == [], "the account was never identified, so nothing is revoked"


def test_a_code_exchange_google_refuses_is_an_invalid_state(rig: Rig) -> None:
    rig.consent.exchange_error = PermanentFailure("bad code")

    outcome, _ = rig.finish(rig.invite())

    assert outcome is Outcome.INVALID_STATE
    assert rig.credentials.load("a") is None


def test_a_transient_exchange_failure_is_unavailable(rig: Rig) -> None:
    rig.consent.exchange_error = TransientFailure("down")

    outcome, _ = rig.finish(rig.invite())

    assert outcome is Outcome.UNAVAILABLE


def test_a_denied_consent_is_recorded_and_the_invite_survives(rig: Rig) -> None:
    link = rig.invite()
    state, binding = rig.begin(link)

    result = rig.service.complete(code=None, state=state, error="access_denied", binding=binding)

    assert result.outcome is Outcome.DENIED
    assert rig.consent.exchanged == []
    assert AuditEventType.ONBOARD_DENIED in rig.event_types()
    assert rig.finish(link)[0] is Outcome.CONNECTED


def test_a_state_works_once(rig: Rig) -> None:
    state, binding = rig.begin(rig.invite())
    first = rig.service.complete(code="c", state=state, error=None, binding=binding)
    second = rig.service.complete(code="c", state=state, error=None, binding=binding)

    assert first.outcome is Outcome.CONNECTED
    assert second.outcome is Outcome.INVALID_STATE
    assert len(rig.consent.exchanged) == 1


def test_a_callback_from_another_browser_is_refused_and_spends_the_state(rig: Rig) -> None:
    state, binding = rig.begin(rig.invite())

    foreign = rig.service.complete(code="c", state=state, error=None, binding="not-the-cookie")
    original = rig.service.complete(code="c", state=state, error=None, binding=binding)

    assert foreign.outcome is Outcome.INVALID_STATE
    assert original.outcome is Outcome.INVALID_STATE
    assert rig.consent.exchanged == []


@pytest.mark.parametrize("binding", [None, ""])
def test_a_callback_with_no_binding_cookie_is_refused(rig: Rig, binding: str | None) -> None:
    state, _ = rig.begin(rig.invite())

    result = rig.service.complete(code="c", state=state, error=None, binding=binding)

    assert result.outcome is Outcome.INVALID_STATE


@pytest.mark.parametrize("state", [None, "", "never-issued"])
def test_an_unknown_state_is_refused(rig: Rig, state: str | None) -> None:
    result = rig.service.complete(code="c", state=state, error=None, binding="x")

    assert result.outcome is Outcome.INVALID_STATE


def test_a_consent_that_took_too_long_expires(rig: Rig) -> None:
    state, binding = rig.begin(rig.invite())
    rig.clock.now += timedelta(minutes=11)

    result = rig.service.complete(code="c", state=state, error=None, binding=binding)

    assert result.outcome is Outcome.EXPIRED
    assert rig.consent.exchanged == []


def test_an_invite_that_expired_mid_consent_is_refused(rig: Rig) -> None:
    link = rig.invite()
    state, binding = rig.begin(link)
    rig.clock.now += timedelta(hours=73)

    result = rig.service.complete(code="c", state=state, error=None, binding=binding)

    assert result.outcome is Outcome.EXPIRED
    assert rig.consent.exchanged == []


def test_two_consents_on_one_invite_connect_once(rig: Rig) -> None:
    link = rig.invite()
    first_state, first_binding = rig.begin(link)
    second_state, second_binding = rig.begin(link)

    one = rig.service.complete(code="c", state=first_state, error=None, binding=first_binding)
    two = rig.service.complete(code="c", state=second_state, error=None, binding=second_binding)

    assert one.outcome is Outcome.CONNECTED
    assert two.outcome is Outcome.USED
    assert rig.consent.revoked == [], "the loser must not revoke the grant the winner just stored"


def test_a_storage_failure_revokes_the_grant_and_reports_unavailable(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(rig.credentials, "save", broken)

    outcome, _ = rig.finish(rig.invite())

    assert outcome is Outcome.UNAVAILABLE
    assert rig.consent.revoked == [REFRESH]
    assert rig.connected == []


def test_a_failed_live_pickup_does_not_undo_the_connection(rig: Rig) -> None:
    def broken(slot: str) -> None:
        raise RuntimeError("cannot add session")

    rig.service._on_connected = broken

    outcome, _ = rig.finish(rig.invite())

    assert outcome is Outcome.CONNECTED
    assert rig.credentials.load("a") is not None


def test_reconnecting_replaces_the_credential_without_revoking_at_google(rig: Rig) -> None:
    # Google's revoke can remove the whole grant for this user and client, which
    # would kill the token just saved; the replaced one is normally dead already.
    rig.credentials.save(
        "a",
        MailboxCredential(
            address=ADDRESS,
            refresh_token="1//read-only-refresh",
            scopes=frozenset({"read-scope"}),
            connected_at=rig.clock(),
        ),
    )
    previous = rig.credentials.load("a")
    assert previous is not None and previous.scopes == frozenset({"read-scope"})
    rig.consent.grant = ConsentGrant(
        access_token=ACCESS, refresh_token="1//second-refresh", scopes=SCOPES
    )

    outcome, _ = rig.finish(rig.invite("a", reauth=True))

    assert outcome is Outcome.CONNECTED
    stored = rig.credentials.load("a")
    assert stored is not None
    assert stored.refresh_token == "1//second-refresh"
    assert stored.scopes == SCOPES
    assert rig.consent.revoked == []


def test_failed_scope_upgrade_keeps_the_live_readonly_credential(rig: Rig) -> None:
    rig.credentials.save(
        "a",
        MailboxCredential(
            address=ADDRESS,
            refresh_token="1//old-active-refresh",
            scopes=frozenset({"read-scope"}),
            connected_at=rig.clock(),
        ),
    )
    previous = rig.credentials.load("a")
    assert previous is not None

    rig.consent.grant = ConsentGrant(
        access_token=ACCESS,
        refresh_token="1//insufficient-upgrade-refresh",
        scopes=frozenset({"read-scope"}),
    )
    outcome, _ = rig.finish(rig.invite("a", reauth=True))

    assert outcome is Outcome.MISSING_SCOPE
    assert rig.credentials.load("a") == previous
    assert rig.consent.revoked == []


# --- a refused attempt must never damage a live mailbox ------------------------------

OTHER = "other@example.com"


def _connect_other_slot(rig: Rig, slot: str = "b", address: str = OTHER) -> None:
    rig.consent.address = address
    outcome, _ = rig.finish(rig.invite(slot, address=address))
    assert outcome is Outcome.CONNECTED
    rig.consent.revoked.clear()
    rig.consent.address = ADDRESS


def test_a_wrong_account_that_is_live_on_another_slot_is_not_revoked(rig: Rig) -> None:
    _connect_other_slot(rig, "b", OTHER)
    before = rig.credentials.load("b")
    link = rig.invite("a", address=ADDRESS)
    rig.consent.address = OTHER

    outcome, _ = rig.finish(link)

    assert outcome is Outcome.WRONG_ACCOUNT
    assert rig.consent.revoked == []
    assert rig.credentials.load("a") is None
    assert rig.credentials.load("b") == before
    denied = [e for e in rig.audit.events if e.event is AuditEventType.ONBOARD_DENIED]
    assert denied[-1].detail["revoked"] == "False"


def test_a_wrong_account_nobody_uses_is_still_revoked(rig: Rig) -> None:
    _connect_other_slot(rig, "b", OTHER)
    link = rig.invite("a", address=ADDRESS)
    rig.consent.address = "stranger@example.com"

    outcome, _ = rig.finish(link)

    assert outcome is Outcome.WRONG_ACCOUNT
    assert rig.consent.revoked == [REFRESH]
    denied = [e for e in rig.audit.events if e.event is AuditEventType.ONBOARD_DENIED]
    assert denied[-1].detail["revoked"] == "True"


def test_a_wrong_account_that_a_file_account_serves_is_not_revoked(rig: Rig) -> None:
    rig.service._file_addresses = frozenset({"files@example.com"})
    link = rig.invite("a", address=ADDRESS)
    rig.consent.address = "Files@Example.com"

    outcome, _ = rig.finish(link)

    assert outcome is Outcome.WRONG_ACCOUNT
    assert rig.consent.revoked == []


def test_a_missing_scope_on_a_live_account_is_not_revoked(rig: Rig) -> None:
    _connect_other_slot(rig, "b", OTHER)
    link = rig.invite("a", address=ADDRESS)
    rig.consent.address = OTHER
    rig.consent.grant = ConsentGrant(
        access_token=ACCESS, refresh_token=REFRESH, scopes=frozenset({"read-scope"})
    )

    outcome, _ = rig.finish(link)

    assert outcome is Outcome.MISSING_SCOPE
    assert rig.consent.revoked == []


def test_a_missing_refresh_token_on_a_live_account_is_not_revoked(rig: Rig) -> None:
    _connect_other_slot(rig, "b", OTHER)
    link = rig.invite("a", address=ADDRESS)
    rig.consent.address = OTHER
    rig.consent.grant = ConsentGrant(access_token=ACCESS, refresh_token=None, scopes=SCOPES)

    outcome, _ = rig.finish(link)

    assert outcome is Outcome.NO_REFRESH_TOKEN
    assert rig.consent.revoked == []


def test_an_unreadable_credential_elsewhere_blocks_every_revoke(rig: Rig, tmp_path: Path) -> None:
    link = rig.invite("a", address=ADDRESS)
    (tmp_path / "credentials" / "c.cred").write_bytes(b"not a credential at all, truncated")
    rig.consent.address = "stranger@example.com"

    outcome, _ = rig.finish(link)

    assert outcome is Outcome.WRONG_ACCOUNT
    assert rig.consent.revoked == [], "an unreadable record might belong to that very account"


def test_a_failed_save_on_a_reconnect_does_not_revoke_the_slots_own_grant(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.finish(rig.invite("a"))
    before = rig.credentials.load("a")

    def broken(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(rig.credentials, "save", broken)

    outcome, _ = rig.finish(rig.invite("a", reauth=True))

    assert outcome is Outcome.UNAVAILABLE
    assert rig.consent.revoked == []
    assert rig.credentials.load("a") == before


def test_a_consent_started_on_a_replaced_invite_cannot_finish(rig: Rig) -> None:
    old = rig.invite("a")
    state, binding = rig.begin(old)
    rig.invite("a")

    result = rig.service.complete(code="the-code", state=state, error=None, binding=binding)

    assert result.outcome is Outcome.INVALID_STATE
    assert rig.credentials.load("a") is None
    assert rig.consent.revoked == []


def test_no_secret_reaches_the_audit(rig: Rig) -> None:
    link = rig.invite()
    rig.finish(link)
    rig.consent.address = "other@example.com"
    rig.finish(rig.invite("b", address="third@example.com"))

    dump = " ".join(event.model_dump_json() for event in rig.audit.events)
    for secret in (REFRESH, ACCESS, link, link.split(".", 1)[1], ADDRESS):
        assert secret not in dump


# --- admin actions and the table -------------------------------------------------


def test_disconnect_revokes_deletes_and_audits(rig: Rig) -> None:
    rig.finish(rig.invite())

    confirmed = rig.service.disconnect(slot="a", operator="admin")

    assert confirmed is True
    assert rig.credentials.load("a") is None
    assert rig.consent.revoked == [REFRESH]
    assert rig.event_types()[-1] is AuditEventType.MAILBOX_DISCONNECTED


def test_disconnect_does_not_revoke_an_address_another_slot_still_uses(rig: Rig) -> None:
    rig.finish(rig.invite())
    shared = rig.credentials.load("a")
    assert shared is not None
    rig.credentials.save("b", shared)

    confirmed = rig.service.disconnect(slot="a", operator="admin")

    assert confirmed is False
    assert rig.consent.revoked == []
    assert rig.credentials.load("a") is None
    assert rig.credentials.load("b") == shared


def test_disconnect_does_not_revoke_when_another_record_cannot_be_read(
    rig: Rig, tmp_path: Path
) -> None:
    rig.finish(rig.invite())
    (tmp_path / "credentials" / "e.cred").write_bytes(b"garbage")

    confirmed = rig.service.disconnect(slot="a", operator="admin")

    assert confirmed is False
    assert rig.consent.revoked == []
    assert rig.credentials.load("a") is None


def test_disconnect_clears_the_paused_flag_so_the_next_person_is_not_paused(rig: Rig) -> None:
    rig.finish(rig.invite())
    rig.service.set_disabled(slot="a", disabled=True, operator="admin")

    rig.service.disconnect(slot="a", operator="admin")

    assert "a" not in rig.store.disabled_slots()


def test_a_link_issued_before_a_disconnect_cannot_reconnect_the_slot_afterwards(
    rig: Rig,
) -> None:
    rig.finish(rig.invite())
    stale_link = rig.invite("a", reauth=True)

    rig.service.disconnect(slot="a", operator="admin")

    assert rig.service.start(stale_link) is None
    assert rig.credentials.load("a") is None


def test_a_pending_slot_row_carries_its_address_so_a_new_link_can_be_issued(rig: Rig) -> None:
    rig.invite("b")

    row = next(item for item in rig.service.slot_table() if item.slot == "b")

    assert row.state is SlotState.PENDING_CONNECTION
    assert row.address == ADDRESS


def test_an_invite_replaced_during_the_exchange_is_not_claimed_and_is_discarded(
    rig: Rig,
) -> None:
    old_link = rig.invite("a")
    state, binding = rig.begin(old_link)
    original = rig.consent.mailbox_address

    def replace_then_answer(access_token: str) -> str:
        rig.invite("a", address="someone.else@example.com")
        return original(access_token)

    rig.consent.mailbox_address = replace_then_answer  # type: ignore[method-assign]

    result = rig.service.complete(code="the-code", state=state, error=None, binding=binding)

    assert result.outcome is Outcome.INVALID_STATE
    assert rig.credentials.load("a") is None
    assert rig.connected == []
    assert rig.consent.revoked == [REFRESH], "the stray grant is released: nobody else uses it"


def test_disconnecting_an_empty_slot_is_refused(rig: Rig) -> None:
    with pytest.raises(OnboardingRefused, match="nothing connected"):
        rig.service.disconnect(slot="a", operator="admin")


def test_a_disconnected_slot_can_be_invited_again(rig: Rig) -> None:
    rig.finish(rig.invite("a"))
    rig.service.disconnect(slot="a", operator="admin")

    rig.invite("a")


def test_disable_and_enable_are_audited(rig: Rig) -> None:
    rig.service.set_disabled(slot="a", disabled=True, operator="admin")
    rig.service.set_disabled(slot="a", disabled=False, operator="admin")

    assert rig.event_types() == [AuditEventType.MAILBOX_DISABLED, AuditEventType.MAILBOX_ENABLED]


def test_the_table_has_sixteen_rows_in_the_right_states(rig: Rig, tmp_path: Path) -> None:
    for slot in ("a", "c", "d"):
        rig.consent.address = f"{slot}@example.com"
        assert rig.finish(rig.invite(slot, address=f"{slot}@example.com"))[0] is Outcome.CONNECTED
    rig.invite("b", address="b@example.com")
    rig.reauth = frozenset({"c"})
    rig.service.set_disabled(slot="d", disabled=True, operator="admin")
    (tmp_path / "credentials" / "e.cred").write_bytes(b"garbage")

    rows = {row.slot: row for row in rig.service.slot_table()}

    assert tuple(rows) == SLOT_IDS
    assert rows["a"].state is SlotState.CONNECTED
    assert rows["a"].address == "a@example.com"
    assert rows["b"].state is SlotState.PENDING_CONNECTION
    assert rows["b"].invite_expires_at is not None
    assert rows["c"].state is SlotState.REAUTH_REQUIRED
    assert rows["d"].state is SlotState.DISABLED
    assert rows["e"].state is SlotState.ERROR
    assert rows["f"].state is SlotState.AVAILABLE
    assert rows["p"].state is SlotState.FILE


def test_an_expired_invite_returns_the_slot_to_available(rig: Rig) -> None:
    rig.invite("a")
    rig.clock.now += timedelta(hours=73)

    row = rig.service.slot_table()[0]

    assert row.state is SlotState.AVAILABLE


def test_a_stored_credential_survives_a_service_restart(rig: Rig, tmp_path: Path) -> None:
    rig.finish(rig.invite())

    again = EncryptedFileCredentialStore(tmp_path / "credentials", rig.credentials._ring)
    loaded = again.load("a")
    assert isinstance(loaded, MailboxCredential)
    assert loaded.address == ADDRESS

"""Offline staging uses encrypted synthetic read-only grants."""

import hashlib
import json

import pytest
from tests.unit.test_hosted_accounts import CONNECTED_AT, _settings, _store

from translog_quote import bootstrap
from translog_quote.config.settings import resolve_gmail_accounts
from translog_quote.interface.web.stage_hosted_roster import stage
from translog_quote.ports.mailbox_credentials import MailboxCredential


def prepared(tmp_path, monkeypatch):
    from translog_quote.adapters.credentials import new_key

    monkeypatch.setenv(bootstrap.HOSTED_KEY_VAR, new_key(1))
    settings = _settings(tmp_path)
    boxes = []
    for slot in ("e", "f", "g"):
        address = f"{slot}@employees.example"
        digest = hashlib.sha256(address.encode()).hexdigest()[:12]
        boxes.append(
            {
                "slot": slot,
                "roster_slot": f"account-{slot}",
                "address": address,
                "namespace": f"{slot}-{digest}",
            }
        )
        _store(settings).save(
            slot,
            MailboxCredential(
                address=address,
                refresh_token=f"synthetic-{slot}",
                scopes=frozenset({"https://www.googleapis.com/auth/gmail.readonly"}),
                connected_at=CONNECTED_AT,
            ),
        )
    return settings.model_copy(
        update={
            "gmail": settings.gmail.model_copy(update={"send_enabled": False}),
            "demo": settings.demo.model_copy(
                update={"history_manifest_json": json.dumps({"mailboxes": boxes})}
            ),
        }
    )


def test_stages_readonly_roster_and_preserves_grants(tmp_path, monkeypatch):
    settings = prepared(tmp_path, monkeypatch)
    before = {
        p.name: p.read_bytes() for p in settings.onboarding.credentials_dir.iterdir() if p.is_file()
    }
    stage(settings)
    stage(settings)
    accounts = resolve_gmail_accounts(settings)
    assert [a.account_id for a in accounts] == ["e", "f", "g"]
    assert all(a.credential_source == "hosted" for a in accounts)
    assert all(a.query == settings.gmail.query for a in accounts)
    assert before == {
        p.name: p.read_bytes() for p in settings.onboarding.credentials_dir.iterdir() if p.is_file()
    }


def test_stages_upgraded_send_grant_while_application_sending_is_disabled(
    tmp_path, monkeypatch
):
    settings = prepared(tmp_path, monkeypatch)
    full_scopes = bootstrap.hosted_required_scopes(settings)
    _store(settings).save(
        "g",
        MailboxCredential(
            address="g@employees.example",
            refresh_token="synthetic",
            scopes=full_scopes,
            connected_at=CONNECTED_AT,
        ),
    )
    stage(settings)
    accounts = resolve_gmail_accounts(settings)
    assert [account.account_id for account in accounts] == ["e", "f", "g"]
    assert _store(settings).load("g").scopes == full_scopes


def test_rejects_unexpected_scope_even_when_read_and_send_are_present(tmp_path, monkeypatch):
    settings = prepared(tmp_path, monkeypatch)
    _store(settings).save(
        "g",
        MailboxCredential(
            address="g@employees.example",
            refresh_token="synthetic",
            scopes=bootstrap.hosted_required_scopes(settings) | {"unexpected-scope"},
            connected_at=CONNECTED_AT,
        ),
    )
    with pytest.raises(ValueError, match="hosted mailbox grant"):
        stage(settings)
    assert not list(settings.gmail.accounts_dir.glob("*.json"))


def test_consent_always_requests_read_and_send_while_sending_is_off(tmp_path, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    from tests.unit.test_hosted_accounts import _settings

    settings = prepared(tmp_path, monkeypatch)
    assert settings.gmail.send_enabled is False
    expected = frozenset(
        {
            "https://www.googleapis.com/auth/gmail.readonly",
            "https://www.googleapis.com/auth/gmail.send",
        }
    )
    assert bootstrap.hosted_required_scopes(settings) == expected

    configured = _settings(tmp_path / "oauth")
    configured = configured.model_copy(
        update={"gmail": configured.gmail.model_copy(update={"send_enabled": False})}
    )
    consent = bootstrap.build_mailbox_consent(configured)
    assert consent is not None
    query = parse_qs(
        urlsplit(
            consent.authorization_url(
                state="state", code_challenge="challenge", login_hint="employee@example.com"
            )
        ).query
    )
    assert frozenset(query["scope"][0].split()) == expected
    assert query["include_granted_scopes"] == ["false"]


def test_full_scope_active_mailboxes_still_use_disabled_email_sinks(tmp_path, monkeypatch):
    from translog_quote.interface.web.live_session import build_live_session
    from translog_quote.pipeline.outbound import DisabledEmailSink

    settings = prepared(tmp_path, monkeypatch)
    settings = settings.model_copy(
        update={"demo": settings.demo.model_copy(update={"startup_mode": "operations"})}
    )
    _store(settings).save(
        "g",
        MailboxCredential(
            address="g@employees.example",
            refresh_token="synthetic-upgraded",
            scopes=bootstrap.hosted_required_scopes(settings),
            connected_at=CONNECTED_AT,
        ),
    )
    stage(settings)
    monkeypatch.setattr(bootstrap, "build_extractor", lambda _: object())
    monkeypatch.setattr(bootstrap, "build_gmail_email_source", lambda *args, **kwargs: object())
    session = build_live_session(settings)
    try:
        assert set(session.sessions) == {"e", "f", "g"}
        assert all(
            isinstance(mailbox._sink, DisabledEmailSink)
            for mailbox in session.sessions.values()
        )
    finally:
        session.close()


def test_bundle_free_operations_startup_with_readonly_grants(tmp_path, monkeypatch):
    from translog_quote.interface.web.live_session import build_live_session
    from translog_quote.pipeline.outbound import DisabledEmailSink

    settings = prepared(tmp_path, monkeypatch)
    settings = settings.model_copy(
        update={"demo": settings.demo.model_copy(update={"startup_mode": "operations"})}
    )
    stage(settings)
    monkeypatch.setattr(bootstrap, "build_extractor", lambda settings: object())
    monkeypatch.setattr(
        bootstrap,
        "build_gmail_email_sink",
        lambda *args, **kwargs: pytest.fail("outbound transport constructed"),
    )
    monkeypatch.setattr(bootstrap, "build_gmail_email_source", lambda *args, **kwargs: object())
    session = build_live_session(settings)
    try:
        assert set(session.sessions) == {"e", "f", "g"}
        for _slot, live in session.sessions.items():
            assert isinstance(live._sink, DisabledEmailSink)
            assert live.operations_mode
            assert live._demonstration.current.last_poll_watermark == CONNECTED_AT
    finally:
        session.close()


def test_operations_guard_accepts_bundle_free_and_rejects_legacy_bundle():
    import runpy
    from pathlib import Path

    guard = runpy.run_path(
        str(Path(__file__).resolve().parents[2] / "deploy/railway/intake-predeploy-guard.py")
    )
    env = {"TRANSLOG_" + key: "synthetic" for key in guard["REQUIRED"]}
    env.update(guard["FLAGS"])
    env.update(
        {
            "TRANSLOG_HOSTED_ROSTER_STAGING": "true",
            "TRANSLOG_QUEUE__REDIS_URL": "rediss://synthetic-user:synthetic-password@redis.invalid:6379/0",
            "TRANSLOG_DEMO__HISTORY_MANIFEST_JSON": json.dumps(
                {
                    "mailboxes": [
                        {"slot": slot, "namespace": namespace}
                        for slot, namespace in guard["NAMESPACES"].items()
                    ]
                }
            ),
        }
    )

    def verify():
        pinned = {k: v for k, v in env.items() if k not in guard["DIGEST_EXCLUDE"]}
        digest = hashlib.sha256(
            json.dumps(pinned, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        guard["verify"](env, digest)

    verify()
    env["TRANSLOG_ONBOARDING__RECONNECT_ONLY"] = "false"
    env["TRANSLOG_ONBOARDING__ACTIVE_SLOTS"] = '["f","g"]'
    verify()
    for invalid in ("[]", '["f","f"]', '["x"]', '"fg"'):
        env["TRANSLOG_ONBOARDING__ACTIVE_SLOTS"] = invalid
        with pytest.raises(ValueError, match="active hosted roster"):
            verify()
    env["TRANSLOG_ONBOARDING__ACTIVE_SLOTS"] = '["f","g"]'
    env["TRANSLOG_ONBOARDING__RECONNECT_ONLY"] = "invalid"
    with pytest.raises(ValueError, match="invalid reconnect-only"):
        verify()
    env["TRANSLOG_ONBOARDING__RECONNECT_ONLY"] = "false"
    env["TRANSLOG_GMAIL__SEND_ENABLED"] = "true"
    with pytest.raises(ValueError, match="flags"):
        verify()
    env["TRANSLOG_GMAIL__SEND_ENABLED"] = "false"
    env["TRANSLOG_SECRET_FILES_TGZ_B64"] = "synthetic-legacy-bundle"
    with pytest.raises(ValueError, match="legacy credential"):
        verify()


def partial_settings(tmp_path, monkeypatch):
    settings = prepared(tmp_path, monkeypatch)
    _store(settings).delete("e")
    return settings.model_copy(
        update={
            "onboarding": settings.onboarding.model_copy(update={"active_slots": ("f", "g")}),
            "demo": settings.demo.model_copy(update={"startup_mode": "operations"}),
        }
    )


def test_partial_roster_keeps_e_history_and_existing_invite(tmp_path, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    from tests.unit.fake_redis import FakeRedis
    from tests.unit.test_historical_viewer import ReadTripwire, key, seed
    from tests.unit.test_onboarding_service import FakeConsent

    from translog_quote.interface.web.historical import HistoricalProvider
    from translog_quote.interface.web.history_store import HistoryManifest, RedisHistoryReader
    from translog_quote.interface.web.live_session import build_live_session
    from translog_quote.interface.web.onboarding import Outcome, build_reconnection_service
    from translog_quote.pipeline.outbound import DisabledEmailSink
    from translog_quote.ports.mailbox_consent import ConsentGrant

    settings = partial_settings(tmp_path, monkeypatch)
    manifest = HistoryManifest.model_validate_json(settings.demo.history_manifest_json)
    redis = FakeRedis()
    for box in manifest.mailboxes:
        seed(redis, box)
    history = HistoricalProvider(manifest, RedisHistoryReader(ReadTripwire(redis)))
    e = next(box for box in manifest.mailboxes if box.slot == "e")
    original_watermark = redis.get(key(e, "watermark"))

    consent = FakeConsent()
    consent.address = e.address
    consent.grant = ConsentGrant(
        access_token="synthetic-access",
        refresh_token="synthetic-refresh",
        scopes=bootstrap.hosted_required_scopes(settings),
    )
    monkeypatch.setattr(bootstrap, "build_mailbox_consent", lambda _: consent)
    reconnect = settings.model_copy(
        update={
            "onboarding": settings.onboarding.model_copy(
                update={"active_slots": None, "reconnect_only": True}
            ),
            "demo": settings.demo.model_copy(
                update={"history_only": True, "maintenance_read_only": True}
            ),
        }
    )
    link = (
        build_reconnection_service(reconnect, history)
        .create_invite(slot="e", address=e.address, operator="Admin")
        .url.split("#", 1)[1]
    )

    history.require_replay_watermarks(("f", "g"))
    stage(settings)
    monkeypatch.setattr(bootstrap, "build_extractor", lambda _: object())
    monkeypatch.setattr(bootstrap, "build_gmail_email_source", lambda *a, **k: object())
    monkeypatch.setattr(
        bootstrap,
        "build_gmail_email_sink",
        lambda *a, **k: pytest.fail("outbound transport constructed"),
    )
    live = build_live_session(settings)
    try:
        service = build_reconnection_service(settings, history)
        started = service.start(link)
        state = parse_qs(urlsplit(started.url).query)["state"][0]
        callback = {
            "code": "synthetic",
            "state": state,
            "error": None,
            "binding": started.browser_binding,
        }
        assert service.complete(**callback).outcome == Outcome.CONNECTED
        assert service.complete(**callback).outcome == Outcome.INVALID_STATE
        assert (settings.onboarding.credentials_dir / "pending-grants/e.cred").is_file()
        assert _store(settings).load("e") is None
        assert set(live.sessions) == {"f", "g"}
        assert all(
            isinstance(session._sink, DisabledEmailSink) for session in live.sessions.values()
        )
        rows = {row["account"]: row for row in history.view(live).availability}
        assert rows["e"]["source"] == "historical"
        assert rows["e"]["available"] and not rows["e"]["gmail_connected"]
        assert rows["f"]["source"] == rows["g"]["source"] == "live"
        assert redis.get(key(e, "watermark")) == original_watermark
    finally:
        live.close()
    redis.delete(key(e, "watermark"))
    fresh = HistoricalProvider(manifest, RedisHistoryReader(ReadTripwire(redis)))
    with pytest.raises(ValueError, match="replay watermark"):
        fresh.require_replay_watermarks(("e", "f", "g"))


def test_fg_scope_upgrade_is_staged_without_replacing_live_credentials(
    tmp_path, monkeypatch
):
    from urllib.parse import parse_qs, urlsplit

    from tests.unit.fake_redis import FakeRedis
    from tests.unit.test_historical_viewer import ReadTripwire, seed
    from tests.unit.test_onboarding_service import FakeConsent

    from translog_quote.interface.web.historical import HistoricalProvider
    from translog_quote.interface.web.history_store import HistoryManifest, RedisHistoryReader
    from translog_quote.interface.web.live_session import build_live_session
    from translog_quote.interface.web.onboarding import Outcome, build_reconnection_service
    from translog_quote.pipeline.outbound import DisabledEmailSink
    from translog_quote.ports.mailbox_consent import ConsentGrant

    settings = partial_settings(tmp_path, monkeypatch)
    manifest = HistoryManifest.model_validate_json(settings.demo.history_manifest_json)
    redis = FakeRedis()
    for mailbox in manifest.mailboxes:
        seed(redis, mailbox)
    history = HistoricalProvider(manifest, RedisHistoryReader(ReadTripwire(redis)))
    store = _store(settings)
    original = store.load("f")
    assert original is not None

    consent = FakeConsent()
    f_box = next(box for box in manifest.mailboxes if box.slot == "f")
    consent.address = f_box.address
    consent.grant = ConsentGrant(
        access_token="new-access",
        refresh_token="new-refresh",
        scopes=bootstrap.hosted_required_scopes(settings),
    )
    monkeypatch.setattr(bootstrap, "build_mailbox_consent", lambda _: consent)
    stage(settings)
    monkeypatch.setattr(bootstrap, "build_extractor", lambda _: object())
    monkeypatch.setattr(bootstrap, "build_gmail_email_source", lambda *a, **k: object())
    monkeypatch.setattr(
        bootstrap,
        "build_gmail_email_sink",
        lambda *a, **k: pytest.fail("outbound transport constructed"),
    )
    live = build_live_session(settings)
    active_f_session = live.sessions["f"]
    try:
        service = build_reconnection_service(settings, history)
        link = service.create_invite(
            slot="f", address=f_box.address, operator="Admin", reauth=True
        ).url.split("#", 1)[1]
        started = service.start(link)
        assert started is not None
        state = parse_qs(urlsplit(started.url).query)["state"][0]
        result = service.complete(
            code="synthetic",
            state=state,
            error=None,
            binding=started.browser_binding,
        )

        assert result.outcome is Outcome.CONNECTED
        assert (settings.onboarding.credentials_dir / "pending-grants/f.cred").is_file()
        assert store.load("f") == original
        assert live.sessions["f"] is active_f_session
        assert set(live.sessions) == {"f", "g"}
        assert all(
            isinstance(mailbox._sink, DisabledEmailSink)
            for mailbox in live.sessions.values()
        )
    finally:
        live.close()


@pytest.mark.parametrize("fault", ["missing_grant", "extra_grant", "extra_file", "wrong_metadata"])
def test_partial_roster_fails_closed(tmp_path, monkeypatch, fault):
    settings = partial_settings(tmp_path, monkeypatch)
    accounts = settings.gmail.accounts_dir
    if fault == "missing_grant":
        _store(settings).delete("g")
    elif fault == "extra_grant":
        (settings.onboarding.credentials_dir / "e.cred").write_bytes(b"unexpected")
    elif fault == "extra_file":
        (accounts / "account-e.json").write_text("{}")
    else:
        stage(settings)
        path = accounts / "account-f.json"
        payload = json.loads(path.read_text())
        payload["query"] = "unexpected query"
        path.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="inventory|unexpected roster"):
        stage(settings)

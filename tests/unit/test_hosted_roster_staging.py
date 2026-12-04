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


def test_rejects_send_grant_before_staging(tmp_path, monkeypatch):
    settings = prepared(tmp_path, monkeypatch)
    _store(settings).save(
        "g",
        MailboxCredential(
            address="g@employees.example",
            refresh_token="synthetic",
            scopes=frozenset(
                {
                    "https://www.googleapis.com/auth/gmail.readonly",
                    "https://www.googleapis.com/auth/gmail.send",
                }
            ),
            connected_at=CONNECTED_AT,
        ),
    )
    with pytest.raises(ValueError, match="read-only"):
        stage(settings)
    assert not list(settings.gmail.accounts_dir.glob("*.json"))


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
    env["TRANSLOG_SECRET_FILES_TGZ_B64"] = "synthetic-legacy-bundle"
    with pytest.raises(ValueError, match="legacy credential"):
        verify()

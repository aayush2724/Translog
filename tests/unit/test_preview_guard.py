"""The hosted preview refuses to start next to anything real."""

from __future__ import annotations

import pytest

from translog_quote.interface.web.preview_guard import enforce

OK = {"TRANSLOG_PREVIEW": "true", "TRANSLOG_DASHBOARD_TOKEN": "x" * 20}


def test_not_a_preview_is_untouched() -> None:
    assert enforce({"TRANSLOG_QUEUE__REDIS_URL": "redis://x"}, live=True, public_bind=True) is None


def test_clean_preview_starts() -> None:
    env = {**OK, "RAILWAY_ENVIRONMENT_ID": "e", "RAILWAY_ENVIRONMENT_NAME": "staging"}
    assert enforce(env, live=False, public_bind=True) is None


@pytest.mark.parametrize(
    "extra",
    [
        {"TRANSLOG_QUEUE__REDIS_URL": "redis://secret"},
        {"TRANSLOG_GMAIL__SEND_ENABLED": "false"},
        {"TRANSLOG_WEBCARGO__MODE": "browser"},
        {"TRANSLOG_ONBOARDING__GOOGLE_CLIENT_SECRET": "s"},
        {"REDIS_URL": "redis://secret"},
        {"OPENROUTER_API_KEY": "k"},
        {"RAILWAY_ENVIRONMENT_ID": "e", "RAILWAY_ENVIRONMENT_NAME": "production"},
    ],
)
def test_anything_real_is_refused_without_echoing_values(extra: dict[str, str]) -> None:
    message = enforce({**OK, **extra}, live=False, public_bind=True)
    assert message and "Refusing to start" in message
    assert not any(v in message for v in extra.values() if len(v) > 3 and v not in extra)


def test_live_mode_and_short_token_are_refused() -> None:
    assert "live mode" in (enforce(OK, live=True, public_bind=False) or "")
    short = {"TRANSLOG_PREVIEW": "1", "TRANSLOG_DASHBOARD_TOKEN": "short"}
    assert "16+" in (enforce(short, live=False, public_bind=True) or "")
    assert enforce(short, live=False, public_bind=False) is None


def test_the_real_entry_point_rejects_live_and_production_credentials(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from translog_quote.interface.web.__main__ import main

    for key, value in OK.items():
        monkeypatch.setenv(key, value)
    assert main(["--live"]) == 2
    monkeypatch.setenv("TRANSLOG_QUEUE__REDIS_URL", "redis://never-printed")
    assert main([]) == 2
    out = capsys.readouterr().out
    assert "Refusing to start the preview" in out and "never-printed" not in out

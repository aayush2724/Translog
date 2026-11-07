"""Hosted-onboarding settings: off by default, origin-only, no secret default."""

from __future__ import annotations

import pytest
from pydantic import SecretStr, ValidationError

from translog_quote.config import OnboardingSettings, Settings


def test_onboarding_is_off_and_secretless_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(__import__("os").environ):
        if key.startswith("TRANSLOG_"):
            monkeypatch.delenv(key, raising=False)

    onboarding = Settings(_env_file=None).onboarding  # type: ignore[call-arg]

    assert onboarding.configured is False
    assert onboarding.public_base_url is None
    assert onboarding.google_client_id is None
    assert onboarding.google_client_secret is None
    assert onboarding.redirect_uri is None


def test_all_three_values_are_needed_to_be_configured() -> None:
    full = OnboardingSettings(
        public_base_url="https://desk.example.com",
        google_client_id="id",
        google_client_secret=SecretStr("s"),
    )
    assert full.configured is True
    assert full.redirect_uri == "https://desk.example.com/onboard/callback"
    assert OnboardingSettings(public_base_url="https://desk.example.com").configured is False


def test_the_secret_is_not_printed() -> None:
    settings = OnboardingSettings(google_client_secret=SecretStr("hunter2-not-real"))
    assert "hunter2-not-real" not in repr(settings)


@pytest.mark.parametrize(
    "value",
    [
        "http://desk.example.com",
        "ftp://desk.example.com",
        "desk.example.com",
        "https://desk.example.com/app",
        "https://desk.example.com?x=1",
        "https://desk.example.com#frag",
        "https://user:pw@desk.example.com",
    ],
)
def test_a_base_url_that_is_not_a_plain_https_origin_is_refused(value: str) -> None:
    with pytest.raises(ValidationError):
        OnboardingSettings(public_base_url=value)


def test_a_trailing_slash_is_normalised_and_local_http_is_allowed() -> None:
    assert (
        OnboardingSettings(public_base_url="https://desk.example.com/").public_base_url
        == "https://desk.example.com"
    )
    assert (
        OnboardingSettings(public_base_url="http://localhost:8080").redirect_uri
        == "http://localhost:8080/onboard/callback"
    )

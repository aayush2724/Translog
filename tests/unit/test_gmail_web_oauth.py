"""The hosted Google consent adapter, against a mocked Google. No network."""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from translog_quote.adapters.email.gmail import GMAIL_READONLY_SCOPE
from translog_quote.adapters.email.gmail_send import GMAIL_SEND_SCOPE
from translog_quote.adapters.email.gmail_web_oauth import (
    GOOGLE_AUTH_URL,
    GOOGLE_REVOKE_URL,
    REQUIRED_SCOPES,
    GoogleWebConsent,
)
from translog_quote.errors import PermanentFailure, TransientFailure

REDIRECT = "https://desk.example.com/onboard/callback"

Handler = Callable[[httpx.Request], httpx.Response]


def consent_with(handler: Handler | None = None) -> GoogleWebConsent:
    client = httpx.Client(transport=httpx.MockTransport(handler)) if handler else None
    return GoogleWebConsent(
        client_id="web-client-id",
        client_secret="web-client-secret",
        redirect_uri=REDIRECT,
        client=client,
    )


def test_the_authorization_url_asks_for_exactly_the_two_scopes_and_offline_access() -> None:
    url = consent_with().authorization_url(
        state="st", code_challenge="chal", login_hint="Emp@Example.com"
    )

    parts = urlsplit(url)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == GOOGLE_AUTH_URL
    assert set(query["scope"].split()) == {GMAIL_READONLY_SCOPE, GMAIL_SEND_SCOPE}
    assert REQUIRED_SCOPES == (GMAIL_READONLY_SCOPE, GMAIL_SEND_SCOPE)
    assert query["access_type"] == "offline"
    assert query["prompt"] == "consent"
    assert query["include_granted_scopes"] == "false"
    assert query["response_type"] == "code"
    assert query["code_challenge_method"] == "S256"
    assert query["code_challenge"] == "chal"
    assert query["state"] == "st"
    assert query["redirect_uri"] == REDIRECT
    assert query["login_hint"] == "Emp@Example.com"
    assert "client_secret" not in query


def test_the_code_exchange_sends_the_verifier_and_reads_the_granted_scopes() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "access_token": "at-1",
                "refresh_token": "rt-1",
                "scope": f"{GMAIL_READONLY_SCOPE} {GMAIL_SEND_SCOPE}",
            },
        )

    grant = consent_with(handler).exchange_code(code="the-code", code_verifier="ver")

    form = parse_qs(seen[0].content.decode())
    assert str(seen[0].url) == "https://oauth2.googleapis.com/token"
    assert form["grant_type"] == ["authorization_code"]
    assert form["code"] == ["the-code"]
    assert form["code_verifier"] == ["ver"]
    assert form["redirect_uri"] == [REDIRECT]
    assert grant.refresh_token == "rt-1"
    assert grant.access_token == "at-1"
    assert grant.scopes == {GMAIL_READONLY_SCOPE, GMAIL_SEND_SCOPE}


def test_a_grant_without_a_refresh_token_says_so() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "at", "scope": GMAIL_SEND_SCOPE})

    grant = consent_with(handler).exchange_code(code="c", code_verifier="v")

    assert grant.refresh_token is None
    assert grant.scopes == {GMAIL_SEND_SCOPE}


def test_a_grant_never_prints_its_tokens() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "secret-at", "refresh_token": "secret-rt"})

    grant = consent_with(handler).exchange_code(code="c", code_verifier="v")

    assert "secret-at" not in repr(grant)
    assert "secret-rt" not in repr(grant)


def test_a_refused_code_is_permanent_and_names_only_the_error_code() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant", "error_description": "x"})

    with pytest.raises(PermanentFailure, match="invalid_grant") as excinfo:
        consent_with(handler).exchange_code(code="reused", code_verifier="v")

    assert "web-client-secret" not in str(excinfo.value)
    assert "reused" not in str(excinfo.value)


@pytest.mark.parametrize("status", [429, 500, 503])
def test_an_overloaded_google_is_transient(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status)

    with pytest.raises(TransientFailure):
        consent_with(handler).exchange_code(code="c", code_verifier="v")


def test_a_network_failure_is_transient_and_leaks_no_url() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom https://oauth2.googleapis.com/token?code=SECRET")

    with pytest.raises(TransientFailure) as excinfo:
        consent_with(handler).exchange_code(code="SECRET", code_verifier="v")

    assert "SECRET" not in str(excinfo.value)


def test_the_mailbox_address_comes_from_the_gmail_profile() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"emailAddress": "Emp@Example.com"})

    address = consent_with(handler).mailbox_address("at-1")

    assert address == "Emp@Example.com"
    assert seen[0].headers["Authorization"] == "Bearer at-1"
    assert str(seen[0].url).endswith("/users/me/profile")


def test_a_profile_without_an_address_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"messagesTotal": 3})

    with pytest.raises(PermanentFailure):
        consent_with(handler).mailbox_address("at")


def test_revoke_reports_google_s_answer_and_never_raises() -> None:
    posted: list[httpx.Request] = []

    def ok(request: httpx.Request) -> httpx.Response:
        posted.append(request)
        return httpx.Response(200)

    def refused(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_token"})

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    assert consent_with(ok).revoke("rt-1") is True
    assert str(posted[0].url) == GOOGLE_REVOKE_URL
    assert parse_qs(posted[0].content.decode()) == {"token": ["rt-1"]}
    assert consent_with(refused).revoke("rt-1") is False
    assert consent_with(down).revoke("rt-1") is False


def test_read_only_consent_does_not_request_send_or_inherit_previous_scopes() -> None:
    consent = GoogleWebConsent(
        client_id="test",
        client_secret="test",
        redirect_uri=REDIRECT,
        scopes=(GMAIL_READONLY_SCOPE,),
    )
    try:
        query = parse_qs(
            urlsplit(
                consent.authorization_url(
                    state="st", code_challenge="chal", login_hint="emp@example.com"
                )
            ).query
        )
        assert query["scope"] == [GMAIL_READONLY_SCOPE]
        assert query["include_granted_scopes"] == ["false"]
    finally:
        consent.close()

"""Both Gmail transports can take their credential from a provider consulted at
each refresh, which is how a hosted reconnect reaches a running session."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from translog_quote.adapters.email.gmail import HttpxGmailTransport, _TokenFile
from translog_quote.adapters.email.gmail_send import SEND_PATH, HttpxGmailSendTransport
from translog_quote.errors import ContractViolation, GmailAuthorizationRevoked


class Provider:
    def __init__(self, refresh_token: str) -> None:
        self.refresh_token = refresh_token
        self.calls = 0

    def __call__(self) -> _TokenFile:
        self.calls += 1
        return _TokenFile(
            refresh_token=self.refresh_token, client_id="web-id", client_secret="web-secret"
        )


class Google:
    """A mocked Google: records refresh tokens presented, answers 401 once on demand."""

    def __init__(self) -> None:
        self.refresh_tokens: list[str] = []
        self.reject_next_api_call = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://oauth2.googleapis.com/token":
            form = parse_qs(request.content.decode())
            assert form["client_id"] == ["web-id"]
            self.refresh_tokens.append(form["refresh_token"][0])
            return httpx.Response(200, json={"access_token": f"at-{len(self.refresh_tokens)}"})
        if self.reject_next_api_call:
            self.reject_next_api_call = False
            return httpx.Response(401, json={"error": {"message": "expired"}})
        return httpx.Response(200, json={"emailAddress": "emp@example.com", "id": "m1"})


def client_for(google: Google) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(google))


def send_transport(provider: Provider, google: Google) -> HttpxGmailSendTransport:
    return HttpxGmailSendTransport(
        token_provider=provider,
        timeout_seconds=5,
        max_retries=0,
        client=client_for(google),
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )


def read_transport(provider: Provider, google: Google) -> HttpxGmailTransport:
    return HttpxGmailTransport(
        token_provider=provider,
        timeout_seconds=5,
        max_retries=0,
        client=client_for(google),
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )


def test_a_provider_is_not_consulted_until_the_first_refresh() -> None:
    provider = Provider("rt-1")

    send_transport(provider, Google())
    read_transport(provider, Google())

    assert provider.calls == 0


def test_the_send_transport_refreshes_with_what_the_provider_holds_now() -> None:
    provider = Provider("rt-old")
    google = Google()
    transport = send_transport(provider, google)

    transport.post_json(SEND_PATH, {"raw": "eA=="})
    # The mailbox is reconnected; the cached access token then goes stale.
    provider.refresh_token = "rt-new"
    google.reject_next_api_call = True
    transport.post_json(SEND_PATH, {"raw": "eA=="})

    assert google.refresh_tokens == ["rt-old", "rt-new"]


def test_the_read_transport_refreshes_with_what_the_provider_holds_now() -> None:
    provider = Provider("rt-old")
    google = Google()
    transport = read_transport(provider, google)

    transport.get_json("profile")
    provider.refresh_token = "rt-new"
    google.reject_next_api_call = True
    transport.get_json("profile")

    assert google.refresh_tokens == ["rt-old", "rt-new"]


def test_a_disconnected_mailbox_surfaces_as_a_revoked_grant() -> None:
    def disconnected() -> _TokenFile:
        raise GmailAuthorizationRevoked("This mailbox is not connected.")

    transport = HttpxGmailSendTransport(
        token_provider=disconnected,
        timeout_seconds=5,
        max_retries=0,
        client=client_for(Google()),
    )

    with pytest.raises(GmailAuthorizationRevoked):
        transport.post_json(SEND_PATH, {"raw": "eA=="})


@pytest.mark.parametrize("transport_cls", [HttpxGmailTransport, HttpxGmailSendTransport])
def test_exactly_one_credential_source_is_required(
    transport_cls: type[HttpxGmailTransport] | type[HttpxGmailSendTransport], tmp_path: Path
) -> None:
    with pytest.raises(ContractViolation):
        transport_cls(timeout_seconds=5, max_retries=0)
    with pytest.raises(ContractViolation):
        transport_cls(
            token_path=tmp_path / "t.json",
            token_provider=Provider("rt"),
            timeout_seconds=5,
            max_retries=0,
        )

"""Hosted Google OAuth for Gmail onboarding — plain ``httpx``, no Google SDK.

The CLI consent in ``gmail_auth.py`` uses a Desktop client and a loopback
redirect, which cannot work for an employee on their own device. This is the
Web-client counterpart: build the consent URL, exchange the one-time code, read
the mailbox address, and revoke on request. It stores nothing and decides
nothing about whether a grant is acceptable; that is the caller's job.

Only fixed Google endpoints are ever contacted, so no request input can point a
credential somewhere else.
"""

from __future__ import annotations

from urllib.parse import urlencode

import httpx

from translog_quote.adapters.email.gmail import (
    GMAIL_API_BASE,
    GMAIL_READONLY_SCOPE,
    GOOGLE_TOKEN_URL,
    _oauth_error_code,
)
from translog_quote.adapters.email.gmail_send import GMAIL_SEND_SCOPE
from translog_quote.errors import PermanentFailure, TransientFailure
from translog_quote.observability import get_logger
from translog_quote.ports.mailbox_consent import ConsentGrant

_log = get_logger("adapters.email.gmail_web_oauth")

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"

#: Exactly the two scopes the pipeline uses today, requested in one consent.
#: Nothing broader, and no ``openid``/``email``: identity comes from the Gmail
#: profile call the read scope already allows.
REQUIRED_SCOPES: tuple[str, str] = (GMAIL_READONLY_SCOPE, GMAIL_SEND_SCOPE)


class GoogleWebConsent:
    """The real ``MailboxConsent``. One pooled client for its lifetime."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        scopes: tuple[str, ...] = REQUIRED_SCOPES,
        timeout_seconds: int = 20,
        client: httpx.Client | None = None,
    ) -> None:
        self._scopes = scopes
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_uri = redirect_uri
        self._timeout = timeout_seconds
        self._owns_client = client is None
        self._client = client if client is not None else httpx.Client(timeout=timeout_seconds)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def authorization_url(self, *, state: str, code_challenge: str, login_hint: str) -> str:
        params = {
            "client_id": self._client_id,
            "redirect_uri": self._redirect_uri,
            "response_type": "code",
            "scope": " ".join(self._scopes),
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            # A refresh token is only issued reliably with offline access plus a
            # forced consent screen; without prompt=consent a repeat grant comes
            # back with no refresh token at all.
            "access_type": "offline",
            "prompt": "consent",
            # Never inherit scopes the person granted this client earlier.
            "include_granted_scopes": "false",
            "login_hint": login_hint,
        }
        return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"

    def exchange_code(self, *, code: str, code_verifier: str) -> ConsentGrant:
        data = {
            "code": code,
            "client_id": self._client_id,
            "client_secret": self._client_secret,
            "redirect_uri": self._redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": code_verifier,
        }
        try:
            response = self._client.post(GOOGLE_TOKEN_URL, data=data, timeout=self._timeout)
        except httpx.TimeoutException as exc:
            raise TransientFailure("Google code exchange timed out") from exc
        except httpx.HTTPError as exc:
            # Type name only: httpx error text can include the request URL.
            raise TransientFailure(
                f"Google code exchange failed at the transport layer: {type(exc).__name__}"
            ) from exc

        if response.status_code >= 500 or response.status_code == 429:
            raise TransientFailure(f"Google code exchange returned {response.status_code}")
        if response.status_code != 200:
            raise PermanentFailure(
                f"Google refused the code exchange ({response.status_code}: "
                f"{_oauth_error_code(response)})"
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise PermanentFailure("Google code exchange returned a non-JSON body") from exc
        if not isinstance(body, dict):
            raise PermanentFailure("Google code exchange returned an unexpected body")

        access = body.get("access_token")
        if not isinstance(access, str) or not access:
            raise PermanentFailure("Google code exchange returned no access token")
        refresh = body.get("refresh_token")
        scope = body.get("scope")
        return ConsentGrant(
            access_token=access,
            refresh_token=refresh if isinstance(refresh, str) and refresh else None,
            scopes=frozenset(scope.split()) if isinstance(scope, str) else frozenset(),
        )

    def mailbox_address(self, access_token: str) -> str:
        try:
            response = self._client.get(
                f"{GMAIL_API_BASE}/profile",
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=self._timeout,
            )
        except httpx.TimeoutException as exc:
            raise TransientFailure("Gmail profile lookup timed out") from exc
        except httpx.HTTPError as exc:
            raise TransientFailure(
                f"Gmail profile lookup failed at the transport layer: {type(exc).__name__}"
            ) from exc
        if response.status_code >= 500 or response.status_code == 429:
            raise TransientFailure(f"Gmail profile lookup returned {response.status_code}")
        if response.status_code != 200:
            raise PermanentFailure(f"Gmail profile lookup was refused ({response.status_code})")
        try:
            body = response.json()
        except ValueError as exc:
            raise PermanentFailure("Gmail profile lookup returned a non-JSON body") from exc
        address = body.get("emailAddress") if isinstance(body, dict) else None
        if not isinstance(address, str) or "@" not in address:
            raise PermanentFailure("Gmail profile carried no email address")
        return address.strip()

    def revoke(self, token: str) -> bool:
        try:
            response = self._client.post(
                GOOGLE_REVOKE_URL,
                data={"token": token},
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            _log.warning("Google revoke failed at the transport layer: %s", type(exc).__name__)
            return False
        confirmed = response.status_code == 200
        if not confirmed:
            _log.warning("Google revoke was not confirmed (%d)", response.status_code)
        return confirmed

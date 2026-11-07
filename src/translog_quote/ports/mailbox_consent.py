"""The hosted Google consent flow, as the web layer sees it.

What crosses this port is the outcome of a consent, never a Google wire object:
the interface layer decides what a good grant is (both scopes, a refresh token,
the right mailbox) and the adapter only reports what Google said.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class ConsentGrant:
    """What the code exchange returned. Secrets are excluded from ``repr`` so a
    stack trace or debug log cannot carry them."""

    access_token: str = field(repr=False)
    refresh_token: str | None = field(repr=False)
    """``None`` when Google issued no refresh token (a repeat consent without
    ``prompt=consent``). The caller must treat that as a failed connect."""
    scopes: frozenset[str] = frozenset()
    """The scopes Google actually granted, which can be fewer than requested:
    the consent screen lets a person untick them."""


class MailboxConsent(Protocol):
    def authorization_url(self, *, state: str, code_challenge: str, login_hint: str) -> str:
        """The Google URL to send the employee's browser to."""
        ...

    def exchange_code(self, *, code: str, code_verifier: str) -> ConsentGrant:
        """Trade the callback's one-time code for tokens. Raises the project
        taxonomy: ``PermanentFailure`` when Google refuses the code,
        ``TransientFailure`` when it cannot be reached."""
        ...

    def mailbox_address(self, access_token: str) -> str:
        """The address the access token belongs to, from the Gmail profile."""
        ...

    def revoke(self, token: str) -> bool:
        """Tell Google to void a token. Best effort: returns whether Google
        confirmed, never raises."""
        ...

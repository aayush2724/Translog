"""Adapts a stored hosted-mailbox credential to what the Gmail transports ask
for at each token refresh.

The Google client id and secret come from settings at refresh time rather than
from the record, so rotating the client secret does not invalidate any mailbox.
A slot with no record, or one that cannot be opened, reads as a revoked grant:
the desk then asks for a reconnect, which is the recovery for both.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from translog_quote.adapters.email.gmail import _TokenFile
from translog_quote.errors import GmailAuthorizationRevoked, PermanentFailure

if TYPE_CHECKING:
    from collections.abc import Callable

    from translog_quote.ports.mailbox_credentials import MailboxCredentialStore


def hosted_token_provider(
    store: MailboxCredentialStore,
    account_id: str,
    *,
    client_id: str,
    client_secret: str,
    expected_address: str | None = None,
) -> Callable[[], _TokenFile]:
    wanted = expected_address.strip().lower() if expected_address else None

    def provide() -> _TokenFile:
        try:
            credential = store.load(account_id)
        except PermanentFailure as exc:
            raise GmailAuthorizationRevoked(
                f"The stored credential for mailbox {account_id} cannot be used ({exc}). "
                "Reconnect the mailbox from the admin console."
            ) from None
        if credential is None:
            raise GmailAuthorizationRevoked(
                f"Mailbox {account_id} is not connected. Send the employee a connect link "
                "from the admin console."
            )
        if wanted is not None and credential.address.strip().lower() != wanted:
            raise GmailAuthorizationRevoked(
                f"Mailbox {account_id} now belongs to a different address than this session "
                "was built for; it will be replaced at the next poll."
            )
        return _TokenFile(
            refresh_token=credential.refresh_token,
            client_id=client_id,
            client_secret=client_secret,
        )

    return provide

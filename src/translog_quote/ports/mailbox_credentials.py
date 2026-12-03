"""Where a hosted mailbox's refresh token lives between consent and use.

The port deals in one record per mailbox slot. "Connected" means a record
exists, so there is no second registry that can drift from the credential
itself. Implementations never put the token in an exception message or a log.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class MailboxCredential:
    address: str
    """The mailbox the grant belongs to, as Google reported it."""
    refresh_token: str = field(repr=False)
    scopes: frozenset[str]
    connected_at: datetime


class MailboxCredentialStore(Protocol):
    def load(self, account_id: str) -> MailboxCredential | None:
        """The slot's credential, or ``None`` when it has none. Raises
        ``PermanentFailure`` for a record that exists but cannot be read."""
        ...

    def save(self, account_id: str, credential: MailboxCredential) -> None:
        """Replace the slot's credential atomically: a reader sees the old
        record or the new one, never a partial write."""
        ...

    def delete(self, account_id: str) -> bool:
        """Remove the slot's credential. Returns whether one existed."""
        ...

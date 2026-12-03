"""adapters.credentials

Implements MailboxCredentialStore for hosted Gmail onboarding: one AES-256-GCM
sealed file per mailbox slot on the web service's private volume.
"""

from translog_quote.adapters.credentials.encrypted_file import (
    EncryptedFileCredentialStore,
    KeyConfigurationError,
    KeyRing,
    key_ring_from,
    new_key,
    parse_key,
)

__all__ = [
    "EncryptedFileCredentialStore",
    "KeyConfigurationError",
    "KeyRing",
    "key_ring_from",
    "new_key",
    "parse_key",
]

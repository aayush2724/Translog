"""Hosted mailbox credentials as AES-256-GCM files on a private volume.

One file per mailbox slot. Each record is sealed with a fresh random nonce and
bound to its slot id as associated data, so a file copied onto another slot's
name fails to open. A one-byte key version prefixes the record, which lets a
rotated key keep opening records sealed under the previous one until they are
next written.

What this does and does not buy: the key lives in a Railway variable beside the
volume, so this is no stronger than the existing secret-files archive against a
Railway account compromise. It protects the volume and anything that copies it.
The real revocation control is revoking the token at Google; deleting a file on
an overlay filesystem is not secure erasure.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from translog_quote.errors import PermanentFailure
from translog_quote.ports.mailbox_credentials import MailboxCredential

if TYPE_CHECKING:
    from pathlib import Path

_MAGIC = b"TLC1"
_NONCE_BYTES = 12
_KEY_BYTES = 32
_SUFFIX = ".cred"
_ACCOUNT_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


class KeyConfigurationError(ValueError):
    """The encryption key variable is missing or malformed. The message never
    contains any part of the value."""


@dataclass(frozen=True)
class KeyRing:
    """The key new records are sealed with, plus older keys still accepted."""

    current_version: int
    keys: dict[int, bytes]

    def __post_init__(self) -> None:
        if self.current_version not in self.keys:
            raise KeyConfigurationError("The current encryption key is not in the key ring.")
        for version, key in self.keys.items():
            if not 0 < version < 256 or len(key) != _KEY_BYTES:
                raise KeyConfigurationError("An encryption key has a bad version or length.")


def parse_key(value: str) -> tuple[int, bytes]:
    """``<version>:<urlsafe base64 of 32 random bytes>``, e.g. ``1:...``."""
    version_text, _, encoded = value.strip().partition(":")
    try:
        version = int(version_text)
        key = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    except (ValueError, binascii.Error):
        raise KeyConfigurationError(
            "The encryption key must look like <version>:<base64url of 32 bytes>."
        ) from None
    if not 0 < version < 256 or len(key) != _KEY_BYTES:
        raise KeyConfigurationError(
            "The encryption key must look like <version>:<base64url of 32 bytes>."
        )
    return version, key


def key_ring_from(current: str, previous: str | None = None) -> KeyRing:
    version, key = parse_key(current)
    keys = {version: key}
    if previous and previous.strip():
        old_version, old_key = parse_key(previous)
        if old_version == version:
            raise KeyConfigurationError("The previous key must have a different version.")
        keys[old_version] = old_key
    return KeyRing(current_version=version, keys=keys)


def new_key(version: int = 1) -> str:
    """A fresh key value in the format ``parse_key`` reads."""
    encoded = base64.urlsafe_b64encode(secrets.token_bytes(_KEY_BYTES)).decode("ascii")
    return f"{version}:{encoded.rstrip('=')}"


class EncryptedFileCredentialStore:
    def __init__(self, directory: Path, key_ring: KeyRing) -> None:
        self._directory = directory
        self._ring = key_ring
        self._lock = threading.Lock()
        self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    def load(self, account_id: str) -> MailboxCredential | None:
        path = self._path(account_id)
        try:
            blob = path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError:
            raise PermanentFailure("The stored mailbox credential could not be read.") from None
        return self._open(account_id, blob)

    def save(self, account_id: str, credential: MailboxCredential) -> None:
        path = self._path(account_id)
        record = json.dumps(
            {
                "address": credential.address,
                "refresh_token": credential.refresh_token,
                "scopes": sorted(credential.scopes),
                "connected_at": credential.connected_at.isoformat(),
            }
        ).encode("utf-8")
        nonce = secrets.token_bytes(_NONCE_BYTES)
        version = self._ring.current_version
        sealed = AESGCM(self._ring.keys[version]).encrypt(nonce, record, account_id.encode())
        blob = _MAGIC + bytes([version]) + nonce + sealed

        with self._lock:
            temp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
            descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(blob)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp, path)
            except BaseException:
                temp.unlink(missing_ok=True)
                raise
            self._sync_directory()

    def delete(self, account_id: str) -> bool:
        path = self._path(account_id)
        with self._lock:
            try:
                path.unlink()
            except FileNotFoundError:
                return False
            self._sync_directory()
        return True

    def _path(self, account_id: str) -> Path:
        if not _ACCOUNT_ID.match(account_id):
            raise PermanentFailure("That is not a valid mailbox slot id.")
        return self._directory / f"{account_id}{_SUFFIX}"

    def _open(self, account_id: str, blob: bytes) -> MailboxCredential:
        header = len(_MAGIC) + 1 + _NONCE_BYTES
        if len(blob) <= header or not blob.startswith(_MAGIC):
            raise PermanentFailure("The stored mailbox credential is not in a known format.")
        version = blob[len(_MAGIC)]
        key = self._ring.keys.get(version)
        if key is None:
            raise PermanentFailure(
                "The stored mailbox credential was sealed with an encryption key "
                "that is no longer configured."
            )
        nonce = blob[len(_MAGIC) + 1 : header]
        try:
            plain = AESGCM(key).decrypt(nonce, blob[header:], account_id.encode())
            data = json.loads(plain)
            return MailboxCredential(
                address=str(data["address"]),
                refresh_token=str(data["refresh_token"]),
                scopes=frozenset(str(scope) for scope in data["scopes"]),
                connected_at=datetime.fromisoformat(data["connected_at"]),
            )
        except (InvalidTag, ValueError, KeyError, TypeError):
            raise PermanentFailure(
                "The stored mailbox credential failed its integrity check."
            ) from None

    def _sync_directory(self) -> None:
        descriptor = os.open(self._directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

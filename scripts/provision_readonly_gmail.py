#!/usr/bin/env python3
"""Provision one hosted Gmail read-only grant in a private local directory."""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
import secrets
import stat
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from translog_quote.adapters.credentials import EncryptedFileCredentialStore, key_ring_from
from translog_quote.adapters.email.gmail import GMAIL_READONLY_SCOPE, GOOGLE_TOKEN_URL
from translog_quote.adapters.email.gmail_web_oauth import GoogleWebConsent
from translog_quote.ports.mailbox_credentials import MailboxCredential

HOST = "127.0.0.1"
PORT = 8765
CALLBACK = "/onboard/callback"
REDIRECT_URI = f"http://{HOST}:{PORT}{CALLBACK}"
READONLY = frozenset({GMAIL_READONLY_SCOPE})


class ProvisioningError(Exception):
    """A diagnostic safe to print on the operator terminal."""


def read_private(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ProvisioningError(f"{path.name} must be an owner-only regular file.")
        return file.read()


def receive_code(consent: GoogleWebConsent, *, address: str, verifier: str) -> str:
    state = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    code: str | None = None
    denied = False

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, _format: str, *args: object) -> None:
            # The request line can contain an authorization code.
            return

        def do_GET(self) -> None:  # noqa: N802
            nonlocal code, denied
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            supplied = query.get("state", [])
            if (
                self.headers.get("Host") != f"{HOST}:{PORT}"
                or url.path != CALLBACK
                or len(supplied) != 1
                or not secrets.compare_digest(supplied[0].encode(), state.encode())
            ):
                self.send_error(400, "Invalid OAuth callback")
                return
            values = query.get("code", [])
            denied = "error" in query or len(values) != 1
            if not denied:
                code = values[0]
            message = b"Callback received. Check the operator terminal for the result."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(message)))
            self.end_headers()
            self.wfile.write(message)

    with HTTPServer((HOST, PORT), Handler) as server:
        server.timeout = 1
        print("Open this one-time URL in a browser on this same trusted host:", flush=True)
        print(
            consent.authorization_url(
                state=state,
                code_challenge=challenge.rstrip(b"=").decode(),
                login_hint=address,
            ),
            flush=True,
        )
        deadline = time.monotonic() + 300
        while code is None and not denied and time.monotonic() < deadline:
            server.handle_request()
    if code is None:
        raise ProvisioningError("Google consent was declined or the callback did not arrive.")
    return code


def verify_refresh(
    client: httpx.Client,
    consent: GoogleWebConsent,
    *,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    address: str,
) -> None:
    response = client.post(
        GOOGLE_TOKEN_URL,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
    )
    if response.status_code != 200:
        raise ProvisioningError(f"Google refused the token refresh (HTTP {response.status_code}).")
    body = response.json()
    scope = body.get("scope")
    if not isinstance(scope, str) or frozenset(scope.split()) != READONLY:
        raise ProvisioningError("Google did not report exactly gmail.readonly on refresh.")
    access_token = body.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise ProvisioningError("Google did not return an access token on refresh.")
    if consent.mailbox_address(access_token).strip().lower() != address:
        raise ProvisioningError("The Gmail profile does not match the existing slot address.")


def provision(directory: Path, slot: str) -> None:
    if directory.is_relative_to(Path(__file__).resolve().parents[1]):
        raise ProvisioningError("Use a private provisioning directory outside the repository.")
    info = directory.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ProvisioningError("The provisioning directory must be owner-only.")
    client_config = json.loads(read_private(directory / "client.json"))["web"]
    if client_config["redirect_uris"] != [REDIRECT_URI]:
        raise ProvisioningError("The dedicated client must register only the loopback callback.")
    client_id, client_secret = client_config["client_id"], client_config["client_secret"]
    if not all(isinstance(value, str) and value.strip() for value in (client_id, client_secret)):
        raise ProvisioningError("The Web application client ID and secret are required.")
    slot_config = json.loads(read_private(directory / "slots.json"))[slot]
    address = slot_config["address"].strip().lower()
    connected_at = datetime.fromisoformat(slot_config["connected_at"])
    if "@" not in address or connected_at.utcoffset() is None:
        raise ProvisioningError(
            "The existing slot address and timezone-aware timestamp are required."
        )
    ring = key_ring_from(read_private(directory / "key"))

    # Lock the private directory across consent and save so another invocation
    # cannot replace a record between the existence check and the atomic write.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        output = directory / "credentials"
        output.mkdir(mode=0o700, exist_ok=True)
        info = output.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ProvisioningError("The credential output must be a private, local directory.")
        target = output / f"{slot}.cred"
        if os.path.lexists(target):
            raise ProvisioningError(f"Slot {slot} already has a local record.")

        with httpx.Client(timeout=15, trust_env=False) as client:
            consent = GoogleWebConsent(
                client_id=client_id,
                client_secret=client_secret,
                redirect_uri=REDIRECT_URI,
                scopes=(GMAIL_READONLY_SCOPE,),
                client=client,
            )
            verifier = secrets.token_urlsafe(64)
            code = receive_code(consent, address=address, verifier=verifier)
            grant = consent.exchange_code(code=code, code_verifier=verifier)
            if not grant.refresh_token or grant.scopes != READONLY:
                raise ProvisioningError(
                    "Consent did not yield a refresh grant for exactly gmail.readonly."
                )
            verify_refresh(
                client,
                consent,
                client_id=client_id,
                client_secret=client_secret,
                refresh_token=grant.refresh_token,
                address=address,
            )
        credential = MailboxCredential(address, grant.refresh_token, READONLY, connected_at)
        store = EncryptedFileCredentialStore(output, ring)
        store.save(slot, credential)
        if store.load(slot) != credential:
            raise ProvisioningError("Encrypted credential read-back failed. Set the output aside.")
        print(
            f"Slot {slot}: gmail.readonly scope and mailbox identity verified. Saved {target.name}."
        )
    finally:
        os.close(fd)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--directory", required=True, type=Path, help="Private local provisioning directory."
    )
    parser.add_argument("--slot", required=True, choices=("e", "f", "g"))
    args = parser.parse_args()
    try:
        provision(args.directory.resolve(), args.slot)
    except ProvisioningError as exc:
        parser.exit(1, f"{exc}\n")
    except Exception as exc:
        # Provider responses and malformed credential inputs may contain secrets.
        parser.exit(1, f"Provisioning failed ({type(exc).__name__}). No provider details logged.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

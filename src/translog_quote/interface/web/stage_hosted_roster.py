"""Stage hosted account metadata after grants have been verified and promoted."""

from __future__ import annotations

import os

from translog_quote import bootstrap
from translog_quote.config import Settings, load_settings
from translog_quote.interface.web.history_store import HistoryManifest


def stage(settings: Settings) -> None:
    if settings.gmail.send_enabled or settings.onboarding.reconnect_only:
        raise ValueError("hosted roster requires read-only operations")
    directory = settings.gmail.accounts_dir
    credentials = settings.onboarding.credentials_dir
    if directory is None or credentials is None:
        raise ValueError("explicit roster and credential directories required")
    directory, credentials = directory.resolve(), credentials.resolve()
    if (
        directory == credentials
        or directory in credentials.parents
        or credentials in directory.parents
    ):
        raise ValueError("roster and credentials must use separate directories")
    manifest = HistoryManifest.model_validate_json(settings.demo.history_manifest_json or "")
    store = bootstrap.build_hosted_credential_store(settings)
    if store is None or not manifest.mailboxes:
        raise ValueError("hosted credential store and manifest required")
    accounts = []
    for box in manifest.mailboxes:
        credential = store.load(box.slot)
        if (
            box.kind != "hosted"
            or credential is None
            or credential.address != box.address
            or credential.scopes != bootstrap.hosted_required_scopes(settings)
        ):
            raise ValueError("promoted read-only mailbox grant required")
        account = bootstrap.hosted_account(
            settings, box.slot, box.address, connected_at=credential.connected_at
        )
        if account.state_id != box.namespace:
            raise ValueError("mailbox namespace mismatch")
        accounts.append(account)
    expected = {f"account-{account.account_id}.json" for account in accounts}
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if any(path.name not in expected for path in directory.glob("*.json")):
        raise ValueError("unexpected roster file")
    # Validate every grant before replacing any account file. A retry repeats
    # the same metadata staging and leaves encrypted grants untouched.
    for account in accounts:
        destination = directory / f"account-{account.account_id}.json"
        temporary = destination.with_suffix(".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(account.model_dump_json())
        temporary.replace(destination)


if __name__ == "__main__":
    try:
        stage(load_settings())
    except Exception:
        raise SystemExit("Hosted roster staging rejected") from None
    print("Hosted roster staged from verified active grants")

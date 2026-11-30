"""Synthetic-only fixture/probe for the actual Railway web image.

This helper deliberately refuses every Redis endpoint except the disposable
container hostname. Seed writes must never be pointed at an operator database.
Runtime validation uses an ACL credential that cannot write or read grants.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from redis import Redis

from translog_quote.domain.clarification import ClarificationMessage
from translog_quote.domain.clarification.pending import DraftSnapshot, PendingDraft
from translog_quote.domain.conversation import Thread
from translog_quote.domain.shipment import RequestSource, ShipmentRecord
from translog_quote.domain.workflow import QuotationRequest, RequestState
from translog_quote.interface.jobs.automation import AUTOMATION_PAUSE_KEY, PauseRecord
from translog_quote.interface.web.admin_store import hash_secret
from translog_quote.interface.web.demonstration import Demonstration
from translog_quote.interface.web.history_store import HistoryMailbox, HistoryManifest
from translog_quote.interface.web.user_store import USER_PASSWORDS_KEY, UserRecord
from translog_quote.pipeline.audit import AuditEvent, AuditEventType

AT = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
PASSWORD = "synthetic-existing-password"
DESK_SECRET = "synthetic-history-desk-signing-secret"
ADMIN_SECRET = "synthetic-history-admin-signing-secret"
REDIS_URL = "redis://translog-history-redis:6379/0"
ACL_URL = "redis://history:synthetic-read-only@translog-history-redis:6379/0"
ROSTER = {
    **{f"operator-{slot}@example.invalid": {"slot": f"account-{slot}"} for slot in "efg"},
    "boss@example.invalid": {"slot": "account-f", "role": "admin"},
}


def connection() -> Redis:
    # Never read a possibly production Redis URL from the caller's environment.
    return Redis.from_url(REDIS_URL, socket_connect_timeout=3, socket_timeout=3)


def snapshot(client: Redis) -> dict[str, object]:
    result: dict[str, object] = {}
    for key in sorted(client.scan_iter()):
        data = client.dump(key)
        assert data is not None
        result[key.decode()] = {
            "type": client.type(key).decode(),
            "sha256": hashlib.sha256(data).hexdigest(),
            "pttl": client.pttl(key),
        }
    return result


def seed(directory: Path) -> None:
    client = connection()
    assert client.dbsize() == 0, "fixture database must be empty"
    directory.mkdir(exist_ok=True)
    rows = []
    for slot, state in zip(
        "efg",
        (RequestState.NEEDS_INFO, RequestState.MANUAL_REVIEW, RequestState.QUOTATION_SENT),
        strict=True,
    ):
        address = f"mailbox-{slot}@example.invalid"
        row = HistoryMailbox(
            slot=slot,
            roster_slot=f"account-{slot}",
            address=address,
            namespace=f"{slot}-{hashlib.sha256(address.encode()).hexdigest()[:12]}",
            required=("clarification-drafts", "threads", "audit", "watermark")
            if slot == "e"
            else ("requests", "threads", "audit", "watermark"),
        )
        rows.append(row)
        root = f"translog:store:{row.namespace}"
        identity = f"{slot}:R-ENQUIRY"
        record = ShipmentRecord(
            request_id=identity,
            source=RequestSource.EMAIL,
            origin="BLR",
            destination="DXB",
            weight_kg=150,
        )
        stored = QuotationRequest(
            request_id=identity,
            state=state,
            record=record,
            client_address=f"client-{slot}@example.invalid",
        )
        if slot != "e":
            client.hset(f"{root}:requests", identity, stored.model_dump_json())
        thread = Thread(request_id=identity, message_ids=(f"<{slot}@example.invalid>",))
        client.hset(f"{root}:threads", identity, thread.model_dump_json())
        client.set(f"{root}:watermark", Demonstration(last_poll_watermark=AT).model_dump_json())
        event = AuditEvent(
            request_id=identity,
            event=AuditEventType.EMAIL_RECEIVED,
            at=AT,
            detail={"message_id": f"<{slot}@example.invalid>"},
        )
        client.rpush(f"{root}:audit", event.model_dump_json())
        if slot == "e":
            message = ClarificationMessage(
                request_id=identity,
                unresolved=(),
                subject="Original saved clarification",
                body_text="Please confirm the package count.",
            )
            draft = DraftSnapshot(
                request=stored,
                thread=thread,
                draft=PendingDraft(
                    message=message,
                    to_address=stored.client_address,
                    subject=message.subject,
                    in_reply_to=thread.message_ids[0],
                ),
                round_number=1,
                subject="Synthetic Bangalore to Dubai enquiry",
            )
            client.hset(f"{root}:clarification-drafts", identity, draft.model_dump_json())
    manifest = HistoryManifest(mailboxes=tuple(rows))
    (directory / "history.json").write_text(manifest.model_dump_json())
    password = UserRecord(hash=hash_secret(PASSWORD), created_at=AT).model_dump_json()
    for email in ROSTER:
        client.hset(USER_PASSWORDS_KEY, email, password)
    client.set(
        AUTOMATION_PAUSE_KEY,
        PauseRecord(by="Synthetic owner", at=AT, reason="maintenance").model_dump_json(),
    )
    # Both are inaccessible to the runtime ACL, even for reads. No real token.
    client.hset("translog:onboarding:credentials", "e", "synthetic-send-grant-tripwire")
    client.set("rq:results:synthetic-expiring-result", "synthetic-rate-result", ex=3600)
    client.execute_command(
        "ACL",
        "SETUSER",
        "history",
        "on",
        ">synthetic-read-only",
        "-@all",
        "+get",
        "+type",
        "+hgetall",
        "+hget",
        "+lrange",
        "+ping",
        "+echo",
        "+client|setinfo",
        "+client|setname",
        "~translog:store:*",
        "~translog:users:*",
        "~translog:admin:*",
        "~translog:automation:*",
    )
    acl = Redis.from_url(ACL_URL)
    assert acl.get(AUTOMATION_PAUSE_KEY) is not None
    from redis.exceptions import NoPermissionError

    for operation in (
        lambda: acl.set("translog:store:tripwire", "blocked"),
        lambda: acl.hgetall("translog:onboarding:credentials"),
    ):
        try:
            operation()
        except NoPermissionError:
            pass
        else:
            raise AssertionError("runtime ACL did not enforce isolation")
    client.execute_command("ACL", "LOG", "RESET")
    (directory / "before.json").write_text(json.dumps(snapshot(client), sort_keys=True))
    print(
        "Synthetic fixture ready: 3 namespaces, 3 requests, 1 persisted draft; "
        "read-only ACL verified."
    )


def call(
    method: str, path: str, body: dict[str, object] | None = None, cookie: str | None = None
) -> tuple[int, dict, str]:
    conn = http.client.HTTPConnection("127.0.0.1", 8765, timeout=10)
    headers = {"Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    conn.request(method, path, json.dumps(body) if body is not None else None, headers)
    response = conn.getresponse()
    raw = response.read()
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = {"html": raw.decode()}
    result = response.status, payload, (response.getheader("Set-Cookie") or "").split(";", 1)[0]
    conn.close()
    return result


def probe() -> None:
    assert os.environ["TRANSLOG_GMAIL__SEND_ENABLED"] == "false"
    assert (os.environ["TRANSLOG_DEMO__MAINTENANCE_READ_ONLY"] == "true") != (
        os.environ["TRANSLOG_DEMO__HISTORY_ONLY"] == "true"
    )
    assert not list(Path("/etc/secrets").glob("*.json")), "Gmail credential files reached runtime"
    assert not Path(os.environ["TRANSLOG_GMAIL__ACCOUNTS_DIR"]).exists()
    for name in ("TRANSLOG_ONBOARDING__ENCRYPTION_KEY", "TRANSLOG_GMAIL__SEND_TOKEN_JSON"):
        assert not os.environ.get(name)
    assert call("GET", "/health")[0] == 200
    assert call("GET", "/health/ready")[0] == 200
    assert call("GET", "/api/live/state")[0] == 401
    for slot in "efg":
        status, _, cookie = call(
            "POST",
            "/login",
            {
                "username": f"operator-{slot}@example.invalid",
                "password": PASSWORD,
            },
        )
        assert status == 200
        assert call("GET", "/", cookie=cookie)[0] == 200
        status, state, _ = call("GET", "/api/live/state", cookie=cookie)
        assert status == 200 and state["counts"]["received"] == 1
        assert state["automation"]["state"] == "paused"
        assert state["history_availability"]["complete"] is True
        assert state["mode"]["badge"] == "HISTORICAL RECORDS"
        archive = call("GET", "/api/live/archive", cookie=cookie)[1]
        assert archive["total"] == 1 and archive["items"][0]["account"] == slot
        for other in set("efg") - {slot}:
            assert (
                call(
                    "GET", f"/api/live/state?request_id={other}:R-ENQUIRY&archived=1", cookie=cookie
                )[1]["selected"]
                is None
            )
            assert call("GET", f"/api/live/archive?account={other}", cookie=cookie)[1]["total"] == 0
        detail = call(
            "GET", f"/api/live/state?request_id={slot}:R-ENQUIRY&archived=1", cookie=cookie
        )[1]["selected"]
        assert detail["read_only"] and detail["rates"] is None
        if slot == "e":
            assert detail["clarification"]["body_text"] == "Please confirm the package count."
        for action in (
            "clarification/approve",
            "quotation/decide",
            "manual-review/send-email",
            "automation/resume",
            "rates/search",
            "poll",
            "quotation/preview",
        ):
            assert (
                call(
                    "POST",
                    f"/api/live/{action}",
                    {"request_id": f"{slot}:R-ENQUIRY"},
                    cookie=cookie,
                )[0]
                == 503
            )
        assert call("GET", "/api/admin/handlers", cookie=cookie)[0] == 401
    status, _, boss = call(
        "POST", "/login", {"username": "boss@example.invalid", "password": PASSWORD}
    )
    assert status == 200
    assert call("GET", "/api/live/archive", cookie=boss)[1]["total"] == 3
    assert call("GET", "/api/live/state", cookie=boss)[1]["requests"][0]["account"] == "f"
    status, _, admin = call("POST", "/admin/login", {"password": ADMIN_SECRET})
    assert status == 200
    assert len(call("GET", "/api/admin/handlers", cookie=admin)[1]["requests"]) == 3
    assert call("GET", "/api/live/state", cookie=admin)[0] == 401
    assert call("POST", "/api/admin/mailboxes/invite", {}, cookie=admin)[0] == 503
    assert call("GET", "/onboard/callback?code=synthetic")[0] == 503
    print(
        "PASS: zero-credential startup, existing login, E/F/G scope, both admin boundaries, "
        "stored reports/draft and blocked operational mutations."
    )


def compare(directory: Path) -> None:
    client = connection()
    before = json.loads((directory / "before.json").read_text())
    after = snapshot(client)
    assert before.keys() == after.keys(), "Redis keys changed"
    for key, old in before.items():
        new = after[key]
        assert old["type"] == new["type"] and old["sha256"] == new["sha256"], key
        assert (old["pttl"] == new["pttl"] == -1) or (0 <= old["pttl"] - new["pttl"] < 300000), key
    assert client.execute_command("ACL", "LOG") == [], (
        "runtime attempted a forbidden Redis operation"
    )
    print(
        f"PASS: {len(after)} isolated Redis keys preserved, including content hashes and TTLs; "
        "zero denied commands or credential-key reads."
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("seed", "probe", "compare"))
    parser.add_argument("--directory", type=Path, default=Path("/evidence"))
    args = parser.parse_args()
    # An explicit fixed hostname is a guard against accidentally reusing this
    # write-capable fixture helper with a production environment.
    assert urlsplit(REDIS_URL).hostname == "translog-history-redis"
    if args.mode == "seed":
        seed(args.directory)
    elif args.mode == "probe":
        probe()
    else:
        compare(args.directory)


if __name__ == "__main__":
    main()

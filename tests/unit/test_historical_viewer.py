"""Durable evidence under mutation, workflow-construction and network tripwires."""

from __future__ import annotations

import copy
import hashlib
import json
import socket
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from tests.unit.fake_redis import FakeRedis
from tests.unit.test_admin_routes import _cookie, call

from translog_quote import bootstrap
from translog_quote.config import Settings
from translog_quote.domain.clarification import ClarificationMessage
from translog_quote.domain.clarification.pending import DraftSnapshot, PendingDraft
from translog_quote.domain.conversation import Thread
from translog_quote.domain.shipment import RequestSource, ShipmentRecord
from translog_quote.domain.workflow import QuotationRequest, RequestState
from translog_quote.interface.jobs.automation import AUTOMATION_PAUSE_KEY, PauseRecord
from translog_quote.interface.web import live_serialize
from translog_quote.interface.web.admin_store import hash_secret
from translog_quote.interface.web.demonstration import Demonstration
from translog_quote.interface.web.historical import HistoricalProvider, build_historical_provider
from translog_quote.interface.web.history_store import (
    HistoryMailbox,
    HistoryManifest,
    RedisHistoryReader,
)
from translog_quote.interface.web.live_session import LiveSession
from translog_quote.interface.web.multi_account_session import MultiAccountSession
from translog_quote.interface.web.server import (
    _ADMIN_COOKIE,
    _LIVE_ACTIONS,
    _SESSION_COOKIE,
    DemoServer,
    _mint_session,
    _mint_user_session,
    run,
)
from translog_quote.interface.web.user_store import USER_PASSWORDS_KEY, UserRecord
from translog_quote.pipeline.audit import AuditEvent, AuditEventType

AT = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
DESK = "synthetic-history-desk-signing-secret"
ADMIN = "synthetic-history-admin-signing-secret"
PASSWORD = "synthetic-existing-password"


def mapping(slot: str = "e") -> HistoryMailbox:
    address = f"mailbox-{slot}@example.invalid"
    return HistoryMailbox(
        slot=slot,
        roster_slot=f"account-{slot}",
        address=address,
        namespace=f"{slot}-{hashlib.sha256(address.encode()).hexdigest()[:12]}",
    )


def key(row: HistoryMailbox, suffix: str) -> str:
    return f"translog:store:{row.namespace}:{suffix}"


def request(
    slot: str, state: RequestState = RequestState.EXTRACTED, suffix: str = "ENQUIRY"
) -> QuotationRequest:
    identity = f"{slot}:R-{suffix}"
    return QuotationRequest(
        request_id=identity,
        client_address=f"client-{slot}@example.invalid",
        state=state,
        record=ShipmentRecord(
            request_id=identity, source=RequestSource.EMAIL, origin="BLR", destination="DXB"
        ),
    )


def seed(
    client: FakeRedis, row: HistoryMailbox, state: RequestState = RequestState.EXTRACTED
) -> QuotationRequest:
    stored = request(row.slot, state)
    client.hset(key(row, "requests"), stored.request_id, stored.model_dump_json())
    client.hset(
        key(row, "threads"),
        stored.request_id,
        Thread(
            request_id=stored.request_id,
            message_ids=(f"<{row.slot}@example.invalid>",),
        ).model_dump_json(),
    )
    client.set(key(row, "watermark"), Demonstration(last_poll_watermark=AT).model_dump_json())
    for event, detail in (
        (AuditEventType.EMAIL_RECEIVED, {"message_id": row.slot}),
        (AuditEventType.APPROVAL_DECIDED, {"by": f"Operator {row.slot}"}),
    ):
        client.rpush(
            key(row, "audit"),
            AuditEvent(
                request_id=stored.request_id,
                event=event,
                at=AT,
                detail=detail,
            ).model_dump_json(),
        )
    return stored


class ReadTripwire:
    """No generic execute_command/pipeline or write escape hatch is available."""

    def __init__(self, client: FakeRedis) -> None:
        self.client = client
        self.reads: list[tuple[str, str]] = []
        self.attempted: list[str] = []

    def __getattr__(self, name: str) -> Any:
        self.attempted.append(name)
        raise AssertionError(f"Redis mutation or unapproved command: {name}")

    def type(self, name: str) -> bytes:
        self.reads.append(("TYPE", name))
        return (
            b"hash"
            if name in self.client._hashes
            else b"string"
            if name in self.client._strings
            else b"list"
            if name in self.client._lists
            else b"none"
        )

    def get(self, name: str) -> bytes | None:
        self.reads.append(("GET", name))
        return self.client.get(name)

    def hgetall(self, name: str) -> dict[bytes, bytes]:
        self.reads.append(("HGETALL", name))
        return self.client.hgetall(name)

    def hget(self, name: str, field: str) -> bytes | None:
        self.reads.append(("HGET", name))
        return self.client.hget(name, field)

    def lrange(self, name: str, start: int, end: int) -> list[bytes]:
        self.reads.append(("LRANGE", name))
        return self.client.lrange(name, start, end)

    def close(self) -> None:
        pass


def fail(*args: object, **kwargs: object) -> Any:
    raise AssertionError("operational component or external provider reached")


@pytest.fixture(autouse=True)
def tripwires(monkeypatch: pytest.MonkeyPatch) -> None:
    from translog_quote.interface.web import server
    from translog_quote.interface.web.live_poller import LivePoller

    for name in (
        "build_extractor",
        "build_gmail_email_source",
        "build_gmail_email_sink",
        "build_clarification_workflow",
        "build_location_resolver",
        "build_demo_rate_provider",
    ):
        monkeypatch.setattr(bootstrap, name, fail)
    monkeypatch.setattr(LiveSession, "__init__", fail)
    monkeypatch.setattr(LivePoller, "__init__", fail)
    monkeypatch.setattr(server, "DemoSession", fail)
    monkeypatch.setattr(httpx.Client, "send", fail)
    monkeypatch.setattr(httpx.AsyncClient, "send", fail)
    connect = socket.socket.connect

    def local_only(sock: socket.socket, address: Any) -> Any:
        assert address[0] in {"127.0.0.1", "::1"}, "external network attempted"
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", local_only)
    monkeypatch.setenv("TRANSLOG_DASHBOARD_TOKEN", DESK)
    monkeypatch.setenv("TRANSLOG_ADMIN_TOKEN", ADMIN)
    monkeypatch.setenv(
        "TRANSLOG_USERS",
        json.dumps(
            {
                "operator-e@example.invalid": {"slot": "account-e"},
                "operator-f@example.invalid": {"slot": "account-f"},
                "operator-g@example.invalid": {"slot": "account-g"},
                "boss@example.invalid": {"slot": "account-f", "role": "admin"},
            }
        ),
    )


@pytest.fixture
def fleet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[DemoServer, ReadTripwire]]:
    rows = tuple(mapping(slot) for slot in "efg")
    client = FakeRedis()
    for row in rows:
        seed(client, row)
    client.set(
        AUTOMATION_PAUSE_KEY, PauseRecord(by="Owner", at=AT, reason="maintenance").model_dump_json()
    )
    record = UserRecord(hash=hash_secret(PASSWORD), created_at=AT).model_dump_json()
    for email in (
        "operator-e@example.invalid",
        "operator-f@example.invalid",
        "operator-g@example.invalid",
        "boss@example.invalid",
    ):
        client.hset(USER_PASSWORDS_KEY, email, record)
    wire = ReadTripwire(client)
    before = copy.deepcopy(client.__dict__)
    monkeypatch.setattr(bootstrap, "build_redis_client", lambda _: wire)
    base = Settings(_env_file=None)
    settings = base.model_copy(
        update={
            "demo": base.demo.model_copy(
                update={
                    "state_dir": tmp_path,
                    "maintenance_read_only": True,
                    "durable_backend": "redis",
                }
            )
        }
    )
    provider = HistoricalProvider(HistoryManifest(mailboxes=rows), RedisHistoryReader(wire))
    instance = DemoServer(("127.0.0.1", 0), settings, history=provider, poll_interval_seconds=0.001)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    yield instance, wire
    instance.shutdown()
    instance.server_close()
    assert instance.live is None and instance.poller is None and instance._session is None
    assert client.__dict__ == before
    assert wire.attempted == []


def user_cookie(email: str) -> str:
    return f"{_SESSION_COOKIE}={_mint_user_session(DESK, email)}"


@pytest.mark.parametrize("slot", list("efg"))
def test_existing_login_and_history_are_credential_free_and_scoped(fleet: Any, slot: str) -> None:
    server, wire = fleet
    status, _, header = call(
        server,
        "POST",
        "/login",
        {
            "username": f"operator-{slot}@example.invalid",
            "password": PASSWORD,
        },
    )
    assert status == 200
    cookie = _cookie(header)
    status, payload, _ = call(server, "GET", "/api/live/state", cookie=cookie)
    assert status == 200 and payload["is_admin"] is False
    assert {r["account"] for r in payload["requests"]} == {slot}
    assert {e["request_id"] for e in payload["audit"]} == {f"{slot}:R-ENQUIRY"}
    assert [m["account"] for m in payload["history_availability"]["mailboxes"]] == [slot]
    assert payload["mode"]["badge"] == "HISTORICAL RECORDS"
    for other in set("efg") - {slot}:
        status, payload, _ = call(
            server, "GET", f"/api/live/state?request_id={other}:R-ENQUIRY", cookie=cookie
        )
        assert status == 200 and payload["selected"] is None
        status, payload, _ = call(
            server, "GET", f"/api/live/archive?account={other}", cookie=cookie
        )
        assert status == 200 and payload["total"] == 0
    status, archive, _ = call(server, "GET", "/api/live/archive", cookie=cookie)
    assert status == 200 and archive["total"] == 1
    assert {r["account"] for r in archive["items"]} == {slot}
    assert call(server, "GET", "/api/admin/handlers", cookie=cookie)[0] == 401
    assert not any("oauth" in k or "credential" in k or k.startswith("rq:") for _, k in wire.reads)


def test_admin_role_shared_recovery_and_separate_admin_cookie_keep_existing_boundaries(
    fleet: Any,
) -> None:
    server, _ = fleet
    boss = user_cookie("boss@example.invalid")
    state = call(server, "GET", "/api/live/state", cookie=boss)[1]
    assert {r["account"] for r in state["requests"]} == {"f"}
    assert state["admin_summary"]["totals"]["pending"] == 3
    archive = call(server, "GET", "/api/live/archive", cookie=boss)[1]
    assert archive["total"] == 3 and {r["account"] for r in archive["items"]} == set("efg")
    assert call(server, "GET", "/api/admin/handlers", cookie=boss)[0] == 401
    recovery = f"{_SESSION_COOKIE}={_mint_session(DESK)}"
    assert call(server, "GET", "/api/live/archive", cookie=recovery)[1]["total"] == 3
    status, _, header = call(server, "POST", "/admin/login", {"password": ADMIN})
    assert status == 200
    admin = _cookie(header)
    report = call(server, "GET", "/api/admin/handlers", cookie=admin)[1]
    assert {r["account"] for r in report["requests"]} == set("efg")
    assert call(server, "GET", "/api/live/state", cookie=admin)[0] == 401
    assert call(server, "GET", "/api/admin/mailboxes", cookie=admin)[1]["slots"][0]["read_only"]
    # A signed cookie for someone no longer on the roster is signed out (401) at
    # once. It used to resolve to no mailbox and answer 503; the roster is now the
    # authority on every request (see test_roster_session_revocation).
    assert (
        call(server, "GET", "/api/live/state", cookie=user_cookie("removed@example.invalid"))[0]
        == 401
    )
    assert call(server, "GET", "/api/live/state")[0] == 401
    assert call(server, "GET", "/api/admin/handlers", cookie=f"{_ADMIN_COOKIE}=forged")[0] == 401


def test_all_maintenance_mutations_are_rejected_before_operations(fleet: Any) -> None:
    server, _ = fleet
    cookie = user_cookie("operator-e@example.invalid")
    for name in (*_LIVE_ACTIONS, "quotation/preview"):
        assert (
            call(
                server,
                "POST",
                f"/api/live/{name}",
                {
                    "request_id": "e:R-ENQUIRY",
                    "by": "Owner",
                },
                cookie=cookie,
            )[0]
            == 503
        )
    for path in (
        "/signup",
        "/onboard/start",
        "/onboard/inspect",
        "/api/action/reset",
        "/api/admin/mailboxes/invite",
        "/api/admin/users/add",
        "/api/admin/users/reset",
        "/api/admin/secrets/rotate",
    ):
        assert call(server, "POST", path, {}, cookie=cookie)[0] == 503
    assert call(server, "GET", "/onboard/callback?code=synthetic", cookie=cookie)[0] == 503
    assert call(server, "GET", "/api/state", cookie=cookie)[0] == 404
    assert call(server, "GET", "/", cookie=cookie)[0] == 200


@pytest.mark.parametrize("state", list(RequestState))
def test_states_and_persisted_facts_are_not_reconciled_or_revalidated(state: RequestState) -> None:
    client = FakeRedis()
    row = mapping()
    original = seed(client, row, state).model_copy(
        update={
            "settled_at": AT,
            "resolved_at": AT,
            "resolved_by": "Original operator",
            "resolution_note": "Original note",
            "final_reply_text": "Original final reply",
        }
    )
    client.hset(key(row, "requests"), original.request_id, original.model_dump_json())
    wire = ReadTripwire(client)
    provider = HistoricalProvider(HistoryManifest(mailboxes=(row,)), RedisHistoryReader(wire))
    view = provider.view()
    detail = live_serialize.snapshot(view, selected=original.request_id, include_archived=True)[
        "selected"
    ]
    assert detail["status"]["state"] == state.value
    assert detail["historical"]["persisted_request"] == original.model_dump(mode="json")
    assert detail["validation"]["is_valid"] is None
    assert detail["rates"] is None and detail["clarification"] is None
    assert detail["read_only"] is True
    assert wire.attempted == []


def test_drafts_claims_and_mismatching_checkpoints_remain_evidence() -> None:
    client = FakeRedis()
    row = mapping()
    stored = seed(client, row, RequestState.NEEDS_INFO)
    message = ClarificationMessage(
        request_id=stored.request_id,
        unresolved=(),
        subject="Original draft",
        body_text="Original unsent text",
    )
    snapshot = DraftSnapshot(
        request=stored.model_copy(update={"state": RequestState.EXTRACTED}),
        thread=None,
        draft=PendingDraft(
            message=message,
            to_address=stored.client_address,
            subject=message.subject,
            in_reply_to="<original>",
        ),
        round_number=2,
        subject="Persisted subject",
    )
    client.hset(key(row, "clarification-drafts"), stored.request_id, snapshot.model_dump_json())
    client.hset(key(row, "clarification-claims"), stored.request_id, "1")
    before = copy.deepcopy(client.__dict__)
    wire = ReadTripwire(client)
    provider = HistoricalProvider(HistoryManifest(mailboxes=(row,)), RedisHistoryReader(wire))
    detail = live_serialize.snapshot(provider.view(), selected=stored.request_id)["selected"]
    assert detail["status"]["state"] == RequestState.NEEDS_INFO.value
    assert detail["clarification"]["body_text"] == message.body_text
    assert detail["clarification"]["sent_by"] is None
    assert detail["historical"]["draft_matches_request"] is False
    assert detail["historical"]["delivery_claim_present"] is True
    assert client.__dict__ == before and wire.attempted == []


@pytest.mark.parametrize("collection", ["requests", "threads", "audit", "watermark"])
def test_missing_namespace_keys_do_not_become_successful_empty_histories(collection: str) -> None:
    client = FakeRedis()
    row = mapping()
    seed(client, row)
    client.delete(key(row, collection))
    provider = HistoricalProvider(
        HistoryManifest(mailboxes=(row,)), RedisHistoryReader(ReadTripwire(client))
    )
    view = provider.view()
    assert row.slot not in view.sessions
    assert not view.metadata(None)["complete"]
    assert view.availability[0]["available"] is False


@pytest.mark.parametrize(
    "collection", ["requests", "threads", "audit", "watermark", "clarification-drafts"]
)
def test_malformed_records_are_reported_without_repair_or_secret_leak(collection: str) -> None:
    client = FakeRedis()
    row = mapping()
    seed(client, row)
    invalid = '{"secret":"must-not-reach-response"}'
    if collection == "audit":
        client.rpush(key(row, collection), invalid)
    elif collection == "watermark":
        client.set(key(row, collection), invalid)
    else:
        client.hset(key(row, collection), "malformed", invalid)
    wire = ReadTripwire(client)
    provider = HistoricalProvider(HistoryManifest(mailboxes=(row,)), RedisHistoryReader(wire))
    view = provider.view()
    assert view.metadata(None)["complete"] is False
    assert "must-not-reach-response" not in json.dumps(view.metadata(None))
    assert wire.attempted == []


def test_wrong_types_and_provider_failure_are_unavailable_not_zero() -> None:
    client = FakeRedis()
    row = mapping()
    seed(client, row)
    client.delete(key(row, "requests"))
    client.set(key(row, "requests"), "wrong type")
    wire = ReadTripwire(client)
    snapshot = RedisHistoryReader(wire).read(row)
    assert not snapshot.available and "requests: unexpected key type" in snapshot.problems
    wire.type = fail
    snapshot = RedisHistoryReader(wire).read(row)
    assert not snapshot.available and all("read unavailable" in p for p in snapshot.problems)


def test_ambiguous_timestamps_are_reported_without_inventing_a_timezone() -> None:
    client = FakeRedis()
    row = mapping()
    stored = seed(client, row)
    naive = AuditEvent(
        request_id=stored.request_id,
        event=AuditEventType.QUOTATION_SENT,
        at=AT.replace(tzinfo=None),
    )
    client.rpush(key(row, "audit"), naive.model_dump_json())
    wire = ReadTripwire(client)
    provider = HistoricalProvider(HistoryManifest(mailboxes=(row,)), RedisHistoryReader(wire))
    view = provider.view()
    assert not view.metadata(None)["complete"]
    detail = live_serialize.snapshot(view, selected=stored.request_id)["selected"]
    assert detail["status"]["state"] == RequestState.EXTRACTED.value
    assert not any(
        e.event is AuditEventType.QUOTATION_SENT for e in view.sessions["e"].audit.events
    )
    assert wire.attempted == []


@pytest.mark.parametrize(
    "change",
    [
        {"namespace": "e-incorrect"},
        {"roster_slot": "account-f"},
        {"namespace": "../credentials"},
        {"address": "different@example.invalid"},
    ],
)
def test_manifest_rejects_inferred_or_ambiguous_ownership(change: dict[str, str]) -> None:
    data = mapping().model_dump() | change
    with pytest.raises(ValueError):
        HistoryMailbox.model_validate(data)


def test_duplicate_manifest_identity_is_rejected() -> None:
    with pytest.raises(ValueError):
        HistoryManifest(mailboxes=(mapping(), mapping()))


def test_inventory_declared_file_mailbox_without_request_hash_is_legitimately_empty() -> None:
    row = HistoryMailbox(
        slot="account-a",
        roster_slot="account-a",
        namespace="account-a",
        address="file-mailbox@example.invalid",
        kind="file",
        required=("threads", "audit", "watermark"),
    )
    client = FakeRedis()
    seed(client, row)
    client.delete(key(row, "requests"))
    provider = HistoricalProvider(
        HistoryManifest(mailboxes=(row,)), RedisHistoryReader(ReadTripwire(client))
    )
    view = provider.view()
    assert view.metadata(None)["complete"] is True
    assert live_serialize.archive(view, live_serialize.ArchiveQuery())["total"] == 0


def test_inline_manifest_is_supported_without_secret_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire = ReadTripwire(FakeRedis())
    monkeypatch.setattr(bootstrap, "build_redis_client", lambda _: wire)
    base = Settings(_env_file=None)
    settings = base.model_copy(
        update={
            "demo": base.demo.model_copy(
                update={
                    "durable_backend": "redis",
                    "history_manifest_json": HistoryManifest(
                        mailboxes=(mapping(),)
                    ).model_dump_json(),
                }
            )
        }
    )
    assert build_historical_provider(settings).resolve_slot("account-e") == "e"
    ambiguous = settings.model_copy(
        update={
            "demo": settings.demo.model_copy(
                update={
                    "history_manifest": tmp_path / "unused.json",
                }
            )
        }
    )
    with pytest.raises(ValueError, match="only one"):
        build_historical_provider(ambiguous)


def test_report_filters_business_classification_dates_and_dedup_remain_shared() -> None:
    client = FakeRedis()
    rows = (mapping("e"), mapping("f"))
    for row in rows:
        seed(client, row)
        # Non-enquiries remain visible on the desk, excluded by the archive.
        empty = request(row.slot, suffix="NEWSLETTER")
        empty = empty.model_copy(
            update={
                "record": ShipmentRecord(
                    request_id=empty.request_id,
                    source=RequestSource.EMAIL,
                )
            }
        )
        client.hset(key(row, "requests"), empty.request_id, empty.model_dump_json())
        closed = request(row.slot, RequestState.QUOTATION_SENT, "OLD")
        client.hset(key(row, "requests"), closed.request_id, closed.model_dump_json())
    view = HistoricalProvider(
        HistoryManifest(mailboxes=rows), RedisHistoryReader(ReadTripwire(client))
    ).view()
    snap = live_serialize.snapshot(view)
    assert snap["counts"]["received"] == 2  # duplicate base ids counted once
    assert snap["counts"]["pending"] == 1 and snap["counts"]["quoted"] == 1
    all_time = live_serialize.archive(view, live_serialize.ArchiveQuery())
    assert all_time["total"] == 4  # archive preserves each owning mailbox copy
    assert live_serialize.archive(view, live_serialize.ArchiveQuery(account="e"))["total"] == 2
    assert live_serialize.archive(view, live_serialize.ArchiveQuery(text="BLR"))["total"] == 4
    assert live_serialize.archive(view, live_serialize.ArchiveQuery(since=AT))["total"] == 2
    summary = live_serialize.admin_mailboxes_summary(view)
    assert summary["totals"] == {"pending": 2, "completed": 2}


def test_no_queue_result_or_credentials_are_read_and_refreshes_are_read_only() -> None:
    client = FakeRedis()
    row = mapping()
    seed(client, row)
    client.set("rq:results:expired", "expired-or-missing-result")
    client.set("translog:gmail:credentials:e", "send-capable-token-tripwire")
    wire = ReadTripwire(client)
    provider = HistoricalProvider(HistoryManifest(mailboxes=(row,)), RedisHistoryReader(wire))
    for _ in range(2):
        provider._at = float("-inf")
        assert live_serialize.archive(provider.view(), live_serialize.ArchiveQuery())["total"] == 1
    assert all(
        k.startswith(f"translog:store:{row.namespace}:") or k == AUTOMATION_PAUSE_KEY
        for _, k in wire.reads
    )
    assert wire.attempted == []


def test_normal_live_overlay_preserves_active_owner_and_disconnected_history() -> None:
    client = FakeRedis()
    rows = (mapping("e"), mapping("f"))
    for row in rows:
        seed(client, row)
    provider = HistoricalProvider(
        HistoryManifest(mailboxes=rows), RedisHistoryReader(ReadTripwire(client))
    )
    # A passive test double models an already running session, never constructs
    # one. Production workflow regression is covered by the full existing suite.
    active = SimpleNamespace(
        account=SimpleNamespace(state_id=rows[0].namespace),
        mailbox_address=rows[0].address,
        last_poll_error=None,
        audit=SimpleNamespace(events=[]),
    )
    multi = object.__new__(MultiAccountSession)
    multi.sessions = {"e": active}
    view = provider.view(multi)
    assert view.sessions["e"] is active
    assert "f" in view.sessions and view.availability[1]["gmail_connected"] is False
    active.account.state_id = "e-wrong-namespace"
    assert "e" not in provider.view(multi).sessions
    active.account.state_id = rows[0].namespace
    active.mailbox_address = "new-owner@example.invalid"
    view = provider.view(multi)
    assert "e" not in view.sessions
    assert view.availability[0]["problems"] == ["mailbox identity changed"]


def test_live_slots_are_not_reread_and_history_slots_still_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from translog_quote.interface.web import historical

    clock = [1000.0]
    monkeypatch.setattr(historical.time, "monotonic", lambda: clock[0])
    client = FakeRedis()
    rows = (mapping("e"), mapping("f"))
    for row in rows:
        seed(client, row)
    wire = ReadTripwire(client)
    provider = HistoricalProvider(HistoryManifest(mailboxes=rows), RedisHistoryReader(wire))
    active = SimpleNamespace(
        account=SimpleNamespace(state_id=rows[0].namespace),
        mailbox_address=rows[0].address,
        last_poll_error=None,
        audit=SimpleNamespace(events=[]),
    )
    multi = object.__new__(MultiAccountSession)
    multi.sessions = {"e": active}

    def store_reads(row: HistoryMailbox) -> int:
        return sum(k.startswith(f"translog:store:{row.namespace}:") for _, k in wire.reads)

    def total(view: Any) -> int:
        return sum(len(s.requests) for k, s in view.sessions.items() if k != "e" or s is not active)

    view = provider.view(multi)
    assert view.sessions["e"] is active and store_reads(rows[0]) == 0
    first = store_reads(rows[1])
    assert first > 0 and total(view) == 1

    # Within 30 s nothing is re-read; after it only the history-only slot is.
    newer = request("f", suffix="NEWER")
    client.hset(key(rows[1], "requests"), newer.request_id, newer.model_dump_json())
    clock[0] += 29
    assert total(provider.view(multi)) == 1 and store_reads(rows[1]) == first
    clock[0] += 1
    assert total(provider.view(multi)) == 2
    assert store_reads(rows[1]) == 2 * first and store_reads(rows[0]) == 0

    # A slot that stops being live shows its stored history at once, not 30 s later.
    multi.sessions = {}
    view = provider.view(multi)
    assert "e" in view.sessions and store_reads(rows[0]) > 0 and total(view) == 3
    assert wire.attempted == []


def test_mismatched_overlay_cannot_read_or_act_under_old_roster(fleet: Any) -> None:
    server, _ = fleet
    active = SimpleNamespace(
        account=SimpleNamespace(state_id="e-wrong-namespace"),
        mailbox_address=mapping("e").address,
        requests={"e:R-ENQUIRY": object()},
    )
    multi = object.__new__(MultiAccountSession)
    multi.sessions = {"e": active}
    multi.close = lambda: None
    server.live = multi
    server.maintenance_read_only = False
    cookie = user_cookie("operator-e@example.invalid")
    try:
        for path in ("/api/live/state", "/api/live/archive"):
            assert call(server, "GET", path, cookie=cookie)[0] == 503
        for action in ("quotation/preview", "clarification/approve", "poll"):
            assert (
                call(
                    server,
                    "POST",
                    f"/api/live/{action}",
                    {"request_id": "e:R-ENQUIRY"},
                    cookie=cookie,
                )[0]
                == 409
            )
        assert (
            call(
                server,
                "GET",
                "/api/live/state",
                cookie=user_cookie(
                    "operator-f@example.invalid",
                ),
            )[0]
            == 200
        )
    finally:
        server.live = None
        server.maintenance_read_only = True


@pytest.mark.parametrize("flag", ["maintenance_read_only", "history_only"])
def test_read_only_run_never_calls_operational_startup_with_zero_gmail_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flag: str,
) -> None:
    from translog_quote.interface.web import server

    client = FakeRedis()
    row = mapping()
    seed(client, row)
    manifest = tmp_path / "history.json"
    manifest.write_text(HistoryManifest(mailboxes=(row,)).model_dump_json())
    wire = ReadTripwire(client)
    monkeypatch.setattr(bootstrap, "build_redis_client", lambda _: wire)
    monkeypatch.setattr(server, "build_live_session", fail)
    monkeypatch.setattr(DemoServer, "serve_forever", lambda self: None)
    base = Settings(_env_file=None)
    settings = base.model_copy(
        update={
            "demo": base.demo.model_copy(
                update={
                    "state_dir": tmp_path,
                    flag: True,
                    "durable_backend": "redis",
                    "history_manifest": manifest,
                }
            )
        }
    )
    assert settings.openrouter.api_key is None and settings.gmail.approver_address is None
    assert run(host="127.0.0.1", port=0, settings=settings, live=True) == 0
    assert build_historical_provider(settings).resolve_slot("account-e") == "e"
    assert wire.attempted == []


def test_reconnection_website_with_zero_grants(tmp_path, monkeypatch):
    from translog_quote.adapters.credentials import new_key
    from translog_quote.interface.web import server
    from translog_quote.interface.web.onboarding_store import OnboardingRefused

    row = mapping()
    client = FakeRedis()
    seed(client, row)
    wire = ReadTripwire(client)
    monkeypatch.setattr(bootstrap, "build_redis_client", lambda _: wire)
    monkeypatch.setattr(server, "build_live_session", fail)
    monkeypatch.setenv("TRANSLOG_TOKEN_ENCRYPTION_KEY", new_key(1))
    settings = Settings(
        _env_file=None,
        demo={
            "history_manifest_json": HistoryManifest(mailboxes=(row,)).model_dump_json(),
            "durable_backend": "redis",
            "maintenance_read_only": True,
            "history_only": True,
        },
        gmail={"send_enabled": False},
        onboarding={
            "public_base_url": "https://desk.example",
            "google_client_id": "fixture",
            "google_client_secret": "fixture",
            "credentials_dir": tmp_path,
            "reconnect_only": True,
        },
    )

    def probe(instance):
        assert instance.history.view().sessions[row.slot]
        assert instance.reconnection and instance.live is None and instance.poller is None
        service = instance.onboarding
        assert service._on_connected is None
        assert service._required == bootstrap.hosted_required_scopes(settings)
        with pytest.raises(OnboardingRefused):
            service.create_invite(slot=row.slot, address="other@example.invalid", operator="Owner")
        link = service.create_invite(slot=row.slot, address=row.address, operator="Owner")
        assert service.inspect(link.url.split("#")[1]).address == row.address

    monkeypatch.setattr(DemoServer, "serve_forever", probe)
    assert run(host="127.0.0.1", port=0, settings=settings, live=True) == 0
    assert wire.attempted == []

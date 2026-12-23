"""One enquiry through the whole desk, as production wires it, on synthetic data.

Incoming mail -> extraction -> validation -> clarification (held, then approved
over HTTP) -> the client's reply -> rate-search job on a real Redis queue ->
the worker's job function -> the desk -> a named person's decision over HTTP ->
the client email.

Real here: the HTTP desk with sign-in, `MultiAccountSession`/`LiveSession`, the
OpenRouter adapter's parsing and contract checks, the canonical shipment,
validation, clarification and correlation, the goods-type gate, `RedisStore`
on a disposable `redis-server`, the RQ enqueue and job fetch, the worker's job
function with the domain filter and selector, the quotation gate and audit.

Stubbed (the boundaries, so nothing leaves the process): Gmail inbound (a
scripted mailbox), the model's HTTP transport (canned JSON), Gmail outbound (a
collecting sink), the WebCargo browser (the mock adapter, simulated rates), and
the production worker loop (a plain RQ `SimpleWorker` in burst mode).
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import time
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.unit.seeded_login import login_cookie
from tests.unit.test_admin_routes import call
from tests.unit.test_multi_account_session import _write_accounts
from tests.unit.test_openrouter_adapter import envelope

from translog_quote import bootstrap
from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.adapters.extraction import OpenRouterExtractionAdapter
from translog_quote.adapters.webcargo import MockWebCargoAdapter
from translog_quote.config import Settings, WebCargoMode
from translog_quote.config.settings import DemoSettings, GmailSettings, OpenRouterSettings
from translog_quote.domain.email import RawEmail
from translog_quote.interface.web import live_session as live_session_module
from translog_quote.interface.web.admin import DASHBOARD_TOKEN_VAR
from translog_quote.interface.web.multi_account_session import MultiAccountSession
from translog_quote.interface.web.server import USERS_VAR, DemoServer
from translog_quote.interface.worker import jobs as worker_jobs
from translog_quote.pipeline.audit import AuditEventType

CANARY = "canary-e2e-5b1f"
CLIENT = f"{CANARY}@client.example.com"
ACCOUNT = "acct-e2e"
OPERATOR = "operator@translog.example"
APPROVER = "Synthetic Approver"
NOW = datetime.now(UTC)

ENQUIRY = RawEmail(
    message_id="<e2e-enquiry@client.example.com>",
    from_address=CLIENT,
    subject=f"Rate required - Delhi to Singapore ({CANARY})",
    body_text="500 KG, Delhi (DEL) to Singapore (SIN), 34 x 24 x 6 inches, Non-Haz.",
    received_at=NOW - timedelta(hours=2),
)
REPLY = RawEmail(
    message_id="<e2e-reply@client.example.com>",
    from_address=CLIENT,
    subject=f"Re: Rate required - Delhi to Singapore ({CANARY})",
    body_text=(
        "Commodity: Engineering components\nChemical: No\nPieces: 10 cartons\n"
        "Delivery: Airport to airport\nShipment date: 15 March"
    ),
    received_at=NOW - timedelta(hours=1),
    in_reply_to=ENQUIRY.message_id,
    references=(ENQUIRY.message_id,),
)

#: What the model answers, as JSON on the wire: the adapter parses and checks it.
ENQUIRY_JSON = {
    "origin": {"status": "stated", "value": "Delhi (DEL)"},
    "destination": {"status": "stated", "value": "Singapore (SIN)"},
    "weight_kg": {"status": "stated", "value": 500.0},
    "dimensions_in": {"status": "stated", "value": {"length": 34, "width": 24, "height": 6}},
    "cargo_type": {"status": "stated", "value": "Non-Haz"},
}
REPLY_JSON = {
    "commodity": {"status": "stated", "value": "Engineering components"},
    "is_chemical": {"status": "stated", "value": False},
    "pcs": {"status": "stated", "value": 10},
    "delivery_type": {"status": "stated", "value": "airport"},
    # Yearless, as a client writes it: resolves to the next 15 March.
    "ship_date": {"status": "stated", "value": "2026-03-15", "evidence": "Shipment date: 15 March"},
}


class _Mailbox:
    """Gmail inbound: what the mailbox holds now. `arrive` adds a message."""

    def __init__(self, *emails: RawEmail) -> None:
        self.emails = list(emails)

    def fetch_new(self, *, since: object = None, **_: object) -> tuple[RawEmail, ...]:
        return tuple(self.emails)


class _ModelTransport:
    """The model's HTTP transport: canned completions, in the order asked."""

    def __init__(self, *answers: dict[str, Any]) -> None:
        self._answers = list(answers)
        self.calls = 0

    def post_chat_completion(self, _payload: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        return envelope(json.dumps(self._answers.pop(0)))


@pytest.fixture
def redis_url() -> Iterator[str]:
    """A disposable `redis-server` on a loopback TCP port (CI and the sandbox have
    one). TCP, not a unix socket: the production client sets TCP keepalive."""
    import socket

    from redis import Redis
    from redis.exceptions import ConnectionError as RedisConnectionError

    binary = shutil.which("redis-server")
    if not binary:
        pytest.skip("disposable Redis binary unavailable")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    proc = subprocess.Popen(
        [binary, "--bind", "127.0.0.1", "--port", str(port), "--save", "", "--appendonly", "no"],
        stdout=subprocess.DEVNULL,
    )
    client = Redis(host="127.0.0.1", port=port)
    for _ in range(200):
        try:
            client.ping()
            break
        except RedisConnectionError:
            time.sleep(0.02)
    client.close()
    yield f"redis://127.0.0.1:{port}/0"
    proc.terminate()
    proc.wait(timeout=5)


@pytest.fixture
def desk(
    tmp_path: Path, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[DemoServer, _Mailbox, CollectingEmailSink, _ModelTransport, Settings]]:
    import threading

    mailbox = _Mailbox(ENQUIRY)
    sink = CollectingEmailSink()
    model = _ModelTransport(ENQUIRY_JSON, REPLY_JSON)
    monkeypatch.setattr(
        bootstrap,
        "build_extractor",
        lambda settings: OpenRouterExtractionAdapter(transport=model, model="test"),
    )
    monkeypatch.setattr(bootstrap, "build_gmail_email_sink", lambda settings, **_: sink)
    monkeypatch.setattr(bootstrap, "build_gmail_email_source", lambda settings, **_: mailbox)

    def no_demo_provider() -> object:
        raise AssertionError("browser mode must not build the simulated in-process provider")

    monkeypatch.setattr(live_session_module.bootstrap, "build_demo_rate_provider", no_demo_provider)
    # The worker's provider: the mock adapter stands in for the WebCargo browser.
    monkeypatch.setattr(worker_jobs, "_resolve_provider", MockWebCargoAdapter)
    monkeypatch.setenv(DASHBOARD_TOKEN_VAR, "synthetic-e2e-desk-secret")
    monkeypatch.setenv(USERS_VAR, json.dumps({OPERATOR: {"slot": ACCOUNT}}))

    accounts_dir = tmp_path / "config"
    _write_accounts(accounts_dir, (ACCOUNT, True))
    base = Settings(
        openrouter=OpenRouterSettings(api_key="synthetic-not-a-key"),  # type: ignore[arg-type]
        gmail=GmailSettings(
            accounts_dir=accounts_dir,
            test_address="solo@example.com",
            approver_address="ops@example.com",
            send_enabled=True,
        ),
        demo=DemoSettings(
            state_dir=tmp_path / "state",
            durable_backend="redis",
            startup_mode="operations",
            operations_since=NOW - timedelta(days=1),
        ),
    )
    settings = base.model_copy(
        update={
            "queue": base.queue.model_copy(update={"redis_url": redis_url}),
            "webcargo": base.webcargo.model_copy(update={"mode": WebCargoMode.BROWSER}),
            "goods_type": base.goods_type.model_copy(
                update={"special_handling": ("battery", "lithium", "perishable")}
            ),
        }
    )
    session = MultiAccountSession.build(settings)
    server = DemoServer(("127.0.0.1", 0), settings, live_session=session)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, mailbox, sink, model, settings
    server.shutdown()
    server.server_close()
    session.close()


def _run_worker(settings: Settings) -> int:
    """Drain the rate-search queue once, in-process, as the worker would."""
    from redis import Redis
    from rq import Queue, SimpleWorker

    connection = Redis.from_url(settings.queue.redis_url)
    queue = Queue(settings.queue.rate_search_queue, connection=connection)
    waiting = queue.count
    SimpleWorker([queue], connection=connection).work(burst=True)
    connection.close()
    return waiting


def _queued(settings: Settings) -> int:
    from redis import Redis
    from rq import Queue

    connection = Redis.from_url(settings.queue.redis_url)
    try:
        return Queue(settings.queue.rate_search_queue, connection=connection).count
    finally:
        connection.close()


def _only(snapshot: dict[str, Any]) -> dict[str, Any]:
    rows = snapshot["requests"]
    assert len(rows) == 1, rows
    return rows[0]


def _to_client(sink: CollectingEmailSink) -> list[Any]:
    return [m for m in sink.sent if m.to_address == CLIENT]


def _to_rate_decision(desk: Any) -> tuple[str, str]:
    """Drive the enquiry up to the quotation decision. Returns (request id, cookie)."""
    server, mailbox, sink, model, settings = desk
    cookie = login_cookie(server, OPERATOR)

    # 1. Incoming mail: extracted, incomplete, a clarification drafted and HELD.
    status, snap, _ = call(server, "POST", "/api/live/poll", {}, cookie=cookie)
    assert status == 200
    row = _only(snap)
    request_id = row["request_id"]
    assert request_id.startswith(f"{ACCOUNT}:")
    assert model.calls == 1
    assert sink.sent == [], "nothing leaves before a person approves"
    assert _queued(settings) == 0, "nothing is searched while fields are missing"

    # 2. A named person approves the clarification over HTTP; only then it goes.
    refused = call(
        server, "POST", "/api/live/clarification/approve", {"request_id": request_id}, cookie=cookie
    )
    assert refused[0] == 409 and sink.sent == [], "no name, no send"
    status, _, _ = call(
        server,
        "POST",
        "/api/live/clarification/approve",
        {"by": APPROVER, "request_id": request_id},
        cookie=cookie,
    )
    assert status == 200
    [question] = _to_client(sink)
    assert question.in_reply_to == ENQUIRY.message_id

    # 3. The reply arrives, is matched by its References chain, merged, validated,
    #    and becomes exactly one job on the real Redis queue.
    mailbox.emails.append(REPLY)
    status, snap, _ = call(server, "POST", "/api/live/poll", {}, cookie=cookie)
    assert status == 200 and _only(snap)["request_id"] == request_id
    assert model.calls == 2
    assert _queued(settings) == 1
    call(server, "POST", "/api/live/poll", {}, cookie=cookie)
    assert _queued(settings) == 1, "a pending search is never enqueued twice"

    # 4. The worker runs the job: provider -> filter -> select, result into Redis.
    assert _run_worker(settings) == 1
    assert _queued(settings) == 0

    # 5. The desk picks the result up and holds the quotation for a decision.
    status, snap, _ = call(server, "POST", "/api/live/poll", {}, cookie=cookie)
    assert status == 200
    status, detail, _ = call(
        server, "GET", f"/api/live/state?request_id={request_id}", cookie=cookie
    )
    assert status == 200
    assert len(_to_client(sink)) == 1, "the quotation waits for a person"
    return request_id, cookie


def _stored_state(settings: Settings, session: Any, request_id: str) -> str:
    """The request's state as persisted in Redis, read back independently."""
    from redis import Redis

    from translog_quote.domain.workflow import QuotationRequest

    connection = Redis.from_url(settings.queue.redis_url)
    try:
        key = f"translog:store:{session.account.state_id}:requests"
        raw = connection.hget(key, request_id)
    finally:
        connection.close()
    assert raw is not None, "the request is persisted in Redis"
    return QuotationRequest.model_validate_json(raw).state.value


def _events(server: DemoServer, request_id: str) -> list[AuditEventType]:
    session = server.live.sessions[ACCOUNT]  # type: ignore[union-attr]
    return [e.event for e in session.audit.events if e.request_id == request_id]


def test_an_enquiry_runs_end_to_end_and_the_quotation_goes_once_after_approval(
    desk: Any, caplog: pytest.LogCaptureFixture
) -> None:
    server, _mailbox, sink, _model, settings = desk
    with caplog.at_level(logging.DEBUG):
        request_id, cookie = _to_rate_decision(desk)
        session = server.live.sessions[ACCOUNT]  # type: ignore[union-attr]
        request = session.requests[request_id]
        assert request.awaiting_quotation_decision
        assert request.rates is not None and request.rates.selection is not None
        assert request.rates.selection.rate.carrier_code == "TK", "fastest eligible (mock)"
        assert request.record.ship_date is not None and request.record.ship_date > date.today()

        # 6. No name: refused, nothing sent.
        status, _, _ = call(
            server,
            "POST",
            "/api/live/quotation/decide",
            {"decision": "approve", "by": "", "request_id": request_id},
            cookie=cookie,
        )
        assert status == 409 and len(_to_client(sink)) == 1

        # 7. A named person approves: exactly one quotation goes to the client.
        status, _, _ = call(
            server,
            "POST",
            "/api/live/quotation/decide",
            {"decision": "approve", "by": APPROVER, "request_id": request_id},
            cookie=cookie,
        )
        assert status == 200
        question, quotation = _to_client(sink)
        assert quotation.request_id == request_id
        assert quotation.in_reply_to is not None

        # 8. The same approval again sends nothing more.
        status, _, _ = call(
            server,
            "POST",
            "/api/live/quotation/decide",
            {"decision": "approve", "by": APPROVER, "request_id": request_id},
            cookie=cookie,
        )
        assert status == 409 and len(_to_client(sink)) == 2

        # 9. Persisted in Redis, audited in order, findable by the desk search.
        assert _stored_state(settings, session, request_id) == "quotation_sent"
        events = _events(server, request_id)
        for earlier, later in (
            (AuditEventType.EMAIL_RECEIVED, AuditEventType.CLARIFICATION_SENT),
            (AuditEventType.CLARIFICATION_SENT, AuditEventType.RATE_SELECTED),
            (AuditEventType.RATE_SELECTED, AuditEventType.APPROVAL_DECIDED),
            (AuditEventType.APPROVAL_DECIDED, AuditEventType.QUOTATION_SENT),
        ):
            assert events.index(earlier) < events.index(later), (earlier, later)
        assert events.count(AuditEventType.QUOTATION_SENT) == 1
        status, found, _ = call(server, "POST", "/api/live/archive", {"q": CANARY}, cookie=cookie)
        assert status == 200 and [i["request_id"] for i in found["items"]] == [request_id]

    # Client address and subject carry the canary; no log line may.
    leaks = [r.getMessage() for r in caplog.records if CANARY in r.getMessage()]
    assert leaks == []
    assert settings.webcargo.mode is WebCargoMode.BROWSER


def test_a_declined_quotation_sends_nothing_to_the_client(desk: Any) -> None:
    server, _mailbox, sink, _model, _settings = desk
    request_id, cookie = _to_rate_decision(desk)
    # A word that is not a decision is refused; there is no default either way.
    status, _, _ = call(
        server,
        "POST",
        "/api/live/quotation/decide",
        {"decision": "reject", "by": APPROVER, "request_id": request_id},
        cookie=cookie,
    )
    assert status == 409 and len(_to_client(sink)) == 1
    status, _, _ = call(
        server,
        "POST",
        "/api/live/quotation/decide",
        {"decision": "decline", "by": APPROVER, "request_id": request_id, "reason": "Synthetic"},
        cookie=cookie,
    )
    assert status == 200
    assert len(_to_client(sink)) == 1, "only the earlier clarification"
    assert AuditEventType.QUOTATION_SENT not in _events(server, request_id)
    session = server.live.sessions[ACCOUNT]  # type: ignore[union-attr]
    assert _stored_state(_settings, session, request_id) == "maker_rejected"

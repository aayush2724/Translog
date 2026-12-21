"""Composition root — the only module permitted to name a concrete adapter.

Read this file to learn how the system is assembled. That it is the single
exception to the dependency rule is what makes the rest of the rule enforceable:
without it, "swap the adapter" degrades into a flag check somewhere in the middle
of the pipeline.

Every function here returns a **port or a domain type**, never an adapter type.
That is what lets `interface/` drive the real system while remaining unable to
name — or accidentally depend on — the implementation behind it.
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from translog_quote.config import Settings, load_settings
from translog_quote.config.settings import is_valid_account_id

_log = logging.getLogger("translog.bootstrap")

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence
    from datetime import datetime

    from translog_quote.config import GmailAccount
    from translog_quote.domain.clarification import UnresolvedPlace
    from translog_quote.domain.conversation import CorrelationPolicy
    from translog_quote.domain.email import RawEmail
    from translog_quote.domain.shipment import ShipmentRecord
    from translog_quote.pipeline import (
        ClarificationWorkflow,
        InboundRouter,
        QuotationStage,
    )
    from translog_quote.pipeline.audit import AuditSink
    from translog_quote.pipeline.intent_decider import IntentDecider
    from translog_quote.ports import (
        ApprovalPort,
        ClockPort,
        DeferredApprovalPort,
        EmailSink,
        EmailSource,
        ExtractionPort,
        LocationResolverPort,
        RateSearchPort,
        StorePort,
    )
    from translog_quote.ports.mailbox_consent import MailboxConsent
    from translog_quote.ports.mailbox_credentials import MailboxCredentialStore
    from translog_quote.ports.store import DraftStorePort

__all__ = [
    "Settings",
    "account_state_dir",
    "authorize_gmail",
    "authorize_gmail_send",
    "build_browser_rate_provider",
    "build_clarification_workflow",
    "build_console_approval",
    "build_location_resolver",
    "build_mailbox_consent",
    "build_recorded_approval",
    "build_correlation_policy",
    "build_demo_rate_provider",
    "build_extractor",
    "build_gmail_email_sink",
    "build_gmail_email_source",
    "build_hosted_credential_store",
    "build_inbound_router",
    "build_intent_shadow_decider",
    "build_intent_shadow_runner",
    "build_intent_shadow_review_stores",
    "build_rate_provider",
    "build_fixed_clock",
    "build_system_clock",
    "build_fixture_email_source",
    "build_memory_store",
    "build_persistent_store",
    "build_outbox_sink",
    "build_quotation_stage",
    "commit_request",
    "commit_thread",
    "ensure_worker_session_authenticated",
    "hosted_account",
    "hosted_required_scopes",
    "load_settings",
    "persistent_state_files",
    "resolve_hosted_accounts",
    "seed_store",
]


def build_extractor(settings: Settings) -> ExtractionPort:
    """The live extraction port, backed by OpenRouter.

    Raises `PermanentFailure` at construction when the API key or model is
    missing, rather than at first use — a missing key found halfway through a
    client's email is a worse place to discover it.
    """
    from translog_quote.adapters.extraction import build_openrouter_extractor

    return build_openrouter_extractor(settings)


def build_fixture_email_source(settings: Settings, scenario: str) -> EmailSource:
    """An `EmailSource` over one fixture scenario directory.

    Returns the port, not the fixture-scenario object: callers get `RawEmail`
    values and nothing that would tie them to how those emails were stored.
    """
    from translog_quote.adapters.email import FixtureEmailSource

    return FixtureEmailSource(settings.demo.email_fixtures_dir / scenario)


def build_gmail_email_source(
    settings: Settings,
    *,
    account: GmailAccount | None = None,
    max_results: int | None = None,
    overlap_seconds: float = 0.0,
    is_internal: Callable[[RawEmail], bool] | None = None,
    sent_by_us: Callable[[], Collection[str]] | None = None,
    seen: Callable[[str], bool] | None = None,
    get_budget: int | None = None,
    quarantined_ids: frozenset[str] | None = None,
) -> EmailSource:
    """An `EmailSource` over one Gmail mailbox (Phase 10.3).

    Receive-only, and never built implicitly: the fixture source stays the
    default everywhere, and only the explicit Gmail commands ask for this one.
    Refuses to build without a configured mailbox address, and the transport
    refuses without the git-ignored OAuth token file.

    ``account`` selects which mailbox to read: given, it uses that account's
    address, read token and query; omitted, it uses the single-account
    ``settings.gmail.*`` fields exactly as before. The transport tuning
    (timeouts, retries) is global either way — the per-account model carries only
    what differs between mailboxes.

    `max_results` raises the configured one-message ceiling for a caller that
    genuinely needs a conversation rather than a message — reading an enquiry
    and its reply takes two. It stays an explicit argument so the narrow
    default is what every other caller gets.
    """
    from translog_quote.adapters.email import GmailEmailSource, HttpxGmailTransport
    from translog_quote.errors import PermanentFailure

    gmail = settings.gmail
    address = gmail.test_address if account is None else account.address
    read_token_path = gmail.token_path if account is None else account.read_token_path
    query = gmail.query if account is None else account.query
    if not address:
        if account is None:
            raise PermanentFailure(
                "No Gmail test mailbox configured. Set TRANSLOG_GMAIL__TEST_ADDRESS "
                "in .env (see .env.example)."
            )
        raise PermanentFailure(
            f"Gmail account {account.account_id!r} has no address; cannot read its mailbox."
        )

    if account is not None and account.credential_source == "hosted":
        transport = HttpxGmailTransport(
            token_provider=_hosted_token_provider(settings, account),
            timeout_seconds=gmail.timeout_seconds,
            max_retries=gmail.max_retries,
            backoff_seconds=gmail.retry_backoff_seconds,
        )
    else:
        transport = HttpxGmailTransport(
            token_path=read_token_path,
            timeout_seconds=gmail.timeout_seconds,
            max_retries=gmail.max_retries,
            backoff_seconds=gmail.retry_backoff_seconds,
        )
    slot, _, trial_digest = settings.demo.unsent_reply_recovery.partition(":")
    trial = (
        (settings.demo.unsent_reply_trial_gmail_id, trial_digest)
        if account is not None
        and account.credential_source == "hosted"
        and account.account_id == slot
        and trial_digest
        and settings.demo.unsent_reply_trial_gmail_id
        else None
    )
    return GmailEmailSource(
        transport,
        mailbox_address=address,
        employee_review_addresses=gmail.employee_review_addresses,
        recovery_trial=trial,
        query=query,
        max_results=gmail.max_results if max_results is None else max_results,
        overlap_seconds=overlap_seconds,
        # Approval mail we sent ourselves must not spend the client fetch budget.
        is_internal=is_internal,
        # What this run has already sent, so a mailbox that both reads and
        # sends does not feed Translog its own words back as a client's.
        sent_by_us=sent_by_us,
        # What this run has already handled, so an old unresolved clarification
        # draft cannot keep spending the oldest-first fetch budget and starve
        # newer mail behind it. Operations path only; None elsewhere.
        seen=seen,
        # Hard ceiling on messages.get calls per poll, independent of the
        # client-message fetch_cap. Prevents quota-freeze spirals on mailboxes
        # with large overlap windows (e.g., after a quota-induced hold).
        get_budget=get_budget,
        # Gmail ids that failed to parse in a previous session, loaded from
        # the durable quarantine store. Skipped pre-get on restart.
        quarantined_ids=quarantined_ids,
    )


def authorize_gmail(settings: Settings) -> Path:
    """Run the one-time interactive Gmail OAuth consent; returns the token path.

    Only ever called by the explicit `gmail-auth` command — nothing authorizes
    automatically.
    """
    from translog_quote.adapters.email.gmail_auth import run_consent_flow

    return run_consent_flow(
        client_secret_path=settings.gmail.client_secret_path,
        token_path=settings.gmail.token_path,
    )


def authorize_gmail_send(settings: Settings) -> Path:
    """Run the one-time Gmail **send** consent; returns the send token path.

    A second, separate grant into a second, separate file. The same Desktop
    OAuth client is reused, but the scope and the token are not: after this the
    project holds one credential that can only read and one that can only send.
    """
    from translog_quote.adapters.email.gmail_auth import run_consent_flow
    from translog_quote.adapters.email.gmail_send import GMAIL_SEND_SCOPE

    return run_consent_flow(
        client_secret_path=settings.gmail.client_secret_path,
        token_path=settings.gmail.send_token_path,
        scope=GMAIL_SEND_SCOPE,
    )


def build_correlation_policy() -> CorrelationPolicy:
    """How a reply is matched to its enquiry: RFC header chains only.

    Returns the policy contract, not the class, so no caller can come to
    depend on which rule is behind it.
    """
    from translog_quote.domain.conversation import HeaderChainCorrelation

    return HeaderChainCorrelation()


def build_inbound_router(
    settings: Settings,
    *,
    new_request_id: Callable[[RawEmail], str],
    store: StorePort | None = None,
    extractor: ExtractionPort | None = None,
    audit: AuditSink | None = None,
    sink: EmailSink | None = None,
    clock: ClockPort | None = None,
    place_check: Callable[[ShipmentRecord], Sequence[UnresolvedPlace]] | None = None,
    intent_decider: IntentDecider | None = None,
) -> InboundRouter:
    """Correlation plus the clarification loop, over **one shared store**.

    ``intent_decider`` is for tests of the M2-B candidate engine. Production
    passes nothing: ``settings.conversation.mode`` is ``off``, which means the
    legacy regex reading, and no conversation model is built.

    Sharing matters: the router reads threads from the same store the workflow
    writes requests to, so a reply correlated to R-123 merges into the record
    R-123 actually has. Two stores would correlate correctly and merge into
    nothing.

    `sink` is where an *approved* clarification is released. It defaults to the
    outbox sink, which delivers nothing — so a caller has to ask, explicitly
    and by argument, for a router whose drafts can reach a real client. The
    approval gate is unchanged either way: the sink is what happens after a
    person says yes, never a substitute for one.
    """
    from translog_quote.pipeline import InboundRouter

    shared = store or build_memory_store()
    return InboundRouter(
        policy=build_correlation_policy(),
        workflow=build_clarification_workflow(
            settings,
            store=shared,
            extractor=extractor,
            audit=audit,
            sink=sink,
            clock=clock,
            place_check=place_check,
        ),
        store=shared,
        new_request_id=new_request_id,
        intent_decider=intent_decider,
    )


def build_offline_gmail_reader(
    transport: Any,
    *,
    mailbox_address: str,
    employee_review_addresses: Mapping[str, str] | None = None,
    is_internal: Callable[[RawEmail], bool] | None = None,
    seen: Callable[[str], bool] | None = None,
) -> Any:
    """The real Gmail source over a caller-supplied, already-offline transport.

    For the conversation evaluation replay (``translog_quote.evaluation``) only.
    It never builds a network transport and never reads a token. The caller
    passes an in-memory transport that serves synthetic Gmail API payloads, so
    the replay exercises the production parser, intake filters and employee
    verification without contacting Google.
    """
    from translog_quote.adapters.email import GmailEmailSource

    return GmailEmailSource(
        transport,
        mailbox_address=mailbox_address,
        employee_review_addresses=employee_review_addresses,
        is_internal=is_internal,
        seen=seen,
    )


def build_conversation_analyzer(
    *,
    store: Any,
    source: Any,
    clock: ClockPort,
    mode: str = "off",
    account_id: str = "",
    employees: Mapping[str, str] | None = None,
    company_domains: tuple[str, ...] = (),
    observer: Any = None,
    max_model_calls: int = 0,
    visibility_writes: bool = False,
    sent_budget: int | None = None,
    gates: Any = None,
    desk_facts: Any = None,
    fence_closed: Any = None,
    ceilings: Mapping[str, str] | None = None,
) -> Any:
    """The conversation outcome engine (plan §9, §11) for one account.

    Production configuration allows only mode ``off`` (``ConversationSettings``),
    in which the analyzer returns before any read or write. Other modes are for
    tests and the offline evaluation replay until the M5/M6 activation steps.
    """
    from translog_quote.domain.conversation.roles import IdentityRegistry
    from translog_quote.pipeline.conversation.analyzer import ConversationAnalyzer
    from translog_quote.pipeline.conversation.reconstructor import (
        DEFAULT_SENT_BUDGET,
        ConversationReconstructor,
    )

    if mode not in ("off", "shadow", "suggest", "auto"):
        raise ValueError(f"unknown conversation mode {mode!r}")
    registry = IdentityRegistry(
        employees={k.casefold(): v.casefold() for k, v in (employees or {}).items()},
        company_domains=frozenset(d.casefold() for d in company_domains),
    )
    reconstructor = ConversationReconstructor(
        source,
        registry,
        account_id=account_id,
        sent_budget=DEFAULT_SENT_BUDGET if sent_budget is None else sent_budget,
    )
    return ConversationAnalyzer(
        store=store,
        reconstructor=reconstructor,
        clock=clock,
        mode=mode,  # type: ignore[arg-type]
        account_id=account_id,
        observer=observer,
        max_model_calls=max_model_calls,
        visibility_writes=visibility_writes,
        gates=gates,
        desk_facts=desk_facts,
        fence_closed=fence_closed,
        ceilings=dict(ceilings or {}),
    )


def build_conversation_observer(settings: Settings) -> Any:
    """The conversation observer for the engine, or ``None`` without a model
    key. Only built when ``conversation.mode`` is not ``off``."""
    from translog_quote.adapters.extraction.factory import build_openrouter_observer

    return build_openrouter_observer(settings)


def build_intent_shadow_decider(
    *,
    observer: Any,
    sink: Callable[[Any], None],
    clock: ClockPort,
    employees: Mapping[str, str] | None = None,
    company_domains: tuple[str, ...] = (),
    max_model_calls_per_day: int = 0,
    scope: Literal["uncertain", "all"] = "uncertain",
) -> Any:
    """M5-S1: the candidate intent engine beside regex, which stays authoritative.

    The offline evaluation, tests and ``build_intent_shadow_runner`` call this.
    Without an observer the candidate records ``unavailable`` rather than guessing.
    The result never reaches the router's decision: see ``ShadowIntentDecider``."""
    from translog_quote.domain.conversation.roles import IdentityRegistry
    from translog_quote.errors import TransientFailure
    from translog_quote.pipeline.intent_decider import (
        CandidateIntentDecider,
        LegacyIntentDecider,
        ShadowIntentDecider,
    )

    class _NoModel:
        model_id = ""

        def observe_conversation(self, view: Any) -> Any:
            raise TransientFailure("No conversation model is configured")

    return ShadowIntentDecider(
        live=LegacyIntentDecider(),
        candidate=CandidateIntentDecider(
            observer=observer or _NoModel(),
            registry=IdentityRegistry(
                employees={k.casefold(): v.casefold() for k, v in (employees or {}).items()},
                company_domains=frozenset(d.casefold() for d in company_domains),
            ),
        ),
        sink=sink,
        clock=lambda: clock.now(),
        max_model_calls_per_day=max_model_calls_per_day,
        scope=scope,
    )


_shadow_clients: dict[str, Any] = {}
_shadow_clients_lock = threading.Lock()


def _shadow_redis(settings: Settings) -> Any:
    """One Redis client per URL for every shadowed mailbox, so each does not
    open its own connection (Upstash bills the handshake of each)."""
    url = settings.queue.redis_url
    with _shadow_clients_lock:
        client = _shadow_clients.get(url)
        if client is None:
            client = _shadow_clients[url] = build_redis_client(settings)
        return client


def build_intent_shadow_runner(
    settings: Settings,
    *,
    account_id: str,
    clock: ClockPort,
    employees: Mapping[str, str] | None = None,
    company_domains: tuple[str, ...] = (),
    redis_factory: Callable[[], Any] | None = None,
) -> Any:
    """M5-S2: the live shadow runner for one mailbox, or ``None``.

    ``None`` is the answer unless every gate is open: shadow enabled, this
    mailbox allowlisted, a daily inspection budget above zero, a model key and model, and
    Redis as the durable backend. With ``None`` no model client, thread, queue or
    Redis command exists and the router keeps the plain regex decider. Any
    failure while building also answers ``None``; shadow never stops a mailbox.

    ``redis_factory`` lets the web layer hand over its one shared client, so shadow
    opens no connection of its own (Upstash bills each handshake)."""
    shadow = getattr(settings, "intent_shadow", None)
    if (
        shadow is None
        or not shadow.enabled
        or account_id not in shadow.accounts
        or shadow.max_inspections_per_account_per_day <= 0
        or settings.openrouter.api_key is None
        or not settings.openrouter.model
        or settings.demo.durable_backend != "redis"
    ):
        return None
    try:
        from translog_quote.adapters.extraction.observer import OpenRouterConversationObserver
        from translog_quote.adapters.extraction.shadow_transport import ShadowChatTransport
        from translog_quote.adapters.store.intent_shadow_redis import RedisIntentShadowStore
        from translog_quote.pipeline.intent_decider import LegacyIntentDecider
        from translog_quote.pipeline.intent_shadow_runner import ShadowRunner

        transport = ShadowChatTransport(
            api_key=settings.openrouter.api_key.get_secret_value(),
            base_url=settings.openrouter.base_url,
            connect_timeout_seconds=shadow.connect_timeout_seconds,
            read_timeout_seconds=shadow.read_timeout_seconds,
            deadline_seconds=shadow.deadline_seconds,
        )
        # No CachingObserver: its cache is an unbounded dict of customer-derived text.
        observer = OpenRouterConversationObserver(
            transport=transport, model=settings.openrouter.model
        )
        store = RedisIntentShadowStore(
            redis_factory() if redis_factory is not None else _shadow_redis(settings),
            account_id=account_id,
            daily_inspections=shadow.max_inspections_per_account_per_day,
            retention_days=shadow.retention_days,
            persist_evidence=shadow.persist_evidence,
        )

        def make_inner(sink: Callable[[Any], None]) -> Any:
            decider = build_intent_shadow_decider(
                observer=observer,
                sink=sink,
                clock=clock,
                employees=employees,
                company_domains=company_domains,
                # The durable Redis budget is the only limiter; this in-process
                # counter is set out of the way so it can never disagree with it.
                max_model_calls_per_day=1_000_000_000,
            )
            decider.meter = transport
            return decider

        return ShadowRunner(
            live=LegacyIntentDecider(),
            make_inner=make_inner,
            budget=store,
            records=store,
            clock=clock,
            queue_size=shadow.queue_size,
            max_age_seconds=shadow.queue_max_age_seconds,
            breaker_seconds=shadow.breaker_seconds,
            cancel=transport.cancel,
            release=transport.close,
        )
    except Exception as exc:  # noqa: BLE001 - fail closed: no shadow, mailbox unaffected
        _log.warning("Intent shadow not built (%s); it stays off.", type(exc).__name__)
        return None


def build_intent_shadow_review_stores(
    settings: Settings, *, redis_factory: Callable[[], Any] | None = None
) -> Callable[[str], Any] | None:
    """M5-S3: a factory from an account's state id to its shadow review store, or ``None``.

    ``None`` unless ``intent_shadow.review_enabled`` and Redis is the durable backend. With
    ``None`` the reviewer routes answer 404 and no Redis client is built or used. The client
    is fetched on each call, never at startup, so enabling review costs no command until a
    reviewer asks for something. ``redis_factory`` hands over the web layer's one shared
    client (Upstash bills each handshake)."""
    shadow = getattr(settings, "intent_shadow", None)
    if shadow is None or not shadow.review_enabled or settings.demo.durable_backend != "redis":
        return None
    from translog_quote.adapters.store.intent_shadow_review_redis import RedisShadowReviewStore

    def for_account(account_id: str) -> Any:
        client = redis_factory() if redis_factory is not None else _shadow_redis(settings)
        return RedisShadowReviewStore(
            client,
            account_id=account_id,
            verdict_retention_days=shadow.review_verdict_retention_days,
        )

    return for_account


def build_memory_store() -> StorePort:
    """The demo's request store. In memory; nothing survives the process."""
    from translog_quote.adapters.store import InMemoryStore

    return InMemoryStore()


def account_state_dir(settings: Settings, account_id: str) -> Path:
    """The directory holding one account's durable state.

    Single-account mode (no ``gmail.accounts_dir``) keeps the historical layout
    unchanged: state lives directly under ``demo.state_dir``. Multi-account mode
    nests each account under ``demo.state_dir / "accounts" / <account_id>`` so the
    mailboxes never share a requests/threads/audit/watermark file.

    ``account_id`` must be a validated slug (see :class:`GmailAccount`); a value
    that is not is rejected here too, so no caller can turn it into a path that
    escapes the state directory.
    """
    if not is_valid_account_id(account_id):
        raise ValueError(
            f"account_id {account_id!r} is not a safe slug; refusing to build a state path from it."
        )
    base = settings.demo.state_dir
    if settings.gmail.accounts_dir is None:
        return base
    return base / "accounts" / account_id


def _state_dir_for(settings: Settings, account_id: str | None) -> Path:
    """The state directory a persistence builder should use: the historical root
    when ``account_id`` is omitted (behaviour unchanged), the account's own
    directory when it is given."""
    if account_id is None:
        return settings.demo.state_dir
    return account_state_dir(settings, account_id)


def build_persistent_store(settings: Settings, *, account_id: str | None = None) -> DraftStorePort:
    """A store that outlives the process, under the git-ignored state directory.

    Asked for explicitly. The in-memory store stays the default everywhere, so
    no test and no other demo gains a file on disk by accident.

    With ``account_id`` given, the store is rooted in that account's per-account
    directory; omitted, it uses ``demo.state_dir`` exactly as before.
    """
    if settings.demo.durable_backend == "redis":
        from translog_quote.adapters.store.redis import RedisStore

        return RedisStore(build_redis_client(settings), account_id=account_id)

    from translog_quote.adapters.store import JsonFileStore

    return JsonFileStore(_state_dir_for(settings, account_id))


#: Redis client tuning, shared by the rate-search queue and the durable store so
#: they use one connection pattern (see ``build_redis_client``).
_REDIS_SOCKET_TIMEOUT_SECONDS = 5
_REDIS_HEALTH_CHECK_INTERVAL_SECONDS = 30


def build_redis_client(settings: Settings) -> Any:
    """The one resilient Redis client — for the rate-search queue AND (when
    ``demo.durable_backend == "redis"``) the durable store, watermark and audit.

    Kept in the composition root because it is the single place both the
    ``adapters`` store (via injection here) and the ``interface`` queue (which
    delegates to this) may reach without crossing the layering rule, and because
    it reads exactly one config — ``queue.redis_url`` — so there is never a second
    Redis configuration mechanism. ``redis`` is imported lazily so filesystem and
    demo runs never need it."""
    import socket

    from redis import Redis

    keepalive_options: dict[int, int] = {}
    for name, value in (("TCP_KEEPIDLE", 60), ("TCP_KEEPINTVL", 30), ("TCP_KEEPCNT", 3)):
        option = getattr(socket, name, None)
        if option is not None:
            keepalive_options[option] = value

    return Redis.from_url(
        settings.queue.redis_url,
        socket_connect_timeout=_REDIS_SOCKET_TIMEOUT_SECONDS,
        socket_timeout=_REDIS_SOCKET_TIMEOUT_SECONDS,
        health_check_interval=_REDIS_HEALTH_CHECK_INTERVAL_SECONDS,
        socket_keepalive=True,
        socket_keepalive_options=keepalive_options or None,
    )


def persistent_state_files() -> tuple[str, ...]:
    """The file names the durable store writes, for a caller that clears them.

    Named here because `bootstrap` is the only module allowed to know which
    store implementation is behind the port, and a reset command has no
    business importing an adapter to learn what to delete.
    """
    from translog_quote.adapters.store import CI_FILE, REQUESTS_FILE, THREADS_FILE

    return (REQUESTS_FILE, THREADS_FILE, CI_FILE)


def seed_store(target: StorePort, source: StorePort) -> None:
    """Copy everything `source` knows into `target`.

    Half of the commit-point model: a run works against a scratch store seeded
    from the durable one, so the workflow's own writes — which happen turn by
    turn, before anyone has approved anything — land somewhere discardable.

    Threads are the index. Every request that was ever committed was committed
    together with its thread, so walking the threads reaches every request
    without `StorePort` needing an `all_requests` it has no other use for.
    """
    for thread in source.all_threads():
        target.save_thread(thread)
        request = source.get_request(thread.request_id)
        if request is not None:
            target.save_request(request)


def commit_thread(source: StorePort, target: StorePort, request_id: str) -> None:
    """Persist only that a request's messages were seen, not the request itself.

    For a message the workflow processed and nothing wants to advance — an
    ordinary inbox email that turned out to carry no shipment at all. Recording
    the thread stops it being extracted again on every poll; deliberately *not*
    recording the request keeps a dead `NEEDS_INFO` row out of the store, where
    it could neither advance nor be explained.
    """
    thread = next((t for t in source.all_threads() if t.request_id == request_id), None)
    if thread is not None:
        target.save_thread(thread)


def commit_request(source: StorePort, target: StorePort, request_id: str) -> None:
    """Persist one request and its thread. The other half of the model.

    Called only after something irreversible has happened — a clarification was
    actually emailed, a reply was merged, the quotation gate decided. A run
    that stops at a gate having sent nothing commits nothing, so the next run
    starts from the last state a person actually authorised and redoes only
    work that can be redone safely.

    That ordering matters for more than tidiness: the transition table permits
    no way out of NEEDS_INFO except CLARIFICATION_SENT, so persisting a request
    that is merely *awaiting* approval would leave it unable to advance in any
    later process.
    """
    request = source.get_request(request_id)
    thread = next((t for t in source.all_threads() if t.request_id == request_id), None)
    # A durable store may offer an atomic request+thread commit (the Redis store
    # does, via MULTI/EXEC) so a crash cannot leave a request without its dedup
    # thread. Used when present; otherwise the two independent saves below keep
    # the filesystem/in-memory stores behaving exactly as before. StorePort is
    # unchanged — this is an optional capability, discovered by attribute.
    atomic = getattr(target, "commit_request_and_thread", None)
    if request is not None and atomic is not None:
        atomic(request, thread)
        return
    if request is not None:
        target.save_request(request)
    if thread is not None:
        target.save_thread(thread)


def build_outbox_sink(directory: Path | None = None) -> EmailSink:
    """Where clarifications go. Collected in memory, and written to a directory
    when one is given. No mail is sent."""
    from translog_quote.adapters.email import CollectingEmailSink, FileOutboxSink

    return FileOutboxSink(directory) if directory is not None else CollectingEmailSink()


def build_gmail_email_sink(settings: Settings, *, account: GmailAccount | None = None) -> EmailSink:
    """The **sending** `EmailSink`, over the send-scoped Gmail credential.

    Three independent things must be true before this returns a sink that can
    reach a real inbox, and each is checked here rather than at first send:

    1. `TRANSLOG_GMAIL__SEND_ENABLED` is on. Off is the default, so a token
       file lying around is not enough to make anything send. This master switch
       stays **global** — one setting arms or disarms outbound for every account.
    2. A sender address is known. It becomes the `From` header, which Gmail
       validates against the authenticated account.
    3. The send token file exists — enforced by the transport's constructor.

    ``account`` selects which mailbox sends: given, it uses that account's send
    token and its ``effective_sender`` (``sender_address`` or ``address``);
    omitted, it uses the single-account ``settings.gmail`` send fields, with the
    sender falling back to the test mailbox exactly as before. That fallback is a
    wiring decision and lives here, not in the settings model.
    """
    from translog_quote.adapters.email import GmailEmailSink, HttpxGmailSendTransport
    from translog_quote.errors import PermanentFailure

    gmail = settings.gmail
    if not gmail.send_enabled:
        raise PermanentFailure(
            "Outbound Gmail is disabled. Set TRANSLOG_GMAIL__SEND_ENABLED=true in .env "
            "to allow this process to send real email."
        )

    if account is None:
        sender = gmail.sender_address or gmail.test_address
        send_token_path = gmail.send_token_path
    else:
        sender = account.effective_sender
        send_token_path = account.send_token_path
    if not sender:
        if account is None:
            raise PermanentFailure(
                "No Gmail sender address configured. Set TRANSLOG_GMAIL__SENDER_ADDRESS "
                "(or TRANSLOG_GMAIL__TEST_ADDRESS) in .env (see .env.example)."
            )
        raise PermanentFailure(f"Gmail account {account.account_id!r} has no sender address.")

    if account is not None and account.credential_source == "hosted":
        transport = HttpxGmailSendTransport(
            token_provider=_hosted_token_provider(settings, account),
            timeout_seconds=gmail.timeout_seconds,
            max_retries=gmail.max_retries,
            backoff_seconds=gmail.retry_backoff_seconds,
        )
    else:
        transport = HttpxGmailSendTransport(
            token_path=send_token_path,
            timeout_seconds=gmail.timeout_seconds,
            max_retries=gmail.max_retries,
            backoff_seconds=gmail.retry_backoff_seconds,
        )
    return GmailEmailSink(transport, sender_address=sender)


# --- Hosted Gmail onboarding -------------------------------------------------

#: Read from the environment, never from ``Settings``: like the desk and admin
#: tokens, the key must not travel inside an object that gets logged or dumped.
HOSTED_KEY_VAR = "TRANSLOG_TOKEN_ENCRYPTION_KEY"
HOSTED_PREVIOUS_KEY_VAR = "TRANSLOG_TOKEN_ENCRYPTION_KEY_PREVIOUS"

_hosted_stores: dict[tuple[str, str, str], MailboxCredentialStore] = {}
_hosted_stores_lock = threading.Lock()


def build_hosted_credential_store(settings: Settings) -> MailboxCredentialStore | None:
    """The encrypted credential store, or ``None`` when hosted onboarding is not
    switched on here (not configured, or no key).

    One instance per directory and key, shared by every session and the
    onboarding service, so their writes go through the same lock. A key that is
    present but malformed raises: that is a deployment mistake to see at start-up,
    not a reason to quietly run without the feature.
    """
    if not settings.onboarding.configured:
        return None
    current = os.environ.get(HOSTED_KEY_VAR, "").strip()
    if not current:
        return None
    # Imported only now: a deployment without hosted onboarding must not need
    # the cryptography package.
    from translog_quote.adapters.credentials import EncryptedFileCredentialStore, key_ring_from

    previous = os.environ.get(HOSTED_PREVIOUS_KEY_VAR, "").strip()
    directory = settings.onboarding.credentials_dir or settings.demo.state_dir / "credentials"
    cache_key = (str(directory), current, previous)
    with _hosted_stores_lock:
        store = _hosted_stores.get(cache_key)
        if store is None:
            ring = key_ring_from(current, previous or None)
            store = EncryptedFileCredentialStore(directory, ring)
            _hosted_stores[cache_key] = store
        return store


def build_mailbox_consent(settings: Settings) -> MailboxConsent | None:
    """Google's web-client consent, or ``None`` when onboarding is not configured."""
    from translog_quote.adapters.email.gmail_web_oauth import GoogleWebConsent

    onboarding = settings.onboarding
    if not onboarding.configured or onboarding.google_client_secret is None:
        return None
    assert onboarding.google_client_id is not None
    assert onboarding.redirect_uri is not None
    return GoogleWebConsent(
        client_id=onboarding.google_client_id,
        client_secret=onboarding.google_client_secret.get_secret_value(),
        redirect_uri=onboarding.redirect_uri,
        scopes=tuple(sorted(hosted_required_scopes(settings))),
    )


def hosted_required_scopes(settings: Settings) -> frozenset[str]:
    from translog_quote.adapters.email.gmail_web_oauth import REQUIRED_SCOPES

    # Hosted consent is deliberately broader than the application's active
    # send policy. This lets connected read-only mailboxes upgrade safely while
    # SEND_ENABLED remains false; the live sessions continue to use the
    # DisabledEmailSink until an operator separately enables delivery.
    return frozenset(REQUIRED_SCOPES)


def _hosted_token_provider(settings: Settings, account: GmailAccount) -> Callable[[], Any]:
    from translog_quote.adapters.email.hosted_token import hosted_token_provider
    from translog_quote.errors import PermanentFailure

    store = build_hosted_credential_store(settings)
    secret = settings.onboarding.google_client_secret
    client_id = settings.onboarding.google_client_id
    if store is None or secret is None or not client_id:
        raise PermanentFailure(
            f"Mailbox {account.account_id!r} is hosted, but hosted onboarding is not "
            "configured on this service."
        )
    return hosted_token_provider(
        store,
        account.account_id,
        client_id=client_id,
        client_secret=secret.get_secret_value(),
        expected_address=account.address,
    )


def resolve_hosted_accounts(
    settings: Settings, slots: Collection[str], *, taken: Collection[str] = ()
) -> tuple[GmailAccount, ...]:
    """The slots that have a stored credential, as accounts. Never raises for a
    slot it cannot use: a slot with nothing stored, or whose record cannot be
    opened, is simply left out (the desk shows it as needing a reconnect), so one
    bad record cannot stop the service starting. Slots in ``taken`` — the
    file-based accounts — always win."""
    from translog_quote.errors import PermanentFailure
    from translog_quote.observability import get_logger

    store = build_hosted_credential_store(settings)
    if store is None:
        return ()
    log = get_logger("bootstrap")
    accounts: list[GmailAccount] = []
    for slot in slots:
        if slot in taken:
            continue
        try:
            credential = store.load(slot)
        except PermanentFailure:
            log.warning("Hosted credential for mailbox %s cannot be opened; skipping it.", slot)
            continue
        if credential is None:
            continue
        accounts.append(
            hosted_account(settings, slot, credential.address, connected_at=credential.connected_at)
        )
    return tuple(accounts)


def hosted_account(
    settings: Settings, slot: str, address: str, *, connected_at: datetime
) -> GmailAccount:
    """A hosted slot as an account. The token paths are inert placeholders that
    are unique per slot; nothing reads them. Mail is read from the moment of
    connection, so an employee's existing inbox is never pulled in."""
    from translog_quote.config.settings import GmailAccount

    gmail = settings.gmail
    return GmailAccount(
        account_id=slot,
        address=address,
        read_token_path=Path(f"hosted-credential/{slot}.read"),
        send_token_path=Path(f"hosted-credential/{slot}.send"),
        approver_address=gmail.approver_address,
        query=gmail.query,
        enabled=True,
        operations_since=connected_at,
        credential_source="hosted",
    )


def build_console_approval(
    *,
    approver: str | None = None,
    read_line: Callable[[str], str] | None = None,
    out: object | None = None,
) -> ApprovalPort:
    """The human approval gate, as a terminal prompt.

    Returns the port, not the class, so no caller can come to depend on the
    decision being taken at a console rather than anywhere else. Whatever is
    behind it, the contract is the same halt: it blocks, and it never returns a
    default (BR-11).
    """
    from translog_quote.adapters.approval import ConsoleApprovalGate

    kwargs: dict[str, object] = {"clock": build_fixed_clock(), "approver": approver}
    if read_line is not None:
        kwargs["read_line"] = read_line
    if out is not None:
        kwargs["out"] = out
    return ConsoleApprovalGate(**kwargs)  # type: ignore[arg-type]


def build_recorded_approval() -> DeferredApprovalPort:
    """A gate whose decision is placed from outside, then consumed by the halt.

    What a user interface needs: the person clicks on one request, and the
    pipeline runs on that same request, so the decision has to be recorded
    before `QuotationStage` consults it. Returns the port, so no caller comes
    to depend on the decision having arrived over HTTP rather than from
    anywhere else.

    It is not a weaker gate. Consulted with nothing recorded it raises, and a
    recorded decision is single-use — so a second run without a fresh decision
    fails rather than silently reapplying the last person's answer.
    """
    from translog_quote.adapters.approval import RecordedDecisionGate

    return RecordedDecisionGate()


def build_quotation_stage(
    settings: Settings,
    *,
    sink: EmailSink,
    approval: ApprovalPort,
    store: StorePort | None = None,
    delivery_store: DraftStorePort,
    audit: AuditSink | None = None,
    clock: ClockPort | None = None,
) -> QuotationStage:
    """The approval gate and the only path to a client quotation.

    `sink` and `approval` are required arguments with no defaults. There is no
    convenience wiring that quietly supplies an auto-approving gate, because a
    default here is exactly the thing the gate exists to prevent.

    Refuses to build without an internal approver address: a review packet that
    goes nowhere is indistinguishable, from the outside, from a system that
    approved on its own.
    """
    from translog_quote.errors import PermanentFailure
    from translog_quote.pipeline import QuotationStage

    approver_address = settings.gmail.approver_address
    if not approver_address:
        raise PermanentFailure(
            "No internal approver address configured. Set TRANSLOG_GMAIL__APPROVER_ADDRESS "
            "in .env (see .env.example). The quotation review must reach a person."
        )

    # The config model mirrors the domain's QuotationBranding field for field;
    # map it here, where importing both layers is allowed, so the domain stays
    # free of configuration (the layering rule config may not import domain).
    from translog_quote.domain.quotation import QuotationBranding

    branding = QuotationBranding.model_validate(settings.quotation_branding.model_dump())

    return QuotationStage(
        sink=sink,
        approval=approval,
        clock=clock or build_fixed_clock(),
        approver_address=approver_address,
        store=store,
        delivery_store=delivery_store,
        audit=audit,
        branding=branding,
    )


def build_system_clock() -> ClockPort:
    """The wall clock. What the live demonstration runs on.

    The fixed clock exists so an audit trail is diffable across runs, which is
    right for a scripted demo and wrong for a real one: a live run's evidence
    trail is a record of when things actually happened, and freezing it would
    stamp every event with the same invented moment. Nothing about the pipeline
    changes — only which `ClockPort` the composition root hands it.
    """
    from translog_quote.adapters.clock import SystemClock

    return SystemClock()


def build_fixed_clock(moment: object | None = None) -> ClockPort:
    """A clock that does not move, so an audit trail is diffable across runs."""
    from translog_quote.adapters.clock import FixedClock

    return FixedClock(moment)  # type: ignore[arg-type]


def build_clarification_workflow(
    settings: Settings,
    *,
    sink: EmailSink | None = None,
    store: StorePort | None = None,
    extractor: ExtractionPort | None = None,
    audit: AuditSink | None = None,
    clock: ClockPort | None = None,
    place_check: Callable[[ShipmentRecord], Sequence[UnresolvedPlace]] | None = None,
) -> ClarificationWorkflow:
    """The clarification loop, wired to live extraction unless told otherwise.

    Every collaborator is injectable so a test can drive the real workflow with
    a stub extractor and no network. `audit` is optional: pass one to collect
    the evidence trail, which is how a caller shows that a draft was recorded
    as drafted-and-not-sent.
    """
    from translog_quote.pipeline import ClarificationWorkflow

    return ClarificationWorkflow(
        extractor=extractor or build_extractor(settings),
        sink=sink or build_outbox_sink(),
        store=store or build_memory_store(),
        # Fixed unless a caller says otherwise, so a scripted demo stays
        # diffable. A live run passes the wall clock, because its audit trail
        # is a record of when things actually happened.
        clock=clock or build_fixed_clock(),
        audit=audit,
        place_check=place_check,
    )


def build_rate_provider(settings: Settings) -> RateSearchPort:
    """The configured rate provider.

    `mock` yields fixture rates and labels them as such; `demo` yields simulated
    rates priced from the shipment. The production provider is the WebCargo
    browser adapter, wired in by the browser worker when its mode is selected.
    This is the only place a concrete provider class is named.
    """
    from translog_quote.config import WebCargoMode

    if settings.webcargo.mode is WebCargoMode.BROWSER:
        from translog_quote.errors import PermanentFailure

        raise PermanentFailure(
            "The WebCargo browser provider runs only inside the browser worker, "
            "which owns the persistent authenticated session. This process must "
            "enqueue a job through the asynchronous rate-search API instead of "
            "searching directly."
        )

    if settings.webcargo.mode is WebCargoMode.DEMO:
        return build_demo_rate_provider()

    from translog_quote.adapters.webcargo import MockWebCargoAdapter

    return MockWebCargoAdapter()


def build_location_resolver(settings: Settings) -> LocationResolverPort:
    """How a place the client named becomes something a provider understands.

    The only place a resolver is named, and the only place the choice is made.
    The simulated modes get the resolver that carries the client's wording
    forward with no identifier attached. In production the WebCargo browser
    adapter resolves places through WebCargo's own location lookup and records
    itself as the resolver — never a table, never a code inferred from a name.
    """
    from translog_quote.config import WebCargoMode

    if settings.webcargo.mode is WebCargoMode.BROWSER:
        # The real WebCargo autocomplete recognises codes and "City (CODE)" but
        # not free client wording like "Delhi, India"; resolve deterministically
        # to a code first, and refuse (clarify) rather than guess an unknown one.
        from translog_quote.adapters.routing import CanonicalLocationResolver

        return CanonicalLocationResolver()

    from translog_quote.adapters.routing import StatedLocationResolver

    return StatedLocationResolver()


def build_airport_code_lookup() -> Callable[[str], str | None]:
    """Place wording -> airport code, or None, for the dashboard's Import/Export
    split. Always the reviewed table, whatever the rate-search mode: the split
    must read the same on a laptop as in production, and it only ever reads."""
    from translog_quote.adapters.routing import CanonicalLocationResolver
    from translog_quote.errors import UnresolvedLocation

    resolver = CanonicalLocationResolver()

    def code_of(place: str) -> str | None:
        try:
            return resolver.resolve(place).code
        except UnresolvedLocation:
            return None

    return code_of


def build_demo_rate_provider() -> RateSearchPort:
    """Simulated WebCargo-shaped rates, priced from the shipment being quoted.

    For the client-facing demo. Every result it returns is flagged
    `is_simulated`, so nothing downstream can present these as live rates.
    Requested explicitly by the demo entry points rather than reached by
    default, which keeps the tests on the fixture adapter.
    """
    from translog_quote.adapters.webcargo import DemoRateProvider

    return DemoRateProvider()


def build_browser_rate_provider(settings: Settings) -> RateSearchPort:
    """The real WebCargo provider — constructed ONLY by the browser worker.

    One persistent, already-authenticated Chromium session serves every job;
    each job gets a fresh page. Refuses to build without a configured
    WebCargo URL: no endpoint is written in this repository, ever — the
    deployment states where the app lives (TRANSLOG_WEBCARGO__BASE_URL).
    """
    from translog_quote.adapters.webcargo.browser import (
        ManagedBrowser,
        PlaywrightWebCargoDriver,
        WebCargoBrowserAdapter,
        launch_persistent_chromium,
    )
    from translog_quote.errors import PermanentFailure

    base_url = settings.webcargo.base_url
    if not base_url:
        raise PermanentFailure(
            "No WebCargo URL configured. Set TRANSLOG_WEBCARGO__BASE_URL to "
            "the app URL the operator signs in to; nothing here invents one."
        )

    return WebCargoBrowserAdapter(
        manager=ManagedBrowser(
            lambda: launch_persistent_chromium(settings),
            idle_timeout_seconds=None,
        ),
        base_url=base_url,
        wrap_page=PlaywrightWebCargoDriver,
        search_timeout_seconds=settings.webcargo.search_timeout_seconds,
        navigation_timeout_seconds=settings.webcargo.navigation_timeout_seconds,
        resolver=build_location_resolver(settings),
    )


def ensure_worker_session_authenticated(
    provider: RateSearchPort, *, interactive: bool, prompt: Callable[[str], str] = input
) -> None:
    """Gate the browser worker on an authenticated live session, in-process.

    For the WebCargo browser provider this brings its one long-lived context
    to the authenticated search surface before any job runs — the SAME
    context then serves every job, so the in-memory session cookie stays put
    and nothing is exported. A no-op for providers that need no browser
    session (mock, demo). It never launches a second browser and never logs
    in without an operator: `interactive=False` refuses an unauthenticated
    session rather than automating a sign-in.
    """
    from translog_quote.adapters.webcargo.browser import WebCargoBrowserAdapter

    if isinstance(provider, WebCargoBrowserAdapter):
        provider.ensure_authenticated(interactive=interactive, prompt=prompt)

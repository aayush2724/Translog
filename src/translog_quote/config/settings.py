"""Typed settings.

Every field has a safe default, so `load_settings()` succeeds with no `.env` file
and no environment variables set. Nothing here reaches the network; the external
clients these values configure do not exist yet.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

if TYPE_CHECKING:
    from collections.abc import Callable

DEFAULT_ENV_FILE = ".env"
"""The base configuration layer. Always read when it exists."""

ENV_FILE_VAR = "TRANSLOG_ENV_FILE"
"""Names a second env file, layered *on top of* `.env`.

The reason it layers rather than replaces: an account switch changes which
mailbox is read and which OAuth token files are used, and nothing else. The
OpenRouter key, the WebCargo mode and the demo paths are the same either way,
so an account file that had to restate them would mean the same secret written
in two places — the failure mode this indirection exists to avoid.
"""


class Environment(StrEnum):
    DEMO = "demo"
    DEVELOPMENT = "development"
    PRODUCTION = "production"


class LogLevel(StrEnum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"


class WebCargoMode(StrEnum):
    """Which adapter satisfies RateSearchPort.

    Read exactly once, in `bootstrap`. No module below the composition root may
    branch on this value — that is what keeps "swap the adapter" from degrading
    into a flag check in the middle of the pipeline.
    """

    MOCK = "mock"
    """Fixture rates, identical for every query. What the tests run on."""

    DEMO = "demo"
    """Simulated WebCargo-shaped rates, priced from the shipment being quoted.
    What the client-facing demo runs on. Still invented, still disclosed."""

    BROWSER = "browser"
    """The real provider: a persistent, authenticated WebCargo browser session
    driven by the single browser worker. Only the worker process may construct
    it — any other process asked for this mode refuses and points at the
    asynchronous rate-search API instead."""


class OpenRouterSettings(BaseModel):
    """Extraction adapter configuration."""

    api_key: SecretStr | None = None
    """No default, ever. Absent means the live adapter refuses to build."""

    base_url: str = "https://openrouter.ai/api/v1"
    model: str = "qwen/qwen3.7-flash"
    """AMB-2, resolved in Phase 5.

    Qwen 3.7 Flash. The slug was confirmed against OpenRouter's live model list
    before being written here rather than inferred from the product name — the
    catalogue also carries `qwen3.7-plus`, `qwen3.7-max` and `qwen3.6-flash`,
    any of which a guess could plausibly have landed on.

    The model advertises `response_format` but not `structured_outputs`, so the
    adapter asks for JSON mode and enforces the schema itself.
    """

    timeout_seconds: int = Field(default=60, gt=0)
    max_retries: int = Field(default=2, ge=0)
    retry_backoff_seconds: float = Field(default=2.0, ge=0)
    """Base delay before the first retry, doubling thereafter with jitter.

    Only used when the provider does not send a `Retry-After` of its own. The
    upstream this project talks to answers a 429 with "retry shortly" and no
    header, so some backoff of our own is the difference between waiting and
    hammering.
    """


class WebCargoSettings(BaseModel):
    """Rate provider configuration.

    `mode` selects the adapter. The credential fields exist for the browser
    worker's one-time interactive login; no credential is ever written in this
    codebase, and the simulated modes need none.
    """

    mode: WebCargoMode = WebCargoMode.MOCK
    base_url: str | None = None
    username: SecretStr | None = None
    password: SecretStr | None = None

    # --- browser worker (mode=browser) --------------------------------------

    user_data_dir: Path = Path(".browser/webcargo-profile")
    """Where the persistent Chromium profile lives — cookies, local storage,
    and therefore the authenticated WebCargo session that must survive across
    jobs and across worker restarts.

    **Deployment note:** this only persists if the directory itself does. An
    ephemeral filesystem (a rebuilt container, a redeployed instance without a
    disk) wipes the profile and the operator must re-authenticate. Point this
    at mounted persistent storage in any real deployment, exactly as
    `render.yaml` already does for the demo's state directory."""

    headless: bool = False
    """Run a real, headed Chromium — never headless.

    WebCargo refuses to honour an authenticated session from a headless
    browser: any client advertising the ``HeadlessChrome`` user-agent is
    redirected to login, and every supported headless mode (Chromium old and
    new headless, and the real-Chrome channel) emits that token. This was
    established by read-only investigation; the only fixes that would make
    headless authenticate are user-agent/fingerprint spoofing, which this
    project does not do.

    So the worker runs a genuine headed browser. On a server with no physical
    display that means a **virtual display (Xvfb)** — launch the worker under
    ``xvfb-run`` (see ``docs/webcargo-operator-auth.md``). This is not
    disguising the browser: it is a real Chromium rendering to a virtual
    screen. The operator re-authentication command is headed for the same
    reason. Nothing here spoofs identity, and no headless mode is offered,
    because none authenticates against this provider."""

    navigation_timeout_seconds: int = Field(default=30, gt=0)
    """Ceiling for one page navigation inside the WebCargo UI."""

    startup_unreachable_max_wait_seconds: float = Field(default=120.0, gt=0)
    """How long the worker keeps retrying (with backoff) when WebCargo is
    UNREACHABLE at startup — DNS/connection/timeout/navigation failure, e.g.
    booting before the network is up — before giving up and exiting
    ``EXIT_UNREACHABLE`` (75) so systemd restarts it later. This is NOT the
    needs-login path and never writes ``needs_login``. Env:
    ``TRANSLOG_WEBCARGO__STARTUP_UNREACHABLE_MAX_WAIT_SECONDS``."""

    search_timeout_seconds: int = Field(default=180, gt=0)
    """Ceiling for one complete rate search — form fill, results, detail
    reads, pagination. A job that cannot finish inside this is failed with the
    reason rather than left holding the worker."""

    search_horizon_days: int = Field(default=13, ge=0)
    """How far ahead WebCargo is trusted to list rates. A search that returns
    no rows at all for a shipment date further ahead than this is handed to a
    person instead of emailing the client "unable to quote".

    Observed 2026-10-23: dates up to 13 days ahead (5 Nov) returned rates on
    several lanes, and every date 14+ days ahead (6 Nov, 10 Nov) returned none
    on three lanes, including BOM-DXB, which had 74 rates for 2 Nov. An empty
    result that far out is most likely "not listed yet", not an empty market.
    ``0`` turns the check off. Env: ``TRANSLOG_WEBCARGO__SEARCH_HORIZON_DAYS``."""

    keepalive_interval_seconds: int = Field(default=1800, ge=0)
    """How long the browser worker may sit idle before it loads the WebCargo
    search page once on its live session (``WebCargoBrowserAdapter.keep_alive``).

    WebCargo ended the worker's login after ~34 h with no searches
    (2026-10-19), and the first client enquiry afterwards was the one that
    found out. The keep-alive keeps the session in use while the desk is
    quiet, and if the session has expired anyway it finds that out itself —
    the worker parks with needs_login and the dashboard alerts — instead of a
    client's search doing so. ``0`` turns it off. Env:
    ``TRANSLOG_WEBCARGO__KEEPALIVE_INTERVAL_SECONDS``."""


class QueueSettings(BaseModel):
    """The Redis/RQ job queue joining the API service to the browser worker.

    One queue, one worker, one job at a time. The single-worker rule is an
    architectural correctness decision: the browser session is shared state,
    WebCargo interaction is stateful, and serial execution keeps runs
    deterministic, keeps provider load controlled, and keeps failures easy to
    reason about.
    """

    redis_url: str = "redis://localhost:6379/0"

    rate_search_queue: str = "rate-search"
    """The queue name both sides agree on. API-side pagination of jobs and
    WebCargo's own result-table pagination are unrelated concepts."""

    job_timeout_seconds: int = Field(default=600, gt=0)
    """RQ kills a job that exceeds this — a hung browser search must not hold
    the single worker forever."""

    result_ttl_seconds: int = Field(default=24 * 3600, gt=0)
    """How long a finished job's result stays fetchable. Also the idempotency
    window: an identical request inside it returns the same job."""

    failure_ttl_seconds: int = Field(default=7 * 24 * 3600, gt=0)
    """Failed jobs are kept longer than results: a failure is evidence."""

    worker_lock_key: str = "translog:rate-search:browser-worker"
    """The startup lock guaranteeing one browser worker per queue. A second
    worker started by accident refuses loudly instead of silently running
    concurrent WebCargo automation."""

    worker_lock_ttl_seconds: int = Field(default=120, gt=0)
    """Lock lease; the running worker refreshes it, and a crashed worker's
    lock expires on its own so a restart is never wedged."""


class GmailSettings(BaseModel):
    """Gmail test-mailbox configuration (Phase 10.3 — receive-only).

    Everything here is **temporary test plumbing** for one personal test
    mailbox, not the production mailbox integration. No address is written in
    source; no password is ever asked for anywhere — authentication is OAuth
    2.0, and the OAuth files live at git-ignored paths outside version control.
    """

    test_address: str | None = None
    """The test mailbox to read. TRANSLOG_GMAIL__TEST_ADDRESS. No default,
    ever: absent means the Gmail source refuses to build, and the adapter
    additionally refuses to run against any mailbox other than this one."""

    employee_review_addresses: dict[str, str] = Field(default_factory=dict)
    """Exact verified desk addresses mapped to their expected DKIM signing domain."""

    company_domains: list[str] = Field(default_factory=list)
    """Exact sender domains to skip entirely as internal mail (case-insensitive).
    TRANSLOG_GMAIL__COMPANY_DOMAINS is a JSON list, e.g. ["company.example"].
    Empty disables domain filtering. Never inferred from a mailbox address;
    subdomains must be configured separately."""

    client_secret_path: Path = Path(".secrets/gmail_client_secret.json")
    """The OAuth client file downloaded from Google Cloud console (Desktop
    app). Read only by the one-time `gmail-auth` consent command."""

    token_path: Path = Path(".secrets/gmail_token.json")
    """Where the consent command stores the authorized-user token (refresh
    token + client id/secret). Created chmod 0600; `.secrets/` is git-ignored."""

    query: str = "in:inbox"
    """Gmail search scope for the test fetch. Deliberately narrow: the inbox
    only — never sent mail, never the whole mailbox."""

    max_results: int = Field(default=1, ge=1, le=10)
    """How many messages one fetch may retrieve. The Phase 10.3 test needs
    exactly one."""

    fetch_cap: int = Field(default=25, ge=1, le=500)
    """The per-poll ceiling on *client* messages fully fetched in operations
    mode's date-bounded fetch.

    Operations mode reads ``in:inbox after:<watermark - overlap>`` and pages the
    id list to the end (cheap, ids only), oldest-first. This bounds how many of
    those it then fully retrieves in one poll: a mailbox that accumulated more
    than this during a long downtime is drained across successive polls rather
    than in one burst, and internal/approver mail never spends the budget. The
    watermark only advances to the newest message actually handled, so the
    remainder is picked up next poll."""

    fetch_get_budget: int = Field(default=50, ge=1, le=2000)
    """Hard per-poll ceiling on actual ``messages.get`` attempts for the
    operations date-bounded fetch (across all mail, including internal and
    already-handled messages that are skipped after download).

    Gmail charges quota units per ``messages.get`` regardless of whether the
    downloaded message is kept or discarded. Without a ceiling, a mailbox whose
    overlap window widens after a quota-induced freeze fires hundreds of gets
    per poll, re-tripping the quota limit and preventing the watermark from
    advancing — a self-sustaining freeze spiral. This ceiling breaks the loop.

    Budget exhaustion is a normal, bounded outcome: the watermark advances only
    to the newest examined timestamp, so unexamined messages are picked up on
    the next poll with no loss. Skip-before-get paths (memoised already-seen
    and in-session quarantine) do not consume the budget.

    Default 50: verified against Gmail's published quota table. The production
    403 is "Units per minute per user"; messages.get with format=full costs 60
    quota units; messages.list costs 5 units per page (100 results/page);
    messages.send costs 100 units. Per-user per-minute limit: 6,000 units.
    Per-poll cost: (list_pages × 5) + (gets × 60). For a 289-message window
    after Fix B (3 list pages + 50 gets): 15 + 3,000 = 3,015 units/poll. At
    90 s poll intervals that averages ~2,010 units/min — 33 % of the 6,000
    units/min limit, leaving ~4,000 units/min headroom for sends, retries, and
    other API calls. A 6-day backlog of ~500 messages drains in roughly 10
    polls (≈ 15 min)."""

    timeout_seconds: int = Field(default=30, gt=0)
    max_retries: int = Field(default=2, ge=0)
    retry_backoff_seconds: float = Field(default=2.0, ge=0)

    # --- outbound (Phase 11 — sending) -------------------------------------
    #
    # Deliberately a second set of fields behind a second token file. The
    # inbound credential holds `gmail.readonly` and *cannot* send whatever the
    # code does; the outbound credential holds `gmail.send` and cannot read.
    # Keeping them apart is what makes "inbound processing is separate from the
    # outbound sink" a property of the credentials rather than of the code.

    send_enabled: bool = False
    """Master switch for outbound Gmail. Off unless explicitly turned on.

    Off is the safe default: with it off `build_gmail_email_sink` refuses, and
    the live dashboard rejects delivery before approval or dispatch. Nobody
    mails a real client because a token file happened to be present.
    """

    send_token_path: Path = Path(".secrets/gmail_send_token.json")
    """Where the `gmail-auth-send` consent command stores the send-scoped
    authorized-user token. A *different* file from `token_path`, so the
    read-only credential and the send credential are never the same object."""

    sender_address: str | None = None
    """The mailbox outbound messages are sent from — Translog's own account.

    Written into the `From` header, which Gmail itself validates against the
    authenticated user: a mismatch is rejected by the provider rather than
    silently sent from somewhere else. Falls back to `test_address` in the
    composition root when unset, because in this demo Translog reads and sends
    from one mailbox."""

    approver_address: str | None = None
    """The internal mailbox the quotation review packet is sent to.

    Never a client address. It receives the full review — excluded carriers,
    runner-up rates, exclusion reasons — which is internal commercial detail
    and must not reach a client."""

    accounts_dir: Path | None = None
    """Directory of per-account config files for a multi-account deployment.

    Each ``*.json`` file in it describes one :class:`GmailAccount` (its mailbox
    and its own OAuth token paths). When set, :func:`resolve_gmail_accounts`
    loads every file; when unset (the default), that function synthesises exactly
    one ``default`` account from the single-account fields above, so an existing
    single-account deployment is unchanged. ``TRANSLOG_GMAIL__ACCOUNTS_DIR``.

    Introduced for the multi-account model (Phase 1); nothing in the runtime
    polling, sending or persistence path consumes it yet."""


class OnboardingSettings(BaseModel):
    """Hosted Gmail onboarding: the public address the employee returns to and
    the Google *Web* OAuth client that asks them for consent.

    Everything is optional and off by default. With any of the three missing the
    onboarding routes answer 503 and the file-based accounts work exactly as
    before. ``TRANSLOG_ONBOARDING__*``.

    The token-encryption key is deliberately NOT here: like the desk and admin
    tokens it is read straight from ``TRANSLOG_TOKEN_ENCRYPTION_KEY`` so it never
    travels inside a settings object that gets logged or dumped.
    """

    active_slots: tuple[str, ...] | None = None
    """Explicit hosted intake roster. Other historical slots stay disconnected."""

    reconnect_only: bool = False
    """Accept grants into quarantine on a disconnected, non-polling dashboard."""

    public_base_url: str | None = None
    """The HTTPS origin this deployment is reached at, e.g.
    ``https://translog.example.com`` — no path, no trailing slash. The OAuth
    redirect URI is built from it, never from a request header, so a forged
    ``Host`` cannot steer Google's redirect. Plain ``http`` is accepted only for
    ``localhost`` / ``127.0.0.1``."""

    google_client_id: str | None = None
    """Client id of the Google Cloud *Web application* OAuth client. Not the
    Desktop client the CLI consent uses: that type cannot register an HTTPS
    redirect URI."""

    google_client_secret: SecretStr | None = None
    """No default, ever. Read at refresh time, never copied into a stored
    credential record, so rotating it does not invalidate connected mailboxes."""

    invite_ttl_hours: int = Field(default=72, ge=1, le=24 * 14)
    """How long a connect link stays usable. Single use regardless."""

    credentials_dir: Path | None = None
    """Where encrypted mailbox credentials live. Unset means a ``credentials``
    directory under the state directory, which is the persistent volume on
    Railway."""

    @field_validator("public_base_url")
    @classmethod
    def _origin_only(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        local = parsed.hostname in {"localhost", "127.0.0.1"}
        if parsed.scheme != "https" and not (parsed.scheme == "http" and local):
            raise ValueError("public_base_url must be an https:// origin")
        if not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("public_base_url must be a plain host, with no credentials")
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise ValueError("public_base_url must be an origin only: no path, query or fragment")
        return f"{parsed.scheme}://{parsed.netloc}"

    @property
    def redirect_uri(self) -> str | None:
        """The exact URI to register in Google Cloud, or ``None`` if unset."""
        if self.public_base_url is None:
            return None
        return f"{self.public_base_url}/onboard/callback"

    @property
    def configured(self) -> bool:
        return bool(self.public_base_url and self.google_client_id and self.google_client_secret)


#: A filesystem- and identifier-safe account slug: letters/digits, then
#: letters/digits/``.-_``. Keeps ``account_id`` safe to use later as a state
#: subdirectory name and a request-id prefix.
_ACCOUNT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def is_valid_account_id(value: str) -> bool:
    """Whether ``value`` is a safe account slug: letters, digits and ``.-_``
    only, not starting with ``.-_``.

    A single rule shared by :class:`GmailAccount` validation and by any code that
    turns an ``account_id`` into a filesystem path, so an id can never escape its
    directory (no ``/``, ``\\`` or ``..``)."""
    return bool(_ACCOUNT_ID_PATTERN.match(value))


class GmailAccount(BaseModel):
    """One Gmail mailbox Translog reads and replies from — the account-scoped
    unit of a multi-account deployment.

    Phase 1 introduces this shape only; no polling, sending or persistence code
    consumes it yet. A single-account deployment is exactly one account with
    ``account_id == "default"`` synthesised from :class:`GmailSettings`, so the
    current behaviour is preserved unchanged.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    account_id: str
    """Stable slug identifying this mailbox. Used later to scope state, message
    de-duplication and outbound routing, so it must be filesystem- and id-safe
    (letters, digits and ``.-_`` only, not starting with ``.-_``)."""

    address: str
    """The Gmail mailbox this account reads. Also the ``From`` unless
    ``sender_address`` overrides it — Gmail validates ``From`` against the
    authenticated account."""

    read_token_path: Path
    """This account's own ``gmail.readonly`` OAuth token. Never shared."""

    send_token_path: Path
    """This account's own ``gmail.send`` OAuth token. Never shared."""

    approver_address: str | None = None
    """Internal review recipient for this account, or ``None`` to fall back to a
    global default when the outbound path is wired (a later phase). Never a
    client address."""

    query: str = "in:inbox"
    """Gmail search scope for this account's inbound fetch."""

    enabled: bool = True
    """A disabled account is configured but neither polled nor sent from."""

    operations_since: datetime | None = None
    """This account's first mail cutoff for operations mode, used only until its
    own first watermark is written."""

    sender_address: str | None = None
    """Overrides ``address`` as the ``From`` when set; otherwise ``address`` is
    used (see :attr:`effective_sender`)."""

    credential_source: Literal["file", "hosted"] = "file"
    """Where the OAuth credential comes from. ``file`` (every existing account)
    reads the two token paths above. ``hosted`` ignores them — they are inert
    placeholders — and asks the encrypted credential store at each refresh."""

    @field_validator("account_id")
    @classmethod
    def _valid_slug(cls, value: str) -> str:
        if not is_valid_account_id(value):
            raise ValueError(
                f"account_id {value!r} is not a valid slug: use letters, digits "
                "and .-_ only, not starting with .-_"
            )
        return value

    @property
    def state_id(self) -> str:
        """The namespace for this mailbox's saved requests, audit log and
        demonstration state. A file account keeps its slot id. A hosted slot can
        be handed to another person, so its namespace also carries a hash of the
        address: the next person never inherits the previous one's threads."""
        if self.credential_source != "hosted":
            return self.account_id
        digest = hashlib.sha256(self.address.strip().lower().encode()).hexdigest()[:12]
        return f"{self.account_id}-{digest}"

    @field_validator("operations_since")
    @classmethod
    def _assume_utc_account(cls, value: datetime | None) -> datetime | None:
        """A cutoff written without a timezone is read as UTC (mirrors
        :class:`DemoSettings.operations_since`)."""
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value

    @property
    def effective_sender(self) -> str:
        """The ``From`` address: ``sender_address`` if given, else ``address``."""
        return self.sender_address or self.address


class DemoSettings(BaseModel):
    history_only: bool = False
    """Serve the durable historical viewer without constructing live workflows.

    Independent of maintenance: a permanent read-only deployment option. Uses
    the same fail-closed HTTP mutation gate and needs no Gmail/model credentials.
    Normal live deployments leave this false and overlay disconnected history.
    """

    history_manifest: Path | None = None
    """Explicit mailbox identity → durable namespace manifest for read-only views.

    Contains identity metadata only, never Gmail grants. Required for credential-
    free historical startup. Active live sessions retain their normal workflow;
    disconnected mapped mailboxes are served from durable Redis independently.
    """

    history_manifest_json: str | None = None
    """Alternative inline manifest for platforms with service variables only.

    Supply either this or history_manifest, never both. Contains mailbox
    identity metadata only; no Gmail credential or encryption key is required.
    """

    maintenance_read_only: bool = False
    """Serve health and dashboard reads while rejecting all workflow writes.

    Also prevents mailbox polling from starting. The pricing worker observes
    the same setting and exits before opening Redis or the browser. This is an
    application-level maintenance control; direct Redis writers must be stopped
    separately during a cutover.
    """

    unsent_reply_recovery: str = Field(
        default="", pattern=r"^(?:[a-z0-9][a-z0-9_.-]*:[0-9a-f]{64}|all)?$"
    )
    """Enable verified replies to unsent drafts in Redis operations mode.

    Empty leaves the historic defer behavior in place. A slot and SHA-256 of
    one RFC Message-ID allow an attended recovery without draining the backlog.
    Set to `all` only after reviewing the waiting replies.
    """

    unsent_reply_trial_gmail_id: str = Field(default="", pattern=r"^[0-9a-f]{0,64}$")
    """Optional Gmail identifier for the single-reply trial, never used in all mode."""

    fixtures_dir: Path = Path("fixtures/scenarios")
    """Full end-to-end demo bundles (Phase 8): emails, cached model responses
    and rate sets, grouped per S1-S4 business scenario."""

    email_fixtures_dir: Path = Path("fixtures/emails")
    """Raw client email fixtures (Phase 3), grouped per named input scenario.
    Narrower than `fixtures_dir`: just the email/thread layer, independent of
    which S1-S4 business scenario eventually consumes it."""

    outbox_dir: Path = Path("outbox")

    state_dir: Path = Path("runs/state")
    """Where the durable demo store keeps what has already happened.

    Git-ignored (`runs/`). The real-Gmail demo spans several CLI invocations —
    a clarification goes out today, the client replies tomorrow — so what was
    already sent has to outlive the process that sent it. Deleting this
    directory starts a fresh demonstration and forgets what was sent, which is
    exactly what you want between rehearsals and never what you want mid-run.
    """

    deterministic: bool = True
    """Fixed clock, cached model responses, fixture-assigned request ids.

    Demos that drift are not demonstrations.
    """

    poll_interval_seconds: float = Field(default=10.0, gt=0)
    """How often the live server reads the mailbox on its own.

    The live demonstration has no "check mail" control: the server polls in the
    background and the browser watches the state that produces. This is the gap
    between one poll finishing and the next one starting.

    A poll costs one Gmail list plus one get per listed message, and — because
    a message already routed is skipped *before* extraction — no model call at
    all unless something new arrived. Ten seconds is therefore cheap, and about
    as long as a room will watch a dashboard before believing it is broken.
    """

    durable_backend: Literal["filesystem", "redis"] = "filesystem"
    """Where operations-mode durable state lives.

    ``filesystem`` (the default — local, demo and the test suite): the JSON-file
    request store, the watermark file and the audit file under ``state_dir``,
    behaviour unchanged.

    ``redis`` (the Render deployment): requests, threads/dedup, the operations
    watermark and the audit trail are persisted in the Upstash Redis already used
    for the rate-search queue, so operations state survives a restart even with no
    persistent disk. Reuses ``queue.redis_url`` — set that when selecting
    ``redis``. Chosen explicitly rather than inferred from the Redis URL, so a
    local run that happens to have a Redis URL does not silently change stores."""

    startup_mode: Literal["demonstration", "operations"] = "demonstration"
    """What a process restart means.

    ``demonstration`` (the default, for local rehearsals): every boot starts a
    fresh demonstration — cutoff ``now``, empty view — exactly as before.

    ``operations`` (the Render deployment): a restart does **not** start a new
    demonstration. Non-terminal requests are restored from the durable store and
    the mail cutoff is the last successful poll, so a deploy neither empties the
    dashboard nor drops mail that arrived during it. Starting a fresh
    demonstration stays an explicit operator action, never a side effect of a
    restart."""

    operations_since: datetime | None = None
    """The first mail cutoff for operations mode, used only until the first
    successful poll persists a real watermark.

    Required in operations mode when no watermark exists yet (a fresh disk, or
    the first deploy after this change): the server refuses to start without it
    rather than silently defaulting to ``now`` and skipping every message that
    arrived earlier. Set it (ISO 8601, e.g. ``2026-09-16T00:00:00+00:00``) to
    the instant from which mail should be considered. Ignored once a watermark
    has been written."""

    fetch_overlap_minutes: float = Field(default=30.0, ge=0)
    """How far *before* the watermark the operations-mode fetch reaches.

    The date-bounded query is ``after:<watermark - overlap>``. The overlap is
    safe — re-listed messages already handled are dropped by the durable
    ``already_processed`` check — and guards the boundary against clock skew and
    a message that landed in the same second the watermark was taken."""

    stale_operator_hours: float = Field(default=24.0, gt=0)
    """Healthcheck threshold (operations mode): a non-terminal request in an
    operator-owned state — a goods-type/clarification hold, an approval, or a
    VALIDATED awaiting its search — older than this is flagged as stuck."""

    stale_clarification_hours: float = Field(default=72.0, gt=0)
    """Healthcheck threshold (operations mode) for CLARIFICATION_SENT, which
    legitimately waits on a *client* reply and so is given longer than an
    operator-owned state before it is flagged."""

    @field_validator("operations_since")
    @classmethod
    def _assume_utc(cls, value: datetime | None) -> datetime | None:
        """A cutoff written without a timezone is read as UTC, so it can be
        compared against the timezone-aware receipt times Gmail returns."""
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value


class GoodsTypeSettings(BaseModel):
    """How a validated shipment's cargo becomes a WebCargo Goods Type.

    WebCargo's Goods Type is a controlled dropdown; the client's free-text
    commodity is never typed into it. Instead the web process decides an exact
    WebCargo label before enqueue — the reviewed "General Cargo" label when the
    cargo is unambiguously general/non-hazardous, otherwise an operator picks
    one from the reviewed ``catalog``.

    Both are JSON arrays (``catalog`` of *exact WebCargo labels*), empty by
    default:

        TRANSLOG_GOODS_TYPE__CATALOG='["0000 - General Cargo", "1234 - Machinery"]'
        TRANSLOG_GOODS_TYPE__SPECIAL_HANDLING='["battery", "lithium", "perishable"]'

    ``special_handling`` is matched by normalised whole-word/phrase hits against
    the commodity (a false positive only routes to an operator — the safe
    direction). While it is EMPTY the domain's reviewed
    ``DEFAULT_SPECIAL_HANDLING`` list applies, so the General Cargo rule is
    always on: an unambiguous General Cargo enquiry never waits for an operator.
    """

    model_config = ConfigDict(frozen=True)

    general_cargo_label: str = "0000 - General Cargo"
    """The exact WebCargo Goods Type label selected for general cargo. A config
    value, not a hard-coded string, so the business can correct it against the
    live dropdown without a code change; the adapter fails loudly if WebCargo
    does not offer it. Confirm against the real Goods Type list before relying
    on it."""

    catalog: tuple[str, ...] = ()
    """The exact WebCargo labels an operator may pick on a goods-type hold. The
    configured ``general_cargo_label`` is always treated as a member. Empty (or
    only the general-cargo label) means the hold reports 'goods-type catalog not
    configured' rather than an empty picker."""

    special_handling: tuple[str, ...] = ()
    """Normalised words/phrases that force an operator decision (e.g. battery,
    perishable). Empty means the domain's ``DEFAULT_SPECIAL_HANDLING`` (battery,
    lithium, airbag, perfume, fresh, frozen, chilled, perishable, pharma,
    medicine, vaccine, live, animal, gold, jewel, valuable, dry ice, magnet,
    aerosol); a configured list replaces it."""


class OriginChargeSettings(BaseModel):
    """One fixed origin local charge. The configuration mirror of the domain's
    ``OriginCharge``; bootstrap maps the two so the domain stays config-free."""

    model_config = ConfigDict(frozen=True)

    label: str
    amount: Decimal
    currency: str = "INR"


class QuotationBrandingSettings(BaseModel):
    """How a client quotation is presented and the standing terms it carries —
    the configuration mirror of the domain's ``QuotationBranding``. ``enabled``
    off reverts to the plain-text-only quotation.

    Only the company name is assumed; everything else is empty by default and
    omitted from the email until it is configured with verified values, so the
    quotation never carries a term, validity or charge the business has not set.
    A ``validity_days`` of 0 omits the validity line (the rate states none)."""

    model_config = ConfigDict(frozen=True)

    enabled: bool = True
    company_name: str = "Translog Express Pvt. Ltd."
    company_location: str = ""
    sales_rep_name: str = ""
    sales_rep_email: str = ""
    client_label: str = ""
    validity_days: int = 0
    terms: tuple[str, ...] = ()
    origin_charges: tuple[OriginChargeSettings, ...] = ()


class ConversationSettings(BaseModel):
    """The conversation-intelligence engine (plan §13.5). No credentials.

    ``mode`` is ``off`` and can be nothing else in M2-B: routing uses the
    legacy intent reading and no model is called for conversations. Shadow
    (M5) and per-category activation (M6) widen this only with owner approval
    and the §18 evidence.
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["off"] = "off"
    max_model_calls_per_account_per_day: int = Field(default=100, ge=0)
    """Deliberately low. Not measured: M1-B (real-data replay) has not run, so
    there is no baseline yet to set it from (plan §14.4). Unused while off."""
    max_messages: int = Field(default=12, ge=1)
    max_chars: int = Field(default=12_000, ge=1_000)
    max_analyses_per_poll: int = Field(default=4, ge=0)
    """Conversations analysed per account per poll (§14.1). Unused while off."""
    sent_budget: int = Field(default=3, ge=0)
    """Sent-side messages fetched per analysis (§14.2). Unused while off."""
    analyzer_get_budget: int = Field(default=10, ge=0)
    """Gmail GETs the engine may spend per poll (§14.2), so it never starves
    intake. One analysis costs at most ``4 + sent_budget`` (a probe, then a
    full read); an analysis starts only if that worst case still fits, and
    actual spend is counted. Unused while off."""
    sent_check_interval_minutes: int = Field(default=10, ge=1)
    """Minimum gap between Sent-side checks of one open enquiry (§14.2)."""


class IntentShadowSettings(BaseModel):
    """M5-S2: the candidate intent engine watching beside regex. Everything is off.

    Regex stays authoritative: nothing here changes routing, request state, a
    quotation, an approval or a send. A mailbox is shadowed only when ``enabled``
    is true, its state id is in ``accounts``, and its daily inspection budget is above
    zero; any one missing means no model object, thread or Redis command exists.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    accounts: frozenset[str] = frozenset()
    """Mailbox state ids to shadow (``default`` for a single-account desk). Empty means none."""
    max_inspections_per_account_per_day: int = Field(default=0, ge=0, le=100_000)
    """Inspections charged per mailbox per day; atomic in Redis, so it holds across restarts
    and replicas. An inspection is charged before it is known whether a model call follows
    (carrier-status and automated mail make none), so this bounds model calls from above.
    Zero means no inspection and no model call."""
    persist_evidence: bool = False
    """Off: a stored record keeps labels and counts only, never customer text."""
    queue_size: int = Field(default=8, ge=1, le=64)
    queue_max_age_seconds: int = Field(default=300, ge=1, le=3600)
    connect_timeout_seconds: float = Field(default=3.0, gt=0, le=30)
    read_timeout_seconds: float = Field(default=5.0, gt=0, le=30)
    deadline_seconds: float = Field(default=20.0, gt=0, le=120)
    """Total time one model call may take, over connect, TLS, write, headers and body
    (the system resolver's DNS lookup excepted: it is bounded by the resolver's own timeouts)."""
    retention_days: int = Field(default=14, ge=1, le=90)
    breaker_seconds: int = Field(default=60, ge=1, le=3600)
    """After a Redis failure shadow stops for this long: no model call, no command.
    (An unavailable model provider pauses it for a fixed 30 s.)"""
    review_enabled: bool = False
    """M5-S3: serve the reviewer page and its routes. Off: they answer 404 and no Redis
    command or client is ever created for them. Independent of ``enabled``: older records
    stay reviewable after shadow is switched off."""
    review_show_evidence: bool = False
    """Off: the reviewer page never shows evidence spans or reason text, even when records
    hold them. Needs ``persist_evidence`` to have anything to show."""
    review_page_size: int = Field(default=25, ge=1, le=50)
    review_verdict_retention_days: int = Field(default=90, ge=1, le=365)
    """Verdicts hold fixed labels only, no customer text, so they may outlive the records."""


class Settings(BaseSettings):
    """Root settings. Nested sections use a double-underscore delimiter:

    TRANSLOG_OPENROUTER__MODEL=...
    TRANSLOG_WEBCARGO__MODE=mock
    """

    model_config = SettingsConfigDict(
        env_prefix="TRANSLOG_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: Environment = Environment.DEMO
    log_level: LogLevel = LogLevel.INFO

    openrouter: OpenRouterSettings = OpenRouterSettings()
    webcargo: WebCargoSettings = WebCargoSettings()
    queue: QueueSettings = QueueSettings()
    gmail: GmailSettings = GmailSettings()
    onboarding: OnboardingSettings = OnboardingSettings()
    demo: DemoSettings = DemoSettings()
    goods_type: GoodsTypeSettings = GoodsTypeSettings()
    conversation: ConversationSettings = ConversationSettings()
    intent_shadow: IntentShadowSettings = IntentShadowSettings()
    quotation_branding: QuotationBrandingSettings = QuotationBrandingSettings()
    """How a client quotation is presented and what standing terms it carries.
    Set `TRANSLOG_QUOTATION_BRANDING__ENABLED=false` to revert to the plain-text
    quotation, or configure the sales contact, client, validity, terms and any
    fixed origin charges via `TRANSLOG_QUOTATION_BRANDING__*`. Bootstrap maps
    this to the domain's QuotationBranding, so the domain stays config-free."""


def load_settings(env_file: str | Path | None = None) -> Settings:
    """Load configuration. Safe to call with nothing configured.

    With no `env_file` and no `TRANSLOG_ENV_FILE`, this is exactly what it has
    always been: `.env` if present, defaults otherwise.

    Given one — by argument, or by `TRANSLOG_ENV_FILE` in the environment — that
    file is layered *over* `.env`, and its values win. This is how a second
    Gmail account gets a configuration path of its own: a small file naming that
    mailbox and its own OAuth token paths, with the base file left untouched.
    Switching accounts then means selecting a file, not editing one, so the
    previous account's configuration and credentials survive the switch.

    An explicitly named file that does not exist is an error rather than a
    silent fall-back to `.env`. Falling back would run the demo against the
    *other* account while the operator believed they had switched — the one
    outcome this whole mechanism exists to prevent.
    """
    override = env_file if env_file is not None else os.environ.get(ENV_FILE_VAR) or None
    if override is None:
        return Settings()

    path = Path(override)
    if not path.is_file():
        raise FileNotFoundError(
            f"No configuration file at {path}. {ENV_FILE_VAR} (or --env-file) must name "
            "an existing env file; refusing to silently fall back to "
            f"{DEFAULT_ENV_FILE}, which may point at a different account."
        )
    # Later files win, so the account file overrides the base one field by
    # field and inherits everything it does not mention.
    return Settings(_env_file=(DEFAULT_ENV_FILE, path))  # type: ignore[call-arg]


#: The per-account config files `resolve_gmail_accounts` reads from `accounts_dir`.
_ACCOUNT_FILE_GLOB = "*.json"


def resolve_gmail_accounts(settings: Settings) -> tuple[GmailAccount, ...]:
    """The Gmail accounts to operate, or exactly one ``default`` account.

    With no ``gmail.accounts_dir`` this returns a single account synthesised from
    the single-account :class:`GmailSettings` fields, so a single-account
    deployment behaves exactly as before. With a directory set, every
    ``*.json`` file in it is loaded (sorted for determinism), validated, and
    checked for duplicate ids and shared token files among enabled accounts.

    Phase 1: provided for configuration and tests; the runtime does not consume
    it yet, so behaviour is unchanged until a later phase wires it in.
    """
    accounts_dir = settings.gmail.accounts_dir
    if accounts_dir is None:
        return (_default_account(settings),)
    if not accounts_dir.is_dir():
        raise FileNotFoundError(
            f"TRANSLOG_GMAIL__ACCOUNTS_DIR names {accounts_dir}, which is not a directory."
        )
    files = sorted(accounts_dir.glob(_ACCOUNT_FILE_GLOB))
    if not files:
        raise ValueError(f"No Gmail account files ({_ACCOUNT_FILE_GLOB}) found in {accounts_dir}.")
    accounts = tuple(_load_account_file(path) for path in files)
    _reject_collisions(accounts)
    return accounts


def _default_account(settings: Settings) -> GmailAccount:
    """One account standing in for the single-account configuration — the exact
    mailbox, tokens, query and approver already in use, so nothing changes."""
    gmail = settings.gmail
    return GmailAccount(
        account_id="default",
        address=gmail.test_address or "",
        read_token_path=gmail.token_path,
        send_token_path=gmail.send_token_path,
        approver_address=gmail.approver_address,
        query=gmail.query,
        enabled=True,
        operations_since=settings.demo.operations_since,
        sender_address=gmail.sender_address,
    )


def _load_account_file(path: Path) -> GmailAccount:
    """One account config file → a validated :class:`GmailAccount`.

    ``account_id`` defaults to the file's stem when the file omits it. Any read,
    JSON or validation problem is raised as a ``ValueError`` naming the file, so
    a bad account file fails loudly rather than being silently skipped."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Gmail account file {path} is not readable JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(
            f"Gmail account file {path} must contain a JSON object, got {type(raw).__name__}."
        )
    raw.setdefault("account_id", path.stem)
    try:
        return GmailAccount.model_validate(raw)
    except ValidationError as exc:
        raise ValueError(f"Gmail account file {path} is malformed: {exc}") from exc


def _reject_collisions(accounts: tuple[GmailAccount, ...]) -> None:
    """Refuse duplicate ids, and refuse two *enabled* accounts sharing a token.

    A shared OAuth token would make two accounts read and send as one mailbox
    while appearing to be two — the exact confusion the per-account token split
    exists to prevent. Disabled accounts are inert and so are not checked."""
    seen_ids: set[str] = set()
    for account in accounts:
        if account.account_id in seen_ids:
            raise ValueError(
                f"Duplicate Gmail account_id {account.account_id!r}; ids must be unique."
            )
        seen_ids.add(account.account_id)
    live = [account for account in accounts if account.enabled]
    _reject_shared_path(live, lambda account: account.read_token_path, "read token")
    _reject_shared_path(live, lambda account: account.send_token_path, "send token")


def _reject_shared_path(
    accounts: list[GmailAccount],
    of: Callable[[GmailAccount], Path],
    what: str,
) -> None:
    by_path: dict[Path, str] = {}
    for account in accounts:
        path = of(account)
        if path in by_path:
            raise ValueError(
                f"Gmail accounts {by_path[path]!r} and {account.account_id!r} share a "
                f"{what} file ({path}); each account needs its own credential."
            )
        by_path[path] = account.account_id

"""The real-Gmail workflow, driven from a browser instead of a terminal.

    real mailbox (read-only credential)
        -> InboundRouter -> correlation -> live extraction -> merge -> validate
        -> clarification, released by a named person clicking, SENT for real
        -> the client's reply, correlated and merged -> VALIDATED
        -> DemoRateProvider -> filter -> select
        -> QuotationStage -> review emailed to the approver
                          -> the browser renders the packet and waits
                          -> APPROVE -> quotation emailed to the client
                             DECLINE -> nothing sent

This module is wiring and bookkeeping. It owns no business rule: every object
it holds is the one `gmail-quote` already builds through `bootstrap`, and every
decision it reports was made by code with its own test suite. What it adds is
the ability to *stop between steps* and be asked what happened, which is what a
browser needs and a linear script does not provide.

The two gates are unchanged and unreachable from here without a person:

- a clarification is released only by `approve_clarification(by=...)`, which
  has no default for `by` and no caller inside this class;
- a quotation is decided only by `decide(...)`, which hands a
  `RecordedDecisionGate` one explicit decision and then runs the existing
  `QuotationStage`. Nothing in this module calls the email sink itself.

The working store is in memory. Clarification drafts use a separate durable
snapshot while they await a decision. Approvals and closures promote the
request and its thread to the regular durable store.
"""

from __future__ import annotations

import re
import threading
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, timedelta
from datetime import datetime as _datetime
from functools import partial
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from translog_quote import bootstrap
from translog_quote.config import WebCargoMode
from translog_quote.domain.clarification import UnresolvedPlace
from translog_quote.domain.clarification.pending import DraftSnapshot
from translog_quote.domain.conversation.employee_response import (
    REVIEW_PREFIX,
    REVIEW_STATES,
    blocks_automatic_delivery,
    prior_quotation_needs_review,
)
from translog_quote.domain.conversation.reconciliation import (
    IntentConfirmation,
    Reconciliation,
    review_revision,
)
from translog_quote.domain.conversation.status import CLOSED_STATUSES, rate_result_applies
from translog_quote.domain.email.facts import NO_FACTS, safe_header_text
from translog_quote.domain.quotation import (
    EDITED_BODY_MAX_CHARS,
    INTERNAL_SUBJECT_PREFIX,
    NOTE_MAX_CHARS,
    Approved,
    ReviewPacket,
    decision_from_choice,
    no_rates_message,
)
from translog_quote.domain.rates import (
    FASTEST_ELIGIBLE,
    ExclusionReason,
    RateOptions,
    RatePreference,
    RateStrategy,
    Selection,
    detect_rate_preference,
    rate_options,
    recommended_strategy,
    select_rate,
)
from translog_quote.domain.scope import domestic_note, is_domestic_india
from translog_quote.domain.shipment import DeliveryType, FieldName
from translog_quote.domain.validation import validate_shipment
from translog_quote.domain.workflow import TERMINAL_STATES, RequestState
from translog_quote.errors import (
    AutomationPaused,
    ContractViolation,
    ExtractionUnavailable,
    IllegalTransition,
    OutboundUnavailable,
    PermanentFailure,
    TranslogError,
    UnresolvedLocation,
)
from translog_quote.interface.demo.gmail_thread import _request_id_for
from translog_quote.interface.jobs import (
    WORKER_UNKNOWN,
    JobState,
    RateSearchJobRequest,
    enqueue_rate_search,
    fetch_job_status,
    worker_liveness,
)
from translog_quote.interface.jobs.automation import (
    AutomationControl,
    AutomationStatus,
    PauseRecord,
    build_automation_control,
    pause_reason,
)
from translog_quote.interface.web.audit_log import JsonFileAuditLog, build_audit_log
from translog_quote.interface.web.demonstration import (
    AMBIGUOUS_CORRELATION,
    HeldReplyRecord,
    QuarantineRecord,
    build_demonstration,
)
from translog_quote.interface.web.worker_alert import WorkerAlert
from translog_quote.observability import get_logger
from translog_quote.pipeline import RateSearchOutcome, RateSearchStage
from translog_quote.pipeline.inbound import INTENT_REVIEW_PHRASE, NEW_ENQUIRY

if TYPE_CHECKING:
    import datetime
    from collections.abc import Callable, Collection, Mapping, Sequence
    from contextlib import AbstractContextManager

    from translog_quote.config import GmailAccount, Settings
    from translog_quote.domain.clarification import ClarificationMessage
    from translog_quote.domain.conversation import Thread
    from translog_quote.domain.email import RawEmail
    from translog_quote.domain.quotation import ApprovalDecision
    from translog_quote.domain.shipment import ShipmentRecord
    from translog_quote.domain.validation import ValidationResult
    from translog_quote.domain.workflow import QuotationRequest
    from translog_quote.interface.jobs import RateSearchJobResult
    from translog_quote.interface.web.demonstration import Demonstration
    from translog_quote.interface.web.multi_account_session import MultiAccountSession
    from translog_quote.interface.web.redis_state import RedisAuditLog
    from translog_quote.pipeline import QuotationStage
    from translog_quote.pipeline.audit import AuditEvent
    from translog_quote.ports import (
        ClockPort,
        EmailSink,
        EmailSource,
        ExtractionPort,
        LocationResolverPort,
    )
    from translog_quote.ports.store import DraftStorePort

#: How many mailbox messages one poll may read. A conversation is an enquiry
#: and its replies; a small ceiling, not a mailbox scan.
MESSAGE_LIMIT = 10

#: How long a message whose extraction the provider refused *permanently* (a
#: spent or rejected API key) is held back before it is tried again. Long enough
#: that a poll every few seconds cannot hammer a refusing provider; short enough
#: that restoring the key is picked up without a restart.
EXTRACTION_RETRY_AFTER = timedelta(minutes=15)

#: How long a message whose automatic client email (failure notice, reminder)
#: could not be sent is held back before it is handled again. Held whether the
#: send failure was transient or permanent: the message was already extracted,
#: and handling it again means paying for that extraction again, so retrying on
#: every poll would turn one Gmail outage into a stream of paid model calls.
OUTBOUND_RETRY_AFTER = timedelta(minutes=15)

#: The operator-facing reason when a door-delivery request got rates back, but
#: every one was excluded only because it does not confirm door delivery. The
#: airport-to-airport rates are real; the door leg is not something Translog can
#: price or promise, so a person decides. Nothing is sent to the client.
DOOR_LEG_NOTE = "Port/airport rates available, door leg needs manual pricing."

#: The hand-over note when a search found no rates for cargo the plausibility
#: rules flagged: the empty result may be the figures' fault, so the client has
#: not been told anything yet.
IMPLAUSIBLE_NO_RATES_NOTE = (
    "WebCargo returned no rates, and the cargo figures look implausible (see the "
    "cargo check). A wrong figure or unit may be why, so no 'unable to quote' email "
    "was sent: confirm the weight, dimensions and units with the client first."
)


def _beyond_horizon_note(ship_date: datetime.date, days_ahead: int) -> str:
    """The hand-over note for an empty search on a date WebCargo may not list yet."""
    return (
        f"WebCargo returned no rates for {ship_date:%d %b %Y}, {days_ahead} days ahead. "
        "WebCargo has not listed rates that far ahead in testing, so this is probably "
        "too early to search, not an empty market. No 'unable to quote' email was "
        "sent: search again nearer the date, or reply to the client."
    )


#: Plain wording for each exclusion reason, for the hand-over note shown to the
#: operator (never the internal enum value).
_EXCLUSION_WORDING: dict[ExclusionReason, str] = {
    ExclusionReason.INCOMPLETE_RATE: "missing a price or currency",
    ExclusionReason.UNRANKABLE_NO_TRANSIT: "no transit time to rank by",
    ExclusionReason.CARRIER_RESTRICTED: "a carrier restriction",
    ExclusionReason.SERVICE_NOT_AVAILABLE: "the requested service is not offered",
}

_log = get_logger("interface.web.live_session")


#: Sorts before any real check time (the engine's work selection).
_NEVER = _datetime.min.replace(tzinfo=UTC)


def _namespaced_request_id_for(account_id: str) -> Callable[[RawEmail], str]:
    """A request-id factory that prefixes ``_request_id_for`` with the account id,
    so ids are globally unique across the mailboxes and route back to their owner
    (``account_id`` is a validated slug and never contains ``:``). Single-account
    sessions keep the unprefixed ``_request_id_for``, so their ids are unchanged.
    """

    def _new_id(email: RawEmail) -> str:
        return f"{account_id}:{_request_id_for(email)}"

    return _new_id


class LiveSequenceError(Exception):
    """An action was requested out of order. A client error, not a system one."""


class CollectingAudit:
    """Keeps the pipeline's evidence trail so the browser can display it.

    A presentation concern, which is why it lives here rather than in
    `adapters/`: the events are the argument that the gates held, and an
    argument nobody can read proves nothing.
    """

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def record(self, event: AuditEvent) -> None:
        self.events.append(event)


@dataclass
class LiveRequest:
    """One request as the interface knows it.

    Deliberately built from *facts* — a record, a state, a selection — rather
    than from a `TurnOutcome`, because a session restarted after the client
    went home has a persisted request and no turn to go with it. Both paths
    produce this same shape.
    """

    request_id: str
    client_address: str
    state: RequestState
    record: ShipmentRecord
    validation: ValidationResult
    last_message_id: str | None = None
    subject: str = ""
    enquiry: RawEmail | None = None
    reply: RawEmail | None = None
    latest_email: RawEmail | None = None
    reply_received: bool = False
    waiting_replies: list[str] = field(default_factory=list)
    """Messages that answer this request but cannot be processed yet.

    A reply is refused while its own request is holding an unsent clarification
    — the table permits no way out of NEEDS_INFO except CLARIFICATION_SENT. The
    refusal is correct, and silent: without this the operator sees a request
    that looks idle while their client is waiting, and no reason why.
    """

    late_messages: list[RawEmail] = field(default_factory=list)
    """Client messages that arrived after this request stopped taking answers
    (validated, quoted, closed, with a person). They are not extracted — that
    is what keeps a chatty thread from re-paying the model on every poll — but a
    client correcting a weight after validation must not vanish, so the desk is
    shown that they wrote and what they said."""

    merged_fields: tuple[str, ...] = ()
    carried_fields: tuple[str, ...] = ()
    stated_count: int = 0
    pipeline_accepted: bool = False
    """The pipeline took this message as an enquiry: it merged stated shipment
    content into the record (an audit ``record_merged`` event). Set by the
    desk's read from the audit trail, never persisted, so it also holds for a
    request restored after a restart. A first contact whose only content is a
    ship date, or a value it judged invalid, leaves the canonical record empty
    but is still an enquiry awaiting clarification; counting canonical fields
    alone dropped it from the totals while its card stayed on the desk."""
    clarification: ClarificationMessage | None = None
    clarification_delivery_uncertain: bool = False
    clarification_sent_by: str | None = None
    manual_review_notes: tuple[str, ...] = ()
    resolved_by: str | None = None
    resolved_at: datetime.datetime | None = None
    final_reply_text: str | None = None
    resolution_note: str | None = None
    reconciliation: Reconciliation | None = None
    #: A person's confirmation that a held message is a genuine enquiry (counts it, claims nothing).
    intent_confirmation: IntentConfirmation | None = None
    #: The conversation engine's status row (M4), set in memory from the
    #: analyzer's rows only while the engine is on; ``None`` otherwise, so every
    #: desk rule is then exactly the legacy one. Never persisted.
    conversation: Any = None

    last_manual_email: tuple[str, str, str] | None = None
    """The (recipient, subject, body) of the most recent operator-sent manual
    email on this request, in-memory only. Guards against a double-click or retry
    re-sending the identical message; a different follow-up is unaffected. Not
    persisted — it is only within-session double-send protection."""

    settled_at: datetime.datetime | None = None
    """When this request settled (see ``QuotationRequest.settled_at``): stamped
    by the session at the moment it settles, restored from the store otherwise.
    The dashboard shows a settled request under History for a fixed window from
    this instant and then drops it from view. ``None`` on a restored request
    that settled before the desk recorded settle times."""
    """Why this request was handed to a person: the model's own explanation of
    the answer it could not use. Empty for every request that was not."""

    rates: RateSearchOutcome | None = None
    rate_job_id: str | None = None
    """The queued browser rate-search job serving this request, once enqueued.

    Set on the first poll that enqueues, and reused by every later poll so the
    job is polled rather than re-submitted (idempotency is also guaranteed
    queue-side, but this avoids even asking). ``None`` in demo/mock mode, which
    search synchronously and never touch the queue."""

    rate_failure: str | None = None
    """Why rate search could not run for this request, if it could not.

    Set instead of the search result, never alongside it: a request either has
    rates or has a reason it has none. It is a *report*, not a state — the
    request stays where the state machine put it, so the next poll retries it
    for free once the cause is fixed.
    """

    awaiting_goods_type: bool = False
    """The goods-type rule could not decide General Cargo and no operator pick
    applies: the request is held (state stays VALIDATED) for an operator to pick
    an exact WebCargo Goods Type. A presentation hold, not a domain state —
    re-derived from the record on every poll, like a location clarification."""

    operator_goods_type: str | None = None
    """An operator's chosen WebCargo Goods Type label, persisted so a restart
    does not discard it. Applied only while ``operator_goods_type_fingerprint``
    still matches the record's cargo facts."""
    operator_goods_type_fingerprint: str | None = None
    """The fingerprint of (commodity, cargo_type, is_chemical) the pick was made
    against. If the record changes (e.g. a client reply) the fingerprint changes
    and the pick is discarded — never applied to a different shipment."""
    operator_goods_type_by: str | None = None
    """The operator who picked ``operator_goods_type``, recorded on the audit
    event when the search enqueues under their choice."""

    rate_preference: RatePreference | None = None
    """The client's stated priority, read from their own words on each message
    (the latest message that states one wins). Only decides which option the
    approval card preselects; ``None`` when nothing was stated."""

    rate_options: RateOptions | None = None
    """The fastest and the cheapest eligible rate, both chosen from the one
    search's eligible set. Built with ``packet``; ``None`` without one."""

    quoted_option: RateStrategy | None = None
    """The option the operator approved and the quotation was built from."""

    recommended_at_selection: RateStrategy | None = None
    """The option recommended when the approval card was built, frozen there.
    A later client message may change ``rate_preference``, but it never moves
    the preselected option underneath the operator: it is reported through
    ``late_preference`` and the person decides."""

    late_preference: RatePreference | None = None
    """A speed-or-price preference the client stated after the rates were on
    the approval card (a late message, not extracted). Shown to the operator as
    a notice; changes nothing on its own. Cleared when a new card is built."""

    preference_at_selection: RatePreference | None = None
    """The preference the approval card was built on (what the enquiry and its
    replies stated by then). Kept apart from ``rate_preference`` so that, after a
    late message, the card can say what the enquiry asked for and, separately,
    what changed — instead of describing the late wording as the original ask."""

    packet: ReviewPacket | None = None
    decision: ApprovalDecision | None = None
    quotation_sent: bool = False
    final_reply_sent: bool = False
    """A terminal client reply has been sent for a request that could not be
    fulfilled — currently the "no eligible rate" notice. In-memory guard against
    notifying twice within a run; the persisted ``CLOSED_NO_RATES`` state is the
    cross-restart guard (see ``_notify_no_rates``)."""
    messages: list[str] = field(default_factory=list)

    history: bool = False
    """Restored from the store in a terminal state: shown as history, hidden by
    default in the live view, and never advanced by the poll or the rate pass."""

    restored: bool = False
    """Rebuilt from the durable store on startup rather than seen live this
    session. Cleared the first time the request acts, so a re-enqueue a restart
    triggers is audited as a post-restart re-run exactly once."""

    @property
    def shipment_field_count(self) -> int:
        """How many canonical shipment fields this message actually filled in."""
        return sum(1 for name in _RECORD_FIELDS if getattr(self.record, name) is not None)

    @property
    def looks_like_an_enquiry(self) -> bool:
        """Whether this message carried any shipment information at all.

        The classification the pipeline already performs, read rather than
        re-derived: extraction is forbidden from filling a field the email did
        not state (BR-7), so a message that yields no origin, destination,
        weight, commodity or anything else stated no shipment. An ordinary
        inbox email — a notification, a newsletter — lands here with zero.

        It is a *display* judgement and nothing more. It decides nothing, sends
        nothing, and blocks nothing: the operator sees both groups and picks
        the request they mean. That is why it can afford to be a simple count
        rather than a rule anybody has to maintain a list for.
        """
        if self.reconciliation is not None:
            if self.reconciliation.kind in {"non_quotation", "followup"}:
                return False
            if (
                self.reconciliation.kind == "manual_quotation"
                or self.reconciliation.manually_quoted
            ):
                return True
        if any(
            "Quotation intent or original conversation requires review" in n
            for n in self.manual_review_notes
        ):
            return False
        return self.shipment_field_count > 0 or self.pipeline_accepted

    @property
    def awaiting_clarification_approval(self) -> bool:
        """A draft exists and is waiting on a person. Nothing has been sent."""
        return self.clarification is not None and self.state is RequestState.NEEDS_INFO

    @property
    def awaiting_quotation_decision(self) -> bool:
        """A rate is selected and the gate has not yet been answered."""
        return self.packet is not None and self.decision is None

    @property
    def recommended_option(self) -> RateStrategy:
        """The option preselected for the operator.

        Cheapest only when the client clearly asked for price *and* a cheapest
        rate could be determined; otherwise fastest, the existing default.
        Once the card is built the answer is frozen (`recommended_at_selection`)
        so a late client message cannot silently change it."""
        if self.recommended_at_selection is not None:
            return self.recommended_at_selection
        strategy = recommended_strategy(self.rate_preference)
        if self.rate_options is not None and self.rate_options.selection_for(strategy) is None:
            return RateStrategy.FASTEST
        return strategy

    @property
    def rate_search_pending(self) -> bool:
        """A queued browser rate search is in flight for this request.

        A presentation state, not a domain one: the request stays VALIDATED
        while the job runs. True only in browser mode, between enqueue and the
        job reaching a result — so the dashboard can show "Searching WebCargo…"
        instead of an empty rate panel that reads as a stall.
        """
        return (
            self.state is RequestState.VALIDATED
            and self.rate_job_id is not None
            and self.rates is None
            and self.rate_failure is None
        )

    @property
    def is_settled(self) -> bool:
        return self.state in {
            RequestState.QUOTATION_SENT,
            RequestState.MAKER_REJECTED,
            RequestState.CLOSED_NO_RATES,
            RequestState.RESOLVED,
        }


def _blocker_of(record: HeldReplyRecord | None) -> str | None:
    return record.request_id if record is not None else None


class LiveSession:
    """One browser-driven run of the real workflow.

    Every collaborator is injectable so the interface can be exercised without
    a mailbox, a model or a credential — the same discipline the terminal
    commands follow. Nothing is built lazily at first use: a misconfigured send
    credential stops the session at construction rather than halfway through a
    client's enquiry.
    """

    #: The cached ``ci:decisions`` read (engine on only); ``None`` means stale.
    _decisions_cache: tuple[Any, ...] | None = None

    def __init__(
        self,
        settings: Settings,
        *,
        account: GmailAccount | None = None,
        source: EmailSource | None = None,
        sink: EmailSink | None = None,
        extractor: ExtractionPort | None = None,
        durable: DraftStorePort | None = None,
        clock: ClockPort | None = None,
        audit: CollectingAudit | None = None,
        resolver: LocationResolverPort | None = None,
        automation: AutomationControl | None = None,
        extra_seen: Callable[[str], bool] | None = None,
    ) -> None:
        self._settings = settings
        self._is_internal = partial(
            _is_internal,
            company_domains=frozenset(
                domain.strip().casefold()
                for domain in settings.gmail.company_domains
                if domain.strip()
            ),
        )
        # The mailbox this session speaks for, or None in the single-account
        # deployment. Kept so a later aggregator can tell which account owns a
        # request; nothing else here branches on it beyond choosing this
        # account's mailbox, credentials and state directory below.
        self.account = account
        account_id = account.state_id if account is not None else None
        # Injectable like every other collaborator, so a test can exercise a
        # provider that cannot identify a particular place without needing a
        # real one. The default is whatever the configured mode calls for.
        self._resolver = resolver or bootstrap.build_location_resolver(settings)
        # The wall clock, not the fixed one. A live run's audit trail is a
        # record of when things actually happened; freezing it would stamp
        # every event with the same invented moment, and the interface would
        # then be displaying a fabricated time.
        self._clock = clock or bootstrap.build_system_clock()
        # Persisted, so a restarted server still shows what happened rather
        # than an empty history for a request that plainly progressed.
        self.audit: CollectingAudit | JsonFileAuditLog | RedisAuditLog = audit or build_audit_log(
            settings, account_id=account_id
        )

        self._durable = (
            durable
            if durable is not None
            else bootstrap.build_persistent_store(settings, account_id=account_id)
        )
        self._draft_snapshots: dict[str, DraftSnapshot] = {}
        self._drafts_to_save: set[str] = set()
        self._drafts_to_finish: set[str] = set()
        self._working = bootstrap.build_memory_store()
        bootstrap.seed_store(self._working, self._durable)

        # Built before anything is read: a broken send credential should stop
        # the session here, not after a client's mail has been processed.
        # When there is no account, call the builder exactly as before (no
        # ``account`` keyword) so existing stubs of it are unaffected; pass the
        # account only when there is one.
        from translog_quote.pipeline.outbound import DisabledEmailSink

        self._sink: EmailSink
        if not settings.gmail.send_enabled:
            self._sink = DisabledEmailSink()
        elif sink is not None:
            self._sink = sink
        elif account is None:
            self._sink = bootstrap.build_gmail_email_sink(settings)
        else:
            self._sink = bootstrap.build_gmail_email_sink(settings, account=account)
        self._reply_checks: dict[str, str] = {}
        # Requests eligible for the employee-response review that were not read
        # in the latest poll (over the lookup cap, or the lookup failed). Not
        # priced until read (G17).
        self._review_pending: set[str] = set()
        self._source = source
        self._terminal_skips_restored = False
        # Built here rather than left to the router so shutdown can reach it.
        # `build_inbound_router` would otherwise construct the real adapter
        # itself and keep it private, and the OpenRouter client inside it would
        # be the one connection nobody could close. Identical timing — the
        # router built it at this same moment — and an injected extractor still
        # wins, so every test is unaffected.
        self._extractor = (
            extractor if extractor is not None else bootstrap.build_extractor(settings)
        )

        # M5: in shadow, the candidate intent engine watches beside regex, which
        # stays authoritative. Passed only then, so every other construction (and
        # every test stub of the builder) is exactly as before.
        shadow_intent: dict[str, Any] = {}
        self._usage: Any = None
        self._conversation_observer_cache: list[Any] = []
        if self._conversation_mode == "shadow":
            self._usage = bootstrap.build_usage_meter()
            shadow_intent["intent_decider"] = self._build_intent_shadow()
        self._router = bootstrap.build_inbound_router(
            settings,
            new_request_id=(
                _request_id_for
                if account is None
                else _namespaced_request_id_for(account.account_id)
            ),
            store=self._working,
            extractor=self._extractor,
            audit=self.audit,
            sink=self._sink,
            clock=self._clock,
            # A place the client must name more precisely is asked in the same
            # draft as anything else missing, not a round later.
            place_check=self._unresolved_places,
            **shadow_intent,
        )
        self._gate = bootstrap.build_recorded_approval()
        self._quotation: QuotationStage = bootstrap.build_quotation_stage(
            settings,
            sink=self._sink,
            approval=self._gate,
            delivery_store=self._durable,
            store=self._working,
            audit=self.audit,
            clock=self._clock,
        )

        self.approver_address = settings.gmail.approver_address or ""
        # Which of the mailbox's real messages this presentation is following.
        # Deletes nothing and names nothing: a demonstration is whatever
        # arrived after the presenter pressed Start.
        self._demonstration = build_demonstration(settings, account_id=account_id)
        self.outside_demonstration = 0
        self.skipped_internal = 0
        self.blocked_messages = 0
        # Deferred messages stay unseen so they can be retried after approval.
        self._routed: set[str] = set()
        # Mailbox-local holds suppress Gmail re-downloads only. Neither the
        # durable deduplication set nor another mailbox considers them handled.
        self._deferred_replies: dict[str, str] = {}
        self._intake_checkpoints: dict[str, datetime.datetime] = {}
        # Client replies Gmail delivered that cannot be applied yet, keyed by RFC
        # Message-ID and mirrored in the mailbox's durable ledger. Once the
        # ledger holds one, the discovery checkpoint may pass it: waiting for a
        # person is workflow state, not a reason to keep re-scanning the mailbox.
        self._held: dict[str, HeldReplyRecord] = {}
        # Serialises person-driven decisions on ambiguous messages: two reviewers must
        # not apply or record the same message twice.
        self._ambiguous_lock = threading.RLock()
        self._persisted_held: dict[str, HeldReplyRecord] = {}
        self._released: dict[str, HeldReplyRecord] = {}
        self._released_fetched: set[str] = set()
        self._last_release_awaiting: frozenset[str] | None = None
        self._held_restored = False
        # Mailbox authorisation failure isolation. A refresh token Google has
        # revoked never recovers by retrying, so the multi-mailbox poll stops
        # asking at the normal cadence and backs off until someone reconnects it.
        self.auth_failures = 0
        self.auth_retry_at: datetime.datetime | None = None
        # Health inputs, refreshed each poll: the oldest message with no durable
        # record (what is actually holding the checkpoint) and whether the last
        # read stopped early on its budget.
        self._oldest_pinned_at: datetime.datetime | None = None
        #: Messages the router refused to record (ambiguous correlation and similar):
        #: id -> (checkpoint time, reason code). Kept only to *explain* a held
        #: checkpoint; it never changes what is held or released.
        self._unrecorded: dict[str, tuple[datetime.datetime, str]] = {}
        #: What the checkpoint is held behind now (content-free), for logs and tests.
        self.pin_blocker: dict[str, str] | None = None
        self._pin_logged: tuple[str, str] | None = None
        self._pin_logged_at: datetime.datetime | None = None
        self._scan_incomplete = False
        self._intake_writes: dict[str, Callable[[], None]] = {}
        self._polls_without_progress = 0
        self.last_poll_new = 0
        self.last_poll_at: datetime.datetime | None = None
        """When the mailbox was last read successfully. Displayed, so a room
        watching a dashboard that has not moved can tell "nothing arrived" from
        "nothing is running"."""

        self.last_poll_error: str | None = None
        # Messages whose extraction the provider refused permanently (e.g. a spent
        # key, HTTP 402), mapped to when they may be tried again. In memory on
        # purpose, like an uncommitted draft: they stay unrecorded, so the
        # watermark holds at them and a restart simply tries each once more.
        self._extraction_hold: dict[str, datetime.datetime] = {}
        self._extraction_failed_this_poll = False
        """The class of the last failed poll, or None. Written by whatever
        drives the polling — the background poller does, and clears it on the
        next success — so an unreachable mailbox is visible, not silent."""
        # Messages whose automatic client email could not be sent, mapped to when
        # they may be handled again. In memory for the same reason as above.
        self._outbound_hold: dict[str, datetime.datetime] = {}

        self.requests: dict[str, LiveRequest] = {}
        #: Browser-worker liveness, refreshed each poll so the render path reads a
        #: cached value and never blocks on Redis. "unknown" until the first poll.
        self.worker_status: str = WORKER_UNKNOWN
        self._worker_alert = WorkerAlert(
            settings=settings, sink=self._sink, approver_address=self.approver_address
        )
        # The desk-wide pause, in shared state (Redis in production, the state
        # directory otherwise). Injected like every other collaborator; an
        # aggregator hands every account session the same one. Read once here,
        # so a restarted server shows the right state before its first poll —
        # an unreadable flag reads as "unknown", which holds automation.
        self._automation: AutomationControl = (
            automation if automation is not None else build_automation_control(settings)
        )
        self.automation_status: AutomationStatus = self._automation.status()
        self._extra_seen: Callable[[str], bool] = extra_seen or (lambda _: False)
        self._message_guard: Callable[[str], AbstractContextManager[object]] = lambda _message_id: (
            nullcontext()
        )
        self._restore()
        self._restore_reconciliations()
        self._restore_intent_confirmations()
        self._restore_held_replies()
        # The conversation outcome engine (plan M3). ``None`` while
        # ``conversation.mode`` is ``off``, which is the only value production
        # settings allow: then no ci:* key is read or written and no
        # conversation model is called.
        self._engine: Any = None
        self._fence: Any = None
        #: request -> (thread length, last checked) for this process (§14.1).
        self._engine_seen: dict[str, tuple[int, datetime.datetime]] = {}
        if self._conversation_mode != "off":
            self._engine = self._build_conversation_engine()
            if self._engine is not None:
                # Restored excluded requests route again (needs the rows).
                self._restore_reconciliations()

    def _conversation_observer(self) -> Any:
        """One model client per mailbox, shared by the analyzer and the intent
        shadow, so the usage meter sees every call."""
        if not self._conversation_observer_cache:
            self._conversation_observer_cache.append(
                bootstrap.build_conversation_observer(self._settings, self._usage)
            )
        return self._conversation_observer_cache[0]

    def _build_intent_shadow(self) -> Any:
        conversation = self._settings.conversation
        gmail = self._settings.gmail
        return bootstrap.build_intent_shadow_decider(
            observer=self._conversation_observer(),
            sink=self._record_intent_shadow,
            clock=self._clock,
            meter=self._usage,
            registry=(
                bootstrap.load_conversation_registry(conversation.registry_path)
                if conversation.registry_path is not None
                else None
            ),
            employees=dict(gmail.employee_review_addresses),
            company_domains=tuple(gmail.company_domains),
            max_model_calls_per_day=conversation.max_model_calls_per_account_per_day,
        )

    def _record_intent_shadow(self, record: Any) -> None:
        """The one write of intent shadow: its own ``ci:intent-shadow`` hash."""
        write = getattr(self._durable, "set_ci_intent_shadow", None)
        if callable(write):
            write(record.message_id, record.model_dump_json())

    @property
    def intent_shadow_active(self) -> bool:
        """Whether this mailbox runs the intent shadow (effective mode, so a
        mailbox that is off or not allowed fails closed)."""
        return self._conversation_mode == "shadow"

    def intent_shadow_view(self, query: Mapping[str, object] | None = None) -> dict[str, Any]:
        """Intent-shadow readings with evidence, reviews, coverage and drift, for a
        signed-in reviewer. Two ledger reads on demand (never in a poll); nothing
        is written. ``query`` may name a ``filter`` (``intent_review.FILTERS``), a
        ``since``/``until`` window (ISO times), and a ``previous`` class map and
        ``baseline`` metrics from an earlier period for the flip rate and alerts.
        Coverage and drift are over the window, before the filter."""
        from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord
        from translog_quote.pipeline.conversation import intent_drift as drift
        from translog_quote.pipeline.conversation import intent_review as review

        if not self.intent_shadow_active:
            raise LiveSequenceError(LiveSession.ENGINE_OFF)
        q = query or {}
        name = str(q.get("filter") or "all")
        if name not in review.FILTERS:
            raise LiveSequenceError("Unknown filter.")
        try:
            since, until = (
                _datetime.fromisoformat(str(q[k])) if q.get(k) else None
                for k in ("since", "until")
            )
        except ValueError as exc:
            raise LiveSequenceError("Dates must be ISO 8601.") from exc
        previous = q.get("previous")
        baseline = q.get("baseline")
        records = sorted(
            drift.in_window(
                (
                    IntentShadowRecord.model_validate_json(raw)
                    for raw in self._ci_store.ci_intent_shadow().values()
                ),
                since,
                until,
            ),
            key=lambda r: r.message_id,
        )
        reviews = review.parse_reviews(self._ci_store.ci_reviews())
        approved = drift.current_baseline(self._ci_store.ci_intent_baselines())
        current = drift.metrics(
            records,
            reviews,
            previous={str(k): str(v) for k, v in previous.items()}
            if isinstance(previous, dict)
            else (dict(approved.classes) if approved is not None else None),
        )
        rows = [
            {
                "message_id": r.message_id,
                "decision_id": review.decision_id(r),
                "at": r.at.isoformat() if r.at else None,
                "state": review.state_of(r),
                "regex_intent": r.regex_intent,
                "candidate_kind": r.candidate_kind,
                "candidate_rule": r.candidate_rule,
                "model_outcome": r.model_outcome,
                "failure": r.failure,
                "prediction": review.is_prediction(r),
                "terminal_target": review.is_terminal_target(r),
                "disagrees": r.disagrees,
                "needs_review": review.needs_review(r),
                "evidence": [
                    {"message_id": e.message_id, "kind": e.kind, "span": e.span}
                    for e in r.evidence
                ],
                "reviews": [
                    {"reviewer": v.reviewer, "verdict": v.verdict, "note": v.note}
                    for v in review.reviews_of(r, reviews)
                ],
            }
            for r in records
            if review.matches(r, name, reviews)
        ]
        return {
            "account": self.account.account_id if self.account is not None else "",
            "filter": name,
            "filters": list(review.FILTERS),
            "coverage": review.coverage(records, reviews).as_json(),
            "drift": {
                "metrics": current,
                "alerts": drift.alerts(
                    current,
                    baseline
                    if isinstance(baseline, dict)
                    else (dict(approved.metrics) if approved is not None else {}),
                ),
                "baseline": drift.baseline_summary(approved),
                "classes": drift.classes(records),
                "retention": drift.retention_plan(records, reviews, now=self._clock.now()),
            },
            "readings": rows,
        }

    def intent_shadow_set_baseline(self, body: Mapping[str, object], *, actor: str) -> str:
        """Approve the current window's figures as a new drift baseline version.
        An explicit action (the server allows it to an admin with a reason); it
        names the version it replaces, and a stale or repeated one is refused."""
        from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord
        from translog_quote.pipeline.conversation import intent_drift as drift
        from translog_quote.pipeline.conversation import intent_review as review

        if not self.intent_shadow_active:
            raise LiveSequenceError(LiveSession.ENGINE_OFF)
        if "expected_current" not in body:
            raise LiveSequenceError("Name the baseline you are replacing (or none).")
        expected = body.get("expected_current")
        reason = " ".join(str(body.get("reason") or "").split())
        if not reason:
            raise LiveSequenceError("A baseline needs a reason.")
        try:
            since, until = (
                _datetime.fromisoformat(str(body[k])) if body.get(k) else None
                for k in ("since", "until")
            )
        except ValueError as exc:
            raise LiveSequenceError("Dates must be ISO 8601.") from exc
        stored = self._ci_store.ci_intent_baselines()
        records = drift.in_window(
            (
                IntentShadowRecord.model_validate_json(raw)
                for raw in self._ci_store.ci_intent_shadow().values()
            ),
            since,
            until,
        )
        if not records:
            raise LiveSequenceError("There are no readings in that window to baseline.")
        version = drift.next_version(stored)
        made = drift.build_baseline(
            records,
            review.parse_reviews(self._ci_store.ci_reviews()),
            version=version,
            supersedes=str(expected) if expected else None,
            since=since,
            until=until,
            approved_by=actor,
            reason=reason[:500],
            now=self._clock.now(),
        )
        try:
            self._ci_store.add_ci_intent_baseline(
                version, made.model_dump_json(), str(expected) if expected else None
            )
        except IllegalTransition as exc:
            raise LiveSequenceError(str(exc)) from exc
        return version

    def intent_shadow_assess(
        self,
        body: dict[str, object],
        *,
        actor: str,
        attribution: dict[str, str | bool | int],
    ) -> None:
        """One reviewer's verdict on one intent-shadow reading. Writes
        ``ci:reviews`` and nothing else; applies nothing."""
        from translog_quote.pipeline.conversation import intent_review as review
        from translog_quote.pipeline.conversation.shadow_review import ReviewRefusedError

        if not self.intent_shadow_active:
            raise ReviewRefusedError(409, LiveSession.ENGINE_OFF)
        raw_evidence = body.get("evidence")
        review.assess(
            self._ci_store,
            message_id=str(body.get("message_id") or ""),
            decision=str(body.get("decision_id") or ""),
            reviewer=actor,
            verdict=str(body.get("verdict") or ""),
            evidence_ids=tuple(str(m) for m in raw_evidence)
            if isinstance(raw_evidence, list)
            else (),
            note=str(body.get("note") or ""),
            attribution=attribution,
            now=self._clock.now(),
        )

    def shadow_usage(self) -> dict[str, int]:
        """Model calls, tokens and milliseconds spent by shadow so far (counts
        only; this mailbox, this process)."""
        if self._usage is None:
            return {}
        s = self._usage.snapshot()
        return {
            "calls": s.calls,
            "failures": s.failures,
            "prompt_tokens": s.prompt_tokens,
            "completion_tokens": s.completion_tokens,
            "latency_ms": s.latency_ms,
            "timeouts": s.timeouts,
            "throttled": s.throttled,
        }

    @property
    def _ci_store(self) -> Any:
        """The durable store's conversation ledger (``ConversationStorePort``)."""
        return self._durable

    @property
    def _conversation_mode(self) -> str:
        """This mailbox's effective engine mode. Shadow (M5) applies only to an
        allowed slot and only with its prerequisites; otherwise ``off``."""
        conversation = self._settings.conversation
        mode = str(conversation.mode)
        if mode != "shadow":
            return mode
        missing = conversation.shadow_missing()
        if missing:
            if not getattr(self, "_shadow_refusal_logged", False):
                self._shadow_refusal_logged = True
                _log.error(
                    "Conversation shadow mode is requested but missing %s; the engine stays off.",
                    ", ".join(missing),
                )
            return "off"
        slot = self.account.account_id if self.account is not None else ""
        return "shadow" if slot in conversation.shadow_accounts else "off"

    @property
    def _engine_surfaces(self) -> bool:
        """Whether the engine's results reach the desk and its actions. Never in
        shadow: shadow records only and applies nothing (plan §10.2)."""
        return self._engine is not None and str(self._settings.conversation.mode) != "shadow"

    def shadow_invariant_violations(self) -> tuple[Any, ...]:
        """Audit events that applied a shadow decision to a request (must be
        none). One ledger read, on demand only; never part of a poll."""
        from translog_quote.pipeline.conversation.invariants import shadow_state_changes

        if self._engine is None:
            return ()
        return tuple(shadow_state_changes(self.audit.events, tuple(self._ci_store.ci_decisions())))

    def _build_conversation_engine(self) -> Any:
        """The analyzer for this mailbox, or ``None`` when the mailbox or the
        store cannot support it (a demonstration source, a store without a
        ledger). Assesses the rollback fence once (§13.7)."""
        from translog_quote.pipeline.conversation.fence import assess

        if not callable(getattr(self._source, "conversation_messages", None)) or not callable(
            getattr(self._durable, "commit_decision", None)
        ):
            _log.warning("Conversation engine unavailable for this mailbox; it stays off.")
            return None
        self._fence = assess(self._durable, audit_len=len(self.audit.events))
        if self._fence.state != "clean":
            _log.warning(
                "Rollback fence state %s: automatic conversation decisions are refused "
                "until a person lifts or acknowledges it.",
                self._fence.state,
            )
        gmail = self._settings.gmail
        engine = bootstrap.build_conversation_analyzer(
            store=self._durable,
            source=self._source,
            clock=self._clock,
            mode=self._conversation_mode,
            account_id=self.account.state_id if self.account is not None else "",
            employees=dict(gmail.employee_review_addresses),
            company_domains=tuple(gmail.company_domains),
            sent_budget=self._settings.conversation.sent_budget,
            registry=(
                bootstrap.load_conversation_registry(self._settings.conversation.registry_path)
                if self._settings.conversation.registry_path is not None
                else None
            ),
            observer=self._conversation_observer(),
            max_model_calls=self._settings.conversation.max_model_calls_per_account_per_day,
            gates=self._conversation_gates,
            desk_facts=self._conversation_desk_facts,
            fence_closed=lambda: not self._fence.auto_allowed,
        )
        engine.restore()
        self._seed_engine_seen(engine)
        return engine

    def _seed_engine_seen(self, engine: Any) -> None:
        """G14: a conversation analysed at its current thread length is not
        read from the mailbox again on restart. It waits for new mail or its
        Sent-side check interval, as it would have without the restart.
        A conversation with no status row (never decided) waits the same way;
        one whose thread grew since its analysis is read on the first poll."""
        now = self._clock.now()
        for thread in self._working.all_threads():
            count = len(thread.message_ids)
            recorded = engine.analysed_counts.get(thread.request_id)
            if recorded == count or (recorded is None and thread.request_id not in engine.rows):
                self._engine_seen[thread.request_id] = (count, now)

    def _conversation_gates(self, request: QuotationRequest) -> Any:
        """§10.4 gates read from their sources of truth (the analyzer adds the
        approval, conflict, history, mode and fence gates itself)."""
        from translog_quote.domain.conversation.matrix import Gates

        live = self.requests.get(request.request_id)
        return Gates(
            pause=not self.automation_status.allows_automation,
            maintenance=bool(self._settings.demo.maintenance_read_only),
            delivery=bool(live and live.clarification_delivery_uncertain),
            rate_job=bool(live and live.rate_job_id is not None),
        )

    def _conversation_desk_facts(self, request: QuotationRequest) -> Any:
        from translog_quote.domain.conversation.outcome import DeskFacts
        from translog_quote.pipeline.audit import AuditEventType

        kinds = {e.event for e in self.audit.events if e.request_id == request.request_id}
        live = self.requests.get(request.request_id)
        return DeskFacts(
            state=request.state,
            quotation_sent_audit=AuditEventType.QUOTATION_SENT in kinds,
            no_rates_notice_audit=AuditEventType.NO_RATES_NOTICE_SENT in kinds,
            clarification_sent_audit=AuditEventType.CLARIFICATION_SENT in kinds,
            delivery_uncertain=bool(live and live.clarification_delivery_uncertain),
            lane=(request.record.origin, request.record.destination),
            settled_at=request.settled_at or request.resolved_at,
            notes=request.manual_review_notes,
        )

    def _analyse_conversations(self) -> None:
        """One engine pass (§14.1, §14.2).

        A request is a candidate when (a) a message was committed to its thread
        since its last analysis in this process, (b) it is open and its
        Sent-side check is due (``sent_check_interval_minutes``), or (c) it has
        no analysed revision yet (the backfill). Owner ``us`` first, then the
        newest activity. Bounded by ``max_analyses_per_poll`` and by the
        Gmail sub-budget. With no candidate the pass costs no Gmail call and
        no Redis command: the status rows are held by the analyzer. A
        committed workflow effect is mirrored. A mailbox error stops the pass.
        """
        if self._engine is None:
            return
        enquiry_thread = getattr(self._source, "enquiry_thread", None)
        if not callable(enquiry_thread):
            return
        conversation = self._settings.conversation
        now = self._clock.now()
        due = timedelta(minutes=conversation.sent_check_interval_minutes)
        threads = {t.request_id: t for t in self._working.all_threads()}
        candidates = []
        for rid, request in self.requests.items():
            thread = threads.get(rid)
            if not request.looks_like_an_enquiry or thread is None or not thread.message_ids:
                continue
            seen = self._engine_seen.get(rid)
            row = self._engine.rows.get(rid)
            closed = row is not None and row.status in CLOSED_STATUSES
            if (
                seen is None
                or seen[0] != len(thread.message_ids)
                or (not closed and now - seen[1] >= due)
                or (row is not None and not row.analysed_revision and seen[1] < now - due)
            ):
                candidates.append((rid, request, thread))
        candidates.sort(
            key=lambda c: (
                self._engine.owner(c[0]) != "us",
                -len(c[2].message_ids),
                self._engine_seen.get(c[0], (0, _NEVER))[1],
                c[0],
            )
        )
        # Worst case of one analysis: a probe (2) that finds a change, then a
        # full read (2 + sent_budget). Spend is counted, so cheap probes let
        # more conversations through without ever passing the sub-budget.
        worst = 4 + conversation.sent_budget
        spent_before = int(getattr(self._engine, "gmail_calls", 0))
        for rid, request, thread in candidates[: conversation.max_analyses_per_poll]:
            spent = int(getattr(self._engine, "gmail_calls", 0)) - spent_before
            if spent + worst > conversation.analyzer_get_budget:
                break
            try:
                thread_id = enquiry_thread(thread.message_ids[0])
                if not thread_id:
                    continue
                analysis, outcome = self._engine.run(rid, thread_id=thread_id)
                self._decisions_cache = None
            except TranslogError as exc:
                self.last_poll_error = type(exc).__name__
                return
            if analysis is None or analysis.skipped != "deferred":
                self._engine_seen[rid] = (len(thread.message_ids), now)
            if (
                outcome is not None
                and outcome.result == "applied"
                and analysis is not None
                and analysis.record is not None
                and analysis.record.workflow_effect is not None
            ):
                self._mirror_decision(request)

    def _mirror_decision(self, request: LiveRequest) -> None:
        stored = self._durable.get_request(request.request_id)
        if stored is None:
            return
        self._working.save_request(stored)
        request.state = stored.state
        request.resolved_by = stored.resolved_by
        request.resolved_at = stored.resolved_at
        request.resolution_note = stored.resolution_note
        request.settled_at = stored.settled_at
        request.final_reply_text = stored.final_reply_text
        if stored.state is RequestState.RESOLVED:
            request.clarification = None
            self._draft_snapshots.pop(request.request_id, None)
            self._drafts_to_save.discard(request.request_id)

    #: The §12.2 conversation actions a signed-in person may take.
    CONVERSATION_ACTIONS = frozenset(
        {"confirm", "reject", "override", "reverse", "link", "unlink", "restore"}
    )
    ENGINE_OFF = "The conversation engine is off. Nothing was changed."

    @property
    def conversation_enabled(self) -> bool:
        """Whether §12.2 conversation actions can run (the engine is on and is
        not in shadow, where nothing is applied or shown)."""
        return self._engine_surfaces

    @property
    def shadow_review_active(self) -> bool:
        """Whether this mailbox runs shadow mode (so its recommendations can be
        assessed). ``off`` and every non-shadow mode answer False: fail closed."""
        return self._engine is not None and self._engine.mode == "shadow"

    def shadow_view(self, request_id: str) -> dict[str, Any] | None:
        """The read-only "Shadow, not applied" block for the request's detail
        pane, from the analyzer's held copy (no Redis command), or ``None`` when
        this mailbox is not in shadow or the recommendation has no evidence."""
        from translog_quote.pipeline.conversation.shadow_review import reviewable

        if not self.shadow_review_active or not reviewable(self._engine, request_id):
            return None
        record = self._engine.shadow_records[request_id]
        return {
            "decision_id": record.decision_id,
            "to": record.to_status.value,
            "category": record.category,
            "evidence": [
                {"message_id": e.message_id, "kind": e.kind, "span": e.span, "source": e.source}
                for e in record.evidence
                if e.message_id
            ],
            "reviews": [
                {
                    "reviewer": r.reviewer,
                    "verdict": r.verdict,
                    "note": r.note,
                    "at": r.at.isoformat() if r.at else None,
                }
                for r in self._engine.reviews.values()
                if r.decision_id == record.decision_id
            ],
        }

    def shadow_assess(
        self,
        body: dict[str, object],
        *,
        actor: str,
        attribution: dict[str, str | bool | int],
    ) -> None:
        """Record one reviewer's assessment of the current shadow recommendation.
        Writes ``ci:reviews`` and nothing else; applies nothing."""
        from translog_quote.pipeline.conversation.shadow_review import ReviewRefusedError, assess

        if not self.shadow_review_active:
            raise ReviewRefusedError(409, LiveSession.ENGINE_OFF)
        raw_evidence = body.get("evidence")
        evidence = tuple(str(m) for m in raw_evidence) if isinstance(raw_evidence, list) else ()
        assess(
            self._engine,
            request_id=str(body.get("request_id") or ""),
            decision_id=str(body.get("decision_id") or ""),
            reviewer=actor,
            verdict=str(body.get("verdict") or ""),
            evidence_ids=evidence,
            note=str(body.get("note") or ""),
            attribution=attribution,
            now=self._clock.now(),
        )

    def conversation_request_of(self, body: dict[str, object]) -> str | None:
        """The request a conversation action is about, without writing
        anything: named directly, or through the decision it acts on. Used by
        the server for mailbox authorisation before the action runs."""
        rid = body.get("request_id")
        if isinstance(rid, str) and rid:
            return rid
        decision_id = body.get("suggestion_id") or body.get("decision_id")
        if self._engine is None or not isinstance(decision_id, str):
            return None
        found = next(
            (d for d in self.conversation_decisions() if d.decision_id == decision_id), None
        )
        return found.request_id if found is not None else None

    def conversation_action(
        self,
        kind: str,
        body: dict[str, object],
        *,
        actor: str,
        attribution: dict[str, str | bool | int],
    ) -> Any:
        """One §12.2 action by an authenticated person (the server checked the
        identity and the mailbox). Refused, with nothing read or written, while
        the engine is off. Every decision is a ``human`` record carrying the
        actor, slot, role and reason (§12.5); each can be reversed."""
        if kind not in self.CONVERSATION_ACTIONS:
            raise LiveSequenceError("Unknown conversation action.")
        if self._engine is None:
            raise LiveSequenceError(self.ENGINE_OFF)
        from translog_quote.domain.conversation.status import BusinessStatus
        from translog_quote.errors import IllegalTransition
        from translog_quote.pipeline.conversation.actions import ConversationActions

        version = body.get("expected_version")
        if not isinstance(version, int) or isinstance(version, bool) or version < 0:
            raise LiveSequenceError("expected_version is required.")
        note = str(body.get("note", "") or "")
        actions = ConversationActions(
            self._ci_store,
            self._clock,
            account_id=self.account.state_id if self.account is not None else "",
            attribution=attribution,
        )
        try:
            if kind == "confirm":
                suggestion = str(body.get("suggestion_id", ""))
                rid = self.conversation_request_of({"suggestion_id": suggestion}) or ""
                stored = self._durable.get_request(rid)
                record = actions.confirm(
                    suggestion,
                    by=actor,
                    note=note,
                    expected_version=version,
                    gates=self._conversation_gates(stored) if stored is not None else None,
                )
            elif kind == "reject":
                record = actions.reject(
                    str(body.get("suggestion_id", "")),
                    by=actor,
                    note=note,
                    expected_version=version,
                )
            elif kind == "override":
                try:
                    to_status = BusinessStatus(str(body.get("to_status", "")))
                except ValueError as exc:
                    raise LiveSequenceError("Unknown business status.") from exc
                owner = str(body.get("owner", "us"))
                if owner not in ("us", "customer", "none", "unknown"):
                    raise LiveSequenceError("Unknown owner.")
                record = actions.override(
                    str(body.get("request_id", "")),
                    to_status=to_status,
                    owner=owner,  # type: ignore[arg-type]
                    by=actor,
                    note=note,
                    reason_category=str(body.get("reason_category", "")),
                    expected_version=version,
                )
            elif kind == "reverse":
                record = actions.reverse(
                    str(body.get("decision_id", "")), by=actor, note=note, expected_version=version
                )
            elif kind == "link":
                record = actions.link(
                    str(body.get("request_id", "")),
                    canonical_request_id=str(body.get("canonical_request_id", "")),
                    by=actor,
                    note=note,
                    expected_version=version,
                )
            elif kind == "unlink":
                record = actions.unlink(
                    str(body.get("request_id", "")), by=actor, note=note, expected_version=version
                )
            else:
                record = actions.restore(
                    str(body.get("request_id", "")), by=actor, note=note, expected_version=version
                )
        except IllegalTransition as exc:
            raise LiveSequenceError(str(exc)) from exc
        self._after_conversation_decision(record)
        return record

    def _after_conversation_decision(self, record: Any) -> None:
        """Bring this session's memory in line with a committed decision."""
        from translog_quote.domain.conversation.status import BusinessStatus

        self._decisions_cache = None
        rid = record.request_id
        row = self._ci_store.ci_status(rid)
        if row is not None:
            self._engine.rows[rid] = row
            if row.successor_request_id and row.successor_request_id not in self.requests:
                successor = self._durable.get_request(row.successor_request_id)
                if successor is not None:
                    self._working.save_request(successor)
                    self.requests[successor.request_id] = self._restored_request(successor, None)
        if record.workflow_effect is not None and rid in self.requests:
            self._mirror_decision(self.requests[rid])
        request = self.requests.get(rid)
        legacy = getattr(request, "reconciliation", None)
        if row is not None and legacy is not None and legacy.kind == "non_quotation":
            # Routing follows the status, the same rule as at start: restored
            # correspondence routes like any enquiry again (§15.4), and a
            # reversed restore is blocked again, so reversal is real.
            if row.status is BusinessStatus.EXCLUDED:
                self._router.non_quotation_ids.add(rid)
            else:
                self._router.non_quotation_ids.discard(rid)

    def conversation_rows(self) -> dict[str, Any] | None:
        """The analyzer's in-memory status rows, or ``None`` while the engine is
        off. No Redis command: the rows are held by the analyzer."""
        return self._engine.rows if self._engine_surfaces else None

    def conversation_decisions(self) -> tuple[Any, ...]:
        """This mailbox's decision history, read once and kept until a decision
        is committed here (an engine run, a desk action or a mirrored legacy
        review). Empty, with nothing read, while the engine is off."""
        if not self._engine_surfaces:
            return ()
        cached = self._decisions_cache
        if cached is None:
            cached = tuple(self._ci_store.ci_decisions())
            self._decisions_cache = cached
        return cached

    def _business_status(self, request_id: str) -> Any:
        """The stored business status, read only while the engine is on and
        not in shadow."""
        if not self._engine_surfaces:
            return None
        row = self._ci_store.ci_status(request_id)
        return row.status if row is not None else None

    def coordinate_messages(
        self,
        *,
        extra_seen: Callable[[str], bool],
        message_guard: Callable[[str], AbstractContextManager[object]],
    ) -> None:
        """Coordinate duplicate checks and routing with other mailbox sessions."""
        self._extra_seen = extra_seen
        self._message_guard = message_guard

    # ------------------------------------------------------------- actions --

    def poll(self) -> None:
        """Read the mailbox and apply eligible inbound messages."""
        # The desk-wide pause, read from shared state before anything else so
        # every web instance and the worker agree. Paused — or unreadable,
        # which holds the same way — means this poll reads no mail, routes
        # nothing, sweeps nothing and queues nothing; a job already queued is
        # left to the worker and its result is applied after the resume. The
        # worker's liveness is still refreshed (a read), so the dashboard keeps
        # telling the truth about it while the desk is paused — and so does a
        # standing mailbox problem: the verdict below is NOT reset on this path,
        # because nothing was checked, so nothing was found fixed.
        if not self._automation_allows():
            self._refresh_worker_status()
            return
        # This poll's own verdict. A raise below leaves it for the caller to set;
        # an extraction the provider refused sets it at the end, so an outage the
        # poll survived is still reported rather than shown as a healthy desk.
        self.last_poll_error = None
        self._extraction_failed_this_poll = False
        self._flush_intake_writes()
        self._flush_drafts()
        received = self._fetch(since=self._mail_cutoff())
        self._scan_incomplete = bool(getattr(self._source, "last_scan_incomplete", False))
        released = self._release_held_replies()
        if released:
            received = (*received, *released)
        client_mail = [email for email in received if not self._is_internal(email)]
        self.skipped_internal = len(received) - len(client_mail)

        # Messages older than the demonstration are history, not this
        # presentation. Left unread rather than read-and-hidden: extracting a
        # year of newsletters to then not show them would cost a live model
        # call each and make the first poll unusable. Operations mode does not
        # filter here — its date-bounded fetch already scoped the read, and the
        # durable already-processed check below de-duplicates the overlap.
        in_scope = [e for e in client_mail if self._covers(e.received_at)]
        self.outside_demonstration = len(client_mail) - len(in_scope)
        if self.operations_mode:
            for email in in_scope:
                if email.message_id in self._released:
                    # Fetched by id after the checkpoint passed it. It is held
                    # again below if it still cannot be applied, so it never
                    # drags the checkpoint back to its own, much older, time.
                    continue
                if not self._extra_seen(email.message_id):
                    at = self._checkpoint_time(email)
                    previous_at = self._intake_checkpoints.get(email.message_id, at)
                    self._intake_checkpoints[email.message_id] = min(previous_at, at)

        conversation = sorted(in_scope, key=lambda email: email.received_at)
        fresh = [
            email
            for email in conversation
            if email.message_id not in self._routed
            and not self._router.already_processed(email.message_id)
            and not self._extra_seen(email.message_id)
        ]
        self.last_poll_new = len(fresh)
        self._released_fetched = {e.message_id for e in fresh if e.message_id in self._released}

        self.blocked_messages = 0
        for request in self.requests.values():
            request.waiting_replies = []
        for message_id, request_id in self._deferred_replies.items():
            if self._reply_is_deferred(message_id):
                self.requests[request_id].waiting_replies.append(message_id)
                self.blocked_messages += 1
        # Held replies whose blocker is unknown are still waiting on a person.
        self.blocked_messages += sum(
            1
            for record in self._held.values()
            if record.request_id is None and record.reason != AMBIGUOUS_CORRELATION
        )

        routed_count = 0
        for email in fresh:
            # A cooperative checkpoint between messages: a pause set by another
            # web instance while this poll runs stops it here, before the next
            # message is extracted. Whatever is not routed stays unrecorded, so
            # the watermark holds at it and the first poll after the resume
            # picks it up — nothing is lost and nothing is done twice.
            if not self._automation_allows():
                break
            with self._message_guard(email.message_id):
                if self.message_seen(email.message_id):
                    self.last_poll_new -= 1
                    continue
                if self._extra_seen(email.message_id):
                    self.last_poll_new -= 1
                    self._deferred_replies.pop(email.message_id, None)
                    self._intake_checkpoints.pop(email.message_id, None)
                    continue
                # Recomputed each time round: the enquiry processed a moment ago is
                # exactly what blocks the reply behind it, so a map captured before
                # the loop would still be empty when it mattered.
                blocking = self._blocked_request_for(email, self._ids_awaiting_clarification())
                unsent_reply_to = (
                    blocking if blocking and self._can_apply_unsent_reply(email, blocking) else None
                )
                slot, _, trial_digest = self._settings.demo.unsent_reply_recovery.partition(":")
                is_trial_reply = (
                    self.account is not None
                    and bool(self._settings.demo.unsent_reply_trial_gmail_id)
                    and slot == self.account.account_id
                    and bool(trial_digest)
                    and sha256(email.message_id.encode()).hexdigest() == trial_digest
                )
                if is_trial_reply and blocking is None:
                    # The named trial authorizes only an update to a held draft.
                    # A stale association may not fall through as a new enquiry.
                    continue
                if blocking is not None and unsent_reply_to is None:
                    # Deferred without extracting. The costly version of this is
                    # letting it through and catching the refusal below: the
                    # clarification loop calls the model *before* it checks the
                    # transition, so every poll would pay a live call per waiting
                    # reply and every poll would get slower the longer a
                    # conversation stayed open.
                    waiting = self.requests[blocking].waiting_replies
                    if email.message_id not in waiting:
                        waiting.append(email.message_id)
                        self.blocked_messages += 1
                    if self.operations_mode:
                        self._deferred_replies[email.message_id] = blocking
                        self._hold_reply(email, blocking)
                    continue
                if self._extraction_held(email.message_id) or self._outbound_held(email.message_id):
                    # Refused permanently a moment ago; asking again every poll would
                    # only spend the key (or fail identically) until someone fixes
                    # the provider side. Unrecorded, so the watermark still holds.
                    continue
                try:
                    if unsent_reply_to is None:
                        self._route(email)
                    else:
                        self._route(email, unsent_reply_to=unsent_reply_to)
                except ExtractionUnavailable as exc:
                    # The model could not be called for *this* message. It is left
                    # unrecorded — not consumed, not a request — so the watermark
                    # holds at it and a later poll retries it; everything after it in
                    # this poll, the rate searches and the watermark still run.
                    self._hold_after_extraction_failure(email, exc)
                except OutboundUnavailable as exc:
                    # The automatic client email for *this* message could not be
                    # sent. Isolated the same way: unrecorded (watermark holds), held
                    # so its paid extraction is not repeated every poll, and the rest
                    # of this poll still runs.
                    self._hold_after_outbound_failure(email, exc)
                except IllegalTransition:
                    # A draft or uncertain association still holds this message.
                    # Leave it unrecorded and continue with unrelated requests.
                    self.blocked_messages += 1
                    self._hold_reply(email, None)
                    _log.info("Message deferred: clarification reply could not be applied")
                else:
                    self._routed.add(email.message_id)
                    self._deferred_replies.pop(email.message_id, None)
                    routed_count += 1

        self._rehold_unapplied_releases()

        # An extraction the provider refused did not stop this poll, but it is
        # still an outage the desk must see: report it the way a failed poll was
        # always reported, for as long as any message is held back because of it.
        now = self._clock.now()
        self._extraction_hold = {mid: t for mid, t in self._extraction_hold.items() if t > now}
        if self._extraction_hold or self._extraction_failed_this_poll:
            self.last_poll_error = ExtractionUnavailable.__name__
        self._outbound_hold = {mid: t for mid, t in self._outbound_hold.items() if t > now}
        if self._outbound_hold and self.last_poll_error is None:
            self.last_poll_error = OutboundUnavailable.__name__

        # Hand over any request whose 30-minute follow-up window has lapsed with
        # no usable reply. Time-triggered, so it catches a client who sent one
        # non-answer and then went silent — no further mail would ever reach the
        # clarification loop for them. Runs every poll, before rate search, so an
        # expired request is escalated rather than left waiting.
        # The same checkpoint before the two automated passes: the sweep hands
        # expired follow-ups to a person and the rate pass queues searches,
        # applies results and may send the automatic no-rates notice — none of
        # which may happen under a pause.
        if self._automation_allows():
            self._detect_manual_replies()
            self._escalate_expired_followups()
            self._analyse_conversations()
            self._search_rates_for_validated()
        self._refresh_worker_status()
        self.last_poll_at = self._clock.now()
        # Only now, after a poll that read the mailbox and routed without
        # raising, is it safe to advance the persisted mail cutoff. A failed
        # fetch raises before here, so the watermark never moves past mail a
        # broken poll did not actually read.
        if self.operations_mode:
            before = self.demonstration.last_poll_watermark
            quarantines_saved = self._persist_new_quarantines()
            held_saved = self._persist_held_replies()
            if quarantines_saved and held_saved:
                self._persist_terminal_skips()
                self._advance_watermark(in_scope)
            elif self.last_poll_error is None:
                # The checkpoint cannot move because its durable records could not
                # be written. That is a failing mailbox, not a healthy one that
                # happens to be standing still.
                self.last_poll_error = "CheckpointPersistenceFailed"
            self._log_intake(routed_count, before)

    def _log_intake(self, routed: int, before: datetime.datetime | None) -> None:
        pages = getattr(self._source, "last_pages", None)
        if pages is None:
            return
        budget_exhausted = getattr(self._source, "last_budget_exhausted", False)
        self._polls_without_progress = (
            self._polls_without_progress + 1 if budget_exhausted and not routed else 0
        )
        oldest = min(self._intake_checkpoints.values(), default=None)
        age = (
            max(0, int((self._clock.now() - oldest).total_seconds()))
            if oldest is not None
            else None
        )
        _log.info(
            "Mailbox intake account=%s pages=%d listed=%d gets=%d skipped=%s routed=%d "
            "deferred=%d get_budget_exhausted=%s watermark_before=%s watermark_after=%s "
            "oldest_known_unsettled_age_s=%s stalled_polls=%d",
            self.account.account_id if self.account else "default",
            pages,
            getattr(self._source, "last_listed", 0),
            getattr(self._source, "last_gets", 0),
            getattr(self._source, "last_skips", {}),
            routed,
            self.blocked_messages,
            budget_exhausted,
            before,
            self.demonstration.last_poll_watermark,
            age,
            self._polls_without_progress,
        )

    def _refresh_worker_status(self) -> None:
        """Refresh the browser-worker liveness here, on the poll path, so the
        frequent render path (GET /api/live/state) reads a cached value and
        never makes a Redis round-trip. Browser mode only; bounded and total
        (returns "unknown" on any Redis error, never raises). Runs under the
        automation pause too: it only reads, and the approver alert it feeds
        is monitoring of the worker, not the workflow."""
        if self._settings.webcargo.mode is not WebCargoMode.BROWSER:
            return
        self.worker_status = worker_liveness(self._settings)
        # Tell the approver by email when the worker parks or stays away;
        # once per outage, and never raised into this poll.
        self._worker_alert.observe(self.worker_status, self._clock.now())

    def _covers(self, received_at: datetime.datetime) -> bool:
        """Whether a message that arrived then is in scope this poll.

        Operations mode trusts the date-bounded fetch and the durable
        already-processed check: everything returned is in scope, and duplicates
        are dropped downstream. Demonstration mode hides mail older than the
        cutoff, unchanged."""
        if self.operations_mode:
            return True
        cutoff = self._mail_cutoff()
        return cutoff is None or received_at >= cutoff

    def _checkpoint_time(self, email: RawEmail) -> datetime.datetime:
        """Use the same timestamp Gmail uses to partition the query."""
        provider_metadata = getattr(self._source, "provider_metadata", None)
        meta = provider_metadata(email.message_id) if callable(provider_metadata) else None
        if meta is None:
            return email.received_at
        internal_at = getattr(meta, "internal_at", None)
        fallback = self.demonstration.last_poll_watermark or email.received_at
        return internal_at or min(fallback, email.received_at)

    #: Held replies re-fetched per poll. Bounded so a release cannot spend the
    #: whole get budget that new mail needs.
    _MAX_RELEASES_PER_POLL = 25

    def _accounted_draft_ids(self) -> frozenset[str]:
        """Drafts whose source message is durably recorded, so they need no replay.

        A draft counts only once its snapshot is saved (not while a save or finish
        is pending) and its own thread contains the enquiry it answers."""
        return frozenset(
            request_id
            for request_id, draft in self._draft_snapshots.items()
            if request_id not in self._drafts_to_save
            and request_id not in self._drafts_to_finish
            and draft.thread is not None
            and draft.enquiry is not None
            and draft.enquiry.message_id in draft.thread.message_ids
        )

    @property
    def _held_ledger_available(self) -> bool:
        return (
            self.operations_mode
            and callable(getattr(self._demonstration, "record_held_replies", None))
            and getattr(self._demonstration, "held_ledger_usable", True)
        )

    @property
    def held_ledger_degraded(self) -> bool:
        """The ledger exists in this build but this mailbox's Redis user may not use it."""
        return self.operations_mode and not getattr(self._demonstration, "held_ledger_usable", True)

    def _restore_held_replies(self) -> None:
        records = getattr(self._demonstration, "held_replies", None)
        if not self.operations_mode or not isinstance(records, dict):
            return
        for record in records.values():
            self._held[record.message_id] = record
            if record.request_id is not None:
                self._deferred_replies[record.message_id] = record.request_id
        self._persisted_held = dict(self._held)

    def _hold_reply(self, email: RawEmail, blocking: str | None) -> None:
        """Record a reply that cannot be applied yet, by its Gmail id.

        Without a Gmail id (or a ledger that can persist) the reply simply stays
        unrecorded, so the checkpoint keeps holding at it exactly as before."""
        if not self._held_ledger_available:
            return
        provider_metadata = getattr(self._source, "provider_metadata", None)
        meta = provider_metadata(email.message_id) if callable(provider_metadata) else None
        gmail_id = getattr(meta, "gmail_id", None)
        if not gmail_id:
            return
        previous = self._held.get(email.message_id)
        self._held[email.message_id] = HeldReplyRecord(
            gmail_id=gmail_id,
            message_id=email.message_id,
            internal_ts=getattr(meta, "internal_at", None) or email.received_at,
            request_id=blocking if blocking is not None else _blocker_of(previous),
            first_seen=previous.first_seen if previous else self._clock.now(),
        )

    #: A by-id read that finds nothing this many polls in a row marks the reply
    #: *unresolved*: it stays in the ledger (never dropped), is retried slowly and
    #: is shown on the desk, because it is customer correspondence.
    _MAX_VANISHED_MISSES = 5
    _UNRESOLVED_RETRY = timedelta(hours=6)

    def _reconcile_held_replies(self) -> None:
        """Put back any ledger record this process dropped from memory without the
        reply having been recorded. A poll that raised after a release (a commit
        failure, an unexpected route error) leaves the durable ledger correct but
        the in-memory set short; without this the reply would be skipped by every
        later poll until a restart."""
        for message_id, record in self._persisted_held.items():
            if message_id in self._held:
                continue
            if self.message_seen(message_id) or self._extra_seen(message_id):
                continue
            self._held[message_id] = record

    @property
    def unresolved_held_replies(self) -> int:
        return sum(
            1
            for record in self._held.values()
            if record.unresolved or self._ambiguous_open(record) or self._escalated(record)
        )

    @staticmethod
    def _escalated(record: HeldReplyRecord) -> bool:
        return record.reason == AMBIGUOUS_CORRELATION and record.escalated

    def _ambiguous_open(self, record: HeldReplyRecord) -> bool:
        """An ambiguous message still waiting for a person. One already applied
        (a crash between applying it and recording the decision) is not open: the
        durable thread is the truth."""
        return (
            record.reason == AMBIGUOUS_CORRELATION
            and record.resolution is None
            and not self._router.already_processed(record.message_id)
        )

    def _release_held_replies(self) -> tuple[RawEmail, ...]:
        """Fetch held replies whose request has stopped waiting, by Gmail id.

        The checkpoint may be long past them, so no dated listing would return
        them. A reply held behind a named draft is released once that draft is no
        longer awaiting approval. One with no named blocker is retried when a draft
        that was awaiting stops awaiting (a new draft cannot unblock anything) and
        once after a restart, so a still-blocked reply is not re-downloaded every
        poll."""
        self._released = {}
        self._released_fetched = set()
        if self._held_ledger_available:
            self._reconcile_held_replies()
        # The automation flag was read at the start of this poll; do not spend a
        # second Redis command on it.
        if (
            not self._held
            or not self._held_ledger_available
            or not self.automation_status.allows_automation
        ):
            return ()
        fetch = getattr(self._source, "fetch_by_gmail_ids", None)
        if not callable(fetch):
            return ()
        awaiting = frozenset(
            rid for rid, req in self.requests.items() if req.awaiting_clarification_approval
        )
        previous = self._last_release_awaiting
        unblocked = previous is None or bool(previous - awaiting)
        due = [
            record
            for record in sorted(self._held.values(), key=lambda r: (r.first_seen, r.gmail_id))
            if self._release_due(record, awaiting, unblocked)
        ]
        eligible = due[: self._MAX_RELEASES_PER_POLL]
        if not eligible:
            self._last_release_awaiting = awaiting
            return ()
        # The marker moves only after a successful read that reached everything that
        # was due: a failed fetch, or a cap that cut some replies off, must not strand
        # them until some later draft happens to change state.
        emails: tuple[RawEmail, ...]
        not_found: frozenset[str]
        emails, not_found = fetch([record.gmail_id for record in eligible])
        if len(due) <= self._MAX_RELEASES_PER_POLL:
            self._last_release_awaiting = awaiting
        for record in eligible:
            if record.gmail_id in not_found:
                # Possibly transient. Keep it in the ledger and look again. After
                # repeated misses it is marked unresolved and retried slowly, but it
                # is never dropped: it may be the only trace of a client's message.
                misses = record.misses + 1
                update: dict[str, object] = {"misses": misses}
                if misses >= self._MAX_VANISHED_MISSES:
                    update["unresolved"] = True
                    update["next_attempt_at"] = self._clock.now() + self._UNRESOLVED_RETRY
                    if not record.unresolved:
                        _log.warning(
                            "Held reply %s was not found in Gmail %d times; kept as unresolved",
                            record.gmail_id,
                            misses,
                        )
                self._held[record.message_id] = record.model_copy(update=update)
                continue
            self._held.pop(record.message_id, None)
            self._deferred_replies.pop(record.message_id, None)
            self._released[record.message_id] = record
        _log.info(
            "Released %d held replies; %d fetched, %d not found",
            len(self._released),
            len(emails),
            len(not_found),
        )
        return emails

    def _release_due(
        self, record: HeldReplyRecord, awaiting: frozenset[str], unblocked: bool
    ) -> bool:
        if record.reason == AMBIGUOUS_CORRELATION or record.resolution is not None:
            # Never released by a poll: only a named person decides where an
            # ambiguous message goes, and a decided one is already accounted for.
            return False
        if record.unresolved:
            # Slow retry, independent of drafts: Gmail may simply be back.
            due_at = record.next_attempt_at
            return due_at is None or self._clock.now() >= due_at
        if record.request_id is not None:
            return record.request_id not in awaiting
        return unblocked

    def _rehold_unapplied_releases(self) -> None:
        """A released reply that was read but not applied goes back to the ledger.

        Only those that were routable this poll. One that was filtered as internal,
        already handled elsewhere or out of scope is accounted for, not retried."""
        for message_id in self._released_fetched:
            record = self._released[message_id]
            if message_id in self._held or self.message_seen(message_id):
                continue
            if self._extra_seen(message_id):
                continue
            self._held[message_id] = record.model_copy(update={"request_id": None, "misses": 0})
            if message_id in self._extraction_hold or message_id in self._outbound_hold:
                # A provider outage, not a draft, is what is in the way: try again
                # next poll instead of waiting for a draft to change.
                self._last_release_awaiting = None
        self._released_fetched = set()

    def _persist_held_replies(self) -> bool:
        """Make the held-reply ledger durable before the checkpoint can pass it.

        Written only when it changed, so a quiet mailbox costs no Redis command.
        Returns False on failure and the caller then holds the checkpoint."""
        if not self._held_ledger_available or self._held == self._persisted_held:
            return True
        try:
            self._demonstration.record_held_replies(
                tuple(sorted(self._held.values(), key=lambda r: (r.first_seen, r.gmail_id)))
            )
        except Exception as exc:  # noqa: BLE001 - fail closed: the checkpoint holds
            _log.warning("Could not persist held replies (%s); watermark held", exc)
            return False
        newly_held = [
            record
            for message_id, record in self._held.items()
            if record.reason == AMBIGUOUS_CORRELATION
            and record.resolution is None
            and getattr(self._persisted_held.get(message_id), "reason", None)
            != AMBIGUOUS_CORRELATION
        ]
        self._persisted_held = dict(self._held)
        # The audit trail follows the side effect: only a durable record is announced.
        for record in newly_held:
            self._audit_ambiguous("ambiguous_message_held", record, by=None)
        return True

    def _advance_watermark(self, in_scope: list[RawEmail]) -> None:
        """Advance only through the examined prefix, preserving unresolved work."""
        previous = self._demonstration.current.last_poll_watermark
        examined = getattr(self._source, "last_examined_ceiling", None)
        truncated = getattr(self._source, "last_list_truncated", False)
        if truncated or getattr(self._source, "last_checkpoint_unsafe", False):
            _log.warning("Gmail scan could not establish a safe checkpoint; watermark held")
            return

        committed = {mid for thread in self._durable.all_threads() for mid in thread.message_ids}
        # Discovery is separate from workflow completion. A message that is
        # durably accounted for needs no replay, however long a person takes:
        #  - a saved draft snapshot carries its own thread, which holds the
        #    enquiry and is restored into the correlation store on startup, so a
        #    restart treats that message as already processed;
        #  - a held reply is in the durable ledger and is fetched again by id.
        # Only mail with no durable record keeps the checkpoint back.
        accounted_drafts = self._accounted_draft_ids()
        for request_id in accounted_drafts:
            thread = self._draft_snapshots[request_id].thread
            if thread is not None:
                committed.update(thread.message_ids)
        committed.update(self._persisted_held)
        self._intake_checkpoints = {
            mid: at for mid, at in self._intake_checkpoints.items() if mid not in committed
        }
        uncommitted = [
            self._checkpoint_time(email)
            for email in in_scope
            if email.message_id not in committed and not self._extra_seen(email.message_id)
        ]
        uncommitted.extend(self._intake_checkpoints.values())
        uncommitted.extend(
            draft.checkpoint_at
            for request_id, draft in self._draft_snapshots.items()
            if draft.checkpoint_at is not None and request_id not in accounted_drafts
        )
        uncommitted.extend(
            self._checkpoint_time(request.enquiry)
            for request in self.requests.values()
            if request.state is RequestState.NEEDS_INFO
            and request.enquiry is not None
            and request.enquiry.message_id not in committed
        )
        self._oldest_pinned_at = min(uncommitted) if uncommitted else None
        self._unrecorded = {m: v for m, v in self._unrecorded.items() if m not in committed}
        self._explain_pin(in_scope, committed)
        if uncommitted:
            watermark = min(uncommitted)
        elif examined is not None or in_scope:
            newest = examined or max(self._checkpoint_time(email) for email in in_scope)
            watermark = newest if previous is None else max(previous, newest)
        else:
            return
        if getattr(self._source, "last_scan_incomplete", False):
            # The listing order is useful for scheduling, but a partial read
            # does not prove an unexamined message is newer than the checkpoint.
            if previous is None:
                return
            watermark = min(watermark, previous)
        if watermark != previous:
            self._demonstration.record_watermark(watermark)

    _PIN_LOG_EVERY = timedelta(hours=1)

    def _explain_pin(self, in_scope: list[RawEmail], committed: set[str]) -> None:
        """Name what the checkpoint is held behind: a hash, a time and a reason.

        Diagnostic only: it reads state and logs; it changes no decision. Never
        includes an address, subject, body or credential.
        """
        pinned = self._oldest_pinned_at
        if pinned is None:
            self.pin_blocker = None
            self._pin_logged = None
            return
        kind, ident, reason = "unknown", "", "unaccounted"
        match = next(
            (mid for mid, at in self._intake_checkpoints.items() if at == pinned), None
        ) or next(
            (
                e.message_id
                for e in in_scope
                if e.message_id not in committed and self._checkpoint_time(e) == pinned
            ),
            None,
        )
        if match is not None:
            kind, ident = "message", match
            if match in self._unrecorded:
                reason = self._unrecorded[match][1]
            elif self._extraction_held(match):
                reason = "extraction_held"
            elif self._outbound_held(match):
                reason = "outbound_held"
            elif match in self._deferred_replies or any(
                r.message_id == match for r in self._held.values()
            ):
                reason = "deferred_reply"
            elif match in self._routed:
                reason = "routed_without_durable_thread"
            else:
                reason = "read_not_yet_recorded"
        else:
            for request_id, draft in self._draft_snapshots.items():
                if draft.checkpoint_at == pinned:
                    kind, ident, reason = "draft", request_id, "draft_snapshot_not_accounted"
                    break
            else:
                for request in self.requests.values():
                    if (
                        request.state is RequestState.NEEDS_INFO
                        and request.enquiry is not None
                        and self._checkpoint_time(request.enquiry) == pinned
                    ):
                        kind, ident, reason = "needs_info", request.request_id, "needs_info_enquiry"
                        break
        digest = sha256(ident.encode()).hexdigest()[:12] if ident else ""
        self.pin_blocker = {
            "kind": kind,
            "id_hash": digest,
            "at": pinned.isoformat(),
            "reason": reason,
        }
        now = self._clock.now()
        key = (digest, reason)
        if self._pin_logged != key or (
            self._pin_logged_at is None or now - self._pin_logged_at >= self._PIN_LOG_EVERY
        ):
            self._pin_logged, self._pin_logged_at = key, now
            _log.warning(
                "Checkpoint held: account=%s kind=%s id_hash=%s checkpoint=%s reason=%s",
                self.account.account_id if self.account else "default",
                kind,
                digest,
                pinned.isoformat(),
                reason,
            )

    # --- ambiguous correlation: kept, shown, resolved only by a person -----------

    @staticmethod
    def ambiguous_ref(message_id: str) -> str:
        """A short, content-free reference a person can quote."""
        return sha256(message_id.encode()).hexdigest()[:12]

    def _hold_ambiguous(self, email: RawEmail, candidates: tuple[str, ...]) -> None:
        """Record an ambiguous message durably instead of letting it pin the
        checkpoint. Attached to nothing, counted as nothing: only its existence,
        reason and candidate requests are kept."""
        if not self._held_ledger_available:
            return
        provider_metadata = getattr(self._source, "provider_metadata", None)
        meta = provider_metadata(email.message_id) if callable(provider_metadata) else None
        gmail_id = getattr(meta, "gmail_id", None)
        if not gmail_id or email.message_id in self._held:
            return  # no Gmail id: stays unrecorded; a duplicate keeps its record
        self._held[email.message_id] = HeldReplyRecord(
            gmail_id=gmail_id,
            message_id=email.message_id,
            internal_ts=getattr(meta, "internal_at", None) or email.received_at,
            first_seen=self._clock.now(),
            reason=AMBIGUOUS_CORRELATION,
            candidates=candidates,
        )

    def _audit_ambiguous(
        self, event: str, record: HeldReplyRecord, *, by: str | None, **extra: object
    ) -> None:
        from translog_quote.pipeline.audit import AuditEvent, AuditEventType

        resolution = record.resolution or ""
        attached = (
            resolution.removeprefix("attached:") if resolution.startswith("attached:") else None
        )
        target = attached or (record.candidates[0] if record.candidates else "ambiguous")
        detail: dict[str, object] = {
            # Existing event types only: an older release must still be able to read
            # every audit entry after a rollback, so no new type is introduced.
            "kind": event,
            "ref": self.ambiguous_ref(record.message_id),
            "reason": record.reason,
            "candidates": list(record.candidates),
            **extra,
        }
        if by is not None:
            detail["by"] = by
        self.audit.record(
            AuditEvent(
                request_id=target,
                event=(
                    AuditEventType.MANUAL_REVIEW_RESOLVED
                    if event == "ambiguous_message_resolved"
                    else AuditEventType.MANUAL_REVIEW_ESCALATED
                ),
                at=self._clock.now(),
                detail=detail,
            )
        )

    def ambiguous_for(self, request_id: str) -> list[dict[str, object]]:
        """Ambiguous messages a reviewer of this request should see: open ones that
        may belong to it, and decided ones a person disputed."""
        shown: list[dict[str, object]] = []
        for record in sorted(self._held.values(), key=lambda r: (r.first_seen, r.gmail_id)):
            if record.reason != AMBIGUOUS_CORRELATION:
                continue
            attached = (record.resolution or "").removeprefix("attached:")
            if self._ambiguous_open(record) and request_id in record.candidates:
                state = "open"
            elif record.escalated and request_id in (attached, *record.candidates):
                state = "disputed"
            elif attached and attached == request_id and record.resolution:
                state = "decided"
            else:
                continue
            shown.append(
                {
                    "ref": self.ambiguous_ref(record.message_id),
                    "state": state,
                    "received_at": record.internal_ts.isoformat() if record.internal_ts else None,
                    "candidates": list(record.candidates),
                    "attached_to": attached or None,
                }
            )
        return shown

    def ambiguous_exists(self, ref: str) -> bool:
        try:
            self._ambiguous_by_ref(ref)
        except LiveSequenceError:
            return False
        return True

    def _ambiguous_by_ref(self, ref: str) -> HeldReplyRecord:
        for record in self._held.values():
            if (
                record.reason == AMBIGUOUS_CORRELATION
                and self.ambiguous_ref(record.message_id) == ref
            ):
                return record
        raise LiveSequenceError("There is no ambiguous message with that reference.")

    def resolve_ambiguous(
        self, ref: str, *, by: str, action: str, request_id: str | None = None, note: str = ""
    ) -> HeldReplyRecord:
        with self._ambiguous_lock:
            return self._resolve_ambiguous(
                ref, by=by, action=action, request_id=request_id, note=note
            )

    def _resolve_ambiguous(
        self, ref: str, *, by: str, action: str, request_id: str | None = None, note: str = ""
    ) -> HeldReplyRecord:
        """A named person decides where an ambiguous message goes.

        ``attach`` (one of its own candidates), ``new_enquiry`` or ``dismiss``
        (kept, reversible). The router never chooses. The decision is applied
        first and recorded second: if the process dies between, the durable
        thread is the truth and a repeat only records who decided."""
        who = by.strip()
        if not who:
            raise LiveSequenceError("An ambiguous message can only be resolved by a named person.")
        if action not in ("attach", "new_enquiry", "dismiss"):
            raise LiveSequenceError("Choose attach, new_enquiry or dismiss.")
        record = self._ambiguous_by_ref(ref)
        if record.resolution is not None:
            raise LiveSequenceError("This message was already resolved.")
        if action == "attach" and (request_id is None or request_id not in record.candidates):
            raise LiveSequenceError("Attach it to one of the requests it may belong to.")
        if action != "dismiss" and not self._router.already_processed(record.message_id):
            fetch = getattr(self._source, "fetch_by_gmail_ids", None)
            if not callable(fetch):
                raise LiveSequenceError("This mailbox cannot re-read the message.")
            emails, not_found = fetch([record.gmail_id])
            if not emails or not_found:
                raise LiveSequenceError("Gmail did not return the message; nothing was changed.")
            with self._message_guard(record.message_id):
                if not self._router.already_processed(record.message_id):
                    self._flush_intake_writes()
                    self._route(
                        emails[0],
                        resolved_to=NEW_ENQUIRY if action == "new_enquiry" else request_id,
                    )
                    self._routed.add(record.message_id)
        resolution = {
            "attach": f"attached:{request_id}",
            "new_enquiry": "new_enquiry",
            "dismiss": "dismissed",
        }[action]
        decided = record.model_copy(
            update={
                "resolution": resolution,
                "resolved_by": who,
                "resolved_at": self._clock.now(),
                "resolution_note": note.strip()[:500],
            }
        )
        self._held[record.message_id] = decided
        if not self._persist_held_replies():
            self._held[record.message_id] = record
            raise LiveSequenceError("The decision could not be recorded; try again.")
        self._audit_ambiguous("ambiguous_message_resolved", decided, by=who, action=action)
        return decided

    def reopen_ambiguous(self, ref: str, *, by: str, note: str = "") -> HeldReplyRecord:
        with self._ambiguous_lock:
            return self._reopen_ambiguous(ref, by=by, note=note)

    def _reopen_ambiguous(self, ref: str, *, by: str, note: str = "") -> HeldReplyRecord:
        """Undo a dismissal. An attach or new-enquiry went through the normal reply
        path and is undone with that request's own controls."""
        who = by.strip()
        if not who:
            raise LiveSequenceError("An ambiguous message can only be reopened by a named person.")
        record = self._ambiguous_by_ref(ref)
        if record.resolution != "dismissed":
            raise LiveSequenceError("Only a dismissed message can be reopened here.")
        reopened = record.model_copy(
            update={"resolution": None, "resolved_by": None, "resolved_at": None}
        )
        self._held[record.message_id] = reopened
        if not self._persist_held_replies():
            self._held[record.message_id] = record
            raise LiveSequenceError("The change could not be recorded; try again.")
        self._audit_ambiguous(
            "ambiguous_message_reopened", reopened, by=who, note=note.strip()[:500]
        )
        return reopened

    def escalate_ambiguous(
        self, ref: str, *, by: str, note: str, clear: bool = False
    ) -> HeldReplyRecord:
        """Flag a decided message as wrongly placed, or clear that flag.

        An attachment went through the normal reply path, so it is never silently
        undone: the message is shown to the request's reviewer as disputed, with who
        raised it and why, until a person clears it. Nothing is sent or merged."""
        who = by.strip()
        why = " ".join(note.split())[:500]
        if not who:
            raise LiveSequenceError("Only a named person can escalate a decision.")
        with self._ambiguous_lock:
            record = self._ambiguous_by_ref(ref)
            decided = record.resolution not in (None, "dismissed")
            if not clear and not decided:
                raise LiveSequenceError("Only an attached or new-enquiry decision is escalated.")
            if not clear and not why:
                raise LiveSequenceError("Say what is wrong with the decision.")
            if record.escalated == (not clear):
                raise LiveSequenceError("Nothing to change: it is already in that state.")
            updated = record.model_copy(
                update={"escalated": not clear, "escalation_note": "" if clear else why}
            )
            self._held[record.message_id] = updated
            if not self._persist_held_replies():
                self._held[record.message_id] = record
                raise LiveSequenceError("The change could not be recorded; try again.")
            self._audit_ambiguous(
                "ambiguous_message_escalated", updated, by=who, cleared=clear, note=why
            )
            return updated

    def _persist_new_quarantines(self) -> bool:
        """Merge parse failures from this poll into the durable quarantine store.

        Returns True when it is safe to advance the watermark (either no new
        quarantines, or they were durably persisted).  Returns False when
        persistence failed — the caller must hold the watermark so that a
        crash-restart can still find these messages via the overlap window.

        Called before ``_advance_watermark`` on every operations-mode poll.
        """
        source = self._source
        new_timestamps: dict[str, object] = getattr(source, "_unparseable_timestamps", {})
        if not new_timestamps:
            return True
        existing_ids = {r.gmail_id for r in self._demonstration.quarantine_records}
        additions: list[QuarantineRecord] = []
        now = self._clock.now()
        for gmail_id, internal_ts in new_timestamps.items():
            if gmail_id not in existing_ids:
                from datetime import datetime as _dt

                ts = internal_ts if isinstance(internal_ts, _dt) else now
                additions.append(
                    QuarantineRecord(gmail_id=gmail_id, internal_ts=ts, first_seen=now)
                )
        if not additions:
            return True
        updated = (*self._demonstration.quarantine_records, *additions)
        try:
            self._demonstration.record_quarantine(updated)
            return True
        except Exception as exc:  # noqa: BLE001
            _log.warning(
                "Could not persist quarantine records (%s); watermark held at current position",
                exc,
            )
            return False

    def start_demonstration(self) -> None:
        """Begin a fresh demonstration from this moment.

        Deletes nothing — not a Gmail message, not a persisted request, not an
        audit entry. What it does is set the cutoff and empty the *live view*:
        work from before this moment stays in the durable store, stays
        correlatable, and stops being surfaced as active.

        Both halves matter. Keeping earlier requests on screen was the previous
        behaviour and it does not survive a mailbox with history in it: a
        restarted server rebuilt every persisted request into the interface,
        and the background poller then ran rate search against each one — so
        old work did not merely appear, it advanced. Dropping them here is what
        makes "only the current request is active" true of the session rather
        than of the page rendering it.
        """
        self._flush_drafts()
        self._demonstration.start(self._clock.now())
        self.requests = {
            request_id: request
            for request_id, request in self.requests.items()
            if self.in_demonstration(request_id)
        }

    def resume_operations(self) -> None:
        """Resume operations after a restart: no fresh demonstration.

        Requests were already restored from the store in ``__init__``. This
        settles the mail cutoff. If a watermark was persisted by an earlier
        poll, it stands. If none exists yet — a fresh disk, or the first deploy
        after this change — it is seeded from ``operations_since``, and the
        server **refuses to start** if that is missing rather than silently
        defaulting the cutoff to ``now`` and skipping every earlier message."""
        if self._demonstration.current.last_poll_watermark is not None:
            return
        since = self._settings.demo.operations_since
        if (
            self.account is not None
            and self.account.credential_source == "hosted"
            and self.account.operations_since is not None
        ):
            since = self.account.operations_since
        if since is None:
            raise PermanentFailure(
                "Operations mode has no mail cutoff yet. Set TRANSLOG_DEMO__OPERATIONS_SINCE "
                "to an ISO datetime (e.g. 2026-09-16T00:00:00+00:00) — the instant from which "
                "mail should be read — so the first poll does not silently skip earlier mail. "
                "It is used only until the first successful poll records a watermark."
            )
        self._demonstration.record_watermark(since)

    # ---------------------------------------------------- automation pause --

    @property
    def automation(self) -> AutomationControl:
        """The shared pause flag this session reads; an aggregator shares it."""
        return self._automation

    def _automation_allows(self) -> bool:
        """Re-read the shared flag and cache it for the render path. True only
        when it was read and says running; paused and unknown both hold."""
        self.automation_status = self._automation.status()
        return self.automation_status.allows_automation

    def pause_automation(self, *, by: str, reason: str = "") -> AutomationStatus:
        """Stop all automated processing, desk-wide, on a named person's authority.

        Takes effect for every web instance at its next poll (and between
        messages of a poll in progress) and for the worker before its next job
        — a job already running finishes. Refused when already paused: a second
        operator must see who paused it, not silently overwrite the record.
        Touches no request; a person's own actions on open cases stay available.
        The flag write must succeed — a pause that was not recorded raises
        ``AutomationStateUnavailable`` to the caller rather than pretending.
        """
        who = by.strip()
        if not who:
            raise LiveSequenceError("Automation can only be paused by a named person.")
        try:
            why = pause_reason(reason)
        except ValueError as exc:
            raise LiveSequenceError(str(exc)) from exc
        current = self._automation.status()
        if current.state == "paused" and current.pause is not None:
            raise _already_paused(current.pause)
        now = self._clock.now()
        intended = PauseRecord(by=who, at=now, reason=why)
        self.automation_status = self._automation.pause(by=who, reason=why, at=now)
        standing = self.automation_status.pause
        if standing != intended:
            # Lost the race to another operator between the check above and the
            # atomic write: theirs stands, ours was not recorded — say whose.
            raise _already_paused(standing)
        return self.automation_status

    def resume_automation(self, *, by: str) -> AutomationStatus:
        """Let automated processing run again, on a named person's authority.

        Refused when nothing is paused. Allowed on an *unknown* flag — one that
        exists but cannot be read — because clearing it is the only way back,
        and the audit records that an unreadable flag was cleared. The next
        poll resumes from the held watermark: mail that arrived during the
        pause is read once; a search that completed during it is applied once
        (its result waits under the queue's result TTL — past that it is
        re-queued under the same idempotent job id, never duplicated).
        """
        who = by.strip()
        if not who:
            raise LiveSequenceError("Automation can only be resumed by a named person.")
        current = self._automation.status()
        if current.state == "running":
            raise LiveSequenceError("Automation is not paused.")
        self.automation_status = self._automation.resume(by=who, at=self._clock.now())
        return self.automation_status

    @property
    def demonstration(self) -> Demonstration:
        return self._demonstration.current

    def in_demonstration(self, request_id: str) -> bool:
        """Whether this request is one the current demonstration follows."""
        return self._demonstration.current.focuses(request_id)

    @property
    def operations_mode(self) -> bool:
        """Whether a restart resumes rather than starting a fresh demonstration."""
        return self._settings.demo.startup_mode == "operations"

    def now(self) -> datetime.datetime:
        """This session's clock, for a renderer that measures an age against it.

        The serializer needs "now" to decide whether a settled request is still
        inside its History window. Reading the session's own clock — fixed in a
        demonstration, the wall clock in production — keeps the dashboard's
        idea of time the same one the audit trail is stamped with."""
        return self._clock.now()

    def _mail_cutoff(self) -> datetime.datetime | None:
        """The instant before which inbound mail is out of scope.

        Demonstration mode: the demonstration's ``started_at`` (``now`` at boot),
        so history stays out of the room's view. Operations mode: the persisted
        watermark — the last successful poll — so mail that arrived during a
        deploy is still read. ``None`` means no bound (a fresh demonstration
        session that has started nothing, unchanged from before)."""
        if self.operations_mode:
            return self._demonstration.current.last_poll_watermark
        return self._demonstration.current.started_at

    def _require_outbound(self) -> None:
        if not self._settings.gmail.send_enabled:
            raise LiveSequenceError("Outbound Gmail is disabled. No email was sent.")

    def approve_clarification(
        self, *, by: str, request_id: str | None = None, body_text: str | None = None
    ) -> None:
        """Release one held draft on a named person's authority.

        ``body_text`` is the draft as the person rewrote it on the desk, sent
        verbatim instead of the composed text; bounded by `EDITED_BODY_MAX_CHARS`
        and refused before anything is sent when longer. Blank: as composed.

        The email leaves here — through the existing send-only Gmail sink, from
        the server. This is the only path out of NEEDS_INFO that sends anything
        (``close_clarification`` sends nothing), and it has no default for `by`.

        ``request_id`` names *which* draft. It is not optional in practice: the
        browser always sends the request the operator was looking at, and
        without it this method used to release whichever draft happened to be
        first in the dictionary. With several enquiries awaiting clarification
        — the normal state of a mailbox with more than one open conversation —
        that meant clicking Approve on one request mailed a different client
        about a different shipment, in that client's own thread.
        """
        self._require_outbound()
        who = by.strip()
        if not who:
            raise LiveSequenceError("A clarification can only be approved by a named person.")

        request = self._awaiting_clarification(request_id)
        self._recheck_conversation(request)
        if prior_quotation_needs_review(request.manual_review_notes):
            raise LiveSequenceError(
                "Review the existing employee quotation before approving this draft."
            )
        edited = _checked_edited_body(body_text)
        self._claim_draft(request)
        try:
            self._router.approve(request.request_id, by=who, body_text=edited)
        except PermanentFailure:
            # A provider refusal guarantees this attempt did not deliver mail.
            self._durable.release_draft(request.request_id)
            request.clarification_delivery_uncertain = False
            raise

        request.state = RequestState.CLARIFICATION_SENT
        request.clarification_sent_by = who
        self._finalize_draft(request)

    def close_clarification(self, request_id: str, *, by: str, note: str = "") -> LiveRequest:
        """Close a request without sending its clarification draft.

        For a draft that should not go out at all — an enquiry for a service we
        do not quote, a duplicate of a request already being answered. Before
        this the draft's only exit was Approve, so such a request sat in Active
        until someone mailed the client a question that made no sense.

        NEEDS_INFO -> RESOLVED, nothing sent, by a named person with an optional
        note — the same record a resolved manual review keeps. Committed
        durably (request and thread), so a restart does not re-read the enquiry
        and draft the same question again. A later client reply is recorded
        without a model call, as for any resolved request.
        """
        who = by.strip()
        if not who:
            raise LiveSequenceError("A request can only be closed by a named person.")
        request = self._awaiting_clarification(request_id)
        self._claim_draft(request, sends=False)
        self._router.close_clarification(request.request_id, by=who, note=note)

        stored = self._working.get_request(request.request_id)
        request.state = RequestState.RESOLVED
        request.clarification = None
        if stored is not None:
            request.resolved_by = stored.resolved_by
            request.resolved_at = stored.resolved_at
            request.resolution_note = stored.resolution_note
            request.settled_at = stored.settled_at
        self._finalize_draft(request)
        return request

    def decide(
        self,
        request_id: str,
        *,
        choice: str,
        by: str,
        reason: str = "",
        option: str | None = None,
        rate_ref: str | None = None,
        client_note: str | None = None,
        internal_note: str | None = None,
        body_text: str | None = None,
    ) -> LiveRequest:
        """Apply one explicit human decision to the quotation gate.

        The browser's click is the decision the `ApprovalPort` exists to carry.
        `decision_from_choice` refuses anything that is not exactly an approval
        or a decline by a named person, and `QuotationStage` — unchanged — is
        what actually sends or does not send. Nothing in this method touches
        the email sink.

        ``option`` is the rate the operator chose to quote: ``"fastest"`` or
        ``"cheapest"``. Omitted, the recommended option (the one the packet was
        built with) is quoted, so a caller that predates the choice behaves as
        before. An unknown option, or a cheapest rate that could not be
        determined, is refused before anything is recorded or sent — never
        swapped silently for the other rate.

        ``rate_ref`` picks one specific rate from the same search instead (the
        dashboard's "other rates" column): it must be the ``source_ref`` of
        exactly one *eligible* rate of this request's search, so an excluded
        rate can never be quoted this way. It is refused alongside a
        ``fastest``/``cheapest`` option, since the two would disagree.

        ``client_note`` is the approving person's optional message to the
        client, sent in the quotation after the figures exactly as typed;
        ``internal_note`` reaches only the approver email and the audit. Both are
        plain text up to `NOTE_MAX_CHARS`; longer is refused before anything is
        recorded. A decline sends nothing, so it ignores both.

        ``body_text`` is the client email as the approving person rewrote it on
        the desk (the preview, edited). Sent verbatim in place of the composed
        text, bounded by `EDITED_BODY_MAX_CHARS`, recorded in the audit and on
        the packet; blank means the standard text. The subject, the recipient
        and the chosen rate are not affected by it.
        """
        self._require_outbound()
        request = self.requests.get(request_id)
        if request is None:
            raise LiveSequenceError(f"There is no request {request_id}.")
        if request.packet is None:
            raise LiveSequenceError("There is no quotation awaiting a decision on this request.")
        if request.decision is not None:
            raise LiveSequenceError(
                f"{request_id} has already been decided; it will not be decided again."
            )

        chosen = self._chosen_option(request, option, rate_ref)
        to_client, internal = _checked_note(client_note), _checked_note(internal_note)
        edited = _checked_edited_body(body_text)
        decision = decision_from_choice(choice, by=by, at=self._clock.now(), reason=reason)
        packet = request.packet
        if isinstance(decision, Approved):
            # G17: an employee may have answered the customer while the rates
            # were searched or the packet waited. Read the conversation again
            # now, whatever the poll cache or the automation pause says.
            self._recheck_conversation(request)
            if blocks_automatic_delivery(request.manual_review_notes):
                raise LiveSequenceError(
                    "An employee may already have quoted this enquiry, or the customer has "
                    "answered a price. Review the conversation before approving."
                )
            packet, chosen = self._packet_for_option(request, chosen, rate_ref)
            packet = packet.model_copy(
                update={"client_note": to_client, "internal_note": internal, "edited_body": edited}
            )
            from translog_quote.pipeline.audit import AuditEvent, AuditEventType

            if to_client or internal:
                self.audit.record(
                    AuditEvent(
                        request_id=request.request_id,
                        event=AuditEventType.QUOTATION_NOTE,
                        at=self._clock.now(),
                        detail={
                            "by": decision.by,
                            "client_note": to_client,
                            "internal_note": internal,
                        },
                    )
                )
            if edited:
                self.audit.record(
                    AuditEvent(
                        request_id=request.request_id,
                        event=AuditEventType.QUOTATION_EDITED,
                        at=self._clock.now(),
                        detail={"by": decision.by, "chars": len(edited)},
                    )
                )
        self._gate.record(decision)
        try:
            outcome = self._quotation.run(
                packet,
                client_address=request.client_address,
                is_simulated=request.rates.uses_mock_data if request.rates else True,
                in_reply_to=request.last_message_id,
            )
        except BaseException:
            # A failure before the halt (the review email would not send)
            # leaves the decision unconsumed; left there it blocks every later
            # decision with "already waiting". A no-op once the halt consumed it.
            self._gate.discard()
            raise

        request.decision = outcome.decision
        request.quotation_sent = outcome.sent
        request.state = outcome.state
        if outcome.sent and outcome.quotation is not None:
            self._remember_final_reply(request, outcome.quotation.body_text)
            request.packet = packet
            request.quoted_option = chosen
        self._mark_settled(request)
        bootstrap.commit_request(self._working, self._durable, request_id)
        return request

    def preview_quotation(
        self,
        request_id: str,
        *,
        option: str | None = None,
        rate_ref: str | None = None,
        client_note: str | None = None,
    ) -> dict[str, str]:
        """The client email APPROVE would send for this choice and note, composed
        by the same code that sends it — and nothing else: no audit, no state
        change, no email. Refused exactly where APPROVE would be refused (an
        unknown option, an ineligible rate, a note too long)."""
        from translog_quote.domain.quotation import (
            compose_quotation_body,
            compose_quotation_subject,
        )

        request = self.requests.get(request_id)
        if request is None:
            raise LiveSequenceError(f"There is no request {request_id}.")
        if request.packet is None or request.decision is not None:
            raise LiveSequenceError("There is no quotation awaiting a decision on this request.")
        chosen = self._chosen_option(request, option, rate_ref)
        packet, _ = self._packet_for_option(request, chosen, rate_ref, record=False)
        body = compose_quotation_body(
            packet.record,
            packet.selection,
            reference=packet.request_id,
            is_simulated=request.rates.uses_mock_data if request.rates else True,
            note=_checked_note(client_note),
        )
        return {
            "to": request.client_address,
            "subject": compose_quotation_subject(packet.record, reference=packet.request_id),
            "body": body,
        }

    @staticmethod
    def _chosen_option(
        request: LiveRequest, option: str | None, rate_ref: str | None = None
    ) -> RateStrategy:
        """The operator's option, or the recommended one when none was sent."""
        named = option.strip().lower() if option and option.strip() else None
        if rate_ref and rate_ref.strip():
            if named not in (None, RateStrategy.OTHER.value):
                raise LiveSequenceError(
                    "Choose either the fastest/cheapest option or a specific rate, not both."
                )
            return RateStrategy.OTHER
        if named is None:
            return request.recommended_option
        try:
            chosen = RateStrategy(named)
        except ValueError:
            raise LiveSequenceError(
                f"{option!r} is not a rate option; choose 'fastest' or 'cheapest'."
            ) from None
        if chosen is RateStrategy.OTHER:
            raise LiveSequenceError("Choosing another rate needs the rate itself (rate_ref).")
        return chosen

    @staticmethod
    def _selection_for_rate(request: LiveRequest, rate_ref: str) -> Selection:
        """The one eligible rate of this request's search named by ``rate_ref``.

        Looked up in the search's *eligible* set only — the same set both
        options come from — so a filtered-out rate cannot be quoted. A ref that
        matches no eligible rate, or more than one, is refused rather than
        guessed. The reason says it was the operator's choice, so the review
        email cannot present it as a ranking result.
        """
        eligible = request.rates.filtered.eligible if request.rates is not None else ()
        matches = [rate for rate in eligible if rate.source_ref == rate_ref]
        if len(matches) != 1:
            raise LiveSequenceError(
                "That rate is not one of this search's eligible rates; nothing was sent."
            )
        rate = matches[0]
        rest = select_rate(tuple(r for r in eligible if r is not rate), FASTEST_ELIGIBLE)
        return Selection(
            rate=rate,
            reason=f"{rate.carrier_name} {rate.product} — chosen by the operator "
            "from the other eligible rates",
            runners_up=(rest.rate, *rest.runners_up) if rest is not None else (),
        )

    def _packet_for_option(
        self,
        request: LiveRequest,
        chosen: RateStrategy,
        rate_ref: str | None = None,
        *,
        record: bool = True,
    ) -> tuple[ReviewPacket, RateStrategy]:
        """The approval packet rebuilt around the chosen option's selection,
        and the option it really is.

        Both options come from the same eligible set (`rate_options`), and an
        "other" rate is looked up in that set too, so the swap can never reach
        an ineligible rate. A specific rate that turns out to be the fastest or
        the cheapest is recorded as that option. Audited, so the trail shows
        which rate the person approved and what it beat on — unless ``record``
        is False (the email preview), which must leave no trace.
        """
        packet = request.packet
        assert packet is not None  # noqa: S101 - decide() checked it
        options = request.rate_options
        if chosen is RateStrategy.OTHER:
            assert rate_ref is not None  # noqa: S101 - _chosen_option guarantees it
            picked = self._selection_for_rate(request, rate_ref)
            selection: Selection | None = picked
            if options is not None and picked.rate == options.fastest.rate:
                chosen, selection = RateStrategy.FASTEST, options.fastest
            elif (
                options is not None
                and options.cheapest is not None
                and picked.rate == options.cheapest.rate
            ):
                chosen, selection = RateStrategy.CHEAPEST, options.cheapest
        elif options is None:
            # Built before options existed (or a hand-made packet): only the
            # packet's own selection is known, which is the fastest.
            if chosen is not RateStrategy.FASTEST:
                raise LiveSequenceError("Only the fastest rate is available for this request.")
            return packet, chosen
        else:
            selection = options.selection_for(chosen)
        if selection is None:
            unavailable = options.cheapest_unavailable if options is not None else None
            raise LiveSequenceError(f"The cheapest rate cannot be quoted: {unavailable}.")
        from translog_quote.pipeline.audit import AuditEvent, AuditEventType

        if record:
            self.audit.record(
                AuditEvent(
                    request_id=request.request_id,
                    event=AuditEventType.RATE_OPTION_CHOSEN,
                    at=self._clock.now(),
                    detail={
                        "option": chosen.value,
                        "rate_ref": selection.rate.source_ref,
                        "recommended": request.recommended_option.value,
                        "client_preference": request.rate_preference.value
                        if request.rate_preference
                        else None,
                        "carrier": selection.rate.carrier_code,
                        "total": str(selection.rate.total_amount),
                        "currency": selection.rate.currency,
                        "transit_minutes": selection.rate.transit.minutes
                        if selection.rate.transit
                        else None,
                    },
                )
            )
        updated = packet.model_copy(
            update={
                "selection": selection,
                "selected_option": chosen,
                # The latest stated preference, so the approver's email reflects
                # a late message the operator acted on.
                "client_preference": request.rate_preference,
            }
        )
        return updated, chosen

    def _mark_settled(self, request: LiveRequest) -> None:
        """Stamp *when* a request settled, in the working store and in view.

        Called just before the durable commit of a settling transition, so the
        instant travels with the state it describes. A request that did not
        settle (a decision that was refused, say) or that already carries a
        stamp is left alone: the time is set once and never moves, otherwise a
        replayed transition could push a finished request back onto the desk.
        Idempotence in the working store matters more than it looks — the
        Redis-backed commit copies the whole record, so a second stamp would be
        persisted too.
        """
        if not request.is_settled or request.settled_at is not None:
            return
        now = self._clock.now()
        stored = self._working.get_request(request.request_id)
        if stored is not None and stored.settled_at is None:
            self._working.save_request(stored.model_copy(update={"settled_at": now}))
        request.settled_at = now

    def _detect_manual_replies(self) -> None:
        from translog_quote.pipeline.audit import AuditEventType
        from translog_quote.ports.email import SentReplySource

        source = self._source
        if not isinstance(source, SentReplySource):
            return
        revision = source.mailbox_revision
        threads = self._working.all_threads()
        originals = {t.request_id: t.message_ids[0] for t in threads if t.message_ids}
        detected = {}
        seen_origin = set()
        for event in self.audit.events:
            if event.event == AuditEventType.MANUAL_REPLY_DETECTED:
                detected[event.request_id] = event.detail.get("thread_id")
            if event.event == AuditEventType.EMAIL_RECEIVED and event.detail.get(
                "message_id"
            ) == originals.get(event.request_id):
                seen_origin.add(event.request_id)
        review_conversation = getattr(source, "review_conversation", None)
        checked = 0
        # G17 (M2-A): one predicate shared with the evaluation replay. It no
        # longer waits for the rate search or the quotation decision, so an
        # employee's reply is seen while a request is being priced or approved.
        eligible = REVIEW_STATES
        self._review_pending = set()
        for rid, request in self.requests.items():
            if not request.looks_like_an_enquiry:
                continue
            # Older resolutions have the audited thread, but no saved reply body.
            historical = (
                request.state is RequestState.RESOLVED
                and rid in detected
                and request.final_reply_text is None
                and request.resolved_at is not None
            )
            if (
                (not historical and request.state not in eligible)
                or request.reconciliation is not None
                or (not historical and callable(review_conversation) and not revision)
                or (not historical and rid not in seen_origin)
                or rid not in originals
                or (revision and self._reply_checks.get(rid) == revision)
            ):
                continue
            stored = self._working.get_request(rid)
            if stored is None or (
                not historical and (stored.state not in eligible or stored.failure_notice_sent_at)
            ):
                continue
            if revision and callable(review_conversation) and checked >= 4:
                # At most four conversation lookups per mailbox poll. The rest
                # wait for a later poll, and are not priced until they are read.
                self._review_pending.add(rid)
                continue
            checked += 1
            try:
                thread_id = detected[rid] if historical else source.enquiry_thread(originals[rid])
                if not historical and callable(review_conversation) and thread_id:
                    note = review_conversation(
                        thread_id,
                        original=originals[rid],
                        client=request.client_address,
                        request_id=rid,
                        threads=threads,
                    )
                    notes = tuple(
                        n for n in request.manual_review_notes if not n.startswith(REVIEW_PREFIX)
                    )
                    request.manual_review_notes = (*notes, note) if note else notes
                    if revision:
                        self._reply_checks[rid] = revision
                    continue
                matched = thread_id and source.find_sent_reply_in_thread(
                    thread_id,
                    0.0,
                    before_timestamp=request.resolved_at.timestamp()
                    if historical and request.resolved_at
                    else None,
                    original=originals[rid],
                    client=request.client_address,
                    request_id=rid,
                    threads=threads,
                )
            except TranslogError as exc:
                self.last_poll_error = type(exc).__name__
                # Fail closed: an unread conversation is not priced this poll.
                self._review_pending.update(
                    r for r, q in self.requests.items() if q.state in eligible
                )
                return
            if historical and matched is not None and thread_id:
                updated = stored.model_copy(update={"final_reply_text": matched})
                self._durable.save_request(updated)
                self._working.save_request(updated)
                request.final_reply_text = matched
            elif matched is not None and thread_id:
                note = (
                    "Employee Sent response found; a named review must establish "
                    "quotation or completion."
                )
                if note not in request.manual_review_notes:
                    request.manual_review_notes = (*request.manual_review_notes, note)
                if revision:
                    self._reply_checks[rid] = revision
            elif revision:
                self._reply_checks[rid] = revision

    def _recheck_conversation(self, request: LiveRequest) -> None:
        """Read the request's conversation once more, just before a person's
        approval sends mail (G17).

        Review notes live in memory, so after a restart, or while automation is
        paused and the poll does not run, the desk may not have read the latest
        employee replies. Fails closed: if the conversation cannot be read, the
        approval is refused and nothing is sent. A mailbox that offers no
        conversation review (demonstration sources) is not rechecked.
        """
        source = self._source
        review_conversation = getattr(source, "review_conversation", None)
        enquiry_thread = getattr(source, "enquiry_thread", None)
        if not callable(review_conversation) or not callable(enquiry_thread):
            return
        threads = self._working.all_threads()
        thread = next((t for t in threads if t.request_id == request.request_id), None)
        if thread is None or not thread.message_ids:
            return
        original = thread.message_ids[0]
        try:
            thread_id = enquiry_thread(original)
            note = (
                review_conversation(
                    thread_id,
                    original=original,
                    client=request.client_address,
                    request_id=request.request_id,
                    threads=threads,
                )
                if thread_id
                else None
            )
        except TranslogError as exc:
            raise LiveSequenceError(
                "The conversation could not be checked for an employee reply just now, so "
                "nothing was sent. Try again shortly."
            ) from exc
        kept = tuple(n for n in request.manual_review_notes if not n.startswith(REVIEW_PREFIX))
        request.manual_review_notes = (*kept, note) if isinstance(note, str) and note else kept
        revision = getattr(source, "mailbox_revision", None)
        if isinstance(revision, str) and revision:
            self._reply_checks[request.request_id] = revision

    def _restore_intent_confirmations(self) -> None:
        load = getattr(self._durable, "all_intent_confirmations", None)
        for rid, confirmation in (load() if callable(load) else {}).items():
            if rid in self.requests:
                self.requests[rid].intent_confirmation = confirmation

    def confirm_enquiry(
        self, request_id: str, *, by: str, expected_revision: str, note: str = ""
    ) -> None:
        """A named person confirms a held message is a genuine quotation enquiry.

        It is then counted as received and stays open and unpriced; no quotation or completion is
        claimed. Persisted durably first, once, then applied here. Nothing is sent."""
        request = self.requests.get(request_id)
        apply = getattr(self._durable, "confirm_intent", None)
        who = safe_header_text(by.strip(), 200)
        if request is None or not callable(apply) or not who:
            raise LiveSequenceError("Request cannot be confirmed")
        if self.account is not None and not request_id.startswith(self.account.account_id + ":"):
            raise LiveSequenceError("Mailbox ownership mismatch")
        if (
            request.intent_confirmation is not None
            or request.reconciliation is not None
            or not any(INTENT_REVIEW_PHRASE in n for n in request.manual_review_notes)
            or request.rate_job_id
            or request.packet
        ):
            raise LiveSequenceError(
                "Only an unconfirmed message awaiting intent review can be confirmed"
            )
        confirmation = IntentConfirmation(
            by=who,
            at=self._clock.now(),
            note=safe_header_text(" ".join(note.split()), 500),
            evidence_ids=(next(iter(request.messages)),),
        )
        try:
            apply(request_id, expected_revision, confirmation)
        except IllegalTransition as exc:
            raise LiveSequenceError(str(exc)) from exc
        request.intent_confirmation = confirmation

    def _restore_reconciliations(self) -> None:
        load = getattr(self._durable, "all_reconciliations", None)
        reviews = load() if callable(load) else {}
        load_history = getattr(self._durable, "all_reconciliation_history", None)
        history = load_history() if callable(load_history) and reviews else {}
        aliases = {}
        for rid, decision in reviews.items():
            request = self.requests.get(rid)
            if request is None:
                raise LiveSequenceError("A reviewed request is missing")
            request.reconciliation = decision
            archived = history.get(rid, {}).get("draft")
            if archived:
                snapshot = DraftSnapshot.model_validate(archived)
                request.enquiry = request.enquiry or snapshot.enquiry
                request.subject = request.subject or snapshot.subject
            if decision.kind == "followup":
                target = self.requests.get(decision.canonical_request_id)
                if rid.split(":")[0] != str(decision.canonical_request_id).split(":")[0]:
                    raise LiveSequenceError("Reviewed follow-up crosses mailbox ownership")
                if (
                    target is None
                    or target.client_address.casefold() != request.client_address.casefold()
                ):
                    raise LiveSequenceError("Invalid reviewed follow-up ownership")
                aliases[rid] = target.request_id
        if self._conversation_mode != "off":
            # §11.7: links recorded by conversation decisions, validated; a
            # missing, foreign or cyclic link stops the start, as above.
            from translog_quote.domain.conversation.integrity import (
                LinkIntegrityError,
                rebuild_links,
            )

            stored = {r.request_id: r for r in self._durable.all_requests()}
            try:
                aliases.update(rebuild_links(self._ci_store.ci_all_status(), stored))
            except LinkIntegrityError as exc:
                raise LiveSequenceError(f"Conversation link invalid: {exc}") from exc
        self._router.followup_aliases = aliases
        engine = getattr(self, "_engine", None)
        restored = (
            {rid for rid, row in engine.rows.items() if row.status.value != "EXCLUDED"}
            if engine is not None
            else set()
        )
        self._router.non_quotation_ids = {
            rid
            for rid, decision in reviews.items()
            if decision.kind == "non_quotation" and rid not in restored
        }

    def reconciliation_revision(self, request_id: str) -> str | None:
        snapshot = getattr(self._durable, "reconciliation_snapshot", None)
        return review_revision(snapshot(request_id)) if callable(snapshot) else None

    def reconcile_request(
        self, request_id: str, *, expected_revision: str, decision: Reconciliation
    ) -> None:
        from translog_quote.errors import IllegalTransition
        from translog_quote.pipeline.audit import AuditEvent, AuditEventType

        request = self.requests.get(request_id)
        apply = getattr(self._durable, "reconcile_request", None)
        if request is None or not callable(apply) or request.reconciliation is not None:
            raise LiveSequenceError("Request cannot be reconciled")
        if request.rate_job_id or request.packet or request.clarification_delivery_uncertain:
            raise LiveSequenceError("A job, approval or uncertain delivery requires review first")
        if self.account is not None and not request_id.startswith(self.account.account_id + ":"):
            raise LiveSequenceError("Mailbox ownership mismatch")
        if not set(request.messages).intersection(decision.evidence_ids):
            raise LiveSequenceError("Evidence must include the owning request message ID")
        if decision.canonical_request_id:
            if request_id.split(":")[0] != decision.canonical_request_id.split(":")[0]:
                raise LiveSequenceError("Follow-up crosses mailbox ownership")
            target = self.requests.get(decision.canonical_request_id)
            if (
                target is None
                or target is request
                or target.reconciliation is not None
                and target.reconciliation.kind == "followup"
                or target.client_address.casefold() != request.client_address.casefold()
            ):
                raise LiveSequenceError("Follow-up must name its same-mailbox original enquiry")
            if not set(target.messages).intersection(decision.evidence_ids):
                raise LiveSequenceError("Evidence must include the original enquiry message ID")
            if self.account is not None and not target.request_id.startswith(
                self.account.account_id + ":"
            ):
                raise LiveSequenceError("Original enquiry belongs to another mailbox")
        # The server supplies the review timestamp. A caller cannot backdate a decision.
        decision = decision.model_copy(update={"at": self._clock.now()})
        event = AuditEvent(
            request_id=request_id,
            event=AuditEventType.REQUEST_RECONCILED,
            at=decision.at,
            detail=decision.model_dump(mode="json", exclude={"employee_response"}),
        )
        try:
            stored, thread = apply(request_id, expected_revision, decision, event.model_dump_json())
        except IllegalTransition as exc:
            raise LiveSequenceError(str(exc)) from exc
        self._working.save_request(stored)
        if thread is not None:
            self._working.save_thread(thread)
        self._draft_snapshots.pop(request_id, None)
        self._drafts_to_save.discard(request_id)
        self._drafts_to_finish.discard(request_id)
        self.requests[request_id] = self._restored_request(stored, thread)
        self.requests[request_id].subject = request.subject
        self.requests[request_id].enquiry = request.enquiry
        self.requests[request_id].latest_email = request.latest_email
        self.requests[request_id].reconciliation = decision
        self.audit.events.append(event)  # already appended atomically to Redis
        self._restore_reconciliations()
        if self._engine_surfaces:
            # §12.2: mirrored into ci:decisions so the old and new views agree.
            # Only while the engine is on: with it off, no ci:* command.
            from translog_quote.pipeline.conversation.actions import ConversationActions

            mirrored = ConversationActions(
                self._ci_store,
                self._clock,
                account_id=self.account.state_id if self.account is not None else "",
                attribution={"source": "request/reconcile"},
            ).mirror_reconciliation(
                request_id, kind=decision.kind, by=decision.by, note=decision.note
            )
            if mirrored is not None:
                self._decisions_cache = None
                row = self._ci_store.ci_status(request_id)
                if row is not None:
                    self._engine.rows[request_id] = row
        self._restore_intent_confirmations()

    def mark_unresolved(self, request_id: str, *, by: str, reason: str) -> LiveRequest:
        """A named person reopens a completed enquiry from the desk.

        The safe reopening path of M2-A, started by a person instead of a
        customer reply: a linked successor ``<original>~rN`` opens in
        ``MANUAL_REVIEW`` with a copy of the record, and the original (record,
        state, drafts, quotation evidence, audit) is never written. Nothing is
        priced or sent from the successor: no state the rate pass or the poll
        advances, and its note blocks automatic delivery. Refused, never
        repeated: only the latest link of a fully settled chain is eligible, so
        a second click or a second operator finds the open successor and stops.
        Persisted durably first, then in the working copy, then audited."""
        from translog_quote.domain.conversation.successor import (
            MARKED_UNRESOLVED_PREFIX,
            parse_successor,
            root_of,
            successor_id,
        )
        from translog_quote.domain.workflow import QuotationRequest
        from translog_quote.interface.web.live_serialize import desk_chains
        from translog_quote.pipeline.audit import AuditEvent, AuditEventType
        from translog_quote.pipeline.state_machine import StateMachine

        who = safe_header_text(by.strip(), 200)
        why = safe_header_text(" ".join(reason.split()), 500)
        if not who:
            raise LiveSequenceError("Only a named person can mark a request unresolved.")
        if not why:
            raise LiveSequenceError("Say why the request is unresolved.")
        request = self.requests.get(request_id)
        if request is None:
            raise LiveSequenceError(f"There is no request {request_id}.")
        root = root_of(request_id)
        chain = sorted(
            (parsed[1], stored.request_id, stored.state)
            for stored in self._working.all_requests()
            if (parsed := parse_successor(stored.request_id)) is not None and parsed[0] == root
        )
        still_open = [
            rid
            for _, rid, state in chain
            if (live := self.requests.get(rid)) is None or not (live.is_settled or live.history)
        ]
        if still_open:
            raise LiveSequenceError(
                f"{request_id} is already reopened as {still_open[-1]}; finish that one first."
            )
        if request_id not in desk_chains(self.requests.values()).markable:
            raise LiveSequenceError(f"{request_id} cannot be marked unresolved in its state.")
        stored_original = self._working.get_request(request_id)
        if stored_original is None:
            raise LiveSequenceError(f"{request_id} is not in the store.")
        successor = successor_id(root, (chain[-1][0] + 1) if chain else 1)
        state = RequestState.MANUAL_REVIEW
        StateMachine().assert_transition(RequestState.RECEIVED, state)
        note = (
            f"{MARKED_UNRESOLVED_PREFIX}{who}: {why}. Reopened from {request_id}, which is "
            "kept unchanged with its quotation and history. Nothing is priced or sent "
            "automatically from a reopened request."
        )
        record = request.record.model_copy(update={"request_id": successor})
        saved = QuotationRequest(
            request_id=successor,
            state=state,
            record=record,
            client_address=request.client_address,
            manual_review_notes=(note,),
        )
        self._durable.save_request(saved)
        self._working.save_request(saved)
        self.requests[successor] = LiveRequest(
            request_id=successor,
            client_address=request.client_address,
            state=state,
            record=record,
            validation=request.validation,
            subject=request.subject,
            manual_review_notes=(note,),
        )
        self.audit.record(
            AuditEvent(
                request_id=successor,
                event=AuditEventType.MANUAL_REVIEW_ESCALATED,
                at=self._clock.now(),
                detail={
                    "notes": [note],
                    "reason": "marked_unresolved",
                    "by": who,
                    "reopened_from": request_id,
                },
            )
        )
        return self.requests[successor]

    def resolve_manual_review(self, request_id: str, *, by: str, note: str = "") -> LiveRequest:
        """An operator marked an eligible request complete."""
        return self._resolve(request_id, by=by, note=note)

    def _resolve(
        self,
        request_id: str,
        *,
        by: str,
        note: str,
        thread_id: str | None = None,
        reply_text: str | None = None,
    ) -> LiveRequest:
        from translog_quote.pipeline.audit import AuditEvent, AuditEventType
        from translog_quote.pipeline.state_machine import StateMachine

        request = self.requests.get(request_id)
        if request is None:
            raise LiveSequenceError(f"There is no request {request_id}.")
        who = by.strip()
        if not who:
            raise LiveSequenceError("A request can only be resolved by a named person.")
        if request.state is RequestState.RESOLVED:
            return request
        if request.awaiting_quotation_decision:
            raise LiveSequenceError("A pending quotation requires an approval decision.")
        if request.awaiting_clarification_approval:
            return self.close_clarification(request_id, by=who, note=note)
        previous = request.state
        machine = StateMachine()
        stored = self._working.get_request(request_id)
        if stored is None or not all(
            machine.can_transition(state, RequestState.RESOLVED)
            for state in (previous, stored.state)
        ):
            raise LiveSequenceError(f"{request_id} cannot be resolved in its current state.")
        machine.assert_transition(previous, RequestState.RESOLVED)
        machine.assert_transition(stored.state, RequestState.RESOLVED)
        now = self._clock.now()
        text = note.strip() or None
        self._working.save_request(
            stored.model_copy(
                update={
                    "state": RequestState.RESOLVED,
                    "resolved_by": who,
                    "resolved_at": now,
                    "resolution_note": text,
                    "final_reply_text": reply_text if thread_id else stored.final_reply_text,
                    # Resolving IS settling: the same instant starts the History window.
                    "settled_at": now,
                }
            )
        )
        try:
            bootstrap.commit_request(self._working, self._durable, request_id)
        except Exception:
            # Leave the working copy eligible for retry if the durable commit failed.
            self._working.save_request(stored)
            raise
        request.state = RequestState.RESOLVED
        request.awaiting_goods_type = False
        request.resolved_by = who
        request.resolved_at = now
        request.final_reply_text = reply_text if thread_id else stored.final_reply_text
        request.resolution_note = text
        request.settled_at = now
        self.audit.record(
            AuditEvent(
                request_id=request_id,
                event=(
                    AuditEventType.MANUAL_REPLY_DETECTED
                    if thread_id
                    else AuditEventType.MANUAL_REVIEW_RESOLVED
                ),
                at=now,
                detail={
                    "by": who,
                    "note": text or "",
                    **(
                        {
                            "thread_id": thread_id,
                            "mailbox_account": self.account.account_id
                            if self.account
                            else self._settings.gmail.test_address,
                        }
                        if thread_id
                        else {}
                    ),
                    "from": previous.value,
                    "to": RequestState.RESOLVED.value,
                },
            )
        )
        return request

    def send_manual_email(self, request_id: str, *, by: str, subject: str, body: str) -> None:
        """Send an operator-written email to the customer on a manual-review case.

        This is the human equivalent of the automated replies: it reuses the same
        account-scoped Gmail sink and the same thread correlation (``in_reply_to``
        the client's last message), so a multi-account run sends from the right
        mailbox and the reply lands in the customer's thread. The recipient is the
        request's known client address — never an operator-supplied one — so a
        manual email cannot be misdirected.

        It is deliberately inert on the workflow: the case stays in MANUAL_REVIEW,
        no quotation is approved, no rate search resumes, and nothing is resolved.
        A named operator is required; the recipient and message are validated; an
        exact repeat of the last manual email on this request is refused so a
        double-click or retry does not send twice. The send and its metadata are
        audited (operator, recipient, subject, length) — never the credentials.
        """
        from translog_quote.domain.email import OutboundMessage
        from translog_quote.pipeline.audit import AuditEvent, AuditEventType

        self._require_outbound()
        who = by.strip()
        if not who:
            raise LiveSequenceError("A manual email must be sent by a named person.")
        request = self.requests.get(request_id)
        if request is None:
            raise LiveSequenceError(f"There is no request {request_id}.")
        if request.state is not RequestState.MANUAL_REVIEW:
            raise LiveSequenceError(
                f"{request_id} is not in manual review; a manual email is only sent from there."
            )
        recipient = (request.client_address or "").strip()
        if "@" not in recipient:
            raise LiveSequenceError("This request has no valid customer address to email.")
        subject_text = subject.strip()
        body_text = body.strip()
        if not subject_text:
            raise LiveSequenceError("A manual email needs a subject.")
        if not body_text:
            raise LiveSequenceError("A manual email needs a message.")
        fingerprint = (recipient, subject_text, body_text)
        if request.last_manual_email == fingerprint:
            raise LiveSequenceError(
                "That same email was just sent to the customer; it was not sent again."
            )
        # The account-scoped sink and the client's thread: the same path the
        # automated replies use, so the right mailbox sends and the thread holds.
        from translog_quote.pipeline.outbound import deliver_once

        deliver_once(
            self._sink,
            self._durable,
            "manual",
            OutboundMessage(
                request_id=request_id,
                to_address=recipient,
                subject=subject_text,
                body_text=body_text,
                in_reply_to=request.last_message_id,
            ),
            operator=who,
        )
        request.last_manual_email = fingerprint
        self._remember_final_reply(request, body_text)
        bootstrap.commit_request(self._working, self._durable, request_id)
        self.audit.record(
            AuditEvent(
                request_id=request_id,
                event=AuditEventType.MANUAL_EMAIL_SENT,
                at=self._clock.now(),
                detail={
                    "by": who,
                    "to": recipient,
                    "subject": subject_text,
                    "chars": len(body_text),
                },
            )
        )

    def decide_goods_type(
        self, request_id: str, *, goods_type: str, by: str, confirm_general_cargo: bool = False
    ) -> None:
        """Record an operator's Goods Type pick for a held request.

        Takes the operator identity exactly the way ``decide`` does — a named
        person, no default. The label must be one the catalog offers (the
        configured general-cargo label is always a member); anything else is
        refused. The pick is persisted with a fingerprint of the record's cargo
        facts, so a later poll enqueues under it (auditing source=operator, by)
        and a restart applies it without asking again — unless the record has
        since changed, when it is discarded.

        General Cargo for cargo the client has declared dangerous goods ("DG",
        a UN number, "Class 9", "hazardous") is refused unless the operator
        confirms it explicitly (``confirm_general_cargo``): a DG shipment priced
        as General Cargo is the wrong product and the wrong price.
        """
        from translog_quote.domain.goods_type import (
            dangerous_goods_declared,
            operator_choice,
            record_fingerprint,
        )

        who = by.strip()
        if not who:
            raise LiveSequenceError("A goods-type decision must be made by a named person.")
        request = self.requests.get(request_id)
        if request is None:
            raise LiveSequenceError(f"There is no request {request_id}.")
        goods = self._settings.goods_type
        # The configured General Cargo label is always an allowable decision: it
        # is the proposed default an operator approves on a held request, even
        # when no catalog offers a second option (the review card's "Approve
        # General Cargo"). Any OTHER label must be one the catalog genuinely
        # offers — an unconfigured label is refused. A blank general-cargo label
        # is no label at all, so it never qualifies.
        approves_general_cargo = bool(goods.general_cargo_label.strip()) and (
            goods_type == goods.general_cargo_label
        )
        if not approves_general_cargo and goods_type not in operator_choice(
            goods.catalog, goods.general_cargo_label
        ):
            raise LiveSequenceError(
                f"{goods_type!r} is not a Goods Type an operator may pick for this desk."
            )
        record = request.record
        declared = dangerous_goods_declared(record.commodity, record.cargo_type)
        # General Cargo for cargo the available facts flag as special is refused
        # unless the operator confirms it explicitly: a client-declared
        # dangerous-goods wording, or a client-stated chemical. Neither proves the
        # cargo IS special (the operator may still judge General Cargo correct),
        # so this is a confirmation gate, not a silent approval — and it reads only
        # facts the client supplied, never a guess about the commodity. Picking a
        # NON-general-cargo label is unaffected; suitability of an arbitrary label
        # to a commodity is not validated here (see decide_goods_type docstring).
        if goods_type == goods.general_cargo_label and not confirm_general_cargo:
            if declared:
                raise LiveSequenceError(
                    "The client declared this cargo as dangerous goods "
                    f"({', '.join(declared)}). Pick a dangerous-goods Goods Type, or confirm "
                    "explicitly that General Cargo is correct."
                )
            if record.is_chemical is True:
                raise LiveSequenceError(
                    "The client stated this cargo is a chemical product. General Cargo may be "
                    "the wrong product and price; pick a suitable Goods Type, or confirm "
                    "explicitly that General Cargo is correct."
                )
        fingerprint = record_fingerprint(
            record.commodity or "", record.cargo_type, record.is_chemical
        )
        request.operator_goods_type = goods_type
        request.operator_goods_type_fingerprint = fingerprint
        request.operator_goods_type_by = who
        request.awaiting_goods_type = False
        self._persist_goods_type_pick(request_id, goods_type, fingerprint, who)

    def _persist_goods_type_pick(
        self, request_id: str, label: str, fingerprint: str, by: str
    ) -> None:
        """Write an operator's pick onto the stored request and commit it, so a
        restart applies it. Best-effort on a request the store never had."""
        stored = self._working.get_request(request_id)
        if stored is None:
            return
        self._working.save_request(
            stored.model_copy(
                update={
                    "operator_goods_type": label,
                    "operator_goods_type_fingerprint": fingerprint,
                    "operator_goods_type_by": by,
                }
            )
        )
        bootstrap.commit_request(self._working, self._durable, request_id)

    def decline_goods_type(self, request_id: str, *, by: str, note: str = "") -> None:
        """Decline the proposed Goods Type on a held request and hand it to a
        person: VALIDATED -> MANUAL_REVIEW, nothing searched and nothing emailed.

        The operator judged the proposed classification (General Cargo) unfit for
        this shipment and wants it reviewed. Takes a named operator exactly like
        ``decide_goods_type``; an unnamed one is refused, and so is a request that
        is not actually awaiting a Goods Type decision. The request keeps its
        cargo facts and is closed later through the existing manual-review
        workflow (``resolve_manual_review``). Any persisted pick is dropped so a
        restart does not re-apply it. Declining never queues a search and never
        emails the client."""
        who = by.strip()
        if not who:
            raise LiveSequenceError("A goods-type decision must be made by a named person.")
        request = self.requests.get(request_id)
        if request is None:
            raise LiveSequenceError(f"There is no request {request_id}.")
        if not request.awaiting_goods_type:
            raise LiveSequenceError(f"{request_id} is not awaiting a Goods Type decision.")
        label = self._settings.goods_type.general_cargo_label
        extra = note.strip()
        reason = f"Operator {who} declined the proposed Goods Type ({label}) for review."
        if extra:
            reason = f"{reason} {extra}"
        request.awaiting_goods_type = False
        if request.operator_goods_type is not None:
            request.operator_goods_type = None
            request.operator_goods_type_fingerprint = None
            request.operator_goods_type_by = None
            self._clear_goods_type_pick(request_id)
        # VALIDATED -> MANUAL_REVIEW, committed durably, nothing emailed — the
        # same hand-over the pipeline uses when a search must be judged by hand.
        self._hand_over_to_person(request, reason, {"by": who, "reason": "goods_type_declined"})

    def goods_type_hold_reason(self, request: LiveRequest) -> str | None:
        """A concise, reliable explanation of why this request is held for a
        Goods Type decision, for the review card — or ``None`` when none can be
        determined (the card then shows its generic message).

        Priority, per the agreed contract: a specific reason the holding rule
        gives (``hold_reasons`` — chemical stated, cargo type not plainly general,
        a special-handling word), else a catalog-limitation note when no approved
        suitable option is configured, else nothing. Derived only from facts the
        client supplied and the desk's own configuration — never a guess about
        the commodity."""
        from translog_quote.domain.goods_type import hold_reasons

        goods = self._settings.goods_type
        record = request.record
        reasons = hold_reasons(
            commodity=record.commodity or "",
            cargo_type=record.cargo_type,
            is_chemical=record.is_chemical,
            special_handling=goods.special_handling,
        )
        if reasons:
            return "; ".join(reasons)
        if not self.goods_type_hold_options():
            return "no verified, suitable Goods Type is currently configured for this shipment"
        return None

    def goods_type_hold_options(self) -> list[str]:
        """The Goods Type labels an operator may pick on a hold, or an empty list
        when there is no genuine choice (only the general-cargo label, or
        nothing at all). An empty list tells the desk to show the Goods Type
        confirmation card (approve the proposed General Cargo, or decline for
        review) rather than a one-item picker, so held cargo is never nudged into
        General Cargo by a lone option."""
        from translog_quote.domain.goods_type import operator_choice

        goods = self._settings.goods_type
        return list(operator_choice(goods.catalog, goods.general_cargo_label))

    @property
    def mailbox_address(self) -> str | None:
        """The Gmail address this session reads, so a failing poll can name the
        mailbox on the desk rather than a bare "reconnecting"."""
        if self.account is not None:
            return self.account.address
        return self._settings.gmail.test_address or None

    @property
    def webcargo_mode(self) -> WebCargoMode:
        """The configured provider mode, without exposing connection settings."""
        return self._settings.webcargo.mode

    @property
    def general_cargo_label(self) -> str:
        """The configured General Cargo label, so the hold card can tell when the
        operator is about to pick it for cargo the client declared dangerous."""
        return self._settings.goods_type.general_cargo_label

    def _clear_goods_type_pick(self, request_id: str) -> None:
        """Drop a persisted pick (a record change invalidated it), so it does not
        re-appear — and re-discard — after a restart."""
        stored = self._working.get_request(request_id)
        if stored is None or stored.operator_goods_type is None:
            return
        self._working.save_request(
            stored.model_copy(
                update={
                    "operator_goods_type": None,
                    "operator_goods_type_fingerprint": None,
                    "operator_goods_type_by": None,
                }
            )
        )
        bootstrap.commit_request(self._working, self._durable, request_id)

    def close(self) -> None:
        """Release the HTTP connections this session's collaborators hold.

        Each of the three keeps one pooled `httpx.Client` for its lifetime, so
        the sockets outlive any single call and want closing when the server
        does. Duck-typed on purpose: the stubs a test injects have no
        connections and no `close`, and the ports they satisfy describe the
        workflow rather than a lifecycle.
        """
        if self._engine is not None and self._fence is not None and self._fence.state == "clean":
            # §13.7 rule 4: what this release leaves behind. Never written over
            # an unlifted fence or an unacknowledged older change.
            from translog_quote.pipeline.conversation.fence import write_checkpoint

            try:
                write_checkpoint(
                    self._durable, by="system", audit_len=len(self.audit.events), clock=self._clock
                )
            except Exception:  # noqa: BLE001 - shutdown must not raise
                _log.warning("Could not record the conversation checkpoint on stop.")
        for collaborator in (self._source, self._sink, self._extractor):
            closer = getattr(collaborator, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:  # noqa: BLE001 - shutdown must not raise
                    _log.warning("A collaborator refused to close cleanly", exc_info=True)

    # ------------------------------------------------------------ internals --

    def _fetch(self, *, since: datetime.datetime | None = None) -> tuple[RawEmail, ...]:
        """Read the mailbox through this session's own source, built once.

        Every poll used to construct a new one. That was reasonable when a
        person pressed a button; on a timer it meant re-reading the OAuth token
        file from disk and buying a fresh access token — a round trip to
        Google's token endpoint ahead of the first Gmail call, every ten
        seconds, for the life of the process.

        Nothing about what is read changes: the same credential, the same
        query, the same ceiling. `sent_by_us` was already a callable precisely
        so a source could outlive the moment it was built, so a reused one
        still sees every message sent since.

        A failed build leaves the attribute unset rather than caching the
        failure, so the next poll tries again — one bad moment must not leave
        the session permanently unable to read mail.
        """
        if self._source is None:
            # No ``account`` keyword when single-account, so existing stubs of
            # this builder keep working; account-scoped only when there is one.
            if self.operations_mode:
                # Operations reads a date-bounded window oldest-first, so the
                # ceiling is the larger per-poll fetch budget, the overlap lets
                # the boundary be re-listed safely, and internal approval mail
                # never spends the client budget.
                _durable_quarantine = frozenset(
                    r.gmail_id for r in self._demonstration.quarantine_records
                )
                if self.account is None:
                    self._source = bootstrap.build_gmail_email_source(
                        self._settings,
                        max_results=self._settings.gmail.fetch_cap,
                        overlap_seconds=self._settings.demo.fetch_overlap_minutes * 60.0,
                        is_internal=self._is_internal,
                        sent_by_us=self._sent_provider_ids,
                        seen=self._seen_message,
                        get_budget=self._settings.gmail.fetch_get_budget,
                        quarantined_ids=_durable_quarantine,
                    )
                else:
                    self._source = bootstrap.build_gmail_email_source(
                        self._settings,
                        account=self.account,
                        max_results=self._settings.gmail.fetch_cap,
                        overlap_seconds=self._settings.demo.fetch_overlap_minutes * 60.0,
                        is_internal=self._is_internal,
                        sent_by_us=self._sent_provider_ids,
                        seen=self._seen_message,
                        get_budget=self._settings.gmail.fetch_get_budget,
                        quarantined_ids=_durable_quarantine,
                    )
            elif self.account is None:
                self._source = bootstrap.build_gmail_email_source(
                    self._settings,
                    max_results=MESSAGE_LIMIT,
                    is_internal=self._is_internal,
                    sent_by_us=self._sent_provider_ids,
                )
            else:
                self._source = bootstrap.build_gmail_email_source(
                    self._settings,
                    account=self.account,
                    max_results=MESSAGE_LIMIT,
                    is_internal=self._is_internal,
                    sent_by_us=self._sent_provider_ids,
                )
        if not self._held_restored:
            restore_held = getattr(self._source, "restore_held_replies", None)
            if callable(restore_held):
                restore_held(
                    {r.gmail_id: (r.message_id, r.internal_ts) for r in self._held.values()}
                )
            self._held_restored = True
        if not self._terminal_skips_restored:
            restore = getattr(self._source, "restore_terminal_skips", None)
            if callable(restore):
                restore(
                    {
                        gmail_id: (record.reason, record.internal_ts, record.first_seen)
                        for gmail_id, record in getattr(
                            self._demonstration, "terminal_skips", {}
                        ).items()
                    }
                )
            self._terminal_skips_restored = True
        return self._source.fetch_new(since=since)

    def _persist_terminal_skips(self) -> None:
        records = getattr(self._source, "terminal_skips", None)
        persist = getattr(self._demonstration, "record_terminal_skips", None)
        if isinstance(records, dict) and callable(persist):
            persist(
                tuple(
                    (gmail_id, reason, internal_at, first_seen)
                    for gmail_id, (reason, internal_at, first_seen) in records.items()
                )
            )

    @property
    def send_authorization_revoked(self) -> bool:
        """Whether Google refused this mailbox's send grant on the last send.

        Duck-typed like ``sent_provider_ids``: a sink that does not track it
        (the collecting sink, any stub) simply reports False.
        """
        return getattr(self._sink, "authorization_revoked", False) is True

    @property
    def needs_reauthorization(self) -> bool:
        """Whether a person must reconnect this mailbox: Google refused the read
        grant on the last poll, or the send grant on the last send."""
        return self.last_poll_error == "GmailAuthorizationRevoked" or (
            self.send_authorization_revoked
        )

    #: Backoff for a revoked grant: 10 minutes, doubling, never more than 2 hours.
    _AUTH_BACKOFF_FIRST = timedelta(minutes=10)
    _AUTH_BACKOFF_MAX = timedelta(hours=2)
    #: A message with no durable record this old is what "limited progress" means.
    _PIN_ALERT_AFTER = timedelta(hours=1)

    def authorization_backoff_active(self) -> bool:
        """Whether polling this mailbox should be skipped for now."""
        return self.auth_retry_at is not None and self._clock.now() < self.auth_retry_at

    def note_authorization_failure(self) -> None:
        """Back off after Google refused this mailbox's grant."""
        self.auth_failures += 1
        wait = min(
            self._AUTH_BACKOFF_FIRST * (2 ** (self.auth_failures - 1)), self._AUTH_BACKOFF_MAX
        )
        self.auth_retry_at = self._clock.now() + wait

    def clear_authorization_failure(self) -> None:
        self.auth_failures = 0
        self.auth_retry_at = None

    @property
    def mailbox_health(self) -> str:
        """One word for the desk: healthy, auth_required, polling_failed, backlog
        (reading on, catching up) or limited_progress (something unrecorded is
        holding the checkpoint back)."""
        if self.needs_reauthorization:
            return "auth_required"
        if self.last_poll_error is not None:
            return "polling_failed"
        if self._scan_incomplete:
            return "backlog"
        pinned = self._oldest_pinned_at
        if pinned is not None and self._clock.now() - pinned > self._PIN_ALERT_AFTER:
            return "limited_progress"
        if self.unresolved_held_replies or self.held_ledger_degraded:
            return "limited_progress"
        return "healthy"

    def mark_reconnected(self) -> None:
        """A fresh credential was stored for this mailbox. Forget the refusals
        of the old one; the next poll or send proves the new one."""
        if hasattr(self._sink, "authorization_revoked"):
            self._sink.authorization_revoked = False
        if self.last_poll_error == "GmailAuthorizationRevoked":
            self.last_poll_error = None
        self.clear_authorization_failure()

    def _sent_provider_ids(self) -> Collection[str]:
        """Provider ids of everything this session has delivered.

        Empty for a sink that does not track them — the collecting sink used in
        tests, and any future one — so the filter simply does nothing rather
        than requiring every sink to implement it.
        """
        ids = getattr(self._sink, "sent_provider_ids", None)
        return ids if isinstance(ids, set | frozenset | tuple | list) else ()

    def _reply_is_deferred(self, message_id: str) -> bool:
        request_id = self._deferred_replies.get(message_id)
        request = self.requests.get(request_id) if request_id is not None else None
        return request is not None and request.awaiting_clarification_approval

    def _seen_message(self, message_id: str) -> bool:
        """Skip re-downloading settled messages and still-gated replies."""
        return (
            self.message_seen(message_id)
            or self._extra_seen(message_id)
            or self._reply_is_deferred(message_id)
            or message_id in self._held
        )

    def message_seen(self, message_id: str) -> bool:
        """Whether this session's durable store has already recorded a message.

        Used by cross-account dedup in MultiAccountSession so another session
        can check whether this one already processed a given message_id before
        routing it again from a different mailbox.
        """
        return message_id in self._routed or self._router.already_processed(message_id)

    def _extraction_held(self, message_id: str) -> bool:
        """Whether this message is inside its hold after a permanent refusal."""
        until = self._extraction_hold.get(message_id)
        if until is None:
            return False
        if self._clock.now() >= until:
            del self._extraction_hold[message_id]
            return False
        return True

    def _hold_after_extraction_failure(self, email: RawEmail, exc: ExtractionUnavailable) -> None:
        """Record one message's extraction failure without consuming it.

        A permanent refusal (a spent or rejected key) is held back from the model
        for `EXTRACTION_RETRY_AFTER`, so a poll every few seconds cannot turn one
        stuck message into a stream of paid or pointless calls. A transient one
        (a timeout, a 5xx the transport already retried) is simply tried again
        next poll, as before."""
        self._extraction_failed_this_poll = True
        if exc.permanent:
            self._extraction_hold[email.message_id] = self._clock.now() + EXTRACTION_RETRY_AFTER
        _log.warning(
            "Extraction unavailable for message %s (%s, retry %s): %s",
            email.message_id,
            "permanent" if exc.permanent else "transient",
            f"after {EXTRACTION_RETRY_AFTER}" if exc.permanent else "next poll",
            exc,
        )

    def _outbound_held(self, message_id: str) -> bool:
        """Whether this message is inside its hold after a failed automatic send."""
        until = self._outbound_hold.get(message_id)
        if until is None:
            return False
        if self._clock.now() >= until:
            del self._outbound_hold[message_id]
            return False
        return True

    def _hold_after_outbound_failure(self, email: RawEmail, exc: OutboundUnavailable) -> None:
        """Record one message's failed automatic send without consuming it.

        Held for `OUTBOUND_RETRY_AFTER` whatever the failure's kind: the message
        was already extracted, so handling it again pays for that extraction
        again. Unrecorded, so the watermark holds at it and a restart simply
        handles it once more."""
        self._outbound_hold[email.message_id] = self._clock.now() + OUTBOUND_RETRY_AFTER
        _log.warning(
            "Automatic client email not sent for message %s (%s, retry after %s): %s",
            email.message_id,
            "permanent" if exc.permanent else "transient",
            OUTBOUND_RETRY_AFTER,
            exc,
        )

    def _flush_intake_writes(self) -> None:
        for message_id, write in tuple(self._intake_writes.items()):
            write()
            del self._intake_writes[message_id]

    def _persist_ingested(self, email: RawEmail, write: Callable[[], None]) -> None:
        self._intake_writes[email.message_id] = write
        self._flush_intake_writes()

    def _commit_ingested(
        self,
        request_id: str,
        *,
        thread_only: bool = False,
        include: bool = False,
    ) -> None:
        if include:
            self._demonstration.include(request_id)
        commit = bootstrap.commit_thread if thread_only else bootstrap.commit_request
        commit(self._working, self._durable, request_id)

    def _can_apply_unsent_reply(self, email: RawEmail, request_id: str) -> bool:
        account = self.account
        if account is None or account.credential_source != "hosted" or not self.operations_mode:
            return False
        slot = account.account_id
        if not request_id.startswith(f"{slot}:"):
            return False
        selected = self._settings.demo.unsent_reply_recovery
        message_digest = sha256(email.message_id.encode()).hexdigest()
        if selected not in ("all", f"{slot}:{message_digest}"):
            return False
        request = self.requests[request_id]
        return (
            request_id in self._draft_snapshots
            and not blocks_automatic_delivery(request.manual_review_notes)
            and not request.clarification_delivery_uncertain
            and email.from_address.strip().casefold() == request.client_address.strip().casefold()
            and callable(getattr(self._durable, "apply_unsent_reply", None))
            and not self._durable.draft_claimed(request_id)
        )

    def _route(
        self,
        email: RawEmail,
        *,
        unsent_reply_to: str | None = None,
        resolved_to: str | None = None,
    ) -> None:
        facts_for = getattr(self._source, "facts_for", None)
        facts = facts_for(email.message_id) if callable(facts_for) else NO_FACTS
        routed = self._router.route(
            email, unsent_reply_to=unsent_reply_to, facts=facts, resolved_to=resolved_to
        )
        preference_changed = False
        if routed.reopened_from is not None and routed.reopened_from in self.requests:
            # The settled original shows that its customer wrote again; the
            # successor beside it is where a person handles the reply (G5).
            original = self.requests[routed.reopened_from]
            if email.message_id not in {m.message_id for m in original.late_messages}:
                original.late_messages.append(email)
        if (
            routed.outcome is not None
            and routed.outcome.reply_not_accepted
            and routed.request_id in self.requests
        ):
            # The client wrote again after the request stopped taking answers —
            # often a correction. Not extracted, but shown to the desk.
            late = self.requests[routed.request_id]
            if email.message_id not in {m.message_id for m in late.late_messages}:
                late.late_messages.append(email)
            if routed.updates_request:
                stored = self._working.get_request(routed.request_id)
                if stored is not None:
                    late.manual_review_notes = stored.manual_review_notes
            # Only the client's own words may set their speed-or-price
            # preference; a message from another address is shown, not obeyed.
            if email.from_address.strip().casefold() == late.client_address.strip().casefold():
                preference_changed = self._note_late_rate_preference(late, email)
        if routed.ignored and routed.request_id is not None:
            # Unrelated mail (bulk/automated sender, or a first-contact message
            # that stated no shipment detail). The router recorded it as seen;
            # settle that durably so the operations watermark advances past it
            # and it is never re-examined — but create no request and show
            # nothing. This is the whole "only Translog mail enters" guarantee.
            self._persist_ingested(
                email,
                partial(
                    self._commit_ingested,
                    routed.request_id,
                    thread_only=not (preference_changed or routed.updates_request),
                ),
            )
            return
        if routed.was_refused or routed.outcome is None or routed.request_id is None:
            # Nothing is recorded for this message, so it keeps the checkpoint where
            # it is. Remember why, without its content, so the hold can be explained.
            reason = (
                "ambiguous_correlation"
                if routed.needs_manual_review and routed.request_id is None
                else "refused_unrecorded"
            )
            self._unrecorded[email.message_id] = (self._checkpoint_time(email), reason)
            if reason == AMBIGUOUS_CORRELATION:
                self._hold_ambiguous(email, routed.candidates)
            return

        outcome = routed.outcome
        request = self.requests.get(routed.request_id) or LiveRequest(
            request_id=routed.request_id,
            client_address=email.from_address,
            state=outcome.state,
            record=outcome.record,
            validation=outcome.validation,
            enquiry=email,
        )
        request.state = outcome.state
        request.record = outcome.record
        request.validation = outcome.validation
        request.last_message_id = email.message_id
        request.latest_email = email
        request.stated_count = len(outcome.merge.changed) + request.stated_count
        request.clarification = outcome.clarification
        if outcome.escalation_notes:
            request.manual_review_notes = outcome.escalation_notes
        request.messages.append(email.message_id)

        if not request.subject:
            request.subject = email.subject
        if routed.is_reply:
            request.reply_received = True
            request.reply = email
            request.merged_fields = tuple(f.value for f in outcome.merge.changed)
            request.carried_fields = tuple(
                name
                for name in _RECORD_FIELDS
                if getattr(outcome.record, name) is not None and name not in request.merged_fields
            )

        self.requests[routed.request_id] = request
        self._note_rate_preference(request, email)

        if unsent_reply_to is not None:
            self._persist_ingested(email, partial(self._persist_unsent_reply, request))
        elif request.awaiting_clarification_approval:
            self._persist_draft(request, checkpoint_at=self._checkpoint_time(email))
        else:
            self._persist_ingested(
                email,
                partial(
                    self._commit_ingested,
                    request.request_id,
                    thread_only=outcome.state is RequestState.NEEDS_INFO,
                    include=True,
                ),
            )

    def _persist_unsent_reply(self, request: LiveRequest) -> None:
        request_id = request.request_id
        previous = self._draft_snapshots[request_id]
        stored = self._working.get_request(request_id)
        thread = next(t for t in self._working.all_threads() if t.request_id == request_id)
        assert stored is not None
        replacement = None
        if request.awaiting_clarification_approval:
            draft, round_number = self._router.draft_envelope(request_id)
            replacement = previous.model_copy(
                update={
                    "request": stored,
                    "thread": thread,
                    "draft": draft,
                    "round_number": round_number,
                }
            )
        apply = getattr(self._durable, "apply_unsent_reply", None)
        assert callable(apply)
        if not apply(previous, replacement, stored, thread):
            # Leave this write pending. A stale or claimed draft cannot advance
            # the watermark or reach pricing while this poll checkpoint fails.
            raise LiveSequenceError("The unsent draft changed before its reply could be saved.")
        if replacement is None:
            self._draft_snapshots.pop(request_id)
        else:
            self._draft_snapshots[request_id] = replacement

    def _note_rate_preference(self, request: LiveRequest, email: RawEmail) -> None:
        """Read the client's speed-or-price wording from this message and keep it.

        The latest message that states a preference wins; one that states none
        leaves the earlier reading alone. Written onto the stored request every
        turn because the workflow saves a fresh request each turn (which does not
        carry it) — without this a restart, or the next reply, would forget it.
        """
        stated = detect_rate_preference(email.subject, email.body_text)
        if stated is not None:
            request.rate_preference = stated
        if request.rate_preference is None:
            return
        stored = self._working.get_request(request.request_id)
        if stored is not None and stored.rate_preference is not request.rate_preference:
            self._working.save_request(
                stored.model_copy(update={"rate_preference": request.rate_preference})
            )

    def _note_late_rate_preference(self, request: LiveRequest, email: RawEmail) -> bool:
        """A speed-or-price preference in a late (not extracted) client message.

        Read with the same deterministic detector and saved like any other, so
        it is on record and survives a restart. If the approval card is already
        up, it is surfaced as ``late_preference`` for the operator — the
        preselected option and the packet are left exactly as they were, and
        nothing is sent. Before the card exists (search still running), it
        simply becomes the preference the card will be built with. After a
        decision it changes nothing.
        """
        if request.decision is not None:
            return False
        stated = detect_rate_preference(email.subject, email.body_text)
        if stated is None:
            return False
        request.rate_preference = stated
        if request.packet is not None:
            request.late_preference = stated
        stored = self._working.get_request(request.request_id)
        if stored is not None and stored.rate_preference is not stated:
            self._working.save_request(stored.model_copy(update={"rate_preference": stated}))
            return True
        return False

    def _search_rates_for_validated(self) -> None:
        """Advance rate search for any request that has just validated.

        Not a gate and not a send: filtering and ranking are deterministic and
        the gate is the next step, and it is a person's. *How* the candidate
        rates are obtained depends on the configured provider:

        - demo / mock: searched synchronously in-process, exactly as before —
          simulated rates, disclosed as such.
        - browser: the real WebCargo search runs only inside the browser
          worker, so this session enqueues a job on the shared queue and polls
          it across successive calls. It never builds a browser provider itself
          (that owns the one authenticated session) and never falls back to
          simulated data — a browser-mode failure is reported, not papered over.
        """
        browser_mode = self._settings.webcargo.mode is WebCargoMode.BROWSER
        stage = (
            None
            if browser_mode
            else RateSearchStage(
                provider=bootstrap.build_demo_rate_provider(),
                resolver=self._resolver,
                strategy=FASTEST_ELIGIBLE,
                audit=self.audit,
                clock=self._clock,
            )
        )
        for request in self.requests.values():
            if request.rates is not None or request.state is not RequestState.VALIDATED:
                continue
            if request.rate_job_id is None and (
                blocks_automatic_delivery(request.manual_review_notes)
                or request.request_id in self._review_pending
            ):
                # An employee may already have priced it, or its conversation
                # has not been read yet this poll (G17): no new search.
                continue
            stored = self._working.get_request(request.request_id)
            if stored is not None and stored.unresolved_conflicts:
                request.rate_failure = "Shipment details conflict and require confirmation."
                continue
            # AMB-8: the search runs for the client's stated shipment date.
            # VR-12 makes that date required to validate, so a VALIDATED
            # request has one — the guard is defensive, not expected to fire,
            # and it fails loudly rather than inventing a date.
            if request.record.ship_date is None:
                request.rate_failure = (
                    "No shipment date on a validated request; a rate search "
                    "cannot run without the client's stated shipment date."
                )
                continue
            # VR-13, enforced where it matters: a past departure date must never
            # reach WebCargo. Extraction rolls a past date forward before merge,
            # so this catches only a record that predates that fix or a date that
            # has passed while the request waited. Loud, never a silent re-date.
            # Only before enqueue: a job already in flight is left to finish.
            # Not a dead end: the client is asked for a current date through the
            # ordinary, operator-approved clarification (VALIDATED -> NEEDS_INFO),
            # and the reply resumes the normal flow.
            today = self._clock.now().date()
            if request.rate_job_id is None and request.record.ship_date < today:
                self._draft_ship_date_clarification(request, request.record.ship_date)
                continue
            if stored is None:
                request.rate_failure = "Stored shipment state is unavailable."
                continue
            # Resolve the stated places before any enqueue. Pure, deterministic,
            # no I/O — safe in the web process. A place that cannot be resolved
            # to an airport without guessing becomes a client clarification, not
            # a search that would only fail worker-side. Only for requests not
            # yet enqueued; an in-flight job is polled by the browser path below,
            # and a job that FAILED on an unresolved place is recovered there
            # (Change 5).
            if request.rate_job_id is None and self._draft_location_clarification_if_unresolved(
                request
            ):
                continue
            # WebCargo-specific, so live browser mode only: the simulated
            # provider still prices a domestic lane in a local demo.
            if (
                browser_mode
                and request.rate_job_id is None
                and self._hand_over_if_domestic(request)
            ):
                continue
            if browser_mode:
                self._advance_browser_rate_search(request)
            else:
                assert stage is not None  # noqa: S101 - non-browser branch always builds one
                self._run_sync_rate_search(request, stage)

    def _run_sync_rate_search(self, request: LiveRequest, stage: RateSearchStage) -> None:
        """Search, filter and rank in-process for demo/mock. Unchanged behaviour."""
        try:
            outcome = stage.run(
                request.request_id,
                request.record,
                on_date=request.record.ship_date,  # type: ignore[arg-type]
                cargo_is_liquid=None,  # AMB-3: stated, never derived
            )
        except TranslogError as exc:
            # One request that cannot be priced is one request that cannot be
            # priced. Caught narrowly: `UnresolvedLocation` and its kin are one
            # enquiry's problem, and the state stays VALIDATED with `rates`
            # None so the next poll retries for free. Anything outside the
            # taxonomy is a defect and still escapes loudly.
            request.rate_failure = str(exc)
            _log.warning("Rate search failed for %s: %s", request.request_id, exc)
            return
        if self._late_rate_result(request, None):
            return
        self._apply_rate_outcome(request, outcome)

    def _advance_browser_rate_search(self, request: LiveRequest) -> None:
        """Enqueue (once) and then poll the queued WebCargo job for one request.

        Idempotent across polls: the first call submits and records the job id,
        every later call polls it. On completion the request is hydrated from
        the worker's own filtered/selected result — the domain selection is not
        re-run here. A failure is recorded on the request and never replaced by
        simulated data.
        """
        from redis.exceptions import RedisError

        if request.rate_job_id is None:
            # Decide the WebCargo Goods Type BEFORE enqueue: the reviewed General
            # Cargo rule, or an operator's persisted pick. If neither decides,
            # hold for an operator — never a silent default, and never the
            # client's free-text commodity typed into the controlled select.
            goods_type, source = self._resolve_goods_type(request)
            if goods_type is None:
                request.awaiting_goods_type = True  # held; the operator picks
                return
            request.awaiting_goods_type = False
            try:
                job = self._job_request_from_record(request, goods_type=goods_type)
            except (ContractViolation, ValueError) as exc:
                request.rate_failure = f"Could not build the rate-search request: {exc}"
                _log.warning("Rate-search request invalid for %s: %s", request.request_id, exc)
                return
            try:
                job_id, _created = enqueue_rate_search(job, self._settings)
            except AutomationPaused as exc:
                # Paused (by another instance) between this poll's gate and the
                # enqueue, or the flag turned unreadable: nothing was queued and
                # the request is unchanged. Not a failure of the request — the
                # first poll after the resume queues it.
                _log.info("Rate search for %s not queued: %s", request.request_id, exc)
                return
            except RedisError as exc:
                # The queue being down is transient: leave no job id, so the
                # next poll retries the enqueue rather than polling nothing.
                request.rate_failure = "the rate-search queue is unavailable; retry shortly"
                _log.warning("Could not enqueue rate search for %s: %s", request.request_id, exc)
                return
            self._emit_goods_type(
                request.request_id, goods_type, source, by=request.operator_goods_type_by
            )
            if request.restored:
                # This request came back from the store on startup and its rate
                # search is being re-run because the result was never persisted.
                # Audited once, so the trail shows the re-enqueue was a restart
                # recovery rather than fresh client work; then cleared.
                self._emit_rerun_after_restart(request.request_id)
                request.restored = False
            request.rate_job_id = job_id
            request.rate_failure = None
            return  # the first result arrives on a later poll

        try:
            status = fetch_job_status(request.rate_job_id, self._settings)
        except RedisError as exc:
            request.rate_failure = "the rate-search queue is unavailable; retry shortly"
            _log.warning("Could not read rate-search job for %s: %s", request.request_id, exc)
            return

        if status is None:
            # The job's result TTL lapsed (or it was never created). Forget it
            # so the next poll enqueues afresh rather than polling a ghost.
            request.rate_job_id = None
            return
        if status.state is JobState.COMPLETED and status.result is not None:
            outcome = self._outcome_from_job_result(request.request_id, status.result)
            job_id = request.rate_job_id
            # The in-process search (RateSearchStage) records these events
            # itself; the worker does not, so the timeline's "Rate search" and
            # "Rate selected" rows never completed for a live search. Recorded
            # here, once per job: a restart that re-applies the same cached job
            # result finds them already in the (durable) audit and adds nothing.
            self._emit_search_completed(request.request_id, outcome, job_id=job_id)
            if self._late_rate_result(request, job_id):
                return
            self._apply_rate_outcome(request, outcome)
            self._emit_rate_selected(request, job_id=job_id)
        elif status.state is JobState.FAILED:
            # A place that cannot be resolved to an airport without guessing is a
            # client clarification, not a seven-day dead end. Re-run the resolver
            # (pure, no I/O) on the record: if a stated place still cannot
            # resolve, draft the clarification and drop the failed job. A place
            # that DID resolve to a code (one the client wrote in brackets) can
            # still be refused by WebCargo itself; when the refusal names that
            # end's own code it is asked about the same way — a held draft the
            # operator approves or closes, never an automatic email. Any other
            # failure stays a visible search failure.
            record = request.record
            unresolved = self._unresolved_places(record) or self._places_refused_by_provider(
                record, status.error
            )
            if unresolved:
                request.rate_job_id = None
                self._draft_location_clarification(request, unresolved)
            else:
                # Fail loudly and stay failed: the failed job is retained under
                # its own TTL and is not auto re-enqueued, so a broken search
                # does not hammer the single browser worker on every poll. The
                # operator sees a plain message, not the raw exception class.
                # A failure that is a property of THIS request (the provider's
                # page did not behave for it, or refused a place we cannot tie
                # to either end) will fail the same way on every retry: it goes
                # to a person, resolvable from the desk, instead of sitting at
                # VALIDATED with no action (live 2026-10-24, DEL->BOM). Session,
                # login and timeout failures stay visible and are retried.
                if _is_request_failure(status.error):
                    plain = _plain_failure(status.error)
                    self._hand_over_to_person(
                        request,
                        f"The WebCargo search failed for this request: {plain} "
                        "Handed to a person; no client email was sent. If several "
                        "requests fail the same way, WebCargo's page may have changed: "
                        "check the worker before quoting by hand.",
                        {"reason": "rate_search_failed", "error": plain[:300]},
                    )
                else:
                    request.rate_failure = _plain_failure(status.error)
        else:
            # QUEUED / STARTED: in flight. Clear any stale failure so a job the
            # worker REQUEUED after a session loss (it briefly showed FAILED, and
            # is now QUEUED again) reads as pending, not failed — a request must
            # never keep a stale failure for a job that is back on the queue.
            request.rate_failure = None

    def _late_rate_result(self, request: LiveRequest, job_id: str | None) -> bool:
        """§11.9: a result for a request whose committed state has left
        VALIDATED (a person or a later decision settled it while the search
        ran) is recorded and never applied. The search events above are the
        record; the committed state is mirrored and the job is forgotten.

        The business status is read only while the conversation engine is
        on; with it ``off`` there is none and no ci:* key is read.
        """
        stored = self._working.get_request(request.request_id)
        if stored is None:
            return False
        # A stored pre-send state (an older store) was rewound to VALIDATED in
        # memory on restore and its card is being rebuilt: not late.
        committed = (
            RequestState.VALIDATED if stored.state in self._REDERIVE_STATES else stored.state
        )
        if rate_result_applies(committed, self._business_status(request.request_id)):
            return False
        _log.warning(
            "Late rate result for %s (job %s) not applied: request is %s",
            request.request_id,
            job_id,
            stored.state.value,
        )
        request.state = stored.state
        request.rate_job_id = None
        request.rate_failure = None
        return True

    def _apply_rate_outcome(self, request: LiveRequest, outcome: RateSearchOutcome) -> None:
        """Record a finished rate outcome and build the approval packet if any.

        A selection opens the human approval gate. A search that found nothing
        usable (``NO_ELIGIBLE_RATE``) splits on whether the provider returned any
        rows at all. Zero rows is a genuinely empty market: the client is sent a
        "no rates" notice and the request moves to ``CLOSED_NO_RATES`` — see
        ``_notify_no_rates`` for the send/persist ordering and its crash window.
        Rows that came back but were all excluded are not "no rates" — see
        ``_hand_over_returned_rates``.
        """
        request.rate_failure = None
        request.rates = outcome
        request.state = outcome.state
        if outcome.selection is not None:
            # Both options from the one search's eligible set — no second
            # search. The fastest is the same rate the search already selected
            # (same domain code, same candidates); the packet starts on the
            # option recommended from the client's wording, and the operator
            # may switch before approving.
            request.rate_options = rate_options(outcome.filtered.eligible)
            request.recommended_at_selection = None  # a new card: recompute, then freeze
            request.late_preference = None
            request.preference_at_selection = request.rate_preference
            recommended = request.recommended_option
            selection = outcome.selection
            if request.rate_options is not None:
                selection = request.rate_options.selection_for(recommended) or selection
                request.recommended_at_selection = recommended
            request.packet = ReviewPacket(
                request_id=request.request_id,
                record=request.record,
                validation=request.validation,
                clarification_sent=request.clarification_sent_by is not None,
                rates=outcome.filtered,
                selection=selection,
                options=request.rate_options,
                selected_option=recommended if request.rate_options is not None else None,
                client_preference=request.rate_preference,
            )
        elif outcome.state is RequestState.NO_ELIGIBLE_RATE:
            if outcome.returned == 0 and request.validation.warnings:
                self._hand_over_implausible_no_rates(request)
            elif outcome.returned == 0 and (days := self._days_beyond_horizon(request)):
                self._hand_over_no_rates(
                    request,
                    _beyond_horizon_note(request.record.ship_date, days),  # type: ignore[arg-type]
                    {"reason": "no_rates_beyond_search_horizon", "days_ahead": days},
                )
            elif outcome.returned == 0:
                self._hand_over_no_rates(
                    request,
                    "WebCargo returned no rates for this shipment. "
                    "Please contact the client manually.",
                    {"reason": "no_rates_returned"},
                )
            else:
                self._hand_over_returned_rates(request, outcome)

    def _hand_over_implausible_no_rates(self, request: LiveRequest) -> None:
        """No rates, but the cargo figures look implausible: a person decides.

        An empty result for cargo that cannot exist (300 kg in 5 cm boxes, a
        piece too big for any freighter door) may be the figures' fault, not
        the market's. Telling the client "unable to quote" would answer the
        wrong question, and no person would ever see the warning that explains
        it (live 2026-10-19: E8 and E13 were both closed that way). So the
        request goes VALIDATED -> MANUAL_REVIEW with a note, nothing is
        emailed, and the hand-over is committed durably exactly like
        ``_hand_over_returned_rates`` — a restart neither re-runs the search
        nor emails. Without a warning, an empty search is still a genuine
        "no rates" and ``_notify_no_rates`` runs as before.
        """
        self._hand_over_no_rates(
            request,
            IMPLAUSIBLE_NO_RATES_NOTE,
            {
                "reason": "no_rates_with_cargo_warning",
                "warnings": [issue.rule_id.value for issue in request.validation.warnings],
            },
        )

    def _days_beyond_horizon(self, request: LiveRequest) -> int:
        """How many days ahead the shipment date is, when that is beyond the
        WebCargo search horizon (``search_horizon_days``); ``0`` otherwise or
        when the check is off."""
        horizon = self._settings.webcargo.search_horizon_days
        ship_date = request.record.ship_date
        if horizon <= 0 or ship_date is None:
            return 0
        ahead = (ship_date - self._clock.now().date()).days
        return ahead if ahead > horizon else 0

    def _hand_over_no_rates(
        self, request: LiveRequest, note: str, detail: dict[str, object]
    ) -> None:
        """An empty search a person must judge (see ``_hand_over_to_person``)."""
        self._hand_over_to_person(request, note, {**detail, "returned": 0})

    def _hand_over_to_person(
        self, request: LiveRequest, note: str, detail: dict[str, object]
    ) -> None:
        """VALIDATED -> MANUAL_REVIEW with ``note``, nothing emailed, committed
        durably so a restart neither re-runs the search nor emails. The operator
        resolves it from the desk."""
        request.state = RequestState.MANUAL_REVIEW
        request.manual_review_notes = (note,)
        request.packet = None
        request.rate_job_id = None
        request.rate_failure = None

        from translog_quote.pipeline.audit import AuditEvent, AuditEventType

        self.audit.record(
            AuditEvent(
                request_id=request.request_id,
                event=AuditEventType.MANUAL_REVIEW_ESCALATED,
                at=self._clock.now(),
                detail={**detail, "notes": [note]},
            )
        )
        stored = self._working.get_request(request.request_id)
        if stored is not None:
            self._working.save_request(
                stored.model_copy(
                    update={"state": RequestState.MANUAL_REVIEW, "manual_review_notes": (note,)}
                )
            )
            bootstrap.commit_request(self._working, self._durable, request.request_id)

    def _hand_over_returned_rates(self, request: LiveRequest, outcome: RateSearchOutcome) -> None:
        """Rates came back, none is eligible: hand to a person, email nobody.

        Telling the client "we are unable to source a rate" would be untrue when
        the provider returned rates, and a filter or mapping gap would then reach
        the client as a thin market. The main case is door delivery: WebCargo's
        results do not state door capability, so every airport-to-airport rate is
        excluded for an unconfirmed door leg (``drop_service_mismatch`` runs last,
        so that exclusion means the rate was otherwise usable).

        The returned rates stay on the request for the operator to see; no
        approval packet is built, so nothing can be quoted from here. The
        request moves VALIDATED -> MANUAL_REVIEW (an existing edge) and is
        committed durably, so a restart neither re-runs the search nor emails.
        Rates are not part of the durable record, so a compact summary goes into
        the audit trail with the reason.
        """
        excluded = outcome.filtered.excluded
        door_leg_only = bool(excluded) and all(
            e.reason is ExclusionReason.SERVICE_NOT_AVAILABLE
            and e.rate.restrictions.serves_door_delivery is None
            for e in excluded
        )
        if door_leg_only:
            note = DOOR_LEG_NOTE
            reason = "door_leg_needs_manual_pricing"
        else:
            why = sorted({_EXCLUSION_WORDING[e.reason] for e in excluded})
            note = (
                f"WebCargo returned {outcome.returned} rate(s) but none could be used "
                f"automatically ({'; '.join(why) or 'no reason recorded'}). "
                "Handed to a person; no client email was sent."
            )
            reason = "returned_rates_all_excluded"

        request.state = RequestState.MANUAL_REVIEW
        request.manual_review_notes = (note,)
        request.packet = None

        from translog_quote.pipeline.audit import AuditEvent, AuditEventType

        self.audit.record(
            AuditEvent(
                request_id=request.request_id,
                event=AuditEventType.MANUAL_REVIEW_ESCALATED,
                at=self._clock.now(),
                detail={
                    "reason": reason,
                    "notes": [note],
                    "returned": outcome.returned,
                    "rates": [
                        {
                            "carrier": e.rate.carrier_name,
                            "total": None
                            if e.rate.total_amount is None
                            else str(e.rate.total_amount),
                            "currency": e.rate.currency,
                            "excluded": e.reason.value,
                        }
                        for e in excluded
                    ],
                },
            )
        )
        stored = self._working.get_request(request.request_id)
        if stored is not None:
            # The note is persisted with the state, so after a restart the
            # Active hand-over still says why. The rates themselves are not.
            self._working.save_request(
                stored.model_copy(
                    update={
                        "state": RequestState.MANUAL_REVIEW,
                        "manual_review_notes": (note,),
                    }
                )
            )
            bootstrap.commit_request(self._working, self._durable, request.request_id)

    def _escalate_expired_followups(self) -> None:
        """Move any request past its 30-minute follow-up deadline to a person.

        The decision and the durable write live in the clarification workflow
        (``sweep_followup_deadlines``, driven through the router, against this
        session's own store and clock — so in a multi-account run each mailbox
        sweeps only its own requests). This mirrors each hand-over into the
        interface's view and commits it to the durable store, the same two-step
        the no-rates notice uses, so the escalation survives a restart and shows
        the operator why.
        """
        from translog_quote.pipeline.clarification_loop import FOLLOWUP_WINDOW_EXPIRED_NOTE

        for request_id in self._router.sweep_followup_deadlines():
            live = self.requests.get(request_id)
            if live is not None:
                live.state = RequestState.MANUAL_REVIEW
                live.clarification = None
                live.manual_review_notes = (FOLLOWUP_WINDOW_EXPIRED_NOTE,)
            bootstrap.commit_request(self._working, self._durable, request_id)

    def _notify_no_rates(self, request: LiveRequest) -> None:
        """Email the client that no rate could be sourced, and close the request.

        Scoped strictly to ``NO_ELIGIBLE_RATE`` (a search that ran and found
        nothing usable). Location-resolution failures, missing fields and
        conflicts never reach here — they are still handled by the clarification
        path before any search.

        Idempotency and the crash window (deliberate, documented):
        - In-memory: ``final_reply_sent`` / already-``CLOSED_NO_RATES`` stops a
          second send when the same finished job is re-applied on a later poll.
        - Across a restart: the durable delivery claim is written before Gmail
          is contacted. An accepted claim makes a replay finalize the request
          without resending; an uncertain pending claim holds for a person to
          check Gmail Sent instead of risking a duplicate.
        """
        self._require_outbound()
        if request.final_reply_sent or request.state is RequestState.CLOSED_NO_RATES:
            return
        if not request.client_address:
            # Nothing to send to: leave it at NO_ELIGIBLE_RATE (non-terminal) so
            # the healthcheck surfaces it for a person rather than closing it
            # as "client notified" when no client was.
            _log.warning(
                "No client address on %s; leaving at NO_ELIGIBLE_RATE without a notice.",
                request.request_id,
            )
            return
        notice = no_rates_message(
            request.record,
            reference=request.request_id,
            to_address=request.client_address,
            in_reply_to=request.last_message_id,
        )
        from translog_quote.pipeline.outbound import deliver_once

        deliver_once(self._sink, self._durable, "no_rates", notice)
        self._remember_final_reply(request, notice.body_text)
        request.final_reply_sent = True
        request.state = RequestState.CLOSED_NO_RATES
        self._emit_no_rates_notice(request.request_id)
        self._persist_closed_no_rates(request.request_id)

    def _remember_final_reply(self, request: LiveRequest, body: str) -> None:
        request.final_reply_text = body
        stored = self._working.get_request(request.request_id)
        if stored is not None:
            self._working.save_request(stored.model_copy(update={"final_reply_text": body}))

    def _emit_no_rates_notice(self, request_id: str) -> None:
        """Record that a "no eligible rate" notice was sent to the client."""
        from translog_quote.pipeline.audit import AuditEvent, AuditEventType

        self.audit.record(
            AuditEvent(
                request_id=request_id,
                event=AuditEventType.NO_RATES_NOTICE_SENT,
                at=self._clock.now(),
                detail={},
            )
        )

    def _persist_closed_no_rates(self, request_id: str) -> None:
        """Commit ``CLOSED_NO_RATES`` to the durable store immediately after the
        notice is sent, so a restart does not re-run the search and re-notify."""
        stored = self._working.get_request(request_id)
        if stored is None:
            return
        # The close is the settle: stamp when, so the History window that the
        # dashboard measures from it survives a restart (see `_mark_settled`).
        now = self._clock.now()
        self._working.save_request(
            stored.model_copy(update={"state": RequestState.CLOSED_NO_RATES, "settled_at": now})
        )
        bootstrap.commit_request(self._working, self._durable, request_id)
        live = self.requests.get(request_id)
        if live is not None and live.settled_at is None:
            live.settled_at = now

    def _unresolved_places(self, record: ShipmentRecord) -> tuple[UnresolvedPlace, ...]:
        """The stated origin/destination the resolver cannot turn into an airport
        code without guessing. Pure and deterministic — ``resolve`` does no I/O,
        so this is safe in the web process."""
        places: list[UnresolvedPlace] = []
        codes: list[str | None] = []
        for field_name, stated in (
            (FieldName.ORIGIN, record.origin),
            (FieldName.DESTINATION, record.destination),
        ):
            if not stated:
                continue
            try:
                codes.append(self._resolver.resolve(stated).code)
            except UnresolvedLocation:
                places.append(UnresolvedPlace(field=field_name, stated=stated))
        # Both ends resolve to one airport ("Mumbai" to "BOM"): there is no
        # flight to price, and searching would waste a worker run on a refusal
        # or, worse, return something. Asked about, never searched.
        # Both ends are cleared and asked, because either one may be the slip.
        if (
            len(codes) == 2
            and codes[0] is not None
            and codes[0] == codes[1]
            and record.origin
            and record.destination
        ):
            places.extend(
                UnresolvedPlace(field=name, stated=stated, same_as_other_end=True)
                for name, stated in (
                    (FieldName.ORIGIN, record.origin),
                    (FieldName.DESTINATION, record.destination),
                )
            )
        return tuple(places)

    def _places_refused_by_provider(
        self, record: ShipmentRecord, error: str | None
    ) -> tuple[UnresolvedPlace, ...]:
        """The stated place(s) WebCargo itself refused, read from a failed job.

        The resolver trusts a code the client wrote in brackets, so "Atlantis
        International (XYZ)" resolves to XYZ locally and only WebCargo can say
        no such place exists (live 2026-10-24: the request then sat at VALIDATED
        with a failure and no way to move it). The worker's refusal names the
        code it queried (``pages._fill_location``); the end whose resolved code
        is that one is asked about through the ordinary, operator-approved
        location clarification. Exact match on our own resolved code only — a
        failure that names neither end stays a visible search failure.
        """
        if not error or "UnresolvedLocation" not in error:
            return ()
        places: list[UnresolvedPlace] = []
        for field_name, stated in (
            (FieldName.ORIGIN, record.origin),
            (FieldName.DESTINATION, record.destination),
        ):
            if not stated:
                continue
            try:
                code = self._resolver.resolve(stated).code
            except UnresolvedLocation:
                continue
            if f"location suggestion for {code!r}" in error:
                places.append(UnresolvedPlace(field=field_name, stated=stated))
        return tuple(places)

    def _hand_over_if_domestic(self, request: LiveRequest) -> bool:
        """Hand a domestic Indian lane to a person before any search. Returns
        ``True`` when it did, so the caller does not enqueue."""
        record = request.record
        if not record.origin or not record.destination:
            return False
        try:
            origin = self._resolver.resolve(record.origin).code
            destination = self._resolver.resolve(record.destination).code
        except UnresolvedLocation:
            return False
        if not is_domestic_india(origin, destination):
            return False
        self._hand_over_to_person(
            request,
            domestic_note(record.origin, record.destination),
            {"reason": "domestic_lane", "origin": origin, "destination": destination},
        )
        return True

    def _draft_location_clarification_if_unresolved(self, request: LiveRequest) -> bool:
        """Draft a location clarification when a stated place cannot be resolved.

        Returns ``True`` when a draft was created, so the caller does not
        enqueue. In simulated modes ``StatedLocationResolver`` does not raise for
        a nameable place, so nothing is found and this returns ``False`` —
        behaviour there is unchanged.
        """
        unresolved = self._unresolved_places(request.record)
        if not unresolved:
            return False
        self._draft_location_clarification(request, unresolved)
        return True

    def _draft_location_clarification(
        self, request: LiveRequest, unresolved: Sequence[UnresolvedPlace]
    ) -> None:
        """Register a held draft asking the client for the airport(s) and mirror
        the preserved record into the interface's own view, so the UI shows the
        request as awaiting clarification approval rather than as a rate failure.

        The draft is registered in the workflow's pending set (via the router),
        so the existing ``approve_clarification`` releases it unchanged.
        """
        draft = self._router.request_location_clarification(
            request.request_id,
            unresolved,
            to_address=request.client_address,
            subject=request.subject,
            in_reply_to=request.last_message_id or "",
        )
        # The working store now holds either the preserved record + NEEDS_INFO (a
        # fresh draft) or MANUAL_REVIEW (the clarification budget was spent);
        # mirror it either way so `request` matches what the reply will merge
        # against, or shows the hand-over.
        stored = self._working.get_request(request.request_id)
        if stored is not None:
            request.record = stored.record
            request.validation = validate_shipment(stored.record, today=self._clock.now().date())
            request.state = stored.state
        if draft is None:
            # Over-budget: the place never resolved, so the router handed the
            # request to a person rather than asking again. Surface the reason and
            # clear the pending/rate-search state so the desk sees a plain hold,
            # never a silent MANUAL_REVIEW.
            if request.state is RequestState.MANUAL_REVIEW:
                named = ", ".join(p.stated for p in unresolved) or "the stated place"
                request.manual_review_notes = (
                    f"The place(s) {named} could not be resolved to an airport "
                    "after repeated clarification. Handed to a person.",
                )
                request.clarification = None
                request.rate_failure = None
                request.rate_job_id = None
            return
        request.clarification = draft
        request.rate_failure = None
        request.rate_job_id = None
        self._persist_draft(request)

    def _draft_ship_date_clarification(self, request: LiveRequest, stated: datetime.date) -> None:
        """Ask the client for a current shipment date instead of refusing the
        rate search forever, and mirror the result into the interface's view.

        The draft is registered in the workflow's pending set (via the router),
        so the existing ``approve_clarification`` releases it — nothing is sent
        until a person approves. Idempotent across polls (the pending draft is
        returned), and after a restart the durable VALIDATED record re-derives
        the same draft rather than sending anything. If the clarification budget
        is spent the workflow hands the request to a person instead; that
        hand-over is committed so it survives a restart."""
        if self._working.get_request(request.request_id) is None:
            # Nothing to clarify against (a committed request always has its
            # thread, which is how the working store is seeded — so this is not
            # expected). Keep the previous visible refusal rather than raise and
            # abort every poll.
            request.rate_failure = (
                f"The shipment date {stated.isoformat()} is in the past; a rate search "
                "will not run for a past date. Confirm a current shipment date with "
                "the client."
            )
            return
        draft = self._router.request_ship_date_clarification(
            request.request_id,
            stated,
            to_address=request.client_address,
            subject=request.subject,
            in_reply_to=request.last_message_id or "",
        )
        stored = self._working.get_request(request.request_id)
        if stored is not None:
            request.record = stored.record
            request.validation = validate_shipment(stored.record, today=self._clock.now().date())
            request.state = stored.state
        request.rate_failure = None
        request.rate_job_id = None
        if draft is None:
            if request.state is RequestState.MANUAL_REVIEW:
                request.clarification = None
                if stored is not None:
                    request.manual_review_notes = stored.manual_review_notes
                bootstrap.commit_request(self._working, self._durable, request.request_id)
            return
        request.clarification = draft
        self._persist_draft(request)

    def _resolve_goods_type(self, request: LiveRequest) -> tuple[str | None, str | None]:
        """The Goods Type to search under, and its source, or ``(None, None)`` to
        hold for an operator.

        A persisted operator pick wins while its fingerprint still matches the
        record's cargo facts; if the record has since changed the pick is
        discarded (audited) and the rule re-decides. Otherwise the reviewed
        General Cargo rule decides, or holds. Pure/deterministic — no I/O.
        """
        from translog_quote.domain.goods_type import (
            decide_goods_type,
            record_fingerprint,
        )

        record = request.record
        commodity = record.commodity or ""
        fingerprint = record_fingerprint(commodity, record.cargo_type, record.is_chemical)
        if request.operator_goods_type is not None:
            if request.operator_goods_type_fingerprint == fingerprint:
                return request.operator_goods_type, "operator"
            # The record changed since the operator picked: discard, re-hold.
            self._emit_goods_type(request.request_id, request.operator_goods_type, "discarded")
            request.operator_goods_type = None
            request.operator_goods_type_fingerprint = None
            request.operator_goods_type_by = None
            self._clear_goods_type_pick(request.request_id)  # so it does not re-fire on restart
        goods = self._settings.goods_type
        decision = decide_goods_type(
            commodity=commodity,
            cargo_type=record.cargo_type,
            is_chemical=record.is_chemical,
            general_cargo_label=goods.general_cargo_label,
            special_handling=goods.special_handling,
        )
        # A held decision always holds for an operator — it is never auto-resolved
        # to the general-cargo label just because that is the only catalog entry.
        # Automatic General Cargo is reserved for the explicit rule above (eligible,
        # non-hazardous, is_chemical is False, no special-handling word); anything
        # the rule holds (special handling, dangerous, chemical, ambiguous) must be
        # confirmed by a person, never silently searched as General Cargo.
        return decision.goods_type, decision.source

    def _emit_goods_type(
        self, request_id: str, goods_type: str, source: str | None, *, by: str | None = None
    ) -> None:
        """Record which Goods Type was chosen, by rule or operator, and by whom."""
        from translog_quote.pipeline.audit import AuditEvent, AuditEventType

        detail: dict[str, object] = {"goods_type": goods_type, "source": source}
        if by:
            detail["by"] = by
        self.audit.record(
            AuditEvent(
                request_id=request_id,
                event=AuditEventType.GOODS_TYPE_DECIDED,
                at=self._clock.now(),
                detail=detail,
            )
        )

    def _job_event_recorded(self, request_id: str, event: object, job_id: str | None) -> bool:
        """Whether ``event`` was already recorded for this request's job."""
        return any(
            recorded.request_id == request_id
            and recorded.event is event
            and recorded.detail.get("job_id") == job_id
            for recorded in self.audit.events
        )

    def _emit_search_completed(
        self, request_id: str, outcome: RateSearchOutcome, *, job_id: str | None
    ) -> None:
        """The search-completion events for a worker result, as RateSearchStage
        records them for an in-process search — fetched, normalised, filtered and
        the resulting state — each tagged with the job, recorded once per job.

        Only for a COMPLETED job: a failed search fetched nothing and records
        nothing here (its failure is reported on the request)."""
        from translog_quote.pipeline.audit import AuditEvent, AuditEventType

        if self._job_event_recorded(request_id, AuditEventType.RATES_FETCHED, job_id):
            return
        at = self._clock.now()
        for event, detail in (
            (
                AuditEventType.RATES_FETCHED,
                {"adapter": outcome.adapter_id, "returned": outcome.returned},
            ),
            (AuditEventType.RATES_NORMALIZED, {"count": outcome.returned}),
            (
                AuditEventType.RATES_FILTERED,
                {
                    "eligible": len(outcome.filtered.eligible),
                    "excluded": [
                        {"carrier": e.rate.carrier_code, "reason": e.reason.value}
                        for e in outcome.filtered.excluded
                    ],
                },
            ),
            (
                AuditEventType.STATE_CHANGED,
                {"from": RequestState.VALIDATED.value, "to": outcome.state.value},
            ),
        ):
            self.audit.record(
                AuditEvent(
                    request_id=request_id, event=event, at=at, detail={**detail, "job_id": job_id}
                )
            )

    def _emit_rate_selected(self, request: LiveRequest, *, job_id: str | None) -> None:
        """RATE_SELECTED for the rate the approval card was built on — only when a
        card was built. No selection (no rows, all excluded, handed to a person)
        records nothing: a selection is never claimed that did not happen."""
        from translog_quote.pipeline.audit import AuditEvent, AuditEventType

        packet = request.packet
        if packet is None or request.state is not RequestState.RATE_SELECTED:
            return
        if self._job_event_recorded(request.request_id, AuditEventType.RATE_SELECTED, job_id):
            return
        rate = packet.selection.rate
        self.audit.record(
            AuditEvent(
                request_id=request.request_id,
                event=AuditEventType.RATE_SELECTED,
                at=self._clock.now(),
                detail={
                    "carrier": rate.carrier_code,
                    "transit_hours": rate.transit.hours if rate.transit else None,
                    "reason": packet.selection.reason,
                    "rate_ref": rate.source_ref,
                    "option": packet.selected_option.value if packet.selected_option else None,
                    "job_id": job_id,
                },
            )
        )

    def _emit_rerun_after_restart(self, request_id: str) -> None:
        """Record that a restored request's rate search was re-run after a
        restart — the packet was never persisted, so the search re-derives it."""
        from translog_quote.pipeline.audit import AuditEvent, AuditEventType

        self.audit.record(
            AuditEvent(
                request_id=request_id,
                event=AuditEventType.RATE_SEARCH_RERUN_AFTER_RESTART,
                at=self._clock.now(),
                detail={},
            )
        )

    @staticmethod
    def _job_request_from_record(request: LiveRequest, *, goods_type: str) -> RateSearchJobRequest:
        """Build the queue request from a validated record's own fields.

        Every field is read from the canonical record — no invented value, and
        the shipment date is the client's own (AMB-8). The ``goods_type`` is the
        already-decided exact WebCargo label (never derived here). Missing any
        required field raises, which the caller turns into a reported failure
        rather than a queued job that the worker would only reject.
        """
        record = request.record
        origin = record.origin
        destination = record.destination
        weight = record.weight_kg
        dimensions = record.dimensions_in
        pieces = record.pcs
        commodity = record.commodity
        ship_date = record.ship_date
        if (
            not origin
            or not destination
            or weight is None
            or dimensions is None
            or pieces is None
            or not commodity
            or ship_date is None
        ):
            raise ContractViolation(
                "a validated record is missing a field required to search rates"
            )
        return RateSearchJobRequest(
            origin=origin,
            destination=destination,
            weight_kg=weight,
            dimensions_in=dimensions,
            pieces=pieces,
            search_date=ship_date,
            commodity=commodity,
            goods_type=goods_type,
            cargo_is_liquid=None,  # AMB-3: stated, never derived
            requires_door_delivery=record.delivery_type is DeliveryType.DOOR,
        )

    @staticmethod
    def _outcome_from_job_result(request_id: str, result: RateSearchJobResult) -> RateSearchOutcome:
        """Map a completed job result into the outcome the interface already renders.

        A pure re-shaping: the worker already filtered and selected with the
        same domain code, so this carries those results through unchanged — it
        does not re-run eligibility or fastest-eligible selection.
        """
        target = (
            RequestState.RATE_SELECTED
            if result.selection is not None
            else RequestState.NO_ELIGIBLE_RATE
        )
        return RateSearchOutcome(
            request_id=request_id,
            state=target,
            query=result.query,
            adapter_id=result.adapter_id,
            returned=result.returned,
            filtered=result.filtered,
            selection=result.selection,
            is_simulated=result.is_simulated,
            completeness=result.completeness,
        )

    def _ids_awaiting_clarification(self) -> dict[str, str]:
        """Message id -> the request holding an unsent draft, for each such request."""
        blocked = {
            message_id: request.request_id
            for request in self.requests.values()
            if request.awaiting_clarification_approval
            for message_id in request.messages
        }

        for child, original in self._router.followup_aliases.items():
            if original in blocked.values():
                for thread in self._working.all_threads():
                    if thread.request_id == child:
                        blocked.update(dict.fromkeys(thread.message_ids, original))
        return blocked

    @staticmethod
    def _blocked_request_for(email: RawEmail, blocked: dict[str, str]) -> str | None:
        """Which request, if any, this message answers and cannot yet advance.

        A cheap pre-check, and deliberately not a correlation decision: its only
        possible effect is to *defer*, never to merge. A wrong answer costs one
        retry on the next poll, which is why it is safe to read headers here
        while the real placement stays entirely with `CorrelationPolicy`.
        """
        from translog_quote.domain.conversation.intent import (
            MailIntent,
            quotation_intent,
            requests_new_quotation,
        )

        if not blocked or (
            quotation_intent(email.subject, email.body_text) is MailIntent.QUOTATION
            and requests_new_quotation(email.body_text)
        ):
            return None
        for candidate in (email.in_reply_to, *email.references, *email.conversation_message_ids):
            if candidate is not None and candidate in blocked:
                return blocked[candidate]
        return None

    def _awaiting_clarification(self, request_id: str | None) -> LiveRequest:
        """The draft to release, named rather than guessed.

        Falling back to "the only one" is safe and keeps a single-request
        demonstration working from a client that sends no id. Falling back to
        "the first one" is not, and was the defect: dictionary order is not a
        decision anybody made, and the consequence is a real email to a real
        client about the wrong shipment.
        """
        held = [r for r in self.requests.values() if r.awaiting_clarification_approval]
        if not held:
            raise LiveSequenceError("No clarification draft is awaiting approval.")

        if request_id is not None:
            for candidate in held:
                if candidate.request_id == request_id:
                    return candidate
            raise LiveSequenceError(f"{request_id} has no clarification awaiting approval.")

        if len(held) > 1:
            raise LiveSequenceError(
                "Several requests are awaiting clarification; the one to approve "
                "must be named. Open the request and approve it from there."
            )
        return held[0]

    def _persist_draft(
        self, request: LiveRequest, *, checkpoint_at: datetime.datetime | None = None
    ) -> None:
        request_id = request.request_id
        stored = self._working.get_request(request_id)
        assert stored is not None
        draft, round_number = self._router.draft_envelope(request_id)
        thread = next((t for t in self._working.all_threads() if t.request_id == request_id), None)
        previous = self._durable.get_request(request_id)
        previous_thread = next(
            (t for t in self._durable.all_threads() if t.request_id == request_id), None
        )
        self._draft_snapshots[request_id] = DraftSnapshot(
            request=stored,
            thread=thread,
            draft=draft,
            round_number=round_number,
            subject=request.subject,
            enquiry=request.enquiry,
            checkpoint_at=checkpoint_at,
            previous_state=previous.state if previous is not None else None,
            previous_message_ids=previous_thread.message_ids if previous_thread else (),
        )
        self._drafts_to_save.add(request_id)
        self._save_draft(request_id)

    def _save_draft(self, request_id: str) -> None:
        snapshot = self._draft_snapshots[request_id]
        self._durable.save_draft(snapshot)
        if snapshot.checkpoint_at is not None:
            self._demonstration.include(request_id)
        self._drafts_to_save.discard(request_id)

    def _claim_draft(self, request: LiveRequest, *, sends: bool = True) -> None:
        self._flush_intake_writes()
        request_id = request.request_id
        if request_id in self._drafts_to_save:
            self._save_draft(request_id)
        if request.clarification_delivery_uncertain:
            raise LiveSequenceError("Check Gmail Sent before retrying this clarification.")
        # Mark the attempt before contacting Gmail. An exception from the claim
        # can mean Redis accepted it but its response was lost.
        business = self._business_status(request_id) if sends else None
        if business is not None and business in CLOSED_STATUSES:
            # §13.7: a business-closed request's draft is never sent. A
            # person reverses or overrides the status first. Closing the
            # draft (nothing sent) agrees with the closed status and stays open.
            request.clarification_delivery_uncertain = False
            raise LiveSequenceError(
                "This conversation is closed by a recorded decision. Reverse or "
                "override it before acting on the draft."
            )
        if not self._durable.claim_draft(self._draft_snapshots[request_id]):
            raise LiveSequenceError(
                "This clarification was already acted on or changed. Refresh the request."
            )

    def _finalize_draft(self, request: LiveRequest) -> None:
        self._drafts_to_finish.add(request.request_id)
        self._finish_draft(request.request_id)

    def _finish_draft(self, request_id: str) -> None:
        stored = self._working.get_request(request_id)
        assert stored is not None
        self._durable.finish_draft(stored, self._draft_snapshots[request_id].thread)
        self._draft_snapshots.pop(request_id)
        self._drafts_to_finish.discard(request_id)
        self.requests[request_id].clarification_delivery_uncertain = False

    def _flush_drafts(self) -> None:
        for request_id in tuple(self._drafts_to_save):
            self._save_draft(request_id)
        for request_id in tuple(self._drafts_to_finish):
            self._finish_draft(request_id)

    def _restore_drafts(self, threads: dict[str, Thread]) -> None:
        for snapshot in self._durable.all_drafts():
            request_id = snapshot.request.request_id
            if not self.operations_mode and not self.in_demonstration(request_id):
                continue
            committed = self._durable.get_request(request_id)
            committed_thread = threads.get(request_id)
            if committed is not None and (
                committed.state != snapshot.previous_state
                or (committed_thread.message_ids if committed_thread else ())
                != snapshot.previous_message_ids
            ):
                # An older release may have handled this draft from Gmail before
                # upgrading again. Its committed decision wins over the sidecar.
                if committed_thread is None or (
                    committed_thread.message_ids == snapshot.previous_message_ids
                    and committed.state in {RequestState.CLARIFICATION_SENT, RequestState.RESOLVED}
                ):
                    # The file adapter can have written the decision before its thread.
                    committed_thread = snapshot.thread
                self._durable.finish_draft(committed, committed_thread)
                if committed_thread is not None:
                    self._working.save_thread(committed_thread)
                continue
            self._working.save_request(snapshot.request)
            if snapshot.thread is not None:
                self._working.save_thread(snapshot.thread)
            self._router.restore_draft(request_id, snapshot.draft, snapshot.round_number)
            request = self._restored_request(snapshot.request, snapshot.thread)
            request.subject = snapshot.subject
            request.enquiry = snapshot.enquiry
            request.clarification = snapshot.draft.message
            request.clarification_delivery_uncertain = self._durable.draft_claimed(request_id)
            self.requests[request_id] = request
            self._draft_snapshots[request_id] = snapshot

    def _restore(self) -> None:
        """Rebuild the interface's view of requests an earlier session persisted.

        **Demonstration mode** restores only what this demonstration is
        following (``focuses``): a request from another demonstration is not
        active work, and putting it back in ``self.requests`` would make it so.

        **Operations mode** restores from the *store*, not ``demonstration.json``
        (whose ``request_ids`` a past restart may have reset to empty). Every
        persisted request comes back: non-terminal ones are active and advanced
        by the poll; terminal ones are history — shown, hidden by default, and
        never advanced. This is what recovers requests a deploy hid.

        Validation is recomputed rather than stored: it is a pure function of
        the record, so deriving it cannot disagree with the validator, whereas
        a stored copy could. The durable store is still seeded in full either
        way, so correlation and duplicate protection lose no history.
        """
        threads = {thread.request_id: thread for thread in self._durable.all_threads()}
        for stored in self._durable.all_requests():
            thread = threads.get(stored.request_id)
            if self.operations_mode or (
                thread is not None and self.in_demonstration(stored.request_id)
            ):
                self.requests[stored.request_id] = self._restored_request(stored, thread)
        self._restore_drafts(threads)

    #: Pre-send rate states whose in-memory packet is never persisted. A restart
    #: that finds one rewinds it to VALIDATED so the normal rate pass rebuilds a
    #: usable approval card through the ordinary goods-type/location checks —
    #: rather than surfacing an approval with no rates behind it.
    _REDERIVE_STATES = frozenset({RequestState.RATE_SELECTED, RequestState.PENDING_APPROVAL})

    def _restored_request(self, stored: QuotationRequest, thread: Thread | None) -> LiveRequest:
        """One persisted request as a fresh ``LiveRequest`` for this session.

        The store's furthest committed pre-send state is VALIDATED — a rate
        selection and its approval packet live only in memory — so a request
        found in a ``_REDERIVE_STATES`` state (defensively, e.g. an older store)
        is rewound to VALIDATED and its card re-derived by the next poll. Marked
        ``restored`` so a re-enqueue it triggers is audited as a post-restart
        re-run; ``history`` when terminal."""
        message_ids = list(thread.message_ids) if thread is not None else []
        state = RequestState.VALIDATED if stored.state in self._REDERIVE_STATES else stored.state
        return LiveRequest(
            request_id=stored.request_id,
            client_address=stored.client_address,
            state=state,
            record=stored.record,
            validation=validate_shipment(stored.record, today=self._clock.now().date()),
            last_message_id=message_ids[-1] if message_ids else None,
            reply_received=len(message_ids) > 1,
            messages=message_ids,
            clarification_sent_by="(an earlier session)"
            if state is not RequestState.NEEDS_INFO and state is not RequestState.RECEIVED
            else None,
            quotation_sent=stored.state is RequestState.QUOTATION_SENT,
            # An operator's goods-type pick survives the restart; the next poll
            # re-derives the decision (applying it while the fingerprint still
            # matches) or re-holds. The hold itself is never persisted.
            operator_goods_type=stored.operator_goods_type,
            operator_goods_type_fingerprint=stored.operator_goods_type_fingerprint,
            operator_goods_type_by=stored.operator_goods_type_by,
            # A persisted hand-over reason comes back with the request, so an
            # Active MANUAL_REVIEW card still explains itself after a restart.
            manual_review_notes=stored.manual_review_notes,
            resolved_by=stored.resolved_by,
            resolved_at=stored.resolved_at,
            final_reply_text=stored.final_reply_text,
            resolution_note=stored.resolution_note,
            # The client's speed-or-price wording survives the restart, so the
            # re-derived approval card recommends the same option as before.
            rate_preference=stored.rate_preference,
            # When it settled, if this build (or a later one) recorded it. A
            # terminal request from an older store has None and is treated by
            # the dashboard as settled long ago — hidden, not resurrected.
            settled_at=stored.settled_at,
            # MANUAL_REVIEW is terminal for *automation* but not settled work: a
            # person still owes it a decision. So it comes back as active/needs
            # attention, not collapsed under history like the truly-finished
            # terminal states (accepted, declined, no-eligible-rate, ...).
            history=stored.state in TERMINAL_STATES
            and stored.state is not RequestState.MANUAL_REVIEW,
            restored=True,
        )


def _already_paused(standing: PauseRecord | None) -> LiveSequenceError:
    if standing is None:
        return LiveSequenceError("Automation is already paused by another operator.")
    return LiveSequenceError(
        f"Automation is already paused by {standing.by} "
        f"(since {standing.at.isoformat(timespec='minutes')})."
    )


def _checked_note(note: str | None) -> str:
    """A note as it will be stored and sent: trimmed, plain text, or refused
    when longer than `NOTE_MAX_CHARS` — never shortened silently."""
    text = (note or "").replace("\r\n", "\n").strip()
    if len(text) > NOTE_MAX_CHARS:
        raise LiveSequenceError(
            f"A note can be at most {NOTE_MAX_CHARS} characters; this one is {len(text)}."
        )
    return text


def _checked_edited_body(text: str | None) -> str:
    """The client email as the approving person rewrote it: newlines folded,
    trimmed, refused when longer than `EDITED_BODY_MAX_CHARS` — never cut.
    ``None`` or blank means no rewrite: the standard text is sent."""
    body = (text or "").replace("\r\n", "\n").strip()
    if len(body) > EDITED_BODY_MAX_CHARS:
        raise LiveSequenceError(
            f"The edited email can be at most {EDITED_BODY_MAX_CHARS} characters; "
            f"this one is {len(body)}."
        )
    return body


_CLASS_PREFIX = re.compile(r"^[A-Za-z_][\w.]*: ")

#: Worker failures that belong to one request and recur on every retry.
_REQUEST_FAILURES = ("ContractViolation", "UnresolvedLocation")


def _is_request_failure(error: str | None) -> bool:
    """Whether a failed job's error is a property of the request, not of the
    worker's session or the network (those stay visible and are retried)."""
    return bool(error) and any(name in error for name in _REQUEST_FAILURES)  # type: ignore[operator]


def _plain_failure(error: str | None) -> str:
    """A rate failure as an operator should read it: the message without the
    leading exception-class name (e.g. 'PermanentFailure: WebCargo …' -> 'WebCargo
    …'). The raw class stays in the worker logs; the dashboard shows plain text.
    """
    if not error:
        return "the rate search failed"
    return _CLASS_PREFIX.sub("", error, count=1)


_RECORD_FIELDS: tuple[str, ...] = (
    "origin",
    "destination",
    "weight_kg",
    "dimensions_in",
    "commodity",
    "cargo_type",
    "is_chemical",
    "msds_attached",
    "pcs",
    "delivery_type",
    "delivery_address",
)


def _is_internal(email: RawEmail, *, company_domains: frozenset[str] = frozenset()) -> bool:
    """Skip our approval mail and senders on explicitly configured company domains.

    RawEmail carries a parsed sender address. Match the whole domain so a
    lookalike or an unconfigured subdomain cannot silently hide client mail.
    """
    domain = email.from_address.rpartition("@")[2].strip().casefold()
    return email.subject.strip().startswith(INTERNAL_SUBJECT_PREFIX) or bool(
        domain and domain in company_domains
    )


def build_live_session(settings: Settings) -> LiveSession | MultiAccountSession:
    """The session the server serves, or a readable refusal.

    Configuration is checked here so a misconfigured demo fails at start-up
    with a sentence a person can act on, rather than as a 500 in front of an
    audience.

    With ``gmail.accounts_dir`` unset this is a single :class:`LiveSession` over
    the one configured mailbox, exactly as before. With it set, it is a
    :class:`MultiAccountSession` owning one ``LiveSession`` per configured
    account and presenting them to the dashboard as one unified session.

    **Demonstration mode** starts a fresh demonstration as part of starting the
    server: the cutoff is *now*, so the mailbox's history is out of scope and
    the first thing this process handles is the enquiry sent after it came up.

    **Operations mode** does the opposite: a restart resumes. It does *not*
    start a demonstration (that stays an explicit operator action); non-terminal
    requests are restored from the store by ``LiveSession`` and the mail cutoff
    is the persisted watermark — seeded from ``operations_since`` the first time,
    which is required so a fresh deploy cannot silently default the cutoff to
    ``now`` and skip everything earlier.
    """
    if settings.openrouter.api_key is None:
        raise PermanentFailure("No OpenRouter API key. Set TRANSLOG_OPENROUTER__API_KEY in .env.")
    if not settings.gmail.approver_address:
        raise PermanentFailure(
            "No internal approver address. Set TRANSLOG_GMAIL__APPROVER_ADDRESS in .env."
        )

    session: LiveSession | MultiAccountSession
    if settings.gmail.accounts_dir is None:
        session = LiveSession(settings)
    else:
        from translog_quote.interface.web.multi_account_session import MultiAccountSession

        if settings.onboarding.configured:
            from translog_quote.interface.web.onboarding_store import build_onboarding_store

            onboarding_store = build_onboarding_store(settings)
            session = MultiAccountSession.build(
                settings, disabled=lambda: onboarding_store.disabled_slots(strict=True)
            )
        else:
            session = MultiAccountSession.build(settings)

    if session.operations_mode:
        session.resume_operations()
    else:
        session.start_demonstration()
    return session

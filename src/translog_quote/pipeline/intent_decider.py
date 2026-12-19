"""The intent seam in ``InboundRouter`` (plan §8.5).

The router reads intent in exactly three places: a new quotation inside a
thread, an operational follow-up, and a non-quotation first contact. Both
readings it needs, the ``MailIntent`` and "asks for a new quotation", come
from an :class:`IntentDecider`.

* :class:`LegacyIntentDecider` is the default everywhere, and what mode
  ``off`` means: it returns exactly ``quotation_intent`` and
  ``requests_new_quotation``, so routing is bit for bit what it was before
  M2-B. A table test over the fixture corpora proves it.
* :class:`CandidateIntentDecider` runs the M2-B engine: roles, observations,
  V1–V9 evidence, rules I1–I13, the automation policy. Nothing builds it
  outside tests. Activation (shadow in M5, then per category in M6) needs
  owner approval and the §18 evidence, which does not exist yet.

The candidate maps its decision onto the router's existing vocabulary, and only
ever in the safe direction. An exclusion below ``auto`` becomes a hold for a
person, never a silent drop. DEFER raises ``TransientFailure``, so the message
is not committed and is read again on the next poll.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol

from translog_quote.domain.conversation.decision import (
    EVIDENCE_SPAN_MAX,
    RULES_VERSIONS,
    EvidenceRef,
)
from translog_quote.domain.conversation.evidence import EvidenceReport, validate
from translog_quote.domain.conversation.intent import (
    MailIntent,
    quotation_intent,
    requests_new_quotation,
)
from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord, ModelOutcome
from translog_quote.domain.conversation.observation import (
    ConversationView,
    MessageView,
    Role,
    normalise_message_id,
)
from translog_quote.domain.conversation.policy import AutomationLevel, automation_level
from translog_quote.domain.conversation.roles import IdentityRegistry, MessageFacts, assign_role
from translog_quote.domain.conversation.rules import (
    Correlation,
    ExclusionCategory,
    IntentDecision,
    IntentInput,
    IntentKind,
    ModelStatus,
    decide,
)
from translog_quote.domain.conversation.text import current_text
from translog_quote.errors import ContractViolation, TransientFailure

_log = logging.getLogger("translog.pipeline.intent_decider")

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import date, datetime

    from translog_quote.domain.email import InboundFacts, RawEmail
    from translog_quote.domain.workflow import QuotationRequest
    from translog_quote.ports import ConversationObserver
    from translog_quote.ports.usage import UsageSource

_DOCUMENT_SUFFIXES = (".pdf", ".xlsx", ".xls", ".csv", ".doc", ".docx")


@dataclass(frozen=True, slots=True)
class IntentReading:
    intent: MailIntent
    new_quotation: bool
    #: The candidate engine's decision, for tests and (later) shadow records.
    decision: IntentDecision | None = None


class IntentDecider(Protocol):
    def read(
        self,
        email: RawEmail,
        *,
        subject: str,
        linked: QuotationRequest | None,
        correlated: bool,
        facts: InboundFacts,
    ) -> IntentReading: ...


class LegacyIntentDecider:
    """Today's regex reading, unchanged."""

    def read(
        self,
        email: RawEmail,
        *,
        subject: str,
        linked: QuotationRequest | None,
        correlated: bool,
        facts: InboundFacts,
    ) -> IntentReading:
        return IntentReading(
            intent=quotation_intent(subject, email.body_text),
            new_quotation=requests_new_quotation(email.body_text),
        )


@dataclass(frozen=True, slots=True)
class Inspection:
    decision: IntentDecision
    status: ModelStatus
    report: EvidenceReport | None


@dataclass
class CandidateIntentDecider:
    """The M2-B engine over the inbound message alone.

    Conversation reconstruction is M3, so the view holds one message: the case
    plan §7.3 already defines for a missing anchor. I8's "RFQ_DETAILS with two
    extracted fields" branch needs the extraction, which runs after routing;
    here it never fires, and such a message falls to review (I13).
    """

    observer: ConversationObserver
    registry: IdentityRegistry = field(default_factory=IdentityRegistry)
    activated: frozenset[ExclusionCategory] = frozenset()
    legacy: LegacyIntentDecider = field(default_factory=LegacyIntentDecider)

    def read(
        self,
        email: RawEmail,
        *,
        subject: str,
        linked: QuotationRequest | None,
        correlated: bool,
        facts: InboundFacts,
    ) -> IntentReading:
        legacy = self.legacy.read(
            email, subject=subject, linked=linked, correlated=correlated, facts=facts
        )
        decision = self.decide(
            email, subject=subject, linked=linked, correlated=correlated, facts=facts
        )
        return _map(decision, legacy, automation_level(decision, activated=self.activated))

    def decide(
        self,
        email: RawEmail,
        *,
        subject: str,
        linked: QuotationRequest | None,
        correlated: bool,
        facts: InboundFacts,
    ) -> IntentDecision:
        return self.inspect(
            email, subject=subject, linked=linked, correlated=correlated, facts=facts
        ).decision

    def inspect(
        self,
        email: RawEmail,
        *,
        subject: str,
        linked: QuotationRequest | None,
        correlated: bool,
        facts: InboundFacts,
    ) -> Inspection:
        """The decision with what it rested on, for a shadow record."""
        from translog_quote.pipeline.inbound import _is_automated_sender, is_shipment_status

        role = assign_role(
            MessageFacts(
                sender=email.from_address,
                labels=facts.labels,
                authentication_results=facts.authentication_results,
                desk_header=facts.desk_header,
                automated=facts.auto_submitted or _is_automated_sender(email),
            ),
            self.registry,
            enquiry_client=linked.client_address if linked is not None else None,
        )
        split = current_text(email.body_text)
        view = ConversationView(
            messages=(
                MessageView(
                    message_id=email.message_id,
                    role=role,
                    sent_at=email.received_at,
                    current_text=split.current,
                    context_text=split.quoted,
                    attachment_names=tuple(a.name for a in facts.attachments),
                    split_uncertain=split.split_uncertain,
                ),
            ),
            focus_message_ids=(email.message_id,),
            anchor_message_id=email.message_id,
        )
        regex = quotation_intent(subject, email.body_text)
        carrier = is_shipment_status(email.subject)
        status, report = ModelStatus.NOT_CALLED, None
        if not (carrier or role is Role.AUTOMATED):
            try:
                observed = self.observer.observe_conversation(view)
                status, report = ModelStatus.OK, validate(view, observed.observations)
            except ContractViolation:
                status = ModelStatus.CONTRACT_VIOLATION
            except TransientFailure:
                status = ModelStatus.UNAVAILABLE
        record = linked.record if linked is not None else None
        decision = decide(
            IntentInput(
                correlation=Correlation.LINKED if correlated else Correlation.NONE,
                focus_role=role,
                regex=regex,
                model=status,
                report=report,
                carrier_status=carrier,
                enquiry_lane=(
                    (record.origin, record.destination)
                    if record is not None and record.origin and record.destination
                    else None
                ),
                enquiry_commodity=record.commodity if record is not None else None,
                body_empty=not email.body_text.strip(),
                document_attachments=sum(
                    a.name.casefold().endswith(_DOCUMENT_SUFFIXES) for a in facts.attachments
                ),
                exclusion_support=frozenset(
                    {ExclusionCategory.OPERATIONAL} if regex is MailIntent.OPERATIONAL else ()
                ),
            )
        )
        return Inspection(decision, status, report)


def _map(decision: IntentDecision, legacy: IntentReading, level: AutomationLevel) -> IntentReading:
    kind = decision.kind
    if kind is IntentKind.DEFER:
        raise TransientFailure("Intent deferred: the message is read again next poll")
    if kind is IntentKind.LINK_FOLLOWUP or decision.rule == "I2":
        # I2 (robot mail, carrier status) is already decided deterministically
        # by the router, which also keeps a robot's reply on its thread.
        # A header link's content feeds the outcome engine (M3); routing as today.
        return IntentReading(legacy.intent, legacy.new_quotation, decision)
    if kind is IntentKind.NEW_ENQUIRY_IN_THREAD:
        return IntentReading(MailIntent.QUOTATION, True, decision)
    if kind is IntentKind.ADMIT_RFQ and level is AutomationLevel.AUTO:
        return IntentReading(MailIntent.QUOTATION, legacy.new_quotation, decision)
    if kind is IntentKind.EXCLUDE and level is AutomationLevel.AUTO:
        return IntentReading(MailIntent.OPERATIONAL, False, decision)
    # Review, suggested links, review admissions and unactivated exclusions
    # are all held for a person.
    return IntentReading(MailIntent.UNCERTAIN, False, decision)


@dataclass
class ShadowIntentDecider:
    """Regex decides; the candidate engine only watches (M5).

    ``read`` returns the live decider's reading unchanged, whatever the
    candidate does. The candidate runs only on what regex could not decide
    (``scope="uncertain"``), so the model is not called for mail that regex
    already settled. Every failure of the candidate, the meter or the record
    sink is swallowed: shadow can slow a message down, never change or lose it.
    """

    live: IntentDecider
    candidate: CandidateIntentDecider
    sink: Callable[[IntentShadowRecord], None]
    clock: Callable[[], datetime]
    meter: UsageSource | None = None
    max_model_calls_per_day: int = 0
    scope: Literal["uncertain", "all"] = "uncertain"
    _day: date | None = field(default=None, init=False, repr=False)
    _calls: int = field(default=0, init=False, repr=False)

    def read(
        self,
        email: RawEmail,
        *,
        subject: str,
        linked: QuotationRequest | None,
        correlated: bool,
        facts: InboundFacts,
    ) -> IntentReading:
        reading = self.live.read(
            email, subject=subject, linked=linked, correlated=correlated, facts=facts
        )
        if self.scope == "all" or reading.intent is MailIntent.UNCERTAIN:
            try:
                self._watch(email, reading, subject, linked, correlated, facts)
            except Exception as exc:
                # The class name only: never the message, a prompt or a traceback.
                _log.warning(
                    "intent shadow failed (%s); routing is unaffected", type(exc).__name__
                )
        return reading

    def _budget_left(self) -> bool:
        today = self.clock().date()
        if today != self._day:
            self._day, self._calls = today, 0
        return self._calls < self.max_model_calls_per_day

    def _watch(
        self,
        email: RawEmail,
        reading: IntentReading,
        subject: str,
        linked: QuotationRequest | None,
        correlated: bool,
        facts: InboundFacts,
    ) -> None:
        before = self.meter.snapshot() if self.meter is not None else None
        started = time.monotonic()
        outcome: ModelOutcome
        kind = rule = reason = ""
        evidence: tuple[EvidenceRef, ...] = ()
        if not self._budget_left():
            outcome = "budget_exhausted"
        else:
            self._calls += 1
            try:
                found = self.candidate.inspect(
                    email, subject=subject, linked=linked, correlated=correlated, facts=facts
                )
            except Exception as exc:
                outcome, reason = "error", type(exc).__name__
            else:
                outcome = found.status.value
                kind, rule = found.decision.kind.value, found.decision.rule
                reason = found.decision.reason or ""
                if found.report is not None:
                    evidence = tuple(
                        EvidenceRef(
                            message_id=normalise_message_id(c.observation.message_id),
                            kind=c.observation.kind.value,
                            span=c.observation.span[:EVIDENCE_SPAN_MAX],
                            source="intent_shadow",
                            reasons=c.reasons,
                        )
                        for c in found.report.valid
                    )
        used = self.meter.snapshot().since(before) if self.meter is not None and before else None
        self.sink(
            IntentShadowRecord(
                message_id=normalise_message_id(email.message_id),
                regex_intent=reading.intent.value,
                candidate_kind=kind,
                candidate_rule=rule,
                candidate_reason=reason,
                model_outcome=outcome,
                evidence=evidence,
                rules_version="+".join(RULES_VERSIONS),
                model_id=str(getattr(self.candidate.observer, "model_id", "")) or None,
                at=self.clock(),
                failure=(
                    "timeout"
                    if used and used.timeouts
                    else "rate_limited"
                    if used and used.throttled
                    else "other"
                    if used and used.failures
                    else ""
                ),
                model_calls=used.calls if used else 0,
                prompt_tokens=used.prompt_tokens if used else 0,
                completion_tokens=used.completion_tokens if used else 0,
                latency_ms=used.latency_ms
                if used and used.calls
                else round((time.monotonic() - started) * 1000),
            )
        )

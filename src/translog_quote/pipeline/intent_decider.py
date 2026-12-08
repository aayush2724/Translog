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

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from translog_quote.domain.conversation.evidence import validate
from translog_quote.domain.conversation.intent import (
    MailIntent,
    quotation_intent,
    requests_new_quotation,
)
from translog_quote.domain.conversation.observation import ConversationView, MessageView, Role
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

if TYPE_CHECKING:
    from translog_quote.domain.email import InboundFacts, RawEmail
    from translog_quote.domain.workflow import QuotationRequest
    from translog_quote.ports import ConversationObserver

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
        return decide(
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

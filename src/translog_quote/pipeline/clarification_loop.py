"""The clarification loop: one client message in, one decision out.

    RawEmail -> ExtractionPort -> ExtractionResult -> ExtractedFields
             -> merge into the existing ShipmentRecord
             -> validate
             -> identify what is still unresolved
             -> ask, finish, or hand to a person

Called once per inbound client message. It holds no loop of its own: a thread
that needs three rounds is three calls, which is what lets a real mailbox, a
fixture, or a test drive it identically.

The division this module exists to protect: **the model reports what the client
said; deterministic code decides whether that is enough.** No model is consulted
about completeness, and none can be — the only port this class calls is
`ExtractionPort.extract_shipment`, which takes text and returns fields.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from pydantic_core import to_jsonable_python

from translog_quote.domain.clarification import (
    UnresolvedAnalysis,
    UnresolvedField,
    UnresolvedReason,
    compose_clarification,
    identify_unresolved,
    location_question,
    past_ship_date_question,
)
from translog_quote.domain.clarification.pending import PendingDraft
from translog_quote.domain.clarification.questions import FIELD_LABELS
from translog_quote.domain.conversation.intent import current_message
from translog_quote.domain.email import OutboundMessage
from translog_quote.domain.extraction import (
    ExtractionResult,
    FieldStatus,
    resolve_ship_date,
    to_extracted_fields,
)
from translog_quote.domain.quotation import Approved
from translog_quote.domain.scope import (
    booking_markers,
    booking_note,
    sea_freight_markers,
    sea_freight_note,
)
from translog_quote.domain.shipment import (
    FieldName,
    RequestSource,
    ShipmentRecord,
    merge_shipment,
)
from translog_quote.domain.validation import validate_shipment
from translog_quote.domain.workflow import TRANSITIONS, QuotationRequest, RequestState
from translog_quote.errors import (
    ContractViolation,
    ExtractionUnavailable,
    IllegalTransition,
    OutboundUnavailable,
    PermanentFailure,
    TransientFailure,
)
from translog_quote.pipeline.audit import AuditEvent, AuditEventType
from translog_quote.pipeline.state_machine import StateMachine

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from translog_quote.domain.clarification import ClarificationMessage, UnresolvedPlace
    from translog_quote.domain.email import RawEmail
    from translog_quote.domain.shipment import MergeResult
    from translog_quote.domain.validation import ValidationResult
    from translog_quote.pipeline.audit import AuditSink
    from translog_quote.ports import ClockPort, EmailSink, ExtractionPort, StorePort

DEFAULT_MAX_ROUNDS = 3

#: Why a request was handed over when the client answered and said nothing the
#: record could take. Deterministic wording, like every other client-facing and
#: operator-facing sentence in this workflow: the model has no opinion to quote
#: here, because the whole point is that it reported nothing at all.
SILENT_REPLY_NOTE = (
    "The client replied to the clarification, but the reply stated nothing that "
    "answers it. Asking the same question again will not resolve it."
)

#: Operator-facing reason when a message could not be read into the extraction
#: contract at all — malformed model output, or an impossible value the contract
#: rejects (e.g. a non-positive weight or piece count). Deliberately generic and
#: carries no email content: the original message is preserved for the operator
#: to open, and the audit trail never copies the client's correspondence.
EXTRACTION_FAILED_NOTE = (
    "This message could not be read into a shipment: the extraction produced a "
    "malformed or invalid result. A person must review the original email."
)

#: The single client-facing notice sent when a message could not be read into a
#: shipment. Fixed wording — customer-facing copy is composed deterministically
#: and never written by a model, like every other outbound message. It does not
#: quote the client's own values back (we could not read them) and it invites a
#: corrected resend rather than promising a specific outcome.
FAILURE_NOTICE_SUBJECT = "Your quotation request"
FAILURE_NOTICE_BODY = (
    "Thank you for your enquiry.\n\n"
    "We were unable to process the shipment details in your message, so we could "
    "not prepare a quotation automatically. Our team has been notified and will "
    "review the enquiry.\n\n"
    "If any shipment details were entered incorrectly, please send a new "
    "quotation request with the corrected shipment details so that we can "
    "process it.\n\n"
    "Please do not reply to this email; send a new quotation request instead.\n\n"
    "Kind regards,\n"
    "Translog Express"
)

#: How long a request is held open after a client reply that answered nothing.
#: A single reminder goes out, and if nothing usable arrives inside this window
#: the request is handed to a person. Kept as a module constant, not a config
#: knob, because it is a business rule the stakeholder chose, like the wording.
FOLLOWUP_WINDOW = timedelta(minutes=30)

#: Operator-facing reason when the follow-up window lapses with no usable reply.
#: Deterministic, like every other hand-over note: the model reported nothing, so
#: there is nothing of its to quote.
FOLLOWUP_WINDOW_EXPIRED_NOTE = (
    "Client did not provide the required shipment details within the 30-minute response window."
)

#: The single follow-up sent after a non-answer. Fixed wording — customer-facing
#: copy is composed deterministically and never written by a model (BR: outbound
#: copy is reviewable and identical across runs).
FOLLOWUP_SUBJECT = "Your quotation request"
FOLLOWUP_BODY = (
    "Thank you for your response.\n\n"
    "We still need the requested shipment details to proceed with your "
    "quotation.\n\n"
    "Your request will remain open for the next 30 minutes. Please provide the "
    "remaining details within this time so we can continue processing your "
    "enquiry.\n\n"
    "Kind regards,\n"
    "Translog Express"
)


@dataclass(frozen=True, slots=True)
class TurnOutcome:
    """Everything one inbound message produced. Nothing hidden in the object."""

    request_id: str
    state: RequestState
    record: ShipmentRecord
    extraction: ExtractionResult
    merge: MergeResult
    validation: ValidationResult
    analysis: UnresolvedAnalysis
    clarification: ClarificationMessage | None
    round_number: int

    escalation_notes: tuple[str, ...] = ()
    """The model's own explanation of why a reply's answer could not be used,
    for each field that sent this request to manual review. Shown to the
    operator — an escalation nobody can see the reason for is just a stall."""

    is_non_enquiry: bool = False
    """This first-contact message stated no shipment detail at all, so it is not
    a quotation enquiry — unrelated mail that reached the mailbox. The caller
    records it as seen and creates no request: no clarification, no rate search,
    nothing on the dashboard. Never set for a reply (a reply belongs to a known
    thread) nor for a message that stated any field."""

    reply_not_accepted: bool = False
    """A client message arrived for a request that can no longer take a
    clarification answer (it is validated, quoted, closed or with a person). It
    was not extracted and changed nothing; the caller records it as seen so it
    is never re-read, and creates no request."""

    @property
    def is_complete(self) -> bool:
        return self.state is RequestState.VALIDATED

    @property
    def awaiting_approval(self) -> bool:
        """A draft exists and is waiting on a person. Nothing has been sent."""
        return self.clarification is not None and self.state is RequestState.NEEDS_INFO

    @property
    def asked_for_more(self) -> bool:
        """A clarification was drafted this turn — sent or not."""
        return self.clarification is not None

    @property
    def needs_a_person(self) -> bool:
        """Handed over to a person.

        A shipment blocked by an explicit client denial of a required field now
        *moves* to MANUAL_REVIEW (the EXTRACTED -> MANUAL_REVIEW edge), so the
        state alone tells the whole story; `is_stuck` is kept as a belt-and-braces
        check in case a caller inspects an analysis without applying the turn.
        """
        return self.state is RequestState.MANUAL_REVIEW or self.analysis.is_stuck


class ClarificationWorkflow:
    """Drives one request through as many clarification rounds as it needs."""

    def __init__(
        self,
        *,
        extractor: ExtractionPort,
        sink: EmailSink,
        store: StorePort,
        clock: ClockPort,
        audit: AuditSink | None = None,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
        place_check: Callable[[ShipmentRecord], Sequence[UnresolvedPlace]] | None = None,
    ) -> None:
        self._extractor = extractor
        self._sink = sink
        self._store = store
        self._clock = clock
        self._audit = audit
        # The stated origin/destination that cannot be resolved to an airport
        # without guessing. Optional: the caller that owns the airport resolver
        # supplies it, so a place the client must name more precisely is asked
        # in the SAME draft as anything else missing, not a round later.
        self._place_check = place_check
        self._machine = StateMachine()
        self._max_rounds = max_rounds
        self._rounds: dict[str, int] = {}
        self._pending: dict[str, PendingDraft] = {}

    # ------------------------------------------------------------------ api --

    def hold_for_intent_review(self, request_id: str, email: RawEmail) -> TurnOutcome:
        """Preserve stated facts for review without establishing quotation intent."""
        self._emit(request_id, AuditEventType.EMAIL_RECEIVED, {"message_id": email.message_id})
        record = self._blank(request_id)
        unreadable = False
        try:
            subject = None if (email.in_reply_to or email.references) else email.subject
            empty = self._extractor.extract_shipment(email.body_text, subject=subject)
        except ContractViolation:
            unreadable = True
            empty = ExtractionResult()
        except (TransientFailure, PermanentFailure) as exc:
            raise ExtractionUnavailable(
                str(exc), permanent=isinstance(exc, PermanentFailure)
            ) from exc
        if (
            not unreadable
            and not empty.fields_by_status(FieldStatus.STATED)
            and not empty.fields_by_status(FieldStatus.INVALID)
        ):
            return self._not_an_enquiry(request_id, record, empty)
        self._emit(
            request_id,
            AuditEventType.EXTRACTION_CALLED,
            {
                "stated_fields": len(empty.fields_by_status(FieldStatus.STATED)),
                "intent_review": True,
            },
        )
        record = merge_shipment(record, to_extracted_fields(empty)).record
        note = "Quotation intent or original conversation requires review; no shipment inferred."
        state = self._advance(request_id, RequestState.RECEIVED, RequestState.MANUAL_REVIEW)
        self._store.save_request(
            QuotationRequest(
                request_id=request_id,
                state=state,
                record=record,
                client_address=email.from_address,
                manual_review_notes=(note,),
            )
        )
        self._emit(
            request_id,
            AuditEventType.MANUAL_REVIEW_ESCALATED,
            {"notes": [note], "reason": "quotation_intent_uncertain"},
        )
        merge = merge_shipment(record, to_extracted_fields(empty))
        validation = self._validate(record)
        analysis = identify_unresolved(validation, empty, merge.conflicts)
        return TurnOutcome(
            request_id=request_id,
            state=state,
            record=record,
            extraction=empty,
            merge=merge,
            validation=validation,
            analysis=analysis,
            clarification=None,
            round_number=0,
            escalation_notes=(note,),
        )

    def hold_visible(
        self,
        request_id: str,
        email: RawEmail,
        *,
        note: str,
        reason: str,
        emit_received: bool = True,
    ) -> TurnOutcome:
        """Keep a message a person must read, without reading it with the model.

        For first contacts that may be genuine but cannot be processed
        automatically: an attachment that was not read, or a reply whose
        original is not in this mailbox. The request is created in
        ``MANUAL_REVIEW`` with no shipment facts, so nothing is priced, asked
        or sent from it. ``note`` must carry the intent-review phrase, so the
        desk lists it for review without counting it as a received enquiry
        until a person confirms it.
        """
        if emit_received:
            self._emit(request_id, AuditEventType.EMAIL_RECEIVED, {"message_id": email.message_id})
        record = self._blank(request_id)
        state = self._advance(request_id, RequestState.RECEIVED, RequestState.MANUAL_REVIEW)
        self._store.save_request(
            QuotationRequest(
                request_id=request_id,
                state=state,
                record=record,
                client_address=email.from_address,
                manual_review_notes=(note,),
            )
        )
        self._emit(
            request_id,
            AuditEventType.MANUAL_REVIEW_ESCALATED,
            {"notes": [note], "reason": reason},
        )
        return self._held_outcome(request_id, state, record, (note,))

    def open_successor(
        self, successor: str, original: QuotationRequest, email: RawEmail, *, note: str
    ) -> TurnOutcome:
        """Open a linked successor of a settled request for a person (G5).

        The original is not touched: its record, state and audit stay as they
        were. The successor copies the original's record (under its own id) and
        client, and starts in ``MANUAL_REVIEW``, which neither the poll nor the
        rate pass ever advances, so nothing is priced or sent from it.
        """
        self._emit(successor, AuditEventType.EMAIL_RECEIVED, {"message_id": email.message_id})
        record = original.record.model_copy(update={"request_id": successor})
        state = self._advance(successor, RequestState.RECEIVED, RequestState.MANUAL_REVIEW)
        self._store.save_request(
            QuotationRequest(
                request_id=successor,
                state=state,
                record=record,
                client_address=original.client_address,
                manual_review_notes=(note,),
            )
        )
        self._emit(
            successor,
            AuditEventType.MANUAL_REVIEW_ESCALATED,
            {
                "notes": [note],
                "reason": "customer_after_close",
                "reopened_from": original.request_id,
                "message_id": email.message_id,
            },
        )
        return self._held_outcome(successor, state, record, (note,))

    def note_after_close(self, request_id: str, email: RawEmail) -> TurnOutcome:
        """Record on a request that a message arrived which is shown, not read:
        a customer writing after closure, or an operational follow-up.

        Exactly what a reply to a settled request has always produced (no
        extraction, no transition, ``REPLY_NOT_ACCEPTED`` in its audit). The
        caller decides whether the message also opens a successor.
        """
        existing = self._store.get_request(request_id)
        if existing is None:
            raise IllegalTransition(f"There is no request {request_id}")
        self._emit(request_id, AuditEventType.EMAIL_RECEIVED, {"message_id": email.message_id})
        return self._reply_not_accepted(request_id, existing.record, existing.state)

    def unread_reply(self, request_id: str, email: RawEmail, *, note: str) -> TurnOutcome:
        """A reply on an open request that cannot be read automatically (for
        example an attachment with no message text).

        The model is not called and no clarification round is spent. Where the
        state machine allows it, the request is handed to a person
        (``MANUAL_REVIEW``). Otherwise, during approval for example, the request
        keeps its state and the note is saved on it, so the reply stays visible
        after a restart. Only a request that is waiting for the client's answer
        is handed over; a validated or quoted one keeps its state, as a text
        reply would. Either way, nothing is priced or sent because of it.
        """
        existing = self._store.get_request(request_id)
        if existing is None:
            raise IllegalTransition(f"There is no request {request_id}")
        self._emit(request_id, AuditEventType.EMAIL_RECEIVED, {"message_id": email.message_id})
        notes = existing.manual_review_notes
        notes = notes if note in notes else (*notes, note)
        if _accepts_client_reply(existing.state) and (
            RequestState.MANUAL_REVIEW in TRANSITIONS[existing.state]
        ):
            state = self._advance(request_id, existing.state, RequestState.MANUAL_REVIEW)
            self._store.save_request(
                existing.model_copy(update={"state": state, "manual_review_notes": notes})
            )
            self._emit(
                request_id,
                AuditEventType.MANUAL_REVIEW_ESCALATED,
                {"notes": [note], "reason": "unread_reply"},
            )
            return self._held_outcome(request_id, state, existing.record, notes)
        self._store.save_request(existing.model_copy(update={"manual_review_notes": notes}))
        return self._reply_not_accepted(
            request_id, existing.record, existing.state, reason="unread_reply"
        )

    def _held_outcome(
        self,
        request_id: str,
        state: RequestState,
        record: ShipmentRecord,
        notes: tuple[str, ...],
    ) -> TurnOutcome:
        empty = ExtractionResult()
        merge = merge_shipment(record, to_extracted_fields(empty))
        validation = self._validate(record)
        return TurnOutcome(
            request_id=request_id,
            state=state,
            record=record,
            extraction=empty,
            merge=merge,
            validation=validation,
            analysis=identify_unresolved(validation, empty, merge.conflicts),
            clarification=None,
            round_number=self._rounds.get(request_id, 0),
            escalation_notes=notes,
        )

    def handle(
        self, request_id: str, email: RawEmail, *, unsent_reply: bool = False
    ) -> TurnOutcome:
        """Process one client message for one request.

        The first call for a ``request_id`` starts the shipment; every later
        call merges into what is already known. The reply is never treated as
        the whole shipment — a client who writes "20 bags, non-hazardous" has
        not retracted their origin.
        """
        self._emit(request_id, AuditEventType.EMAIL_RECEIVED, {"message_id": email.message_id})

        existing = self._store.get_request(request_id)
        record = existing.record if existing else self._blank(request_id)
        state = existing.state if existing else RequestState.RECEIVED
        held = self._pending.get(request_id) if unsent_reply else None
        if unsent_reply and (held is None or state is not RequestState.NEEDS_INFO):
            raise IllegalTransition("The selected request has no unsent clarification draft")

        # A thread that has not converged after this many asks will not converge
        # by asking *again* — but the reply in hand might be the one that finally
        # completes the shipment. So the budget is only *measured* here; the
        # hand-over is decided after this reply is merged and validated (below),
        # so a final reply that resolves everything continues to VALIDATED rather
        # than being abandoned on the doorstep. Over-budget blocks only the
        # drafting of the *next* question, never a reply that resolves the record.
        over_budget = (
            state is RequestState.CLARIFICATION_SENT
            and self._rounds.get(request_id, 0) >= self._max_rounds
        )

        # An unsent draft may accept a verified unsolicited reply. Other
        # NEEDS_INFO messages defer before extraction. Replies to requests
        # past clarification are recorded without merging their data.
        if state is RequestState.NEEDS_INFO and not unsent_reply:
            raise IllegalTransition("The reply requires verification against its unsent draft")
        if existing is not None and not unsent_reply and not _accepts_client_reply(state):
            return self._reply_not_accepted(request_id, record, state)

        # A reply is correlated by its In-Reply-To/References headers alone, and
        # those are not secret: anyone holding one message id of the thread could
        # answer from their own address. Each accepted turn used to store that
        # sender as the client, so the next clarification and the quotation went
        # to them (2026-10-24 review). Only the client the thread belongs to may
        # answer it; anyone else is recorded and shown to the desk, never merged.
        if existing is not None and not _same_sender(email.from_address, existing.client_address):
            return self._reply_not_accepted(request_id, record, state, reason="different_sender")

        # --- the model's only involvement -------------------------------------
        try:
            # Only the reply's own text is extracted. What our last
            # clarification asked travels beside it, so "cm" or "yes" is read
            # as the answer to its question rather than as an empty email.
            asked = (
                existing.asked_about
                if existing is not None and state is RequestState.CLARIFICATION_SENT
                else ()
            )
            # On first contact the subject often carries shipment details
            # ("Quote DEL->AMS 400kg"), so it is read alongside the body. On a
            # reply the subject is only a stale "Re:" echo of what first contact
            # already yielded, and the reply's own text must answer the question
            # asked — so the body stands alone there, unchanged.
            if existing is None:
                extraction = self._extractor.extract_shipment(
                    email.body_text, subject=email.subject
                )
            elif asked:
                extraction = self._extractor.extract_shipment(email.body_text, asked_about=asked)
            else:
                extraction = self._extractor.extract_shipment(email.body_text)
        except (TransientFailure, PermanentFailure) as exc:
            # The provider could not answer for this message: a timeout, an
            # outage, a rejected or exhausted key (HTTP 402). Translated into
            # one narrow type so the caller can isolate *this message* — leave it
            # unrecorded for a later poll — without swallowing anything else that
            # might go wrong in the turn. Nothing is merged or persisted.
            permanent = isinstance(exc, PermanentFailure)
            self._emit(
                request_id,
                AuditEventType.EXTRACTION_UNAVAILABLE,
                {"error": type(exc).__name__, "permanent": permanent},
            )
            raise ExtractionUnavailable(str(exc), permanent=permanent) from exc
        except ContractViolation as exc:
            if unsent_reply:
                # The previous draft remains usable. A malformed reply
                # extraction must never consume it or the reply.
                raise ExtractionUnavailable(_violation_kind(exc), permanent=True) from exc
            # The model's output could not be read into the extraction contract —
            # malformed JSON, or an impossible value the contract rejects (a
            # non-positive weight or piece count, a zero dimension). That is one
            # message's problem, not the mailbox's: it is handed to a person here
            # and returned as a normal (MANUAL_REVIEW) outcome, so the caller
            # records the thread and moves on. Previously this exception escaped
            # `handle`, aborted the whole poll, and — because the message was
            # never recorded — was re-fetched and re-raised on every cycle, a
            # single bad email wedging the entire mailbox.
            #
            # Scoped to ContractViolation on purpose: a *transient* extractor
            # failure (a network blip, a provider outage) is a different error
            # class and is deliberately NOT caught here, so it still propagates
            # and retries rather than being quarantined against a person.
            #
            # The violation's content-free kind travels into the audit and the
            # operator's note (the adapter logs the full text): live 2026-10-31 a
            # clarification reply escalated and nothing recorded what went wrong.
            return self._extraction_failed(
                request_id, email, state, record, existing, error=_violation_kind(exc)
            )

        # The model must return a full calendar date, and for a yearless
        # "26th September" it sometimes picks a year from its own sense of "now"
        # and lands in the past. Resolved deterministically against our clock,
        # before anything merges or validates it; see `resolve_ship_date` for the
        # limitation (a past date is assumed to be a filled-in year).
        extraction = self._resolve_ship_date(request_id, extraction)

        # A first-contact message that gives no shipment detail at all is not a
        # quotation enquiry — it is unrelated mail (a newsletter, a receipt, a
        # notification) that happens to have reached the mailbox. It is recognised
        # here by *content* — the extraction found nothing a shipment can hold —
        # not by a subject keyword, so a legitimate enquiry with an unusual
        # subject is unaffected and an unrelated mail that merely says
        # "quotation" is not mistaken for one.
        #
        # "Gives a shipment detail" means a field the client actually stated: a
        # STATED value, or an INVALID one — an out-of-range value like -5 pieces
        # or 0 kg is still the client *stating a shipment field*, so an enquiry
        # whose only shipment content is invalid is a genuine enquiry that must
        # be clarified, not discarded. INVALID is only ever produced for a field
        # the email really stated (the adapter marks a stated impossible value),
        # so this never turns a stray number in a receipt into an enquiry — those
        # fields stay NOT_STATED. A reply is exempt: it belongs to a known thread.
        if (
            existing is None
            and not extraction.fields_by_status(FieldStatus.STATED)
            and not extraction.fields_by_status(FieldStatus.INVALID)
        ):
            return self._not_an_enquiry(request_id, record, extraction)

        self._emit(
            request_id,
            AuditEventType.EXTRACTION_CALLED,
            {"stated_fields": len(extraction.fields_by_status(FieldStatus.STATED))},
        )
        # --- everything below is deterministic --------------------------------
        incoming = to_extracted_fields(extraction)
        pending = list(existing.unresolved_conflicts if existing else ())
        # Only verified sender replies reach here. A correction needs a direct
        # quote from the customer's current text, not quoted conversation history.
        own_text = current_message(email.body_text)
        resolved: set[FieldName] = set()
        corrected: set[FieldName] = set()
        for field in FieldName:
            item = getattr(extraction, field.value)
            evidence = (item.evidence or "").strip()
            value = getattr(incoming, field.value)
            if item.status is not FieldStatus.STATED or value is None or not evidence:
                continue
            current = getattr(record, field.value)
            if current is None:
                continue
            labels = {field.value.replace("_", " "), FIELD_LABELS[field]}
            if field is FieldName.WEIGHT_KG:
                labels.add("weight")
            elif field is FieldName.DIMENSIONS_IN:
                labels.add("dimensions")
            label = "(?:" + "|".join(re.escape(item) for item in sorted(labels)) + ")"
            marker = r"(?:correct(?:ion|ed)?|change|replace|instead)"
            pattern = (
                rf"\b{marker}\b[^\n]{{0,80}}\b{label}\b"
                rf"|\b{label}\b[^\n]{{0,80}}\b{marker}\b"
            )
            explicit = any(
                evidence.casefold() in line.casefold() and re.search(pattern, line, re.I)
                for line in own_text.splitlines()
            )
            field_was_asked = bool(
                existing
                and state is RequestState.CLARIFICATION_SENT
                and any(
                    FIELD_LABELS[field].casefold() in question.casefold()
                    for question in existing.asked_about
                )
            )
            conflicted = any(c.field is field for c in pending)
            location_question_asked = (
                field in {FieldName.ORIGIN, FieldName.DESTINATION} and field_was_asked
            )
            past_date_question = (
                field is FieldName.SHIP_DATE
                and field_was_asked
                and field in self._validate(record).invalid_fields
            )
            relevant = conflicted or location_question_asked or past_date_question
            if not relevant:
                continue
            evidence_lines = [
                line for line in own_text.splitlines() if evidence.casefold() in line.casefold()
            ]
            negative = r"\b(?:not|no|never|incorrect|wrong|cancel)\b"
            if not evidence_lines or any(
                re.search(negative, re.sub(re.escape(evidence), "", line, flags=re.I), re.I)
                for line in evidence_lines
            ):
                # Do not treat a negated or quoted value as a new alternative.
                incoming = incoming.model_copy(update={field.value: None})
                continue
            if not (
                (conflicted and (explicit or field_was_asked))
                or location_question_asked
                or past_date_question
            ):
                continue
            candidate = record.model_copy(update={field.value: value})
            if field in self._validate(candidate).invalid_fields:
                continue
            if getattr(record, field.value) != value:
                corrected.add(field)
            record = candidate
            if conflicted:
                resolved.add(field)
        pending = [c for c in pending if c.field not in resolved]
        merge = merge_shipment(record, incoming)
        if corrected:
            merge = merge.model_copy(
                update={
                    "changed": tuple(f for f in FieldName if f in corrected or f in merge.changed),
                    "unchanged": tuple(f for f in merge.unchanged if f not in corrected),
                }
            )
        prior_message_ids = next(
            (
                thread.message_ids
                for thread in self._store.all_threads()
                if thread.request_id == request_id
            ),
            (),
        )
        new_conflicts = tuple(
            c.model_copy(
                update={
                    "evidence_message_id": email.message_id,
                    "evidence_text": getattr(extraction, c.field.value).evidence or "",
                    "prior_message_ids": prior_message_ids,
                }
            )
            for c in merge.conflicts
        )
        for conflict in new_conflicts:
            if conflict not in pending:
                pending.append(conflict)
        merge = merge.model_copy(update={"conflicts": tuple(pending)})

        # A reply whose answer could not be used will not be fixed by asking
        # the same question again. The known instance: a client asked for
        # dimensions answered with two package sizes — a true fact about their
        # shipment that the canonical record cannot hold — so extraction
        # correctly returned AMBIGUOUS (BR-7: never guess), the field stayed
        # empty, and the loop would have re-sent the identical question to a
        # client who had already answered it in full. That is a person's
        # problem to take over, and MANUAL_REVIEW is the state that says so.
        #
        # Deliberately narrow: only after a clarification actually went out
        # (a first-contact enquiry with an ambiguous field is exactly what
        # clarification exists for), and only for a field that is required,
        # still missing after this merge, and ambiguous in this extraction —
        # the client engaged with the question and we still could not use the
        # answer. Detected before the EXTRACTED advance because the approved
        # table exits to MANUAL_REVIEW from CLARIFICATION_SENT, not from
        # EXTRACTED.
        futile: tuple[str, ...] = ()
        notes: list[str] = []
        if state is RequestState.CLARIFICATION_SENT:
            still_missing = self._validate(merge.record).missing_fields
            # The shipment date is the exception. An ambiguous date is almost
            # always one given without its year ("26th September"): asking for the
            # complete date is a genuinely different, answerable question, so it
            # is re-asked (below, as AMBIGUOUS) under the ordinary round budget
            # instead of handed to a person on the first unusable reply.
            futile = tuple(
                field.value
                for field in still_missing
                if field is not FieldName.SHIP_DATE
                and getattr(extraction, field.value).status is FieldStatus.AMBIGUOUS
            )
            notes = [note for field in futile if (note := getattr(extraction, field).note)]

            # The second way a reply can be futile: it answers, and states
            # nothing at all. A client asked "whether the cargo is a chemical
            # product" replied "yes" — a real answer to a human, and no answer
            # to the record, because the question it refers to is not in the
            # message. Extraction reported nothing rather than guessing, which
            # is BR-7 working correctly, and the loop then re-sent the same
            # question to a client who believed they had answered it. Two more
            # rounds and two more approval clicks before `max_rounds` gave up.
            #
            # Narrow on purpose, and narrower than the ambiguous case above:
            # the clarification must have gone out, the reply must have stated
            # *nothing* — not merely too little — the merge must have changed
            # nothing, and something required must still be missing. A reply
            # that moved any field at all is progress and stays in the loop.
            #
            # Such a non-answer no longer goes *straight* to a person. A client
            # who writes "still checking, will send shortly" has not refused —
            # they need time. So the first non-answer sends ONE reminder, keeps
            # the request waiting at CLARIFICATION_SENT, and persists the moment
            # it went out (`clarification_followup_sent_at`) so a 30-minute
            # deadline can be judged after any restart. Escalation happens only
            # once that window lapses with nothing usable — decided here for a
            # late non-answer, and by `sweep_followup_deadlines` for a client who
            # went silent entirely. A further non-answer *inside* the window is
            # left waiting: exactly one reminder, never a loop of them.
            # An ambiguous shipment date is an answer we can re-ask precisely, not
            # a non-answer — it takes the ordinary clarification path, not the
            # courtesy reminder.
            if (
                not futile
                and still_missing
                and not merge.changed
                and not extraction.fields_by_status(FieldStatus.STATED)
                and not extraction.fields_by_status(FieldStatus.INVALID)
                and extraction.ship_date.status is not FieldStatus.AMBIGUOUS
            ):
                followup_at = existing.clarification_followup_sent_at if existing else None
                now = self._clock.now()
                if followup_at is None:
                    return self._send_followup(request_id, email, merge, extraction, now)
                if now - followup_at >= FOLLOWUP_WINDOW:
                    futile = tuple(field.value for field in still_missing)
                    notes = [FOLLOWUP_WINDOW_EXPIRED_NOTE]
                else:
                    return self._still_waiting(request_id, merge, extraction)
        if futile:
            state = self._advance(request_id, state, RequestState.MANUAL_REVIEW)
            self._emit(
                request_id,
                AuditEventType.MANUAL_REVIEW_ESCALATED,
                {"fields": list(futile), "notes": notes},
            )
        else:
            state = self._advance(
                request_id, state, RequestState.EXTRACTED, verified_unsent_reply=unsent_reply
            )
        merge_detail = {
            "changed": [f.value for f in merge.changed],
            "conflicts": len(merge.conflicts),
            "resolved_conflicts": [
                {
                    "field": field.value,
                    "value": to_jsonable_python(getattr(record, field.value)),
                    "message_id": email.message_id,
                    "evidence": getattr(extraction, field.value).evidence,
                }
                for field in FieldName
                if field in resolved
            ],
        }
        self._emit(request_id, AuditEventType.RECORD_MERGED, merge_detail)
        if new_conflicts:
            # Keep both values in the audit as well as the durable conflict record.
            self._emit(
                request_id,
                AuditEventType.CONFLICT_DETECTED,
                {
                    "fields": [c.field.value for c in new_conflicts],
                    "conflicts": [
                        {
                            "field": c.field.value,
                            "existing_value": to_jsonable_python(c.existing_value),
                            "incoming_value": to_jsonable_python(c.new_value),
                        }
                        for c in new_conflicts
                    ],
                },
            )

        validation = self._validate(merge.record)
        self._emit(
            request_id,
            AuditEventType.VALIDATED,
            {
                "valid": validation.is_valid and not pending,
                "missing": len(validation.missing_fields),
                "unresolved_conflicts": len(pending),
            },
        )

        # The client said no MSDS came with a chemical shipment. It is a valid
        # answer (VR-8 is satisfied), so the request proceeds — but the operator
        # picking a Goods Type must see that there is no MSDS on file, so it is
        # recorded here and surfaced on the hold card. Fires only on the turn the
        # client states it, whether the model said STATED False or (wrongly)
        # DENIED — fix 1 carries both to msds_attached=False. That one value
        # covers "there is none" AND "available on request" (live 2026-10-23:
        # "MSDS available" was shown as "not available"), so it reads "not
        # attached". The event keeps its old name for existing audit trails.
        if merge.record.is_chemical is True and _stated_no_msds(extraction):
            self._emit(
                request_id,
                AuditEventType.MSDS_UNAVAILABLE,
                {"msds": "not attached (client stated)"},
            )

        analysis = identify_unresolved(validation, extraction, merge.conflicts)
        if held is not None:
            previous = {item.field: item for item in held.message.unresolved}
            analysis = analysis.model_copy(
                update={
                    "unresolved": tuple(
                        previous[item.field]
                        if item.field in previous
                        and getattr(extraction, item.field.value).status is FieldStatus.NOT_STATED
                        else item
                        for item in analysis.unresolved
                    )
                }
            )

        # An explicit client denial of a *required* field is the second way a
        # thread has nowhere to go: nothing to ask (they answered) and nothing
        # the record can take. It is handed to a person rather than parked
        # silently at EXTRACTED — the dead-end this replaces — which is why the
        # table now carries an EXTRACTED -> MANUAL_REVIEW edge. MSDS never reaches
        # here: an explicit "no MSDS" is an answer (fix 1), so it validates.
        if not futile and analysis.is_stuck:
            notes = [_denial_note(analysis.blocked_by_denial)]
            state = self._advance(request_id, state, RequestState.MANUAL_REVIEW)
            self._emit(
                request_id,
                AuditEventType.MANUAL_REVIEW_ESCALATED,
                {
                    "fields": [field.value for field in analysis.blocked_by_denial],
                    "notes": notes,
                    "reason": "client_denied_required_field",
                },
            )

        # A first-contact enquiry for sea freight is out of scope: rates come
        # from an air search, so clarifying it asks for carton sizes and
        # airports the client cannot give, and searching it prices nonsense
        # (live 2026-10-20: a 20ft FCL treated as air). Handed to a person with
        # nothing drafted or searched. First contact only — a reply belongs to a
        # thread the desk already accepted. Bookings and confirmations use the
        # same first-contact gate: they need a person, never an RFQ clarification.
        out_of_scope: tuple[str, ...] = ()
        if existing is None and not futile and not analysis.is_stuck:
            out_of_scope = sea_freight_markers(email.subject, email.body_text)
            reason = "out_of_scope_sea_freight"
            note = sea_freight_note(out_of_scope)
            if not out_of_scope:
                out_of_scope = booking_markers(email.subject, email.body_text)
                reason = "booking_or_confirmation"
                note = booking_note(out_of_scope)
            if out_of_scope:
                notes = [note]
                state = self._advance(request_id, state, RequestState.MANUAL_REVIEW)
                self._emit(
                    request_id,
                    AuditEventType.MANUAL_REVIEW_ESCALATED,
                    {
                        "fields": [],
                        "notes": notes,
                        "reason": reason,
                        "markers": list(out_of_scope),
                    },
                )

        clarification: ClarificationMessage | None = None
        asked_places: frozenset[str] = frozenset()
        if not futile and not analysis.is_stuck and not out_of_scope:
            if over_budget and analysis.needs_clarification:
                # The reply did not complete the shipment and the clarification
                # budget is spent. Hand over — but name what is still open, so the
                # operator never sees a silent MANUAL_REVIEW. (Previously the
                # thread was abandoned before this reply was even read, and with
                # no note at all — a valid final reply was discarded and an
                # exhausted one gave the desk no reason.)
                notes = [_abandoned_note(analysis, self._rounds.get(request_id, 0))]
                state = self._advance(request_id, state, RequestState.MANUAL_REVIEW)
                self._emit(
                    request_id,
                    AuditEventType.MANUAL_REVIEW_ESCALATED,
                    {
                        "fields": [u.field.value for u in analysis.unresolved],
                        "notes": notes,
                        "reason": "clarification_budget_exhausted",
                    },
                )
            else:
                analysis, asked_places = self._with_unresolved_places(
                    request_id, merge.record, analysis
                )
                state, clarification = self._decide(
                    request_id, state, email, analysis, revise_unsent=unsent_reply
                )

        # The current record and the conflict evidence travel together through
        # drafts, committed storage, and restarts. Never erase a disputed value.
        updated = (
            existing.model_copy(
                update={
                    "state": state,
                    "record": merge.record,
                    "unresolved_conflicts": tuple(pending),
                    "clarification_followup_sent_at": None,
                }
            )
            if existing
            else QuotationRequest(
                request_id=request_id,
                state=state,
                record=merge.record,
                client_address=email.from_address,
                unresolved_conflicts=tuple(pending),
            )
        )
        self._store.save_request(updated)
        if unsent_reply and clarification is None:
            self._pending.pop(request_id, None)

        return TurnOutcome(
            request_id=request_id,
            state=state,
            record=merge.record,
            extraction=extraction,
            merge=merge,
            validation=validation,
            analysis=analysis,
            clarification=clarification,
            round_number=self._rounds.get(request_id, 0),
            escalation_notes=tuple(notes),
        )

    def sweep_followup_deadlines(self) -> tuple[str, ...]:
        """Hand over every request whose follow-up window has lapsed unanswered.

        Time-triggered rather than reply-triggered: a client who sent one
        non-answer and then went silent never produces another message, so
        nothing in ``handle`` would ever fire for them. The poll calls this each
        cycle. It reads the *persisted* deadline
        (``clarification_followup_sent_at``), so it behaves identically on the
        process that sent the reminder and on one that restarted after it — the
        30-minute window is honoured across a restart, not lost with a timer.

        Idempotent and cheap to call repeatedly: only a ``CLARIFICATION_SENT``
        request whose deadline has passed is touched, and touching it moves it
        out of that set. Returns the ids escalated so the caller can mirror the
        hand-over into its own view and commit it durably.
        """
        now = self._clock.now()
        escalated: list[str] = []
        for stored in self._store.all_requests():
            if stored.state is not RequestState.CLARIFICATION_SENT:
                continue
            sent_at = stored.clarification_followup_sent_at
            if sent_at is None or now - sent_at < FOLLOWUP_WINDOW:
                continue
            state = self._advance(stored.request_id, stored.state, RequestState.MANUAL_REVIEW)
            self._store.save_request(stored.model_copy(update={"state": state}))
            self._emit(
                stored.request_id,
                AuditEventType.MANUAL_REVIEW_ESCALATED,
                {
                    "fields": [f.value for f in self._validate(stored.record).missing_fields],
                    "notes": [FOLLOWUP_WINDOW_EXPIRED_NOTE],
                    "reason": "followup_window_expired",
                },
            )
            escalated.append(stored.request_id)
        return tuple(escalated)

    # ------------------------------------------------------------- decision --

    def _with_unresolved_places(
        self, request_id: str, record: ShipmentRecord, analysis: UnresolvedAnalysis
    ) -> tuple[UnresolvedAnalysis, frozenset[str]]:
        """Fold a stated-but-unresolvable origin/destination into a draft that is
        being written anyway.

        The airport check used to run only once a request had validated, so an
        enquiry missing, say, its dimensions and naming "Dubai" (DXB or DWC) got
        two separate questions a round apart (live, 2026-10-20). When a draft is
        going out regardless, the place is asked in the same one. Returns the
        widened analysis and the place fields asked, which the caller clears in
        the saved record so the client's airport fills them. A request with
        nothing else missing is unchanged: it validates, and the rate-search
        step asks about the place exactly as before.
        """
        if self._place_check is None or not analysis.needs_clarification:
            return analysis, frozenset()
        already = {u.field for u in analysis.unresolved}
        places = [p for p in self._place_check(record) if p.field not in already]
        if not places:
            return analysis, frozenset()
        extra = tuple(
            UnresolvedField(
                field=place.field,
                reason=UnresolvedReason.AMBIGUOUS,
                question=location_question(
                    place.field, place.stated, same_as_other_end=place.same_as_other_end
                ),
                detail=place.stated,
            )
            for place in places
        )
        self._emit(
            request_id,
            AuditEventType.LOCATION_UNRESOLVED,
            {"fields": [p.field.value for p in places], "stated": [p.stated for p in places]},
        )
        widened = analysis.model_copy(update={"unresolved": (*analysis.unresolved, *extra)})
        return widened, frozenset(p.field.value for p in places)

    def _decide(
        self,
        request_id: str,
        state: RequestState,
        email: RawEmail,
        analysis: UnresolvedAnalysis,
        *,
        revise_unsent: bool = False,
    ) -> tuple[RequestState, ClarificationMessage | None]:
        if not analysis.needs_clarification:
            # Nothing left unresolved. A client denial of a required field
            # (`is_stuck`) is handled by `handle` before this point and routed to
            # MANUAL_REVIEW, so it cannot be true here.
            return self._advance(request_id, state, RequestState.VALIDATED), None

        state = self._advance(request_id, state, RequestState.NEEDS_INFO)
        clarification = compose_clarification(request_id, analysis)
        assert clarification is not None  # needs_clarification guarantees one

        # Drafted, not sent. The system never mails a client on its own: it
        # shows what is missing, shows the draft, and waits for a person. The
        # request stops at NEEDS_INFO, which already means "gaps found,
        # clarification not yet sent" — no new state is needed to say this.
        #
        # Nothing is handed to the EmailSink here. Releasing the draft happens
        # in `approve_clarification`, and only a person can call it.
        self._pending[request_id] = PendingDraft(
            message=clarification,
            to_address=email.from_address,
            subject=_reply_subject(email.subject, clarification.subject),
            in_reply_to=email.message_id,
        )
        if not revise_unsent:
            self._rounds[request_id] = self._rounds.get(request_id, 0) + 1
        self._emit(
            request_id,
            AuditEventType.CLARIFICATION_DRAFTED,
            {
                "round": self._rounds[request_id],
                "fields": [u.field.value for u in clarification.unresolved],
                "reasons": sorted(r.value for r in clarification.reasons),
                "sent": False,
                "awaiting": "human approval",
            },
        )
        return state, clarification

    # ---------------------------------------------------------- location ask --

    def request_location_clarification(
        self,
        request_id: str,
        unresolved: Sequence[UnresolvedPlace],
        *,
        to_address: str,
        subject: str,
        in_reply_to: str,
    ) -> ClarificationMessage | None:
        """Draft one clarification for stated places that cannot be resolved to
        an airport without guessing.

        Discovered after validation, in the rate-search step — not during
        extraction — so it has its own entry point rather than riding
        ``identify_unresolved``. It registers into the same ``_pending`` the
        ordinary loop uses, so ``pending_draft`` and ``approve_clarification``
        release it unchanged, and it counts as a clarification round (sharing
        ``_max_rounds``): a place answered with the same unusable wording
        escalates to manual review through the existing round cap.

        The original wording remains on the record and in the question while
        the customer supplies a more specific airport.

        Idempotent: a second call while a draft is pending returns it without a
        second draft, transition, round or audit event.
        """
        pending = self.pending_draft(request_id)
        if pending is not None:
            return pending
        if not unresolved:
            return None

        stored = self._store.get_request(request_id)
        if stored is None:  # pragma: no cover - a validated request is always stored
            raise IllegalTransition(f"no request {request_id} to clarify against")

        # The same budget the ordinary loop honours: a place asked for the maximum
        # number of times without ever resolving to an airport will not resolve by
        # asking again. Rather than re-draft round N+1, hand it to a person — with
        # a reason — from the state it is actually in (VALIDATED here). Previously
        # this cap was enforced only when the *reply* arrived, in ``handle``; now
        # the ordinary and location loops both cap at the point of re-drafting.
        if self._rounds.get(request_id, 0) >= self._max_rounds:
            note = _abandoned_note_places(unresolved, self._rounds.get(request_id, 0))
            state = self._advance(request_id, stored.state, RequestState.MANUAL_REVIEW)
            self._store.save_request(stored.model_copy(update={"state": state}))
            self._emit(
                request_id,
                AuditEventType.MANUAL_REVIEW_ESCALATED,
                {
                    "fields": [p.field.value for p in unresolved],
                    "notes": [note],
                    "reason": "location_unresolvable_budget_exhausted",
                },
            )
            return None

        fields = tuple(
            UnresolvedField(
                field=place.field,
                reason=UnresolvedReason.AMBIGUOUS,
                question=location_question(
                    place.field, place.stated, same_as_other_end=place.same_as_other_end
                ),
                detail=place.stated,
            )
            for place in unresolved
        )
        clarification = compose_clarification(request_id, UnresolvedAnalysis(unresolved=fields))
        assert clarification is not None  # unresolved is non-empty

        state = self._advance(request_id, stored.state, RequestState.NEEDS_INFO)
        self._store.save_request(stored.model_copy(update={"state": state}))

        self._pending[request_id] = PendingDraft(
            message=clarification,
            to_address=to_address,
            subject=_reply_subject(subject, clarification.subject),
            in_reply_to=in_reply_to,
        )
        self._rounds[request_id] = self._rounds.get(request_id, 0) + 1
        self._emit(
            request_id,
            AuditEventType.LOCATION_UNRESOLVED,
            {
                "fields": [p.field.value for p in unresolved],
                "stated": [p.stated for p in unresolved],
            },
        )
        self._emit(
            request_id,
            AuditEventType.CLARIFICATION_DRAFTED,
            {
                "round": self._rounds[request_id],
                "fields": [u.field.value for u in clarification.unresolved],
                "reasons": sorted(r.value for r in clarification.reasons),
                "sent": False,
                "awaiting": "human approval",
            },
        )
        return clarification

    def request_ship_date_clarification(
        self,
        request_id: str,
        stated: date,
        *,
        to_address: str,
        subject: str,
        in_reply_to: str,
    ) -> ClarificationMessage | None:
        """Draft one clarification for a validated request whose shipment date
        has already passed, so a rate search would be refused.

        The same shape as ``request_location_clarification``, which it mirrors
        deliberately: found after validation (the date can pass while a request
        waits), registered in the same ``_pending`` so the existing
        ``approve_clarification`` releases it — never sent without a person —
        and counted against the same round budget. It is a safety net for dates
        that are still invalid; the yearless roll-forward at extraction is
        untouched and runs before any of this.

        It clears ``ship_date`` on the stored record (working store only; the
        durable store changes at approval), so the client's new date fills an
        empty field instead of conflicting with the past one, and a restart
        before approval re-derives this draft rather than stranding a cleared
        field. The past date is kept in the question and the audit.

        Idempotent: a second call while a draft is pending returns it without a
        second draft, transition, round or audit event.
        """
        pending = self.pending_draft(request_id)
        if pending is not None:
            return pending

        stored = self._store.get_request(request_id)
        if stored is None:  # pragma: no cover - a validated request is always stored
            raise IllegalTransition(f"no request {request_id} to clarify against")

        rounds = self._rounds.get(request_id, 0)
        if rounds >= self._max_rounds:
            note = (
                f"After {rounds} clarification rounds the shipment date is still in the "
                f"past ({stated.isoformat()}). Automated clarification has stopped; a "
                "person must decide how to proceed."
            )
            state = self._advance(request_id, stored.state, RequestState.MANUAL_REVIEW)
            self._store.save_request(
                stored.model_copy(update={"state": state, "manual_review_notes": (note,)})
            )
            self._emit(
                request_id,
                AuditEventType.MANUAL_REVIEW_ESCALATED,
                {
                    "fields": [FieldName.SHIP_DATE.value],
                    "notes": [note],
                    "reason": "ship_date_in_past_budget_exhausted",
                },
            )
            return None

        field = UnresolvedField(
            field=FieldName.SHIP_DATE,
            reason=UnresolvedReason.INVALID,
            question=past_ship_date_question(stated),
            detail=stated.isoformat(),
        )
        clarification = compose_clarification(request_id, UnresolvedAnalysis(unresolved=(field,)))
        assert clarification is not None  # one unresolved field

        cleared = stored.record.model_copy(update={FieldName.SHIP_DATE.value: None})
        state = self._advance(request_id, stored.state, RequestState.NEEDS_INFO)
        self._store.save_request(stored.model_copy(update={"state": state, "record": cleared}))

        self._pending[request_id] = PendingDraft(
            message=clarification,
            to_address=to_address,
            subject=_reply_subject(subject, clarification.subject),
            in_reply_to=in_reply_to,
        )
        self._rounds[request_id] = rounds + 1
        self._emit(
            request_id,
            AuditEventType.SHIP_DATE_IN_PAST,
            {"stated": stated.isoformat(), "today": self._today().isoformat()},
        )
        self._emit(
            request_id,
            AuditEventType.CLARIFICATION_DRAFTED,
            {
                "round": self._rounds[request_id],
                "fields": [FieldName.SHIP_DATE.value],
                "reasons": [UnresolvedReason.INVALID.value],
                "reason": "ship_date_in_past",
                "sent": False,
                "awaiting": "human approval",
            },
        )
        return clarification

    # ------------------------------------------------------------- approval --

    def draft_envelope(self, request_id: str) -> tuple[PendingDraft, int]:
        return self._pending[request_id], self._rounds[request_id]

    def restore_draft(self, request_id: str, draft: PendingDraft, round_number: int) -> None:
        self._pending[request_id] = draft
        self._rounds[request_id] = round_number

    def pending_draft(self, request_id: str) -> ClarificationMessage | None:
        """The draft waiting on a person, if there is one."""
        held = self._pending.get(request_id)
        return held.message if held else None

    def approve_clarification(self, request_id: str, *, by: str, body_text: str = "") -> Approved:
        """A person approved the draft. The only path out of NEEDS_INFO that
        sends anything (the other, ``close_clarification``, sends nothing).

        ``body_text`` is the draft as the person rewrote it on the desk: sent
        verbatim in place of the composed text (recipient, subject and the
        fields asked about unchanged), and kept in full in the audit, since the
        card shows the composed draft and nothing else records the rewrite.
        Blank means the draft goes out as composed.

        This is the business control the stakeholder asked for: the system
        drafts and shows; a human decides. There is no timeout into approval and
        no caller that can reach this without naming who approved.

        Releasing the draft means handing it to the `EmailSink`, which in a live
        run really does deliver over Gmail.

        **The draft is consumed only once the sink has accepted it.** It used to
        be popped on the way in, which meant a send that raised — an expired
        credential, a scope the token does not hold, a provider outage — took
        the pending draft with it. The request stayed in NEEDS_INFO with nothing
        left to approve. Keeping the draft lets the caller retry an explicit
        provider rejection. The live desk holds ambiguous delivery attempts for
        verification.
        """
        from translog_quote.pipeline.outbound import DisabledEmailSink

        if isinstance(self._sink, DisabledEmailSink):
            self._sink.refuse()
        held = self._pending.get(request_id)
        if held is None:
            raise IllegalTransition(f"no clarification draft is awaiting approval for {request_id}")

        stored = self._store.get_request(request_id)
        if stored is None:  # pragma: no cover - a draft implies a stored request
            raise IllegalTransition(f"no request {request_id} to approve against")

        approval = Approved(by=by, at=self._clock.now())
        self._emit(
            request_id,
            AuditEventType.CLARIFICATION_APPROVED,
            {"by": by, "fields": [u.field.value for u in held.message.unresolved]},
        )

        # Everything after this line is contingent on the provider accepting the
        # message. If `send` raises, it propagates: the draft is still pending,
        # the state is still NEEDS_INFO, and the caller can reconcile the outcome.
        edited = body_text.replace("\r\n", "\n").strip()
        send_once = getattr(self._sink, "send_once", self._sink.send)
        send_once(
            OutboundMessage(
                request_id=request_id,
                to_address=held.to_address,
                subject=held.subject,
                body_text=edited or held.message.body_text,
                in_reply_to=held.in_reply_to,
            )
        )

        # Sent. Only now is the draft spent, so it cannot be released twice.
        del self._pending[request_id]
        state = self._advance(request_id, stored.state, RequestState.CLARIFICATION_SENT)
        self._emit(request_id, AuditEventType.CLARIFICATION_SENT, {"approved_by": by})
        if edited:
            self._emit(
                request_id,
                AuditEventType.CLARIFICATION_EDITED,
                {"by": by, "chars": len(edited), "body": edited},
            )
        asked = tuple(
            _asked_item(u)
            for u in held.message.unresolved
            if not edited
            or (
                u.reason is not UnresolvedReason.CONFLICT
                and u.field not in {FieldName.ORIGIN, FieldName.DESTINATION}
            )
            or u.question in edited
        )
        self._store.save_request(stored.model_copy(update={"state": state, "asked_about": asked}))
        return approval

    def close_clarification(self, request_id: str, *, by: str, note: str = "") -> None:
        """A person closed the request instead of sending its draft.

        The other exit from NEEDS_INFO (NEEDS_INFO -> RESOLVED): for a draft that
        must not go out — an enquiry for a service we do not quote, a duplicate
        of one already answered. The draft is discarded, nothing is sent, and
        who closed it (with the optional note) is kept on the request and in the
        audit, exactly like a resolved manual review.
        """
        if request_id not in self._pending:
            raise IllegalTransition(f"no clarification draft is awaiting approval for {request_id}")
        stored = self._store.get_request(request_id)
        if stored is None:  # pragma: no cover - a draft implies a stored request
            raise IllegalTransition(f"no request {request_id} to close")

        now = self._clock.now()
        text = note.strip() or None
        state = self._advance(request_id, stored.state, RequestState.RESOLVED)
        del self._pending[request_id]
        self._emit(
            request_id,
            AuditEventType.CLARIFICATION_CLOSED,
            {"by": by, "note": text or ""},
        )
        self._store.save_request(
            stored.model_copy(
                update={
                    "state": state,
                    "resolved_by": by,
                    "resolved_at": now,
                    "resolution_note": text,
                    # Closing IS settling: the same instant starts the History window.
                    "settled_at": now,
                }
            )
        )

    # -------------------------------------------------------------- helpers --

    def _reply_not_accepted(
        self,
        request_id: str,
        record: ShipmentRecord,
        state: RequestState,
        *,
        reason: str | None = None,
    ) -> TurnOutcome:
        """A client message for a request that can no longer take one — or a
        message into the thread from someone other than its client.

        No extraction, no merge, no transition, nothing saved: the request and
        its record stay exactly as they were. The audit says it arrived, so a
        client writing after their quotation is visible to the desk rather than
        silently absorbed. The caller records the message as seen.
        """
        detail: dict[str, object] = {"state": state.value}
        if reason is not None:
            detail["reason"] = reason
        self._emit(request_id, AuditEventType.REPLY_NOT_ACCEPTED, detail)
        empty = ExtractionResult()
        merge = merge_shipment(record, to_extracted_fields(empty))
        validation = self._validate(record)
        analysis = identify_unresolved(validation, empty, merge.conflicts)
        return TurnOutcome(
            request_id=request_id,
            state=state,
            record=record,
            extraction=empty,
            merge=merge,
            validation=validation,
            analysis=analysis,
            clarification=None,
            round_number=self._rounds.get(request_id, 0),
            reply_not_accepted=True,
        )

    def _not_an_enquiry(
        self, request_id: str, record: ShipmentRecord, extraction: ExtractionResult
    ) -> TurnOutcome:
        """A first-contact message that stated no shipment detail: not a
        quotation enquiry. Creates nothing and persists nothing — no request, no
        clarification, no ``_pending`` draft, no state change — and emits no
        further audit. Returns a well-formed ``TurnOutcome`` flagged
        ``is_non_enquiry`` so the router records it as seen and shows nothing.
        """
        merge = merge_shipment(record, to_extracted_fields(extraction))
        validation = self._validate(record)
        analysis = identify_unresolved(validation, extraction, merge.conflicts)
        return TurnOutcome(
            request_id=request_id,
            state=RequestState.RECEIVED,
            record=record,
            extraction=extraction,
            merge=merge,
            validation=validation,
            analysis=analysis,
            clarification=None,
            round_number=self._rounds.get(request_id, 0),
            is_non_enquiry=True,
        )

    def _extraction_failed(
        self,
        request_id: str,
        email: RawEmail,
        state: RequestState,
        record: ShipmentRecord,
        existing: QuotationRequest | None,
        *,
        error: str = "",
    ) -> TurnOutcome:
        """Hand one message that could not be extracted to a person, visibly.

        Called only for a ``ContractViolation`` from extraction. It records the
        request in ``MANUAL_REVIEW`` with an operator-visible reason and returns
        a well-formed ``TurnOutcome`` (empty extraction, nothing merged) so the
        ordinary caller path records the thread, commits the request, and moves
        to the next message — the failure is contained to this one email.

        No automatic email is sent to the client. Every outbound message
        requires explicit human approval from an operator on the dashboard.

        The hand-over goes through the state machine like every other one. A
        first-contact enquiry is at ``RECEIVED`` (the new ``RECEIVED ->
        MANUAL_REVIEW`` edge); a failed reply is at ``CLARIFICATION_SENT`` or
        later, which already reach ``MANUAL_REVIEW``. A request already terminal
        (a reply to a closed thread) stays put — ``_advance`` is a no-op when the
        state cannot legally move — and is still recorded, so it is never
        re-fetched and re-raised.
        """
        if state is not RequestState.MANUAL_REVIEW and self._machine.can_transition(
            state, RequestState.MANUAL_REVIEW
        ):
            state = self._advance(request_id, state, RequestState.MANUAL_REVIEW)
        notes = [EXTRACTION_FAILED_NOTE]
        if error:
            notes.append(f"Extraction error: {error}.")
        self._emit(
            request_id,
            AuditEventType.MANUAL_REVIEW_ESCALATED,
            {"notes": notes, "reason": "extraction_contract_violation", "error": error},
        )
        self._store.save_request(
            existing.model_copy(
                update={"state": state, "record": record, "manual_review_notes": tuple(notes)}
            )
            if existing
            else QuotationRequest(
                request_id=request_id,
                state=state,
                record=record,
                client_address=email.from_address,
                manual_review_notes=tuple(notes),
            )
        )
        empty = ExtractionResult()
        merge = merge_shipment(record, to_extracted_fields(empty))
        validation = self._validate(record)
        analysis = identify_unresolved(validation, empty, merge.conflicts)
        return TurnOutcome(
            request_id=request_id,
            state=state,
            record=record,
            extraction=empty,
            merge=merge,
            validation=validation,
            analysis=analysis,
            clarification=None,
            round_number=self._rounds.get(request_id, 0),
            escalation_notes=tuple(notes),
        )

    def _send_followup(
        self,
        request_id: str,
        email: RawEmail,
        merge: MergeResult,
        extraction: ExtractionResult,
        now: datetime,
    ) -> TurnOutcome:
        """Hold the request open after a non-answer; no automatic email sent.

        The request stays at CLARIFICATION_SENT and is visible on the dashboard
        for the operator to follow up manually. No automatic reminder is sent
        to the client — every outbound message requires explicit human approval.

        ``clarification_followup_sent_at`` is written so the sweep can expire
        the 30-minute window and escalate to MANUAL_REVIEW if the client goes
        silent. The save uses model_copy to keep ``asked_about`` so a later
        terse reply is still read against the original question set.
        """
        stored = self._store.get_request(request_id)
        if stored is not None:
            followup = stored.model_copy(
                update={
                    "state": RequestState.CLARIFICATION_SENT,
                    "record": merge.record,
                    "client_address": email.from_address,
                    "clarification_followup_sent_at": now,
                }
            )
        else:
            followup = QuotationRequest(
                request_id=request_id,
                state=RequestState.CLARIFICATION_SENT,
                record=merge.record,
                client_address=email.from_address,
                clarification_followup_sent_at=now,
            )
        self._store.save_request(followup)
        return self._waiting_outcome(request_id, merge, extraction)

    def _send_unattended(self, request_id: str, message: OutboundMessage) -> None:
        """Send a client email the workflow sends on its own, mid-turn.

        Both callers send before anything of the turn is persisted, so when the
        provider refuses — an outage, a rejected token, a 400 on the message —
        the turn can be abandoned cleanly. The failure is translated into one
        narrow type so the caller can isolate *this message* (leave it
        unrecorded and hold it) instead of the error aborting the whole poll,
        which left the message unrecorded and re-extracted, paid, on every poll.
        Only the send itself is wrapped: anything else still propagates.
        """
        try:
            self._sink.send(message)
        except (TransientFailure, PermanentFailure, ContractViolation) as exc:
            permanent = not isinstance(exc, TransientFailure)
            self._emit(
                request_id,
                AuditEventType.OUTBOUND_UNAVAILABLE,
                {"error": type(exc).__name__, "permanent": permanent},
            )
            raise OutboundUnavailable(str(exc), permanent=permanent) from exc

    def _still_waiting(
        self, request_id: str, merge: MergeResult, extraction: ExtractionResult
    ) -> TurnOutcome:
        """A further non-answer arrived while the window is still open.

        Nothing to do, and doing nothing is the point: the one reminder already
        went out and its deadline still stands on the stored record, so a second
        reminder is exactly the loop this feature exists to avoid. No state and
        no deadline are rewritten; the router still records the message so it is
        not re-read, and the persisted deadline decides the eventual hand-over.
        """
        return self._waiting_outcome(request_id, merge, extraction)

    def _waiting_outcome(
        self, request_id: str, merge: MergeResult, extraction: ExtractionResult
    ) -> TurnOutcome:
        """A ``TurnOutcome`` for a request left waiting at ``CLARIFICATION_SENT``
        after a non-answer: no new draft, no escalation, nothing merged."""
        validation = self._validate(merge.record)
        analysis = identify_unresolved(validation, extraction, merge.conflicts)
        return TurnOutcome(
            request_id=request_id,
            state=RequestState.CLARIFICATION_SENT,
            record=merge.record,
            extraction=extraction,
            merge=merge,
            validation=validation,
            analysis=analysis,
            clarification=None,
            round_number=self._rounds.get(request_id, 0),
        )

    def _advance(
        self,
        request_id: str,
        current: RequestState,
        target: RequestState,
        *,
        verified_unsent_reply: bool = False,
    ) -> RequestState:
        if current is target:
            return current
        self._machine.assert_transition(
            current, target, verified_unsent_reply=verified_unsent_reply
        )
        self._emit(
            request_id,
            AuditEventType.STATE_CHANGED,
            {"from": current.value, "to": target.value},
        )
        return target

    def _today(self) -> date:
        return self._clock.now().date()

    def _validate(self, record: ShipmentRecord) -> ValidationResult:
        """Validate against today's date, so VR-13 (no past shipment date) applies."""
        return validate_shipment(record, today=self._today())

    def _resolve_ship_date(self, request_id: str, extraction: ExtractionResult) -> ExtractionResult:
        """Roll a past extracted ship date forward to its next occurrence, audited."""
        resolved = resolve_ship_date(extraction, today=self._today())
        if resolved is not extraction and resolved.ship_date.status is FieldStatus.INVALID:
            # The client wrote a past date with its year: kept, not rolled, and
            # asked about. Recorded as what it is rather than as a resolution.
            self._emit(
                request_id,
                AuditEventType.SHIP_DATE_IN_PAST,
                {
                    "stated": str(extraction.ship_date.value),
                    "today": self._today().isoformat(),
                    "year_written": True,
                },
            )
        elif resolved is not extraction:
            self._emit(
                request_id,
                AuditEventType.SHIP_DATE_YEAR_RESOLVED,
                {
                    "from": str(extraction.ship_date.value),
                    "to": str(resolved.ship_date.value),
                },
            )
        return resolved

    def _blank(self, request_id: str) -> ShipmentRecord:
        return ShipmentRecord(request_id=request_id, source=RequestSource.EMAIL)

    def _emit(self, request_id: str, event: AuditEventType, detail: dict[str, object]) -> None:
        """Record what happened.

        The audit trail is this layer's only observability channel — `pipeline`
        may not reach the application logger, and does not need to: everything
        worth recording here is a workflow event, not a diagnostic.

        Details carry field names, counts and states. Never the email body,
        never an address, never a credential. This is evidence that the workflow
        ran as designed, not a copy of the client's correspondence.
        """
        if self._audit is None:
            return
        self._audit.record(
            AuditEvent(request_id=request_id, event=event, at=self._clock.now(), detail=detail)
        )


def _stated_no_msds(extraction: ExtractionResult) -> bool:
    """Whether this email explicitly says there is no MSDS.

    Both shapes count: the contract's ``STATED False`` ("no MSDS available") and
    a model's ``DENIED`` for the same "no" — fix 1 carries both to
    ``msds_attached=False``. ``NOT_STATED`` (silent) and ``AMBIGUOUS`` do not.
    """
    field = extraction.msds_attached
    return field.status is FieldStatus.DENIED or (field.is_stated and field.value is False)


def _denial_note(fields: Sequence[FieldName]) -> str:
    """A deterministic operator-facing sentence for a client-denied required
    field. The wording carries no internal vocabulary beyond the field names,
    which the operator already sees on the record."""
    named = ", ".join(field.value for field in fields) or "a required detail"
    return (
        f"The client stated they cannot supply: {named}. Asking again will not "
        "resolve it — a person must decide whether to proceed."
    )


def _abandoned_note(analysis: UnresolvedAnalysis, rounds: int) -> str:
    """Operator-facing reason when the clarification budget is exhausted and the
    shipment is still incomplete. Names what is still open, like the other
    hand-over notes, so a MANUAL_REVIEW reached this way is never silent."""
    fields = [u.field.value for u in analysis.unresolved]
    named = ", ".join(fields) or "the outstanding details"
    return (
        f"After {rounds} clarification rounds the shipment still needs: {named}. "
        "Automated clarification has stopped; a person must decide how to proceed."
    )


def _abandoned_note_places(places: Sequence[UnresolvedPlace], rounds: int) -> str:
    """Operator-facing reason when a stated place cannot be resolved to an airport
    after the clarification budget is spent. Names the client's own wording, never
    a code — the same discipline as the other hand-over notes."""
    named = ", ".join(place.stated for place in places) or "the stated place"
    return (
        f"After {rounds} clarification rounds these place(s) still could not be "
        f"resolved to an airport: {named}. Automated clarification has stopped; a "
        "person must decide how to proceed."
    )


def _reply_subject(inbound: str, fallback: str) -> str:
    subject = inbound.strip() or fallback
    return subject if subject.lower().startswith("re:") else f"Re: {subject}"


def _violation_kind(exc: ContractViolation) -> str:
    """The content-free kind of an extraction contract violation, for the audit
    and the operator's note: the adapter's own fixed phrase before the first
    colon ("Model output did not satisfy the extraction contract"), never the
    detail after it, which can quote the model's output and so the client's
    words."""
    return str(exc).split(":", 1)[0].strip()[:120]


def _asked_item(unresolved: UnresolvedField) -> str:
    """One line of the "QUESTIONS THE DESK ASKED" context for the next reply.

    Most items read "Label: detail", where the detail is what the client wrote
    earlier ("Dimensions: 50 x 40 x 40" so a reply of "cm" is read against those
    numbers). A place is the exception: its detail is the wording we could NOT
    use ("Dubai International Airport"), and written as "Destination: Dubai
    International Airport" the model read it as the destination and discarded
    the client's actual answer ("dxb") — three rounds in a row, live
    2026-10-24, until the round budget handed the request to a person. For a
    place the question itself is the context, so the earlier wording appears
    only as the thing that could not be resolved.
    """
    if unresolved.field in (FieldName.ORIGIN, FieldName.DESTINATION):
        return unresolved.question
    if unresolved.detail:
        return f"{FIELD_LABELS[unresolved.field]}: {unresolved.detail}"
    return FIELD_LABELS[unresolved.field]


def _same_sender(sender: str, client: str) -> bool:
    """Whether a message's sender is the thread's client, ignoring case and
    surrounding space (the address part only; RawEmail already parsed it)."""
    return sender.strip().casefold() == client.strip().casefold()


def _accepts_client_reply(state: RequestState) -> bool:
    """Whether a client message can be merged into a request in ``state``.

    Read straight off the transition table — a turn moves the request to
    EXTRACTED, so only a state that may move there (or already is there) can
    take one. No new rule: this is the same check `_advance` makes, asked
    before the model call instead of after it.
    """
    return state is RequestState.EXTRACTED or RequestState.EXTRACTED in TRANSITIONS[state]

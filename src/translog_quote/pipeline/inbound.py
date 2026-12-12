"""Routing one inbound message to the request it belongs to.

    RawEmail -> CorrelationPolicy -> existing request_id | new request | refuse
             -> ClarificationWorkflow.handle
             -> record the message id on that request's thread

The step that was missing between "an email arrived" and "process it as request
R-123". Until now every caller supplied a ``request_id`` it had invented; this
module is where that identity is *decided*, once, by the policy — and where the
thread is recorded so the next reply can be placed against it.

It orchestrates and stores; it decides nothing. The correlation rule lives in
``domain.conversation``, the merge rule in ``domain.shipment``, and neither is
restated here. What this module owns is the consequence of a refusal: an
ambiguous message is not handed to the workflow at all, so there is no path by
which a message the policy could not place reaches a shipment record.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from translog_quote.domain.conversation import AmbiguousCorrelation, NewRequest, Thread
from translog_quote.domain.conversation.intent import (
    MailIntent,
    current_message,
)
from translog_quote.domain.conversation.successor import (
    REOPENABLE_STATES,
    is_acknowledgement_only,
    parse_successor,
    root_of,
    successor_id,
)
from translog_quote.domain.email.facts import NO_FACTS, InboundFacts, safe_header_text
from translog_quote.domain.extraction import ExtractionResult, FieldStatus
from translog_quote.errors import IllegalTransition
from translog_quote.pipeline.intent_decider import IntentDecider, LegacyIntentDecider

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import date

    from translog_quote.domain.clarification import ClarificationMessage, UnresolvedPlace
    from translog_quote.domain.clarification.pending import PendingDraft
    from translog_quote.domain.conversation import CorrelationPolicy
    from translog_quote.domain.email import RawEmail
    from translog_quote.domain.quotation import Approved
    from translog_quote.domain.workflow import QuotationRequest
    from translog_quote.pipeline.clarification_loop import ClarificationWorkflow, TurnOutcome
    from translog_quote.ports import StorePort


@dataclass(frozen=True, slots=True)
class RoutedMessage:
    """What routing decided about one inbound message, and what came of it.

    ``outcome`` is ``None`` exactly when the message was refused: nothing was
    extracted, nothing was merged, and no request was touched.
    """

    request_id: str | None
    is_reply: bool
    """True when the policy placed this message on an *existing* request."""

    needs_manual_review: bool
    outcome: TurnOutcome | None = None
    reason: str = ""
    """Why a refused message was refused. Empty when it was routed."""

    ignored: bool = False
    """This message is not a Translog quotation request or a reply to one — an
    unrelated email (a newsletter, a receipt, an automated notification) that
    reached the mailbox. It was recorded as *seen* (so it is never re-examined)
    but produced no request, no extraction beyond recognition, no clarification,
    no rate search, and appears nowhere on the dashboard."""

    updates_request: bool = False
    """The workflow saved a change to the request (a note or a hand-over) even
    though the message itself was not extracted. The caller must persist the
    request, not only the thread (M2-A)."""

    reopened_from: str | None = None
    """Set when this message opened, or belongs to, a linked successor of a
    settled request: the request it reopened (M2-A, G5)."""

    candidates: tuple[str, ...] = ()
    """For an ambiguous message: the requests its headers point at, sorted. Only
    ever a list for a person to choose from; nothing was merged into any of them."""

    @property
    def was_refused(self) -> bool:
        return self.outcome is None


NEW_ENQUIRY = "<new-enquiry>"
"""``resolved_to`` value meaning a person decided the message starts a new request."""


def is_shipment_status(subject: str) -> bool:
    """Recognize the carrier's status alerts, not ordinary rate enquiries."""
    return bool(re.match(r"^\s*status\s+notification\s+for\b", subject, re.IGNORECASE))


class InboundRouter:
    """Correlates inbound mail, then drives the existing clarification loop.

    ``new_request_id`` decides what a first-contact enquiry is called. It is a
    caller's concern, not a domain rule — a demo wants a deterministic id
    derived from the message, and production will want one from its own
    numbering — so it is injected rather than invented here.
    """

    def __init__(
        self,
        *,
        policy: CorrelationPolicy,
        workflow: ClarificationWorkflow,
        store: StorePort,
        new_request_id: Callable[[RawEmail], str],
        intent_decider: IntentDecider | None = None,
    ) -> None:
        self.followup_aliases: dict[str, str] = {}
        # M2-B, plan §8.5: the legacy decider is today's regex reading, bit for
        # bit. Nothing constructs another one outside tests (mode ``off``).
        self._intent: IntentDecider = intent_decider or LegacyIntentDecider()
        self.non_quotation_ids: set[str] = set()
        self._policy = policy
        self._workflow = workflow
        self._store = store
        self._new_request_id = new_request_id

    def route(
        self,
        email: RawEmail,
        *,
        unsent_reply_to: str | None = None,
        facts: InboundFacts = NO_FACTS,
        resolved_to: str | None = None,
    ) -> RoutedMessage:
        """Place one message and process it. Never merges into a maybe.

        ``resolved_to`` is a named person's decision about an ambiguous message
        (:data:`NEW_ENQUIRY` or the id of one of its candidates). It replaces the
        correlation step only; everything after it runs exactly as for any reply.
        The router still never chooses by itself.

        ``facts`` is what the mail adapter saw that ``RawEmail`` cannot carry:
        attachments and the auto-submitted marker (M2-A). They only ever make a
        message *more* visible to a person. They never exclude or send.
        """
        threads = tuple(
            t.model_copy(
                update={"request_id": self.followup_aliases.get(t.request_id, t.request_id)}
            )
            for t in self._store.all_threads()
        )
        decision = self._policy.correlate(email, threads)
        if resolved_to is not None:
            decision = NewRequest() if resolved_to == NEW_ENQUIRY else resolved_to
        if isinstance(decision, str):
            decision = self.followup_aliases.get(decision, decision)
            # A reply into a conversation that was reopened goes to its newest
            # successor, which is where a person is now handling it.
            decision = self._latest_successor(decision)
        if unsent_reply_to is not None and decision != unsent_reply_to:
            raise IllegalTransition("Reply does not correlate to the selected unsent draft")

        if isinstance(decision, AmbiguousCorrelation):
            # Deliberately not handed to the workflow. A message that cannot be
            # placed is not extracted, not merged, and not recorded against any
            # thread — recording it would be the same guess, one layer down.
            return RoutedMessage(
                request_id=None,
                is_reply=False,
                needs_manual_review=True,
                reason=(
                    "The reply's headers place it in more than one known request. "
                    "A person must decide which enquiry it answers."
                ),
                candidates=decision.candidates,
            )

        subject = (
            "Re: " + email.subject if (email.in_reply_to or email.references) else email.subject
        )
        linked = self._store.get_request(decision) if isinstance(decision, str) else None
        reading = self._intent.read(
            email,
            subject=subject,
            linked=linked,
            correlated=isinstance(decision, str),
            facts=facts,
        )
        intent = reading.intent
        if unsent_reply_to is not None and not email.body_text.strip():
            raise IllegalTransition("A reply without readable text cannot replace an unsent draft")
        if unsent_reply_to is not None and intent is MailIntent.OPERATIONAL:
            raise IllegalTransition("Operational correspondence cannot replace an unsent draft")
        if intent is MailIntent.QUOTATION and (
            reading.new_quotation
            or isinstance(decision, str)
            and decision in self.non_quotation_ids
        ):
            # A new shipment explicitly requested inside an old conversation
            # retains a separate identity and cannot overwrite its predecessor.
            if unsent_reply_to is not None:
                raise IllegalTransition("The selected reply requests a separate quotation")
            decision = NewRequest()

        # M2-A, G5: a person's reply to a settled request reopens it as a linked
        # successor, before any branch below can record it silently. A new
        # shipment in the same thread was already split off above and stays new
        # business. Robot replies and pure acknowledgements stay on the original.
        existing = self._store.get_request(decision) if isinstance(decision, str) else None
        if (
            isinstance(decision, str)
            and existing is not None
            and existing.state in REOPENABLE_STATES
            and unsent_reply_to is None
        ):
            if (
                facts.auto_submitted
                or _is_automated_sender(email)
                or (
                    is_acknowledgement_only(current_message(email.body_text))
                    and not facts.has_attachments
                )
            ):
                outcome = self._workflow.note_after_close(decision, email)
                self._record(decision, email.message_id)
                return RoutedMessage(
                    request_id=decision,
                    is_reply=True,
                    needs_manual_review=False,
                    outcome=outcome,
                    ignored=True,
                    reason="Acknowledgement or automatic reply after closure: shown on the "
                    "settled request, not reopened.",
                )
            return self._reopen(decision, existing, email, facts)

        # M2-A, G7: a reply with no readable text (an attachment only) is never
        # read with the model and never spends a clarification round.
        if isinstance(decision, str) and existing is not None and not email.body_text.strip():
            note = _unread_reply_note(email, facts)
            outcome = self._workflow.unread_reply(decision, email, note=note)
            self._record(decision, email.message_id)
            return RoutedMessage(
                request_id=decision,
                is_reply=True,
                needs_manual_review=True,
                outcome=outcome,
                ignored=outcome.reply_not_accepted,
                reason="Reply without readable text: kept for a person.",
                updates_request=True,
            )

        is_reply = not isinstance(decision, NewRequest)
        if isinstance(decision, str) and (existing is None or intent is MailIntent.OPERATIONAL):
            if existing is None and (intent is MailIntent.QUOTATION or not email.body_text.strip()):
                # A genuine RFQ can follow a thread recorded only as operations.
                decision = NewRequest()
                is_reply = False
            elif existing is not None:
                # M2-A: an operational reply ("please book", "cargo is ready") on
                # an open request is shown on it, but changes nothing: it is not
                # extracted and it never starts pricing or delivery.
                outcome = self._workflow.note_after_close(decision, email)
                self._record(decision, email.message_id)
                return RoutedMessage(
                    request_id=decision,
                    is_reply=True,
                    needs_manual_review=False,
                    outcome=outcome,
                    ignored=True,
                    reason="Operational follow-up shown on the request; shipment facts unchanged.",
                )
            else:
                self._record(decision, email.message_id)
                return RoutedMessage(
                    request_id=decision,
                    is_reply=True,
                    needs_manual_review=False,
                    ignored=True,
                    reason="Conversation follow-up recorded without modifying shipment facts.",
                )

        # Facts never exclude a first contact that has text: whether it is an
        # enquiry is decided below exactly as before M2-A. They only keep an
        # automatic reply with no text from being held for a person.
        automated = _is_automated_sender(email)
        if (
            isinstance(decision, NewRequest)
            and not email.body_text.strip()
            and (automated or facts.auto_submitted)
        ):
            # An automatic reply with nothing but an attachment: not read, not
            # held, not sent to the model. Recorded as seen.
            request_id = self._new_request_id(email)
            self._record(request_id, email.message_id)
            return RoutedMessage(
                request_id=request_id,
                is_reply=False,
                needs_manual_review=False,
                ignored=True,
                reason="Ignored: automatic reply without text.",
            )
        if (
            isinstance(decision, NewRequest)
            and not (automated or facts.auto_submitted)
            and not email.body_text.strip()
        ):
            # M2-A, G7/G15: an attachment-only first contact may be a genuine
            # RFQ. It is never discarded and never read by the model here.
            request_id = self._new_request_id(email)
            outcome = self._workflow.hold_visible(
                request_id, email, note=_attachment_note(facts), reason="attachment_only"
            )
            self._record(request_id, email.message_id)
            return RoutedMessage(
                request_id=request_id,
                is_reply=False,
                needs_manual_review=True,
                outcome=outcome,
                reason="Attachment-only message kept for a person.",
            )
        if (
            isinstance(decision, NewRequest)
            and not (automated or is_shipment_status(email.subject))
            and intent is not MailIntent.QUOTATION
        ):
            if intent is MailIntent.OPERATIONAL:
                request_id = self._new_request_id(email)
                if (
                    (email.in_reply_to or email.references)
                    and not self._knows_a_parent(email)
                    and self._is_known_customer(email)
                ):
                    # M2-A, G16: a known customer's operational reply whose
                    # original is not in this mailbox may concern a live booking.
                    # Kept for a person, never matched to an enquiry by subject.
                    # A reply from an unknown sender (a carrier answering our
                    # own request) stays recorded only, as before.
                    outcome = self._workflow.hold_visible(
                        request_id,
                        email,
                        note=_missing_original_note(email),
                        reason="original_not_found",
                    )
                    self._record(request_id, email.message_id)
                    return RoutedMessage(
                        request_id=request_id,
                        is_reply=False,
                        needs_manual_review=True,
                        outcome=outcome,
                        reason="Kept for a person: original not found.",
                    )
                self._record(request_id, email.message_id)
                return RoutedMessage(
                    request_id=request_id,
                    is_reply=False,
                    needs_manual_review=False,
                    ignored=True,
                    reason="Operational correspondence recorded without a quotation request.",
                )
            request_id = self._new_request_id(email)
            outcome = self._workflow.hold_for_intent_review(request_id, email)
            if outcome.is_non_enquiry:
                kept = self._keep_if_actionable(request_id, email, facts)
                if kept is not None:
                    return kept
            self._record(request_id, email.message_id)
            return RoutedMessage(
                request_id=request_id,
                is_reply=False,
                needs_manual_review=not outcome.is_non_enquiry,
                outcome=outcome,
                ignored=outcome.is_non_enquiry,
                reason="Quotation intent or original conversation requires review.",
            )

        # A NEW message from an automated/bulk sender is not a quotation enquiry
        # and cannot be a reply to one. Recognise it here, before the model is
        # ever called, so unrelated mail — a no-reply notification, a newsletter,
        # a receipt — creates no request, runs no extraction, writes no audit; it
        # is only recorded as *seen* so it is never re-examined. Replies are
        # exempt: a reply always belongs to a known thread and must continue.
        if not is_reply and (automated or is_shipment_status(email.subject)):
            request_id = self._new_request_id(email)
            self._record(request_id, email.message_id)
            return RoutedMessage(
                request_id=request_id,
                is_reply=False,
                needs_manual_review=False,
                ignored=True,
                reason="Ignored: automated mail or shipment status notification.",
            )

        request_id = self._new_request_id(email) if isinstance(decision, NewRequest) else decision

        outcome = self._workflow.handle(request_id, email, unsent_reply=unsent_reply_to is not None)

        # A reply to a request that can no longer take one (validated, quoted,
        # closed, with a person). The workflow did not call the model and changed
        # nothing; recorded so it is never re-read, and — because it is recorded
        # against the request it answered — never mistaken for a new enquiry.
        if outcome.reply_not_accepted:
            self._record(request_id, email.message_id)
            return RoutedMessage(
                request_id=request_id,
                is_reply=is_reply,
                needs_manual_review=False,
                outcome=outcome,
                ignored=True,
                reason=(
                    f"Reply to a request in state {outcome.state.value}, which no longer "
                    "takes clarification answers: recorded, not extracted."
                ),
            )

        # A first-contact message that stated no shipment detail at all is
        # unrelated mail, recognised by content in the workflow — unless it
        # carries an attachment or replies to a conversation we cannot find,
        # in which case a person must see it (M2-A, G7 and G16).
        if outcome.is_non_enquiry:
            kept = self._keep_if_actionable(request_id, email, facts, outcome.extraction)
            if kept is not None:
                return kept
            self._record(request_id, email.message_id)
            return RoutedMessage(
                request_id=request_id,
                is_reply=is_reply,
                needs_manual_review=False,
                outcome=outcome,
                ignored=True,
                reason="Ignored: stated no shipment detail, not a quotation enquiry.",
            )

        self._record(request_id, email.message_id)
        return RoutedMessage(
            request_id=request_id,
            is_reply=is_reply,
            needs_manual_review=outcome.needs_a_person,
            outcome=outcome,
        )

    def _keep_if_actionable(
        self,
        request_id: str,
        email: RawEmail,
        facts: InboundFacts,
        extraction: ExtractionResult | None = None,
    ) -> RoutedMessage | None:
        """A first contact that stated no shipment detail is still kept for a
        person when it carries an attachment, when it replies to a message
        this mailbox does not have (incomplete history, G16), or when every
        detail it gave was ambiguous (it may be a real enquiry the model could
        not read with confidence). It is never matched to another enquiry by
        subject, and never counted until a person confirms it. Robot replies
        stay excluded."""
        if facts.auto_submitted or _is_automated_sender(email):
            return None
        if facts.has_attachments:
            note, reason = _attachment_note(facts), "attachment_not_read"
        elif (email.in_reply_to or email.references) and not self._knows_a_parent(email):
            note, reason = _missing_original_note(email), "original_not_found"
        elif extraction is not None and extraction.fields_by_status(FieldStatus.AMBIGUOUS):
            note, reason = _ambiguous_note(), "details_ambiguous"
        else:
            return None
        # hold_for_intent_review/handle already recorded EMAIL_RECEIVED.
        outcome = self._workflow.hold_visible(
            request_id, email, note=note, reason=reason, emit_received=False
        )
        self._record(request_id, email.message_id)
        return RoutedMessage(
            request_id=request_id,
            is_reply=False,
            needs_manual_review=True,
            outcome=outcome,
            reason="Kept for a person: " + reason.replace("_", " ") + ".",
        )

    def _knows_a_parent(self, email: RawEmail) -> bool:
        parents = {email.in_reply_to, *email.references} - {None}
        return any(parents.intersection(t.message_ids) for t in self._store.all_threads())

    def _successors(self, original: str) -> list[tuple[int, str]]:
        """Saved successors of ``original``, oldest first. Read from durable
        request state (seeded into the working store on start), so a restart,
        or a crash between saving a successor and recording its thread, never
        numbers a second successor for the same original."""
        found = {
            (parsed[1], r.request_id)
            for r in self._store.all_requests()
            if (parsed := parse_successor(r.request_id)) is not None and parsed[0] == original
        }
        return sorted(found)

    def _is_known_customer(self, email: RawEmail) -> bool:
        """The sender has written an enquiry to this mailbox before."""
        sender = email.from_address.strip().casefold()
        return any(
            r.client_address.strip().casefold() == sender for r in self._store.all_requests()
        )

    def _latest_successor(self, request_id: str) -> str:
        chain = self._successors(root_of(request_id))
        return chain[-1][1] if chain else request_id

    def _reopen(
        self, decision: str, existing: QuotationRequest, email: RawEmail, facts: InboundFacts
    ) -> RoutedMessage:
        original = root_of(decision)
        chain = self._successors(original)
        # Idempotent on the triggering message: a successor whose thread starts
        # with this message, or whose saved note names it, already answers it.
        for _, sid in chain:
            thread = next((t for t in self._store.all_threads() if t.request_id == sid), None)
            stored = self._store.get_request(sid)
            opened_by = thread.message_ids[0] if thread and thread.message_ids else None
            if opened_by == email.message_id or (
                thread is None
                and stored is not None
                and any(safe_header_text(email.message_id) in n for n in stored.manual_review_notes)
            ):
                self._record(sid, email.message_id)
                return RoutedMessage(
                    request_id=sid,
                    is_reply=True,
                    needs_manual_review=False,
                    ignored=True,
                    reason="Already reopened for this message.",
                    reopened_from=decision,
                )
        self._workflow.note_after_close(decision, email)
        successor = successor_id(original, (chain[-1][0] + 1) if chain else 1)
        note = _reopen_note(decision, email, facts)
        outcome = self._workflow.open_successor(successor, existing, email, note=note)
        self._record(successor, email.message_id)
        return RoutedMessage(
            request_id=successor,
            is_reply=True,
            needs_manual_review=True,
            outcome=outcome,
            reason=f"Customer wrote after {decision} was settled: reopened for a person.",
            reopened_from=decision,
        )

    def already_processed(self, message_id: str) -> bool:
        """Whether this message is already recorded against some request.

        A read of the same threads correlation matches against, so "seen" means
        exactly what it means to the policy. Callers use it to skip a message a
        previous run already handled: re-handling one would call the model
        again, redraft a clarification that has already gone out, and — because
        the transition table forbids NEEDS_INFO -> EXTRACTED — could not
        legally advance the request anyway.

        It reports; it refuses nothing. `route` is unchanged, so a caller that
        does not ask still gets the previous behaviour.
        """
        return any(message_id in thread.message_ids for thread in self._store.all_threads())

    def draft_envelope(self, request_id: str) -> tuple[PendingDraft, int]:
        return self._workflow.draft_envelope(request_id)

    def restore_draft(self, request_id: str, draft: PendingDraft, round_number: int) -> None:
        self._workflow.restore_draft(request_id, draft, round_number)

    def pending_draft(self, request_id: str) -> ClarificationMessage | None:
        """The draft holding this request at NEEDS_INFO, if there is one."""
        return self._workflow.pending_draft(request_id)

    def request_ship_date_clarification(
        self,
        request_id: str,
        stated: date,
        *,
        to_address: str,
        subject: str,
        in_reply_to: str,
    ) -> ClarificationMessage | None:
        """Draft a date clarification for a validated request whose shipment
        date has passed. A pass-through, like `request_location_clarification`."""
        return self._workflow.request_ship_date_clarification(
            request_id,
            stated,
            to_address=to_address,
            subject=subject,
            in_reply_to=in_reply_to,
        )

    def request_location_clarification(
        self,
        request_id: str,
        unresolved: Sequence[UnresolvedPlace],
        *,
        to_address: str,
        subject: str,
        in_reply_to: str,
    ) -> ClarificationMessage | None:
        """Draft a location clarification for a request the rate-search step
        could not resolve. A pass-through, like `approve`: the router owns no
        decision here, it only saves the caller reaching into the workflow."""
        return self._workflow.request_location_clarification(
            request_id,
            unresolved,
            to_address=to_address,
            subject=subject,
            in_reply_to=in_reply_to,
        )

    def sweep_followup_deadlines(self) -> tuple[str, ...]:
        """Escalate any request whose 30-minute follow-up window has lapsed.

        A pass-through to the workflow, like the others: the router owns no
        decision here, it only saves the caller reaching into the workflow. The
        caller (the poll) uses the returned ids to mirror each hand-over into its
        own view and commit it durably."""
        return self._workflow.sweep_followup_deadlines()

    def approve(self, request_id: str, *, by: str, body_text: str = "") -> Approved:
        """Release a held draft on a named person's authority.

        A pass-through to the gate rather than a second gate: the router does
        not decide anything about approval, it only saves callers from reaching
        around it into the workflow. `by` stays required all the way down.
        """
        return self._workflow.approve_clarification(request_id, by=by, body_text=body_text)

    def close_clarification(self, request_id: str, *, by: str, note: str = "") -> None:
        """Close a request without sending its held draft. A pass-through, like
        ``approve``: the decision is the named person's, not the router's."""
        self._workflow.close_clarification(request_id, by=by, note=note)

    def _record(self, request_id: str, message_id: str) -> None:
        """Append this message to the request's thread.

        The thread is what the next reply correlates against, so it is written
        after the message has been processed rather than before: a message that
        failed to extract has not been seen, and should not silently become a
        correlation anchor.
        """
        existing = next((t for t in self._store.all_threads() if t.request_id == request_id), None)
        known = existing.message_ids if existing else ()
        if message_id in known:
            return  # the same message processed twice adds no new anchor
        self._store.save_thread(Thread(request_id=request_id, message_ids=(*known, message_id)))


#: Local parts that only ever belong to automated or bulk senders — never a
#: person sending a shipment enquiry. Deliberately conservative: a real client
#: address is never mistaken for one, and anything this misses is still caught by
#: the content check (a first-contact message stating no shipment is not an
#: enquiry). The recognition is by sender, not by subject, so an unusual subject
#: never hides a real enquiry and the word "quotation" never conjures one.
_AUTOMATED_LOCAL_PARTS = frozenset(
    {
        "no-reply",
        "noreply",
        "no_reply",
        "donotreply",
        "do-not-reply",
        "do_not_reply",
        "notify",
        "notification",
        "notifications",
        "alert",
        "alerts",
        "mailer",
        "mailer-daemon",
        "postmaster",
        "bounce",
        "bounces",
        "newsletter",
        "news",
        "updates",
    }
)

#: Substrings that mark an automated local part even inside a composite one
#: (e.g. "noreply.paytm", "paytm-notifications", "do-not-reply+promo").
_AUTOMATED_MARKERS = ("noreply", "donotreply", "notification", "mailerdaemon")


def _is_automated_sender(email: RawEmail) -> bool:
    """Whether the sender is an automated/bulk address that never sends a
    quotation enquiry. Matched on the address's local part, case-insensitively,
    both as a whole and with separators collapsed, so ``no-reply@…``,
    ``notifications@…`` and ``do-not-reply+x@…`` are recognised while an ordinary
    client address is not."""
    address = email.from_address.strip().lower()
    local = address.split("@", 1)[0] if "@" in address else address
    if local in _AUTOMATED_LOCAL_PARTS:
        return True
    collapsed = local.replace("-", "").replace("_", "").replace(".", "")
    return any(marker in collapsed for marker in _AUTOMATED_MARKERS)


#: The phrase the desk reads to list a request for review without counting it as
#: a received enquiry (``live_serialize.counts_as_enquiry``,
#: ``intent_review_required``). Every visibility hold below carries it.
INTENT_REVIEW_PHRASE = "Quotation intent or original conversation requires review"


def _attachment_note(facts: InboundFacts) -> str:
    listed = facts.describe_attachments() or "an attachment"
    return (
        f"{INTENT_REVIEW_PHRASE}: the message carries attachments that were not used "
        f"automatically ({listed}). Open it in Gmail. Nothing was extracted, priced or sent."
    )


def _ambiguous_note() -> str:
    return (
        f"{INTENT_REVIEW_PHRASE}: the message gave shipment details that could not be read "
        "unambiguously. Open it in Gmail. Nothing was priced or sent."
    )


def _missing_original_note(email: RawEmail) -> str:
    parent = safe_header_text(
        email.in_reply_to or (email.references[-1] if email.references else "")
    )
    return (
        f"{INTENT_REVIEW_PHRASE}: it replies to a message this mailbox does not have "
        f"({parent}). Find the original conversation by hand; it was not matched by "
        "subject. Nothing was extracted, priced or sent."
    )


def _unread_reply_note(email: RawEmail, facts: InboundFacts) -> str:
    listed = facts.describe_attachments() or "no readable text"
    return (
        f"The client replied without readable text ({safe_header_text(email.message_id)}; "
        f"{listed}). "
        "Read it in Gmail before continuing: it was not extracted."
    )


def _reopen_note(original: str, email: RawEmail, facts: InboundFacts) -> str:
    extra = f" Attachments: {facts.describe_attachments()}." if facts.has_attachments else ""
    # The intent-review phrase keeps a successor listed but uncounted on this
    # desk *and* on the rollback desk (c10d3b2 reads the same phrase), so a
    # rollback cannot inflate received enquiries (plan §13.7).
    return (
        f"{INTENT_REVIEW_PHRASE}: reopened from {original}. The customer wrote again "
        "after it was settled "
        f"({safe_header_text(email.message_id)}). Read the reply and decide by hand; "
        "nothing is priced or "
        f"sent automatically from a reopened request.{extra}"
    )

"""The language-model boundary."""

from __future__ import annotations

from typing import Protocol

from translog_quote.domain.conversation.observation import ConversationView, ObservationSet
from translog_quote.domain.decision import ClientIntent
from translog_quote.domain.extraction import ExtractionResult


class ExtractionPort(Protocol):
    """Turning unstructured email into structured fields.

    The only boundary in the system behind which a language model is called. Both
    methods report what the text *says*; neither decides what happens next.

    ``extract_shipment`` returns an ``ExtractionResult`` rather than the canonical
    ``ExtractedFields``. The extra width is the point: the result records *why* a
    field is empty — silent, denied, ambiguous — and the canonical record cannot.
    `domain.extraction.to_extracted_fields` narrows one into the other when the
    caller is ready to lose that distinction.

    Implementations must never fill a field the email did not state (BR-7), and
    must raise ContractViolation rather than return a partial parse: half a
    shipment record is more dangerous than none, because validation would pass it.
    Model output that cannot be parsed into an ``ExtractionResult`` is a failure
    of the model, not an empty extraction, and must not be reported as one.
    """

    def extract_shipment(
        self,
        text: str,
        *,
        asked_about: tuple[str, ...] = (),
        subject: str | None = None,
    ) -> ExtractionResult:
        """``asked_about`` lists what the clarification this ``text`` replies
        to asked (see ``QuotationRequest.asked_about``), so a short answer can be
        read against its question. Empty for a first message.

        ``subject`` is the email's subject line, passed only on a first message:
        it often carries shipment details ("Quote DEL->AMS 400kg") and is read
        alongside the body. ``None`` on a reply, where the subject is a stale
        "Re:" echo and the body stands alone."""
        ...

    def read_client_intent(self, text: str) -> ClientIntent: ...


class ConversationObserver(Protocol):
    """Typed, evidence-cited observations about a conversation (plan §6.1).

    Kept apart from ``ExtractionPort`` so that every existing extractor, real
    or fake, is unaffected: an observer is optional, and without one the
    router behaves exactly as before. An implementation reports what messages
    *say*, each claim with a verbatim span. It never returns a decision, and
    everything it returns is checked again by ``domain.conversation.evidence``.

    Must raise ``ContractViolation`` for unparseable output and
    ``TransientFailure`` when the model cannot be reached; neither ever becomes
    an exclusion.
    """

    def observe_conversation(self, view: ConversationView) -> ObservationSet: ...

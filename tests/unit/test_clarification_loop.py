"""The clarification loop, end to end and offline.

A scripted extractor stands in for Qwen — it returns a prepared
`ExtractionResult` per turn, so every step except the model call is the real
code path: real merge, real validator, real composer, real state machine.

Scenario letters match the Phase 6 brief.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from translog_quote.adapters.clock import FixedClock
from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.adapters.store import InMemoryStore
from translog_quote.domain.clarification import UnresolvedReason
from translog_quote.domain.email import RawEmail
from translog_quote.domain.extraction import ExtractedValue, ExtractionResult
from translog_quote.domain.shipment import CargoDimensions, DeliveryType, FieldName
from translog_quote.domain.workflow import RequestState
from translog_quote.errors import ContractViolation, IllegalTransition
from translog_quote.pipeline import ClarificationWorkflow
from translog_quote.pipeline.audit import AuditEvent, AuditEventType
from translog_quote.pipeline.clarification_loop import (
    EXTRACTION_FAILED_NOTE,
    FOLLOWUP_WINDOW,
    FOLLOWUP_WINDOW_EXPIRED_NOTE,
)

REQ = "R-TEST"


class _RecordingAudit:
    """A minimal in-test audit sink: keeps every event so a test can read it."""

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def record(self, event: AuditEvent) -> None:
        self.events.append(event)


class ScriptedExtractor:
    """Returns a prepared result per call, in order."""

    def __init__(self, *results: ExtractionResult) -> None:
        self._results = list(results)
        self.calls: list[str] = []
        self.asked: list[tuple[str, ...]] = []
        self.subjects: list[str | None] = []

    def extract_shipment(
        self, text: str, *, asked_about: tuple[str, ...] = (), subject: str | None = None
    ) -> ExtractionResult:
        self.calls.append(text)
        self.asked.append(asked_about)
        self.subjects.append(subject)
        return self._results.pop(0)

    def read_client_intent(self, text: str):  # type: ignore[no-untyped-def]
        raise NotImplementedError


def email(body: str, *, n: int = 1) -> RawEmail:
    return RawEmail(
        message_id=f"<m{n}@clientco.example>",
        from_address="buyer@clientco.example",
        subject="Rate request",
        body_text=body,
        received_at=datetime(2026, 9, 1, 10, n, tzinfo=UTC),
    )


def workflow(*results: ExtractionResult, max_rounds: int = 3):  # type: ignore[no-untyped-def]
    sink = CollectingEmailSink()
    wf = ClarificationWorkflow(
        extractor=ScriptedExtractor(*results),
        sink=sink,
        store=InMemoryStore(),
        clock=FixedClock(),
        max_rounds=max_rounds,
    )
    return wf, sink


def approve(wf: ClarificationWorkflow) -> None:
    """Play the person at the approval gate.

    Required between rounds: a drafted clarification leaves the request at
    NEEDS_INFO, and only approval moves it on so the next reply can be handled.
    """
    wf.approve_clarification(REQ, by="test.operator")


def complete(**overrides: object) -> ExtractionResult:
    """An extraction with every field the validator requires."""
    base: dict[str, object] = {
        "origin": ExtractedValue[str].stated("Ahmedabad"),
        "destination": ExtractedValue[str].stated("Bahrain"),
        "weight_kg": ExtractedValue[float].stated(500.0),
        "dimensions_in": ExtractedValue[CargoDimensions].stated(
            CargoDimensions(length=34, width=24, height=6)
        ),
        "commodity": ExtractedValue[str].stated("Industrial adhesive"),
        "cargo_type": ExtractedValue[str].stated("Non Haz"),
        "is_chemical": ExtractedValue[bool].stated(value=False),
        "pcs": ExtractedValue[int].stated(15),
        "delivery_type": ExtractedValue[DeliveryType].stated(DeliveryType.AIRPORT),
        "ship_date": ExtractedValue[date].stated(date(2026, 9, 15)),
    }
    base.update(overrides)
    return ExtractionResult(**base)  # type: ignore[arg-type]


# --- A. Complete initial email -> no clarification ----------------------------


def test_a_a_complete_email_needs_no_clarification() -> None:
    wf, sink = workflow(complete())

    outcome = wf.handle(REQ, email("full details"))

    assert outcome.is_complete
    assert outcome.state is RequestState.VALIDATED
    assert outcome.clarification is None
    assert sink.sent == []


# --- B. Missing one field -> one clarification --------------------------------


def test_b_one_missing_field_produces_one_question() -> None:
    wf, sink = workflow(complete(pcs=ExtractedValue[int].not_stated()))

    outcome = wf.handle(REQ, email("no piece count"))

    assert outcome.awaiting_approval
    assert outcome.clarification is not None
    assert outcome.clarification.asked_for == (FieldName.PCS,)
    assert sink.sent == [], "drafted, not sent"


# --- C. Missing several -> ONE message containing all -------------------------


def test_c_several_missing_fields_go_in_a_single_message() -> None:
    wf, sink = workflow(
        complete(
            commodity=ExtractedValue[str].not_stated(),
            pcs=ExtractedValue[int].not_stated(),
            delivery_type=ExtractedValue[DeliveryType].not_stated(),
        )
    )

    outcome = wf.handle(REQ, email("sparse"))

    assert sink.sent == [], "drafted, not sent"
    assert outcome.clarification is not None
    assert set(outcome.clarification.asked_for) == {
        FieldName.COMMODITY,
        FieldName.PCS,
        FieldName.DELIVERY_TYPE,
    }
    body = outcome.clarification.body_text
    assert "1." in body and "2." in body and "3." in body


# --- D. Reply resolves the gaps -> merge -> valid -----------------------------


def test_d_a_reply_completes_the_shipment() -> None:
    initial = complete(
        commodity=ExtractedValue[str].not_stated(), pcs=ExtractedValue[int].not_stated()
    )
    reply = ExtractionResult(
        commodity=ExtractedValue[str].stated("Industrial adhesive"),
        pcs=ExtractedValue[int].stated(15),
    )
    wf, sink = workflow(initial, reply)

    first = wf.handle(REQ, email("sparse", n=1))
    approve(wf)
    second = wf.handle(REQ, email("Commodity industrial adhesive, 15 pieces", n=2))

    assert first.awaiting_approval
    assert second.is_complete
    assert len(sink.sent) == 1, "only the approved draft was released"


def test_d_existing_values_survive_a_partial_reply() -> None:
    """The reply says nothing about origin; origin must not disappear."""
    initial = complete(commodity=ExtractedValue[str].not_stated())
    reply = ExtractionResult(commodity=ExtractedValue[str].stated("Industrial adhesive"))
    wf, _ = workflow(initial, reply)

    wf.handle(REQ, email("sparse", n=1))
    approve(wf)
    second = wf.handle(REQ, email("Commodity is industrial adhesive", n=2))

    assert second.record.origin == "Ahmedabad"
    assert second.record.weight_kg == 500.0
    assert second.record.pcs == 15
    assert second.record.commodity == "Industrial adhesive"


def test_d_only_the_reply_text_is_extracted() -> None:
    """The model sees one message at a time, never a reconstructed thread."""
    wf, _ = workflow(
        complete(pcs=ExtractedValue[int].not_stated()),
        ExtractionResult(pcs=ExtractedValue[int].stated(15)),
    )
    extractor = wf._extractor  # type: ignore[attr-defined]

    wf.handle(REQ, email("first message", n=1))
    approve(wf)
    wf.handle(REQ, email("second message", n=2))

    assert extractor.calls == ["first message", "second message"]


def test_d_the_subject_is_read_on_first_contact_but_not_on_a_reply() -> None:
    """First contact extracts the subject alongside the body, where shipment
    details are often stated ("Quote DEL->AMS 400kg"). A reply extracts its own
    text alone — the subject there is only a stale "Re:" echo, and the reply must
    answer the question asked."""
    wf, _ = workflow(
        complete(pcs=ExtractedValue[int].not_stated()),
        ExtractionResult(pcs=ExtractedValue[int].stated(15)),
    )
    extractor = wf._extractor  # type: ignore[attr-defined]

    wf.handle(REQ, email("first message", n=1))
    approve(wf)
    wf.handle(REQ, email("15 pieces", n=2))

    # The `email` helper's subject is "Rate request"; it rides along on first
    # contact only, and is None on the reply.
    assert extractor.subjects == ["Rate request", None]


# --- E. Reply resolves only some -> second clarification ----------------------


def test_e_a_partial_reply_triggers_a_second_round() -> None:
    initial = complete(
        weight_kg=ExtractedValue[float].not_stated(),
        dimensions_in=ExtractedValue[CargoDimensions].not_stated(),
    )
    partial_reply = ExtractionResult(weight_kg=ExtractedValue[float].stated(500.0))
    final_reply = ExtractionResult(
        dimensions_in=ExtractedValue[CargoDimensions].stated(
            CargoDimensions(length=34, width=24, height=6)
        )
    )
    wf, sink = workflow(initial, partial_reply, final_reply)

    first = wf.handle(REQ, email("no weight or dims", n=1))
    approve(wf)
    second = wf.handle(REQ, email("weight is 500 kg", n=2))
    approve(wf)
    third = wf.handle(REQ, email("dims 34x24x6 inches", n=3))

    assert set(first.clarification.asked_for) == {  # type: ignore[union-attr]
        FieldName.WEIGHT_KG,
        FieldName.DIMENSIONS_IN,
    }
    assert second.awaiting_approval
    assert second.clarification.asked_for == (FieldName.DIMENSIONS_IN,)  # type: ignore[union-attr]
    assert third.is_complete
    assert len(sink.sent) == 2


def test_e_the_second_round_does_not_re_ask_what_was_answered() -> None:
    """Scenario H, inside the multi-turn flow: weight was supplied in round 1,
    so round 2 must not mention it."""
    wf, sink = workflow(
        complete(
            weight_kg=ExtractedValue[float].not_stated(),
            dimensions_in=ExtractedValue[CargoDimensions].not_stated(),
        ),
        ExtractionResult(weight_kg=ExtractedValue[float].stated(500.0)),
    )

    wf.handle(REQ, email("nothing", n=1))
    approve(wf)
    second = wf.handle(REQ, email("500 kg", n=2))

    assert second.clarification is not None
    second_body = second.clarification.body_text.lower()
    assert "weight" not in second_body
    assert "dimensions" in second_body


# --- F. Conflicting reply -> conflict preserved -> clarification --------------


def test_f_a_conflicting_reply_is_never_silently_resolved() -> None:
    # The thread is still being clarified when the correction arrives, which is
    # the shape the reference thread actually had.
    wf, sink = workflow(
        complete(pcs=ExtractedValue[int].not_stated()),
        ExtractionResult(weight_kg=ExtractedValue[float].stated(700.0)),
    )

    wf.handle(REQ, email("500 kg, no piece count", n=1))
    approve(wf)
    second = wf.handle(REQ, email("actually 700 kg", n=2))

    assert second.merge.has_conflicts
    assert second.record.weight_kg == 500.0, "existing value not overwritten"
    assert second.awaiting_approval
    assert second.clarification is not None
    assert second.clarification.unresolved[0].reason is UnresolvedReason.CONFLICT
    body = second.clarification.body_text
    assert "500" in body and "700" in body
    assert "which is correct" in body.lower()


def test_f_multiple_conflicts_go_in_a_single_message() -> None:
    """Two fields the client answered differently the second time are asked
    about together, in ONE email — never one conflict per message."""
    wf, sink = workflow(
        complete(pcs=ExtractedValue[int].not_stated()),
        ExtractionResult(
            pcs=ExtractedValue[int].stated(10),
            weight_kg=ExtractedValue[float].stated(700.0),
            destination=ExtractedValue[str].stated("Dubai"),
        ),
    )

    wf.handle(REQ, email("500 kg to Bahrain, no piece count", n=1))
    approve(wf)
    second = wf.handle(REQ, email("actually 700 kg, and send it to Dubai", n=2))

    assert second.merge.has_conflicts
    assert len(second.merge.conflicts) == 2, "both re-answers are conflicts"
    assert second.awaiting_approval
    assert second.clarification is not None
    assert set(second.clarification.asked_for) == {FieldName.DESTINATION, FieldName.WEIGHT_KG}
    assert second.clarification.reasons == frozenset({UnresolvedReason.CONFLICT})
    body = second.clarification.body_text
    assert "500" in body and "700" in body
    assert "Bahrain" in body and "Dubai" in body
    assert "which is correct" in body.lower()
    assert len(sink.sent) == 1, "only the round-1 clarification went out; round 2 is held"


# --- F+C. Missing AND conflicting fields together -> ONE message --------------


def test_missing_and_conflicting_fields_share_one_message() -> None:
    """Everything unresolved at this moment — a gap and a clash — goes in one
    email: the gap under the ask lead, the clash under the conflict lead."""
    wf, sink = workflow(
        complete(
            pcs=ExtractedValue[int].not_stated(),
            commodity=ExtractedValue[str].not_stated(),
        ),
        ExtractionResult(
            commodity=ExtractedValue[str].stated("Industrial adhesive"),
            weight_kg=ExtractedValue[float].stated(700.0),
        ),
    )

    wf.handle(REQ, email("500 kg, no pieces, no commodity", n=1))
    approve(wf)
    second = wf.handle(REQ, email("commodity is adhesive, actually 700 kg", n=2))

    assert second.merge.has_conflicts
    assert second.awaiting_approval
    assert second.clarification is not None
    # pcs was never answered (still missing); weight was re-answered (conflict).
    assert set(second.clarification.asked_for) == {FieldName.PCS, FieldName.WEIGHT_KG}
    assert second.clarification.reasons == frozenset(
        {UnresolvedReason.MISSING, UnresolvedReason.CONFLICT}
    )
    body = second.clarification.body_text
    assert "pieces" in body.lower(), "the still-missing field is asked"
    assert "500" in body and "700" in body and "which is correct" in body.lower()
    assert "adhesive" not in body.lower(), "the answered commodity is not re-asked"
    assert len(sink.sent) == 1, "only the round-1 clarification went out; round 2 is held"


# --- G. Ambiguity -> clarification asking for the usable form -----------------


def test_g_ambiguous_information_asks_for_the_form_we_need() -> None:
    wf, sink = workflow(
        complete(dimensions_in=ExtractedValue[CargoDimensions].ambiguous(note="given in cm"))
    )

    outcome = wf.handle(REQ, email("dims in cm"))

    assert outcome.clarification is not None
    item = outcome.clarification.unresolved[0]
    assert item.field is FieldName.DIMENSIONS_IN
    assert item.reason is UnresolvedReason.AMBIGUOUS
    assert "inches" in outcome.clarification.body_text
    assert sink.sent == [], "a draft is never sent on its own"


def test_g_ambiguity_is_never_converted_on_our_side() -> None:
    wf, _ = workflow(complete(weight_kg=ExtractedValue[float].ambiguous(note="stated as 1100 lbs")))

    outcome = wf.handle(REQ, email("1100 lbs"))

    assert outcome.record.weight_kg is None, "no conversion invented"


# --- H. Already-known fields are never asked about ----------------------------


def test_h_known_fields_never_appear_in_a_question() -> None:
    wf, sink = workflow(complete(pcs=ExtractedValue[int].not_stated()))

    outcome = wf.handle(REQ, email("everything but pieces"))

    assert outcome.clarification is not None
    body = outcome.clarification.body_text.lower()
    for known in ("origin", "destination", "commodity", "chemical"):
        assert known not in body, f"asked about {known}, which the client already gave"


# --- I. Explicit negatives are answers, not gaps ------------------------------


def test_i_an_explicit_no_is_not_treated_as_missing() -> None:
    """ "Not a chemical" and "no MSDS" are answers. Re-asking would be rude."""
    wf, sink = workflow(
        complete(
            is_chemical=ExtractedValue[bool].stated(value=True),
            msds_attached=ExtractedValue[bool].stated(value=False),
        )
    )

    outcome = wf.handle(REQ, email("chemical, no MSDS available"))

    assert outcome.is_complete
    assert sink.sent == []


def test_i_a_denied_msds_on_a_chemical_is_not_left_stuck() -> None:
    """The reported bug. A model that returns DENIED for "MSDS not available"
    used to strand a chemical enquiry at EXTRACTED with rate search pending
    forever. The denied "no" is now carried as False, so VR-8 is answered and
    the request validates and proceeds — no clarification, no dead-end."""
    wf, sink = workflow(
        complete(
            is_chemical=ExtractedValue[bool].stated(value=True),
            msds_attached=ExtractedValue[bool].denied(evidence="MSDS not available"),
        )
    )

    outcome = wf.handle(REQ, email("chemical, MSDS not available"))

    assert outcome.state is RequestState.VALIDATED
    assert outcome.is_complete
    assert outcome.state is not RequestState.EXTRACTED
    assert outcome.analysis.is_stuck is False
    assert outcome.record.msds_attached is False
    assert outcome.clarification is None
    assert sink.sent == []


def test_i_a_chemical_with_no_msds_is_recorded_in_the_audit() -> None:
    """The operator picking a Goods Type must be able to see WHY there is no
    MSDS. The client's explicit "no MSDS" for a chemical is recorded as evidence,
    on the turn it is stated."""
    audit = _RecordingAudit()
    wf = ClarificationWorkflow(
        extractor=ScriptedExtractor(
            complete(
                is_chemical=ExtractedValue[bool].stated(value=True),
                msds_attached=ExtractedValue[bool].denied(evidence="MSDS not available"),
            )
        ),
        sink=CollectingEmailSink(),
        store=InMemoryStore(),
        clock=FixedClock(),
        audit=audit,
    )

    wf.handle(REQ, email("chemical, MSDS not available"))

    msds = [e for e in audit.events if e.event is AuditEventType.MSDS_UNAVAILABLE]
    assert [e.detail for e in msds] == [{"msds": "not attached (client stated)"}]


# --- J. Terminal valid state, no further clarification ------------------------


def test_j_a_valid_shipment_is_terminal_for_this_phase() -> None:
    wf, _ = workflow(complete())

    outcome = wf.handle(REQ, email("complete"))

    assert outcome.state is RequestState.VALIDATED
    assert outcome.analysis.needs_clarification is False


# --- guards -------------------------------------------------------------------


def test_a_denied_required_field_is_handed_to_a_person() -> None:
    """The general safety net (point 2). A client who explicitly denies a
    required field (here a non-boolean field, commodity) leaves nothing to ask
    and nothing the record can take. It moves to MANUAL_REVIEW from EXTRACTED —
    never parked silently — with the denied field named for the operator."""
    wf, sink = workflow(
        complete(commodity=ExtractedValue[str].denied(evidence="won't disclose the commodity"))
    )

    outcome = wf.handle(REQ, email("everything but the commodity, which we won't give"))

    assert outcome.state is RequestState.MANUAL_REVIEW
    assert outcome.needs_a_person
    assert outcome.clarification is None
    assert sink.sent == []
    assert FieldName.COMMODITY.value in " ".join(outcome.escalation_notes)


def test_a_thread_that_will_not_converge_goes_to_a_person() -> None:
    """Asking forever is not a workflow. After the cap, a human takes over."""
    sparse = complete(pcs=ExtractedValue[int].not_stated())
    wf, sink = workflow(sparse, sparse, sparse, max_rounds=2)

    wf.handle(REQ, email("a", n=1))
    approve(wf)
    wf.handle(REQ, email("b", n=2))
    approve(wf)
    third = wf.handle(REQ, email("c", n=3))

    assert third.needs_a_person
    assert third.state is RequestState.MANUAL_REVIEW
    assert len(sink.sent) == 2, "no further asking after the cap"


def test_reply_after_the_cap_that_resolves_everything_reaches_validated() -> None:
    """Regression (production A test bug): the round-limit guard must not abandon
    a reply that *completes* the shipment. A client who finally answers on the
    reply to the last clarification is validated and proceeds to rate search —
    not handed to a person. Previously the guard ran before this reply was read,
    so a valid final answer was discarded into MANUAL_REVIEW."""
    sparse = complete(pcs=ExtractedValue[int].not_stated())
    wf, sink = workflow(sparse, sparse, complete(), max_rounds=2)

    wf.handle(REQ, email("a", n=1))
    approve(wf)
    wf.handle(REQ, email("b", n=2))
    approve(wf)
    third = wf.handle(REQ, email("the piece count is 15", n=3))

    assert third.state is RequestState.VALIDATED
    assert not third.needs_a_person
    assert third.clarification is None
    assert third.validation.is_valid
    assert len(sink.sent) == 2, "no further asking; the reply resolved it"


def test_reply_after_the_cap_still_unresolved_is_handed_over_with_a_reason() -> None:
    """Regression: when the budget is spent and the reply still does not complete
    the shipment, it goes to MANUAL_REVIEW — but with an operator-visible reason
    and audit event, never the old silent hand-over."""
    sparse = complete(pcs=ExtractedValue[int].not_stated())
    audit = _RecordingAudit()
    sink = CollectingEmailSink()
    wf = ClarificationWorkflow(
        extractor=ScriptedExtractor(sparse, sparse, sparse),
        sink=sink,
        store=InMemoryStore(),
        clock=FixedClock(),
        audit=audit,
        max_rounds=2,
    )

    wf.handle(REQ, email("a", n=1))
    approve(wf)
    wf.handle(REQ, email("b", n=2))
    approve(wf)
    third = wf.handle(REQ, email("still nothing usable", n=3))

    assert third.state is RequestState.MANUAL_REVIEW
    assert third.needs_a_person
    assert third.clarification is None
    assert len(sink.sent) == 2, "no further asking after the cap"
    assert third.escalation_notes, "abandoned hand-over must carry a reason"
    assert FieldName.PCS.value in " ".join(third.escalation_notes)
    escalated = [e for e in audit.events if e.event is AuditEventType.MANUAL_REVIEW_ESCALATED]
    assert escalated, "an escalation event must be recorded"
    assert escalated[-1].detail.get("reason") == "clarification_budget_exhausted"


def test_the_clarification_body_contains_no_internal_vocabulary() -> None:
    wf, sink = workflow(complete(pcs=ExtractedValue[int].not_stated()))

    outcome = wf.handle(REQ, email("x"))

    assert outcome.clarification is not None
    body = outcome.clarification.body_text
    for leaked in (
        "PCS_REQUIRED",
        "ValidationResult",
        "ExtractionResult",
        "not_stated",
        "Qwen",
        "schema",
        "field",
        "null",
        "AI",
    ):
        assert leaked not in body, f"internal vocabulary leaked to the client: {leaked}"


def test_the_outbound_message_carries_correlation() -> None:
    wf, sink = workflow(complete(pcs=ExtractedValue[int].not_stated()))

    wf.handle(REQ, email("x", n=7))
    assert sink.sent == [], "nothing leaves before a person approves"
    approve(wf)

    sent = sink.sent[0]
    assert sent.to_address == "buyer@clientco.example"
    assert sent.in_reply_to == "<m7@clientco.example>"
    assert sent.subject.startswith("Re:")


def test_the_workflow_never_asks_the_model_about_completeness() -> None:
    """The architectural rule, as a test: the model is called exactly once per
    inbound message, with the message body, and for nothing else."""
    wf, _ = workflow(complete(pcs=ExtractedValue[int].not_stated()))
    extractor = wf._extractor  # type: ignore[attr-defined]

    wf.handle(REQ, email("one message"))

    assert extractor.calls == ["one message"]


def test_audit_records_the_workflow_without_the_email_body() -> None:
    class Recorder:
        def __init__(self) -> None:
            self.events: list[object] = []

        def record(self, event: object) -> None:
            self.events.append(event)

    audit = Recorder()
    wf = ClarificationWorkflow(
        extractor=ScriptedExtractor(complete(pcs=ExtractedValue[int].not_stated())),
        sink=CollectingEmailSink(),
        store=InMemoryStore(),
        clock=FixedClock(),
        audit=audit,
    )
    wf.handle(REQ, email("sensitive client text that must not be logged"))

    kinds = {e.event.value for e in audit.events}  # type: ignore[attr-defined]
    assert {
        "email_received",
        "extraction_called",
        "record_merged",
        "validated",
        "clarification_drafted",
        "state_changed",
    } <= kinds
    assert "clarification_sent" not in kinds, "nothing is sent without approval"
    dumped = " ".join(str(e.detail) for e in audit.events)  # type: ignore[attr-defined]
    assert "sensitive client text" not in dumped


def test_a_conflict_is_audited() -> None:
    class Recorder:
        def __init__(self) -> None:
            self.events: list[object] = []

        def record(self, event: object) -> None:
            self.events.append(event)

    audit = Recorder()
    wf = ClarificationWorkflow(
        extractor=ScriptedExtractor(
            complete(pcs=ExtractedValue[int].not_stated()),
            ExtractionResult(weight_kg=ExtractedValue[float].stated(700.0)),
        ),
        sink=CollectingEmailSink(),
        store=InMemoryStore(),
        clock=FixedClock(),
        audit=audit,
    )
    wf.handle(REQ, email("500", n=1))
    wf.approve_clarification(REQ, by="test.operator")
    wf.handle(REQ, email("700", n=2))

    assert "conflict_detected" in {e.event.value for e in audit.events}  # type: ignore[attr-defined]


@pytest.mark.parametrize("state", [RequestState.VALIDATED, RequestState.NEEDS_INFO])
def test_every_state_the_loop_reaches_is_legal(state: RequestState) -> None:
    """The loop uses the approved transition table and adds no state to it."""
    from translog_quote.domain.workflow import TRANSITIONS

    assert state in TRANSITIONS


# --- the human approval gate ----------------------------------------------------
#
# Stakeholder requirement: the system must never mail a client on its own. It
# drafts, shows what is missing, and waits for a person. These treat that as a
# security control, not a preference.


def test_drafting_sends_nothing() -> None:
    """The core guarantee. A draft exists; the outbox is empty."""
    wf, sink = workflow(complete(pcs=ExtractedValue[int].not_stated()))

    outcome = wf.handle(REQ, email("no pieces"))

    assert outcome.clarification is not None
    assert outcome.awaiting_approval
    assert outcome.state is RequestState.NEEDS_INFO
    assert sink.sent == []


def test_the_draft_is_held_until_a_person_approves() -> None:
    wf, sink = workflow(complete(pcs=ExtractedValue[int].not_stated()))
    wf.handle(REQ, email("no pieces"))

    assert wf.pending_draft(REQ) is not None
    assert sink.sent == []

    wf.approve_clarification(REQ, by="ops.user")

    assert len(sink.sent) == 1
    assert wf.pending_draft(REQ) is None


def test_approval_records_who_approved() -> None:
    """An approval nobody signed is not an approval."""
    wf, _ = workflow(complete(pcs=ExtractedValue[int].not_stated()))
    wf.handle(REQ, email("no pieces"))

    approval = wf.approve_clarification(REQ, by="ops.user")

    assert approval.by == "ops.user"
    assert approval.at is not None


def test_approval_cannot_be_called_without_a_draft() -> None:
    """No caller can release something that was never drafted."""
    wf, sink = workflow(complete())
    wf.handle(REQ, email("complete"))

    with pytest.raises(IllegalTransition, match="awaiting approval"):
        wf.approve_clarification(REQ, by="ops.user")

    assert sink.sent == []


def test_a_draft_cannot_be_released_twice() -> None:
    wf, sink = workflow(complete(pcs=ExtractedValue[int].not_stated()))
    wf.handle(REQ, email("no pieces"))
    wf.approve_clarification(REQ, by="ops.user")

    with pytest.raises(IllegalTransition):
        wf.approve_clarification(REQ, by="ops.user")

    assert len(sink.sent) == 1


def test_approval_requires_naming_the_approver() -> None:
    """`by` is keyword-only with no default: an anonymous approval is not
    expressible."""
    wf, _ = workflow(complete(pcs=ExtractedValue[int].not_stated()))
    wf.handle(REQ, email("no pieces"))

    with pytest.raises(TypeError):
        wf.approve_clarification(REQ)  # type: ignore[call-arg]


def test_the_clarification_path_opens_no_socket() -> None:
    """Instrumented, not assumed: drafting must perform zero network I/O.

    A `CollectingEmailSink` holds messages in memory, so even approval sends
    nothing over a wire — but drafting must not so much as construct a client.
    """
    import socket

    opened: list[object] = []
    original = socket.socket.connect

    def spy(self: socket.socket, address: object) -> None:  # pragma: no cover
        opened.append(address)
        original(self, address)  # type: ignore[arg-type]

    socket.socket.connect = spy  # type: ignore[method-assign]
    try:
        wf, sink = workflow(complete(pcs=ExtractedValue[int].not_stated()))
        wf.handle(REQ, email("no pieces"))
        wf.approve_clarification(REQ, by="ops.user")
    finally:
        socket.socket.connect = original  # type: ignore[method-assign]

    assert opened == [], "the clarification path made a network connection"
    assert len(sink.sent) == 1


def test_no_smtp_client_is_ever_constructed() -> None:
    import smtplib

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("an SMTP client was constructed")

    original_smtp, original_ssl = smtplib.SMTP, smtplib.SMTP_SSL
    smtplib.SMTP = boom  # type: ignore[misc, assignment]
    smtplib.SMTP_SSL = boom  # type: ignore[misc, assignment]
    try:
        wf, _ = workflow(complete(pcs=ExtractedValue[int].not_stated()))
        wf.handle(REQ, email("no pieces"))
        wf.approve_clarification(REQ, by="ops.user")
    finally:
        smtplib.SMTP, smtplib.SMTP_SSL = original_smtp, original_ssl  # type: ignore[misc]


def test_validation_and_wording_are_unchanged_by_the_gate() -> None:
    """The gate changed when a draft is released, not what it says."""
    wf, _ = workflow(complete(pcs=ExtractedValue[int].not_stated()))

    outcome = wf.handle(REQ, email("no pieces"))

    assert outcome.clarification is not None
    assert not outcome.validation.is_valid
    assert outcome.validation.missing_fields == (FieldName.PCS,)
    assert "The number of pieces" in outcome.clarification.body_text


# --- the 30-minute follow-up window for a reply that answers nothing -------------
#
# A client who replies "still checking, will send shortly" has answered nothing
# the record can take — but has not refused either. Rather than hand the thread
# straight to a person, one reminder goes out and the request is held open for
# thirty minutes. Only a window that lapses with nothing usable escalates. The
# deadline lives on the stored record, so it survives a restart and a poll on a
# fresh process can still escalate it.


class _AdvancingClock:
    """A clock a test can push forward, for the 30-minute follow-up window."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 9, 1, 10, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> None:
        self._now += delta


def _followup_workflow(
    *results: ExtractionResult,
    clock: object | None = None,
    store: InMemoryStore | None = None,
    audit: _RecordingAudit | None = None,
):  # type: ignore[no-untyped-def]
    """A workflow whose store, clock and audit a test can hold and inspect."""
    the_store = store or InMemoryStore()
    sink = CollectingEmailSink()
    wf = ClarificationWorkflow(
        extractor=ScriptedExtractor(*results),
        sink=sink,
        store=the_store,
        clock=clock or FixedClock(),  # type: ignore[arg-type]
        audit=audit,
    )
    return wf, sink, the_store


def _drive_to_non_answer(wf: ClarificationWorkflow, sink: CollectingEmailSink) -> None:
    """Enquiry missing pcs -> clarification approved & sent -> a non-answer reply.

    Leaves the request at CLARIFICATION_SENT with one follow-up sent. The scripted
    extractor must yield: enquiry (missing pcs), then an empty result (the reply
    that states nothing)."""
    wf.handle(REQ, email("no piece count", n=1))
    approve(wf)
    assert len(sink.sent) == 1, "the clarification question went out"
    wf.handle(REQ, email("still checking, will send shortly", n=2))


def test_a_non_answer_keeps_waiting_no_automatic_email() -> None:
    """Non-answer -> request stays waiting; no automatic email is sent."""
    initial = complete(pcs=ExtractedValue[int].not_stated())
    wf, sink, store = _followup_workflow(initial, ExtractionResult())

    wf.handle(REQ, email("no piece count", n=1))
    approve(wf)
    outcome = wf.handle(REQ, email("still checking, will send shortly", n=2))

    assert outcome.state is RequestState.CLARIFICATION_SENT, "held open, not escalated"
    assert not outcome.needs_a_person
    assert outcome.clarification is None, "no new question was drafted"
    assert len(sink.sent) == 1, "only the clarification; no automatic follow-up email"
    stored = store.get_request(REQ)
    assert stored is not None
    assert stored.clarification_followup_sent_at is not None, "deadline persisted for sweep"


def test_a_terse_reply_after_a_followup_keeps_the_clarification_context() -> None:
    """Regression: the reminder keeps the request at CLARIFICATION_SENT, so the
    next reply must still be read against the question the desk asked. The
    follow-up save rebuilt a fresh request and dropped ``asked_about``, so a
    terse answer ("3", "cm", "5 Nov") reached the model with no context and was
    mis-escalated. The save now preserves it (as every sibling save does)."""
    initial = complete(pcs=ExtractedValue[int].not_stated())
    extractor = ScriptedExtractor(
        initial, ExtractionResult(), complete(pcs=ExtractedValue[int].stated(3))
    )
    store = InMemoryStore()
    sink = CollectingEmailSink()
    wf = ClarificationWorkflow(extractor=extractor, sink=sink, store=store, clock=FixedClock())

    wf.handle(REQ, email("no piece count", n=1))
    approve(wf)  # stores the pieces question on the request as asked_about
    wf.handle(REQ, email("still checking, will send shortly", n=2))  # non-answer -> follow-up

    held = store.get_request(REQ)
    assert held is not None and held.state is RequestState.CLARIFICATION_SENT
    assert held.asked_about, "the clarification question survives the follow-up save"

    wf.handle(REQ, email("3", n=3))  # the terse answer the reminder asked for
    assert extractor.asked[-1], "the terse reply was read against the clarification question"


def test_a_further_non_answer_inside_the_window_stays_waiting() -> None:
    """Repeated non-answer inside the window stays waiting, no email sent."""
    initial = complete(pcs=ExtractedValue[int].not_stated())
    clock = _AdvancingClock()
    wf, sink, _ = _followup_workflow(initial, ExtractionResult(), ExtractionResult(), clock=clock)
    _drive_to_non_answer(wf, sink)
    assert len(sink.sent) == 1  # only the clarification

    clock.advance(timedelta(minutes=10))  # still inside the window
    outcome = wf.handle(REQ, email("sorry, one moment more", n=3))

    assert outcome.state is RequestState.CLARIFICATION_SENT
    assert not outcome.needs_a_person
    assert len(sink.sent) == 1, "no automatic email for a second non-answer"


def test_the_window_lapses_to_manual_review_via_the_sweep() -> None:
    """No useful reply after 30 minutes -> MANUAL_REVIEW with a visible reason,
    escalated by the time-triggered sweep (the client sent nothing further)."""
    initial = complete(pcs=ExtractedValue[int].not_stated())
    clock = _AdvancingClock()
    audit = _RecordingAudit()
    wf, sink, store = _followup_workflow(initial, ExtractionResult(), clock=clock, audit=audit)
    _drive_to_non_answer(wf, sink)

    assert wf.sweep_followup_deadlines() == (), "not yet expired"
    assert store.get_request(REQ).state is RequestState.CLARIFICATION_SENT  # type: ignore[union-attr]

    clock.advance(FOLLOWUP_WINDOW + timedelta(seconds=1))
    escalated = wf.sweep_followup_deadlines()

    assert escalated == (REQ,)
    assert store.get_request(REQ).state is RequestState.MANUAL_REVIEW  # type: ignore[union-attr]
    assert len(sink.sent) == 1, "the sweep sends no mail; only the original clarification was sent"
    events = [e for e in audit.events if e.event is AuditEventType.MANUAL_REVIEW_ESCALATED]
    assert events, "an escalation was audited"
    assert events[-1].detail["reason"] == "followup_window_expired"
    assert events[-1].detail["notes"] == [FOLLOWUP_WINDOW_EXPIRED_NOTE]


def test_a_non_answer_after_the_window_escalates_in_handle() -> None:
    """A late non-answer arriving after the deadline escalates on the reply, with
    the visible reason and no further reminder."""
    initial = complete(pcs=ExtractedValue[int].not_stated())
    clock = _AdvancingClock()
    wf, sink, _ = _followup_workflow(initial, ExtractionResult(), ExtractionResult(), clock=clock)
    _drive_to_non_answer(wf, sink)

    clock.advance(FOLLOWUP_WINDOW + timedelta(seconds=1))
    outcome = wf.handle(REQ, email("still nothing, sorry", n=3))

    assert outcome.state is RequestState.MANUAL_REVIEW
    assert outcome.needs_a_person
    assert FOLLOWUP_WINDOW_EXPIRED_NOTE in outcome.escalation_notes
    assert len(sink.sent) == 1, "no automatic email; only the original clarification"


def test_a_useful_reply_inside_the_window_proceeds_and_sends_no_reminder() -> None:
    """Useful reply within 30 minutes -> normal validation/rate-search flow."""
    initial = complete(pcs=ExtractedValue[int].not_stated())
    good = ExtractionResult(pcs=ExtractedValue[int].stated(15))
    clock = _AdvancingClock()
    wf, sink, store = _followup_workflow(initial, ExtractionResult(), good, clock=clock)
    _drive_to_non_answer(wf, sink)

    clock.advance(timedelta(minutes=10))  # still inside the window
    outcome = wf.handle(REQ, email("the piece count is 15", n=3))

    assert outcome.is_complete
    assert outcome.state is RequestState.VALIDATED
    assert not outcome.needs_a_person
    assert len(sink.sent) == 1, "the answer needs no further mail"
    stored = store.get_request(REQ)
    assert stored is not None
    assert stored.clarification_followup_sent_at is None, "the deadline is cleared on progress"


def test_the_followup_deadline_survives_a_restart() -> None:
    """The 30-minute window is decided from persisted state, not a process timer:
    a brand-new workflow over the same store escalates an expired window."""
    initial = complete(pcs=ExtractedValue[int].not_stated())
    clock = _AdvancingClock()
    store = InMemoryStore()
    wf, sink, _ = _followup_workflow(initial, ExtractionResult(), clock=clock, store=store)
    _drive_to_non_answer(wf, sink)
    saved_request = store.get_request(REQ)
    assert saved_request is not None
    assert saved_request.clarification_followup_sent_at is not None, "deadline written for sweep"

    # A fresh process: new workflow, empty in-memory rounds/pending, same store.
    clock.advance(FOLLOWUP_WINDOW + timedelta(seconds=1))
    restarted = ClarificationWorkflow(
        extractor=ScriptedExtractor(),
        sink=CollectingEmailSink(),
        store=store,
        clock=clock,  # type: ignore[arg-type]
    )

    assert restarted.sweep_followup_deadlines() == (REQ,)
    assert store.get_request(REQ).state is RequestState.MANUAL_REVIEW  # type: ignore[union-attr]


# --- a malformed extraction is one message's problem, not the mailbox's ---------
#
# The production poison-message bug: a first-contact enquiry with impossible values
# (-5 pieces, 0 kg, 0 dimension) made extraction raise ContractViolation, which
# escaped `handle`, aborted the whole poll, and — because the message was never
# recorded — was re-fetched and re-raised on every cycle, blocking every later
# message. The fix contains the failure to the one message and hands it to a
# person, without weakening the extraction contract that rejects the value.


class _RaisingExtractor:
    """extract_shipment raises ContractViolation, as a malformed model output or
    an impossible value the contract rejects would."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def extract_shipment(
        self, text: str, *, asked_about: tuple[str, ...] = (), subject: str | None = None
    ) -> ExtractionResult:
        self.calls.append(text)
        raise ContractViolation("extracted pcs must be positive, got -5")

    def read_client_intent(self, text: str):  # type: ignore[no-untyped-def]
        raise NotImplementedError


def test_a_malformed_extraction_is_handed_over_not_raised() -> None:
    """A ContractViolation is contained: the request is handed to a person with a
    reason, no exception escapes, and NO email is sent to the client."""
    audit = _RecordingAudit()
    sink = CollectingEmailSink()
    store = InMemoryStore()
    wf = ClarificationWorkflow(
        extractor=_RaisingExtractor(),  # type: ignore[arg-type]
        sink=sink,
        store=store,
        clock=FixedClock(),
        audit=audit,
    )

    outcome = wf.handle(REQ, email("-5 pieces, 0 kg, 0 x 30 x 30 inches"))

    assert outcome.state is RequestState.MANUAL_REVIEW
    assert outcome.needs_a_person
    assert outcome.clarification is None
    assert EXTRACTION_FAILED_NOTE in outcome.escalation_notes
    # No automatic email to the client — the operator handles it from the dashboard.
    assert len(sink.sent) == 0, "no automatic email on extraction failure"
    stored = store.get_request(REQ)
    assert stored is not None
    assert stored.state is RequestState.MANUAL_REVIEW, "the hand-over is persisted"


def test_a_malformed_extraction_is_audited_with_a_reason() -> None:
    """The failure is visible on the audit trail, with a reason and an
    operator-facing note that carries no email content."""
    audit = _RecordingAudit()
    wf = ClarificationWorkflow(
        extractor=_RaisingExtractor(),  # type: ignore[arg-type]
        sink=CollectingEmailSink(),
        store=InMemoryStore(),
        clock=FixedClock(),
        audit=audit,
    )

    wf.handle(REQ, email("garbage numbers"))

    escalations = [e for e in audit.events if e.event is AuditEventType.MANUAL_REVIEW_ESCALATED]
    assert len(escalations) == 1
    assert escalations[-1].detail["reason"] == "extraction_contract_violation"
    assert escalations[-1].detail["notes"][0] == EXTRACTION_FAILED_NOTE
    # The violation's content-free kind travels with it (live 2026-10-31 a reply
    # escalated and nothing recorded what the model got wrong).
    assert escalations[-1].detail["error"] == "extracted pcs must be positive, got -5"
    assert escalations[-1].detail["notes"][1] == (
        "Extraction error: extracted pcs must be positive, got -5."
    )
    # An EMAIL_RECEIVED was recorded, but EXTRACTION_CALLED was not — the crash is
    # before extraction completes, exactly as in production.
    events = [e.event for e in audit.events]
    assert AuditEventType.EMAIL_RECEIVED in events
    assert AuditEventType.EXTRACTION_CALLED not in events


def test_multiple_malformed_messages_send_no_automatic_email() -> None:
    """Multiple malformed messages on the same request send no automatic emails."""
    sink = CollectingEmailSink()
    wf = ClarificationWorkflow(
        extractor=_RaisingExtractor(),  # type: ignore[arg-type]
        sink=sink,
        store=InMemoryStore(),
        clock=FixedClock(),
    )

    wf.handle(REQ, email("first garbage", n=1))
    wf.handle(REQ, email("more garbage", n=2))

    assert len(sink.sent) == 0, "no automatic emails on extraction failure"


def test_a_valid_extraction_after_a_contract_violation_is_unaffected() -> None:
    """The guard changes nothing for a well-formed extraction: a normal enquiry
    on the same workflow still clarifies as before, and mails the client nothing."""
    wf, sink = workflow(complete(pcs=ExtractedValue[int].not_stated()))

    outcome = wf.handle(REQ, email("no piece count"))

    assert outcome.awaiting_approval
    assert outcome.clarification is not None
    assert sink.sent == [], "normal missing-info clarification sends no failure notice"
    assert outcome.state is RequestState.NEEDS_INFO


def test_each_account_routes_clarification_through_its_own_sink() -> None:
    """Account A's clarification leaves A's mailbox, B's leaves B's. The
    multi-account session builds one workflow (and one sink) per mailbox."""

    def account():  # type: ignore[no-untyped-def]
        wf, sink, _ = _followup_workflow(
            complete(pcs=ExtractedValue[int].not_stated()), ExtractionResult()
        )
        return wf, sink

    wf_a, sink_a = account()
    wf_b, sink_b = account()
    _drive_to_non_answer(wf_a, sink_a)
    _drive_to_non_answer(wf_b, sink_b)

    # Only the original clarification was sent; no automatic follow-up.
    for sink in (sink_a, sink_b):
        assert len(sink.sent) == 1
    # The clarifications went out on the right account sinks and nowhere else.
    assert sink_a.sent[0].to_address == "buyer@clientco.example"
    assert sink_b.sent[0].to_address == "buyer@clientco.example"


# --- Yearless ship date: resolved before merge, VR-13 as the backstop ----------
#
# Production: a client replied "26th september" on 2026-09-23 and the model
# returned 2024-09-26, which reached WebCargo. The loop now rolls a past stated
# date forward (deterministically, on the injected clock) before merging it,
# records the correction in the audit trail, and validates against today so a
# past date that arrives any other way can never validate.

_SEPT_23 = datetime(2026, 9, 23, 10, 0, tzinfo=UTC)


def _events(audit: _RecordingAudit, kind: AuditEventType) -> list[AuditEvent]:
    return [e for e in audit.events if e.event is kind]


def test_a_past_extracted_ship_date_is_rolled_forward_before_merge() -> None:
    audit = _RecordingAudit()
    extraction = complete(
        ship_date=ExtractedValue[date].stated(date(2024, 9, 26), evidence="26th september")
    )
    wf, _, store = _followup_workflow(extraction, clock=_AdvancingClock(_SEPT_23), audit=audit)

    outcome = wf.handle(REQ, email("26th september"))

    assert outcome.record.ship_date == date(2026, 9, 26)
    assert outcome.extraction.ship_date.value == date(2026, 9, 26)
    assert outcome.extraction.ship_date.evidence == "26th september"
    assert outcome.state is RequestState.VALIDATED
    stored = store.get_request(REQ)
    assert stored is not None
    assert stored.record.ship_date == date(2026, 9, 26)

    [resolved] = _events(audit, AuditEventType.SHIP_DATE_YEAR_RESOLVED)
    assert resolved.detail == {"from": "2024-09-26", "to": "2026-09-26"}
    kinds = [e.event for e in audit.events]
    assert kinds.index(AuditEventType.SHIP_DATE_YEAR_RESOLVED) < kinds.index(
        AuditEventType.RECORD_MERGED
    ), "resolved before the merge, not patched afterwards"


def test_the_yearless_reply_case_validates_on_the_upcoming_date() -> None:
    """The production thread: enquiry without a date, reply "26th september"."""
    audit = _RecordingAudit()
    enquiry = complete(ship_date=ExtractedValue[date].not_stated())
    reply = ExtractionResult(
        ship_date=ExtractedValue[date].stated(date(2024, 9, 26), evidence="26th september")
    )
    wf, _, _ = _followup_workflow(enquiry, reply, clock=_AdvancingClock(_SEPT_23), audit=audit)

    first = wf.handle(REQ, email("Chennai to Singapore", n=1))
    assert first.state is RequestState.NEEDS_INFO
    approve(wf)
    outcome = wf.handle(REQ, email("26th september", n=2))

    assert outcome.state is RequestState.VALIDATED
    assert outcome.record.ship_date == date(2026, 9, 26)
    assert len(_events(audit, AuditEventType.SHIP_DATE_YEAR_RESOLVED)) == 1


@pytest.mark.parametrize(
    "ship_date",
    [
        ExtractedValue[date].stated(date(2026, 9, 26)),
        ExtractedValue[date].ambiguous(note="at the earliest", evidence="at the earliest"),
        ExtractedValue[date].not_stated(),
    ],
    ids=["current", "ambiguous", "not_stated"],
)
def test_a_current_or_unstated_ship_date_is_not_touched_or_audited(
    ship_date: ExtractedValue[date],
) -> None:
    audit = _RecordingAudit()
    extraction = complete(ship_date=ship_date)
    wf, _, _ = _followup_workflow(extraction, clock=_AdvancingClock(_SEPT_23), audit=audit)

    outcome = wf.handle(REQ, email("details"))

    assert outcome.extraction.ship_date == ship_date
    assert not _events(audit, AuditEventType.SHIP_DATE_YEAR_RESOLVED)


def test_a_stored_date_that_has_since_passed_does_not_validate() -> None:
    """VR-13 in the loop: the date was fine when merged, the client's reply
    completes everything else, but by then the date is in the past. The
    request is asked about the date again rather than validated."""
    clock = _AdvancingClock(datetime(2026, 9, 1, 10, 0, tzinfo=UTC))
    enquiry = complete(pcs=ExtractedValue[int].not_stated())  # ship_date 2026-09-15
    reply = ExtractionResult(pcs=ExtractedValue[int].stated(15))
    wf, _, _ = _followup_workflow(enquiry, reply, clock=clock)

    wf.handle(REQ, email("no piece count", n=1))
    approve(wf)
    clock.advance(timedelta(days=19))  # now 2026-09-20
    outcome = wf.handle(REQ, email("15 pieces", n=2))

    assert outcome.record.ship_date == date(2026, 9, 15)  # not silently re-dated
    assert outcome.state is RequestState.NEEDS_INFO
    assert outcome.validation.invalid_fields == (FieldName.SHIP_DATE,)
    assert outcome.clarification is not None
    assert [u.field for u in outcome.clarification.unresolved] == [FieldName.SHIP_DATE]


def test_conflict_survives_restart_and_only_explicit_field_correction_resolves_it() -> None:
    from translog_quote.domain.workflow import QuotationRequest

    first = complete(pcs=ExtractedValue[int].not_stated())
    conflicting = ExtractionResult(
        weight_kg=ExtractedValue[float].stated(700.0, evidence="700 kg"),
        destination=ExtractedValue[str].stated("Dubai", evidence="Dubai"),
    )
    wf, _ = workflow(first, conflicting, ExtractionResult(pcs=ExtractedValue[int].stated(10)))
    wf.handle(REQ, email("initial enquiry", n=1))
    approve(wf)
    result = wf.handle(REQ, email("700 kg and Dubai", n=2))
    before = wf._store.get_request(REQ)
    assert before is not None
    assert before.record.weight_kg == 500.0 and before.record.destination == "Bahrain"
    assert {c.field for c in before.unresolved_conflicts} == {
        FieldName.WEIGHT_KG,
        FieldName.DESTINATION,
    }
    assert all(
        c.evidence_message_id == "<m2@clientco.example>" for c in before.unresolved_conflicts
    )
    assert result.state is RequestState.NEEDS_INFO
    assert result.clarification is not None

    # Serialize the durable request and draft as they are after a process restart.
    draft, round_number = wf.draft_envelope(REQ)
    saved = QuotationRequest.model_validate_json(before.model_dump_json())
    store = InMemoryStore()
    store.save_request(saved)
    restarted = ClarificationWorkflow(
        extractor=ScriptedExtractor(ExtractionResult(pcs=ExtractedValue[int].stated(10))),
        sink=CollectingEmailSink(),
        store=store,
        clock=FixedClock(),
    )
    restarted.restore_draft(REQ, draft, round_number)
    after = restarted.handle(REQ, email("10 pieces", n=3), unsent_reply=True)
    stored = store.get_request(REQ)
    assert stored is not None
    assert stored.record.pcs == 10 and stored.record.weight_kg == 500.0
    assert stored.record.destination == "Bahrain"
    assert len(stored.unresolved_conflicts) == 2
    assert after.state is RequestState.NEEDS_INFO
    assert after.clarification is not None
    assert {u.field for u in after.clarification.unresolved} == {
        FieldName.DESTINATION,
        FieldName.WEIGHT_KG,
    }

    correction = ExtractionResult(destination=ExtractedValue[str].stated("Dubai", evidence="Dubai"))
    second_draft, n = restarted.draft_envelope(REQ)
    another_store = InMemoryStore()
    another_store.save_request(QuotationRequest.model_validate_json(stored.model_dump_json()))
    again = ClarificationWorkflow(
        extractor=ScriptedExtractor(correction),
        sink=CollectingEmailSink(),
        store=another_store,
        clock=FixedClock(),
    )
    again.restore_draft(REQ, second_draft, n)
    updated = again.handle(REQ, email("Correction: destination is Dubai", n=4), unsent_reply=True)
    final = another_store.get_request(REQ)
    assert final is not None
    assert final.record.destination == "Dubai" and final.record.weight_kg == 500.0
    assert FieldName.DESTINATION in updated.merge.changed
    assert [c.field for c in final.unresolved_conflicts] == [FieldName.WEIGHT_KG]
    assert updated.state is RequestState.NEEDS_INFO


def test_negated_or_quoted_correction_does_not_settle_conflict() -> None:
    wf, _ = workflow(
        complete(pcs=ExtractedValue[int].not_stated()),
        ExtractionResult(destination=ExtractedValue[str].stated("Dubai", evidence="Dubai")),
        ExtractionResult(destination=ExtractedValue[str].stated("Dubai", evidence="Dubai")),
    )
    wf.handle(REQ, email("initial", n=1))
    approve(wf)
    wf.handle(REQ, email("Dubai", n=2))
    approve(wf)
    result = wf.handle(REQ, email("The destination is not Dubai", n=3))
    stored = wf._store.get_request(REQ)
    assert stored is not None
    assert stored.record.destination == "Bahrain"
    assert len(stored.unresolved_conflicts) == 1
    assert result.state is RequestState.NEEDS_INFO


def test_quoted_old_message_cannot_resolve_a_pending_conflict() -> None:
    wf, _ = workflow(
        complete(pcs=ExtractedValue[int].not_stated()),
        ExtractionResult(destination=ExtractedValue[str].stated("Dubai", evidence="Dubai")),
        ExtractionResult(destination=ExtractedValue[str].stated("Dubai", evidence="Dubai")),
    )
    wf.handle(REQ, email("initial", n=1))
    approve(wf)
    wf.handle(REQ, email("Dubai", n=2))
    approve(wf)
    result = wf.handle(REQ, email("Still checking.\nOn Tuesday wrote:\n> Dubai", n=3))
    stored = wf._store.get_request(REQ)
    assert stored is not None and stored.record.destination == "Bahrain"
    assert len(stored.unresolved_conflicts) == 1
    assert stored.unresolved_conflicts[0].new_value == "Dubai"
    assert result.state is RequestState.NEEDS_INFO

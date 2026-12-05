"""Redacted production examples: operations must not become rate requests."""

import pytest

from translog_quote.domain.conversation.intent import (
    MailIntent,
    quotation_intent,
    requests_new_quotation,
)


@pytest.mark.parametrize(
    "body",
    [
        "Acknowledgments\nPlease do the needful.",
        "Please arrange pickup. Cargo 4 cartons, 640 kg, Delhi to Singapore.",
        "Kindly release the AWB. Weight 640 kg.",
        "Booking confirmed. Please arrange collection.",
        "Shipment is in transit. Onward movement will be updated.",
        "Thank you for your RFQ. Our rates below: USD 3.80/kg.",
        "We offer rates based on the cargo details below. 640 kg.",
        "Please find our rates below: USD 3.80/kg. 640 kg.",
        "Please find rates below: INR 350/kg. AMD to DEL.",
    ],
)
def test_operational_current_text_does_not_inherit_quoted_rfq(body: str) -> None:
    assert quotation_intent("Re: Air freight rate request", body) is MailIntent.OPERATIONAL


@pytest.mark.parametrize(
    "body",
    [
        "Please share your best rates for 640 kg Delhi to Singapore.",
        "Please quote this new shipment. 4 cartons, 640 kg.",
        "Awaiting rates for the subject shipment.",
        "Could you please check if there is any possibility to match our indication of INR 705/kg?",
        "ARRANGE TO QUOTE YOUR LOWEST AIR Freight of attached invoice and packing list.",
        "Please arrange booking. Please inform the total lump sum cost of the shipment.",
    ],
)
def test_explicit_current_quotation_request_is_retained(body: str) -> None:
    assert quotation_intent("Re: Booking", body) is MailIntent.QUOTATION


def test_shipment_facts_alone_require_intent_review() -> None:
    assert (
        quotation_intent("Re: Old quotation", "640 kg, 4 cartons, DEL to SIN")
        is MailIntent.UNCERTAIN
    )


def test_explicit_separate_request_does_not_inherit_old_shipment() -> None:
    assert requests_new_quotation("Please quote a separate shipment enquiry.")
    assert not requests_new_quotation("The same shipment is now ready for pickup.")


def test_provider_context_recovers_employee_sent_header_gap() -> None:
    from tests.unit.test_inbound_router import ENQUIRY_ID, enquiry

    from translog_quote.domain.conversation import Thread
    from translog_quote.domain.conversation.correlation import HeaderChainCorrelation

    email = enquiry().model_copy(
        update={
            "in_reply_to": "<employee-sent@example.com>",
            "references": (),
            "conversation_message_ids": (ENQUIRY_ID,),
        }
    )
    policy = HeaderChainCorrelation()
    assert (
        policy.correlate(email, (Thread(request_id="f:original", message_ids=(ENQUIRY_ID,)),))
        == "f:original"
    )


def test_provider_thread_with_two_requests_requires_review() -> None:
    from tests.unit.test_inbound_router import ENQUIRY_ID, enquiry

    from translog_quote.domain.conversation import AmbiguousCorrelation, Thread
    from translog_quote.domain.conversation.correlation import HeaderChainCorrelation

    email = enquiry().model_copy(
        update={"conversation_message_ids": (ENQUIRY_ID, "<other@example.com>")}
    )
    result = HeaderChainCorrelation().correlate(
        email,
        (
            Thread(request_id="f:first", message_ids=(ENQUIRY_ID,)),
            Thread(request_id="f:second", message_ids=("<other@example.com>",)),
        ),
    )
    assert isinstance(result, AmbiguousCorrelation)


def test_attachment_only_reply_and_thanks_with_new_information_require_review() -> None:
    assert quotation_intent("Re: RFQ", "PFA\nFrom: Customer\nPlease quote") is MailIntent.UNCERTAIN
    assert quotation_intent("Re: RFQ", "Thanks, the weight is 640 kg") is MailIntent.UNCERTAIN


def test_context_recovery_still_rejects_a_different_sender() -> None:
    from tests.unit.test_inbound_router import ENQUIRY_EXTRACTION, ENQUIRY_ID, build, enquiry, reply

    router, sink, store = build(ENQUIRY_EXTRACTION)
    first = router.route(enquiry())
    assert first.request_id is not None
    router.approve(first.request_id, by="Test operator")
    spoofed = reply().model_copy(
        update={
            "from_address": "other@example.com",
            "in_reply_to": "<employee@example.com>",
            "references": (),
            "conversation_message_ids": (ENQUIRY_ID,),
        }
    )
    routed = router.route(spoofed)
    assert routed.request_id == first.request_id
    assert routed.needs_manual_review is False
    assert store.get_request(first.request_id).client_address == "client@example.com"
    assert len(sink.sent) == 1


@pytest.mark.parametrize("budget", [1, 2])
@pytest.mark.parametrize("sent_bridge", [False, True])
def test_gmail_header_context_uses_an_extra_budgeted_read(budget: int, sent_bridge: bool) -> None:
    from tests.unit.test_gmail_email_source import MAILBOX, FakeTransport, b64, headers, message

    from translog_quote.adapters.email import GmailEmailSource

    full = message(
        gmail_id="abc123",
        thread_id="def456",
        internal_date="1795000000000",
        payload={
            "mimeType": "text/plain",
            "headers": headers(
                **{"Message-ID": "<reply@example.com>", "In-Reply-To": "<employee@example.com>"}
            ),
            "body": {"data": b64("The weight is 640 kg.")},
        },
    )
    earlier = message(internal_date="1794000000000")
    earlier["payload"]["headers"] = headers(**{"Message-ID": "<original@example.com>"})
    if sent_bridge:
        earlier["labelIds"] = ["SENT"]
        earlier["payload"]["headers"] = headers(
            **{"Message-ID": "<employee@example.com>", "In-Reply-To": "<original@example.com>"}
        )
    transport = FakeTransport(
        {
            "profile": {"emailAddress": MAILBOX},
            "messages/abc123": full,
            "threads/def456": {"messages": [earlier, full]},
        }
    )
    source = GmailEmailSource(
        transport,
        mailbox_address=MAILBOX,
        max_results=50,
        get_budget=budget,
        seen=lambda mid: mid == "<original@example.com>",
    )
    source.last_gets = 0
    received = []
    assert source._ingest("abc123", received, skip_seen=True)
    if budget == 1:
        assert not received
        assert source.last_checkpoint_unsafe
        assert source.last_budget_exhausted
        assert not any(p == "threads/def456" for p, _ in transport.calls)
        return
    assert received[0].conversation_message_ids == ("<original@example.com>",)
    assert source.last_gets == 1  # caller accounts for messages.get
    assert [p for p, _ in transport.calls].count("threads/def456") == 1


def test_operational_mail_is_recorded_without_creating_a_request() -> None:
    from tests.unit.test_inbound_router import build, enquiry

    router, sink, store = build()
    email = enquiry().model_copy(
        update={"subject": "Re: RFQ", "body_text": "Please arrange pickup. 640 kg."}
    )
    result = router.route(email)
    assert result.ignored
    assert store.get_request(result.request_id) is None
    assert router.already_processed(email.message_id)
    assert not sink.sent


def test_new_shipment_in_existing_conversation_keeps_separate_identity() -> None:
    from tests.unit.test_inbound_router import ENQUIRY_EXTRACTION, build, enquiry, reply

    router, sink, store = build(ENQUIRY_EXTRACTION, ENQUIRY_EXTRACTION)
    first = router.route(enquiry())
    old = store.get_request(first.request_id)
    second = router.route(
        reply().model_copy(update={"body_text": "Please quote this new shipment. 640 kg."})
    )
    assert second.request_id != first.request_id
    assert not second.is_reply
    assert store.get_request(first.request_id) == old
    assert not sink.sent


def test_known_operational_followup_preserves_request_and_marks_seen() -> None:
    from tests.unit.test_inbound_router import ENQUIRY_EXTRACTION, build, enquiry, reply

    router, sink, store = build(ENQUIRY_EXTRACTION)
    first = router.route(enquiry())
    old = store.get_request(first.request_id)
    email = reply().model_copy(update={"body_text": "Please arrange pickup. Cargo 640 kg."})
    result = router.route(email)
    assert result.request_id == first.request_id
    assert result.ignored
    assert router.already_processed(email.message_id)
    assert store.get_request(first.request_id) == old
    assert not sink.sent


def test_operational_words_in_signature_do_not_define_customer_intent() -> None:
    assert (
        quotation_intent(
            "Re: Old RFQ",
            "Please check the attached details.\nBest Regards,\nCustomer\n"
            "Booking confirmation subject to space.",
        )
        is MailIntent.UNCERTAIN
    )


def test_conditional_booking_terms_do_not_turn_unknown_reply_into_operations() -> None:
    assert (
        quotation_intent(
            "Re: RFQ",
            "The weight is 640 kg.\nSubject to booking confirmation.",
        )
        is MailIntent.UNCERTAIN
    )


def test_unsent_draft_gate_blocks_recovered_context_but_not_explicit_new_rfq() -> None:
    from tests.unit.test_inbound_router import ENQUIRY_ID, reply

    from translog_quote.interface.web.live_session import LiveSession

    blocked = {ENQUIRY_ID: "f:original"}
    recovered = reply().model_copy(
        update={
            "in_reply_to": "<employee@example.com>",
            "references": (),
            "conversation_message_ids": (ENQUIRY_ID,),
        }
    )
    assert LiveSession._blocked_request_for(recovered, blocked) == "f:original"
    new = recovered.model_copy(update={"body_text": "Please quote this new shipment. 640 kg."})
    assert LiveSession._blocked_request_for(new, blocked) is None


def test_operational_unsent_recovery_does_not_commit_over_the_draft() -> None:
    from tests.unit.test_inbound_router import ENQUIRY_EXTRACTION, build, enquiry, reply

    from translog_quote.errors import IllegalTransition

    router, sink, store = build(ENQUIRY_EXTRACTION)
    first = router.route(enquiry())
    email = reply().model_copy(update={"body_text": "Please arrange pickup. 640 kg."})
    with pytest.raises(IllegalTransition, match="Operational correspondence"):
        router.route(email, unsent_reply_to=first.request_id)
    assert router.pending_draft(first.request_id) is not None
    assert not router.already_processed(email.message_id)
    assert not sink.sent


def test_reply_headers_prevent_an_unprefixed_old_subject_creating_a_new_enquiry() -> None:
    from tests.unit.test_inbound_router import ENQUIRY_EXTRACTION, build, reply

    router, sink, store = build(ENQUIRY_EXTRACTION)
    email = reply(in_reply_to="<unknown-parent>", references=()).model_copy(
        update={"subject": "Air freight enquiry BOM to JFK"}
    )
    result = router.route(email)
    assert result.needs_manual_review
    held = store.get_request(result.request_id)
    assert held.state.value == "manual_review"
    assert any("Quotation intent" in n for n in held.manual_review_notes)
    assert not sink.sent

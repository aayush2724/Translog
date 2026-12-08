"""M2-A storage compatibility and semantic rollback safety.

M2-A adds no field to any persisted or queued model. Attachment and
auto-reply facts travel beside ``RawEmail`` and are never stored. A successor is
an ordinary ``QuotationRequest`` with a structural id, so the rollback reader
(c10d3b2) loads it unchanged. The accepted rollback consequences are written in
plan §13.7: after a rollback a successor is counted as an enquiry, and later
replies correlate by headers as c10d3b2 always did.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from tests.unit.test_end_to_end_regressions import CLIENT, _full_record
from tests.unit.test_reply_gate_and_extraction_isolation import ProviderExtractor

from translog_quote import bootstrap
from translog_quote.adapters.clock import FixedClock
from translog_quote.adapters.store import JsonFileStore
from translog_quote.config import Settings
from translog_quote.domain.clarification.pending import DraftSnapshot
from translog_quote.domain.conversation import Thread
from translog_quote.domain.conversation.successor import (
    is_reopen_successor,
    parse_successor,
    root_of,
    successor_id,
)
from translog_quote.domain.email import InboundFacts, RawEmail
from translog_quote.domain.email.facts import AttachmentInfo
from translog_quote.domain.workflow import TRANSITIONS, QuotationRequest, RequestState

#: Field sets of the persisted models as of c10d3b2 (the rollback reader).
C10D3B2_FIELDS = {
    QuotationRequest: {
        "asked_about", "clarification_followup_sent_at", "client_address",
        "failure_notice_sent_at", "final_reply_text", "manual_review_notes",
        "operator_goods_type", "operator_goods_type_by", "operator_goods_type_fingerprint",
        "rate_preference", "record", "request_id", "resolution_note", "resolved_at",
        "resolved_by", "settled_at", "state", "unresolved_conflicts",
    },
    RawEmail: {
        "body_text", "conversation_message_ids", "from_address", "in_reply_to",
        "message_id", "received_at", "references", "subject",
    },
    Thread: {"message_ids", "request_id"},
    DraftSnapshot: {
        "checkpoint_at", "draft", "enquiry", "previous_message_ids", "previous_state",
        "request", "round_number", "subject", "thread",
    },
}  # fmt: skip


def test_no_persisted_model_gained_a_field() -> None:
    for model, fields in C10D3B2_FIELDS.items():
        assert set(model.model_fields) == fields, model.__name__


def test_successor_ids_are_structural_and_keep_the_mailbox_prefix() -> None:
    assert successor_id("e:R-GMAIL-1", 1) == "e:R-GMAIL-1~r1"
    assert parse_successor("e:R-GMAIL-1~r12") == ("e:R-GMAIL-1", 12)
    assert root_of("e:R-GMAIL-1~r2") == "e:R-GMAIL-1"
    for plain in ("R-1", "e:R-1", "R-<a~r@b>", "R-1~r0", "R-1~r", "R-1~rx"):
        assert not is_reopen_successor(plain), plain


def test_a_successor_has_a_legal_way_out_on_the_rollback_desk() -> None:
    """c10d3b2 can resolve MANUAL_REVIEW, so a rolled-back desk is never stuck."""
    assert RequestState.RESOLVED in TRANSITIONS[RequestState.MANUAL_REVIEW]


def test_routing_stores_no_attachment_facts_and_reloads_strictly(tmp_path: Path) -> None:
    store = JsonFileStore(tmp_path)
    store.save_request(
        QuotationRequest(
            request_id="R-Q",
            state=RequestState.QUOTATION_SENT,
            record=_full_record("R-Q", ship_date=date(2026, 12, 1)),
            client_address=CLIENT,
        )
    )
    store.save_thread(Thread(request_id="R-Q", message_ids=("<q@c.example>",)))
    router = bootstrap.build_inbound_router(
        Settings(_env_file=None),  # type: ignore[call-arg]
        new_request_id=lambda e: "R-NEW",
        store=store,
        extractor=ProviderExtractor({}),  # type: ignore[arg-type]
        clock=FixedClock(),
    )
    facts = InboundFacts(
        attachments=(AttachmentInfo("secret-rfq.pdf", "application/pdf", 900, "unsupported"),)
    )
    reply = RawEmail(
        message_id="<again@c.example>",
        from_address=CLIENT,
        subject="Re: Rate",
        body_text="Please resend with insurance.",
        received_at=FixedClock().now(),
        in_reply_to="<q@c.example>",
        references=("<q@c.example>",),
    )
    new = RawEmail(
        message_id="<pdf@c.example>",
        from_address="someone@else.example",
        subject="Shipment",
        body_text="",
        received_at=FixedClock().now(),
    )
    router.route(reply, facts=facts)
    router.route(new, facts=facts)

    raw = "".join(p.read_text() for p in tmp_path.glob("*.json"))
    assert "auto_submitted" not in raw and '"attachments"' not in raw
    reloaded = JsonFileStore(tmp_path)
    ids = sorted(r.request_id for r in reloaded.all_requests())
    assert ids == ["R-NEW", "R-Q", "R-Q~r1"]
    for request in reloaded.all_requests():
        QuotationRequest.model_validate(json.loads(request.model_dump_json()))

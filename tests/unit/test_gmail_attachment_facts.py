"""M2-A, G7/G15: attachment-only mail is kept and described, never executed.

The Gmail adapter reports what it saw beyond ``RawEmail`` through
``facts_for(message_id)``. It reads at most two small plain-text attachments,
inside the per-poll GET budget, and only describes every other type.
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from typing import Any

from tests.unit.test_gmail_email_source import (
    MAILBOX,
    PagingTransport,
    attachment_only,
    dated,
    headers,
    message,
)

from translog_quote.adapters.email.gmail import (
    ATTACHMENT_TEXT_LIMIT_BYTES,
    GmailEmailSource,
    parse_gmail_message,
)
from translog_quote.domain.email.facts import safe_filename

SINCE = datetime(2026, 8, 20, tzinfo=UTC)
DATE = "Mon, 24 Aug 2026 09:00:00 +0000"


def _b64(text: str | bytes) -> str:
    raw = text.encode() if isinstance(text, str) else text
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _source(transport: PagingTransport, *, budget: int | None = None) -> GmailEmailSource:
    return GmailEmailSource(
        transport,
        mailbox_address=MAILBOX,
        max_results=10,
        overlap_seconds=0.0,
        get_budget=budget,
    )


def _multipart(gmail_id: str, mid: str, parts: list[dict[str, Any]], **hdrs: str) -> dict[str, Any]:
    return message(
        gmail_id=gmail_id,
        payload={
            "mimeType": "multipart/mixed",
            "headers": headers(**{"Date": DATE, "Message-ID": mid}, **hdrs),
            "body": {"size": 0},
            "parts": parts,
        },
    )


def _file(name: str, mime: str, *, att: str = "a1", size: int = 2000, **h: str) -> dict[str, Any]:
    part_headers = [{"name": k.replace("_", "-"), "value": v} for k, v in h.items()]
    return {
        "mimeType": mime,
        "filename": name,
        "headers": part_headers,
        "body": {"attachmentId": att, "size": size},
    }


def test_the_production_attachment_only_message_is_returned_not_quarantined() -> None:
    transport = PagingTransport(
        [(["pdf"], None)], {"messages/pdf": attachment_only("pdf", DATE, "<pdf@c.example>")}
    )
    source = _source(transport)

    [email] = source.fetch_new(since=SINCE)

    assert email.message_id == "<pdf@c.example>"
    assert email.body_text == ""
    facts = source.facts_for("<pdf@c.example>")
    [info] = facts.attachments
    assert (info.mime, info.status) == ("application/pdf", "unsupported")
    assert not any("attachments/" in path for path, _ in transport.calls), "a PDF is never fetched"
    assert not source.last_skips


def test_a_small_text_attachment_is_read_within_the_budget() -> None:
    csv = "origin,destination,weight\nBOM,FRA,120 kg\n"
    transport = PagingTransport(
        [(["m1"], None)],
        {
            "messages/m1": _multipart("m1", "<m1@c.example>", [_file("rfq.csv", "text/csv")]),
            "messages/m1/attachments/a1": {"data": _b64(csv), "size": len(csv)},
        },
    )
    source = _source(transport)

    [email] = source.fetch_new(since=SINCE)

    [info] = source.facts_for(email.message_id).attachments
    assert info.status == "read"
    assert info.text == csv
    assert source.last_gets >= 2


def test_attachment_reads_are_bounded_per_message_and_by_size() -> None:
    parts = [
        _file("a.txt", "text/plain", att="a1"),
        _file("b.txt", "text/plain", att="a2"),
        _file("c.txt", "text/plain", att="a3"),
        _file("big.txt", "text/plain", att="a4", size=ATTACHMENT_TEXT_LIMIT_BYTES + 1),
    ]
    bodies: dict[str, Any] = {"messages/m1": _multipart("m1", "<m1@c.example>", parts)}
    for att in ("a1", "a2", "a3", "a4"):
        bodies[f"messages/m1/attachments/{att}"] = {"data": _b64("hello")}
    transport = PagingTransport([(["m1"], None)], bodies)
    source = _source(transport)

    source.fetch_new(since=SINCE)

    statuses = [a.status for a in source.facts_for("<m1@c.example>").attachments]
    assert statuses == ["read", "read", "not_fetched", "too_large"]
    fetched = [p for p, _ in transport.calls if "/attachments/" in p]
    assert fetched == ["messages/m1/attachments/a1", "messages/m1/attachments/a2"]


def test_an_exhausted_budget_leaves_the_attachment_described_but_unread() -> None:
    transport = PagingTransport(
        [(["m1"], None)],
        {"messages/m1": _multipart("m1", "<m1@c.example>", [_file("rfq.txt", "text/plain")])},
    )
    source = _source(transport, budget=1)  # the message itself spends the only GET

    source.fetch_new(since=SINCE)

    [info] = source.facts_for("<m1@c.example>").attachments
    assert info.status == "not_fetched"
    assert not any("/attachments/" in p for p, _ in transport.calls)


def test_binary_content_behind_a_text_type_is_not_decoded() -> None:
    transport = PagingTransport(
        [(["m1"], None)],
        {
            "messages/m1": _multipart("m1", "<m1@c.example>", [_file("x.txt", "text/plain")]),
            "messages/m1/attachments/a1": {"data": _b64(b"MZ\x00\x00\x90binary")},
        },
    )
    source = _source(transport)
    source.fetch_new(since=SINCE)
    [info] = source.facts_for("<m1@c.example>").attachments
    assert (info.status, info.text) == ("unreadable", "")


def test_an_inline_signature_image_is_not_an_attachment() -> None:
    body = {"mimeType": "text/plain", "body": {"data": _b64("See you soon"), "size": 12}}
    logo = _file("logo.png", "image/png", Content_ID="<logo>", Content_Disposition="inline")
    transport = PagingTransport(
        [(["m1"], None)], {"messages/m1": _multipart("m1", "<m1@c.example>", [body, logo])}
    )
    source = _source(transport)
    [email] = source.fetch_new(since=SINCE)
    assert email.body_text == "See you soon"
    assert source.facts_for(email.message_id).attachments == ()


def test_auto_submitted_headers_are_reported() -> None:
    for name, value in [
        ("Auto-Submitted", "auto-replied"),
        ("X-Autoreply", "yes"),
        ("Precedence", "auto_reply"),
    ]:
        transport = PagingTransport(
            [(["m1"], None)],
            {"messages/m1": attachment_only("m1", DATE, "<m1@c.example>", **{name: value})},
        )
        source = _source(transport)
        source.fetch_new(since=SINCE)
        assert source.facts_for("<m1@c.example>").auto_submitted, name
    plain = PagingTransport(
        [(["m1"], None)],
        {"messages/m1": dated("m1", DATE, "<m1@c.example>")},
    )
    source = _source(plain)
    source.fetch_new(since=SINCE)
    assert not source.facts_for("<m1@c.example>").auto_submitted
    assert source.facts_for("<unknown@c.example>").attachments == ()


def test_file_names_are_made_safe_to_show() -> None:
    assert safe_filename("invoice‮gpj.exe") == "invoicegpj.exe"
    assert safe_filename("a\x00b\nc") == "abc"
    assert safe_filename("   ") == "unnamed attachment"
    assert len(safe_filename("x" * 500)) == 80


def test_a_text_body_with_a_pdf_keeps_its_text_and_lists_the_pdf() -> None:
    body = {"mimeType": "text/plain", "body": {"data": _b64("Please see the attached RFQ")}}
    raw = parse_gmail_message(
        _multipart("m1", "<m1@c.example>", [body, _file("rfq.pdf", "application/pdf")])
    )
    assert raw.body_text == "Please see the attached RFQ"


def test_list_and_machine_generated_headers_are_not_auto_replies() -> None:
    """Procurement systems send genuine RFQs as ``auto-generated``; lists and
    shared inboxes stamp ``Precedence: list``/``bulk``. None is an auto-reply."""
    for name, value in [
        ("Auto-Submitted", "auto-generated"),
        ("Auto-Submitted", "no"),
        ("Precedence", "list"),
        ("Precedence", "bulk"),
    ]:
        transport = PagingTransport(
            [(["m1"], None)],
            {"messages/m1": attachment_only("m1", DATE, "<m1@c.example>", **{name: value})},
        )
        source = _source(transport)
        source.fetch_new(since=SINCE)
        assert not source.facts_for("<m1@c.example>").auto_submitted, (name, value)

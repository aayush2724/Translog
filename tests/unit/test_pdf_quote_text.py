"""M4 stretch: quotation PDF text, behind an off-by-default flag (synthetic)."""

from __future__ import annotations

import base64
import builtins
from typing import Any

import pytest
from tests.unit.test_gmail_email_source import MAILBOX, headers, message

from translog_quote.adapters.email.gmail import GmailEmailSource
from translog_quote.adapters.email.pdf_quote import pdf_quote_text
from translog_quote.config.settings import ConversationSettings
from translog_quote.domain.conversation.reconstruction import MailboxMessage
from translog_quote.domain.conversation.roles import IdentityRegistry
from translog_quote.pipeline.conversation.reconstructor import (
    PDF_TEXT_MARKER,
    ConversationReconstructor,
)

QUOTE_LINE = "Total charges USD 1,240 for 320 kg BOM to DXB"


def _pdf(text: str) -> bytes:
    """A one-page PDF with ``text`` on it, written by hand (no library)."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _with_pdf(raw: bytes) -> dict[str, Any]:
    return message(
        payload={
            "mimeType": "multipart/mixed",
            "headers": headers(),
            "body": {"size": 0},
            "parts": [
                {"mimeType": "text/plain", "body": {"data": _b64(b"Please see attached.")}},
                {
                    "mimeType": "application/pdf",
                    "filename": "quote.pdf",
                    "body": {"size": len(raw), "data": _b64(raw)},
                },
            ],
        }
    )


class _NoCalls:
    def get_json(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        raise AssertionError(f"unexpected Gmail call {path}")


def _source(enabled: bool) -> GmailEmailSource:
    return GmailEmailSource(_NoCalls(), mailbox_address=MAILBOX, pdf_quote_text=enabled)


def test_the_flag_is_off_by_default() -> None:
    assert ConversationSettings().pdf_quote_text is False
    off = _source(False)._mailbox_message(_with_pdf(_pdf(QUOTE_LINE)))
    assert off is not None
    assert off.attachment_text == ""
    assert off.attachment_kinds == ("application/pdf",)


def test_with_the_flag_the_pdf_text_is_read() -> None:
    on = _source(True)._mailbox_message(_with_pdf(_pdf(QUOTE_LINE)))
    assert on is not None
    assert QUOTE_LINE in on.attachment_text
    assert on.attachment_unreadable is False


@pytest.mark.parametrize(
    "raw",
    [b"not a pdf at all", b"%PDF-1.4\n garbage", b"%PDF-" + b"x" * (3 * 1024 * 1024)],
)
def test_an_unreadable_pdf_is_marked_not_guessed(raw: bytes) -> None:
    assert pdf_quote_text(raw) is None
    on = _source(True)._mailbox_message(_with_pdf(raw))
    assert on is not None
    assert on.attachment_text == ""
    assert on.attachment_unreadable is True


def test_without_pypdf_the_pdf_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    real = builtins.__import__

    def refuse(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "pypdf":
            raise ImportError(name)
        return real(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", refuse)
    assert pdf_quote_text(_pdf(QUOTE_LINE)) is None


def test_the_pdf_text_becomes_evidence_text_after_a_marker() -> None:
    reconstructor = ConversationReconstructor(object(), IdentityRegistry(), account_id="a")
    plain = MailboxMessage(message_id="<m@x>", sender="c@example.com", body_text="See attached.")
    with_pdf = plain.model_copy(update={"attachment_text": QUOTE_LINE})
    without = reconstructor._message(plain, "c@example.com", frozenset(), is_anchor=True)
    assert PDF_TEXT_MARKER not in without.current_text
    read = reconstructor._message(with_pdf, "c@example.com", frozenset(), is_anchor=True)
    assert read.current_text.endswith(f"{PDF_TEXT_MARKER}\n{QUOTE_LINE}")

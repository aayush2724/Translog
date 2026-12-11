"""Text of a quotation PDF attached to a conversation message (plan §8, M4).

Behind ``TRANSLOG_CONVERSATION__PDF_QUOTE_TEXT`` (off by default). The text is
only ever *evidence text*: an observation's span must still be found in it
(V2), and it is never executed, rendered or used to decide anything by itself.
``pypdf`` is the optional ``eval`` extra, imported lazily: without it, or on any
damaged, encrypted or image-only file, the attachment is simply unreadable.
"""

from __future__ import annotations

import io

#: A PDF bigger than this is not fetched.
PDF_QUOTE_MAX_BYTES = 2 * 1024 * 1024
#: At most this many pages, and this many characters of text, are kept.
PDF_QUOTE_MAX_PAGES = 5
PDF_QUOTE_MAX_CHARS = 16_000


def pdf_quote_text(data: bytes) -> str | None:
    """The PDF's text, or ``None`` when it cannot be read."""
    if not data.startswith(b"%PDF-") or len(data) > PDF_QUOTE_MAX_BYTES:
        return None
    try:
        import pypdf
    except ImportError:
        return None
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            return None
        pages = [page.extract_text() or "" for page in reader.pages[:PDF_QUOTE_MAX_PAGES]]
    except Exception:  # noqa: BLE001 - pypdf raises a wide range on damaged files
        return None
    text = "\n".join(pages).replace("\x00", "").strip()
    return text[:PDF_QUOTE_MAX_CHARS] or None

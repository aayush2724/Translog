"""Synthetic Gmail API payloads and an offline transport that serves them.

The replay feeds the **production** Gmail parser, intake filters and employee
verification through this transport. It answers only the read paths those code
paths use (``messages/<id>`` and ``threads/<id>``) and raises on anything else,
so a replay can never fall through to a network call or a write.
"""

from __future__ import annotations

import base64
from email.utils import format_datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from translog_quote.evaluation.conversation.schema import ConversationCase, FixtureMessage


class OfflineTransportError(RuntimeError):
    """The replay asked for something the offline transport does not serve."""


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _resolve(case: ConversationCase, ref: str) -> str:
    """A message key in this case, or an external ``<id>`` kept verbatim."""
    if ref.startswith("<"):
        return ref
    return next(m.message_id for m in case.messages if m.key == ref)


def build_payload(case: ConversationCase, message: FixtureMessage) -> dict[str, Any]:
    """One ``messages.get(format=full)`` response for a fixture message."""
    headers: list[dict[str, str]] = [
        {"name": "Authentication-Results", "value": value}
        for value in message.authentication_results
    ]
    headers += [
        {"name": "From", "value": message.sender},
        {"name": "To", "value": ", ".join(message.to)},
        {"name": "Subject", "value": message.subject},
        {"name": "Date", "value": format_datetime(message.at)},
        {"name": "Message-ID", "value": message.message_id},
    ]
    if message.cc:
        headers.append({"name": "Cc", "value": ", ".join(message.cc)})
    if message.in_reply_to:
        headers.append({"name": "In-Reply-To", "value": _resolve(case, message.in_reply_to)})
    if message.references:
        refs = " ".join(_resolve(case, ref) for ref in message.references)
        headers.append({"name": "References", "value": refs})
    headers += [{"name": k, "value": v} for k, v in message.extra_headers.items()]

    parts: list[dict[str, Any]] = []
    if message.body_kind == "plain":
        parts.append({"mimeType": "text/plain", "body": {"data": _b64(message.body)}})
    elif message.body_kind == "html":
        parts.append({"mimeType": "text/html", "body": {"data": _b64(message.body)}})
    for index, attachment in enumerate(message.attachments):
        parts.append(
            {
                "mimeType": attachment.mime,
                "filename": attachment.name,
                "body": {"attachmentId": f"att{index}", "size": attachment.size},
            }
        )
    return {
        "id": message.gmail_id,
        "threadId": message.thread,
        "labelIds": list(message.labels),
        "internalDate": str(int(message.at.timestamp() * 1000)),
        "payload": {"mimeType": "multipart/mixed", "headers": headers, "parts": parts},
    }


class OfflineGmailTransport:
    """Serves one case's synthetic mailbox. GET-shaped reads only."""

    def __init__(self, case: ConversationCase) -> None:
        self._messages = {m.gmail_id: build_payload(case, m) for m in case.messages}
        # Only attachment text a fixture declares is served (dev schema field).
        self._attachments = {
            f"{m.gmail_id}/attachments/att{i}": a.content
            for m in case.messages
            for i, a in enumerate(m.attachments)
            if a.content is not None
        }
        self._threads: dict[str, list[dict[str, Any]]] = {}
        for message in case.messages:
            self._threads.setdefault(message.thread, []).append(self._messages[message.gmail_id])
        self.calls: list[str] = []

    def get_json(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        self.calls.append(path)
        kind, _, ident = path.partition("/")
        if kind == "messages" and ident in self._attachments:
            return {"data": _b64(self._attachments[ident])}
        if kind == "messages" and ident in self._messages:
            return self._messages[ident]
        if kind == "threads" and ident in self._threads:
            return {"id": ident, "historyId": "1", "messages": list(self._threads[ident])}
        if kind == "threads":
            return {"id": ident, "messages": []}
        raise OfflineTransportError(f"offline replay does not serve {path!r}")

    def close(self) -> None:
        return None

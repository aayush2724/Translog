"""Inbound and outbound mail."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

from translog_quote.domain.email import OutboundMessage, RawEmail

if TYPE_CHECKING:
    from datetime import datetime

    from translog_quote.domain.conversation import Thread


class EmailSource(Protocol):
    """Where inbound messages come from.

    Understands mail, not cargo. It must not parse shipment fields, and it must not
    call a model — a regex that extracts "500 kg" belongs in extraction or nowhere.
    """

    def fetch_new(self, *, since: datetime | None = None) -> tuple[RawEmail, ...]:
        """Inbound messages to consider this poll.

        ``since`` is the operations-mode watermark: implementations that can
        bound the read by date should fetch messages received at or after it
        (minus a safe overlap), oldest-first. ``None`` means no bound — the
        original newest-first slice — which is what demonstration mode and the
        fixtures use."""
        ...


@runtime_checkable
class SentReplySource(EmailSource, Protocol):
    """Optional mailbox capability for checking a request's outbound replies."""

    mailbox_revision: str | None

    def enquiry_thread(self, message_id: str) -> str | None: ...

    def find_sent_reply_in_thread(
        self,
        thread_id: str,
        after_timestamp: float,
        *,
        before_timestamp: float | None = None,
        original: str,
        client: str,
        request_id: str,
        threads: tuple[Thread, ...],
    ) -> str | None: ...


class EmailSink(Protocol):
    """Where outbound messages go — clarifications and quotations."""

    def send(self, message: OutboundMessage) -> None: ...

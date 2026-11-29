"""Outbound delivery policy for a desk running without send permission."""

from translog_quote.domain.email import OutboundMessage
from translog_quote.errors import PermanentFailure


class OutboundDisabled(PermanentFailure):
    """The operator disabled delivery before any provider request."""


class DisabledEmailSink:
    """Reject delivery locally, including callers that request single-attempt delivery."""

    def refuse(self) -> None:
        raise OutboundDisabled("Outbound Gmail is disabled. No email was sent.")

    def send(self, message: OutboundMessage) -> None:
        self.refuse()

    send_once = send

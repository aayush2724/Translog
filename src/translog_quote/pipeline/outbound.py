"""Outbound delivery policy for a desk running without send permission."""

import hashlib
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from translog_quote.errors import IllegalTransition

if TYPE_CHECKING:
    from translog_quote.ports import EmailSink
    from translog_quote.ports.store import DraftStorePort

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


class DeliveryHeld(IllegalTransition):
    """A prior attempt requires checking the mailbox before further action."""


def deliver_once(
    sink: "EmailSink",
    store: "DraftStorePort",
    kind: Literal["quotation", "manual", "review", "no_rates"],
    message: OutboundMessage,
    *,
    operator: str | None = None,
) -> None:
    if isinstance(sink, DisabledEmailSink):
        sink.refuse()
    if not message.request_id or not message.to_address.strip():
        raise DeliveryHeld("Missing request or recipient.")
    digest = hashlib.sha256(message.model_dump_json().encode()).hexdigest()
    # Editing a quotation cannot bypass its original claim. Manual follow-ups
    # and internal reviews are distinct messages within a customer thread.
    intent = json.dumps(
        [kind, message.request_id, None if kind in {"quotation", "no_rates"} else digest]
    )
    evidence = {
        "kind": kind,
        "request": message.request_id,
        "recipient": message.to_address,
        "thread": message.in_reply_to,
        "payload_sha256": digest,
        "operator": operator,
        "at": datetime.now(UTC).isoformat(),
        "state": "pending",
    }
    try:
        prior = store.claim_delivery(intent, json.dumps(evidence))
        if prior is not None:
            if kind in {"review", "no_rates"} and json.loads(prior)["state"] == "accepted":
                return
            raise DeliveryHeld(
                "Prior delivery intent exists. Check Gmail Sent and the request audit."
            )
        getattr(sink, "send_once", sink.send)(message)
        evidence["state"] = "accepted"
        store.confirm_delivery(intent, json.dumps(evidence))
    except DeliveryHeld:
        raise
    except Exception as exc:
        raise DeliveryHeld("Delivery unconfirmed. Check Gmail Sent and the request audit.") from exc

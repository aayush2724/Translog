"""Strict enough address checks at the Gmail parse and outbound boundaries."""

import pytest
from pydantic import ValidationError

from translog_quote.adapters.email.gmail import parse_gmail_message
from translog_quote.domain.email import OutboundMessage
from translog_quote.domain.email.model import validate_email_address
from translog_quote.errors import ContractViolation


@pytest.mark.parametrize(
    "address",
    [
        "client@example.com",
        "Client+rates@example.co.uk",
        '"quoted local"@example.com',
        "user@xn--bcher-kva.example",
        "Client Name <client@example.com>",
    ],
)
def test_accepts_valid_addr_specs(address: str) -> None:
    assert validate_email_address(address) == address
    assert OutboundMessage(to_address=address, subject="s", body_text="b").to_address == address


@pytest.mark.parametrize(
    "address",
    [
        "",
        "not-an-address",
        "a@@example.com",
        "@example.com",
        "a@",
        "a b@example.com",
        "a@example..com",
        "a@-invalid.example",
        "a@invalid-.example",
        "a@example.com\nBcc:other@example.com",
        "first@example.com, second@example.com",
        "Customers: first@example.com, second@example.com;",
        "a" * 65 + "@example.com",
        "a@" + "x" * 64 + ".example",
    ],
)
def test_rejects_malformed_or_oversized_recipients(address: str) -> None:
    with pytest.raises(ValueError, match="Invalid mailbox address"):
        validate_email_address(address)
    with pytest.raises(ValidationError):
        OutboundMessage(to_address=address, subject="s", body_text="b")


def test_gmail_source_rejects_malformed_from_before_creating_raw_email() -> None:
    message = {
        "id": "gmail-id",
        "internalDate": "1790000000000",
        "payload": {
            "headers": [
                {"name": "From", "value": "Customer <client@@example.com>"},
                {"name": "Message-ID", "value": "<one@example.com>"},
            ]
        },
    }

    with pytest.raises(ContractViolation, match="no parseable From address"):
        parse_gmail_message(message)

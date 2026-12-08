"""M2-A: conditional statements, negation and conflicting quotations, explicitly.

``review_response`` only ever suggests. These tests fix which suggestion each
kind of evidence produces, and which suggestions hold automatic delivery.
"""

from __future__ import annotations

import pytest

from translog_quote.domain.conversation.employee_response import (
    REVIEW_PREFIX,
    blocks_automatic_delivery,
    review_eligible,
    review_response,
)
from translog_quote.domain.conversation.successor import is_acknowledgement_only
from translog_quote.domain.workflow import RequestState

QUOTE = (True, "Our air freight charges BOM-FRA are USD 2.85 per kg, all in.")


def _note(*messages: tuple[bool, str]) -> str:
    note = review_response(list(messages))
    assert note is not None
    assert note.startswith(REVIEW_PREFIX)
    return note.removeprefix(REVIEW_PREFIX)


@pytest.mark.parametrize(
    "reply",
    [
        "We accept your quotation provided transit is under 2 days.",
        "We accept your quotation subject to a 48 hour cut-off.",
        "We accept your quotation but need the pickup on Friday.",
        "We approve your rates, can you confirm the transit time?",
    ],
)
def test_a_conditional_acceptance_is_never_read_as_acceptance(reply: str) -> None:
    note = _note(QUOTE, (False, reply))
    assert "conditional" in note and "accept pricing" not in note
    assert blocks_automatic_delivery((REVIEW_PREFIX + note,))


def test_an_unconditional_acceptance_keeps_its_wording() -> None:
    assert "accept pricing" in _note(QUOTE, (False, "We have approved your quotation."))


@pytest.mark.parametrize(
    "reply",
    [
        "Sorry, we cannot accept this, too expensive.",
        "We do not accept the quotation.",
        "We will not proceed with this shipment.",
        "The shipment is cancelled.",
    ],
)
def test_negation_and_declines_are_not_acceptance(reply: str) -> None:
    note = _note(QUOTE, (False, reply))
    assert "decline or object" in note
    assert blocks_automatic_delivery((REVIEW_PREFIX + note,))


def test_a_repricing_request_keeps_its_wording() -> None:
    assert "further pricing" in _note(QUOTE, (False, "Can you share a better rate?"))


def test_two_different_prices_without_a_revision_conflict() -> None:
    note = _note(QUOTE, (True, "Our air freight charges BOM-FRA are USD 3.40 per kg."))
    assert note.startswith("quotations conflict")
    assert blocks_automatic_delivery((REVIEW_PREFIX + note,))


def test_a_conflict_is_not_hidden_by_a_later_acceptance() -> None:
    note = _note(
        QUOTE,
        (True, "Our air freight charges BOM-FRA are USD 3.40 per kg."),
        (False, "We have approved your quotation."),
    )
    assert note.startswith("quotations conflict")


def test_a_marked_revision_supersedes_rather_than_conflicts() -> None:
    note = _note(QUOTE, (True, "Revised air freight charges: USD 2.60 per kg."))
    assert "revised quotation replaces" in note


def test_the_same_price_repeated_is_not_a_conflict() -> None:
    note = _note(QUOTE, (True, "As discussed, our freight charges are USD 2.85 per kg."))
    assert note == "quotation found. Verify terms and customer decision."


def test_a_price_quoted_back_in_history_is_not_our_quotation() -> None:
    quoted_back = "Noted.\n\nOn Mon, Desk wrote:\n> Our freight charges are USD 2.85 per kg."
    assert review_response([(False, quoted_back)]) is None


def test_review_eligibility_does_not_depend_on_pricing_or_the_pause() -> None:
    """G17: the predicate has no input for a rate job, a quotation decision or
    the automation pause, and admits the pricing and approval states."""
    for state in (
        RequestState.VALIDATED,
        RequestState.RATE_SELECTED,
        RequestState.PENDING_APPROVAL,
    ):
        assert review_eligible(
            state, looks_like_an_enquiry=True, reconciled=False, failure_notice_sent=False
        )
    for state in (RequestState.QUOTATION_SENT, RequestState.RESOLVED):
        assert not review_eligible(
            state, looks_like_an_enquiry=True, reconciled=False, failure_notice_sent=False
        )
    assert not review_eligible(
        RequestState.VALIDATED,
        looks_like_an_enquiry=True,
        reconciled=True,
        failure_notice_sent=False,
    )


@pytest.mark.parametrize(
    ("text", "ack"),
    [
        ("Thanks, noted!", True),
        ("Well received, thanks. Regards", True),
        ("ok", True),
        ("Thank you. Please also add insurance.", False),
        ("Thanks, can you include insurance?", False),
        ("", False),
    ],
)
def test_only_pure_acknowledgements_stay_on_a_closed_request(text: str, ack: bool) -> None:
    assert is_acknowledgement_only(text) is ack

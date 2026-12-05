from translog_quote.domain.conversation.employee_response import review_response


def test_acknowledgement_is_not_a_quotation() -> None:
    note = review_response([(True, "Noted. We will revert with rates shortly.")])
    assert note is not None and "acknowledgement found" in note


def test_quote_acceptance_and_repricing_are_distinct_review_suggestions() -> None:
    quote = (True, "Please find our air freight rates below: USD 2.35/kg.")
    assert "quotation found" in (review_response([quote]) or "")
    accept = (False, "We have approved your quotation. Please arrange pickup.")
    assert "accept pricing" in (review_response([quote, accept]) or "")
    revision = (False, "Please share a better rate.")
    assert "further pricing" in (review_response([quote, accept, revision]) or "")

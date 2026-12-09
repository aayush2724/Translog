"""M3 outcome engine: pure-domain rules (plan §9, §10).

Every conversation here is synthetic and built directly, with roles already
assigned; the reconstructor and its identity checks are tested separately.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from translog_quote.domain.conversation.observation import (
    CheckedObservation,
    Observation,
    ObservationKind,
    Polarity,
    Role,
    Validity,
)
from translog_quote.domain.conversation.outcome import DeskFacts, propose
from translog_quote.domain.conversation.reconstruction import (
    Completeness,
    ConversationMessage,
    ReconstructedConversation,
)
from translog_quote.domain.conversation.status import (
    BusinessStatus as B,
)
from translog_quote.domain.conversation.status import (
    ConversationStatus,
    derive_legacy_status,
    load_status,
)
from translog_quote.domain.workflow import RequestState as S

CLIENT = "buyer@client.example"
EMPLOYEE = "agent@forwarder.example"
T0 = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)


def msg(
    key: str,
    role: Role,
    text: str,
    *,
    minutes: int,
    reply_to: str | None = None,
    sender: str | None = None,
    to: tuple[str, ...] | None = None,
    anchor: bool = False,
    thread: str = "t1",
) -> ConversationMessage:
    default_sender = CLIENT if role is Role.CUSTOMER else EMPLOYEE
    default_to = (EMPLOYEE,) if role is Role.CUSTOMER else (CLIENT,)
    return ConversationMessage(
        message_id=f"<{key}@mail.example>",
        gmail_id=key,
        provider_thread=thread,
        role=role,
        direction="inbound" if role is Role.CUSTOMER else "outbound",
        sender=sender or default_sender,
        recipients=to or default_to,
        sent_at=T0 + timedelta(minutes=minutes),
        in_reply_to=f"<{reply_to}@mail.example>" if reply_to else None,
        references=(f"<{reply_to}@mail.example>",) if reply_to else (),
        current_text=text,
        is_anchor=anchor,
        cross_thread=thread != "t1",
    )


def conv(*messages: ConversationMessage, complete: bool = True) -> ReconstructedConversation:
    return ReconstructedConversation(
        request_id="r1",
        anchor_message_id=messages[0].message_id,
        client_address=CLIENT,
        messages=messages,
        completeness=Completeness(
            anchor_found=True,
            sent_side_visible=True,
            truncated=not complete,
        ),
    )


RFQ = msg(
    "rfq",
    Role.CUSTOMER,
    "Please quote 2 pallets FRA to JFK, 400 kg.",
    minutes=0,
    anchor=True,
)
QUOTE = msg(
    "quote",
    Role.VERIFIED_EMPLOYEE,
    "Our rate for FRA-JFK is USD 1,250 all in, valid 7 days.",
    minutes=30,
    reply_to="rfq",
)
DESK = DeskFacts(state=S.VALIDATED, lane=("FRA", "JFK"))


def model(kind: ObservationKind, message: ConversationMessage, span: str) -> CheckedObservation:
    return CheckedObservation(
        observation=Observation(kind=kind, message_id=message.message_id, span=span),
        validity=Validity.VALID,
        author_role=message.role,
    )


# --- legacy derivation (§10.1) ----------------------------------------------


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (S.RECEIVED, B.OPEN),
        (S.VALIDATED, B.OPEN),
        (S.QUOTATION_SENT, B.QUOTED),
        (S.ACCEPTED, B.ACCEPTED),
        (S.DECLINED, B.DECLINED),
        (S.RESOLVED, B.CLOSED_UNSPECIFIED),
    ],
)
def test_legacy_status_is_derived_from_the_workflow_state(state: S, expected: B) -> None:
    assert derive_legacy_status(state, None, ())[0] is expected


def test_an_intent_hold_maps_to_needs_review_and_other_reviews_to_open() -> None:
    held = ("Quotation intent or original conversation requires review: x",)
    assert derive_legacy_status(S.MANUAL_REVIEW, None, held)[0] is B.NEEDS_REVIEW
    assert derive_legacy_status(S.MANUAL_REVIEW, None, ("Other reason",))[0] is B.OPEN


def test_a_future_or_invalid_status_row_is_ignored_not_misread() -> None:
    row = ConversationStatus(request_id="r1", status=B.QUOTED)
    assert load_status(row.model_dump_json()) == row
    future = row.model_dump(mode="json") | {"schema_version": 99}
    import json

    assert load_status(json.dumps(future)) is None
    assert load_status("not json") is None
    assert load_status(None) is None


# --- employee quotation recognition -----------------------------------------


def test_an_employee_quote_in_the_thread_suggests_quoted_waiting_on_customer() -> None:
    p = propose(conv(RFQ, QUOTE), DESK)
    assert (p.to_status, p.owner, p.level) == (B.QUOTED, "customer", "suggest")
    assert p.current_quote_message_id == QUOTE.message_id
    assert p.employee_quoted


def test_an_employee_quote_in_another_thread_is_recognised() -> None:
    elsewhere = QUOTE.model_copy(update={"provider_thread": "t2", "cross_thread": True})
    p = propose(conv(RFQ, elsewhere), DESK)
    assert p.to_status is B.QUOTED
    assert p.current_quote_message_id == elsewhere.message_id


def test_a_price_from_an_unverified_internal_sender_never_quotes() -> None:
    forged = QUOTE.model_copy(update={"role": Role.UNVERIFIED_INTERNAL})
    p = propose(conv(RFQ, forged), DESK)
    assert p.to_status is not B.QUOTED
    assert p.owner == "us"


def test_a_revised_quote_becomes_the_current_one() -> None:
    revised = msg(
        "q2",
        Role.VERIFIED_EMPLOYEE,
        "Revised rate: USD 1,100 all in for FRA-JFK.",
        minutes=90,
        reply_to="quote",
    )
    p = propose(conv(RFQ, QUOTE, revised), DESK)
    assert p.to_status is B.QUOTED
    assert p.current_quote_message_id == revised.message_id
    assert not p.conflicting_quotes


def test_two_unchained_different_prices_abstain() -> None:
    other = msg(
        "qb",
        Role.VERIFIED_EMPLOYEE,
        "Our rate for FRA-JFK is USD 980 all in.",
        minutes=40,
        reply_to="rfq",
    )
    p = propose(conv(RFQ, QUOTE, other), DESK)
    assert p.abstained
    assert p.conflicting_quotes
    assert p.current_quote_message_id is None
    assert B.QUOTED in p.candidates


# --- customer decisions ------------------------------------------------------


def _accept(
    text: str = "We accept your offer, please proceed.", **kw: object
) -> ConversationMessage:
    return msg("acc", Role.CUSTOMER, text, minutes=120, reply_to="quote", **kw)  # type: ignore[arg-type]


def test_a_lexical_acceptance_alone_is_held_for_review_never_suggested() -> None:
    p = propose(conv(RFQ, QUOTE, _accept()), DESK)
    assert p.abstained
    assert B.ACCEPTED in p.candidates
    assert p.level == "visibility"


def test_a_model_acceptance_with_lexical_support_is_suggested() -> None:
    acc = _accept()
    obs = model(ObservationKind.QUOTE_ACCEPTED, acc, "We accept your offer")
    p = propose(conv(RFQ, QUOTE, acc), DESK, model_observations=(obs,))
    assert (p.to_status, p.owner) == (B.ACCEPTED, "none")
    assert p.level in ("suggest", "auto_eligible")


def test_a_conditional_acceptance_is_held_for_review() -> None:
    acc = _accept("We accept if you can confirm a Tuesday departure.")
    obs = model(ObservationKind.QUOTE_ACCEPTED, acc, "We accept if you can confirm")
    p = propose(conv(RFQ, QUOTE, acc), DESK, model_observations=(obs,))
    assert p.abstained
    assert any("R6" in r for r in p.reasons)


def test_an_acceptance_from_someone_other_than_the_customer_never_accepts() -> None:
    acc = _accept().model_copy(update={"role": Role.UNKNOWN, "sender": "x@other.example"})
    obs = model(ObservationKind.QUOTE_ACCEPTED, acc, "We accept your offer")
    p = propose(conv(RFQ, QUOTE, acc), DESK, model_observations=(obs,))
    assert p.to_status is not B.ACCEPTED


def test_an_acceptance_of_a_superseded_quote_is_held_for_review() -> None:
    revised = msg(
        "q2",
        Role.VERIFIED_EMPLOYEE,
        "Revised rate: USD 1,100 all in for FRA-JFK.",
        minutes=60,
        reply_to="quote",
    )
    acc = _accept()  # replies to the first, superseded quote
    obs = model(ObservationKind.QUOTE_ACCEPTED, acc, "We accept your offer")
    p = propose(conv(RFQ, QUOTE, revised, acc), DESK, model_observations=(obs,))
    assert p.to_status is not B.ACCEPTED


def test_an_acceptance_naming_another_lane_is_not_this_shipment() -> None:
    acc = _accept("We accept your offer for MUC-ORD, please proceed.")
    obs = model(ObservationKind.QUOTE_ACCEPTED, acc, "We accept your offer for MUC-ORD")
    p = propose(conv(RFQ, QUOTE, acc), DESK, model_observations=(obs,))
    assert p.to_status is not B.ACCEPTED


def test_a_negated_acceptance_is_not_an_acceptance() -> None:
    acc = _accept("We do not accept this offer.")
    p = propose(conv(RFQ, QUOTE, acc), DESK)
    assert p.to_status is not B.ACCEPTED
    assert B.ACCEPTED not in p.candidates


def test_a_decline_needs_model_evidence() -> None:
    dec = msg(
        "dec",
        Role.CUSTOMER,
        "Thanks, but we will go with another forwarder.",
        minutes=120,
        reply_to="quote",
    )
    lexical = propose(conv(RFQ, QUOTE, dec), DESK)
    assert lexical.to_status is not B.DECLINED
    obs = model(ObservationKind.QUOTE_DECLINED, dec, "we will go with another forwarder")
    p = propose(conv(RFQ, QUOTE, dec), DESK, model_observations=(obs,))
    assert (p.to_status, p.owner) == (B.DECLINED, "none")


def test_a_cancellation_closes_with_model_evidence() -> None:
    can = msg(
        "can",
        Role.CUSTOMER,
        "Please cancel this request, the shipment is cancelled.",
        minutes=60,
        reply_to="rfq",
    )
    obs = model(ObservationKind.REQUEST_CANCELLED, can, "the shipment is cancelled")
    p = propose(conv(RFQ, can), DESK, model_observations=(obs,))
    assert p.to_status is B.CANCELLED


def test_a_revision_request_after_a_quote_returns_the_work_to_us() -> None:
    rev = msg(
        "rev",
        Role.CUSTOMER,
        "Can you revise the quote for 600 kg instead?",
        minutes=120,
        reply_to="quote",
    )
    p = propose(conv(RFQ, QUOTE, rev), DESK)
    assert p.owner == "us"
    assert p.to_status in (B.OPEN, B.NEEDS_REVIEW)


# --- no-rates communication --------------------------------------------------


def test_an_employee_no_rates_reply_is_held_without_a_model() -> None:
    nr = msg(
        "nr",
        Role.VERIFIED_EMPLOYEE,
        "Unfortunately we are unable to quote this lane, no capacity available.",
        minutes=30,
        reply_to="rfq",
    )
    p = propose(conv(RFQ, nr), DESK)
    assert p.to_status is not B.CLOSED_WITHOUT_QUOTATION
    assert p.owner == "us"


def test_a_desk_no_rates_notice_is_deterministic() -> None:
    desk = DeskFacts(state=S.CLOSED_NO_RATES, lane=("FRA", "JFK"), no_rates_notice_audit=True)
    p = propose(conv(RFQ), desk)
    assert p.from_status is B.CLOSED_WITHOUT_QUOTATION or p.to_status is B.CLOSED_WITHOUT_QUOTATION


# --- reopening and pinning ---------------------------------------------------


def test_a_new_customer_message_after_a_close_reopens_for_review() -> None:
    row = ConversationStatus(request_id="r1", status=B.DECLINED, owner="none", version=3)
    again = msg(
        "again",
        Role.CUSTOMER,
        "Could you look at this again for next month?",
        minutes=300,
        reply_to="quote",
    )
    p = propose(conv(RFQ, QUOTE, again), DESK, row)
    assert p.to_status in (B.NEEDS_REVIEW, B.OPEN)
    assert p.owner == "us"


def test_a_pinned_status_only_moves_towards_visibility() -> None:
    row = ConversationStatus(
        request_id="r1", status=B.OPEN, owner="us", pinned_by_human=True, version=2
    )
    p = propose(conv(RFQ, QUOTE), DESK, row)
    assert p.to_status in (B.OPEN, B.NEEDS_REVIEW)


# --- abstention and determinism ---------------------------------------------


def test_incomplete_history_never_makes_a_step_auto_eligible() -> None:
    acc = _accept()
    obs = model(ObservationKind.QUOTE_ACCEPTED, acc, "We accept your offer")
    p = propose(conv(RFQ, QUOTE, acc, complete=False), DESK, model_observations=(obs,))
    assert p.level != "auto_eligible"
    assert not p.history_complete


def test_a_dropped_model_observation_is_ignored() -> None:
    acc = _accept("Thanks for the info.")
    obs = CheckedObservation(
        observation=Observation(
            kind=ObservationKind.QUOTE_ACCEPTED, message_id=acc.message_id, span="We accept"
        ),
        validity=Validity.DROPPED,
        author_role=Role.CUSTOMER,
    )
    p = propose(conv(RFQ, QUOTE, acc), DESK, model_observations=(obs,))
    assert p.to_status is not B.ACCEPTED


def test_a_negated_model_observation_is_not_e2() -> None:
    acc = _accept()
    obs = CheckedObservation(
        observation=Observation(
            kind=ObservationKind.QUOTE_ACCEPTED,
            message_id=acc.message_id,
            span="We accept your offer",
            polarity=Polarity.NEGATED,
        ),
        validity=Validity.VALID,
        author_role=Role.CUSTOMER,
    )
    p = propose(conv(RFQ, QUOTE, acc), DESK, model_observations=(obs,))
    assert p.to_status is not B.ACCEPTED


def test_the_engine_is_deterministic() -> None:
    c = conv(RFQ, QUOTE, _accept())
    assert propose(c, DESK) == propose(c, DESK)

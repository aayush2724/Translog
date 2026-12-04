"""The transition table and its enforcement."""

from __future__ import annotations

import pytest

from translog_quote.domain.workflow import TERMINAL_STATES, TRANSITIONS, RequestState
from translog_quote.errors import IllegalTransition
from translog_quote.pipeline import StateMachine


@pytest.fixture
def machine() -> StateMachine:
    return StateMachine()


def test_every_state_appears_in_the_transition_table() -> None:
    assert set(TRANSITIONS) == set(RequestState)


def test_every_transition_target_is_a_real_state() -> None:
    for source, targets in TRANSITIONS.items():
        for target in targets:
            assert isinstance(target, RequestState), f"{source} -> {target}"


def test_terminal_states_have_no_exits() -> None:
    """Terminal for automation means no automatic exit. The single exception is
    MANUAL_REVIEW, whose one exit is an operator marking it RESOLVED — a person's
    action, so a hand-over always has a defined end."""
    for state in TERMINAL_STATES - {RequestState.MANUAL_REVIEW}:
        assert TRANSITIONS[state] == frozenset()
    assert TRANSITIONS[RequestState.MANUAL_REVIEW] == frozenset({RequestState.RESOLVED})


def test_resolved_is_terminal_with_no_exits() -> None:
    assert RequestState.RESOLVED in TERMINAL_STATES
    assert TRANSITIONS[RequestState.RESOLVED] == frozenset()


def test_pending_approval_has_no_automatic_exit(machine: StateMachine) -> None:
    """BR-11: no timer, no default, no elapsed-time path to sending."""
    assert TRANSITIONS[RequestState.PENDING_APPROVAL] == frozenset(
        {RequestState.QUOTATION_SENT, RequestState.MAKER_REJECTED}
    )


def test_active_states_can_resolve_except_pending_approval(machine: StateMachine) -> None:
    for state in set(RequestState) - TERMINAL_STATES - {RequestState.PENDING_APPROVAL}:
        assert machine.can_transition(state, RequestState.RESOLVED)
    assert not machine.can_transition(RequestState.PENDING_APPROVAL, RequestState.RESOLVED)


def test_clarification_loop_returns_to_extracted(machine: StateMachine) -> None:
    """The one loop in scope, traversable any number of times."""
    assert machine.can_transition(RequestState.CLARIFICATION_SENT, RequestState.EXTRACTED)


def test_unsent_reply_transition_requires_explicit_verification(machine: StateMachine) -> None:
    with pytest.raises(IllegalTransition):
        machine.assert_transition(RequestState.NEEDS_INFO, RequestState.EXTRACTED)
    machine.assert_transition(
        RequestState.NEEDS_INFO, RequestState.EXTRACTED, verified_unsent_reply=True
    )


def test_extracted_can_hand_a_denied_shipment_to_a_person(machine: StateMachine) -> None:
    """A required field the client explicitly denied has nowhere automated to go,
    so EXTRACTED may hand it straight to MANUAL_REVIEW rather than stranding it."""
    assert machine.can_transition(RequestState.EXTRACTED, RequestState.MANUAL_REVIEW)


def test_illegal_transition_raises(machine: StateMachine) -> None:
    with pytest.raises(IllegalTransition) as excinfo:
        machine.assert_transition(RequestState.RECEIVED, RequestState.QUOTATION_SENT)

    assert "not permitted" in str(excinfo.value)


def test_terminal_state_cannot_be_left(machine: StateMachine) -> None:
    with pytest.raises(IllegalTransition):
        machine.assert_transition(RequestState.ACCEPTED, RequestState.QUOTATION_SENT)


def test_is_terminal(machine: StateMachine) -> None:
    assert machine.is_terminal(RequestState.DECLINED)
    assert not machine.is_terminal(RequestState.PENDING_APPROVAL)

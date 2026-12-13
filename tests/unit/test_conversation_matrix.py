"""M3 transition matrix, workflow effects and the mode table (plan §10.2–10.4)."""

from __future__ import annotations

import dataclasses

import pytest

from translog_quote.domain.conversation.decision import plan_decision
from translog_quote.domain.conversation.matrix import (
    CLOSING_TARGETS,
    FORBIDDEN_WORKFLOW,
    MATRIX,
    Column,
    Gates,
    Level,
    workflow_effect,
)
from translog_quote.domain.conversation.outcome import OutcomeProposal
from translog_quote.domain.conversation.rules import EvidenceClass
from translog_quote.domain.conversation.status import (
    CLOSED_STATUSES,
    BusinessStatus,
)
from translog_quote.domain.workflow import RequestState
from translog_quote.domain.workflow.state import TRANSITIONS

B = BusinessStatus


def test_every_status_has_a_row_and_every_row_every_column() -> None:
    assert set(MATRIX) == set(BusinessStatus)
    for status, row in MATRIX.items():
        assert set(row) == set(Column), status


def test_a_cell_with_a_target_has_an_acting_level_and_forbidden_cells_have_none() -> None:
    for status, row in MATRIX.items():
        for column, c in row.items():
            if c.level in (Level.F, Level.NA, Level.NONE):
                assert c.to is None or c.level is Level.NONE, (status, column)
            if c.to is not None:
                assert c.level in (Level.A, Level.SA, Level.S, Level.V, Level.H, Level.NONE), (
                    status,
                    column,
                )


def test_nothing_closes_a_request_on_visibility_alone() -> None:
    for status, row in MATRIX.items():
        for column, c in row.items():
            if c.level is Level.V and c.to is not None and c.to is not status:
                assert c.to not in CLOSED_STATUSES, (status, column)


def test_a_human_column_is_always_human() -> None:
    for status, row in MATRIX.items():
        assert row[Column.HUMAN].level is Level.H, status


@pytest.mark.parametrize("state", list(RequestState))
@pytest.mark.parametrize("target", list(BusinessStatus))
@pytest.mark.parametrize("employee_quoted", [False, True])
def test_every_workflow_effect_is_an_existing_legal_edge(
    state: RequestState, target: BusinessStatus, employee_quoted: bool
) -> None:
    effect = workflow_effect(state, target, employee_quoted=employee_quoted)
    if effect is None:
        return
    assert effect in TRANSITIONS[state], (state, target, effect)
    assert state not in FORBIDDEN_WORKFLOW
    assert (
        target in CLOSING_TARGETS
        or (target is B.QUOTED and employee_quoted)
        or (state is RequestState.QUOTATION_SENT)
    )


def test_an_approval_in_progress_is_never_moved() -> None:
    for state in FORBIDDEN_WORKFLOW:
        for target in BusinessStatus:
            assert workflow_effect(state, target, employee_quoted=True) is None


def test_a_desk_quote_outcome_uses_the_existing_edges() -> None:
    q = RequestState.QUOTATION_SENT
    assert workflow_effect(q, B.ACCEPTED, employee_quoted=False) is RequestState.ACCEPTED
    assert workflow_effect(q, B.DECLINED, employee_quoted=False) is RequestState.DECLINED
    assert workflow_effect(q, B.CANCELLED, employee_quoted=False) is RequestState.RESOLVED
    assert workflow_effect(q, B.NEEDS_REVIEW, employee_quoted=False) is None


def _proposal(level: str, to: BusinessStatus = B.ACCEPTED) -> OutcomeProposal:
    return OutcomeProposal(
        request_id="r1",
        from_status=B.QUOTED,
        from_owner="customer",
        to_status=to,
        owner="none",
        owner_reason="",
        level=level,  # type: ignore[arg-type]
        steps=(),
        events=(),
        reasons=(),
        evidence=EvidenceClass.E2,
        category="customer_accepted",
        history_complete=True,
    )


def test_mode_off_records_nothing() -> None:
    plan = plan_decision(
        _proposal("auto_eligible"), mode="off", state=RequestState.QUOTATION_SENT, gates=Gates()
    )
    assert not plan.record and not plan.apply_status and plan.workflow_effect is None


def test_shadow_records_but_never_applies() -> None:
    plan = plan_decision(
        _proposal("auto_eligible"), mode="shadow", state=RequestState.QUOTATION_SENT, gates=Gates()
    )
    assert plan.record and plan.shadow_only and not plan.apply_status
    assert plan.workflow_effect is None


def test_suggest_records_a_suggestion_without_an_effect() -> None:
    plan = plan_decision(
        _proposal("auto_eligible"), mode="suggest", state=RequestState.QUOTATION_SENT, gates=Gates()
    )
    assert plan.level == "suggest" and not plan.apply_status and plan.workflow_effect is None


def test_auto_needs_a_ceiling_of_auto() -> None:
    gates = Gates(mode=False)
    default = plan_decision(
        _proposal("auto_eligible"), mode="auto", state=RequestState.QUOTATION_SENT, gates=gates
    )
    assert default.level == "suggest"
    raised = plan_decision(
        _proposal("auto_eligible"),
        mode="auto",
        state=RequestState.QUOTATION_SENT,
        gates=gates,
        ceilings={"customer_accepted": "auto"},
    )
    assert raised.level == "auto" and raised.workflow_effect is RequestState.ACCEPTED


@pytest.mark.parametrize("gate", [f.name for f in dataclasses.fields(Gates) if f.name != "mode"])
def test_any_closed_gate_blocks_an_automatic_decision(gate: str) -> None:
    gates = dataclasses.replace(Gates(mode=False), **{gate: True})
    plan = plan_decision(
        _proposal("auto_eligible"),
        mode="auto",
        state=RequestState.QUOTATION_SENT,
        gates=gates,
        ceilings={"customer_accepted": "auto"},
    )
    assert plan.level == "suggest" and plan.workflow_effect is None
    assert f"G-{gate.upper()}" in plan.gates_closed


def test_a_visibility_change_applies_in_suggest_and_only_opt_in_in_shadow() -> None:
    p = _proposal("visibility", B.NEEDS_REVIEW)
    state = RequestState.VALIDATED
    assert plan_decision(p, mode="suggest", state=state, gates=Gates()).apply_status
    assert not plan_decision(p, mode="shadow", state=state, gates=Gates()).apply_status
    assert plan_decision(
        p, mode="shadow", state=state, gates=Gates(), visibility_writes=True
    ).apply_status
    assert plan_decision(p, mode="auto", state=state, gates=Gates()).workflow_effect is None

"""The rollback fence, older-writer detection and ledger integrity (§13.7).

Fenced and unfenced older writes, stale marking by a named person, no
re-application of an earlier decision, the G-FENCE gate on automatic
decisions, the operator command's dry run, and the integrity check over a
ledger written by the real engine and actions.
"""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from datetime import timedelta
from typing import Any

import pytest
from tests.unit import test_conversation_engine as e
from tests.unit.test_conversation_rollback import _observer

from translog_quote import bootstrap
from translog_quote.domain.conversation.integrity import (
    LinkIntegrityError,
    check_ci_integrity,
    rebuild_links,
)
from translog_quote.domain.conversation.observation import Observation, ObservationKind
from translog_quote.domain.conversation.roles import IdentityRegistry
from translog_quote.domain.conversation.status import BusinessStatus, ConversationStatus
from translog_quote.domain.workflow import RequestState
from translog_quote.errors import IllegalTransition
from translog_quote.pipeline.conversation.actions import ConversationActions
from translog_quote.pipeline.conversation.analyzer import ConversationAnalyzer
from translog_quote.pipeline.conversation.fence import assess, lift, record_fence, write_checkpoint
from translog_quote.pipeline.conversation.reconstructor import ConversationReconstructor

CLOCK = bootstrap.build_fixed_clock(e.T0 + timedelta(days=1))


def _requests(store: Any) -> dict[str, Any]:
    return {r.request_id: r for r in store.all_requests()}


def _suggested(store: Any) -> Any:
    observer = e.Observer(
        Observation(
            kind=ObservationKind.QUOTE_ACCEPTED,
            message_id=e.ACCEPT.message_id,
            span="We accept your offer",
        )
    )
    analysis, _ = e._analyzer(
        store,
        e.Source(e.RFQ, e.QUOTE_T2, e.ACCEPT),
        "suggest",
        observer=observer,
        max_model_calls=1,
    ).run("r1", thread_id="t1")
    return analysis.record


# --- fence states -------------------------------------------------------------


def test_no_checkpoint_refuses_auto_only() -> None:
    a = assess(e._store(), audit_len=0)
    assert a.state == "no_checkpoint" and not a.auto_allowed


def test_a_clean_checkpoint_allows_auto() -> None:
    store = e._store()
    write_checkpoint(store, by="system", audit_len=3, clock=CLOCK)
    a = assess(store, audit_len=3)
    assert a.state == "clean" and a.auto_allowed


def test_a_recorded_fence_refuses_auto_until_lifted() -> None:
    store = e._store()
    with pytest.raises(IllegalTransition):
        record_fence(store, by=" ", audit_len=0, clock=CLOCK)
    record_fence(store, by="Ana", audit_len=0, clock=CLOCK)
    assert assess(store, audit_len=0).state == "fenced"


def test_lifting_marks_what_changed_while_fenced_and_never_reapplies() -> None:
    store = e._store()
    suggestion = _suggested(store)
    version = store.ci_status("r1").version
    record_fence(store, by="Ana", audit_len=5, clock=CLOCK)
    # The older release (which ignores ci:*) lets a person resolve it.
    request = store.get_request("r1")
    store.save_request(
        request.model_copy(
            update={"state": RequestState.RESOLVED, "settled_at": e.T0 + timedelta(hours=9)}
        )
    )
    a = assess(store, audit_len=7)
    assert (a.state, a.changed, a.audit_grew_by) == ("fenced", ("r1",), 2)
    report = lift(store, by="Ben", note="Back on the new release.", audit_len=7, clock=CLOCK)
    assert report.stale == ["r1"] and report.rederived == ["r1"]
    assert report.integrity_problems == [] and report.auto_allowed
    row = store.ci_status("r1")
    assert row.status is BusinessStatus.CLOSED_UNSPECIFIED and row.version == version + 1
    assert row.analysed_revision is None
    assert row.analysed_through == e.T0 + timedelta(hours=9)
    last = next(d for d in store.ci_decisions("r1") if d.decision_id == row.last_decision_id)
    assert (last.level, last.by, last.category) == ("human", "Ben", "fence:rederive")
    # The suggestion made before the fence is never applied afterwards.
    actions = ConversationActions(store, CLOCK, account_id="acct")
    with pytest.raises(IllegalTransition, match="changed"):
        actions.confirm(suggestion.decision_id, by="Ben", note="ok", expected_version=row.version)
    assert assess(store, audit_len=7).state == "clean"


def test_an_unfenced_older_writer_is_detected_and_acknowledged() -> None:
    store = e._store()
    write_checkpoint(store, by="system", audit_len=0, clock=CLOCK)
    request = store.get_request("r1")
    store.save_request(request.model_copy(update={"client_address": "other@client.example"}))
    a = assess(store, audit_len=1)
    assert a.state == "older_writer" and a.changed == ("r1",) and not a.auto_allowed
    report = lift(
        store, by="Ben", note="Checked the older desk's change.", audit_len=1, clock=CLOCK
    )
    assert report.stale == ["r1"] and report.rederived == []  # no row to re-derive
    assert assess(store, audit_len=1).state == "clean"


def test_a_clean_store_has_nothing_to_lift() -> None:
    store = e._store()
    write_checkpoint(store, by="system", audit_len=0, clock=CLOCK)
    with pytest.raises(IllegalTransition):
        lift(store, by="Ben", note="x", audit_len=0, clock=CLOCK)


def test_the_fence_gate_blocks_automatic_decisions() -> None:
    store = e._store()
    registry = IdentityRegistry(
        employees={e.AGENT: "forwarder.example"}, company_domains=frozenset({"forwarder.example"})
    )
    analyzer = ConversationAnalyzer(
        store=store,
        reconstructor=ConversationReconstructor(
            e.Source(e.RFQ, e.QUOTE_T2, e.ACCEPT), registry, account_id="acct"
        ),
        clock=CLOCK,
        mode="auto",
        account_id="acct",
        observer=_observer(),
        max_model_calls=5,
        ceilings={"customer_accepted": "auto"},
        fence_closed=lambda: True,
    )
    analysis, _ = analyzer.run("r1", thread_id="t1")
    assert analysis.record.level == "suggest"
    assert "G-FENCE" in analysis.plan.gates_closed
    assert store.get_request("r1").state is RequestState.VALIDATED


# --- integrity ----------------------------------------------------------------


def test_a_ledger_written_by_the_engine_and_people_is_consistent() -> None:
    store = e._store()
    suggestion = _suggested(store)
    actions = ConversationActions(store, CLOCK, account_id="acct")
    confirmed = actions.confirm(
        suggestion.decision_id, by="Ana", note="Accepted.", expected_version=1
    )
    actions.reverse(confirmed.decision_id, by="Ben", note="Wrong.", expected_version=2)
    report = check_ci_integrity(store.ci_dump(), _requests(store))
    assert report.problems == [], report.problems
    assert report.counts["decisions"] == 3 and report.counts["archive"] == 1


def _dump_with(row: ConversationStatus, **extra: dict[str, str]) -> dict[str, dict[str, str]]:
    return {"status": {row.request_id: row.model_dump_json()}, **extra}


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (ConversationStatus(request_id="r1", version=0), "version 0"),
        (ConversationStatus(request_id="r1", version=1, last_decision_id="nope"), "last decision"),
        (ConversationStatus(request_id="ghost", version=1), "request missing"),
        (
            ConversationStatus(request_id="r1", version=1, successor_request_id="r1~r9"),
            "missing request",
        ),
        (
            ConversationStatus(request_id="r1", version=1, canonical_request_id="b:r2"),
            "crosses mailbox ownership",
        ),
        (
            ConversationStatus(request_id="r1", version=1, canonical_request_id="r1"),
            "points to itself",
        ),
    ],
)
def test_each_inconsistency_is_reported(row: ConversationStatus, expected: str) -> None:
    store = e._store()
    report = check_ci_integrity(_dump_with(row), _requests(store))
    assert any(expected in p for p in report.problems), report.problems


def test_a_future_schema_row_is_counted_not_an_error() -> None:
    raw = json.dumps({"schema_version": 99, "request_id": "r1"})
    report = check_ci_integrity({"status": {"r1": raw}}, _requests(e._store()))
    assert report.ok and report.future_rows == 1


def test_an_effect_without_its_archive_is_reported() -> None:
    from translog_quote.domain.conversation.decision import DecisionRecord

    record = DecisionRecord(
        decision_id="d1", request_id="r1", workflow_effect=RequestState.RESOLVED
    )
    report = check_ci_integrity(
        {"decisions": {"d1": record.model_dump_json()}}, _requests(e._store())
    )
    assert any("without an archive" in p for p in report.problems)


def test_link_rebuild_resolves_chains_and_refuses_cycles() -> None:
    store = e._store()
    other = store.get_request("r1").model_copy(update={"request_id": "r2"})
    third = store.get_request("r1").model_copy(update={"request_id": "r3"})
    store.save_request(other)
    store.save_request(third)
    rows = {
        "r3": ConversationStatus(request_id="r3", canonical_request_id="r2", version=1),
        "r2": ConversationStatus(request_id="r2", canonical_request_id="r1", version=1),
    }
    assert rebuild_links(rows, _requests(store)) == {"r3": "r1", "r2": "r1"}
    rows["r1"] = ConversationStatus(request_id="r1", canonical_request_id="r3", version=1)
    with pytest.raises(LinkIntegrityError, match="cycle"):
        rebuild_links(rows, _requests(store))


# --- the operator command -----------------------------------------------------


class _Audit:
    def __init__(self, n: int) -> None:
        self.events = [object()] * n


def _run(argv: list[str], store: Any, n: int = 0) -> tuple[int, str]:
    from translog_quote.interface.conversation_fence import main

    out = io.StringIO()
    with redirect_stdout(out):
        code = main(argv, store=store, audit=_Audit(n))
    return code, out.getvalue()


def test_the_command_is_a_dry_run_unless_told_to_write() -> None:
    store = e._store()
    code, out = _run(["record", "--by", "Ana"], store)
    assert code == 0 and json.loads(out)["written"] is False
    assert store.ci_meta() is None
    code, _ = _run(["record", "--by", "Ana", "--write"], store)
    assert code == 0 and store.ci_meta()["kind"] == "fence"
    code, out = _run(["status"], store)
    assert json.loads(out)["fence_state"] == "fenced"
    assert json.loads(out)["integrity"]["ok"] is True


def test_the_command_needs_a_named_person_and_a_reason() -> None:
    store = e._store()
    assert _run(["record"], store)[0] == 2
    assert _run(["lift", "--by", "Ana"], store)[0] == 2
    assert store.ci_meta() is None

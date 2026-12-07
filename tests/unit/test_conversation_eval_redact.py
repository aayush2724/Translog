"""Redaction, exercised on synthetic cases only (no real correspondence exists here)."""

from __future__ import annotations

from pathlib import Path

import pytest

from translog_quote.evaluation.conversation.dataset import load_dataset
from translog_quote.evaluation.conversation.redact import Redactor, residual_findings
from translog_quote.evaluation.conversation.replay import replay_case
from translog_quote.evaluation.conversation.scoring import score_case

DATASET = Path(__file__).resolve().parents[1] / "fixtures" / "conversations"
CASES = load_dataset(DATASET).cases
SECRET = b"synthetic-test-secret-0001"


def _redactor() -> Redactor:
    return Redactor(SECRET, mailbox_domain="translog.example", names=["Priya"])


def test_redaction_removes_addresses_names_and_identifiers() -> None:
    r = _redactor()
    text = r.text(
        "Call Priya on +91 22 4000 1234 or mail priya@acme.example; AWB 176-12345675; "
        "see https://acme.example/x. Ref <abc.1@acme.example>"
    )
    for leaked in ("Priya", "4000", "priya@acme", "12345675", "https://", "abc.1@"):
        assert leaked not in text
    assert "[phone]" in text and "[awb]" in text and "[url]" in text and "[name]" in text


def test_freight_facts_survive_redaction() -> None:
    text = _redactor().text("340 kg, 40x30x30 in, BOM to FRA, USD 2.85/kg, ready 2026-09-10")
    assert text == "340 kg, 40x30x30 in, BOM to FRA, USD 2.85/kg, ready 2026-09-10"


def test_pseudonyms_are_stable_and_keyed() -> None:
    a = _redactor().address("buyer@acme.example")
    assert a == _redactor().address("BUYER@acme.example")
    other = Redactor(b"another-secret-000000", mailbox_domain="translog.example")
    assert other.address("buyer@acme.example") != a
    assert _redactor().address("x@translog.example").endswith("@translog.example")


def test_a_short_secret_is_refused() -> None:
    with pytest.raises(ValueError):
        Redactor(b"short", mailbox_domain="translog.example")


@pytest.mark.parametrize("case", CASES, ids=[c.case_id for c in CASES])
def test_redaction_keeps_every_replay_outcome_and_leaves_no_residue(case: object) -> None:
    from translog_quote.evaluation.conversation.schema import ConversationCase

    assert isinstance(case, ConversationCase)
    redacted = _redactor().case(case)
    for active in (True, False):
        before = score_case(case, replay_case(case, rate_search_active=active))
        after = score_case(redacted, replay_case(redacted, rate_search_active=active))
        assert [(o.metric, o.ok) for o in before.outcomes] == [
            (o.metric, o.ok) for o in after.outcomes
        ]
    assert residual_findings(redacted, allowed_domains=()) == []
    original_addresses = {m.sender for m in case.messages if "translog" not in m.sender}
    assert original_addresses.isdisjoint({m.sender for m in redacted.messages})

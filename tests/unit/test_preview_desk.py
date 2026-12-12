"""The synthetic preview desk shows the ambiguous-enquiry lifecycle and cannot run unguarded."""

from __future__ import annotations

import pytest

from translog_quote.ops import preview_desk


def test_lifecycle_counts_each_enquiry_once_claims_no_quote_and_sends_nothing() -> None:
    out = preview_desk.check()
    held = {"received": 1, "pending": 1, "quoted": 0, "closed": 0}
    assert {k: out["arrival"][k] for k in held} == held, "the held enquiry is not counted"
    assert out["arrival"]["open_rows"] == ["manual_review", "needs_info"], "irrelevant mail: no row"
    assert out["after_redelivery"] == out["arrival"], "a redelivered email changes nothing"
    confirmed = {"received": 2, "pending": 2, "quoted": 0, "closed": 0}
    assert {k: out["after_confirmation"][k] for k in confirmed} == confirmed
    assert out["after_confirmation_and_redelivery"] == out["after_confirmation"]
    resolved = {"received": 2, "pending": 1, "quoted": 0, "closed": 1}
    assert {k: out["after_resolution"][k] for k in resolved} == resolved, "resolving stays counted"
    assert out["emails_sent"] == 0


def test_it_refuses_to_run_without_the_preview_flag_or_with_live_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TRANSLOG_PREVIEW", raising=False)
    assert preview_desk.main(["check"]) == 2
    monkeypatch.setenv("TRANSLOG_PREVIEW", "true")
    monkeypatch.setenv("TRANSLOG_QUEUE__REDIS_URL", "redis://never")
    assert preview_desk.main(["check"]) == 2

"""The synthetic preview desk shows the ambiguous-enquiry lifecycle and cannot run unguarded."""

from __future__ import annotations

import pytest

from translog_quote.ops import preview_desk


def test_lifecycle_counts_each_enquiry_once_and_sends_nothing() -> None:
    out = preview_desk.check()
    assert out["arrival"]["received"] == 1, "the held, ambiguous enquiry is not counted"
    states = sorted(out["arrival"]["rows"].values())
    assert states == ["manual_review", "needs_info"], "irrelevant mail creates no request"
    assert out["after_redelivery"] == out["arrival"], "a redelivered email changes nothing"
    assert out["after_confirmation"]["received"] == 2, "confirmation counts it"
    assert out["after_confirmation_and_redelivery"] == out["after_confirmation"]
    assert out["emails_sent"] == 0


def test_it_refuses_to_run_without_the_preview_flag_or_with_live_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TRANSLOG_PREVIEW", raising=False)
    assert preview_desk.main(["check"]) == 2
    monkeypatch.setenv("TRANSLOG_PREVIEW", "true")
    monkeypatch.setenv("TRANSLOG_QUEUE__REDIS_URL", "redis://never")
    assert preview_desk.main(["check"]) == 2

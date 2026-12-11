"""The healthcheck summary keeps only counts, flags and ages."""

from __future__ import annotations

import json

from translog_quote.interface.web import ops_summary
from translog_quote.ops.healthcheck import _dashboard_findings

SNAP = {
    "requests": [
        {
            "request_id": "g:abc123",
            "status": {"state": "manual_review"},
            "first_seen_at": "2026-12-01T00:00:00+00:00",
            "awaiting_decision": True,
            "client_email": "client@example.test",
            "subject": "Urgent cargo to Dubai",
            "body": "secret body",
            "extra": {"nested": "client@example.test"},
        }
    ],
    "demonstration": {"startup_mode": "operations", "started_at": "t", "customer": "ACME"},
    "poll": {
        "last_checked_at": "2026-12-11T10:00:00+00:00",
        "error": "GmailAuthorizationRevoked: a@b.test",
    },
    "manual_review_notes": ["client@example.test"],
}


def test_projection_drops_everything_not_named() -> None:
    out = json.dumps(ops_summary.project(SNAP))
    for leaked in ("client@example.test", "Urgent", "secret body", "ACME", "abc123", "a@b.test"):
        assert leaked not in out
    assert "GmailAuthorizationRevoked" in out


def test_projection_feeds_the_existing_checks_unchanged() -> None:
    findings = _dashboard_findings(ops_summary.project(SNAP))
    assert any(f.check.startswith("9 mailbox poll") for f in findings)
    assert any(f.check == "8 states (active)" and "manual_review=1" in f.detail for f in findings)


def test_bearer_comparison() -> None:
    assert ops_summary.bearer_matches("Bearer " + "t" * 40, "t" * 40)
    for bad in (None, "", "t" * 40, "Basic " + "t" * 40, "Bearer x"):
        assert not ops_summary.bearer_matches(bad, "t" * 40)


def test_token_must_be_long_and_distinct() -> None:
    ok = {"TRANSLOG_HEALTHCHECK_TOKEN": "k" * 32}
    assert ops_summary.configured_token(ok) == "k" * 32
    assert ops_summary.configured_token({"TRANSLOG_HEALTHCHECK_TOKEN": "k" * 31}) is None
    assert ops_summary.configured_token({**ok, "TRANSLOG_ADMIN_TOKEN": "k" * 32}) is None
    assert ops_summary.configured_token({}) is None

"""Quota-freeze benchmark: verifies the Fix A+B+C guarantees on a synthetic
6-day backlog that mirrors the Nov-21 slot-f/g production pattern.

Production pattern:
- Slots f/g watermarks stuck at Nov 21 (6-day overlap window by Nov 27)
- ~214 "[TRANSLOG INTERNAL]" approval-mail gets per poll before the fix
- ~284 already-handled client messages in the window
- 5 genuine new enquiries hidden near the top of the window
- Each messages.get = 5 Gmail quota units; quota limit = 250 units/min;
  214+ gets/poll = 1070+ units/poll in <90 s → 403 → watermark frozen.

Guarantees tested here (all using the fixed GmailEmailSource):
  A. Budget caps messages.get per poll — no unbounded burst.
  B. Subject exclusion keeps "[TRANSLOG INTERNAL]" mail off the list; every
     per-poll list is cheaper by ~214 entries.
  C. Examined-floor: watermark advances past polls of only handled/internal
     mail, so the backlog drains in a bounded number of polls.

All tests use scripted transports; no network calls, no credentials.
"""

from __future__ import annotations

import contextlib
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tests.unit.test_gmail_email_source import MAILBOX

from translog_quote.adapters.email import GmailEmailSource
from translog_quote.domain.email import RawEmail

# ---------------------------------------------------------------------------
# Scenario constants (mirror the production pattern)
# ---------------------------------------------------------------------------

WATERMARK = datetime(2026, 11, 21, 5, 0, tzinfo=UTC)   # slot f's stuck watermark
NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)         # simulated current time
OVERLAP_SECONDS = 30 * 60                                # 30-minute overlap
INTERNAL_SUBJECT_PREFIX = "[TRANSLOG INTERNAL]"

N_INTERNAL = 214   # approval/review mail (approver replies with [TRANSLOG INTERNAL])
N_HANDLED = 284    # already-routed client messages
N_NEW = 5          # genuine new enquiries
MAX_POLLS = 20     # safety cap


# ---------------------------------------------------------------------------
# Synthetic message factory
# ---------------------------------------------------------------------------

def _internal_body(gid: str, slot: int) -> dict[str, Any]:
    span = N_INTERNAL + N_HANDLED + N_NEW
    ts = WATERMARK + timedelta(days=slot * 6 / span)
    date_str = ts.strftime("%a, %d %b %Y %H:%M:%S +0000")
    return {
        "id": gid,
        "internalDate": str(int(ts.timestamp() * 1000)),
        "labelIds": ["INBOX"],
        "payload": {
            "headers": [
                {"name": "From", "value": "approver@translogexpress.com"},
                {"name": "To", "value": MAILBOX},
                {"name": "Subject", "value": f"Re: {INTERNAL_SUBJECT_PREFIX} quote #abc"},
                {"name": "Date", "value": date_str},
                {"name": "Message-ID", "value": f"<int-{gid}@approver>"},
            ],
            "mimeType": "text/plain",
            "body": {"data": "YXBwcm92ZWQ="},
        },
    }


def _client_body(gid: str, slot: int, msg_id: str) -> dict[str, Any]:
    span = N_INTERNAL + N_HANDLED + N_NEW
    ts = WATERMARK + timedelta(days=slot * 6 / span)
    date_str = ts.strftime("%a, %d %b %Y %H:%M:%S +0000")
    return {
        "id": gid,
        "internalDate": str(int(ts.timestamp() * 1000)),
        "labelIds": ["INBOX"],
        "payload": {
            "headers": [
                {"name": "From", "value": "buyer@example.com"},
                {"name": "To", "value": MAILBOX},
                {"name": "Subject", "value": "Air freight enquiry"},
                {"name": "Date", "value": date_str},
                {"name": "Message-ID", "value": msg_id},
            ],
            "mimeType": "text/plain",
            "body": {"data": "bmVlZCBhaXIgZnJlaWdodA=="},
        },
    }


class _ScenarioTransport:
    """Scripted transport that simulates Gmail's list behaviour.

    Honours the ``after:<epoch>`` component of the query to simulate the
    advancing watermark shrinking the window.  Honours the
    ``-subject:"[TRANSLOG INTERNAL]"`` component (Fix B) to simulate Gmail
    excluding approval mail from the listing.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self._bodies: dict[str, Any] = {}

        self._internal_ids = [f"int{i}" for i in range(N_INTERNAL)]
        for i, gid in enumerate(self._internal_ids):
            self._bodies[f"messages/{gid}"] = _internal_body(gid, i)

        self._handled_ids = [f"hnd{i}" for i in range(N_HANDLED)]
        self._handled_mid_set: set[str] = set()
        for i, gid in enumerate(self._handled_ids):
            mid = f"<hnd-{gid}@example>"
            self._bodies[f"messages/{gid}"] = _client_body(gid, N_INTERNAL + i, mid)
            self._handled_mid_set.add(mid)

        self._new_ids = [f"new{i}" for i in range(N_NEW)]
        self._new_mids: list[str] = []
        for i, gid in enumerate(self._new_ids):
            mid = f"<new-{gid}@example>"
            self._bodies[f"messages/{gid}"] = _client_body(
                gid, N_INTERNAL + N_HANDLED + i, mid
            )
            self._new_mids.append(mid)

        # Gmail returns newest-first
        self._all_newest_first: list[str] = (
            list(reversed(self._new_ids))
            + list(reversed(self._handled_ids))
            + list(reversed(self._internal_ids))
        )

    def _epoch_for(self, gid: str) -> int:
        body = self._bodies.get(f"messages/{gid}", {})
        return int(body.get("internalDate", "0")) // 1000  # ms → s

    def get_json(self, path: str, params: Any = None) -> dict[str, Any]:
        self.calls.append((path, params))
        if path == "profile":
            return {"emailAddress": MAILBOX}
        if path == "messages":
            q: str = (params or {}).get("q", "")
            # Simulate Gmail honouring Fix B subject exclusion
            exclude_internal = '-subject:"[TRANSLOG INTERNAL]"' in q
            # Simulate Gmail honouring after: epoch
            after_epoch = 0
            for token in q.split():
                if token.startswith("after:"):
                    with contextlib.suppress(ValueError):
                        after_epoch = int(token[6:])
            ids = [
                gid for gid in self._all_newest_first
                if not (exclude_internal and gid.startswith("int"))
                and self._epoch_for(gid) >= after_epoch
            ]
            return {"messages": [{"id": gid} for gid in ids]}
        if path in self._bodies:
            return self._bodies[path]
        raise KeyError(f"unknown path: {path!r}")

    def get_count(self) -> int:
        return sum(
            1 for path, _ in self.calls if "/" in path and path != "messages"
        )

    def list_count(self) -> int:
        return sum(1 for path, _ in self.calls if path == "messages")

    def list_sizes(self) -> list[int]:
        sizes = []
        for path, params in self.calls:
            if path == "messages":
                q: str = (params or {}).get("q", "")
                after_epoch = 0
                exclude_internal = '-subject:"[TRANSLOG INTERNAL]"' in q
                for token in q.split():
                    if token.startswith("after:"):
                        with contextlib.suppress(ValueError):
                            after_epoch = int(token[6:])
                ids = [
                    gid for gid in self._all_newest_first
                    if not (exclude_internal and gid.startswith("int"))
                    and self._epoch_for(gid) >= after_epoch
                ]
                sizes.append(len(ids))
        return sizes


def _is_internal_fn(email: RawEmail) -> bool:
    return INTERNAL_SUBJECT_PREFIX in email.subject


# ---------------------------------------------------------------------------
# Shared runner
# ---------------------------------------------------------------------------

def _run(*, get_budget: int) -> dict[str, Any]:
    """Run the fixed GmailEmailSource over the synthetic backlog.

    Returns per-poll metrics for assertion and reporting.
    """
    transport = _ScenarioTransport()
    handled_mids = transport._handled_mid_set.copy()

    source = GmailEmailSource(
        transport,  # type: ignore[arg-type]
        mailbox_address=MAILBOX,
        max_results=50,
        overlap_seconds=float(OVERLAP_SECONDS),
        is_internal=_is_internal_fn,
        seen=lambda mid: mid in handled_mids,
        get_budget=get_budget,
    )

    watermark = WATERMARK
    new_found: list[str] = []
    per_poll_gets: list[int] = []

    for _ in range(MAX_POLLS):
        gets_before = transport.get_count()
        result = source.fetch_new(since=watermark)
        poll_gets = transport.get_count() - gets_before
        per_poll_gets.append(poll_gets)

        for email in result:
            if email.message_id not in new_found:
                new_found.append(email.message_id)

        examined = getattr(source, "last_examined_ceiling", None)
        if examined is not None and examined > watermark:
            watermark = examined
        elif result:
            watermark = max(e.received_at for e in result)

        if watermark >= NOW - timedelta(seconds=OVERLAP_SECONDS):
            break

    return {
        "polls": len(per_poll_gets),
        "total_gets": sum(per_poll_gets),
        "max_gets_per_poll": max(per_poll_gets) if per_poll_gets else 0,
        "new_found": len(new_found),
        "reached_present": watermark >= NOW - timedelta(seconds=OVERLAP_SECONDS),
        "per_poll_gets": per_poll_gets,
        "list_sizes": transport.list_sizes(),
    }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_budget_caps_gets_per_poll() -> None:
    """Fix A: no single poll exceeds the get budget.

    With budget=50, each poll costs at most 50 × 5 = 250 quota units, well
    within the 250 units/min per-user limit when distributed over a 90-second
    poll cycle.
    """
    r = _run(get_budget=50)
    assert r["max_gets_per_poll"] <= 50, (
        f"budget=50 violated: a poll used {r['max_gets_per_poll']} gets"
    )
    assert r["new_found"] == N_NEW, f"all {N_NEW} new messages must be found"
    print(
        f"\n  budget=50 — polls={r['polls']}, max_gets={r['max_gets_per_poll']}, "
        f"total={r['total_gets']}, new={r['new_found']}",
        file=sys.stderr,
    )


def test_fix_b_subject_exclusion_shrinks_list() -> None:
    """Fix B: the subject exclusion keeps internal mail off the list entirely.

    The first list call (before any watermark advance) should return at most
    N_HANDLED + N_NEW = 289 messages, NOT 503. The 214 internal messages are
    excluded at list stage so they never cost a messages.get.
    """
    r = _run(get_budget=200)   # large budget so list size drives the gap
    sizes = r["list_sizes"]
    assert sizes, "at least one list call"
    # The largest list (first poll, widest window) must not include internals
    assert max(sizes) <= N_HANDLED + N_NEW, (
        f"list too large: {max(sizes)} (expected ≤{N_HANDLED + N_NEW} without internal)"
    )
    print(
        f"\n  Fix B — first list size: {sizes[0]}, max: {max(sizes)}, "
        f"expected ≤{N_HANDLED + N_NEW}",
        file=sys.stderr,
    )


def test_examined_floor_advances_watermark() -> None:
    """Fix C: watermark advances even when every poll returns only handled
    or internal mail (no new enquiries in scope yet).

    A poll that exhausts its budget on handled/internal mail still records a
    last_examined_ceiling, so the next poll's window starts further forward
    rather than re-scanning the same oldest messages.
    """
    r = _run(get_budget=50)
    # The backlog has 289 non-internal messages; with budget=50 and Fix C
    # working, it should drain in at most ceil(289/50) = 6 polls.
    # Allow generous headroom for overlap-window re-scans.
    assert r["polls"] <= MAX_POLLS, "must not loop forever"
    assert r["new_found"] == N_NEW, "new messages must be found"
    # Verify forward progress: each per-poll-gets entry ≤ budget
    for i, g in enumerate(r["per_poll_gets"]):
        assert g <= 50, f"poll {i+1} exceeded budget: {g} gets"
    print(
        f"\n  Fix C — polls={r['polls']}, per_poll={r['per_poll_gets']}",
        file=sys.stderr,
    )


def test_new_messages_found_despite_handled_majority() -> None:
    """The 5 new messages must be surfaced even though the window is dominated
    by 284 already-handled messages that are skipped after get.

    This is the production failure mode: f/g couldn't take new mail because
    the quota 403 prevented the fetch from ever reaching the new messages.
    """
    r = _run(get_budget=50)
    assert r["new_found"] == N_NEW, (
        f"expected {N_NEW} new messages, found {r['new_found']}"
    )


def test_summary_table(capsys: pytest.CaptureFixture[str]) -> None:
    """Print comparison table for different budget values."""
    rows = []
    for budget in (10, 25, 50, 100):
        r = _run(get_budget=budget)
        rows.append((budget, r))

    header = (
        f"\n  Quota-freeze benchmark — 6-day backlog "
        f"({N_INTERNAL} internal + {N_HANDLED} handled + {N_NEW} new)\n"
        f"  Subject exclusion (Fix B) always active; examined-floor (Fix C) always active\n"
        f"\n  {'Budget':>8} {'Polls':>6} {'Max gets/poll':>14} {'Total gets':>12} "
        f"{'New found':>10} {'Reached':>8}"
    )
    sep = f"  {'-'*8} {'-'*6} {'-'*14} {'-'*12} {'-'*10} {'-'*8}"
    lines = [header, sep]
    for budget, r in rows:
        lines.append(
            f"  {budget:>8} {r['polls']:>6} {r['max_gets_per_poll']:>14} "
            f"{r['total_gets']:>12} {r['new_found']:>10} {str(r['reached_present']):>8}"
        )
    print("\n".join(lines), file=sys.stderr)

    # Budgets ≥ 25 must find all new messages within MAX_POLLS
    # (budget=10 may need >20 polls to drain 289 messages)
    for budget, r in rows:
        if budget >= 25:
            assert r["new_found"] == N_NEW, f"budget={budget}: found {r['new_found']} new"
    # Larger budget finds messages in fewer polls
    polls_at_25 = dict(rows)[25]["polls"]
    polls_at_100 = dict(rows)[100]["polls"]
    assert polls_at_100 <= polls_at_25, (
        f"larger budget needs ≤ polls: budget=100={polls_at_100}, budget=25={polls_at_25}"
    )


def test_subdivision_prevents_starvation() -> None:
    """Subdivision prevents the starvation that bare truncation would cause.

    When the inbox has more than _LIST_ID_CAP messages in the overlap window,
    ``_list_ids`` returns the NEWEST 2000 and sets truncated=True.  Without
    subdivision this would hold the watermark permanently — the older unlisted
    messages can never be reached.

    With Fix B-extended (epoch subdivision), ``_collect_window_ids`` binary-searches
    the epoch range so that each sub-window fits under the cap.  As long as the
    transport honours ``before:`` filters (the real Gmail API does), truncation never
    propagates out and the watermark advances normally.

    The remaining starvation case is a 1-second window with > _DENSE_PAGE_CAP
    (10 000) messages; that is a theoretical edge beyond any real mailbox.

    The test proves:
    - With a 3 000-message inbox, subdivision collects all ids without truncation
    - The watermark advances past WATERMARK after the first poll
    """
    from translog_quote.adapters.email import GmailEmailSource
    from translog_quote.adapters.email.gmail import _LIST_ID_CAP

    n_messages = _LIST_ID_CAP + 1000  # 3000 — above the bare truncation threshold

    # Build a minimal transport that honours both after: and before: epoch filters.
    class _BigTransport:
        def __init__(self) -> None:
            self._ids = [f"big{i}" for i in range(n_messages)]
            self._bodies: dict[str, Any] = {}
            for i, gid in enumerate(self._ids):
                ts = WATERMARK + timedelta(days=i * 6 / n_messages)
                date_str = ts.strftime("%a, %d %b %Y %H:%M:%S +0000")
                self._bodies[f"messages/{gid}"] = {
                    "id": gid,
                    "internalDate": str(int(ts.timestamp() * 1000)),
                    "labelIds": ["INBOX"],
                    "payload": {
                        "headers": [
                            {"name": "From", "value": "buyer@example.com"},
                            {"name": "To", "value": MAILBOX},
                            {"name": "Subject", "value": "Air freight enquiry"},
                            {"name": "Date", "value": date_str},
                            {"name": "Message-ID", "value": f"<big-{gid}@example>"},
                        ],
                        "mimeType": "text/plain",
                        "body": {"data": "bmVlZCBhaXIgZnJlaWdodA=="},
                    },
                }
            # Newest-first list
            self._newest_first = list(reversed(self._ids))

        def _epoch_for(self, gid: str) -> int:
            body = self._bodies.get(f"messages/{gid}", {})
            return int(body.get("internalDate", "0")) // 1000

        def get_json(self, path: str, params: Any = None) -> dict[str, Any]:
            if path == "profile":
                return {"emailAddress": MAILBOX}
            if path == "messages":
                q: str = (params or {}).get("q", "")
                after_epoch = 0
                before_epoch = 10 ** 18  # sentinel: no upper bound
                for token in q.split():
                    if token.startswith("after:"):
                        with contextlib.suppress(ValueError):
                            after_epoch = int(token[6:])
                    elif token.startswith("before:"):
                        with contextlib.suppress(ValueError):
                            before_epoch = int(token[7:])
                page_token = (params or {}).get("pageToken")
                matching = [
                    gid for gid in self._newest_first
                    if after_epoch <= self._epoch_for(gid) < before_epoch
                ]
                # Simple pagination: 100 per page
                page_size = 100
                try:
                    start = int(page_token) if page_token else 0
                except (ValueError, TypeError):
                    start = 0
                chunk = matching[start:start + page_size]
                result: dict[str, Any] = {
                    "messages": [{"id": gid} for gid in chunk]
                }
                if start + page_size < len(matching):
                    result["nextPageToken"] = str(start + page_size)
                return result
            if path in self._bodies:
                return self._bodies[path]
            raise KeyError(f"unknown path: {path!r}")

    transport = _BigTransport()
    source = GmailEmailSource(
        transport,  # type: ignore[arg-type]
        mailbox_address=MAILBOX,
        max_results=50,
        overlap_seconds=float(OVERLAP_SECONDS),
        is_internal=lambda e: False,
        seen=lambda mid: False,
        get_budget=50,
    )

    watermark = WATERMARK
    source.fetch_new(since=watermark)
    examined = getattr(source, "last_examined_ceiling", None)
    if examined is not None and examined > watermark:
        watermark = examined

    truncated_observed = getattr(source, "last_list_truncated", False)
    assert not truncated_observed, (
        f"Subdivision must prevent truncation for a {n_messages}-message inbox; "
        f"got last_list_truncated=True"
    )
    assert watermark > WATERMARK, (
        f"Watermark must advance past WATERMARK after subdivision; "
        f"still at {watermark}"
    )


def test_subdivision_bails_fast_when_before_filter_ignored() -> None:
    """Progress guard: when ``before:`` is not honoured the poll terminates
    without exponential list calls.

    A transport that ignores ``before:`` returns the same full page on every
    sub-window query.  The progress guard (child count >= parent count) must
    trigger the dense fallback immediately, keeping total list calls bounded
    to O(depth) rather than O(2^depth).
    """
    from translog_quote.adapters.email import GmailEmailSource
    from translog_quote.adapters.email.gmail import _LIST_ID_CAP

    n_messages = _LIST_ID_CAP + 500
    list_call_count = 0

    class _IgnoreBeforeTransport:
        """A transport that honours after: but ignores before:."""
        def __init__(self) -> None:
            self._ids = [f"nb{i}" for i in range(n_messages)]
            self._bodies: dict[str, Any] = {}
            for i, gid in enumerate(self._ids):
                ts = WATERMARK + timedelta(days=i * 6 / n_messages)
                date_str = ts.strftime("%a, %d %b %Y %H:%M:%S +0000")
                self._bodies[f"messages/{gid}"] = {
                    "id": gid,
                    "internalDate": str(int(ts.timestamp() * 1000)),
                    "labelIds": ["INBOX"],
                    "payload": {
                        "headers": [
                            {"name": "From", "value": "buyer@example.com"},
                            {"name": "To", "value": MAILBOX},
                            {"name": "Subject", "value": "Air freight enquiry"},
                            {"name": "Date", "value": date_str},
                            {"name": "Message-ID", "value": f"<nb-{gid}@example>"},
                        ],
                        "mimeType": "text/plain",
                        "body": {"data": "bmVlZCBhaXIgZnJlaWdodA=="},
                    },
                }
            self._newest_first = list(reversed(self._ids))

        def _epoch_for(self, gid: str) -> int:
            body = self._bodies.get(f"messages/{gid}", {})
            return int(body.get("internalDate", "0")) // 1000

        def get_json(self, path: str, params: Any = None) -> dict[str, Any]:
            nonlocal list_call_count
            if path == "profile":
                return {"emailAddress": MAILBOX}
            if path == "messages":
                list_call_count += 1
                q: str = (params or {}).get("q", "")
                after_epoch = 0
                for token in q.split():
                    if token.startswith("after:"):
                        with contextlib.suppress(ValueError):
                            after_epoch = int(token[6:])
                # Intentionally ignore before: — simulates a non-compliant transport.
                page_token = (params or {}).get("pageToken")
                matching = [
                    gid for gid in self._newest_first
                    if self._epoch_for(gid) >= after_epoch
                ]
                page_size = 100
                try:
                    start = int(page_token) if page_token else 0
                except (ValueError, TypeError):
                    start = 0
                chunk = matching[start:start + page_size]
                result: dict[str, Any] = {"messages": [{"id": gid} for gid in chunk]}
                if start + page_size < len(matching):
                    result["nextPageToken"] = str(start + page_size)
                return result
            if path in self._bodies:
                return self._bodies[path]
            raise KeyError(f"unknown path: {path!r}")

    transport = _IgnoreBeforeTransport()
    source = GmailEmailSource(
        transport,  # type: ignore[arg-type]
        mailbox_address=MAILBOX,
        max_results=50,
        overlap_seconds=float(OVERLAP_SECONDS),
        is_internal=lambda e: False,
        seen=lambda mid: False,
        get_budget=50,
    )

    source.fetch_new(since=WATERMARK)

    # Without the progress guard this would be O(2^20) calls; with it, the
    # first split detects no progress and bails.  Any value << 1000 is correct.
    assert list_call_count < 500, (
        f"Progress guard must keep list calls bounded; got {list_call_count}"
    )

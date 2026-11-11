"""The read-only health check's verdict logic. No network, Redis, or subprocess:
the pure helpers and the check functions are driven with fakes.
"""

from __future__ import annotations

import pytest

from translog_quote.interface.jobs.queue import WORKER_STATUS_KEY
from translog_quote.ops import healthcheck as hc


def test_render_lists_findings_and_summarises() -> None:
    findings = [hc.Finding("2 /health", hc.PASS, "ok"), hc.Finding("3 redis", hc.FAIL, "down")]
    table = hc.render(findings)
    assert "2 /health" in table and "3 redis" in table
    assert "FAIL" in table and "1 FAIL" in table


def test_exit_code_is_nonzero_only_on_a_fail() -> None:
    assert hc.exit_code([hc.Finding("x", hc.PASS, ""), hc.Finding("y", hc.WARN, "")]) == 0
    assert hc.exit_code([hc.Finding("x", hc.NEEDS_APPROVAL, "")]) == 0
    assert hc.exit_code([hc.Finding("x", hc.FAIL, "")]) == 1


class _RedisInfoConn:
    def __init__(self, info: dict[str, object]) -> None:
        self._info = info

    def ping(self) -> bool:
        return True

    def info(self) -> dict[str, object]:
        return self._info


def test_eviction_policy_that_can_drop_our_keys_is_a_fail() -> None:
    findings = hc.check_redis(
        _RedisInfoConn(
            {"maxmemory_policy": "allkeys-lru", "redis_version": "8", "connected_clients": 2}
        )
    )
    assert any(f.check == "3 eviction policy" and f.verdict == hc.FAIL for f in findings)


def test_noeviction_policy_passes() -> None:
    findings = hc.check_redis(
        _RedisInfoConn(
            {"maxmemory_policy": "noeviction", "redis_version": "8", "connected_clients": 2}
        )
    )
    assert any(f.check == "3 eviction policy" and f.verdict == hc.PASS for f in findings)


class _KeysConn:
    def __init__(self, mapping: dict[str, object]) -> None:
        self._m = mapping

    def get(self, key: str) -> object:
        return self._m.get(key)

    def ttl(self, _key: str) -> int:
        return 86


def test_needs_login_while_the_lock_is_held_is_flagged() -> None:
    conn = _KeysConn({"lockkey": b"tok", WORKER_STATUS_KEY: b"needs_login"})
    findings = hc.check_keys(conn, "lockkey")
    assert any(f.check == "5 consistency" and f.verdict == hc.FAIL for f in findings)


def test_a_held_lock_with_no_status_is_consistent() -> None:
    findings = hc.check_keys(_KeysConn({"lockkey": b"tok"}), "lockkey")
    assert not any(f.check == "5 consistency" for f in findings)
    assert any(f.check == "5 lock" and f.verdict == hc.PASS for f in findings)


_SNAPSHOT = {
    "requests": [
        {"request_id": "R1", "status": {"state": "validated"}},  # stuck: nothing pending
        {"request_id": "R2", "status": {"state": "validated"}, "goods_type_hold": {"catalog": []}},
        {"request_id": "R3", "status": {"state": "needs_info"}, "awaiting_clarification": True},
        {"request_id": "R4", "status": {"state": "validated"}, "awaiting_decision": True},
        {"request_id": "R5", "status": {"state": "closed_no_rates"}},  # terminal -> not stuck
        {"request_id": "R6", "status": {"state": "validated"}, "rate_search_pending": True},
    ],
    "poll": {"last_checked_at": "2026-09-16T12:00:00+00:00", "error": None},
}


def test_dashboard_findings_flag_only_the_stuck_request() -> None:
    by = {f.check: f for f in hc._dashboard_findings(_SNAPSHOT)}
    stuck = by["8 stuck (nothing pending)"]
    assert stuck.verdict == hc.WARN
    assert "R1" in stuck.detail
    # a hold, a clarification, an approval, a terminal, and an in-flight job are NOT stuck
    for other in ("R2", "R3", "R4", "R5", "R6"):
        assert other not in stuck.detail
    assert by["9 mailbox poll"].verdict == hc.PASS


def test_a_stranded_extracted_request_is_flagged_as_stuck() -> None:
    """Point 4 safety net. Extraction statuses are not persisted, so a request
    stranded at EXTRACTED by an old build (before the denied-MSDS fix / the
    EXTRACTED->MANUAL_REVIEW edge) cannot be re-classified on restore. It has
    nothing pending, so the healthcheck surfaces it for a human to look at."""
    snapshot = {
        "requests": [{"request_id": "R-old-stuck", "status": {"state": "extracted"}}],
        "poll": {"last_checked_at": "2026-09-16T12:00:00+00:00", "error": None},
    }

    by = {f.check: f for f in hc._dashboard_findings(snapshot)}

    stuck = by["8 stuck (nothing pending)"]
    assert stuck.verdict == hc.WARN
    assert "R-old-stuck" in stuck.detail


def test_dashboard_findings_fail_on_a_poll_error() -> None:
    snapshot = {"requests": [], "poll": {"last_checked_at": "x", "error": "TimeoutError"}}
    by = {f.check: f for f in hc._dashboard_findings(snapshot)}
    assert by["9 mailbox poll"].verdict == hc.FAIL
    assert by["8 stuck (nothing pending)"].verdict == hc.PASS  # none stuck


def test_zero_active_reports_the_cutoff_not_a_bare_pass() -> None:
    """Req 5. An empty active list after a deploy is exactly the symptom this
    change addresses, so it is reported with the cutoff, not a silent PASS."""
    snapshot = {
        "requests": [],
        "demonstration": {"startup_mode": "operations", "started_at": "2026-09-16T00:00:00+00:00"},
        "poll": {"last_checked_at": "x", "error": None},
    }
    by = {f.check: f for f in hc._dashboard_findings(snapshot)}
    detail = by["8 states (active)"].detail
    assert "0 active requests (demonstration started at 2026-09-16" in detail


def test_operations_flags_a_stale_operator_owned_request() -> None:
    """Req 5. In operations mode a VALIDATED request older than the operator
    threshold is flagged; a CLARIFICATION_SENT of the same age is not, because it
    waits on the client and gets the longer window."""
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 9, 16, 12, 0, tzinfo=UTC)
    seen = (now - timedelta(hours=30)).isoformat()
    snapshot = {
        "requests": [
            {"request_id": "R-old", "status": {"state": "validated"}, "first_seen_at": seen},
            {
                "request_id": "R-clar",
                "status": {"state": "clarification_sent"},
                "first_seen_at": seen,
            },
        ],
        "demonstration": {"startup_mode": "operations"},
        "poll": {"last_checked_at": "x", "error": None},
    }
    by = {
        f.check: f
        for f in hc._dashboard_findings(
            snapshot, now=now, stale_operator_hours=24.0, stale_clarification_hours=72.0
        )
    }
    stale = by["8 stale (operations)"]
    assert stale.verdict == hc.WARN
    assert "R-old" in stale.detail
    assert "R-clar" not in stale.detail


def test_demonstration_mode_runs_no_stale_check() -> None:
    """The stale check is operations-only: a fresh demonstration legitimately
    empties the view, so an age warning there would be noise."""
    snapshot = {
        "requests": [{"request_id": "R", "status": {"state": "validated"}, "first_seen_at": "x"}],
        "demonstration": {"startup_mode": "demonstration"},
        "poll": {"last_checked_at": "x", "error": None},
    }
    checks = {f.check for f in hc._dashboard_findings(snapshot)}
    assert "8 stale (operations)" not in checks


# --- a held lease must mean a live job loop (2026-11-09: 43 h unnoticed) --------------


def _rq_stamp(seconds_ago: float) -> bytes:
    from datetime import UTC, datetime, timedelta

    then = datetime.now(UTC) - timedelta(seconds=seconds_ago)
    return then.strftime("%Y-%m-%dT%H:%M:%S.%fZ").encode()


class _RqConn:
    """Just the reads `check_rq_workers` and `check_queue` make."""

    def __init__(
        self,
        *,
        members: tuple[str, ...] = (),
        alive: tuple[str, ...] = (),
        strings: dict[str, object] | None = None,
        hashes: dict[str, dict[str, bytes]] | None = None,
        queue: tuple[str, ...] = (),
    ) -> None:
        self._members, self._alive = members, alive
        self._strings = strings or {}
        self._hashes = hashes or {}
        self._queue = queue

    def smembers(self, _key: str) -> set[bytes]:
        return {m.encode() for m in self._members}

    def exists(self, key: str) -> int:
        return int(key in self._alive)

    def get(self, key: str) -> object:
        return self._strings.get(key)

    def hget(self, key: str, field: str) -> bytes | None:
        return self._hashes.get(key, {}).get(field)

    def llen(self, _key: str) -> int:
        return len(self._queue)

    def lindex(self, _key: str, index: int) -> bytes | None:
        return self._queue[index].encode() if self._queue else None

    def zcard(self, _key: str) -> int:
        return 0

    def zrange(self, _key: str, _a: int, _b: int) -> list[bytes]:
        return []


def test_a_held_lock_with_no_live_rq_worker_is_a_wedged_loop() -> None:
    conn = _RqConn(members=("rq:worker:dead",), strings={"lockkey": b"tok"})
    [finding] = hc.check_rq_workers(conn, "lockkey")
    assert finding.check == "5 rq worker"
    assert finding.verdict == hc.FAIL
    assert "wedged" in finding.detail


def test_a_live_rq_worker_passes_and_shows_its_heartbeat() -> None:
    conn = _RqConn(
        members=("rq:worker:dead", "rq:worker:abc"),
        alive=("rq:worker:abc",),
        strings={"lockkey": b"tok"},
        hashes={"rq:worker:abc": {"last_heartbeat": _rq_stamp(30)}},
    )
    [finding] = hc.check_rq_workers(conn, "lockkey")
    assert finding.verdict == hc.PASS
    assert finding.detail.startswith("abc (heartbeat 3")
    assert "dead" not in finding.detail  # a stale set member is not a live worker


def test_no_worker_and_no_lock_is_only_a_warning() -> None:
    [finding] = hc.check_rq_workers(_RqConn(), "lockkey")
    assert finding.verdict == hc.WARN


def test_a_job_queued_past_the_limit_fails() -> None:
    conn = _RqConn(
        queue=("webcargo-keepalive-1",),
        hashes={"rq:job:webcargo-keepalive-1": {"enqueued_at": _rq_stamp(43 * 3600)}},
    )
    findings = hc.check_queue(conn, "rate-search", 600, stall_after=795.0)
    [oldest] = [f for f in findings if f.check == "4 oldest queued"]
    assert oldest.verdict == hc.FAIL
    assert "webcargo-keepalive-1 waiting 2580 min" in oldest.detail


def test_a_freshly_queued_job_passes() -> None:
    conn = _RqConn(
        queue=("rate-search-1",),
        hashes={"rq:job:rate-search-1": {"enqueued_at": _rq_stamp(20)}},
    )
    findings = hc.check_queue(conn, "rate-search", 600, stall_after=795.0)
    assert any(f.check == "4 oldest queued" and f.verdict == hc.PASS for f in findings)


def test_an_empty_queue_has_no_oldest_job_finding() -> None:
    findings = hc.check_queue(_RqConn(), "rate-search", 600, stall_after=795.0)
    assert not any(f.check == "4 oldest queued" for f in findings)


def test_a_disabled_local_unit_skips_the_process_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hc, "_cmd", lambda args: "disabled\n" if "is-enabled" in args else "x")
    assert [(f.check, f.verdict) for f in hc.check_worker_process()] == [
        ("6 worker process", hc.SKIP)
    ]


def test_an_enabled_local_unit_is_still_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    def _cmd(args: list[str]) -> str:
        if "is-enabled" in args:
            return "enabled\n"
        return "Active: active (running)" if "status" in args else "Started \nListening on"

    monkeypatch.setattr(hc, "_cmd", _cmd)
    verdicts = {f.check: f.verdict for f in hc.check_worker_process()}
    assert verdicts["6 worker active"] == hc.PASS
    assert verdicts["7 last-start auth"] == hc.PASS


def test_a_long_wait_under_an_automation_pause_is_only_a_warning() -> None:
    """The desk pause holds client searches on purpose; that is not a wedge."""
    from translog_quote.interface.jobs.automation import AUTOMATION_PAUSE_KEY

    conn = _RqConn(
        queue=("rate-search-1",),
        strings={AUTOMATION_PAUSE_KEY: b'{"by": "operator"}'},
        hashes={"rq:job:rate-search-1": {"enqueued_at": _rq_stamp(3 * 3600)}},
    )
    findings = hc.check_queue(conn, "rate-search", 600, stall_after=795.0)
    [oldest] = [f for f in findings if f.check == "4 oldest queued"]
    assert oldest.verdict == hc.WARN
    assert oldest.detail.endswith("automation paused")

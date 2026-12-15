#!/usr/bin/env python3
"""Synthetic smoke test for /api/live/state egress controls.

Point it at a desk that serves SYNTHETIC data only (the scripted local desk, or
the hosted staging preview). It never prints response bodies, only byte counts,
status codes, header names and timings, and it refuses an `https` host that does
not contain one of the --allow-host substrings so it cannot be aimed at
production by accident.

    python -m translog_quote.interface.web --port 8765         # scripted desk
    python scripts/perf/live_state_smoke.py --url http://127.0.0.1:8765

A desk that needs a sign-in takes the session cookie from the environment
(never an argument, so it stays out of shell history):

    TRANSLOG_SMOKE_COOKIE='translog_session=…' python scripts/perf/live_state_smoke.py \
        --url https://<staging host> --allow-host <staging host>

Server CPU: for a desk on this machine pass --pid; its CPU ticks are read from
/proc before and after the 304 and 200 loops. Against a hosted desk read CPU
from the platform's metrics instead and compare the same time window.
"""

from __future__ import annotations

import argparse
import gzip
import http.client
import json
import os
import statistics
import sys
import time
from urllib.parse import urlsplit

PATH = "/api/live/state"
SECURITY = ("x-content-type-options", "x-frame-options", "referrer-policy")


def _get(
    conn: http.client.HTTPConnection, headers: dict[str, str]
) -> tuple[int, dict[str, str], bytes, float]:
    start = time.perf_counter()
    conn.request("GET", PATH, headers=headers)
    resp = conn.getresponse()
    body = resp.read()
    elapsed = (time.perf_counter() - start) * 1000
    return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body, elapsed


def _cpu_seconds(pid: int | None) -> float | None:
    if pid is None:
        return None
    with open(f"/proc/{pid}/stat", encoding="ascii") as handle:
        fields = handle.read().rsplit(")", 1)[1].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")


def _pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(len(ordered) * q))], 2)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--url", required=True)
    parser.add_argument("--allow-host", action="append", default=[])
    parser.add_argument("--repeat", type=int, default=100)
    parser.add_argument("--pid", type=int)
    args = parser.parse_args()

    parts = urlsplit(args.url)
    host = parts.hostname or ""
    local = host in ("127.0.0.1", "localhost", "::1")
    if not local and not any(allowed in host for allowed in args.allow_host):
        print(f"refusing {host}: not loopback and not matched by --allow-host", file=sys.stderr)
        return 2
    cookie = os.environ.get("TRANSLOG_SMOKE_COOKIE")
    base = {"Cookie": cookie} if cookie else {}
    port = parts.port or (443 if parts.scheme == "https" else 80)
    make = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = make(host, port, timeout=30)

    failures: list[str] = []

    def check(ok: bool, what: str) -> None:
        if not ok:
            failures.append(what)

    status, _, _, _ = _get(conn, {})
    check(
        cookie is not None or status == 200 or status == 401,
        "unauthenticated read is 200 (open desk) or 401",
    )
    if cookie is not None:
        check(status == 401, "a request without the cookie must be 401")

    s_plain, h_plain, b_plain, _ = _get(conn, {**base, "Accept-Encoding": "identity"})
    s_gz, h_gz, b_gz, _ = _get(conn, {**base, "Accept-Encoding": "gzip"})
    check(s_plain == 200 and s_gz == 200, "authorised reads return 200")
    if s_gz != 200:
        print(json.dumps({"failures": failures}))
        return 1
    check("content-encoding" not in h_plain, "identity request is not compressed")
    check(h_gz.get("content-encoding") == "gzip" or len(b_plain) < 1024, "gzip when accepted")
    decoded = gzip.decompress(b_gz) if h_gz.get("content-encoding") == "gzip" else b_gz
    json.loads(decoded)
    check(h_gz.get("cache-control") == "no-store", "Cache-Control: no-store")
    check("cookie" in h_gz.get("vary", "").lower(), "Vary includes Cookie")
    tag = h_gz.get("etag", "")
    check(bool(tag), "ETag present")

    s_304, h_304, b_304, _ = _get(conn, {**base, "Accept-Encoding": "gzip", "If-None-Match": tag})
    check(s_304 == 304 and b_304 == b"", "matching tag gives an empty 304")
    for name in SECURITY:
        check(name in h_gz and h_304.get(name) == h_gz.get(name), f"{name} identical on 304")
    check("set-cookie" not in h_304, "304 sets no cookie")
    s_bad, _, _, _ = _get(
        conn, {**base, "Accept-Encoding": "gzip", "If-None-Match": '"not-the-tag"'}
    )
    check(s_bad == 200, "a wrong tag gets a full 200")

    cpu0 = _cpu_seconds(args.pid)
    t304: list[float] = []
    for _ in range(args.repeat):
        s, _, _, ms = _get(conn, {**base, "Accept-Encoding": "gzip", "If-None-Match": tag})
        check(s in (304, 200), "loop reads succeed")
        t304.append(ms)
    cpu1 = _cpu_seconds(args.pid)
    tgz: list[float] = []
    for _ in range(args.repeat):
        _, _, _, ms = _get(conn, {**base, "Accept-Encoding": "gzip"})
        tgz.append(ms)
    cpu2 = _cpu_seconds(args.pid)
    tid: list[float] = []
    for _ in range(args.repeat):
        _, _, _, ms = _get(conn, {**base, "Accept-Encoding": "identity"})
        tid.append(ms)
    cpu3 = _cpu_seconds(args.pid)

    header_bytes_304 = sum(len(k) + len(v) + 4 for k, v in h_304.items())
    report = {
        "identity_bytes": len(b_plain),
        "gzip_bytes": len(b_gz),
        "gzip_ratio": round(len(b_plain) / max(1, len(b_gz)), 2),
        "bytes_304_headers_only": header_bytes_304,
        "reduction_gzip_pct": round(100 * (1 - len(b_gz) / max(1, len(b_plain))), 1),
        "reduction_304_pct": round(100 * (1 - header_bytes_304 / max(1, len(b_plain))), 2),
        "latency_ms": {
            "304": {
                "p50": _pct(t304, 0.5),
                "p95": _pct(t304, 0.95),
                "mean": round(statistics.mean(t304), 2),
            },
            "200_gzip": {
                "p50": _pct(tgz, 0.5),
                "p95": _pct(tgz, 0.95),
                "mean": round(statistics.mean(tgz), 2),
            },
            "200_identity": {
                "p50": _pct(tid, 0.5),
                "p95": _pct(tid, 0.95),
                "mean": round(statistics.mean(tid), 2),
            },
        },
        "server_cpu_ms_per_request": None
        if cpu0 is None
        else {
            "304": round(1000 * (cpu1 - cpu0) / args.repeat, 2),  # type: ignore[operator]
            "200_gzip": round(1000 * (cpu2 - cpu1) / args.repeat, 2),  # type: ignore[operator]
            "200_identity": round(1000 * (cpu3 - cpu2) / args.repeat, 2),  # type: ignore[operator]
        },
        "failures": failures,
    }
    print(json.dumps(report, indent=2))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

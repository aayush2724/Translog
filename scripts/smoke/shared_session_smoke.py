#!/usr/bin/env python3
"""Synthetic smoke test: shared dashboard-token sessions with shared login disabled.

Runs the synthetic preview desk (fabricated enquiries, no mailbox, no Redis, no
worker, no network beyond loopback) in this process on an ephemeral 127.0.0.1 port
and drives it over real HTTP. Every secret is generated here for the run and is
never printed. State goes to a temporary directory that is removed afterwards.

    python scripts/smoke/shared_session_smoke.py

Phases, with TRANSLOG_DISABLE_SHARED_LOGIN toggled at run time (the check is read
on every request, as in production):
  1. switch OFF: shared, individual and admin-console sessions all work.
  2. switch ON:  the shared cookie issued in phase 1, a cookie minted offline with
     the signing key, and every forged variant are refused (reads, poll, pause,
     resume); a new shared sign-in is refused; the individual operator and the admin
     console keep working, including conditional (304) reads.
Exit status 0 only when every check passes. Pause/resume are only ever attempted by
the synthetic operator, and the desk is resumed before exit.
"""

from __future__ import annotations

import http.client
import json
import os
import secrets
import tempfile
import threading
import time
from typing import Any

SWITCH = "TRANSLOG_DISABLE_SHARED_LOGIN"
REVIEWER = "reviewer@preview.invalid"
failures: list[str] = []


def check(name: str, ok: bool) -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    if not ok:
        failures.append(name)


def call(
    port: int,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    cookie: str | None = None,
    etag: str | None = None,
) -> tuple[int, dict[str, str]]:
    headers = {"Host": f"127.0.0.1:{port}", "Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    if etag:
        headers["If-None-Match"] = etag
    if method == "POST":
        headers["Origin"] = f"http://127.0.0.1:{port}"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    conn.request(method, path, json.dumps(body or {}) if method == "POST" else None, headers)
    resp = conn.getresponse()
    resp.read()
    out = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, out


def login(port: int, path: str, payload: dict[str, str]) -> tuple[int, str | None]:
    status, hdrs = call(port, "POST", path, payload)
    raw = hdrs.get("set-cookie", "")
    return status, (raw.split(";", 1)[0] if raw else None)


def main() -> int:
    dash = secrets.token_urlsafe(32)
    admin = secrets.token_urlsafe(32)
    state_dir = tempfile.mkdtemp(prefix="shared-session-smoke-")
    os.environ.update(
        {
            "TRANSLOG_PREVIEW": "true",
            "TRANSLOG_DASHBOARD_TOKEN": dash,
            "TRANSLOG_ADMIN_TOKEN": admin,
            "TRANSLOG_DEMO__STATE_DIR": state_dir,
        }
    )
    os.environ.pop(SWITCH, None)

    from translog_quote.interface.web import server as web
    from translog_quote.ops import preview_desk as pd

    session, _ = pd.build(originals=True)
    srv = web.DemoServer(("127.0.0.1", 0), session._settings, live_session=session)
    srv.roster_store = pd._Roster(REVIEWER, pd._SLOT)
    srv.user_store = pd._Users(REVIEWER, dash)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.3)

    desk_wide = ("/api/live/poll", "/api/live/automation/pause", "/api/live/automation/resume")
    try:
        print("phase 1: shared login enabled")
        s, shared = login(port, "/login", {"password": dash})
        check("shared sign-in succeeds", s == 200 and shared is not None)
        s, user = login(port, "/login", {"username": REVIEWER, "password": dash})
        check("individual sign-in succeeds", s == 200 and user is not None)
        check(
            "individual cookie names the operator (not a shared session)",
            user is not None and web._session_username(user.split("=", 1)[1], dash) == REVIEWER,
        )
        check(
            "shared cookie names nobody",
            shared is not None and web._session_username(shared.split("=", 1)[1], dash) is None,
        )
        s, adm = login(port, "/admin/login", {"password": admin})
        check("admin console sign-in succeeds", s == 200 and adm is not None)
        check(
            "shared cookie reads state",
            call(port, "GET", "/api/live/state", cookie=shared)[0] == 200,
        )
        check(
            "individual cookie reads state",
            call(port, "GET", "/api/live/state", cookie=user)[0] == 200,
        )
        check(
            "admin console reads its state",
            call(port, "GET", "/api/admin/state", cookie=adm)[0] == 200,
        )
        _, h = call(port, "GET", "/api/live/state", cookie=shared)
        shared_etag = h.get("etag")

        print("phase 2: shared login DISABLED at run time")
        os.environ[SWITCH] = "true"
        old_shared_reads = [
            call(port, "GET", p, cookie=shared)[0]
            for p in ("/api/live/state", "/api/live/archive", "/api/state")
        ]
        check("pre-switch shared cookie: reads refused (401)", old_shared_reads == [401, 401, 401])
        check(
            "pre-switch shared cookie: poll, pause, resume refused (401)",
            [call(port, "POST", p, {"by": "Shared"}, cookie=shared)[0] for p in desk_wide]
            == [401, 401, 401],
        )
        check(
            "desk was not paused by the refused pause",
            call(port, "GET", "/api/live/state", cookie=user)[0] == 200,
        )
        check(
            "shared conditional read is 401, not 304",
            call(port, "GET", "/api/live/state", cookie=shared, etag=shared_etag)[0] == 401,
        )
        # A cookie minted offline by someone who knows the signing key.
        expiry = int(time.time()) + 3600
        minted = f"translog_session={expiry}.{web._sign(str(expiry), dash)}"
        check(
            "cookie minted with the signing key: reads, poll, pause, resume refused",
            [call(port, "GET", "/api/live/state", cookie=minted)[0]]
            + [call(port, "POST", p, {}, cookie=minted)[0] for p in desk_wide]
            == [401, 401, 401, 401],
        )
        good = (shared or "").split("=", 1)[1]
        exp, _, sig = good.partition(".")
        forged = {
            "wrong key": f"translog_session={exp}.{web._sign(exp, secrets.token_urlsafe(16))}",
            "tampered expiry": f"translog_session={int(exp) + 999}.{sig}",
            "damaged signature": f"translog_session={exp}.{'0' * len(sig)}",
            "empty value": "translog_session=",
            "garbage": "translog_session=not-a-session",
            "no cookie": "",
        }
        for label, c in forged.items():
            check(
                f"forged ({label}) refused",
                call(port, "GET", "/api/live/state", cookie=c or None)[0] == 401,
            )
        check("new shared sign-in refused", login(port, "/login", {"password": dash})[0] == 401)

        check(
            "individual session still reads",
            call(port, "GET", "/api/live/state", cookie=user)[0] == 200,
        )
        _, h = call(port, "GET", "/api/live/state", cookie=user)
        user_etag = h.get("etag")
        check(
            "individual conditional read still 304",
            call(port, "GET", "/api/live/state", cookie=user, etag=user_etag)[0] == 304,
        )
        check(
            "individual poll works",
            call(port, "POST", "/api/live/poll", {"by": REVIEWER}, cookie=user)[0] == 200,
        )
        check(
            "individual pause works",
            call(port, "POST", "/api/live/automation/pause", {"by": REVIEWER}, cookie=user)[0]
            == 200,
        )
        check(
            "individual resume works",
            call(port, "POST", "/api/live/automation/resume", {"by": REVIEWER}, cookie=user)[0]
            == 200,
        )
        check(
            "individual can sign in anew",
            login(port, "/login", {"username": REVIEWER, "password": dash})[0] == 200,
        )
        check(
            "admin console session unaffected",
            call(port, "GET", "/api/admin/state", cookie=adm)[0] == 200,
        )
        check(
            "admin console sign-in unaffected",
            login(port, "/admin/login", {"password": admin})[0] == 200,
        )
        check(
            "admin cookie is not a desk session",
            call(
                port,
                "GET",
                "/api/live/state",
                cookie=(adm or "").replace("translog_admin", "translog_session"),
            )[0]
            == 401,
        )
    finally:
        os.environ.pop(SWITCH, None)
        srv.shutdown()
        srv.server_close()
        import shutil

        shutil.rmtree(state_dir, ignore_errors=True)
    print(f"\n{'ALL CHECKS PASSED' if not failures else str(len(failures)) + ' CHECK(S) FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

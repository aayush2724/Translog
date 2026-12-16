#!/usr/bin/env python3
"""Owner-side, read-only: where does the production dashboard password come from?

Prints, for the desk password and the admin secret, ONLY whether each is
configured and its source:

  env    the Railway variable is in force. For the desk password this means the
         variable's value is the key that signs every session cookie.
  admin  a value rotated in the admin console is in force (the stored scrypt hash
         is the signing key; the Railway variable is ignored).

It also lists the admin-audit events that name a rotation (event name and kind
only), which shows whether a console rotation ever happened.

Safety: the admin secret is read with getpass (no echo, never an argument, never in
shell history). The script sends it once, to /admin/login, and uses the returned
cookie in memory for one GET /api/admin/state, then discards it. It prints no
secret, cookie, hash, email or request data, and refuses plain http to a
non-loopback host. Signing in to the admin console is a normal, logged-in action;
nothing is written, rotated or restarted.

    python scripts/ops/dashboard_secret_source.py https://<desk host>
"""

from __future__ import annotations

import getpass
import http.client
import json
import sys
from urllib.parse import urlsplit

_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def _request(
    conn: http.client.HTTPConnection,
    method: str,
    path: str,
    body: dict[str, str] | None = None,
    cookie: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    headers = {"Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    conn.request(method, path, json.dumps(body) if body is not None else None, headers)
    resp = conn.getresponse()
    return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()


def fetch_source(base_url: str, admin_secret: str) -> dict[str, object]:
    """Sign in to the admin console and return the safe summary. Pure of printing."""
    parts = urlsplit(base_url)
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or not host:
        raise SystemExit("Give the desk URL, for example https://desk.example.com")
    if parts.scheme == "http" and host not in _LOOPBACK:
        raise SystemExit("Refusing plain http to a non-loopback host.")
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = cls(host, parts.port, timeout=20)
    try:
        status, headers, _ = _request(conn, "POST", "/admin/login", {"password": admin_secret})
        if status != 200:
            raise SystemExit(f"Admin sign-in was refused (HTTP {status}). Nothing was read.")
        cookie = (headers.get("set-cookie") or "").split(";", 1)[0]
        if not cookie:
            raise SystemExit("Sign-in returned no session. Nothing was read.")
        status, _, raw = _request(conn, "GET", "/api/admin/state", cookie=cookie)
        if status != 200:
            raise SystemExit(f"The admin state read failed (HTTP {status}).")
        data = json.loads(raw or b"{}")
    finally:
        conn.close()
    secrets_view = data.get("secrets", {}) if isinstance(data, dict) else {}
    events = data.get("audit", []) if isinstance(data, dict) else []
    rotations = [
        {"event": e.get("event"), "kind": (e.get("detail") or {}).get("kind")}
        for e in events
        if isinstance(e, dict) and "secret_rotated" in str(e.get("event"))
    ]
    out: dict[str, object] = {}
    for kind in ("dashboard", "admin"):
        entry = secrets_view.get(kind, {}) if isinstance(secrets_view, dict) else {}
        out[kind] = {"configured": entry.get("configured"), "source": entry.get("source")}
    out["rotation_events_in_recent_audit"] = rotations
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__)
        return 2
    secret = getpass.getpass("Admin secret (input hidden): ")
    summary = fetch_source(argv[0], secret)
    del secret
    print(json.dumps(summary, indent=2))
    dash = summary["dashboard"]
    src = dash.get("source") if isinstance(dash, dict) else None
    advice = {
        "env": "Desk password source is the Railway variable: it signs session cookies. "
        "Rotate it (plan path B).",
        "admin": "Desk password was rotated in the console: the stored hash signs cookies "
        "and the Railway variable is ignored.",
    }
    print("\n" + advice.get(str(src), "No desk password configured or source unknown; stop."))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

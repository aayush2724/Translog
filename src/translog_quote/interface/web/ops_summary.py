"""A narrow, read-only, content-free health summary for the operational healthcheck.

It exists so the healthcheck does not need a dashboard sign-in. Its own bearer
token (``TRANSLOG_HEALTHCHECK_TOKEN``) opens exactly one route, ``GET
/api/ops/summary``, which returns state counts, boolean flags, ages and the poll
status. It never carries an address, subject, body, name or real request id, and
the token mints no session and is accepted nowhere else.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from typing import Any

HEALTHCHECK_TOKEN_VAR = "TRANSLOG_HEALTHCHECK_TOKEN"  # noqa: S105 - env var name, not a secret
OPS_SUMMARY_PATH = "/api/ops/summary"
MIN_HEALTHCHECK_TOKEN_CHARS = 32
_FLAGS = ("goods_type_hold", "awaiting_clarification", "rate_search_pending", "awaiting_decision")


def configured_token(environ: dict[str, str] | None = None) -> str | None:
    """The token if set, long enough and distinct from the desk and admin secrets;
    otherwise None, which switches the route off (404)."""
    env = os.environ if environ is None else environ
    token = (env.get(HEALTHCHECK_TOKEN_VAR) or "").strip()
    if len(token) < MIN_HEALTHCHECK_TOKEN_CHARS:
        return None
    for other in ("TRANSLOG_DASHBOARD_TOKEN", "TRANSLOG_ADMIN_TOKEN"):
        if hmac.compare_digest(token.encode(), (env.get(other) or "").strip().encode()):
            return None
    return token


def bearer_matches(header: str | None, token: str) -> bool:
    """Constant-time check of ``Authorization: Bearer <token>``."""
    if not header or not header.startswith("Bearer "):
        return False
    return hmac.compare_digest(header[7:].strip().encode("utf-8"), token.encode("utf-8"))


def _short(value: object) -> str:
    return "r" + hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:10]


def project(snapshot: dict[str, Any]) -> dict[str, Any]:
    """The dashboard snapshot reduced to what check 8-9 needs. Anything not named
    here is dropped, so a new field in the snapshot can never leak through."""
    requests = []
    for r in snapshot.get("requests", []) or []:
        status = r.get("status") or {}
        item: dict[str, Any] = {
            "request_id": _short(r.get("request_id")),
            "status": {"state": str(status.get("state", "?"))},
            "first_seen_at": r.get("first_seen_at"),
        }
        for flag in _FLAGS:
            item[flag] = bool(r.get(flag))
        requests.append(item)
    demo = snapshot.get("demonstration") or {}
    poll = snapshot.get("poll") or {}
    error = poll.get("error")
    return {
        "requests": requests,
        "demonstration": {
            key: demo.get(key) for key in ("startup_mode", "started_at", "last_poll_watermark")
        },
        "poll": {
            "last_checked_at": poll.get("last_checked_at"),
            # the class-like prefix only: free text after it could name a mailbox
            "error": str(error).split(":", 1)[0][:60] if error else None,
        },
    }

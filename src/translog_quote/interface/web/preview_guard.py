"""Fail-closed guard for the hosted staging preview.

A preview serves the scripted scenario on synthetic data only. When
``TRANSLOG_PREVIEW=true`` the server refuses to start if anything could reach
production or a real service: live mode, any ``TRANSLOG_*`` setting other than
the small allowlist, a Redis/Google/OpenRouter/WebCargo variable, a Railway
environment not named ``staging``, or a public bind without a long token.
Only variable names are reported, never values.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

PREVIEW_VAR = "TRANSLOG_PREVIEW"
ALLOWED = frozenset(
    {PREVIEW_VAR, "TRANSLOG_DASHBOARD_TOKEN", "TRANSLOG_LOG_LEVEL", "TRANSLOG_ALLOWED_HOSTS"}
)
FORBIDDEN_PREFIXES = ("REDIS", "GOOGLE", "GMAIL", "OPENROUTER", "WEBCARGO", "UPSTASH")
MIN_TOKEN_CHARS = 16
STAGING = "staging"


def preview_enabled(env: Mapping[str, str]) -> bool:
    return env.get(PREVIEW_VAR, "").strip().lower() in {"1", "true", "yes", "on"}


def violations(env: Mapping[str, str], *, live: bool, public_bind: bool) -> list[str]:
    found: list[str] = []
    if live:
        found.append("live mode (--live) is not allowed in a preview")
    names = sorted(env)
    found += [
        f"{n} is not allowed in a preview"
        for n in names
        if n.startswith("TRANSLOG_") and n not in ALLOWED
    ]
    found += [f"{n} is not allowed in a preview" for n in names if n.startswith(FORBIDDEN_PREFIXES)]
    if env.get("RAILWAY_ENVIRONMENT_ID") and env.get("RAILWAY_ENVIRONMENT_NAME") != STAGING:
        found.append(f"the Railway environment must be named {STAGING!r}")
    if public_bind and len(env.get("TRANSLOG_DASHBOARD_TOKEN", "")) < MIN_TOKEN_CHARS:
        found.append(f"TRANSLOG_DASHBOARD_TOKEN of {MIN_TOKEN_CHARS}+ characters is required")
    return found


def enforce(env: Mapping[str, str], *, live: bool, public_bind: bool) -> str | None:
    """The refusal message, or None when this is not a preview or it is safe."""
    if not preview_enabled(env):
        return None
    found = violations(env, live=live, public_bind=public_bind)
    return "Refusing to start the preview: " + "; ".join(found) if found else None

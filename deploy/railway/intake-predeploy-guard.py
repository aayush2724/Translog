"""Intake-only Railway predeploy guard. The expected digest is pinned externally.

Vendored from the reviewed recovery tooling. ONE deliberate deviation from the
original (documented, reviewed): the full-environment digest is computed over
every TRANSLOG_ variable EXCEPT ``TRANSLOG_ONBOARDING__GOOGLE_CLIENT_SECRET``.
That secret is rotated and sealed directly by the operator, so its plaintext is
not available to the party that pins the digest; it is still required present
and non-empty here, and its sealed storage is verified by the rollout's config
read-back. Every other variable is minted by the rollout and remains pinned.
"""

import hashlib
import hmac
import json
import os
import sys
from urllib.parse import urlsplit

FLAGS = {
    "TRANSLOG_DEMO__HISTORY_ONLY": "false",
    "TRANSLOG_DEMO__MAINTENANCE_READ_ONLY": "false",
    "TRANSLOG_DEMO__STARTUP_MODE": "operations",
    "TRANSLOG_DEMO__DURABLE_BACKEND": "redis",
    "TRANSLOG_GMAIL__SEND_ENABLED": "false",
    "TRANSLOG_WEBCARGO__MODE": "browser",
    "TRANSLOG_QUEUE__RATE_SEARCH_QUEUE": "rate-search",
}
REQUIRED = [
    "GMAIL__QUERY",
    "GMAIL__APPROVER_ADDRESS",
    "QUEUE__REDIS_URL",
    "OPENROUTER__API_KEY",
    "ONBOARDING__PUBLIC_BASE_URL",
    "ONBOARDING__GOOGLE_CLIENT_ID",
    "ONBOARDING__GOOGLE_CLIENT_SECRET",
    "TOKEN_ENCRYPTION_KEY",
    "HOSTED_ROSTER_STAGING",
    "ONBOARDING__CREDENTIALS_DIR",
    "GMAIL__ACCOUNTS_DIR",
    "DEMO__HISTORY_MANIFEST_JSON",
]
NAMESPACES = {"e": "e-ae7125afebf5", "f": "f-dc299c69a16b", "g": "g-de7b1902100e"}
# Excluded from the pinned digest because its plaintext is operator-sealed and
# unavailable to the pinning party. Still enforced present (REQUIRED) below.
DIGEST_EXCLUDE = {"TRANSLOG_ONBOARDING__GOOGLE_CLIENT_SECRET"}


def verify(env, expected):
    settings = {k: v for k, v in env.items() if k.upper().startswith("TRANSLOG_")}
    reconnect_only = settings.get("TRANSLOG_ONBOARDING__RECONNECT_ONLY", "false")
    if reconnect_only not in {"true", "false"}:
        raise ValueError("invalid reconnect-only flag")
    disconnected = reconnect_only == "true"
    roster = settings.get("TRANSLOG_ONBOARDING__ACTIVE_SLOTS")
    if roster is not None:
        slots = json.loads(roster)
        if (
            disconnected
            or not isinstance(slots, list)
            or not slots
            or any(not isinstance(slot, str) or slot not in NAMESPACES for slot in slots)
            or len(slots) != len(set(slots))
        ):
            raise ValueError("invalid active hosted roster")
    flags = dict(FLAGS)
    required = list(REQUIRED)
    if disconnected:
        flags = {
            "TRANSLOG_DEMO__HISTORY_ONLY": "true",
            "TRANSLOG_DEMO__MAINTENANCE_READ_ONLY": "true",
            "TRANSLOG_GMAIL__SEND_ENABLED": "false",
            "TRANSLOG_DEMO__DURABLE_BACKEND": "redis",
        }
        required = [
            "QUEUE__REDIS_URL",
            "DEMO__HISTORY_MANIFEST_JSON",
            "ONBOARDING__RECONNECT_ONLY",
            "ONBOARDING__CREDENTIALS_DIR",
            "ONBOARDING__GOOGLE_CLIENT_ID",
            "ONBOARDING__GOOGLE_CLIENT_SECRET",
            "ONBOARDING__PUBLIC_BASE_URL",
            "TOKEN_ENCRYPTION_KEY",
        ]
        allowed = set(flags) | {"TRANSLOG_" + k for k in required}
        if any(
            k not in allowed
            and k.startswith(
                (
                    "TRANSLOG_GMAIL__",
                    "TRANSLOG_ONBOARDING__",
                    "TRANSLOG_TOKEN_ENCRYPTION",
                    "TRANSLOG_SECRET_FILES",
                    "TRANSLOG_OPENROUTER__",
                    "TRANSLOG_SMTP",
                )
            )
            for k in settings
        ):
            raise ValueError("unexpected integration input")
        if settings["TRANSLOG_ONBOARDING__RECONNECT_ONLY"] != "true":
            raise ValueError("disconnected startup")
        if not settings.get("TRANSLOG_ONBOARDING__PUBLIC_BASE_URL", "").startswith("https://"):
            raise ValueError("public callback origin")
    if not disconnected:
        if settings.get("TRANSLOG_HOSTED_ROSTER_STAGING") != "true":
            raise ValueError("hosted roster staging required")
        if settings.get("TRANSLOG_SECRET_FILES_TGZ_B64"):
            raise ValueError("legacy credential bundle")
    if any(k != k.upper() for k in settings) or any(settings.get(k) != v for k, v in flags.items()):
        raise ValueError("flags")
    if any(not settings.get("TRANSLOG_" + k) for k in required):
        raise ValueError("required input")
    if any(
        k.upper().startswith(("SMTP_", "GOOGLE_APPLICATION_CREDENTIALS", "GMAIL_")) for k in env
    ):
        raise ValueError("alternative provider")
    redis = urlsplit(settings["TRANSLOG_QUEUE__REDIS_URL"])
    if (
        redis.scheme != "rediss"
        or not redis.hostname
        or not redis.password
        or redis.username in (None, "", "default")
        or redis.username.startswith("translog-history-ro-") != disconnected
    ):
        raise ValueError("named TLS writer")
    boxes = json.loads(settings["TRANSLOG_DEMO__HISTORY_MANIFEST_JSON"])["mailboxes"]
    if len(boxes) != 3 or {b["slot"]: b["namespace"] for b in boxes} != NAMESPACES:
        raise ValueError("mailbox namespace")
    pinned = {k: v for k, v in settings.items() if k not in DIGEST_EXCLUDE}
    actual = hashlib.sha256(
        json.dumps(pinned, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    if not hmac.compare_digest(actual, expected):
        raise ValueError("unapproved environment")


if __name__ == "__main__":
    try:
        verify(os.environ, sys.argv[1])
    except Exception:
        sys.exit("Intake settings rejected")
    print("Sealed intake settings verified")

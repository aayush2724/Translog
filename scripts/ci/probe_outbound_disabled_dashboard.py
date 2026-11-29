"""Black-box health/dashboard/send-policy probe for the Railway web image."""

from __future__ import annotations

import argparse
import json
import time
from urllib.error import HTTPError
from urllib.request import Request, build_opener

TOKEN = "synthetic-dashboard-token-not-a-secret"
ADMIN_TOKEN = "synthetic-admin-token-not-a-secret"
MAINTENANCE_NOTICE = b"Automated processing and email delivery are paused."


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--request-id", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--expect-send-disabled", action="store_true")
    mode.add_argument("--expect-send-enabled", action="store_true")
    mode.add_argument("--expect-maintenance", action="store_true")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    client = build_opener()
    auth_cookie = ""

    def get(path: str) -> tuple[int, bytes, str]:
        headers = {"Cookie": auth_cookie} if auth_cookie else {}
        try:
            response = client.open(Request(base + path, headers=headers), timeout=8)
            return response.status, response.read(), response.headers.get("Content-Type", "")
        except HTTPError as exc:
            return exc.code, exc.read(), exc.headers.get("Content-Type", "")

    def post(path: str, value: dict[str, object]) -> tuple[int, bytes]:
        nonlocal auth_cookie
        headers = {
            "Content-Type": "application/json",
            "Origin": base,
        }
        if auth_cookie:
            headers["Cookie"] = auth_cookie
        request = Request(
            base + path,
            data=json.dumps(value).encode(),
            headers=headers,
            method="POST",
        )
        try:
            response = client.open(request, timeout=8)
            set_cookie = response.headers.get("Set-Cookie")
            if set_cookie:
                # The production cookie is Secure. The smoke HTTP service is
                # loopback-only, so pass its signed value explicitly.
                auth_cookie = set_cookie.split(";", 1)[0]
            return response.status, response.read()
        except HTTPError as exc:
            return exc.code, exc.read()

    status, body, _ = get("/health")
    assert status == 200 and json.loads(body)["status"] == "ok"
    status, body, _ = get("/health/ready")
    readiness = json.loads(body)
    assert status == 200 and readiness.get("redis") == "ok", readiness

    status, body, content_type = get("/login")
    assert status == 200 and "text/html" in content_type and b"Translog" in body
    status, body = post("/login", {"password": TOKEN})
    assert status == 200 and json.loads(body).get("ok") is True
    status, body, content_type = get("/")
    assert status == 200 and "text/html" in content_type, (status, content_type, body[:200])
    assert (MAINTENANCE_NOTICE in body) is args.expect_maintenance

    status, body, _ = get("/api/live/state")
    assert status == 200
    snapshot = json.loads(body)
    matches = [
        row
        for row in snapshot.get("requests", []) + snapshot.get("history", [])
        if row.get("request_id") == args.request_id
    ]
    assert len(matches) == 1, "persisted synthetic request is missing from the dashboard"
    assert matches[0].get("awaiting_clarification") is True, "draft gate did not survive restart"

    if args.expect_maintenance:
        before = snapshot
        desk_cookie = auth_cookie
        assert get("/api/admin/state")[0] == 401
        assert post("/admin/login", {"password": ADMIN_TOKEN})[0] == 200
        assert get("/api/admin/state")[0] == 200
        assert get("/api/live/state")[0] == 401
        status, body, _ = get("/admin")
        assert status == 200 and MAINTENANCE_NOTICE in body
        assert post("/admin/logout", {})[0] == 200
        assert get("/api/admin/state")[0] == 401
        auth_cookie = desk_cookie
        blocked_posts = [
            ("/signup", {"password": "synthetic"}),
            ("/api/admin/secrets/rotate", {}),
            ("/api/admin/users/add", {}),
            ("/api/admin/users/reset", {}),
            ("/onboard/inspect", {}),
            ("/onboard/start", {}),
            ("/api/action/reset", {}),
            ("/api/live/quotation/preview", {"request_id": args.request_id}),
        ]
        from translog_quote.interface.web.server import (
            _ACTIONS,
            _ADMIN_ACTIONS,
            _LIVE_ACTIONS,
            _MAILBOX_ACTIONS,
        )

        blocked_posts.extend((f"/api/action/{name}", {}) for name in _ACTIONS)
        blocked_posts.extend(
            (
                f"/api/live/{name}",
                {"request_id": args.request_id, "by": "Synthetic CI operator"},
            )
            for name in _LIVE_ACTIONS
        )
        blocked_posts.extend((f"/api/admin/{name}", {}) for name in _ADMIN_ACTIONS)
        blocked_posts.extend((f"/api/admin/mailboxes/{name}", {}) for name in _MAILBOX_ACTIONS)
        for path, value in blocked_posts:
            status, body = post(path, value)
            payload = json.loads(body)
            assert status == 503 and "maintenance mode" in str(payload.get("error", "")), (
                path,
                status,
                payload,
            )

        status, body, _ = get("/onboard/callback?code=synthetic&state=synthetic")
        payload = json.loads(body)
        assert status == 503 and "maintenance mode" in str(payload.get("error", ""))

        # Exercise the actual FastAPI pricing API with a valid synthetic request.
        # It must reject before its enqueue function reaches Redis/RQ.
        from fastapi.testclient import TestClient

        from translog_quote.config import load_settings
        from translog_quote.interface.api.app import create_app

        api = TestClient(create_app(load_settings(), api_token="synthetic-api-token"))
        response = api.post(
            "/api/rate-search",
            headers={"Authorization": "Bearer synthetic-api-token"},
            json={
                "origin": "Bangalore",
                "destination": "Manila",
                "weight_kg": 500,
                "dimensions_in": {"length": 34, "width": 24, "height": 6},
                "pieces": 8,
                "search_date": "2026-09-15",
                "commodity": "General Cargo",
                "goods_type": "0000 - General Cargo",
            },
        )
        assert response.status_code == 503 and "maintenance mode" in response.text

        status, body, _ = get("/api/live/state")
        assert status == 200 and json.loads(body) == before, (
            "dashboard request state changed during maintenance probes"
        )
        assert post("/logout", {})[0] == 200
        assert get("/api/live/state")[0] == 401
        # A short CI poll interval makes an accidental poller start observable.
        time.sleep(1.5)
        print("Maintenance mode served reads and blocked all tested web/API writes.")
        return

    if args.expect_send_disabled:
        status, body = post(
            "/api/live/clarification/approve",
            {"request_id": args.request_id, "by": "Synthetic CI operator"},
        )
        payload = json.loads(body)
        assert status == 409 and "Outbound Gmail is disabled" in payload.get("error", ""), payload
        print(
            "Manual clarification send rejected before approval/claim; "
            "no credentials or inbox used."
        )
    else:
        print("Pending clarification remains approval-gated after sending is explicitly enabled.")
    print("Health, readiness, dashboard access, and durable pending draft verified.")


if __name__ == "__main__":
    main()

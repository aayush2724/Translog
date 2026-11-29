"""Black-box health/dashboard/send-policy probe for the Railway web image."""

from __future__ import annotations

import argparse
import json
from urllib.error import HTTPError
from urllib.request import Request, build_opener

TOKEN = "synthetic-dashboard-token-not-a-secret"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--request-id", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--expect-send-disabled", action="store_true")
    mode.add_argument("--expect-send-enabled", action="store_true")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    client = build_opener()
    auth_cookie = ""

    def get(path: str) -> tuple[int, bytes, str]:
        headers = {"Cookie": auth_cookie} if auth_cookie else {}
        response = client.open(Request(base + path, headers=headers), timeout=8)
        return response.status, response.read(), response.headers.get("Content-Type", "")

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

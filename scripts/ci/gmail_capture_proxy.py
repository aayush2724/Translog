"""Internal-only HTTP(S) proxy that records attempted hosts, never request bodies."""

from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

ATTEMPTS: list[str] = []
LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _record(self, target: str) -> None:
        parsed = urlsplit(target if "://" in target else f"https://{target}")
        with LOCK:
            ATTEMPTS.append(parsed.hostname or "unknown")

    def do_CONNECT(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self._record(self.path)
        self.send_error(502, "CI capture proxy does not forward traffic")

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if self.path == "/__stats":
            with LOCK:
                body = json.dumps({"count": len(ATTEMPTS), "hosts": list(ATTEMPTS)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self._record(self.path)
        self.send_error(502, "CI capture proxy does not forward traffic")

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self._record(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)  # Consume in memory; never retain or log a body.
        self.send_error(502, "CI capture proxy does not forward traffic")

    def log_message(self, _format: str, *_args: object) -> None:
        return


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8877)
    args = parser.parse_args()
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()

"""The web process drains active handlers when its container receives SIGTERM."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from urllib.request import urlopen

import pytest

_CHILD = r'''
import os, time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from translog_quote.adapters.store.json_file import JsonFileStore
from translog_quote.domain.email import OutboundMessage
from translog_quote.interface.web import server
from translog_quote.pipeline.outbound import deliver_once
root = Path(os.environ["SHUTDOWN_TEST_DIR"])
class SyntheticSink:
    def send(self, message):
        (root / "started").write_text("claimed")
        while not (root / "release").exists():
            time.sleep(0.01)
        (root / "finished").write_text("completed")
message = OutboundMessage(request_id="shutdown", to_address="client@example.invalid",
                          subject="s", body_text="b")
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/delivery":
            deliver_once(SyntheticSink(), JsonFileStore(root), "manual", message)
        elif self.path == "/active":
            (root / "started").write_text("started")
            while not (root / "release").exists():
                time.sleep(0.01)
            (root / "finished").write_text("completed")
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")
server.DemoRequestHandler = Handler
server.DemoServer.shutdown_timeout = float(os.environ.get("SHUTDOWN_TEST_TIMEOUT", "25"))
server.run(host="127.0.0.1", port=int(os.environ["SHUTDOWN_TEST_PORT"]))
'''


def _wait_for(predicate: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    pytest.fail("timed out waiting for shutdown fixture")


@pytest.mark.parametrize("mode", ["idle", "active", "delivery", "deadline"])
def test_sigterm_drains_active_handlers(tmp_path: Path, mode: str) -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    env = dict(
        os.environ,
        SHUTDOWN_TEST_DIR=str(tmp_path),
        SHUTDOWN_TEST_PORT=str(port),
        SHUTDOWN_TEST_TIMEOUT="0.5" if mode == "deadline" else "25",
        PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"),
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", _CHILD],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    errors: list[Exception] = []

    def request() -> None:
        try:
            path = "delivery" if mode == "deadline" else mode
            with urlopen(f"http://127.0.0.1:{port}/{path}", timeout=10) as response:
                assert response.read() == b"ok"
        except Exception as exc:
            errors.append(exc)

    try:
        def ready() -> bool:
            try:
                with urlopen(f"http://127.0.0.1:{port}/health", timeout=0.2):
                    return True
            except OSError:
                return False

        _wait_for(ready)
        if mode != "idle":
            worker = threading.Thread(target=request)
            worker.start()
            _wait_for((tmp_path / "started").exists)
        proc.send_signal(signal.SIGTERM)
        if mode not in ("idle", "deadline"):
            time.sleep(0.3)
            assert proc.poll() is None
            (tmp_path / "release").write_text("continue")
            worker.join(timeout=5)
            assert not worker.is_alive()
            assert not errors
            assert (tmp_path / "finished").read_text() == "completed"
        assert proc.wait(timeout=8) == 0
        if mode == "deadline":
            worker.join(timeout=5)
            assert not worker.is_alive()
            assert not (tmp_path / "finished").exists()
        if mode in ("delivery", "deadline"):
            from translog_quote.adapters.email import CollectingEmailSink
            from translog_quote.adapters.store.json_file import JsonFileStore
            from translog_quote.domain.email import OutboundMessage
            from translog_quote.pipeline.outbound import DeliveryHeld, deliver_once

            message = OutboundMessage(
                request_id="shutdown",
                to_address="client@example.invalid",
                subject="s",
                body_text="b",
            )
            with pytest.raises(DeliveryHeld):
                deliver_once(CollectingEmailSink(), JsonFileStore(tmp_path), "manual", message)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

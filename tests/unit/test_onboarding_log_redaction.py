"""The Google redirect carries a one-time code and the state in its query; the
access log must never record them."""

from __future__ import annotations

import http.client
import logging
import threading
from collections.abc import Iterator

import pytest

from translog_quote.config import Settings
from translog_quote.interface.web.server import DemoServer, _redact_onboarding_query


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (
            '"GET /onboard/callback?code=4/0AX&state=abc HTTP/1.1" 302 -',
            '"GET /onboard/callback HTTP/1.1" 302 -',
        ),
        (
            '"GET /onboard?x=1 HTTP/1.1" 200 -',
            '"GET /onboard HTTP/1.1" 200 -',
        ),
        ('"GET /onboard/callback HTTP/1.1" 302 -', '"GET /onboard/callback HTTP/1.1" 302 -'),
        # Other routes keep their query: only the onboarding family is redacted.
        (
            '"GET /api/live/state?account=a HTTP/1.1" 200 -',
            '"GET /api/live/state?account=a HTTP/1.1" 200 -',
        ),
        ("code 404, message Not Found", "code 404, message Not Found"),
        ("", ""),
    ],
)
def test_only_onboarding_lines_lose_their_query(line: str, expected: str) -> None:
    assert _redact_onboarding_query(line) == expected


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[DemoServer]:
    monkeypatch.setenv("TRANSLOG_OPENROUTER__API_KEY", "sk-test-not-real")
    monkeypatch.setenv("TRANSLOG_WEBCARGO__MODE", "mock")
    instance = DemoServer(("127.0.0.1", 0), Settings(_env_file=None))  # type: ignore[call-arg]
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    yield instance
    instance.shutdown()
    instance.server_close()


def test_a_real_request_with_a_code_leaves_no_code_in_the_log(
    server: DemoServer, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    try:
        connection.request("GET", "/onboard/callback?code=SECRET-CODE&state=SECRET-STATE")
        connection.getresponse().read()
    finally:
        connection.close()

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "/onboard/callback" in logged
    assert "SECRET-CODE" not in logged
    assert "SECRET-STATE" not in logged

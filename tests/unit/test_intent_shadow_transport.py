"""The M5-S2 shadow transport: a hard deadline, no retries, no provider text anywhere."""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest
from tests.unit.shadow_support import CANARY

from translog_quote.adapters.extraction.shadow_transport import (
    MAX_RESPONSE_BYTES,
    ShadowChatTransport,
)
from translog_quote.errors import ContractViolation, PermanentFailure, TransientFailure

OK_BODY = {
    "choices": [{"message": {"content": "{}"}}],
    "usage": {"prompt_tokens": 7, "completion_tokens": 3},
}


def _transport(handler: Any, **kw: Any) -> tuple[ShadowChatTransport, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = httpx.Client(transport=httpx.MockTransport(wrapped))
    params: dict[str, Any] = {
        "api_key": "k-synthetic",
        "base_url": "https://provider.invalid/api",
        "connect_timeout_seconds": 3,
        "read_timeout_seconds": 5,
        "deadline_seconds": 20,
    }
    params.update(kw)
    return ShadowChatTransport(client=client, **params), seen


def _ok(_: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=OK_BODY)


def test_a_good_response_is_returned_and_counted_without_text() -> None:
    transport, seen = _transport(_ok)
    assert transport.post_chat_completion({"messages": []}) == OK_BODY
    usage = transport.snapshot()
    assert (usage.calls, usage.failures, usage.prompt_tokens, usage.completion_tokens) == (
        1,
        0,
        7,
        3,
    )
    assert len(seen) == 1


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504, 408])
def test_a_failure_is_never_retried_and_never_reads_the_body(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    transport, seen = _transport(lambda _: httpx.Response(status, text=f"echo {CANARY}"))
    with caplog.at_level(logging.DEBUG), pytest.raises(TransientFailure) as raised:
        transport.post_chat_completion({"messages": [{"content": CANARY}]})
    assert len(seen) == 1, "no retry"
    assert CANARY not in str(raised.value) and CANARY not in repr(raised.value)
    assert CANARY not in caplog.text
    usage = transport.snapshot()
    assert (usage.calls, usage.failures, usage.throttled) == (1, 1, 1 if status == 429 else 0)


def test_rejected_credentials_are_permanent_and_carry_no_text() -> None:
    transport, _ = _transport(lambda _: httpx.Response(401, text=CANARY))
    with pytest.raises(PermanentFailure) as raised:
        transport.post_chat_completion({})
    assert CANARY not in str(raised.value)


def test_a_non_json_or_oversize_or_non_object_body_is_a_contract_violation_without_text() -> None:
    for body in (f"not json {CANARY}".encode(), b"[1, 2]", b"x" * (MAX_RESPONSE_BYTES + 1)):
        transport, _ = _transport(lambda _, b=body: httpx.Response(200, content=b))
        with pytest.raises(ContractViolation) as raised:
            transport.post_chat_completion({})
        assert CANARY not in str(raised.value)


def test_a_transport_error_names_only_its_class() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url} {CANARY}")

    transport, _ = _transport(boom)
    with pytest.raises(TransientFailure) as raised:
        transport.post_chat_completion({})
    assert str(raised.value).endswith("ConnectError")
    assert CANARY not in str(raised.value) and "provider.invalid" not in str(raised.value)


def test_a_timeout_is_counted_and_is_transient() -> None:
    def slow(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out")

    transport, _ = _transport(slow)
    with pytest.raises(TransientFailure):
        transport.post_chat_completion({})
    assert transport.snapshot().timeouts == 1


# ------------------------------------------------------------ the total deadline


class _Chunks(httpx.SyncByteStream):
    def __init__(self, clock: list[float], step: float, count: int) -> None:
        self.clock, self.step, self.count = clock, step, count

    def __iter__(self) -> Any:
        for _ in range(self.count):
            self.clock[0] += self.step
            yield b" "
        yield json.dumps(OK_BODY).encode()


def test_a_response_that_trickles_past_the_deadline_is_cut_off() -> None:
    clock = [0.0]
    transport, _ = _transport(
        lambda _: httpx.Response(200, stream=_Chunks(clock, step=6.0, count=10)),
        monotonic=lambda: clock[0],
        deadline_seconds=20,
    )
    with pytest.raises(TransientFailure):
        transport.post_chat_completion({})
    usage = transport.snapshot()
    assert usage.timeouts == 1 and usage.failures == 1


def test_a_cancelled_transport_refuses_new_calls() -> None:
    transport, seen = _transport(_ok)
    transport.cancel()
    with pytest.raises(TransientFailure):
        transport.post_chat_completion({})
    assert seen == [], "nothing was sent"


# ------------------------------------------------------------ real sockets (loopback only)


class _Handler(BaseHTTPRequestHandler):
    mode = "stall"

    def log_message(self, *args: Any) -> None:  # silence the test server
        pass

    def do_POST(self) -> None:  # noqa: N802
        self._body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.mode == "silent":  # accept, then never answer
            time.sleep(3)
            return
        if self.mode in ("echo500", "echo200"):
            body = getattr(self, "_body", b"").decode("utf-8", "replace")
            payload = (
                {"error": {"message": body}}
                if self.mode == "echo500"
                else {"choices": [{"finish_reason": "stop", "message": {"content": body}}]}
            )
            data = json.dumps(payload).encode()
            self.send_response(500 if self.mode == "echo500" else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.mode == "headers":  # a status line, then one header byte every 0.3 s, forever
            try:
                self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                self.wfile.flush()
                while True:
                    self.wfile.write(b"a")
                    self.wfile.flush()
                    time.sleep(0.3)
            except OSError:
                return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        try:
            while True:  # one byte every 50 ms, forever
                self.wfile.write(b" ")
                self.wfile.flush()
                time.sleep(0.05)
        except OSError:
            return


def _server(mode: str) -> tuple[ThreadingHTTPServer, str]:
    handler = type("H", (_Handler,), {"mode": mode})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _real(url: str, **kw: Any) -> ShadowChatTransport:
    params: dict[str, Any] = {
        "api_key": "k-synthetic",
        "base_url": url,
        "connect_timeout_seconds": 0.5,
        "read_timeout_seconds": 0.4,
        "deadline_seconds": 1.0,
    }
    params.update(kw)
    return ShadowChatTransport(**params)


def test_a_silent_server_is_cut_off_by_the_read_timeout_on_a_real_socket() -> None:
    server, url = _server("silent")
    transport = _real(url)
    started = time.monotonic()
    with pytest.raises(TransientFailure):
        transport.post_chat_completion({})
    assert time.monotonic() - started < 1.5
    transport.close()
    server.shutdown()


def test_a_trickling_server_is_cut_off_by_the_total_deadline_on_a_real_socket() -> None:
    server, url = _server("trickle")
    transport = _real(url)
    started = time.monotonic()
    with pytest.raises(TransientFailure):
        transport.post_chat_completion({})
    elapsed = time.monotonic() - started
    assert 0.9 < elapsed < 1.0 + 0.5, "the deadline, plus at most one 0.25 s slice"
    assert transport.snapshot().timeouts == 1
    transport.close()
    server.shutdown()


def test_cancel_interrupts_a_call_in_flight_within_one_chunk_on_a_real_socket() -> None:
    server, url = _server("trickle")
    transport = _real(url, deadline_seconds=60.0)
    errors: list[BaseException] = []

    def call() -> None:
        try:
            transport.post_chat_completion({})
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    worker = threading.Thread(target=call)
    worker.start()
    time.sleep(0.3)
    transport.cancel()
    worker.join(2.0)
    assert not worker.is_alive(), "cancel reached the call in flight"
    assert len(errors) == 1 and isinstance(errors[0], TransientFailure)
    transport.close()
    server.shutdown()


def test_the_transport_can_start_no_thread_of_its_own() -> None:
    """The deadline is checked on the caller's thread, so nothing can be abandoned."""
    from pathlib import Path

    import translog_quote.adapters.extraction.shadow_transport as module

    text = Path(module.__file__).read_text(encoding="utf-8")
    for forbidden in ("Thread(", "ThreadPool", "Timer(", "asyncio", "time.sleep", "retry"):
        assert forbidden not in text.replace("no retries", "").replace("never retries", ""), (
            forbidden
        )


def test_headers_that_trickle_are_cut_off_by_the_same_total_deadline_on_a_real_socket() -> None:
    server, url = _server("headers")
    transport = _real(url)
    started = time.monotonic()
    with pytest.raises(TransientFailure):
        transport.post_chat_completion({})
    elapsed = time.monotonic() - started
    assert 0.9 < elapsed < 1.0 + 0.5, f"took {elapsed:.2f}s: the deadline must cover the headers"
    transport.close()
    server.shutdown()


def test_cancel_interrupts_trickling_headers_within_a_slice_on_a_real_socket() -> None:
    server, url = _server("headers")
    transport = _real(url, deadline_seconds=60.0, read_timeout_seconds=30.0)
    errors: list[BaseException] = []

    def call() -> None:
        try:
            transport.post_chat_completion({})
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    worker = threading.Thread(target=call)
    worker.start()
    time.sleep(0.4)
    started = time.monotonic()
    transport.cancel()
    worker.join(3.0)
    assert not worker.is_alive()
    assert time.monotonic() - started < 1.0
    assert len(errors) == 1 and isinstance(errors[0], TransientFailure)
    transport.close()
    server.shutdown()


def test_a_connection_that_never_accepts_is_cut_off_by_the_connect_timeout() -> None:
    import socket

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(0)  # accepts at the kernel level, never reads: the write/read phases stall
    transport = _real(f"http://127.0.0.1:{listener.getsockname()[1]}")
    started = time.monotonic()
    with pytest.raises(TransientFailure):
        transport.post_chat_completion({})
    assert time.monotonic() - started < 1.0 + 0.5
    transport.close()
    listener.close()


# ------------------------------------------------------------ DNS, in-flight, leakage, pins


def test_a_slow_resolver_blocks_only_the_call_and_it_fails_the_moment_it_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket

    real = socket.getaddrinfo
    calls: list[str] = []

    def slow(host: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(str(host))
        time.sleep(1.2)  # a resolver that is slow but, like every real one, finite
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    server, url = _server("trickle")
    transport = _real(url, deadline_seconds=0.5)
    started = time.monotonic()
    with pytest.raises(TransientFailure):
        transport.post_chat_completion({})
    elapsed = time.monotonic() - started
    assert 1.1 < elapsed < 2.0, "bounded by the resolver, then it stops at once"
    assert len(calls) == 1
    assert transport.snapshot().timeouts == 1
    transport.close()
    server.shutdown()


def test_a_second_call_is_refused_while_one_is_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    gate = threading.Event()
    real = socket.getaddrinfo

    def held(host: Any, *args: Any, **kwargs: Any) -> Any:
        gate.wait(5)
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", held)
    transport = _real("http://127.0.0.1:9", deadline_seconds=5.0)
    first = threading.Thread(target=lambda: _swallow(transport))
    first.start()
    time.sleep(0.2)
    with pytest.raises(TransientFailure, match="already in flight"):
        transport.post_chat_completion({})
    gate.set()
    first.join(8)
    assert not first.is_alive()
    assert transport.snapshot().calls == 1, "the refused call was never counted"
    transport.close()


def _swallow(transport: ShadowChatTransport) -> None:
    with contextlib.suppress(Exception):
        transport.post_chat_completion({})


@pytest.mark.parametrize("mode", ["echo500", "echo200"])
def test_a_provider_that_echoes_the_prompt_leaks_nothing_through_the_whole_stack(
    mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Real sockets, the real observer and the real runner; the provider hands the prompt back."""
    from tests.unit.shadow_support import RecordingRedis, wait_until
    from tests.unit.test_intent_decider import _email
    from tests.unit.test_intent_shadow_runner import VAGUE, _read, _runner

    from translog_quote.adapters.extraction.observer import OpenRouterConversationObserver
    from translog_quote.adapters.store.intent_shadow_redis import RedisIntentShadowStore

    server, url = _server(mode)
    transport = _real(url, deadline_seconds=5.0, read_timeout_seconds=2.0)
    observer = OpenRouterConversationObserver(transport=transport, model="m")
    redis = RecordingRedis()
    store = RedisIntentShadowStore(redis, account_id="a", daily_inspections=9, retention_days=14)
    runner, _, _ = _runner(observer, budget=store, records=store)
    body = f"{VAGUE} {CANARY}"
    with caplog.at_level(logging.DEBUG):
        _read(runner, _email(body, subject=f"subject {CANARY}"))
        assert wait_until(lambda: runner.counts["processed"] == 1, 10.0)
        runner.close()
    assert transport.snapshot().calls == 1
    stored = " ".join(v for v, _ in redis.strings.values())
    assert stored, "a record was written"
    assert CANARY not in stored and CANARY not in caplog.text
    assert all(CANARY not in k for k in [*redis.values, *redis.strings])
    transport.close()
    server.shutdown()


def test_the_http_stack_is_the_pinned_one_whose_public_api_this_relies_on() -> None:
    """Fails on any dependency change so the capped transport is re-reviewed, not silently run."""
    import re
    from importlib.metadata import version
    from pathlib import Path

    lock = (Path(__file__).resolve().parents[2] / "uv.lock").read_text(encoding="utf-8")
    for package in ("httpx", "httpcore", "h11"):
        pinned = re.search(rf'name = "{package}"\nversion = "([^"]+)"', lock)
        assert pinned and version(package) == pinned.group(1), package

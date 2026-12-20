"""The model transport for M5-S2 shadow calls only.

It is not ``HttpxChatTransport``. That one retries with backoff and puts the
provider's error body into exceptions and logs, which can echo the prompt, and
the prompt is customer text. This one:

* never retries and never sleeps;
* never logs, and never puts a response body, a header or a URL into an error:
  every message is a fixed string;
* enforces one total deadline over every socket operation of the call: connect,
  TLS handshake, request write, response headers and body. The network backend
  below caps each operation to the time left and waits in 0.25 s slices, so a
  provider that trickles headers or body one byte at a time still ends at the
  deadline, with no helper thread to leave behind. The one phase it cannot cap
  is the system resolver's DNS lookup (``getaddrinfo`` cannot be interrupted):
  it is bounded by the resolver's own timeouts, not ours, and after it returns
  the call fails at once because the budget is spent. The runner then pauses
  shadow for a short window, so a slow resolver costs one blocked worker, not
  one per message;
* allows one call in flight at a time and refuses a second;
* stops within one slice once ``cancel()`` is called, which is how shutdown
  reaches a call in flight (a connect in progress ends at its connect timeout);
* caps the response size.

It also counts calls, failures, timeouts, throttles, tokens and milliseconds
(never text), which is the ``UsageSource`` the shadow decider's record reads.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
from typing import TYPE_CHECKING, Any

import httpcore
import httpx

from translog_quote.errors import ContractViolation, PermanentFailure, TransientFailure
from translog_quote.ports.usage import UsageSnapshot

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from httpcore import NetworkStream

MAX_RESPONSE_BYTES = 256 * 1024
_SLICE_SECONDS = 0.25


class _Budget:
    """The time one call has left, and whether it was cancelled. One call at a time."""

    def __init__(self, monotonic: Callable[[], float]) -> None:
        self._monotonic = monotonic
        self.cancelled = threading.Event()
        self.until = 0.0

    def start(self, seconds: float) -> None:
        self.until = self._monotonic() + seconds

    def left(self) -> float:
        return self.until - self._monotonic()

    def expired(self) -> bool:
        return self.cancelled.is_set() or self.left() <= 0


class _CappedStream(httpcore.NetworkStream):
    """Every read, write and handshake is capped to the call's remaining time."""

    def __init__(self, inner: NetworkStream, budget: _Budget) -> None:
        self._inner = inner
        self._budget = budget

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        data: bytes = self._sliced(self._inner.read, httpcore.ReadTimeout, max_bytes, timeout)
        return data

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._sliced(self._inner.write, httpcore.WriteTimeout, buffer, timeout)

    def _sliced(self, op: Any, error: type[Exception], arg: Any, timeout: float | None) -> Any:
        own = timeout if timeout is not None else float("inf")
        waited = 0.0
        while True:
            if self._budget.expired() or waited >= own:
                raise error("shadow call budget exhausted")
            step = min(_SLICE_SECONDS, own - waited, self._budget.left())
            started = time.monotonic()
            try:
                return op(arg, timeout=step)
            except error:
                waited += time.monotonic() - started

    def close(self) -> None:
        self._inner.close()

    def start_tls(
        self, ssl_context: Any, server_hostname: str | None = None, timeout: float | None = None
    ) -> NetworkStream:
        capped = min(timeout if timeout is not None else float("inf"), max(self._budget.left(), 0))
        return _CappedStream(
            self._inner.start_tls(ssl_context, server_hostname, min(capped, 1e9)), self._budget
        )

    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)


class _CappedBackend(httpcore.NetworkBackend):
    def __init__(self, budget: _Budget) -> None:
        self._inner = httpcore.SyncBackend()
        self._budget = budget

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> NetworkStream:
        if self._budget.expired():
            raise httpcore.ConnectTimeout("shadow call budget exhausted")
        capped = min(timeout if timeout is not None else float("inf"), self._budget.left())
        stream = self._inner.connect_tcp(
            host,
            port,
            timeout=min(capped, 1e9),
            local_address=local_address,
            socket_options=socket_options,
        )
        return _CappedStream(stream, self._budget)

    def connect_unix_socket(self, *args: Any, **kwargs: Any) -> NetworkStream:  # pragma: no cover
        raise httpcore.ConnectError("unix sockets are not used")


class _CappedTransport(httpx.BaseTransport):
    """An httpx transport over httpcore's documented ``ConnectionPool(network_backend=...)``.

    Only public API of both libraries is used (no private attribute), so a version
    change shows up as an ordinary error at build time, which leaves shadow off."""

    def __init__(self, budget: _Budget) -> None:
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            max_connections=2,
            max_keepalive_connections=1,
            keepalive_expiry=30.0,
            network_backend=_CappedBackend(budget),
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(request.stream, httpx.SyncByteStream)
        outgoing = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        with _mapped_errors():
            response = self._pool.handle_request(outgoing)
        return httpx.Response(
            status_code=response.status,
            headers=response.headers,
            stream=_BodyStream(response.stream),  # type: ignore[arg-type]
            extensions=response.extensions,
        )

    def close(self) -> None:
        self._pool.close()


class _BodyStream(httpx.SyncByteStream):
    def __init__(self, inner: Iterable[bytes]) -> None:
        self._inner = inner

    def __iter__(self) -> Iterator[bytes]:
        with _mapped_errors():
            yield from self._inner

    def close(self) -> None:
        closer = getattr(self._inner, "close", None)
        if callable(closer):
            closer()


@contextlib.contextmanager
def _mapped_errors() -> Iterator[None]:
    """httpcore's exceptions in httpx's vocabulary, so the caller handles one family."""
    try:
        yield
    except httpcore.TimeoutException as exc:
        raise httpx.TimeoutException(type(exc).__name__) from None
    except (httpcore.NetworkError, httpcore.ProtocolError, httpcore.UnsupportedProtocol) as exc:
        raise httpx.TransportError(type(exc).__name__) from None


class ShadowChatTransport:
    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        connect_timeout_seconds: float,
        read_timeout_seconds: float,
        deadline_seconds: float,
        client: httpx.Client | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if not api_key:
            raise PermanentFailure("No OpenRouter API key configured.")
        self._api_key = api_key
        self._url = f"{base_url.rstrip('/')}/chat/completions"
        self._deadline = deadline_seconds
        self._timeout = httpx.Timeout(
            connect=connect_timeout_seconds,
            read=read_timeout_seconds,
            write=read_timeout_seconds,
            pool=connect_timeout_seconds,
        )
        self._monotonic = monotonic
        self._budget = _Budget(monotonic)
        self._cancelled = self._budget.cancelled
        self._owns_client = client is None
        self._client = client if client is not None else self._capped_client()
        self._lock = threading.Lock()
        self._in_flight = threading.Lock()
        self._calls = self._failures = self._timeouts = self._throttled = 0
        self._prompt_tokens = self._completion_tokens = self._latency_ms = 0

    def _capped_client(self) -> httpx.Client:
        return httpx.Client(transport=_CappedTransport(self._budget))

    # -- UsageSource ---------------------------------------------------------
    def snapshot(self) -> UsageSnapshot:
        with self._lock:
            return UsageSnapshot(
                calls=self._calls,
                failures=self._failures,
                prompt_tokens=self._prompt_tokens,
                completion_tokens=self._completion_tokens,
                latency_ms=self._latency_ms,
                timeouts=self._timeouts,
                throttled=self._throttled,
            )

    # -- lifecycle -----------------------------------------------------------
    def cancel(self) -> None:
        """Make a call in flight stop at its next chunk and refuse new ones."""
        self._cancelled.set()

    def close(self) -> None:
        self.cancel()
        if self._owns_client:
            self._client.close()

    # -- the call ------------------------------------------------------------
    def post_chat_completion(self, payload: dict[str, Any]) -> dict[str, Any]:
        # At most one call in flight per transport, enforced here and not only by
        # the runner's single worker: the deadline budget below is shared.
        if not self._in_flight.acquire(blocking=False):
            raise TransientFailure("Shadow model call already in flight")
        started = self._monotonic()
        self._budget.start(self._deadline)
        outcome = "failure"
        try:
            body = self._send(payload, started)
            outcome = "ok"
            return body
        except _Timeout:
            outcome = "timeout"
            raise TransientFailure("Shadow model call timed out") from None
        except _Throttle:
            outcome = "throttled"
            raise TransientFailure("Shadow model call was rate limited") from None
        finally:
            self._count(outcome, started)
            self._in_flight.release()

    def _send(self, payload: dict[str, Any], started: float) -> dict[str, Any]:
        if self._cancelled.is_set():
            raise TransientFailure("Shadow model transport is closed")
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        try:
            with self._client.stream(
                "POST",
                self._url,
                content=json.dumps(payload).encode("utf-8"),
                headers=headers,
                timeout=self._timeout,
            ) as response:
                status = response.status_code
                if status == 429:
                    raise _Throttle
                if status in (401, 403):
                    raise PermanentFailure("Shadow model credentials were rejected")
                if status >= 400:
                    # The body is never read, so nothing the provider wrote can reach a log.
                    raise TransientFailure("Shadow model call failed")
                chunks: list[bytes] = []
                size = 0
                for chunk in response.iter_bytes():
                    if self._cancelled.is_set() or self._monotonic() - started > self._deadline:
                        raise _Timeout
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise ContractViolation("Shadow model response was too large")
                    chunks.append(chunk)
        except httpx.TimeoutException:
            raise _Timeout from None
        except httpx.HTTPError as exc:
            raise TransientFailure(f"Shadow model transport failed: {type(exc).__name__}") from None
        if self._monotonic() - started > self._deadline:
            raise _Timeout
        try:
            body = json.loads(b"".join(chunks))
        except ValueError:
            raise ContractViolation("Shadow model response was not JSON") from None
        if not isinstance(body, dict):
            raise ContractViolation("Shadow model response was not a JSON object")
        self._tokens(body)
        return body

    def _tokens(self, body: dict[str, Any]) -> None:
        usage = body.get("usage")
        if not isinstance(usage, dict):
            return
        prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
        with self._lock:
            if isinstance(prompt, int) and not isinstance(prompt, bool):
                self._prompt_tokens += max(0, prompt)
            if isinstance(completion, int) and not isinstance(completion, bool):
                self._completion_tokens += max(0, completion)

    def _count(self, outcome: str, started: float) -> None:
        with self._lock:
            self._calls += 1
            self._latency_ms += round((self._monotonic() - started) * 1000)
            if outcome == "timeout":
                self._timeouts += 1
            elif outcome == "throttled":
                self._throttled += 1
            if outcome != "ok":
                self._failures += 1


class _Timeout(Exception):  # noqa: N818 - internal control flow, never leaves this module
    pass


class _Throttle(Exception):  # noqa: N818
    pass

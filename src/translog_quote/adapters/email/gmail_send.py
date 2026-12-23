"""GmailEmailSink — the outbound half of the Gmail integration.

Deliberately a **separate module from `gmail.py`**, and deliberately a separate
credential. The inbound source holds a token scoped to ``gmail.readonly`` and
issues only GETs; this module holds a token scoped to ``gmail.send`` and issues
only one POST, to one endpoint. Neither credential can do the other's job:

    inbound   gmail.readonly   GET  messages, messages/{id}, profile
    outbound  gmail.send       POST messages/send

That separation is a property of the OAuth grants, not of the code — so
"inbound processing is separate from the outbound sink" survives any future
edit to either file.

Boundaries, same as every adapter here:

- It understands mail, not cargo. ``OutboundMessage`` in, RFC 5322 out. It
  composes no copy of its own: every byte of subject and body was written
  deterministically by `domain`, and this module only frames it.
- Provider failures are translated to the project taxonomy at this edge.
- Credentials are read from a git-ignored token file, held in memory, sent in
  an Authorization header, and never logged or interpolated into an exception.
- It decides nothing about *whether* to send. Reaching this class already means
  a person approved, because the only callers sit behind the approval gate.
"""

from __future__ import annotations

import base64
import random
import time
from email.message import EmailMessage
from typing import TYPE_CHECKING, Any, Protocol

import httpx

# Reuse of the inbound adapter's credential parsing and error decoding rather
# than a second copy of either. These are pure helpers over a token file and an
# HTTP response — sharing them couples the two modules to Google's wire format,
# which is the one thing they genuinely have in common, and to nothing else.
from translog_quote.adapters.email.gmail import (
    _RETRYABLE_STATUS,
    GMAIL_API_BASE,
    GOOGLE_TOKEN_URL,
    _gmail_detail,
    _load_token_file,
    _oauth_error_code,
    _Throttled,
    _TokenFile,
    _Unauthorized,
)
from translog_quote.adapters.extraction.transport import (
    MAX_RETRY_WAIT_SECONDS,
    _parse_retry_after,
)
from translog_quote.errors import (
    ContractViolation,
    GmailAuthorizationRevoked,
    PermanentFailure,
    TransientFailure,
)
from translog_quote.observability import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from translog_quote.domain.email import OutboundMessage

_log = get_logger("adapters.email.gmail_send")

#: The one scope this half of the integration is allowed to hold. Send-only by
#: design: with this scope the credential *cannot* read, list, label, or delete
#: anything in the mailbox, whatever the code does.
GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"

#: The single endpoint this module posts to. A constant, so no setting and no
#: message content can redirect a send anywhere else.
SEND_PATH = "messages/send"


class GmailSendTransport(Protocol):
    """One authenticated POST against the Gmail send endpoint, JSON back.

    A seam, so the sink's MIME framing can be tested without a network and
    without a credential. Implementations raise the project taxonomy and
    nothing else.
    """

    def post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]: ...


class HttpxGmailSendTransport:
    """The real transport. POSTs only, to ``GMAIL_API_BASE/messages/send``.

    Token lifecycle mirrors the inbound transport: the refresh token from the
    git-ignored send token file buys an access token at first use; a 401
    mid-run buys exactly one more refresh and one retry, then stops. The token
    endpoint is the pinned ``GOOGLE_TOKEN_URL`` constant, so no file edit can
    redirect credentials elsewhere.

    Retries are bounded and apply only to transient statuses. A send that
    failed permanently is never retried: mailing a client twice is worse than
    not mailing them at all.
    """

    def __init__(
        self,
        *,
        token_path: Path | None = None,
        token_provider: Callable[[], _TokenFile] | None = None,
        timeout_seconds: int,
        max_retries: int,
        backoff_seconds: float = 1.0,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        if (token_path is None) == (token_provider is None):
            raise ContractViolation("Give the Gmail send transport a token path or a provider.")
        if token_path is not None:
            # Fail at construction, not halfway through a demo.
            token_file = _load_token_file(token_path, command="gmail-auth-send")
            self._credential: Callable[[], _TokenFile] = lambda: token_file
        else:
            # Looked up at each refresh: see HttpxGmailTransport.
            assert token_provider is not None
            self._credential = token_provider
        self._timeout = timeout_seconds
        self._max_retries = max_retries
        self._backoff = max(0.0, backoff_seconds)
        # One client for the life of this transport, not one per request.
        # Creating a client per call was the memory defect behind the hosted
        # demo's out-of-memory kills: performing TLS through a fresh client
        # each time cost ~34 MB of RSS across 200 requests and never gave it
        # back, because the SSL contexts and allocator arenas underneath are
        # not returned to the OS. The same 200 requests through one client
        # cost nothing measurable. Reuse also pools the connection rather than
        # re-handshaking on every call.
        #
        # An injected client is borrowed, never owned: whoever made it decides
        # when it closes.
        self._owns_client = client is None
        self._client = client if client is not None else httpx.Client(timeout=timeout_seconds)
        self._sleep = sleep
        self._jitter = jitter
        self._access_token: str | None = None

    def close(self) -> None:
        """Release the pooled connection. Idempotent, and never closes a
        client somebody else made and handed in."""
        if self._owns_client:
            self._client.close()

    def post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if path != SEND_PATH:
            # There is exactly one endpoint this transport is for. Anything
            # else is a programming error, caught here rather than discovered
            # as a surprising HTTP call.
            raise ContractViolation(f"Gmail send transport may only post to {SEND_PATH!r}")
        try:
            return self._request_with_retries(path, payload)
        except _Unauthorized:
            _log.info("Gmail send token rejected; refreshing once")
            self._access_token = None
            return self._request_with_retries(path, payload)

    def post_json_once(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        """A clarification dispatch may retry only an explicit credential refusal."""
        if path != SEND_PATH:
            raise ContractViolation(f"Gmail send transport may only post to {SEND_PATH!r}")
        try:
            return self._attempt(path, payload, single_attempt=True)
        except _Unauthorized:
            self._access_token = None
            return self._attempt(path, payload, single_attempt=True)

    def _request_with_retries(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        attempts = self._max_retries + 1
        last_transient: TransientFailure | None = None

        for attempt in range(1, attempts + 1):
            try:
                return self._attempt(path, payload)
            except TransientFailure as exc:
                last_transient = exc
                _log.warning("Gmail send failed (attempt %d/%d): %s", attempt, attempts, exc)
                if attempt < attempts:
                    self._sleep(self._delay_before_retry(attempt, exc))

        assert last_transient is not None  # only reachable via the except branch
        raise last_transient

    def _delay_before_retry(self, attempt: int, exc: TransientFailure) -> float:
        if isinstance(exc, _Throttled) and exc.retry_after is not None:
            return min(exc.retry_after, MAX_RETRY_WAIT_SECONDS)
        base: float = self._backoff * float(2 ** (attempt - 1))
        spread: float = self._jitter() * self._backoff
        return min(base + spread, MAX_RETRY_WAIT_SECONDS)

    def _attempt(
        self, path: str, payload: dict[str, Any], *, single_attempt: bool = False
    ) -> dict[str, Any]:
        url = f"{GMAIL_API_BASE}/{path}"
        headers = {"Authorization": f"Bearer {self._ensure_access_token()}"}
        try:
            response = self._client.post(url, json=payload, headers=headers, timeout=self._timeout)
        except httpx.TimeoutException as exc:
            raise TransientFailure(f"Gmail send timed out after {self._timeout}s") from exc
        except httpx.HTTPError as exc:
            # Type name only: httpx exception text can include the URL.
            raise TransientFailure(
                f"Gmail send failed at the transport layer: {type(exc).__name__}"
            ) from exc

        return self._decode(response, single_attempt=single_attempt)

    def _ensure_access_token(self) -> str:
        if self._access_token is None:
            self._access_token = self._refresh_access_token()
        return self._access_token

    def _refresh_access_token(self) -> str:
        credential = self._credential()
        payload = {
            "client_id": credential.client_id,
            "client_secret": credential.client_secret,
            "refresh_token": credential.refresh_token,
            "grant_type": "refresh_token",
        }
        try:
            response = self._client.post(GOOGLE_TOKEN_URL, data=payload, timeout=self._timeout)
        except httpx.TimeoutException as exc:
            raise TransientFailure("Gmail send token refresh timed out") from exc
        except httpx.HTTPError as exc:
            raise TransientFailure(
                f"Gmail send token refresh failed at the transport layer: {type(exc).__name__}"
            ) from exc

        if response.status_code != 200:
            # Same rule as the inbound transport: a 400/401 is Google refusing
            # the stored grant itself, so only a new consent helps and the desk
            # must be able to say so.
            revoked = response.status_code in (400, 401)
            raise (GmailAuthorizationRevoked if revoked else PermanentFailure)(
                f"Gmail send token refresh was rejected ({response.status_code}: "
                f"{_oauth_error_code(response)}). Re-run the gmail-auth-send consent command."
            )

        try:
            body = response.json()
        except ValueError as exc:
            raise PermanentFailure("Gmail send token refresh returned a non-JSON body") from exc
        token = body.get("access_token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token:
            raise PermanentFailure("Gmail send token refresh response carried no access token")
        return token

    def _decode(self, response: httpx.Response, *, single_attempt: bool = False) -> dict[str, Any]:
        status = response.status_code

        if single_attempt and status in {400, 429}:
            raise PermanentFailure(f"Gmail refused the send ({status}): {_gmail_detail(response)}")
        if status in _RETRYABLE_STATUS:
            raise _Throttled(
                f"Gmail send returned {status}: {_gmail_detail(response)}",
                retry_after=_parse_retry_after(response.headers.get("Retry-After")),
            )
        if status == 401:
            raise _Unauthorized(
                "Gmail rejected the send credentials (401). "
                "Re-run the gmail-auth-send consent command."
            )
        if status == 403:
            raise PermanentFailure(
                f"Gmail refused the send (403): {_gmail_detail(response)}. "
                "Check that consent granted the gmail.send scope, and that the From "
                "address is the authenticated account."
            )
        if status == 400:
            raise ContractViolation(f"Gmail rejected the send (400): {_gmail_detail(response)}")
        if status >= 400:
            raise PermanentFailure(f"Gmail send returned {status}: {_gmail_detail(response)}")

        try:
            body = response.json()
        except ValueError as exc:
            raise ContractViolation("Gmail send returned a non-JSON body") from exc
        if not isinstance(body, dict):
            raise ContractViolation(
                f"Gmail send returned {type(body).__name__}, expected a JSON object"
            )
        return body


# --- OutboundMessage → RFC 5322 -------------------------------------------------


def _header_safe(name: str, value: str) -> str:
    """Reject a header value carrying a line break.

    Subjects and addresses on an outbound message can originate in an inbound
    email — a reply subject is the client's own text with "Re: " prefixed. A CR
    or LF in a header value is header injection, and the correct response is to
    refuse to build the message rather than to strip characters and send
    something the caller did not write.
    """
    if "\r" in value or "\n" in value:
        raise ContractViolation(f"{name} header contains a line break; refusing to send")
    return value


def build_mime(message: OutboundMessage, *, sender_address: str) -> str:
    """One ``OutboundMessage`` as a base64url-encoded RFC 5322 message.

    ``In-Reply-To`` and ``References`` are both set from the message's parent
    id when it has one, which is what places a reply in the client's existing
    thread rather than starting a new conversation beside it.
    """
    mime = EmailMessage()
    mime["X-Translog-Request-Id"] = _header_safe("Request ID", message.request_id or "desk")
    mime["To"] = _header_safe("To", message.to_address)
    mime["From"] = _header_safe("From", sender_address)
    mime["Subject"] = _header_safe("Subject", message.subject)
    if message.in_reply_to:
        parent = _header_safe("In-Reply-To", message.in_reply_to)
        mime["In-Reply-To"] = parent
        mime["References"] = parent
    mime.set_content(message.body_text)
    if message.html_body is not None:
        # multipart/alternative: the plain text set above stays as the fallback a
        # text-only client shows; the HTML is the richer rendering of the SAME
        # message. A client that understands HTML shows the last part (the HTML).
        mime.add_alternative(message.html_body, subtype="html")

    return base64.urlsafe_b64encode(mime.as_bytes()).decode("ascii")


class GmailEmailSink:
    """An ``EmailSink`` that actually delivers, over one Gmail account.

    The `From` address is required and is written into every message. Gmail
    validates it against the authenticated account and rejects a mismatch — so
    a token for the wrong mailbox fails at the provider rather than quietly
    sending as someone else. That is the outbound counterpart to the inbound
    source's mailbox check.

    It keeps what it sent in ``sent``, in order, exactly as the collecting sink
    does. A demo needs to show what went out, and reading it back from Gmail
    would need a read scope this credential deliberately does not hold.
    """

    def __init__(self, transport: GmailSendTransport, *, sender_address: str) -> None:
        if not sender_address:
            raise PermanentFailure(
                "No Gmail sender address configured. Set TRANSLOG_GMAIL__SENDER_ADDRESS."
            )
        self._transport = transport
        self._sender_address = sender_address
        self.sent: list[OutboundMessage] = []
        # Whether the last send was refused because Google revoked the grant.
        # Read by the desk so a dead send token shows as "needs reconnecting"
        # even while the read token still polls fine.
        self.authorization_revoked = False
        self.sent_provider_ids: set[str] = set()
        """Gmail's own id for every message this sink delivered.

        Kept so the inbound source can refuse to read our own outbound mail
        back in. That is not hypothetical: when Translog reads and sends from
        one mailbox — the shape this demo runs in — a clarification we send
        arrives in our own inbox labelled INBOX *and* SENT, which the sent-mail
        guard deliberately allows through. Correlated by its own In-Reply-To it
        then merges nothing into the request it belongs to, drops it back to
        NEEDS_INFO with a fresh draft, and strands the client's real reply
        behind it.

        Gmail's id is the key rather than the RFC Message-ID because Gmail
        rewrites the latter on send: a Message-ID we choose never survives, so
        it cannot be matched afterwards. The id in the send response can.
        """

    def close(self) -> None:
        """Release the transport's pooled connection, if it has one.

        Duck-typed rather than declared on `GmailSendTransport`: that protocol describes
        one operation, and widening it to a lifecycle would oblige every test
        double and fixture in the suite to grow a method none of them need.
        """
        closer = getattr(self._transport, "close", None)
        if callable(closer):
            closer()

    @property
    def sender_address(self) -> str:
        return self._sender_address

    def send(self, message: OutboundMessage) -> None:
        self._send(message, self._transport.post_json)

    def send_once(self, message: OutboundMessage) -> None:
        post = getattr(self._transport, "post_json_once", self._transport.post_json)
        self._send(message, post)

    def _send(
        self, message: OutboundMessage, post: Callable[[str, dict[str, Any]], dict[str, Any]]
    ) -> None:
        raw = build_mime(message, sender_address=self._sender_address)
        try:
            accepted = post(SEND_PATH, {"raw": raw})
        except GmailAuthorizationRevoked:
            self.authorization_revoked = True
            raise
        self.authorization_revoked = False
        provider_id = accepted.get("id")
        if isinstance(provider_id, str) and provider_id:
            self.sent_provider_ids.add(provider_id)
        # Appended only after the provider accepted it. A failed send must not
        # look like a delivered one in the run's own record of what went out.
        self.sent.append(message)
        # Ids only. Recipient, subject and body are client correspondence and
        # stay out of logs; the audit trail and the Sent folder record them.
        _log.info(
            "Gmail send accepted: request=%s gmail_id=%s",
            message.request_id or "-",
            provider_id if isinstance(provider_id, str) and provider_id else "-",
        )

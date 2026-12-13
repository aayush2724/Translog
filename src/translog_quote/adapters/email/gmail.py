"""GmailEmailSource — one real mailbox behind the existing ``EmailSource`` port.

Phase 10.3 scope: **receive only**. This module can list and read messages from
one configured test mailbox and nothing else. There is no send path, no draft
path, no label writing, no deletion — the only Gmail scope it operates under is
``gmail.readonly``, and every request it makes is an HTTP GET. The one POST in
the file goes to Google's fixed OAuth token endpoint to refresh an access
token, never to a mail endpoint.

Boundaries, same as every adapter here:

- It understands mail, not cargo: Gmail JSON in, ``RawEmail`` out. No shipment
  parsing, no model calls, no business rules.
- Provider failures are translated to the project taxonomy at this edge;
  no ``httpx`` exception and no Gmail-shaped error escapes ``adapters/``.
- Credentials are read from a git-ignored token file, held in memory, sent in
  an Authorization header, and never logged, echoed, or interpolated into any
  exception message.

Gmail's own message/thread ids do not belong on ``RawEmail`` (the domain type
is provider-agnostic, and the Phase 10.2 discovery settled that provider ids
are adapter metadata, not domain fields) — so the source keeps them in an
in-memory map, exposed via ``provider_metadata`` for later correlation work.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import html
import json
import random
import re
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Protocol

import httpx

# Deliberate reuse of the extraction transport's retry-policy pieces (cap and
# Retry-After parsing) rather than a second copy. If a third HTTP adapter ever
# appears, these graduate into a shared adapters/http module.
from translog_quote.adapters.extraction.transport import (
    MAX_RETRY_WAIT_SECONDS,
    _parse_retry_after,
)
from translog_quote.domain.conversation import HeaderChainCorrelation
from translog_quote.domain.conversation.reconstruction import (
    ConversationProbe,
    HistoryChanges,
    MailboxConversation,
    MailboxMessage,
)
from translog_quote.domain.email import RawEmail
from translog_quote.domain.email.facts import (
    NO_FACTS,
    AttachmentInfo,
    InboundFacts,
    safe_filename,
)
from translog_quote.domain.email.model import validate_email_address
from translog_quote.domain.email.original import (
    BODY_LIMIT_CHARS,
    OriginalMessage,
    gmail_message_url,
    gmail_search_url,
    is_searchable_message_id,
)
from translog_quote.errors import (
    ContractViolation,
    GmailAuthorizationRevoked,
    PermanentFailure,
    TransientFailure,
)
from translog_quote.observability import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence
    from pathlib import Path

    from translog_quote.domain.conversation import Thread

_log = get_logger("adapters.email.gmail")

MAX_TERMINAL_SKIP_RECORDS = 12_000

#: Fixed API endpoints. Constants on purpose: no configuration value, setting,
#: or message content can redirect a request anywhere else.
GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"

#: The one scope this integration is allowed to hold. Read-only by design:
#: with this scope the credential *cannot* send, modify, or delete anything,
#: whatever the code does.
GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"

_RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})

#: Gmail message ids as the API actually issues them. Anything else in an id
#: position is a malformed response and must not reach URL construction.
#: A reviewer's lookup gives up between Gmail calls after this long (each call has its own timeout).
ORIGINAL_LOOKUP_SECONDS = 30.0

_GMAIL_ID = re.compile(r"^[A-Za-z0-9_-]+$")

#: How many message ids one ``messages.list`` page asks for on the date-bounded
#: operations path. Ids only, so a page is cheap; larger pages mean fewer round
#: trips draining a backlog.
_LIST_PAGE_SIZE = 100

#: Maximum recursion depth for epoch-window subdivision.  2^24 seconds ≈ 190
#: days; well beyond any realistic backlog.  A safety sentinel so a 1-second
#: dense-timestamp edge case falls through to the dense-page fallback.
_MAX_SUBDIVISION_DEPTH = 24

#: Maximum ids to collect in the dense-timestamp last-resort path (a window of
#: ≤1 second that still exceeds _LIST_ID_CAP).  100 pages × _LIST_PAGE_SIZE.
_DENSE_PAGE_CAP = _LIST_PAGE_SIZE * 100  # 10 000 ids

#: A safety ceiling on how many ids the date-bounded listing will page through
#: in one poll, so an absurd window (a watermark set far in the past) cannot
#: list the entire mailbox. The oldest are processed first, so anything beyond
#: this is simply picked up on later polls as the watermark advances.
_FAIRNESS_MIN_GETS = 10
_FAIRNESS_MIN_RESULTS = 5
_LIST_ID_CAP = 2000


class _Throttled(TransientFailure):
    """Transient, and the provider said how long to wait."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class GmailQuotaExceeded(PermanentFailure):
    """Gmail refused a read because this mailbox's API quota or rate limit is
    spent (a 403 carrying a quota/rate-limit reason).

    A ``PermanentFailure`` so the in-poll retry loop does not retry it —
    retrying immediately is exactly what keeps the mailbox over its per-minute
    quota. ``GmailEmailSource`` turns it into a short per-account polling hold
    instead. ``retry_after`` is Gmail's own hint, when it sent one."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


#: How long a mailbox's reads are paused after Gmail reports its quota spent.
#: The limit that tripped is per minute, so one minute is the natural floor; a
#: longer ``Retry-After`` from Gmail is honoured, up to the cap.
QUOTA_HOLD_SECONDS = 60.0
QUOTA_HOLD_MAX_SECONDS = 15 * 60.0

#: Gmail's documented reasons for a quota or rate-limit refusal.
_QUOTA_REASONS = frozenset(
    {"ratelimitexceeded", "userratelimitexceeded", "quotaexceeded", "rate_limit_exceeded"}
)


def _retry_after_seconds(value: str | None) -> float | None:
    """A numeric ``Retry-After``, uncapped (the hold applies its own cap).

    Not the shared ``_parse_retry_after``: that caps at the in-poll retry
    ceiling, which would silently shorten a quota hold Gmail asked for. Any
    other form is ignored, and the hold falls back to its one-minute floor."""
    if value is None:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def _is_quota_refusal(response: httpx.Response) -> bool:
    """Whether a 403 is Gmail saying "quota/rate limit exceeded" rather than
    "you are not allowed". Reads only the error body's own reason, status and
    message; an unreadable body is not a quota refusal."""
    try:
        payload = response.json()
    except ValueError:
        return False
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return False
    if str(error.get("status", "")).upper() == "RESOURCE_EXHAUSTED":
        return True
    for entry in [*(error.get("errors") or []), *(error.get("details") or [])]:
        if isinstance(entry, dict) and str(entry.get("reason", "")).lower() in _QUOTA_REASONS:
            return True
    message = str(error.get("message", "")).lower()
    return "quota exceeded" in message or "rate limit exceeded" in message


class _Unauthorized(PermanentFailure):
    """The access token was rejected. Caught once for a single refresh; a
    second rejection escapes as the ``PermanentFailure`` it already is."""


class _NotFound(PermanentFailure):
    """A listed message no longer exists. Normal between list and get; the
    source skips it. Never escapes this module."""


@dataclass(frozen=True)
class _TokenFile:
    """The authorized-user credential, parsed. Fields are excluded from
    ``repr``, so the secret cannot leak through a stack trace or debug log."""

    refresh_token: str = field(repr=False)
    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)


def _load_token_file(path: Path, *, command: str = "gmail-auth") -> _TokenFile:
    """Read one authorized-user token, or refuse with the command that makes it.

    ``command`` names the consent command that writes *this* token, because the
    two are not interchangeable: `gmail-auth` grants read and `gmail-auth-send`
    grants send, and a message naming the wrong one sends the operator to a
    grant that leaves the actual problem in place.

    The `--env-file` reminder is part of the instruction rather than a footnote.
    Consent writes to whichever token path the loaded configuration names, so
    running the bare command while a second account is configured writes the
    token to the *default* path — overwriting the first account's credential,
    which is the one thing a missing-token message must not talk somebody into.
    """
    if not path.exists():
        raise PermanentFailure(
            f"No Gmail token file at {path}. Grant consent for this account with the "
            "one-time command: python -m translog_quote.interface.demo "
            f"--env-file <the env file naming this token path> {command} "
            "(without the matching --env-file the token is written to the default "
            "path, overwriting another account's credential)."
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        # Deliberately no file content in the message — it holds credentials.
        raise PermanentFailure(f"Gmail token file at {path} could not be read as JSON") from exc

    if not isinstance(data, dict):
        raise PermanentFailure(f"Gmail token file at {path} is not a JSON object")

    values: dict[str, str] = {}
    missing: list[str] = []
    for key in ("refresh_token", "client_id", "client_secret"):
        value = data.get(key)
        if isinstance(value, str) and value:
            values[key] = value
        else:
            missing.append(key)
    if missing:
        raise PermanentFailure(
            f"Gmail token file at {path} is missing {missing}. "
            f"Re-run the {command} consent command."
        )

    return _TokenFile(
        refresh_token=values["refresh_token"],
        client_id=values["client_id"],
        client_secret=values["client_secret"],
    )


class GmailTransport(Protocol):
    """One authenticated GET against the Gmail REST API, decoded JSON back.

    A seam, so the source's mapping and filtering can be tested with canned
    dictionaries and no network. Implementations raise the project taxonomy
    and nothing else.
    """

    def get_json(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]: ...


class HttpxGmailTransport:
    """The real transport. GETs only, against ``GMAIL_API_BASE``.

    Token lifecycle: the refresh token from the git-ignored token file buys an
    access token at first use; a 401 mid-run buys exactly one more refresh and
    one retry, then stops — never a loop. The token endpoint is the pinned
    ``GOOGLE_TOKEN_URL`` constant; any ``token_uri`` in the token file is
    ignored, so no file edit can redirect credentials elsewhere.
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
            raise ContractViolation("Give the Gmail transport a token path or a token provider.")
        if token_path is not None:
            # Fail at construction, not halfway through a fetch.
            token_file = _load_token_file(token_path)
            self._credential: Callable[[], _TokenFile] = lambda: token_file
        else:
            # A hosted credential is looked up at each refresh, so a reconnect
            # is picked up without rebuilding anything; an account that has none
            # yet must not abort startup, so nothing is read here.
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
        # cost nothing measurable. Reuse also means the connection is pooled
        # rather than re-handshaked on every call.
        #
        # An injected client is borrowed, never owned: the caller that made it
        # decides when it closes.
        self._owns_client = client is None
        self._client = client if client is not None else httpx.Client(timeout=timeout_seconds)
        self._sleep = sleep
        self._jitter = jitter
        self._access_token: str | None = None
        # The poller and a reviewer's original lookup share this transport on different threads: one
        # token refresh at a time, so neither can read the token while the other is clearing it.
        self._token_lock = threading.Lock()

    def close(self) -> None:
        """Release the pooled connection. Idempotent, and never closes a
        client somebody else made and handed in."""
        if self._owns_client:
            self._client.close()

    def get_json(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        try:
            return self._request_with_retries(path, params)
        except _Unauthorized:
            # One refresh, one retry. Per the Gmail error guidance: an invalid
            # credential is refreshed once, never retried in a loop.
            _log.info("Gmail access token rejected; refreshing once")
            with self._token_lock:
                self._access_token = None
            return self._request_with_retries(path, params)

    def _request_with_retries(self, path: str, params: dict[str, str] | None) -> dict[str, Any]:
        attempts = self._max_retries + 1
        last_transient: TransientFailure | None = None

        for attempt in range(1, attempts + 1):
            try:
                return self._attempt(path, params)
            except TransientFailure as exc:
                last_transient = exc
                _log.warning("Gmail request failed (attempt %d/%d): %s", attempt, attempts, exc)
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

    def _attempt(self, path: str, params: dict[str, str] | None) -> dict[str, Any]:
        url = f"{GMAIL_API_BASE}/{path}"
        headers = {"Authorization": f"Bearer {self._ensure_access_token()}"}
        try:
            response = self._client.get(url, params=params, headers=headers, timeout=self._timeout)
        except httpx.TimeoutException as exc:
            raise TransientFailure(f"Gmail request timed out after {self._timeout}s") from exc
        except httpx.HTTPError as exc:
            # Type name only: httpx exception text can include the URL, and
            # keeping credentials out of URLs is a rule worth double-locking.
            raise TransientFailure(
                f"Gmail request failed at the transport layer: {type(exc).__name__}"
            ) from exc

        return self._decode(response)

    def _ensure_access_token(self) -> str:
        with self._token_lock:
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
            raise TransientFailure("Gmail token refresh timed out") from exc
        except httpx.HTTPError as exc:
            raise TransientFailure(
                f"Gmail token refresh failed at the transport layer: {type(exc).__name__}"
            ) from exc

        if response.status_code != 200:
            # The OAuth error *code* (e.g. invalid_grant) is diagnostic and
            # safe; nothing else from the exchange is repeated anywhere. A 400
            # or 401 is Google refusing the stored grant itself (revoked or
            # expired): only a new consent brings the mailbox back, so it is
            # raised as such and the desk can say so.
            revoked = response.status_code in (400, 401)
            raise (GmailAuthorizationRevoked if revoked else PermanentFailure)(
                f"Gmail token refresh was rejected ({response.status_code}: "
                f"{_oauth_error_code(response)}). The mailbox must be reconnected: send its "
                "employee a reconnect link from the admin console (a mailbox set up by "
                "file instead re-runs the gmail-auth consent command)."
            )

        try:
            body = response.json()
        except ValueError as exc:
            raise PermanentFailure("Gmail token refresh returned a non-JSON body") from exc
        token = body.get("access_token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token:
            raise PermanentFailure("Gmail token refresh response carried no access token")
        return token

    def _decode(self, response: httpx.Response) -> dict[str, Any]:
        status = response.status_code

        if status in _RETRYABLE_STATUS:
            raise _Throttled(
                f"Gmail API returned {status}: {_gmail_detail(response)}",
                retry_after=_parse_retry_after(response.headers.get("Retry-After")),
            )
        if status == 401:
            raise _Unauthorized(
                "Gmail API rejected the credentials (401). Re-run the gmail-auth consent command."
            )
        if status == 403 and _is_quota_refusal(response):
            raise GmailQuotaExceeded(
                f"Gmail API quota/rate limit exceeded (403): {_gmail_detail(response)}",
                retry_after=_retry_after_seconds(response.headers.get("Retry-After")),
            )
        if status == 403:
            raise PermanentFailure(
                f"Gmail API refused the request (403): {_gmail_detail(response)}. "
                "Check that consent granted the gmail.readonly scope."
            )
        if status == 404:
            raise _NotFound(f"Gmail API returned 404: {_gmail_detail(response)}")
        if status == 400:
            raise ContractViolation(
                f"Gmail API rejected the request (400): {_gmail_detail(response)}"
            )
        if status >= 400:
            raise PermanentFailure(f"Gmail API returned {status}: {_gmail_detail(response)}")

        try:
            body = response.json()
        except ValueError as exc:
            raise ContractViolation("Gmail API returned a non-JSON body") from exc
        if not isinstance(body, dict):
            raise ContractViolation(
                f"Gmail API returned {type(body).__name__}, expected a JSON object"
            )
        return body


_DETAIL_LIMIT = 200


def _gmail_detail(response: httpx.Response) -> str:
    """A short, bounded description of a Gmail error body.

    Reads only the response's own ``error.message``/``error.status`` — never
    the request, its headers, or anything that could carry a token.
    """
    try:
        payload = response.json()
    except ValueError:
        return response.text[:_DETAIL_LIMIT]
    if not isinstance(payload, dict):
        return str(payload)[:_DETAIL_LIMIT]
    error = payload.get("error")
    if not isinstance(error, dict):
        return str(payload)[:_DETAIL_LIMIT]
    parts = [str(error.get("message", "")).strip() or "unspecified error"]
    if error.get("status"):
        parts.append(f"status={error['status']}")
    return " | ".join(parts)[:_DETAIL_LIMIT]


def _oauth_error_code(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return "unreadable error"
    if isinstance(payload, dict) and isinstance(payload.get("error"), str):
        return str(payload["error"])[:50]
    return "unspecified error"


# --- Gmail message → RawEmail ---------------------------------------------------


def _decode_body_data(data: str) -> str:
    """Gmail body data is base64url. Malformed data is a broken response, not
    something to repair by guessing."""
    try:
        raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    except (binascii.Error, ValueError) as exc:
        raise ContractViolation("Gmail message body is not valid base64url") from exc
    return raw.decode("utf-8", errors="replace")


def _collect_text_parts(part: dict[str, Any], mime_prefix: str) -> list[str]:
    """Depth-first walk of the MIME part tree, collecting decoded bodies of
    the given ``text/...`` type."""
    found: list[str] = []
    mime_type = part.get("mimeType", "")
    body = part.get("body")
    data = body.get("data") if isinstance(body, dict) else None
    if (
        isinstance(mime_type, str)
        and mime_type.lower().startswith(mime_prefix)
        and isinstance(data, str)
        and data
    ):
        found.append(_decode_body_data(data))
    parts = part.get("parts")
    if isinstance(parts, list):
        for child in parts:
            if isinstance(child, dict):
                found.extend(_collect_text_parts(child, mime_prefix))
    return found


_TAG_STRIP = re.compile(r"<[^>]+>")
_SCRIPT_STYLE = re.compile(r"<(script|style)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_BLOCK_BREAK = re.compile(r"<\s*(?:br\s*/?|/p|/div|/tr|/li)\s*>", re.IGNORECASE)


def _html_to_text(markup: str) -> str:
    """Strip an HTML-only message down to plain text.

    HTML from a mailbox is untrusted input: it is never rendered or
    interpreted, only reduced to text for the same pipeline every plain-text
    email goes through.
    """
    text = _SCRIPT_STYLE.sub(" ", markup)
    text = _BLOCK_BREAK.sub("\n", text)
    text = _TAG_STRIP.sub(" ", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


#: The attribution line a mail client writes above quoted history —
#: "On Mon, 31 Aug 2026 at 18:13, someone <a@b.com> wrote:". Matched at the
#: start of a line, allowing the wrapping every client applies to long ones.
_QUOTE_ATTRIBUTION = re.compile(
    r"^\s*On .{0,200}?\bwrote:\s*$",
    re.MULTILINE | re.DOTALL,
)


def strip_quoted_reply(text: str) -> str:
    """A reply's own words, without the thread quoted underneath it.

    Every mail client appends the message being answered, so a two-line reply
    arrives carrying the entire conversation. Extraction is run on this text,
    and the quoted part is not the client speaking — it is *us*, or an older
    message, and reading it changes answers.

    That is not theoretical. A client asked for "the package dimensions in
    inches (length x width x height)" replied "Dimensions: 42 x 28 x 24 inches
    per package", and the model — reading our own quoted question beneath the
    answer — returned `ambiguous` with the note "does not label them as length,
    width, or height". The field stayed empty, the shipment stayed incomplete,
    and the request never reached rate search. On the same text with the quote
    removed it extracts cleanly.

    Deliberately conservative. Only the two universal markers are removed — the
    ``>`` prefix and the attribution line that introduces the quote — and if
    that leaves nothing, the original is returned unchanged. Losing a client's
    words is far worse than reading a few extra: an over-eager stripper that
    ate an unusually formatted reply would fail silently and look like a model
    error.
    """
    match = _QUOTE_ATTRIBUTION.search(text)
    head = text[: match.start()] if match else text

    kept = [line for line in head.splitlines() if not line.lstrip().startswith(">")]
    stripped = "\n".join(kept).strip()
    return stripped or text.strip()


#: Attachment types the poll may decode as plain text (M2-A). Anything else (PDF,
#: Office, images, archives) is described, never opened: nothing is executed or
#: rendered, and a person reads it in Gmail.
_TEXT_ATTACHMENT_TYPES = frozenset({"text/plain", "text/csv"})
ATTACHMENT_TEXT_LIMIT_BYTES = 64 * 1024
ATTACHMENTS_READ_PER_MESSAGE = 2
_AUTO_REPLY_PRECEDENCE = frozenset({"auto_reply"})
#: Only replies a robot wrote *in answer to* mail. ``auto-generated`` is not
#: here: procurement systems send genuine RFQs with it, and ``Precedence: list``
#: or ``bulk`` is stamped on every message by mailing lists and shared inboxes.
_AUTO_REPLY_VALUES = frozenset({"auto-replied", "auto-notified"})


def _part_headers(part: dict[str, Any]) -> dict[str, str]:
    found: dict[str, str] = {}
    for entry in part.get("headers") or ():
        if isinstance(entry, dict):
            name, value = entry.get("name"), entry.get("value")
            if isinstance(name, str) and isinstance(value, str):
                found.setdefault(name.lower(), value)
    return found


def _attachment_parts(part: dict[str, Any]) -> list[dict[str, Any]]:
    """Parts the sender attached, depth first.

    A leaf part is an attachment unless it is the message's own text (a
    ``text/plain`` or ``text/html`` part with no file name). A file sent as the
    whole message (a single-part PDF, the production incident) counts. An
    inline image (a ``Content-ID`` or ``inline`` disposition with no
    ``attachment`` disposition) is part of the body, such as a signature logo,
    and is not listed.
    """
    found: list[dict[str, Any]] = []
    headers = _part_headers(part)
    disposition = headers.get("content-disposition", "").split(";", 1)[0].strip().lower()
    filename = part.get("filename") if isinstance(part.get("filename"), str) else ""
    mime = str(part.get("mimeType", "")).lower()
    inline = disposition == "inline" or ("content-id" in headers and disposition != "attachment")
    body = part.get("body")
    has_file = isinstance(body, dict) and bool(body.get("attachmentId"))
    body_text_part = mime in ("text/plain", "text/html") and not filename and not has_file
    if (
        (mime or filename or has_file)
        and not mime.startswith("multipart/")
        and not body_text_part
        and not (inline and mime.startswith("image/") and disposition != "attachment")
    ):
        found.append(part)
    for child in part.get("parts") or ():
        if isinstance(child, dict):
            found.extend(_attachment_parts(child))
    return found


def _has_attachments(payload: dict[str, Any]) -> bool:
    return bool(_attachment_parts(payload))


def _is_auto_submitted(headers: dict[str, str]) -> bool:
    """RFC 3834 and the common vendor markers of an automatic *reply*
    (out-of-office, vacation, delivery notice)."""
    auto = headers.get("auto-submitted", "").split(";", 1)[0].strip().lower()
    return (
        auto in _AUTO_REPLY_VALUES
        or "x-autoreply" in headers
        or "x-autorespond" in headers
        or headers.get("precedence", "").strip().lower() in _AUTO_REPLY_PRECEDENCE
    )


def _decode_attachment_text(data: str) -> str | None:
    try:
        raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    except (binascii.Error, ValueError):
        return None
    if b"\x00" in raw[:4096]:
        return None  # binary content behind a text type: not shown
    return raw[:ATTACHMENT_TEXT_LIMIT_BYTES].decode("utf-8", errors="replace")


def _extract_body_text(payload: dict[str, Any]) -> str:
    """The message's readable text: ``text/plain`` preferred, stripped
    ``text/html`` as the fallback.

    Quoted history is removed here, at the boundary that understands mail
    formats, so nothing above this layer has to know that replies carry their
    own conversation with them.
    """
    plain = _collect_text_parts(payload, "text/plain")
    if plain:
        return strip_quoted_reply("\n".join(plain).strip("\n"))
    html_parts = _collect_text_parts(payload, "text/html")
    if html_parts:
        return strip_quoted_reply(_html_to_text("\n".join(html_parts)))
    if _has_attachments(payload):
        # M2-A (G7): an attachment-only message may be a genuine RFQ. It is
        # kept with no body text, and its attachments are described alongside
        # it, rather than quarantined unseen.
        return ""
    raise ContractViolation("Gmail message has no readable text part")


def _header_map(payload: dict[str, Any]) -> dict[str, str]:
    headers = payload.get("headers")
    if not isinstance(headers, list):
        raise ContractViolation("Gmail message payload has no headers list")
    mapping: dict[str, str] = {}
    for entry in headers:
        if not isinstance(entry, dict):
            continue
        name, value = entry.get("name"), entry.get("value")
        if isinstance(name, str) and isinstance(value, str):
            mapping.setdefault(name.lower(), value)
    return mapping


def _received_at(headers: dict[str, str], message: dict[str, Any]) -> datetime:
    """The ``Date`` header when it parses; Gmail's ``internalDate`` otherwise.

    Always timezone-aware. A header whose zone is ``-0000`` (RFC 5322: the time
    is UTC, the sender's local zone is unknown) parses to a *naive* datetime,
    and one naive value among aware ones made the poll's oldest-first sort raise
    ``TypeError`` on every cycle — freezing the whole mailbox. It is read as the
    UTC it states.
    """
    raw_date = headers.get("date")
    if raw_date:
        try:
            parsed = parsedate_to_datetime(raw_date)
        except (TypeError, ValueError):
            pass
        else:
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    internal = message.get("internalDate")
    if isinstance(internal, str) and internal.isdigit():
        return datetime.fromtimestamp(int(internal) / 1000, tz=UTC)
    raise ContractViolation("Gmail message carries no parseable date")


def parse_gmail_message(message: dict[str, Any]) -> RawEmail:
    """One ``messages.get(format=full)`` response body → ``RawEmail``.

    The RFC 5322 ``Message-ID`` is the canonical id (it is what
    ``in_reply_to``/``references`` chains point at); Gmail's own id fills in
    only when a message somehow lacks one.
    """
    payload = message.get("payload")
    if not isinstance(payload, dict):
        raise ContractViolation("Gmail message has no payload")

    headers = _header_map(payload)

    # `parseaddr` is lenient, so validate the extracted bare addr-spec before
    # it can enter a request or become an outbound recipient.
    parsed_from = parseaddr(headers.get("from", ""))[1]
    try:
        from_address = validate_email_address(parsed_from)
    except ValueError:
        raise ContractViolation("Gmail message has no parseable From address") from None

    gmail_id = message.get("id")
    message_id = headers.get("message-id") or (gmail_id if isinstance(gmail_id, str) else None)
    if not message_id:
        raise ContractViolation("Gmail message has neither a Message-ID header nor an id")

    references = tuple(headers["references"].split()) if headers.get("references") else ()

    return RawEmail(
        message_id=message_id,
        from_address=from_address,
        subject=headers.get("subject", ""),
        body_text=_extract_body_text(payload),
        received_at=_received_at(headers, message),
        in_reply_to=headers.get("in-reply-to") or None,
        references=references,
    )


def _ref_id(ref: object) -> str:
    """The message id from one ``messages.list`` entry, validated. A malformed
    entry is a broken response, not something to skip past silently."""
    gmail_id = ref.get("id") if isinstance(ref, dict) else None
    if not isinstance(gmail_id, str) or not _GMAIL_ID.match(gmail_id):
        raise ContractViolation("Gmail messages.list entry has no usable id")
    return gmail_id


@dataclass(frozen=True)
class GmailMessageMetadata:
    """Provider-side identifiers for one ingested message. Adapter metadata,
    deliberately not a ``RawEmail`` field (Phase 10.2 discovery, §F)."""

    gmail_id: str
    thread_id: str | None
    internal_at: datetime | None = None


class GmailEmailSource:
    """An ``EmailSource`` over one narrowly scoped slice of one test mailbox.

    Safety posture for the first real test:

    - refuses to run unless the authorized account is exactly the configured
      test address (a token for any other mailbox is rejected);
    - reads only what ``query`` matches (default ``in:inbox``), at most
      ``max_results`` messages (default 1) — never the whole mailbox;
    - skips sent-only and draft messages defensively, on top of the query;
    - retrieves; it cannot send, modify, or delete (GET-only transport, and
      the requested OAuth scope is ``gmail.readonly``).
    """

    def __init__(
        self,
        transport: GmailTransport,
        *,
        mailbox_address: str,
        employee_review_addresses: Mapping[str, str] | None = None,
        recovery_trial: tuple[str, str] | None = None,
        query: str = "in:inbox",
        max_results: int = 1,
        overlap_seconds: float = 0.0,
        is_internal: Callable[[RawEmail], bool] | None = None,
        sent_by_us: Callable[[], Collection[str]] | None = None,
        seen: Callable[[str], bool] | None = None,
        get_budget: int | None = None,
        quarantined_ids: frozenset[str] | None = None,
        terminal_skips: Mapping[str, tuple[str, datetime | None, datetime]] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if not mailbox_address:
            raise PermanentFailure(
                "No Gmail test mailbox configured. Set TRANSLOG_GMAIL__TEST_ADDRESS."
            )
        self._transport = transport
        self._mailbox_address = mailbox_address
        self._employee_review_addresses = {
            address.strip().casefold(): signer.strip().casefold()
            for address, signer in (employee_review_addresses or {}).items()
            if address.strip() and signer.strip()
        }
        self._recovery_trial = recovery_trial
        self._query = query
        self._max_results = max_results
        self._overlap_seconds = max(0.0, overlap_seconds)
        self._is_internal = is_internal
        self._sent_by_us_ids = sent_by_us
        # Whether a client message has already been handled (durably committed
        # or handled earlier in this run). Asked as a callable, like sent_by_us,
        # because the set grows as the poll progresses. On the date-bounded
        # operations read it lets an already-handled message be skipped without
        # spending the per-poll client budget, so an old unresolved draft that
        # pins the watermark cannot indefinitely starve newer mail behind it.
        self._seen = seen
        self._get_budget: int | None = get_budget
        # Gmail ids that failed to parse in a previous session, loaded from
        # the durable quarantine store. Skipped pre-get (like _unparseable)
        # so they never re-spend the per-poll budget on restart.
        self._quarantined_ids: frozenset[str] = quarantined_ids or frozenset()
        self.mailbox_revision: str | None = None
        self._metadata: dict[str, GmailMessageMetadata] = {}
        # Gmail ids whose full message could not be parsed into a RawEmail this
        # session (a ContractViolation from parse_gmail_message — e.g. a message
        # with no readable text part). Quarantined here so one malformed message
        # cannot abort the whole account poll: it is skipped before re-fetching
        # on the operations path, the fetch loop moves on to newer mail, and the
        # watermark advances past it once newer mail is processed. In-memory and
        # per-source by design — a restart re-derives it (one re-parse, then
        # re-quarantine), and a message that stays in the query window is only
        # re-fetched until the watermark clears it.
        self._unparseable: set[str] = set()
        # Attachment and auto-reply facts for messages returned by the latest
        # fetch, keyed by RFC Message-ID (M2-A). Never persisted.
        self._facts: dict[str, InboundFacts] = {}
        # internalDate timestamp for each quarantined id, used by _fetch_since
        # to compute last_quarantine_hold so _advance_watermark can keep the
        # watermark behind a parse-failed message across service restarts.
        self._unparseable_timestamps: dict[str, datetime] = {}
        # Gmail id -> the Message-ID its full download carried, remembered only
        # so an already-handled message need not be downloaded again on every
        # poll (each download spends Gmail quota). Purely an optimisation and
        # never the source of truth: a hit may skip only when `seen` confirms
        # that Message-ID *now*; a miss, or a hit `seen` does not confirm, takes
        # the full-download path exactly as before. In memory, per source (so
        # per account), never persisted — a restart simply downloads once.
        self._message_id_by_gmail_id: dict[str, str] = {}
        # Terminal decisions for this source and query. Keep them while Gmail
        # still lists the id, even if a pending draft holds the replay window.
        self._skipped_by_gmail_id: dict[str, str] = {}
        self._examined_at_by_gmail_id: dict[str, datetime] = {}
        self._skipped_first_seen: dict[str, datetime] = {}
        for gmail_id, (reason, internal_at, first_seen) in (terminal_skips or {}).items():
            if reason in {"internal", "outbound", "sent_by_us"}:
                if len(self._skipped_by_gmail_id) >= MAX_TERMINAL_SKIP_RECORDS:
                    raise ContractViolation("Persisted terminal Gmail skip state exceeds its cap")
                self._skipped_by_gmail_id[gmail_id] = reason
                self._skipped_first_seen[gmail_id] = first_seen
                if internal_at is not None:
                    self._examined_at_by_gmail_id[gmail_id] = internal_at
        self._vanished_until: dict[str, float] = {}
        self.last_scan_incomplete = False
        self.last_pages = 0
        self.last_gets = 0
        self.last_listed = 0
        self.last_skips: dict[str, int] = {}
        self.last_checkpoint_unsafe = False
        # When Gmail last refused this mailbox for quota, reads pause until this
        # monotonic instant rather than retrying every poll. Per source, so one
        # mailbox's hold never pauses another.
        self._monotonic = monotonic
        self._quota_hold_until: float | None = None
        # Per-poll state: reset at the top of every ``_fetch_since`` call and
        # read by the caller (``_advance_watermark``) to decide how far to move
        # the checkpoint.
        self.last_examined_ceiling: datetime | None = None
        self.last_budget_exhausted: bool = False
        # True only when window subdivision itself could not fully drain a
        # sub-window (1-second dense-timestamp edge case; practically impossible
        # in real inboxes).  When False after a successful subdivision the outer
        # _advance_watermark truncation guard does NOT fire — subdivision is the
        # normal path, not a failure signal.
        self.last_list_truncated: bool = False

    def close(self) -> None:
        """Release the transport's pooled connection, if it has one.

        Duck-typed rather than declared on `GmailTransport`: that protocol describes
        one operation, and widening it to a lifecycle would oblige every test
        double and fixture in the suite to grow a method none of them need.
        """
        closer = getattr(self._transport, "close", None)
        if callable(closer):
            closer()

    def provider_metadata(self, message_id: str) -> GmailMessageMetadata | None:
        """Gmail's own ids for a message this source returned, if any."""
        return self._metadata.get(message_id)

    def read_original(self, message_id: str) -> OriginalMessage:
        """One message, found by its RFC Message-ID in this mailbox, for a reviewer to read.

        Read-only by construction: three ``GET``s (profile, list, get) and nothing else. It does not
        touch the intake state: no skip record, watermark, examined ceiling, GET budget, metadata
        map or fact cache, and it does not go through ``_ingest``. The account must be the
        configured mailbox, exactly one message must match, and that message's own Message-ID header
        must equal the one asked for; otherwise the answer is "unavailable", never a guess.
        """
        search_url = gmail_search_url(self._mailbox_address, message_id)
        if not is_searchable_message_id(message_id):
            return OriginalMessage.unavailable("no_message_id")
        started = self._monotonic()

        def out_of_time() -> bool:
            return self._monotonic() - started > ORIGINAL_LOOKUP_SECONDS

        try:
            profile = self._transport.get_json("profile")
            actual = profile.get("emailAddress")
            if (
                not isinstance(actual, str)
                or actual.strip().lower() != self._mailbox_address.lower()
            ):
                return OriginalMessage.unavailable("mailbox_mismatch", search_url=search_url)
            if out_of_time():
                return OriginalMessage.unavailable("gmail_unavailable", search_url=search_url)
            found = self._transport.get_json(
                "messages", {"q": f"rfc822msgid:{message_id[1:-1]}", "maxResults": "2"}
            )
            matches = found.get("messages", [])
            if not isinstance(matches, list) or found.get("nextPageToken") or len(matches) > 1:
                return OriginalMessage.unavailable("ambiguous", search_url=search_url)
            if not matches:
                return OriginalMessage.unavailable("not_found", search_url=search_url)
            gmail_id = _ref_id(matches[0])
            if out_of_time():
                return OriginalMessage.unavailable("gmail_unavailable", search_url=search_url)
            full = self._transport.get_json(f"messages/{gmail_id}", {"format": "full"})
        except _NotFound:
            return OriginalMessage.unavailable("not_found", search_url=search_url)
        except _Unauthorized:
            return OriginalMessage.unavailable("auth", search_url=search_url)
        except ContractViolation:
            return OriginalMessage.unavailable("unreadable", search_url=search_url)
        except (TransientFailure, PermanentFailure):
            return OriginalMessage.unavailable("gmail_unavailable", search_url=search_url)
        payload = full.get("payload")
        if not isinstance(payload, dict):
            return OriginalMessage.unavailable("unreadable", search_url=search_url)
        try:
            identity = _header_map(payload).get("message-id", "")
            parsed = parse_gmail_message(full)
        except ContractViolation:
            return OriginalMessage.unavailable("unreadable", search_url=search_url)
        if identity.strip().casefold() != message_id.casefold():
            # Gmail's search is not exact on every character: only the message asked for counts.
            return OriginalMessage.unavailable("not_found", search_url=search_url)
        body = parsed.body_text
        return OriginalMessage(
            found=True,
            from_address=parsed.from_address,
            subject=parsed.subject,
            received_at=parsed.received_at,
            body_text=body[:BODY_LIMIT_CHARS],
            body_truncated=len(body) > BODY_LIMIT_CHARS,
            attachments=tuple(
                safe_filename(name)
                for part in _attachment_parts(payload)
                if isinstance(name := part.get("filename"), str)
            ),
            gmail_url=gmail_message_url(self._mailbox_address, gmail_id),
            gmail_search_url=search_url,
        )

    def enquiry_thread(self, message_id: str) -> str | None:
        metadata = self.provider_metadata(message_id)
        if metadata and metadata.thread_id:
            return metadata.thread_id
        # Restored requests have the original RFC Message-ID but no Gmail ID.
        if not re.fullmatch(r"<[^<>\s]+>", message_id):
            return None
        result = self._transport.get_json(
            "messages", {"q": f"rfc822msgid:{message_id[1:-1]}", "maxResults": "2"}
        )
        matches = result.get("messages", [])
        if len(matches) != 1 or result.get("nextPageToken"):
            return None
        thread_id = matches[0].get("threadId")
        if not isinstance(thread_id, str) or not _GMAIL_ID.fullmatch(thread_id):
            return None
        self._metadata[message_id] = GmailMessageMetadata(_ref_id(matches[0]), thread_id)
        return thread_id

    def find_sent_reply_in_thread(
        self,
        thread_id: str,
        after_timestamp: float,
        *,
        before_timestamp: float | None = None,
        original: str,
        client: str,
        request_id: str,
        threads: tuple[Thread, ...],
    ) -> str | None:
        """Return the newest matched reply text, or None when no reply qualifies."""
        if not _GMAIL_ID.fullmatch(thread_id):
            return None
        try:
            data = self._transport.get_json(f"threads/{thread_id}", {"format": "metadata"})
        except _NotFound:
            return None
        messages = data.get("messages", [])
        origin_times = []
        candidates = []
        for msg in messages:
            stamp = msg.get("internalDate", "")
            if not isinstance(stamp, str) or not stamp.isdecimal():
                continue
            headers = _header_map(msg.get("payload", {}))
            labels = msg.get("labelIds", [])
            if headers.get("message-id") == original and "SENT" not in labels:
                origin_times.append(int(stamp))
            if (
                "SENT" not in labels
                or "DRAFT" in labels
                or "x-translog-request-id" in headers
                or self._sent_by_us(msg.get("id", ""))
            ):
                continue
            recipients = getaddresses([headers.get("to", ""), headers.get("cc", "")])
            if client.casefold() not in {addr.casefold() for _, addr in recipients}:
                continue
            owner = HeaderChainCorrelation().correlate_headers(
                headers.get("in-reply-to"), tuple(headers.get("references", "").split()), threads
            )
            if owner == request_id:
                candidates.append((int(stamp), _ref_id(msg)))
        if len(origin_times) != 1:
            return None
        cutoff = max(origin_times[0], after_timestamp * 1000)
        matches = [
            (ts, mid)
            for ts, mid in candidates
            if ts > cutoff and (before_timestamp is None or ts <= before_timestamp * 1000)
        ]
        if not matches:
            return None
        _, latest = max(matches)
        try:
            full = self._transport.get_json(f"messages/{latest}", {"format": "full"})
        except _NotFound:
            return None
        try:
            return _extract_body_text(full["payload"])
        except ContractViolation:
            return ""  # Confirmed sent mail, e.g. an attachment without a text part.

    def review_conversation(
        self,
        thread_id: str,
        *,
        original: str,
        client: str,
        request_id: str,
        threads: tuple[Thread, ...],
    ) -> str | None:
        from translog_quote.domain.conversation.employee_response import (
            blocks_automatic_delivery,
            incomplete_history_note,
            is_quote_text,
            review_response,
            unverified_colleague_note,
        )

        if not _GMAIL_ID.fullmatch(thread_id):
            return None
        try:
            data = self._transport.get_json(f"threads/{thread_id}", {"format": "full"})
        except _NotFound:
            return None
        messages = []
        for msg in data.get("messages", []):
            stamp = msg.get("internalDate", "")
            if isinstance(stamp, str) and stamp.isdecimal():
                messages.append((int(stamp), msg, _header_map(msg.get("payload", {}))))
        anchors = [
            stamp
            for stamp, msg, headers in messages
            if headers.get("message-id") == original
            and "SENT" not in msg.get("labelIds", [])
            and parseaddr(headers.get("from", ""))[1].casefold() == client.casefold()
        ]
        if len(anchors) != 1:
            # The original is missing from, or repeated in, its conversation:
            # earlier replies cannot be checked. Uncertainty, said out loud.
            return incomplete_history_note() if messages else None
        conversation: list[tuple[bool, str]] = []
        unverified_quote = False
        policy = HeaderChainCorrelation()
        scoped = threads
        for stamp, msg, headers in sorted(messages, key=lambda entry: entry[0]):
            labels = msg.get("labelIds", [])
            if (
                stamp <= anchors[0]
                or "DRAFT" in labels
                or "x-translog-request-id" in headers
                or self._sent_by_us(msg.get("id", ""))
            ):
                continue
            sender = parseaddr(headers.get("from", ""))[1].casefold()
            recipients = {
                a.casefold()
                for _, a in getaddresses([headers.get("to", ""), headers.get("cc", "")])
            }
            employee = "SENT" in labels or self._verified_employee_inbox(sender, headers, labels)
            colleague_claim = (
                not employee
                and sender in self._employee_review_addresses
                and client.casefold() in recipients
            )
            if colleague_claim:
                # A registered colleague address whose authentication is missing
                # or failed. Not evidence of a quotation, and not ignorable
                # either: a price from it holds automatic delivery for a person.
                if (
                    policy.correlate_headers(
                        headers.get("in-reply-to"),
                        tuple(headers.get("references", "").split()),
                        scoped,
                    )
                    == request_id
                ):
                    with contextlib.suppress(ContractViolation):
                        unverified_quote |= is_quote_text(_extract_body_text(msg["payload"]))
                continue
            if (employee and client.casefold() not in recipients) or (
                not employee and sender != client.casefold()
            ):
                continue
            if (
                policy.correlate_headers(
                    headers.get("in-reply-to"), tuple(headers.get("references", "").split()), scoped
                )
                != request_id
            ):
                continue
            mid = headers.get("message-id")
            if mid and not any(mid in t.message_ids for t in scoped):
                scoped = tuple(
                    t.model_copy(update={"message_ids": (*t.message_ids, mid)})
                    if t.request_id == request_id
                    else t
                    for t in scoped
                )
            try:
                body = _extract_body_text(msg["payload"])
            except ContractViolation:
                body = ""
            conversation.append((employee, body))
        note = review_response(conversation)
        if unverified_quote and not (note and blocks_automatic_delivery((note,))):
            return unverified_colleague_note()
        return note

    def conversation_messages(
        self, thread_id: str, *, anchor: str, client: str, budget: int
    ) -> MailboxConversation:
        """Read-only facts for the outcome engine (plan §7.2, M3).

        The anchor's thread at ``format=full``, then **our own Sent messages to
        the customer after the anchor in other threads** (one bounded
        ``messages.list``, at most ``budget`` further GETs), so a quotation sent
        under a new subject is still seen (G18). Nothing here decides which
        message belongs to the enquiry: the pipeline applies header correlation.
        A budget-limited, paged-out or missing read sets ``truncated``.
        """
        if not _GMAIL_ID.fullmatch(thread_id):
            return MailboxConversation(truncated=True)
        try:
            data = self._transport.get_json(f"threads/{thread_id}", {"format": "full"})
        except _NotFound:
            return MailboxConversation(anchor_thread=thread_id, truncated=True)
        raw = [m for m in data.get("messages", []) if isinstance(m, dict)]
        truncated = False
        seen = {str(m.get("id", "")) for m in raw}
        anchor_ms = next(
            (
                int(m["internalDate"])
                for m in raw
                if str(m.get("internalDate", "")).isdecimal()
                and _header_map(m.get("payload", {})).get("message-id") == anchor
            ),
            None,
        )
        address = client.strip().casefold()
        sent_after: int | None = None
        listed_ids: tuple[str, ...] = ()
        if anchor_ms is not None and validate_email_address(address) and budget > 0:
            sent_after = anchor_ms // 1000 - 1
            query = f"in:sent {{to:{address} cc:{address}}} after:{sent_after}"
            try:
                listed = self._transport.get_json(
                    "messages", {"q": query, "maxResults": str(budget)}
                )
            except _NotFound:
                listed = {}
                truncated = True
            ids = [
                ref
                for entry in listed.get("messages", [])
                if (ref := _ref_id(entry)) and _GMAIL_ID.fullmatch(ref) and ref not in seen
            ]
            listed_ids = tuple(
                ref
                for entry in listed.get("messages", [])
                if (ref := _ref_id(entry)) and _GMAIL_ID.fullmatch(ref)
            )
            if listed.get("nextPageToken"):
                truncated = True
            for ref in ids[:budget]:
                try:
                    raw.append(self._transport.get_json(f"messages/{ref}", {"format": "full"}))
                except _NotFound:
                    truncated = True
            if len(ids) > budget:
                truncated = True
        messages = tuple(message for m in raw if (message := self._mailbox_message(m)) is not None)
        return MailboxConversation(
            messages=tuple(sorted(messages, key=lambda m: (m.sent_at is None, m.sent_at))),
            anchor_thread=thread_id,
            truncated=truncated,
            history_id=str(data.get("historyId", "")),
            sent_after=sent_after,
            sent_ids=listed_ids,
        )

    def conversation_probe(
        self, thread_id: str, *, client: str, after: int, budget: int
    ) -> ConversationProbe:
        """Has the conversation moved since the last full read (§14.2)? One
        ``threads.get?format=minimal`` for the anchor thread's ``historyId``
        and the same Sent search as :meth:`conversation_messages`, ids only.
        Anything unexpected is reported as truncated, which forces a full read."""
        address = client.strip().casefold()
        if not _GMAIL_ID.fullmatch(thread_id) or not validate_email_address(address):
            return ConversationProbe(truncated=True)
        try:
            data = self._transport.get_json(f"threads/{thread_id}", {"format": "minimal"})
            listed = self._transport.get_json(
                "messages",
                {
                    "q": f"in:sent {{to:{address} cc:{address}}} after:{after}",
                    "maxResults": str(budget),
                },
            )
        except _NotFound:
            return ConversationProbe(truncated=True)
        ids = tuple(
            ref
            for entry in listed.get("messages", [])
            if (ref := _ref_id(entry)) and _GMAIL_ID.fullmatch(ref)
        )
        return ConversationProbe(
            history_id=str(data.get("historyId", "")),
            sent_ids=ids,
            truncated=bool(listed.get("nextPageToken")) or not data.get("historyId"),
        )

    def history_changes(
        self, start_history_id: str, *, max_pages: int = 3
    ) -> HistoryChanges | None:
        """Prototype change feed (§14.2, decided in M4): messages added since
        ``start_history_id`` across the mailbox, from ``users.history.list``.
        ``None`` when Gmail no longer holds that history (404): the caller
        falls back to the bounded per-thread check. Read-only."""
        if not start_history_id.isdecimal():
            return None
        added: list[str] = []
        latest = start_history_id
        token = ""
        for _ in range(max_pages):
            params = {"startHistoryId": start_history_id, "historyTypes": "messageAdded"}
            if token:
                params["pageToken"] = token
            try:
                page = self._transport.get_json("history", params)
            except _NotFound:
                return None
            for entry in page.get("history", []):
                for item in entry.get("messagesAdded", []) if isinstance(entry, dict) else []:
                    ref = _ref_id(item.get("message") if isinstance(item, dict) else None)
                    if ref and _GMAIL_ID.fullmatch(ref) and ref not in added:
                        added.append(ref)
            latest = str(page.get("historyId", latest))
            token = str(page.get("nextPageToken", ""))
            if not token:
                return HistoryChanges(history_id=latest, added=tuple(added))
        return HistoryChanges(history_id=latest, added=tuple(added), truncated=True)

    def _mailbox_message(self, msg: dict[str, Any]) -> MailboxMessage | None:
        stamp = msg.get("internalDate", "")
        payload = msg.get("payload")
        if not isinstance(stamp, str) or not stamp.isdecimal() or not isinstance(payload, dict):
            return None
        try:
            headers = _header_map(payload)
        except ContractViolation:
            return None
        try:
            body, unreadable = _extract_body_text(payload), False
        except ContractViolation:
            body, unreadable = "", True
        names: list[str] = []
        kinds: list[str] = []
        for part in _attachment_parts(payload):
            filename = part.get("filename")
            names.append(safe_filename(filename if isinstance(filename, str) else ""))
            kinds.append(str(part.get("mimeType", "")).lower()[:80])
        labels = msg.get("labelIds")
        gmail_id = str(msg.get("id", ""))
        return MailboxMessage(
            message_id=headers.get("message-id", ""),
            gmail_id=gmail_id,
            provider_thread=str(msg.get("threadId", "")),
            labels=tuple(str(x) for x in labels) if isinstance(labels, list) else (),
            sender=parseaddr(headers.get("from", ""))[1].casefold(),
            to=tuple(a.casefold() for _, a in getaddresses([headers.get("to", "")]) if a),
            cc=tuple(a.casefold() for _, a in getaddresses([headers.get("cc", "")]) if a),
            sent_at=datetime.fromtimestamp(int(stamp) / 1000, tz=UTC),
            in_reply_to=headers.get("in-reply-to") or None,
            references=tuple(headers.get("references", "").split()),
            authentication_results=headers.get("authentication-results", ""),
            desk_header="x-translog-request-id" in headers,
            in_sent_ledger=self._sent_by_us(gmail_id),
            body_text=body,
            body_unreadable=unreadable,
            attachment_names=tuple(names),
            attachment_kinds=tuple(kinds),
        )

    def _verified_employee_inbox(
        self, sender: str, headers: dict[str, str], labels: list[str]
    ) -> bool:
        if "INBOX" not in labels or sender not in self._employee_review_addresses:
            return False
        authentication = headers.get("authentication-results", "")
        if not authentication.casefold().startswith("mx.google.com;"):
            return False
        domain = re.escape(sender.rpartition("@")[2])
        signer = re.escape(self._employee_review_addresses[sender])
        return bool(
            re.search(
                rf"\bdmarc=pass\b[^;]*\bheader\.from={domain}(?:[;\s]|$)",
                authentication,
                re.I,
            )
            or re.search(
                rf"\bdkim=pass\b[^;]*\bheader\.i=[^@;\s]*@{signer}(?:[;\s]|$)",
                authentication,
                re.I,
            )
        )

    def fetch_new(self, *, since: datetime | None = None) -> tuple[RawEmail, ...]:
        """Inbound client messages to consider.

        ``since is None`` keeps the original behaviour: one ``messages.list``
        page, newest-first, at most ``max_results`` messages — what
        demonstration mode and the one-message tests expect.

        ``since`` set is the operations path: read ``<query> after:<since -
        overlap>``, page the id list to the end (ids only, cheap), then fully
        fetch **oldest-first** up to ``max_results`` *client* messages. A window
        holding more than the budget is drained across successive polls; a
        restart resumes from the persisted watermark, so mail that arrived
        during a deploy is read exactly once (the durable already-processed
        check upstream drops anything the overlap re-lists).

        After Gmail refuses this mailbox for quota, reads pause for
        ``QUOTA_HOLD_SECONDS`` (or Gmail's longer ``Retry-After``): each call in
        that window raises ``GmailQuotaExceeded`` without contacting Gmail."""
        if self._quota_hold_until is not None:
            remaining = self._quota_hold_until - self._monotonic()
            if remaining > 0:
                raise GmailQuotaExceeded(
                    "Gmail API quota/rate limit exceeded; reads from this mailbox are "
                    f"paused for another {remaining:.0f}s"
                )
            self._quota_hold_until = None
        try:
            self._verify_mailbox()
            self._facts.clear()
            if since is None:
                return self._fetch_newest_slice()
            return self._fetch_since(since)
        except GmailQuotaExceeded as exc:
            hold = min(max(QUOTA_HOLD_SECONDS, exc.retry_after or 0.0), QUOTA_HOLD_MAX_SECONDS)
            self._quota_hold_until = self._monotonic() + hold
            _log.warning("%s; reads from this mailbox are paused for %.0fs", exc, hold)
            raise

    def _fetch_newest_slice(self) -> tuple[RawEmail, ...]:
        """The original single-page, newest-first read."""
        listing = self._transport.get_json(
            "messages", {"q": self._query, "maxResults": str(self._max_results)}
        )
        refs = listing.get("messages")
        if refs is None:
            return ()  # an empty mailbox slice lists no "messages" key at all
        if not isinstance(refs, list):
            raise ContractViolation("Gmail messages.list response is malformed")

        emails: list[RawEmail] = []
        for ref in refs[: self._max_results]:
            gmail_id = _ref_id(ref)
            self._ingest(gmail_id, emails)
        return tuple(emails)

    def _fetch_since(self, since: datetime) -> tuple[RawEmail, ...]:
        """The date-bounded, paginated, oldest-first operations read.

        Uses epoch-second ``after:``/``before:`` window subdivision to fully
        drain backlogs exceeding ``_LIST_ID_CAP``, processing oldest-first
        across sub-windows.  The get budget accumulates across all sub-windows
        so the per-minute quota ceiling is respected for the whole poll.

        Worst-case quota per poll (N = 50 get budget, 10 k-message backlog):
          - Subdivision list pages: ~log2(10000/2000)×2×20 ≈ 120 pages × 5
            units = 600 units
          - Successful sub-window pages: 10000/100 = 100 pages × 5 = 500 units
          - Gets: 50 × 60 = 3000 units
          - Total: ≈ 4100 units << 6000 units/min/user limit
        """
        # Reset per-poll state so a mid-drain 403 from a previous aborted poll
        # never bleeds into this one's advance-watermark decision.
        self.last_examined_ceiling = None
        self.last_budget_exhausted = False
        self.last_list_truncated = False
        self.last_checkpoint_unsafe = False
        self.last_scan_incomplete = False
        self.last_pages = self.last_gets = self.last_listed = 0
        self.last_skips = {}

        cutoff = since - timedelta(seconds=self._overlap_seconds)
        # Keep the boundary second even when the configured overlap is zero.
        after_epoch = max(0, int(cutoff.timestamp()) - 1)
        # Freeze the search horizon before the first page. New arrivals belong
        # to the next poll instead of shifting offsets in this listing.
        before_epoch = int(datetime.now(UTC).timestamp())

        # Exclude two categories of mail at the list stage so they never spend
        # the get budget: (1) self-addressed mail — FROM the mailbox address TO
        # itself (e.g. admin/test emails). Mail forwarded BY a Translog operator
        # to the desk arrives FROM the operator's address, not the desk address,
        # so this exclusion does not suppress legitimate forwarded enquiries.
        # (2) approval/review mail identified by its ``[TRANSLOG INTERNAL]``
        # subject prefix — Gmail does substring matching, so this also catches
        # ``Re: [TRANSLOG INTERNAL] …`` replies from the approver.  The
        # post-download ``_is_internal`` check remains as a belt-and-braces
        # safety net for any mail that slips through (e.g. company-domain mail
        # without that subject prefix).
        base_query = f'{self._query} -from:{self._mailbox_address} -subject:"[TRANSLOG INTERNAL]"'

        # Collect all ids for the full window, oldest-first, subdividing
        # automatically when any sub-window exceeds _LIST_ID_CAP.
        ids = self._collect_window_ids(base_query, after_epoch, before_epoch=before_epoch)

        # Forget memo entries that have left the window, so the cache stays bounded.
        listed = set(ids)
        self.last_listed = len(listed)
        if not self.last_list_truncated:
            expiry = datetime.now(UTC) - timedelta(days=30)
            retained = {
                gid
                for gid in listed
                if self._skipped_first_seen.get(gid, datetime.max.replace(tzinfo=UTC)) >= expiry
            }
            self._message_id_by_gmail_id = {
                gid: mid for gid, mid in self._message_id_by_gmail_id.items() if gid in listed
            }
            self._skipped_by_gmail_id = {
                gid: reason for gid, reason in self._skipped_by_gmail_id.items() if gid in retained
            }
            self._skipped_first_seen = {
                gid: at for gid, at in self._skipped_first_seen.items() if gid in retained
            }
            self._metadata = {
                mid: meta for mid, meta in self._metadata.items() if meta.gmail_id in listed
            }
            self._examined_at_by_gmail_id = {
                gid: at for gid, at in self._examined_at_by_gmail_id.items() if gid in listed
            }
            self._vanished_until = {
                gid: until for gid, until in self._vanished_until.items() if gid in listed
            }

        emails: list[RawEmail] = []
        trial_id = None
        if self._recovery_trial is not None:
            selected, digest = self._recovery_trial
            if selected in listed and self._ingest(
                selected, emails, skip_seen=True, expected_digest=digest
            ):
                self.last_gets += 1
                if emails:
                    trial_id = selected
                    # Reading out of order proves nothing about the unread prefix.
                    self.last_checkpoint_unsafe = True
        # Catching up is oldest-first, so the checkpoint can advance safely. That alone
        # would leave the newest mail waiting behind a long replay, so a slice of each
        # poll is reserved for the newest ids. Reading them out of order proves nothing
        # about the unread prefix, so the checkpoint is held (never advanced) when it ran.
        # Only a poll big enough to share (production: 50 gets, 5 emails) reserves.
        reserve_emails = 1 if self._max_results >= _FAIRNESS_MIN_RESULTS else 0
        reserve_gets = (
            self._get_budget // 5
            if self._get_budget is not None and self._get_budget >= _FAIRNESS_MIN_GETS
            else 0
        )
        reached = 0
        for position, gmail_id in enumerate(ids):
            if gmail_id == trial_id:
                reached = position + 1
                continue
            if len(emails) >= self._max_results - reserve_emails:
                self.last_scan_incomplete = True
                break
            if self._get_budget is not None and self.last_gets >= self._get_budget - reserve_gets:
                self.last_budget_exhausted = True
                self.last_scan_incomplete = True
                break
            reached = position + 1
            if self._ingest(gmail_id, emails, skip_seen=True):
                self.last_gets += 1
        if self.last_scan_incomplete and (reserve_emails or reserve_gets):
            self._read_newest(ids[reached:], trial_id, emails)
        return tuple(emails)

    def _read_newest(
        self, unread: Sequence[str], trial_id: str | None, emails: list[RawEmail]
    ) -> None:
        """Spend the reserved slice of the poll on the newest unread ids."""
        read_any = False
        for gmail_id in reversed(unread):
            if gmail_id == trial_id:
                continue
            if len(emails) >= self._max_results:
                break
            if self._get_budget is not None and self.last_gets >= self._get_budget:
                self.last_budget_exhausted = True
                break
            if self._ingest(gmail_id, emails, skip_seen=True):
                self.last_gets += 1
                read_any = True
        if read_any:
            self.last_checkpoint_unsafe = True

    def _list_ids(self, query: str) -> tuple[list[str], bool]:
        return self._list_pages(query, _LIST_ID_CAP)

    def _list_pages(self, query: str, cap: int) -> tuple[list[str], bool]:
        """Follow the provider's tokens, including empty pages, within a fixed window."""
        ids: dict[str, None] = {}
        tokens: set[str] = set()
        page_token: str | None = None
        page_cap = max(64, 4 * ((cap + _LIST_PAGE_SIZE - 1) // _LIST_PAGE_SIZE))
        for _ in range(page_cap):
            params = {"q": query, "maxResults": str(_LIST_PAGE_SIZE)}
            if page_token:
                params["pageToken"] = page_token
            self.last_pages += 1
            listing = self._transport.get_json("messages", params)
            refs = listing.get("messages", [])
            if not isinstance(refs, list):
                raise ContractViolation("Gmail messages.list response is malformed")
            ids.update(dict.fromkeys(_ref_id(ref) for ref in refs))
            token = listing.get("nextPageToken")
            if token is None or token == "":
                return list(ids), False
            if not isinstance(token, str) or token in tokens:
                raise ContractViolation(
                    "Gmail messages.list returned an invalid or repeated page token"
                )
            if len(ids) >= cap:
                return list(ids), True
            tokens.add(token)
            page_token = token
        return list(ids), True

    def _collect_window_ids(
        self,
        base_query: str,
        after_epoch: int,
        *,
        before_epoch: int,
        depth: int = 0,
        _parent_count: int | None = None,
    ) -> list[str]:
        """Collect Gmail ids for [after_epoch, before_epoch), oldest-first.

        Subdivides the window recursively when ``_list_ids`` returns truncated,
        so a backlog of any size can be fully drained across sub-windows within
        a single poll.  ``self.last_list_truncated`` is set True only when a
        1-second-wide dense window still exceeds ``_DENSE_PAGE_CAP`` — the
        practically-impossible case of thousands of messages in one second.

        Adjacent sub-windows overlap by 1 second at the split point; the
        existing ``_message_id_by_gmail_id``/``_unparseable`` dedup absorbs
        any duplicate from that boundary.

        Progress guard: if ``before:`` filtering is not honoured (child returns
        as many items as the parent), bail immediately to the dense fallback
        rather than recursing to depth 24, which would re-create the quota
        burst being fixed.
        """
        query = f"{base_query} after:{after_epoch} before:{before_epoch}"
        ids, truncated = self._list_ids(query)

        if not truncated:
            ids.reverse()  # Gmail returns newest-first; we want oldest-first.
            return ids

        window_width = before_epoch - after_epoch
        # Bail to dense fallback when:
        #  - window is ≤1 second (can't split further), or
        #  - depth limit reached, or
        #  - child count >= parent count (before: not honoured → no progress).
        no_progress = _parent_count is not None and len(ids) >= _parent_count
        if window_width <= 1 or depth >= _MAX_SUBDIVISION_DEPTH or no_progress:
            # Dense-timestamp fallback: page beyond _LIST_ID_CAP, still
            # newest-first; mark truncated only if the extended cap is also hit.
            all_ids = self._list_ids_dense(base_query, after_epoch, before_epoch)
            all_ids.reverse()
            return all_ids

        mid_epoch = after_epoch + window_width // 2
        child_count = len(ids)  # pass to children to detect before: being ignored
        # 1-second overlap at the boundary: older half covers up to mid_epoch
        # (inclusive) and newer half starts at mid_epoch (inclusive), so a
        # message whose internalDate lands exactly on the boundary appears in
        # both halves and the dedup below removes the duplicate.
        older = self._collect_window_ids(
            base_query,
            after_epoch,
            before_epoch=mid_epoch + 1,
            depth=depth + 1,
            _parent_count=child_count,
        )
        older_set = set(older)
        newer = self._collect_window_ids(
            base_query,
            mid_epoch,
            before_epoch=before_epoch,
            depth=depth + 1,
            _parent_count=child_count,
        )
        return older + [gid for gid in newer if gid not in older_set]

    def _list_ids_dense(self, base_query: str, after_epoch: int, before_epoch: int) -> list[str]:
        """Page through ALL ids in a dense ≤1-second window, up to ``_DENSE_PAGE_CAP``.

        Returns newest-first, like ``_list_ids``.  Used only when binary
        subdivision cannot narrow the window further — a genuinely degenerate
        edge case in real inboxes.
        """
        query = f"{base_query} after:{after_epoch} before:{before_epoch}"
        ids, incomplete = self._list_pages(query, _DENSE_PAGE_CAP)
        self.last_list_truncated |= incomplete
        return ids

    def _note_examined(self, at: datetime | None) -> None:
        if at is not None and (
            self.last_examined_ceiling is None or at > self.last_examined_ceiling
        ):
            self.last_examined_ceiling = at

    def _record_skip(self, gmail_id: str, reason: str, *, remember: bool = False) -> None:
        self.last_skips[reason] = self.last_skips.get(reason, 0) + 1
        if remember and reason in {"internal", "outbound", "sent_by_us"}:
            if (
                gmail_id not in self._skipped_by_gmail_id
                and len(self._skipped_by_gmail_id) >= MAX_TERMINAL_SKIP_RECORDS
            ):
                self.last_checkpoint_unsafe = True
                self.last_scan_incomplete = True
                self.last_skips["terminal_skip_capacity"] = (
                    self.last_skips.get("terminal_skip_capacity", 0) + 1
                )
                return
            self._skipped_by_gmail_id[gmail_id] = reason
            self._skipped_first_seen.setdefault(gmail_id, datetime.now(UTC))

    @property
    def terminal_skips(self) -> dict[str, tuple[str, datetime | None, datetime]]:
        """Mailbox-local terminal classifications suitable for bounded persistence."""
        return {
            gmail_id: (
                reason,
                self._examined_at_by_gmail_id.get(gmail_id),
                self._skipped_first_seen[gmail_id],
            )
            for gmail_id, reason in self._skipped_by_gmail_id.items()
            if gmail_id in self._skipped_first_seen
        }

    def restore_terminal_skips(
        self,
        records: Mapping[str, tuple[str, datetime | None, datetime]],
    ) -> None:
        """Restore validated records from this mailbox's durable state."""
        for gmail_id, (reason, internal_at, first_seen) in records.items():
            if reason not in {"internal", "outbound", "sent_by_us"}:
                continue
            self._skipped_by_gmail_id[gmail_id] = reason
            self._skipped_first_seen[gmail_id] = first_seen
            if internal_at is not None:
                self._examined_at_by_gmail_id[gmail_id] = internal_at

    def restore_held_replies(self, records: Mapping[str, tuple[str, datetime | None]]) -> None:
        """Teach a fresh session which listed Gmail ids are replies already held.

        ``records`` maps a Gmail id to ``(rfc_message_id, internal_at)`` from this
        mailbox's durable ledger. With the RFC id known, the pre-get seen check
        skips the full download, and the stored time lets the examined ceiling
        pass the message, so a restart does not re-spend gets on mail that was
        durably accounted for before it.
        """
        for gmail_id, (message_id, internal_at) in records.items():
            self._message_id_by_gmail_id[gmail_id] = message_id
            if internal_at is not None:
                self._examined_at_by_gmail_id[gmail_id] = internal_at

    def fetch_by_gmail_ids(
        self, gmail_ids: Sequence[str]
    ) -> tuple[tuple[RawEmail, ...], frozenset[str]]:
        """Read specific messages by id, outside the dated listing.

        Used to release a held reply after the checkpoint has passed it, when no
        date query would list it again. Goes through ``_ingest`` so internal,
        outbound and unparseable mail are filtered exactly as in a normal read.

        Returns the mail and the ids Gmail answered "not found" for. The caller
        must not treat those as accounted for: a 404 can be transient (the
        listing path retries one too), and the reply is customer mail.
        """
        emails: list[RawEmail] = []
        not_found: set[str] = set()
        for gmail_id in gmail_ids:
            before = self.last_skips.get("vanished", 0)
            self._ingest(gmail_id, emails)
            if self.last_skips.get("vanished", 0) > before:
                not_found.add(gmail_id)
        return tuple(emails), frozenset(not_found)

    def _ingest(
        self,
        gmail_id: str,
        emails: list[RawEmail],
        *,
        skip_seen: bool = False,
        expected_digest: str | None = None,
    ) -> bool:
        """Append eligible mail and report whether a full Gmail read was used."""
        if skip_seen:
            terminal_skip = self._skipped_by_gmail_id.get(gmail_id)
            if terminal_skip is not None:
                internal_at = self._examined_at_by_gmail_id.get(gmail_id)
                self._note_examined(internal_at)
                if internal_at is None:
                    self.last_checkpoint_unsafe = True
                self._record_skip(gmail_id, terminal_skip)
                return False
            if gmail_id in self._unparseable or gmail_id in self._quarantined_ids:
                self._record_skip(gmail_id, "quarantined")
                return False
            if self._vanished_until.get(gmail_id, 0.0) > self._monotonic():
                self.last_checkpoint_unsafe = True
                self._record_skip(gmail_id, "missing_retry")
                return False
            known = self._message_id_by_gmail_id.get(gmail_id)
            if self._seen is not None and known is not None and self._seen(known):
                self._note_examined(self._examined_at_by_gmail_id.get(gmail_id))
                self._record_skip(gmail_id, "already_handled_or_deferred")
                return False
        try:
            full = self._transport.get_json(f"messages/{gmail_id}", {"format": "full"})
        except _NotFound:
            # Deleted between list and get. Normal, not an error. The get was
            # attempted and counts against the budget; advance ceiling is not
            # updated because we have no timestamp for a deleted message.
            self._record_skip(gmail_id, "vanished")
            if skip_seen:
                # A listed 404 can be transient. Let the scan proceed while
                # reserving its checkpoint until the ID disappears or responds.
                self._vanished_until[gmail_id] = self._monotonic() + 60
                self.last_checkpoint_unsafe = True
            return True
        if expected_digest is not None:
            try:
                identity = _header_map(full.get("payload", {})).get("message-id", "")
            except ContractViolation:
                return True
            if (
                "INBOX" not in full.get("labelIds", [])
                or sha256(identity.encode()).hexdigest() != expected_digest
            ):
                # A bad selector must not move the wrong message ahead in intake.
                return True
        self._vanished_until.pop(gmail_id, None)

        # Save the ceiling before we potentially advance it from internalDate.
        # On ContractViolation we roll back to this value: a parse-failed
        # message's timestamp must not drive the watermark forward (which would
        # push the message outside the overlap window after restart, losing it).
        ceiling_before_this_get = self.last_examined_ceiling

        # Update the examined ceiling from Gmail's internalDate so the
        # watermark can advance past this message when it is legitimately
        # skipped (is_own_outbound, sent_by_us, internal). NOT updated for
        # parse failures — see the ContractViolation handler below.
        internal_ms = full.get("internalDate")
        internal_ts: datetime | None = None
        if isinstance(internal_ms, str) and internal_ms.isdecimal():
            internal_ts = datetime.fromtimestamp(int(internal_ms) / 1000, tz=UTC)
            self._note_examined(internal_ts)
            if skip_seen:
                self._examined_at_by_gmail_id[gmail_id] = internal_ts

        if skip_seen and internal_ts is None:
            self.last_checkpoint_unsafe = True

        if self._is_own_outbound(full):
            self._record_skip(gmail_id, "outbound", remember=skip_seen)
            return True

        if self._sent_by_us(gmail_id):
            # A message this run delivered, arriving in our own inbox because
            # Translog reads and sends from one mailbox. It is our words, not a
            # client's, and reading it back as inbound corrupts its request.
            self._record_skip(gmail_id, "sent_by_us", remember=skip_seen)
            return True

        try:
            raw = parse_gmail_message(full)
        except ContractViolation as exc:
            # A single malformed message (no readable text part, no parseable
            # From, bad base64, …) must never abort the account poll. Quarantine
            # its Gmail id, record the failure with that id, and skip it.
            self._unparseable.add(gmail_id)
            self._examined_at_by_gmail_id.pop(gmail_id, None)
            self._record_skip(gmail_id, "quarantined")
            # Roll back the ceiling: we do not want this message's internalDate
            # to drive the watermark forward. The timestamp is stored separately
            # so _advance_watermark can hold the watermark via last_quarantine_hold
            # even when newer committed messages are in in_scope.
            if internal_ts is not None:
                self._unparseable_timestamps[gmail_id] = internal_ts
            self.last_examined_ceiling = ceiling_before_this_get
            _log.warning(
                "Gmail message %s could not be parsed and was quarantined for this "
                "session so it cannot stall the account poll: %s",
                gmail_id,
                exc,
            )
            return True
        self._message_id_by_gmail_id[gmail_id] = raw.message_id
        # Gmail partitions the list by internalDate, not the sender's Date
        # header. The latter may be older or newer than any unexamined message.
        if skip_seen and self._seen is not None and self._seen(raw.message_id):
            self._record_skip(gmail_id, "already_handled_or_deferred")
            return True
        if self._is_internal is not None and self._is_internal(raw):
            self._record_skip(gmail_id, "internal", remember=skip_seen)
            return True
        thread_id = full.get("threadId")
        if (
            skip_seen
            and isinstance(thread_id, str)
            and _GMAIL_ID.fullmatch(thread_id)
            and self._seen is not None
            and (raw.in_reply_to or raw.references)
            and not any(self._seen(mid) for mid in (raw.in_reply_to, *raw.references) if mid)
        ):
            if self._get_budget is not None and self.last_gets + 1 >= self._get_budget:
                # Leave the reply for the next poll, which can read both its
                # body and conversation metadata inside the configured budget.
                self.last_checkpoint_unsafe = True
                self.last_scan_incomplete = True
                self.last_budget_exhausted = True
                return True
            # A reply can point at an employee Sent message which intake never
            # recorded. The same mailbox's complete header chain supplies
            # earlier known anchors without matching by subject or sender.
            self.last_gets += 1
            try:
                conversation = self._transport.get_json(
                    f"threads/{thread_id}", {"format": "metadata"}
                )
            except _NotFound:
                conversation = {}
            anchors: list[str] = []
            for message in conversation.get("messages", []):
                stamp = message.get("internalDate", "")
                if not isinstance(stamp, str) or not stamp.isdecimal():
                    continue
                if internal_ms is None or int(stamp) >= int(internal_ms):
                    continue
                headers = _header_map(message.get("payload", {}))
                candidates = [headers.get("message-id", "")]
                if self._is_own_outbound(message):
                    candidates.extend(headers.get("in-reply-to", "").split())
                    candidates.extend(headers.get("references", "").split())
                anchors.extend(mid for mid in candidates if mid and self._seen(mid))
            raw = raw.model_copy(update={"conversation_message_ids": tuple(anchors)})
        previous = self._metadata.get(raw.message_id)
        if (
            previous is None
            or previous.internal_at is None
            or (internal_ts is not None and internal_ts < previous.internal_at)
        ):
            self._metadata[raw.message_id] = GmailMessageMetadata(
                gmail_id=gmail_id,
                thread_id=thread_id if isinstance(thread_id, str) else None,
                internal_at=internal_ts,
            )
        self._facts[raw.message_id] = self._inbound_facts(gmail_id, full)
        emails.append(raw)
        return True

    def facts_for(self, message_id: str) -> InboundFacts:
        """What the latest fetch saw about a message beyond ``RawEmail``: its
        attachments and whether it was generated automatically (M2-A)."""
        return self._facts.get(message_id, NO_FACTS)

    def _inbound_facts(self, gmail_id: str, full: dict[str, Any]) -> InboundFacts:
        """Describe the attachments, reading at most two small plain-text ones.

        Nothing is executed or rendered. PDF, Office and every other type is
        only described. A text attachment is fetched only within the per-poll
        GET budget and the size limit, and decoded as text, never interpreted.
        """
        payload = full.get("payload")
        if not isinstance(payload, dict):
            return NO_FACTS
        try:
            headers = _header_map(payload)
        except ContractViolation:
            headers = {}
        infos: list[AttachmentInfo] = []
        read = 0
        for part in _attachment_parts(payload):
            mime = str(part.get("mimeType", "")).lower() or "application/octet-stream"
            raw_name = part.get("filename")
            name = raw_name if isinstance(raw_name, str) else ""
            raw_body = part.get("body")
            body: dict[str, Any] = raw_body if isinstance(raw_body, dict) else {}
            raw_size = body.get("size")
            size = raw_size if isinstance(raw_size, int) else 0
            info = AttachmentInfo(name=name, mime=mime, size=size, status="unsupported")
            if mime in _TEXT_ATTACHMENT_TYPES:
                if size > ATTACHMENT_TEXT_LIMIT_BYTES:
                    info = replace(info, status="too_large")
                elif read >= ATTACHMENTS_READ_PER_MESSAGE or (
                    not body.get("data") and self._budget_spent()
                ):
                    info = replace(info, status="not_fetched")
                else:
                    text = self._attachment_text(gmail_id, body)
                    if text is None:
                        info = replace(info, status="unreadable")
                    else:
                        read += 1
                        info = replace(info, status="read", text=text)
            infos.append(info)
        labels = full.get("labelIds")
        return InboundFacts(
            attachments=tuple(infos),
            auto_submitted=_is_auto_submitted(headers),
            labels=tuple(str(label) for label in labels) if isinstance(labels, list) else (),
            authentication_results=headers.get("authentication-results", ""),
            desk_header="x-translog-request-id" in headers,
        )

    def _budget_spent(self) -> bool:
        return self._get_budget is not None and self.last_gets + 1 >= self._get_budget

    def _attachment_text(self, gmail_id: str, body: dict[str, Any]) -> str | None:
        data = body.get("data")
        if isinstance(data, str) and data:
            return _decode_attachment_text(data)
        attachment_id = body.get("attachmentId")
        if (
            not isinstance(attachment_id, str)
            or not _GMAIL_ID.fullmatch(attachment_id)
            or not _GMAIL_ID.fullmatch(gmail_id)
            or self._budget_spent()
        ):
            return None
        self.last_gets += 1
        try:
            fetched = self._transport.get_json(f"messages/{gmail_id}/attachments/{attachment_id}")
        except (_NotFound, ContractViolation, TransientFailure):
            return None
        raw = fetched.get("data") if isinstance(fetched, dict) else None
        return _decode_attachment_text(raw) if isinstance(raw, str) else None

    def _verify_mailbox(self) -> None:
        """Refuse to read anything if the token belongs to another account.

        This is the guard that keeps "the company mailbox is NOT connected"
        structural: even a valid token for the wrong mailbox stops here.
        """
        profile = self._transport.get_json("profile")
        self.mailbox_revision = profile.get("historyId")
        actual = profile.get("emailAddress")
        if not isinstance(actual, str) or actual.strip().lower() != self._mailbox_address.lower():
            # The authorized account's address is deliberately not echoed.
            raise PermanentFailure(
                "The authorized Gmail account does not match TRANSLOG_GMAIL__TEST_ADDRESS. "
                "Refusing to read this mailbox."
            )

    def _sent_by_us(self, gmail_id: str) -> bool:
        """Whether this run delivered this exact message.

        Asked as a callable rather than handed a snapshot: the set grows every
        time a clarification or quotation goes out, and a source built at the
        start of a poll must see what was sent since.
        """
        if self._sent_by_us_ids is None:
            return False
        return gmail_id in self._sent_by_us_ids()

    @staticmethod
    def _is_own_outbound(message: dict[str, Any]) -> bool:
        """Sent-only or draft mail is never ingested.

        A message that is in the inbox *and* sent (a self-addressed test
        email) still passes — that is exactly the Phase 10.3 test shape.
        """
        labels = message.get("labelIds")
        label_set = (
            {label for label in labels if isinstance(label, str)}
            if isinstance(labels, list)
            else set()
        )
        if "DRAFT" in label_set:
            return True
        return "SENT" in label_set and "INBOX" not in label_set

"""M5-S3: the shadow reviewer page's authorization, serialization and routes.

This module decides WHO may see or label WHAT; ``server.py`` only authenticates the request
(its existing cookie, roster and session-floor checks), builds a :class:`Caller` from the
result, and sends back whatever :class:`ShadowReviewService` answers. It never imports
``server``, an adapter, the workflow, the outbox or Gmail, and it writes nothing but a
verdict through the review port: a verdict is a label in its own ledger, never read by
routing, never an audit event, never a change to a request, thread, draft, approval or send.

Who may do what:

* Only a NAMED per-user session on the current roster with a current session floor, resolved
  to one mailbox of the running multi-account desk. The shared dashboard-token session, a
  desk with authentication off, the ``/admin`` cookie and an unresolved mailbox are all
  refused with the same fixed 403. Nothing is cached: the caller is rebuilt per request.
* An operator reads and labels records of their OWN mailbox only. The account is always
  taken from the session, never from the request.
* An administrator (the existing env-roster role, no new one) may additionally read an
  all-mailbox SUMMARY: aggregate counts, outcomes, failures, latency and tokens per mailbox.
  No row, digest, message id, request id, evidence or text of another mailbox is ever sent.

What a row shows is an explicit allow-list (``serialize_row``). The message id is never sent.
Evidence spans and reason text are sent only when the record holds them AND
``review_show_evidence`` is on. Every error body is a fixed string; nothing from a store or
provider failure reaches a response or a log beyond the exception's class name.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from translog_quote.domain.conversation.intent import MailIntent
from translog_quote.domain.conversation.intent_shadow import IntentShadowRecord, implied_intent
from translog_quote.domain.conversation.intent_shadow_review import (
    ADMIN_SUMMARY_MAX_RECORDS,
    BASES,
    PAGE_DEFAULT,
    PAGE_MAX,
    SUMMARY_MAX_RECORDS,
    VERDICTS,
    ShadowVerdict,
    StoredRecord,
    evidence_state,
    parse_day,
    valid_cursor,
    valid_digest,
)
from translog_quote.observability import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from translog_quote.config.settings import IntentShadowSettings, Settings
    from translog_quote.ports.intent_shadow_review import ShadowReviewStore

_log = get_logger("interface.web.shadow_review")

ROUTE_PAGE = "/shadow-review"
ROUTE_RECORDS = "/api/live/shadow/records"
ROUTE_SUMMARY = "/api/live/shadow/summary"
ROUTE_VERDICT = "/api/live/shadow/verdict"

#: The page, its script and its styles. A closed table; every file is committed source and
#: the CSP forbids inline script and style, so the behaviour lives in ``shadow-review.js``.
ASSETS: dict[str, tuple[str, str]] = {
    ROUTE_PAGE: ("shadow-review.html", "text/html; charset=utf-8"),
    "/shadow-review.js": ("shadow-review.js", "text/javascript; charset=utf-8"),
    "/shadow-review.css": ("shadow-review.css", "text/css; charset=utf-8"),
}
_API = frozenset({ROUTE_RECORDS, ROUTE_SUMMARY, ROUTE_VERDICT})

#: Fixed bodies. None of them quotes a request, a store or a provider.
_FORBIDDEN = {"error": "forbidden"}
_NOT_FOUND = {"error": "not found"}
_BAD = {"error": "bad request"}
_BUSY = {"error": "too many requests"}
_UNAVAILABLE = {"error": "unavailable"}

READS_PER_MINUTE = 60
SUMMARIES_PER_MINUTE = 6
VERDICTS_PER_MINUTE = 30
_THROTTLE_KEYS = 1024


def handles(path: str) -> bool:
    return path in ASSETS or path in _API


@dataclass(frozen=True)
class Caller:
    """Who is asking, as established by the server for THIS request."""

    #: A named per-user session that is on the current roster with a current session floor.
    individual: bool = False
    username: str = ""
    #: The caller's own mailbox: a key of the running desk's sessions, else ``None``.
    slot: str | None = None
    is_admin: bool = False
    #: Every mailbox of the running desk: slot -> the account id its shadow keys use.
    accounts: Mapping[str, str] | None = None
    #: message id -> request id of the caller's own held requests whose original can be opened.
    held: Callable[[], Mapping[str, str]] | None = None


@dataclass(frozen=True)
class Response:
    status: int
    body: dict[str, Any] | None = None
    asset: tuple[str, str] | None = None


class _Throttle:
    """A bounded in-memory limiter: at most ``limit`` calls per key per minute, and at most
    ``_THROTTLE_KEYS`` keys remembered (the oldest is forgotten first)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._hits: OrderedDict[str, list[float]] = OrderedDict()

    def allow(self, key: str, limit: int) -> bool:
        now = self._clock()
        with self._lock:
            hits = [t for t in self._hits.pop(key, []) if now - t < 60.0]
            if len(hits) >= limit:
                self._hits[key] = hits
                return False
            hits.append(now)
            self._hits[key] = hits
            while len(self._hits) > _THROTTLE_KEYS:
                self._hits.popitem(last=False)
            return True


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if value is not None else None


def allowed_bases(
    record: IntentShadowRecord, held_ids: Mapping[str, str], *, show: bool
) -> list[str]:
    """What a reviewer of THIS record may truthfully claim to have judged it from. The server
    decides; the client only chooses among these."""
    bases = ["telemetry_only"]
    if record.message_id in held_ids:
        bases.append("original_message")
    if show and evidence_state(record) == "persisted":
        bases.append("persisted_evidence")
    return bases


def serialize_row(
    item: StoredRecord,
    *,
    mine: ShadowVerdict | None,
    held_ids: Mapping[str, str],
    show: bool,
) -> dict[str, Any]:
    """The only shape in which a record leaves the server. An allow-list: a field added to the
    record later is NOT sent until it is added here on purpose."""
    record = item.record
    state = evidence_state(record)
    row: dict[str, Any] = {
        "digest": item.digest,
        "at": _iso(record.at),
        "regex_intent": record.regex_intent,
        "candidate_kind": record.candidate_kind,
        "candidate_rule": record.candidate_rule,
        "model_outcome": record.model_outcome,
        "failure": record.failure,
        "disagrees": record.disagrees,
        "latency_ms": record.latency_ms,
        "model_calls": record.model_calls,
        "prompt_tokens": record.prompt_tokens,
        "completion_tokens": record.completion_tokens,
        "model_id": record.model_id,
        "rules_version": record.rules_version,
        "evidence_state": state,
        "request_id": held_ids.get(record.message_id),
        "bases": allowed_bases(record, held_ids, show=show),
        "my_verdict": (
            {"verdict": mine.verdict, "basis": mine.basis, "at": _iso(mine.at)}
            if mine is not None
            else None
        ),
        "reason": None,
        "evidence": [],
    }
    if show and state == "persisted":
        row["reason"] = record.candidate_reason
        row["evidence"] = [
            {"kind": e.kind, "source": e.source, "span": e.span} for e in record.evidence
        ]
    return row


def _percentile(sorted_values: list[int], fraction: float) -> int:
    if not sorted_values:
        return 0
    index = min(len(sorted_values) - 1, int(fraction * len(sorted_values)))
    return sorted_values[index]


def aggregate(items: tuple[StoredRecord, ...], *, truncated: bool) -> dict[str, Any]:
    """Counts and telemetry only: no digest, id, text or per-record value leaves."""
    outcomes: dict[str, int] = {}
    failures: dict[str, int] = {}
    latencies: list[int] = []
    agree = disagree = undecided = 0
    for item in items:
        record = item.record
        outcomes[record.model_outcome] = outcomes.get(record.model_outcome, 0) + 1
        if record.failure:
            failures[record.failure] = failures.get(record.failure, 0) + 1
        if record.model_calls:
            latencies.append(record.latency_ms)
        if (
            not record.candidate_kind
            or implied_intent(record.candidate_kind) is MailIntent.UNCERTAIN
        ):
            undecided += 1
        elif record.disagrees:
            disagree += 1
        else:
            agree += 1
    latencies.sort()
    return {
        "records": len(items),
        "truncated": truncated,
        "agree": agree,
        "disagree": disagree,
        "no_definite_candidate": undecided,
        "by_outcome": dict(sorted(outcomes.items())),
        "by_failure": dict(sorted(failures.items())),
        "latency_ms": {"p50": _percentile(latencies, 0.5), "p95": _percentile(latencies, 0.95)},
        "model_calls": sum(i.record.model_calls for i in items),
        "prompt_tokens": sum(i.record.prompt_tokens for i in items),
        "completion_tokens": sum(i.record.completion_tokens for i in items),
    }


def _query(raw: str, allowed: frozenset[str]) -> dict[str, str] | None:
    """The query as a flat map, or ``None`` for an unknown, repeated or oversized parameter."""
    if len(raw) > 512:
        return None
    try:
        parsed = parse_qs(raw, keep_blank_values=True, max_num_fields=8, strict_parsing=bool(raw))
    except ValueError:
        return None
    flat: dict[str, str] = {}
    for key, values in parsed.items():
        if key not in allowed or len(values) != 1:
            return None
        flat[key] = values[0]
    return flat


class ShadowReviewService:
    def __init__(
        self,
        stores: Callable[[str], ShadowReviewStore],
        shadow: IntentShadowSettings,
        *,
        clock: Callable[[], datetime] | None = None,
        throttle: _Throttle | None = None,
    ) -> None:
        self._stores = stores
        self._shadow = shadow
        self._clock = clock or (lambda: datetime.now(UTC))
        self._throttle = throttle or _Throttle()

    # ------------------------------------------------------------ authorization
    @staticmethod
    def _refused(caller: Caller) -> Response | None:
        if not caller.individual or not caller.username:
            return Response(403, _FORBIDDEN)
        return None

    def _own_store(self, caller: Caller) -> ShadowReviewStore | None:
        if caller.slot is None or not caller.accounts or caller.slot not in caller.accounts:
            return None
        account = caller.accounts[caller.slot]
        if not account:
            # A mailbox with no state id is an unresolved mapping. The writer would file its
            # records under the shared "default" namespace, so serving it would hand one
            # mailbox another's records: refuse instead.
            return None
        return self._stores(account)

    def _config(self, caller: Caller) -> dict[str, Any]:
        account = (caller.accounts or {}).get(caller.slot or "", "")
        return {
            "shadow_enabled": bool(self._shadow.enabled),
            "mailbox_shadowed": bool(
                self._shadow.enabled and (account or "default") in self._shadow.accounts
            ),
            "show_evidence": bool(self._shadow.review_show_evidence),
            "is_admin": caller.is_admin,
        }

    # ------------------------------------------------------------------- GET
    def get(self, path: str, query: str, caller: Caller) -> Response:
        refused = self._refused(caller)
        if refused is not None:
            return refused
        if path in ASSETS:
            return Response(200, asset=ASSETS[path])
        if path not in (ROUTE_RECORDS, ROUTE_SUMMARY):
            return Response(404, _NOT_FOUND)
        summary = path == ROUTE_SUMMARY
        limit_key = "summary" if summary else "read"
        if not self._throttle.allow(
            f"{limit_key}:{caller.username}", SUMMARIES_PER_MINUTE if summary else READS_PER_MINUTE
        ):
            return Response(429, _BUSY)
        params = _query(
            query, frozenset({"day", "scope"} if summary else {"day", "cursor", "limit"})
        )
        if params is None:
            return Response(400, _BAD)
        today = self._clock().date()
        day = parse_day(
            params.get("day", today.strftime("%Y%m%d")),
            today=today,
            retention_days=self._shadow.retention_days,
        )
        if day is None:
            return Response(400, _BAD)
        try:
            if summary:
                return self._summary(caller, day, params.get("scope", "own"))
            return self._records(caller, day, params)
        except Exception as exc:  # noqa: BLE001 - a store failure is a fixed 503, never its text
            _log.warning("shadow review read failed (%s)", type(exc).__name__)
            return Response(503, _UNAVAILABLE)

    def _records(self, caller: Caller, day: str, params: dict[str, str]) -> Response:
        cursor = params.get("cursor") or None
        if cursor is not None and not valid_cursor(cursor):
            return Response(400, _BAD)
        raw_limit = params.get("limit")
        limit = min(self._shadow.review_page_size, PAGE_MAX) if raw_limit is None else -1
        if raw_limit is not None:
            if (
                not raw_limit.isascii()
                or not raw_limit.isdecimal()
                or not 1 <= int(raw_limit) <= PAGE_MAX
            ):
                return Response(400, _BAD)
            limit = int(raw_limit)
        store = self._own_store(caller)
        if store is None:
            return Response(403, _FORBIDDEN)
        page = store.page(day, cursor, limit or PAGE_DEFAULT, caller.username)
        held: Mapping[str, str] = caller.held() if (caller.held and page.items) else {}
        show = bool(self._shadow.review_show_evidence)
        rows = [
            serialize_row(item, mine=page.mine.get(item.digest), held_ids=held, show=show)
            for item in page.items
        ]
        return Response(
            200,
            {
                "day": day,
                "rows": rows,
                "next_cursor": page.next_cursor,
                "scanned": page.scanned,
                "config": self._config(caller),
            },
        )

    def _summary(self, caller: Caller, day: str, scope: str) -> Response:
        if scope == "own":
            store = self._own_store(caller)
            if store is None:
                return Response(403, _FORBIDDEN)
            items, truncated = store.records(day, SUMMARY_MAX_RECORDS)
            return Response(
                200,
                {
                    "day": day,
                    "scope": "own",
                    "summary": aggregate(items, truncated=truncated),
                    "config": self._config(caller),
                },
            )
        if scope != "all":
            return Response(400, _BAD)
        if not caller.is_admin or not caller.accounts:
            return Response(403, _FORBIDDEN)
        mailboxes: list[dict[str, Any]] = []
        for slot, account in sorted(caller.accounts.items()):
            entry: dict[str, Any] = {"mailbox": slot}
            if not account:  # unresolved mapping: never read the shared "default" namespace
                entry["error"] = "unavailable"
                mailboxes.append(entry)
                continue
            try:
                items, truncated = self._stores(account).records(day, ADMIN_SUMMARY_MAX_RECORDS)
                entry["summary"] = aggregate(items, truncated=truncated)
            except Exception as exc:  # noqa: BLE001 - one mailbox failing must not hide the others
                _log.warning("shadow review summary failed (%s)", type(exc).__name__)
                entry["error"] = "unavailable"
            mailboxes.append(entry)
        return Response(
            200,
            {"day": day, "scope": "all", "mailboxes": mailboxes, "config": self._config(caller)},
        )

    # ------------------------------------------------------------------ POST
    def post(self, path: str, body: Mapping[str, object], caller: Caller) -> Response:
        if path != ROUTE_VERDICT:
            return Response(404, _NOT_FOUND)
        refused = self._refused(caller)
        if refused is not None:
            return refused
        if not self._throttle.allow(f"verdict:{caller.username}", VERDICTS_PER_MINUTE):
            return Response(429, _BUSY)
        if set(body) != {"day", "digest", "verdict", "basis"} or not all(
            isinstance(v, str) for v in body.values()
        ):
            return Response(400, _BAD)
        verdict, basis, digest = str(body["verdict"]), str(body["basis"]), str(body["digest"])
        today = self._clock().date()
        day = parse_day(str(body["day"]), today=today, retention_days=self._shadow.retention_days)
        if day is None or not valid_digest(digest) or verdict not in VERDICTS or basis not in BASES:
            return Response(400, _BAD)
        try:
            store = self._own_store(caller)
            if store is None:
                return Response(403, _FORBIDDEN)
            record = store.record(day, digest)
            if record is None:
                # Expired, never written, or another mailbox's: the same answer for all three.
                return Response(404, _NOT_FOUND)
            held: Mapping[str, str] = caller.held() if caller.held else {}
            show = bool(self._shadow.review_show_evidence)
            if basis not in allowed_bases(record, held, show=show):
                return Response(400, _BAD)
            created = store.add_verdict(
                ShadowVerdict(
                    verdict=verdict,  # type: ignore[arg-type]  # checked against VERDICTS above
                    basis=basis,  # type: ignore[arg-type]  # checked against BASES above
                    reviewer=caller.username,
                    at=self._clock(),
                    day=day,
                    digest=digest,
                    evidence_state=evidence_state(record),
                    regex_intent=record.regex_intent,
                    candidate_kind=record.candidate_kind,
                    model_id=record.model_id,
                    rules_version=record.rules_version,
                )
            )
        except Exception as exc:  # noqa: BLE001 - a store failure is a fixed 503, never its text
            _log.warning("shadow review verdict failed (%s)", type(exc).__name__)
            return Response(503, _UNAVAILABLE)
        if created:
            return Response(201, {"status": "recorded"})
        return Response(200, {"status": "already_recorded"})


def _origin_of(value: str, host: str) -> bool:
    """Whether ``value`` (an Origin, or a Referer URL) names exactly this server."""
    if not value or value.strip() != value or value == "null" or len(value) > 512:
        return False
    try:
        parts = urlsplit(value)
        _ = parts.port  # a malformed port raises
    except ValueError:
        return False
    return (
        parts.scheme in ("http", "https")
        and not parts.username
        and not parts.password
        and bool(parts.netloc)
        and parts.netloc.lower() == host
    )


def same_origin(
    host: str | None,
    origins: Sequence[str],
    referers: Sequence[str],
    fetch_sites: Sequence[str],
) -> bool:
    """Whether a verdict POST demonstrably came from this server's own page.

    A browser always sends ``Origin`` on a ``fetch`` POST, so a request with neither ``Origin``
    nor ``Referer`` is not the page and is refused. Every header present must agree with the
    ``Host`` the request was sent to (a duplicate, ``null``, malformed or foreign one is refused),
    and ``Sec-Fetch-Site``, when sent, must say ``same-origin``. This lives here, not in the
    desk's shared ``_rejects_cross_site``, so no existing route changes behaviour."""
    wanted = (host or "").strip().lower()
    if not wanted or len(origins) > 1 or len(referers) > 1 or len(fetch_sites) > 1:
        return False
    if not origins and not referers:
        return False
    if fetch_sites and fetch_sites[0].strip().lower() != "same-origin":
        return False
    return all(_origin_of(v, wanted) for v in (*origins, *referers))


def build_service(settings: Settings | None) -> ShadowReviewService | None:
    """The reviewer service, or ``None`` (routes answer 404, no Redis client is ever built)."""
    if settings is None:
        return None
    from translog_quote import bootstrap
    from translog_quote.interface.jobs import shared_redis

    stores = bootstrap.build_intent_shadow_review_stores(
        settings, redis_factory=lambda: shared_redis(settings)
    )
    if stores is None:
        return None
    return ShadowReviewService(stores, settings.intent_shadow)

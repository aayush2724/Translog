"""RedisStore — a durable StorePort backed by Redis, for restart-safe production.

On Render's free tier there is no persistent disk, so the filesystem store is
wiped on every restart/redeploy/spin-down. This store puts the same state in the
Upstash Redis already used for the rate-search queue, so operations mode survives
a restart without a disk.

It mirrors :class:`JsonFileStore` in shape and discipline:

- **Loaded once at construction** (one ``HGETALL`` per collection) into an
  in-memory cache, and every read is served from that cache. The hot paths —
  ``all_threads()`` on every poll (the watermark calculation) and the router's
  ``already_processed`` check — therefore make **no per-poll Redis round-trip**,
  exactly as they made no per-poll disk read before.
- **Write-through** on every save: one hash-field update per request/thread.
- **Single-writer**, like ``JsonFileStore``: the web service is one instance, so
  the in-memory cache is authoritative for this process.

Keys are namespaced per account so account-a and account-b can never collide, and
kept strictly apart from the RQ keys (``translog:rate-search:*`` / ``rq:*``)::

    translog:store:<account_id>:requests   Hash  field=request_id -> QuotationRequest JSON
    translog:store:<account_id>:threads    Hash  field=request_id -> Thread JSON

The client is injected (built by the shared ``interface.jobs.queue.build_redis``
in the composition root), so this adapter imports no Redis configuration of its
own and never reaches into ``interface``.
"""

from __future__ import annotations

import json
from typing import Any

from translog_quote.domain.clarification.pending import DraftSnapshot
from translog_quote.domain.conversation import Thread
from translog_quote.domain.conversation.reconciliation import (
    IntentConfirmation,
    Reconciliation,
    review_revision,
)
from translog_quote.domain.workflow import QuotationRequest
from translog_quote.errors import IllegalTransition
from translog_quote.observability import get_logger

_log = get_logger("adapters.store.redis")

#: Root of every store key. Distinct from the queue's ``translog:rate-search:*``
#: so the durable store and the job broker never touch each other's keys.
STORE_NAMESPACE = "translog:store"


def _text(value: Any) -> str:
    """A Redis reply as text. ``build_redis`` does not decode responses, so hash
    fields and values arrive as ``bytes``; a fake or a decoding client may return
    ``str`` already."""
    if isinstance(value, bytes | bytearray):
        return value.decode("utf-8")
    return str(value)


class RedisStore:
    """A :class:`~translog_quote.ports.StorePort` backed by two Redis hashes."""

    def __init__(self, client: Any, *, account_id: str | None = None) -> None:
        self._client = client
        account = account_id or "default"
        self._audit_key = f"{STORE_NAMESPACE}:{account}:audit"
        self._delivery_key = f"{STORE_NAMESPACE}:{account}:delivery-intents"
        self._drafts_key = f"{STORE_NAMESPACE}:{account}:clarification-drafts"
        self._claims_key = f"{STORE_NAMESPACE}:{account}:clarification-claims"
        self._intent_key = f"{STORE_NAMESPACE}:{account}:intent-confirmations"
        self._requests_key = f"{STORE_NAMESPACE}:{account}:requests"
        self._threads_key = f"{STORE_NAMESPACE}:{account}:threads"

        self._requests: dict[str, QuotationRequest] = {
            _text(field): QuotationRequest.model_validate_json(_text(value))
            for field, value in (client.hgetall(self._requests_key) or {}).items()
        }
        self._threads: dict[str, Thread] = {
            _text(field): Thread.model_validate_json(_text(value))
            for field, value in (client.hgetall(self._threads_key) or {}).items()
        }
        if self._requests or self._threads:
            _log.info(
                "Loaded durable state from Redis (account=%s): %d request(s), %d thread(s)",
                account,
                len(self._requests),
                len(self._threads),
            )

    # ------------------------------------------------------------ StorePort --

    def get_request(self, request_id: str) -> QuotationRequest | None:
        return self._requests.get(request_id)

    def save_request(self, request: QuotationRequest) -> None:
        self._requests[request.request_id] = request
        self._client.hset(self._requests_key, request.request_id, request.model_dump_json())

    def all_requests(self) -> tuple[QuotationRequest, ...]:
        return tuple(self._requests[key] for key in sorted(self._requests))

    def all_threads(self) -> tuple[Thread, ...]:
        return tuple(self._threads[key] for key in sorted(self._threads))

    def save_thread(self, thread: Thread) -> None:
        self._threads[thread.request_id] = thread
        self._client.hset(self._threads_key, thread.request_id, thread.model_dump_json())

    # ---------------------------------------------------- atomic commit -------

    def commit_request_and_thread(self, request: QuotationRequest, thread: Thread | None) -> None:
        """Persist a request and (optionally) its thread in one MULTI/EXEC.

        The two hash-field writes are applied atomically, so a crash can never
        leave a durable request without its dedup thread (or the reverse) — the
        sub-window ``JsonFileStore``'s two separate file writes left open. The
        in-memory cache is updated only after ``EXEC`` returns, so a failed
        transaction leaves the cache consistent with Redis.

        ``bootstrap.commit_request`` calls this when the durable store offers it,
        and falls back to two plain saves otherwise (the filesystem/in-memory
        stores), so ``StorePort`` itself is unchanged.
        """
        self._commit(request, thread)

    def _commit(
        self, request: QuotationRequest, thread: Thread | None, *, finish_draft: bool = False
    ) -> None:
        pipe = self._client.pipeline(transaction=True)
        pipe.hset(self._requests_key, request.request_id, request.model_dump_json())
        if thread is not None:
            pipe.hset(self._threads_key, thread.request_id, thread.model_dump_json())
        if finish_draft:
            pipe.hdel(self._drafts_key, request.request_id)
            pipe.hdel(self._claims_key, request.request_id)
        pipe.execute()
        self._requests[request.request_id] = request
        if thread is not None:
            self._threads[thread.request_id] = thread

    def all_reconciliations(self) -> dict[str, Reconciliation]:
        return {
            _text(k): Reconciliation.model_validate_json(_text(v))
            for k, v in self._client.hgetall(self._requests_key + ":reviews").items()
        }

    def all_reconciliation_history(self) -> dict[str, Any]:
        return {
            _text(k): json.loads(_text(v))
            for k, v in self._client.hgetall(self._requests_key + ":review-history").items()
        }

    def reconciliation_snapshot(self, request_id: str) -> dict[str, Any]:
        return {
            name: json.loads(_text(raw)) if raw else None
            for name, raw in (
                ("request", self._client.hget(self._requests_key, request_id)),
                ("thread", self._client.hget(self._threads_key, request_id)),
                ("draft", self._client.hget(self._drafts_key, request_id)),
            )
        }

    def all_intent_confirmations(self) -> dict[str, IntentConfirmation]:
        return {
            _text(k): IntentConfirmation.model_validate_json(_text(v))
            for k, v in self._client.hgetall(self._intent_key).items()
        }

    def confirm_intent(
        self, request_id: str, expected: str, confirmation: IntentConfirmation
    ) -> None:
        """Record, once, that a held request is a genuine enquiry.

        Writes only the ledger: the request, thread, review and audit keys are untouched, so older
        releases read exactly what they did before."""
        from redis.exceptions import WatchError

        from translog_quote.domain.workflow import RequestState

        pipe = self._client.pipeline()
        try:
            reviews = self._requests_key + ":reviews"
            pipe.watch(
                self._requests_key, self._threads_key, self._drafts_key, self._claims_key, reviews
            )
            raw = pipe.hget(self._requests_key, request_id)
            current = {
                "request": json.loads(_text(raw)) if raw else None,
                "thread": None,
                "draft": None,
            }
            thread_raw = pipe.hget(self._threads_key, request_id)
            draft_raw = pipe.hget(self._drafts_key, request_id)
            current["thread"] = json.loads(_text(thread_raw)) if thread_raw else None
            current["draft"] = json.loads(_text(draft_raw)) if draft_raw else None
            if review_revision(current) != expected or pipe.hget(self._claims_key, request_id):
                raise IllegalTransition("The request changed or delivery is claimed")
            if current["request"] is None or QuotationRequest.model_validate(
                current["request"]
            ).state not in {RequestState.NEEDS_INFO, RequestState.MANUAL_REVIEW}:
                raise IllegalTransition("Only a held, unpriced request can be confirmed")
            if pipe.hget(reviews, request_id):
                raise IllegalTransition("This request already has a review decision")
            pipe.multi()
            # HSETNX: a second confirmation, even a concurrent one, writes nothing.
            pipe.hsetnx(self._intent_key, request_id, confirmation.model_dump_json())
            if not pipe.execute()[0]:
                raise IllegalTransition("This request is already confirmed")
        except WatchError as exc:
            raise IllegalTransition("Concurrent state change; review the request again") from exc
        finally:
            pipe.reset()

    def reconcile_request(
        self, request_id: str, expected: str, decision: Reconciliation, event: str
    ) -> tuple[QuotationRequest, Thread | None]:
        from translog_quote.domain.workflow import RequestState

        snapshot = self.reconciliation_snapshot(request_id)
        if review_revision(snapshot) != expected:
            raise IllegalTransition("The request changed after review")
        if snapshot["draft"]:
            draft = DraftSnapshot.model_validate(snapshot["draft"])
            committed = snapshot["request"] or {}
            committed_ids = (snapshot["thread"] or {}).get("message_ids", [])
            state = committed.get("state")
            if state != draft.previous_state or tuple(committed_ids) != draft.previous_message_ids:
                raise IllegalTransition("Stale draft cannot replace a committed request")
        raw = snapshot["draft"]["request"] if snapshot["draft"] else snapshot["request"]
        if raw is None:
            raise IllegalTransition("There is no stored request to reconcile")
        original = QuotationRequest.model_validate(raw)
        if original.state not in {RequestState.NEEDS_INFO, RequestState.MANUAL_REVIEW}:
            raise IllegalTransition("Only held, unpriced requests may be reconciled")
        thread_raw = snapshot["draft"]["thread"] if snapshot["draft"] else snapshot["thread"]
        thread = Thread.model_validate(thread_raw) if thread_raw else None
        updated = original.model_copy(
            update={
                "state": RequestState.RESOLVED,
                "resolved_by": decision.by,
                "resolved_at": decision.at,
                "settled_at": decision.at,
                "resolution_note": decision.note,
                "final_reply_text": decision.employee_response or original.final_reply_text,
            }
        )
        # WATCH prevents a reviewed draft, request, thread or claim changing
        # between the comparison and the atomic archive/decision/audit commit.
        from redis.exceptions import WatchError

        pipe = self._client.pipeline()
        keys = [
            self._requests_key,
            self._threads_key,
            self._drafts_key,
            self._claims_key,
            self._requests_key + ":reviews",
            self._requests_key + ":review-history",
            self._audit_key,
            self._intent_key,
        ]
        try:
            pipe.watch(*keys)
            for key in keys:
                expected_type = "list" if key == self._audit_key else "hash"
                if _text(pipe.type(key)) not in {"none", expected_type}:
                    raise IllegalTransition("Unexpected Redis collection type")
            current = {
                name: json.loads(_text(value)) if value else None
                for name, value in (
                    ("request", pipe.hget(keys[0], request_id)),
                    ("thread", pipe.hget(keys[1], request_id)),
                    ("draft", pipe.hget(keys[2], request_id)),
                )
            }
            if review_revision(current) != expected or pipe.hget(keys[3], request_id):
                raise IllegalTransition("The reviewed record changed or delivery is claimed")
            if pipe.hget(keys[4], request_id) or pipe.hget(keys[5], request_id):
                raise IllegalTransition("This request already has a review decision")
            # One decision per message: a confirmed enquiry is never reviewed out of the totals.
            if decision.kind in {"non_quotation", "followup"} and pipe.hget(keys[7], request_id):
                raise IllegalTransition("A confirmed enquiry cannot be reviewed as not counted")
            pipe.multi()
            pipe.hset(
                self._requests_key + ":review-history",
                request_id,
                json.dumps(snapshot, sort_keys=True),
            )
            pipe.hset(keys[4], request_id, decision.model_dump_json())
            pipe.hset(keys[0], request_id, updated.model_dump_json())
            if thread is not None:
                pipe.hset(keys[1], request_id, thread.model_dump_json())
            if snapshot["draft"]:
                pipe.hdel(keys[2], request_id)  # exact draft retained in review-history
            pipe.rpush(self._audit_key, event)
            pipe.execute()
        except WatchError as exc:
            raise IllegalTransition("Concurrent state change; review the request again") from exc
        finally:
            pipe.reset()
        self._requests[request_id] = updated
        if thread is not None:
            self._threads[request_id] = thread
        return updated, thread

    def claim_delivery(self, intent: str, evidence: str) -> str | None:
        if self._client.hsetnx(self._delivery_key, intent, evidence):
            return None
        return _text(self._client.hget(self._delivery_key, intent))

    def confirm_delivery(self, intent: str, evidence: str) -> None:
        self._client.hset(self._delivery_key, intent, evidence)

    def all_drafts(self) -> tuple[DraftSnapshot, ...]:
        return tuple(
            DraftSnapshot.model_validate_json(_text(value))
            for value in self._client.hgetall(self._drafts_key).values()
        )

    def save_draft(self, snapshot: DraftSnapshot) -> None:
        self._client.hsetnx(
            self._drafts_key, snapshot.request.request_id, snapshot.model_dump_json()
        )

    def apply_unsent_reply(
        self,
        previous: DraftSnapshot,
        replacement: DraftSnapshot | None,
        request: QuotationRequest,
        thread: Thread,
    ) -> bool:
        """Replace an unclaimed draft or commit its completed request and thread."""
        # Older snapshots may omit fields whose defaults were added later.
        # Compare the validated data first, then CAS the exact bytes we read.
        # A concurrent edit between the read and the script still fails closed.
        expected = previous.model_dump_json()
        current = self._client.hget(self._drafts_key, request.request_id)
        if current and DraftSnapshot.model_validate_json(current) == previous:
            expected = _text(current)
        applied = self._client.eval(
            """
            local current = redis.call('HGET', KEYS[1], ARGV[1])
            if current ~= ARGV[2] then
                if ARGV[3] ~= '' and current == ARGV[3] then return 1 end
                if ARGV[3] == '' and not current
                    and redis.call('HGET', KEYS[3], ARGV[1]) == ARGV[4]
                    and redis.call('HGET', KEYS[4], ARGV[1]) == ARGV[5] then return 1 end
                return 0
            end
            if redis.call('HGET', KEYS[2], ARGV[1]) then return 0 end
            if ARGV[3] ~= '' then
                redis.call('HSET', KEYS[1], ARGV[1], ARGV[3])
            else
                redis.call('HSET', KEYS[3], ARGV[1], ARGV[4])
                redis.call('HSET', KEYS[4], ARGV[1], ARGV[5])
                redis.call('HDEL', KEYS[1], ARGV[1])
            end
            return 1
            """,
            4,
            self._drafts_key,
            self._claims_key,
            self._requests_key,
            self._threads_key,
            request.request_id,
            expected,
            replacement.model_dump_json() if replacement else "",
            request.model_dump_json(),
            thread.model_dump_json(),
        )
        if applied and replacement is None:
            self._requests[request.request_id] = request
            self._threads[thread.request_id] = thread
        return bool(applied)

    def claim_draft(self, snapshot: DraftSnapshot) -> bool:
        # A stale approval from an overlapping process cannot claim an already
        # completed draft or attach its send to a newer round on the same request.
        return bool(
            self._client.eval(
                """
                if redis.call('HGET', KEYS[1], ARGV[1]) ~= ARGV[2] then return 0 end
                local request = redis.call('HGET', KEYS[3], ARGV[1])
                local state = request and cjson.decode(request).state or ''
                if state ~= ARGV[3] then return 0 end
                local thread = redis.call('HGET', KEYS[4], ARGV[1])
                local ids = thread and cjson.decode(thread).message_ids or {}
                local expected = cjson.decode(ARGV[4])
                if #ids ~= #expected then return 0 end
                for i, id in ipairs(ids) do
                    if expected[i] ~= id then return 0 end
                end
                return redis.call('HSETNX', KEYS[2], ARGV[1], '1')
                """,
                4,
                self._drafts_key,
                self._claims_key,
                self._requests_key,
                self._threads_key,
                snapshot.request.request_id,
                snapshot.model_dump_json(),
                snapshot.previous_state.value if snapshot.previous_state else "",
                json.dumps(snapshot.previous_message_ids),
            )
        )

    def draft_claimed(self, request_id: str) -> bool:
        return self._client.hget(self._claims_key, request_id) is not None

    def release_draft(self, request_id: str) -> None:
        self._client.hdel(self._claims_key, request_id)

    def finish_draft(self, request: QuotationRequest, thread: Thread | None) -> None:
        self._commit(request, thread, finish_draft=True)

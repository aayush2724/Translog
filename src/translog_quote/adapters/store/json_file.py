"""JsonFileStore — a durable StorePort, so a demo survives a process exit.

The demo's flow is genuinely multi-session: a clarification goes out, the
process ends, and the client replies hours later. Nothing about that works if
the request's state dies with the process — the next run would re-extract the
enquiry, re-draft the clarification, and mail the client a second copy of a
question they have already answered.

Two files, each a JSON object keyed by request id:

    <state_dir>/requests.json   request_id -> QuotationRequest
    <state_dir>/threads.json    request_id -> Thread

Two flat files rather than a file per request, because request ids would then
reach the filesystem as path components and every one of them would need to be
proved safe. A key in a JSON object cannot escape its directory.

Writes are atomic — a temporary file in the same directory, then `os.replace`.
A run interrupted mid-write leaves the previous state intact rather than a
half-written record of what was sent, which is the one thing worse than losing
the state entirely.

This is still demo-grade persistence and says so: no locking, so two
concurrent runs against one directory would race, and no migration path if the
stored shapes change. It is a file, not a database. What it does guarantee is
the property the demo needs — that what a person authorised in one process is
still true in the next.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import tempfile
from typing import TYPE_CHECKING, Any

from translog_quote.adapters.store.conversation_local import (
    LocalConversationLedger,
    delivery_intents,
)
from translog_quote.domain.clarification.pending import DraftSnapshot
from translog_quote.domain.conversation import Thread
from translog_quote.domain.workflow import QuotationRequest
from translog_quote.errors import ContractViolation
from translog_quote.observability import get_logger

if TYPE_CHECKING:
    from pathlib import Path

    from translog_quote.domain.conversation.decision import (
        CommitOutcome,
        DecisionCommit,
        DecisionRecord,
    )
    from translog_quote.domain.conversation.status import ConversationStatus

_log = get_logger("adapters.store.json_file")

REQUESTS_FILE = "requests.json"
THREADS_FILE = "threads.json"
#: ``ci:*`` for the file store (plan §13.2). Written only by the conversation
#: engine, never while its mode is ``off``; a reset clears it (S-7).
CI_FILE = "conversation-intelligence.json"


def _read_object(path: Path) -> dict[str, Any]:
    """One state file as a dict. A missing file is an empty store, not an error.

    A file that exists but cannot be parsed *is* an error: silently treating
    corrupted state as "nothing has happened yet" would let a second
    quotation go out to a client who already had one.
    """
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ContractViolation(
            f"The demo state file at {path} could not be read. Delete the state "
            "directory to start a fresh run, but be aware that doing so forgets "
            "what has already been sent."
        ) from exc
    if not isinstance(loaded, dict):
        raise ContractViolation(f"The demo state file at {path} is not a JSON object")
    return loaded


def _write_object(path: Path, payload: dict[str, Any]) -> None:
    """Replace one state file atomically.

    The temporary file is created in the destination directory so the replace
    is a rename within one filesystem, which is what makes it atomic. A run
    interrupted mid-write therefore leaves the previous state intact rather
    than a half-written record of what was sent — which is the one outcome
    worse than losing the state entirely.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, sort_keys=True)
        os.replace(temporary, path)
    except BaseException:
        # The temporary file may already be gone if the failure was in the
        # replace itself, so its removal is best-effort.
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


class JsonFileStore:
    """A `StorePort` backed by two JSON files under one directory.

    State is loaded once at construction and written through on every save, so
    a crash between two saves loses at most the save that was in flight.
    """

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._drafts_path = directory / "clarification-drafts.json"
        self._requests_path = directory / REQUESTS_FILE
        self._threads_path = directory / THREADS_FILE
        self._ci_path = directory / CI_FILE
        # ci:* (plan §13.2). The file exists only once the engine has written
        # something, which it never does while its mode is ``off``.
        self._ci = LocalConversationLedger(
            _read_object(self._ci_path), lambda data: _write_object(self._ci_path, data)
        )

        self._requests: dict[str, QuotationRequest] = {
            key: QuotationRequest.model_validate(value)
            for key, value in _read_object(self._requests_path).items()
        }
        self._threads: dict[str, Thread] = {
            key: Thread.model_validate(value)
            for key, value in _read_object(self._threads_path).items()
        }
        if self._requests or self._threads:
            _log.info(
                "Loaded demo state from %s: %d request(s), %d thread(s)",
                directory,
                len(self._requests),
                len(self._threads),
            )

    @property
    def directory(self) -> Path:
        return self._directory

    # ------------------------------------------------------------ StorePort --

    def get_request(self, request_id: str) -> QuotationRequest | None:
        return self._requests.get(request_id)

    def save_request(self, request: QuotationRequest) -> None:
        self._requests[request.request_id] = request
        _write_object(
            self._requests_path,
            {key: value.model_dump(mode="json") for key, value in self._requests.items()},
        )

    def all_requests(self) -> tuple[QuotationRequest, ...]:
        return tuple(self._requests[key] for key in sorted(self._requests))

    def all_threads(self) -> tuple[Thread, ...]:
        return tuple(self._threads[key] for key in sorted(self._threads))

    def save_thread(self, thread: Thread) -> None:
        self._threads[thread.request_id] = thread
        _write_object(
            self._threads_path,
            {key: value.model_dump(mode="json") for key, value in self._threads.items()},
        )

    def _delivery_db(self) -> sqlite3.Connection:
        # A uniqueness constraint coordinates overlapping processes on this mailbox directory.
        self._directory.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(self._directory / "delivery-intents.sqlite3")

    def claim_delivery(self, intent: str, evidence: str) -> str | None:
        with contextlib.closing(self._delivery_db()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS intents (id TEXT PRIMARY KEY, record TEXT NOT NULL)"
            )
            inserted = db.execute("INSERT OR IGNORE INTO intents VALUES (?, ?)", (intent, evidence))
            if inserted.rowcount:
                return None
            return str(db.execute("SELECT record FROM intents WHERE id=?", (intent,)).fetchone()[0])

    def confirm_delivery(self, intent: str, evidence: str) -> None:
        with contextlib.closing(self._delivery_db()) as db, db:
            if (
                db.execute("UPDATE intents SET record=? WHERE id=?", (evidence, intent)).rowcount
                != 1
            ):
                raise ContractViolation("Missing outbound delivery intent.")

    def all_drafts(self) -> tuple[DraftSnapshot, ...]:
        return tuple(
            DraftSnapshot.model_validate(entry["snapshot"])
            for entry in _read_object(self._drafts_path).values()
        )

    def save_draft(self, snapshot: DraftSnapshot) -> None:
        drafts = _read_object(self._drafts_path)
        request_id = snapshot.request.request_id
        if request_id not in drafts:
            drafts[request_id] = {"snapshot": snapshot.model_dump(mode="json"), "claimed": False}
            _write_object(self._drafts_path, drafts)

    def claim_draft(self, snapshot: DraftSnapshot) -> bool:
        drafts = _read_object(self._drafts_path)
        request_id = snapshot.request.request_id
        entry = drafts.get(request_id)
        if (
            entry is None
            or entry["claimed"]
            or entry["snapshot"] != snapshot.model_dump(mode="json")
        ):
            return False
        drafts[request_id]["claimed"] = True
        _write_object(self._drafts_path, drafts)
        return True

    def draft_claimed(self, request_id: str) -> bool:
        return bool(_read_object(self._drafts_path)[request_id]["claimed"])

    def release_draft(self, request_id: str) -> None:
        drafts = _read_object(self._drafts_path)
        drafts[request_id]["claimed"] = False
        _write_object(self._drafts_path, drafts)

    def finish_draft(self, request: QuotationRequest, thread: Thread | None) -> None:
        self.save_request(request)
        if thread is not None:
            self.save_thread(thread)
        drafts = _read_object(self._drafts_path)
        drafts.pop(request.request_id, None)
        _write_object(self._drafts_path, drafts)

    # ------------------------------------------- ConversationStorePort (ci) --

    def ci_status(self, request_id: str) -> ConversationStatus | None:
        return self._ci.ci_status(request_id)

    def ci_all_status(self) -> dict[str, ConversationStatus]:
        return self._ci.ci_all_status()

    def ci_decisions(self, request_id: str | None = None) -> tuple[DecisionRecord, ...]:
        return self._ci.ci_decisions(request_id)

    def ci_shadow(self, request_id: str) -> DecisionRecord | None:
        return self._ci.ci_shadow(request_id)

    def ci_all_shadow(self) -> dict[str, DecisionRecord]:
        return self._ci.ci_all_shadow()

    def ci_reviews(self) -> dict[str, str]:
        return self._ci.ci_reviews()

    def set_ci_review(self, field: str, raw: str) -> None:
        self._ci.set_ci_review(field, raw)

    def ci_intent_shadow(self) -> dict[str, str]:
        return self._ci.ci_intent_shadow()

    def set_ci_intent_shadow(self, field: str, raw: str) -> None:
        self._ci.set_ci_intent_shadow(field, raw)

    def ci_intent_baselines(self) -> dict[str, str]:
        return self._ci.ci_intent_baselines()

    def add_ci_intent_baseline(self, version: str, raw: str, expected_current: str | None) -> None:
        self._ci.add_ci_intent_baseline(version, raw, expected_current)

    def ci_dump(self) -> dict[str, dict[str, str]]:
        return self._ci.ci_dump()

    def ci_messages(self, message_ids: tuple[str, ...]) -> dict[str, str]:
        return self._ci.ci_messages(message_ids)

    def set_ci_messages(self, records: dict[str, str]) -> None:
        self._ci.set_ci_messages(records)

    def ci_observation(self, key: str) -> str | None:
        return self._ci.ci_observation(key)

    def set_ci_observation(self, key: str, raw: str) -> None:
        self._ci.set_ci_observation(key, raw)

    def ci_observation_keys(self) -> dict[str, str]:
        return self._ci.ci_observation_keys()

    def delete_ci_observations(self, keys: tuple[str, ...]) -> int:
        return self._ci.delete_ci_observations(keys)

    def ci_archive(self, decision_id: str) -> dict[str, Any] | None:
        return self._ci.ci_archive(decision_id)

    def ci_meta(self) -> dict[str, Any] | None:
        return self._ci.ci_meta()

    def set_ci_meta(self, meta: dict[str, Any]) -> None:
        self._ci.set_ci_meta(meta)

    def request_revision(self, request_id: str) -> str:
        return self._ci.request_revision(self, request_id)

    def commit_decision(self, commit: DecisionCommit) -> CommitOutcome:
        delivery: dict[str, str] = {}
        if (self._directory / "delivery-intents.sqlite3").exists():
            with contextlib.closing(self._delivery_db()) as db, db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS intents (id TEXT PRIMARY KEY, record TEXT NOT NULL)"
                )
                for key in delivery_intents(commit.record.request_id):
                    row = db.execute("SELECT record FROM intents WHERE id=?", (key,)).fetchone()
                    if row is not None:
                        delivery[key] = str(row[0])

        def drop_draft(request_id: str) -> None:
            drafts = _read_object(self._drafts_path)
            drafts.pop(request_id, None)
            _write_object(self._drafts_path, drafts)

        return self._ci.commit(self, commit, delivery=delivery, drop_draft=drop_draft)

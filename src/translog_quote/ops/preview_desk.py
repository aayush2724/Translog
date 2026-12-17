"""Synthetic desk for the hosted staging preview (and the same check, run anywhere).

Runs the real LiveSession on three synthetic emails with a canned extractor and
no mailbox, queue, model or browser. Outbound mail is structurally off
(``send_enabled`` is false, so the session builds its disabled sink). It refuses to
start unless ``TRANSLOG_PREVIEW=true`` and the preview guard passes, so it cannot
run in production, which never sets the flag.

    python -m translog_quote.ops.preview_desk serve   # the synthetic desk on $PORT
    python -m translog_quote.ops.preview_desk check   # the ambiguous-enquiry lifecycle, headless
"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from translog_quote import bootstrap
from translog_quote.config import GmailAccount, load_settings
from translog_quote.domain.conversation.reconciliation import (
    IntentConfirmation,
    Reconciliation,
    review_revision,
)
from translog_quote.domain.email.model import RawEmail
from translog_quote.domain.email.original import OriginalMessage
from translog_quote.domain.extraction import ExtractedValue, ExtractionResult
from translog_quote.domain.workflow import RequestState
from translog_quote.errors import IllegalTransition
from translog_quote.interface.web import live_serialize, preview_guard
from translog_quote.interface.web.admin_store import hash_secret
from translog_quote.interface.web.live_session import LiveSession
from translog_quote.interface.web.user_store import UserRecord

_CLIENT = "client@example.com"
_SLOT = "g"
_REVIEWER = "reviewer@preview.invalid"
_BODIES = {
    "legit": ExtractionResult(
        origin=ExtractedValue[str].stated("Chennai (MAA)"),
        destination=ExtractedValue[str].stated("Singapore (SIN)"),
        weight_kg=ExtractedValue[float].stated(500.0),
    ),
    "ambiguous": ExtractionResult(weight_kg=ExtractedValue[float].ambiguous(note="500 or 600 kg")),
    "irrelevant": ExtractionResult(),
}


#: Extra held messages for the original-email scenarios; only `serve` adds them.
#: `check` and the default desk keep the three-message lifecycle.
_ORIGINAL_SCENARIOS = ("attach", "missing", "ambiguous-match", "unreadable", "flaky", "auth")
_PREVIEW_MAILBOX = "desk@preview.invalid"
_HOSTILE_TEXT = (
    "Hi team,\n\nPlease quote 500 kg Chennai to Singapore.\n"
    "<script>alert('xss')</script>\n<img src=x onerror=alert(2)>\n"
    '<b>bold?</b> <a href="javascript:alert(3)">click</a>\n\nRegards,\nA. Client'
)


class _Source:
    """The synthetic mailbox. ``read_original`` answers from a fixed script: it makes no network
    call, reads no credential and is inert unless ``TRANSLOG_PREVIEW=true`` (production's source is
    the Gmail adapter, and nothing in production imports this module)."""

    def __init__(self, emails: list[RawEmail]) -> None:
        self.emails = emails
        self._flaky_calls = 0

    def fetch_new(self, *, since: object = None) -> tuple[RawEmail, ...]:
        return tuple(self.emails)

    def read_original(self, message_id: str) -> OriginalMessage:
        if not preview_guard.preview_enabled(os.environ):
            return OriginalMessage.unavailable("unsupported")
        search = f"https://mail.google.com/mail/?authuser={_PREVIEW_MAILBOX}#search/preview"
        mail = next((e for e in self.emails if e.message_id == message_id), None)
        if mail is None:
            return OriginalMessage.unavailable("not_found", search_url=search)
        name = message_id[1:].split("@", 1)[0]
        found = OriginalMessage(
            found=True,
            from_address=mail.from_address,
            subject=mail.subject,
            received_at=mail.received_at,
            body_text=_HOSTILE_TEXT,
            gmail_url=f"https://mail.google.com/mail/?authuser={_PREVIEW_MAILBOX}#all/18f0a1b2c3d4e5f6",
            gmail_search_url=search,
        )
        if name == "orig-attach":
            return OriginalMessage(
                found=True,
                from_address=mail.from_address,
                subject=mail.subject,
                received_at=mail.received_at,
                attachments=("rfq-march.pdf", "packing list.xlsx"),
                gmail_search_url=search,
            )
        if name == "orig-missing":
            return OriginalMessage.unavailable("not_found", search_url=search)
        if name == "orig-ambiguous-match":
            return OriginalMessage.unavailable("ambiguous", search_url=search)
        if name == "orig-unreadable":
            return OriginalMessage.unavailable("unreadable", search_url=search)
        if name == "orig-auth":
            return OriginalMessage.unavailable("auth", search_url=search)
        if name == "orig-flaky":
            self._flaky_calls += 1
            return (
                found
                if self._flaky_calls > 1
                else OriginalMessage.unavailable("gmail_unavailable", search_url=search)
            )
        return found


class _Extractor:
    def extract_shipment(
        self, text: str, *, asked_about: tuple[str, ...] = (), subject: str | None = None
    ) -> ExtractionResult:
        return _BODIES[text]


class _PreviewStore:
    """The in-memory store plus the confirmation ledger the Redis store keeps, so a person's
    confirmation can be shown without Redis. It repeats the Redis rules: held requests, once."""

    def __init__(self) -> None:
        self._store: Any = bootstrap.build_memory_store()
        self.confirmations: dict[str, IntentConfirmation] = {}
        self.reviews: dict[str, Reconciliation] = {}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    def all_intent_confirmations(self) -> dict[str, IntentConfirmation]:
        return dict(self.confirmations)

    def all_reconciliations(self) -> dict[str, Reconciliation]:
        return dict(self.reviews)

    def reconciliation_snapshot(self, request_id: str) -> dict[str, Any]:
        request = self._store.get_request(request_id)
        dumped = request.model_dump(mode="json") if request else None
        return {"request": dumped, "thread": None, "draft": None}

    def confirm_intent(
        self, request_id: str, expected: str, confirmation: IntentConfirmation
    ) -> None:
        request = self._store.get_request(request_id)
        stale = review_revision(self.reconciliation_snapshot(request_id)) != expected
        if stale:
            raise IllegalTransition("The request changed or delivery is claimed")
        if request is None or request.state not in {
            RequestState.NEEDS_INFO,
            RequestState.MANUAL_REVIEW,
        }:
            raise IllegalTransition("Only a held, unpriced request can be confirmed")
        if request_id in self.confirmations:
            raise IllegalTransition("This request is already confirmed")
        if request_id in self.reviews:
            raise IllegalTransition("This request already has a review decision")
        self.confirmations[request_id] = confirmation

    def reconcile_request(
        self, request_id: str, expected: str, decision: Reconciliation, event: str
    ) -> tuple[Any, None]:
        request = self._store.get_request(request_id)
        if review_revision(self.reconciliation_snapshot(request_id)) != expected:
            raise IllegalTransition("The request changed after review")
        if request is None or request.state not in {
            RequestState.NEEDS_INFO,
            RequestState.MANUAL_REVIEW,
        }:
            raise IllegalTransition("Only held, unpriced requests may be reconciled")
        if request_id in self.reviews:
            raise IllegalTransition("This request already has a review decision")
        if decision.kind in {"non_quotation", "followup"} and request_id in self.confirmations:
            raise IllegalTransition("A confirmed enquiry cannot be reviewed as not counted")
        updated = request.model_copy(
            update={
                "state": RequestState.RESOLVED,
                "resolved_by": decision.by,
                "resolved_at": decision.at,
                "settled_at": decision.at,
                "resolution_note": decision.note,
            }
        )
        self._store.save_request(updated)
        self.reviews[request_id] = decision
        return updated, None


class _Roster:
    """One synthetic individual reviewer, signed in with the preview token."""

    def __init__(self, email: str, slot: str) -> None:
        self.entries = {email: slot}

    def all(self) -> dict[str, str]:
        return dict(self.entries)

    def set_slot(self, email: str, slot: str) -> None:
        self.entries[email] = slot


class _Users:
    def __init__(self, email: str, password: str) -> None:
        self.records = {email: UserRecord(hash=hash_secret(password), created_at=datetime.now(UTC))}

    def password(self, username: str) -> UserRecord | None:
        return self.records.get(username)

    def set_password(self, username: str, record: UserRecord) -> None:
        self.records[username] = record

    def clear(self, username: str) -> None:
        self.records.pop(username, None)

    def session_floor(self, username: str) -> int:
        return 0


def _emails(now: datetime, *, originals: bool = False) -> list[RawEmail]:
    rows = (
        ("legit", "Rate request: Chennai to Singapore", 4),
        ("ambiguous", "Need a quote", 3),
        ("irrelevant", "Thanks", 2),
    )
    emails = [
        RawEmail(
            message_id=f"<{k}@client.example>",
            from_address=_CLIENT,
            subject=s,
            body_text=k,
            received_at=now - timedelta(hours=h),
        )
        for k, s, h in rows
    ]
    if originals and preview_guard.preview_enabled(os.environ):
        emails += [
            RawEmail(
                message_id=f"<orig-{name}@other{i}.example>",
                from_address=f"someone{i}@other{i}.example",
                subject=f"Need a quote ({name})",
                body_text="ambiguous",
                received_at=now - timedelta(minutes=20 + i),
            )
            for i, name in enumerate(_ORIGINAL_SCENARIOS)
        ]
    return emails


def build(*, originals: bool = False) -> tuple[LiveSession, _Source]:
    now = datetime.now(UTC)
    settings = load_settings()
    demo = settings.demo.model_copy(
        update={"startup_mode": "operations", "operations_since": now - timedelta(days=1)}
    )
    source = _Source(_emails(now, originals=originals))
    session = LiveSession(
        settings.model_copy(
            update={
                "demo": demo,
                "gmail": settings.gmail.model_copy(
                    update={"approver_address": "approver@preview.invalid"}
                ),
            }
        ),
        source=source,
        extractor=_Extractor(),  # type: ignore[arg-type]
        durable=_PreviewStore(),
        account=GmailAccount(
            account_id=_SLOT,
            address="desk@preview.invalid",
            read_token_path=Path("/dev/null"),
            send_token_path=Path("/dev/null"),
            credential_source="hosted",
        ),
    )
    session.poll()
    if originals:
        # The session takes a few messages a poll; settle until every scenario message is in.
        for _ in range(20):
            before = len(session.requests)
            session.poll()
            if len(session.requests) == before:
                break
    return session, source


def _counts(session: LiveSession) -> dict[str, Any]:
    snap = live_serialize.snapshot(session, now=datetime.now(UTC))
    counts: Any = snap["counts"]
    rows: Any = snap["requests"]
    return {
        "received": counts["received"],
        "pending": counts["pending"],
        "quoted": counts["quoted"],
        "closed": counts["closed"],
        "open_rows": sorted(r["status"]["state"] for r in rows),
    }


def check() -> dict[str, Any]:
    session, _ = build()
    out: dict[str, Any] = {"arrival": _counts(session)}
    session.poll()  # the same three emails delivered again
    out["after_redelivery"] = _counts(session)
    held = next(r for r in session.requests.values() if r.manual_review_notes)
    revision = session.reconciliation_revision(held.request_id)
    assert revision is not None
    session.confirm_enquiry(held.request_id, by=_REVIEWER, expected_revision=revision)
    out["after_confirmation"] = _counts(session)
    session.poll()
    out["after_confirmation_and_redelivery"] = _counts(session)
    session.resolve_manual_review(held.request_id, by=_REVIEWER, note="Handled")
    out["after_resolution"] = _counts(session)
    out["emails_sent"] = 0  # DisabledEmailSink would have raised on any send
    return out


def main(argv: list[str]) -> int:
    mode = argv[0] if argv else ""
    env = os.environ
    if not preview_guard.preview_enabled(env):
        print("Refusing to run: the synthetic desk only runs with TRANSLOG_PREVIEW=true.")
        return 2
    refusal = preview_guard.enforce(
        env, live=False, public_bind=env.get("HOST", "127.0.0.1") not in ("127.0.0.1", "localhost")
    )
    if refusal:
        print(refusal)
        return 2
    if mode == "check":
        import json

        print(json.dumps(check(), indent=1))
        return 0
    if mode == "serve":
        from translog_quote.interface.web.server import DemoServer

        session, _ = build(originals=True)
        port = int(env.get("PORT", "8765"))
        server = DemoServer(
            (env.get("HOST", "127.0.0.1"), port), session._settings, live_session=session
        )
        # One synthetic individual reviewer, whose password is the preview token: confirming an
        # enquiry needs an individual sign-in, and the shared token is refused for it.
        server.roster_store = _Roster(_REVIEWER, _SLOT)
        server.user_store = _Users(_REVIEWER, env["TRANSLOG_DASHBOARD_TOKEN"])
        print(f"synthetic desk on {port}", flush=True)
        server.serve_forever()
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

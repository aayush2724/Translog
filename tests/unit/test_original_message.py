"""The original customer message behind a held request, read on demand for the person deciding.

Gmail is a scripted fake and every response is synthetic: nothing here opens a socket, reads a
real mailbox or sends mail. The session runs on the in-memory store, so "no writes" is a direct
comparison of the store before and after.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tests.unit.test_active_exit_paths import _live
from tests.unit.test_gmail_email_source import MAILBOX, FakeTransport, b64, headers, message
from tests.unit.test_redis_store import _request, _thread
from tests.unit.test_reply_gate_and_extraction_isolation import _ops_browser

from translog_quote.adapters.email import GmailEmailSource
from translog_quote.adapters.email.gmail import _Unauthorized
from translog_quote.adapters.store import InMemoryStore
from translog_quote.domain.conversation.reconciliation import IntentConfirmation
from translog_quote.domain.email import RawEmail
from translog_quote.domain.email.original import (
    BODY_LIMIT_CHARS,
    OriginalMessage,
    gmail_message_url,
    gmail_search_url,
)
from translog_quote.domain.workflow import RequestState
from translog_quote.errors import PermanentFailure, TransientFailure
from translog_quote.interface.web import live_serialize, server
from translog_quote.interface.web.live_session import LiveSequenceError

MID = "<enquiry-1@mail.example.com>"
GID = "18f0a1b2c3d4e5f6"
RID = "f:held"
NOTE = "Quotation intent or original conversation requires review: details unclear."
LEGACY = "Quotation intent or original conversation requires review; no shipment inferred."
SECRET = "SECRET-BODY-4417 500 kg of widgets BOM to JFK"
KEY = "signing-key-for-tests"


# --- the Gmail lookup ------------------------------------------------------------------------


def gmail(responses: dict[str, Any]) -> tuple[GmailEmailSource, FakeTransport]:
    transport = FakeTransport(responses)
    return GmailEmailSource(transport, mailbox_address=MAILBOX, query="in:inbox"), transport


def found(msg: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    msg = msg or message(gmail_id=GID)
    return {
        "profile": {"emailAddress": MAILBOX},
        "messages": {"messages": [{"id": msg["id"]}]},
        f"messages/{msg['id']}": msg,
        **extra,
    }


def test_a_normal_email_is_read_with_sender_subject_time_and_text() -> None:
    source, transport = gmail(found())
    original = source.read_original(MID)
    assert original.found and original.reason is None
    assert original.from_address == "client@example.com"
    assert original.subject == "Air freight enquiry BOM to JFK"
    assert original.body_text == "500 kg general cargo, BOM to JFK, 2 pcs."
    assert original.received_at == datetime(2026, 8, 26, 4, 45, tzinfo=UTC)
    assert original.attachments == ()
    assert original.gmail_url == (f"https://mail.google.com/mail/?authuser={MAILBOX}#all/{GID}")
    assert [c[0] for c in transport.calls] == ["profile", "messages", f"messages/{GID}"]
    assert transport.calls[1][1] == {
        "q": "rfc822msgid:enquiry-1@mail.example.com",
        "maxResults": "2",
    }


def test_the_lookup_touches_no_intake_state() -> None:
    source, _ = gmail(found())
    before = (
        source.last_gets,
        dict(source.last_skips),
        dict(source.terminal_skips),
        source.last_examined_ceiling,
        source.mailbox_revision,
        source.provider_metadata(MID),
    )
    source.read_original(MID)
    source.read_original(MID)
    after = (
        source.last_gets,
        dict(source.last_skips),
        dict(source.terminal_skips),
        source.last_examined_ceiling,
        source.mailbox_revision,
        source.provider_metadata(MID),
    )
    assert after == before
    assert source.facts_for(MID).attachments == ()


@pytest.mark.parametrize(
    "listing",
    [
        {"messages": []},
        {},
    ],
)
def test_a_missing_message_is_unavailable_with_a_search_link_only(listing: dict[str, Any]) -> None:
    source, transport = gmail({"profile": {"emailAddress": MAILBOX}, "messages": listing})
    original = source.read_original(MID)
    assert not original.found and original.reason == "not_found"
    assert original.body_text == "" and original.gmail_url is None
    assert original.gmail_search_url == (
        f"https://mail.google.com/mail/?authuser={MAILBOX}"
        "#search/rfc822msgid%3Aenquiry-1%40mail.example.com"
    )
    assert all(not c[0].startswith("messages/") for c in transport.calls)


@pytest.mark.parametrize(
    "listing",
    [
        {"messages": [{"id": "aaa"}, {"id": "bbb"}]},
        {"messages": [{"id": "aaa"}], "nextPageToken": "more"},
    ],
)
def test_more_than_one_match_is_refused_not_guessed(listing: dict[str, Any]) -> None:
    source, transport = gmail({"profile": {"emailAddress": MAILBOX}, "messages": listing})
    original = source.read_original(MID)
    assert not original.found and original.reason == "ambiguous"
    assert original.body_text == ""
    assert all(not c[0].startswith("messages/") for c in transport.calls)


def test_a_match_whose_own_message_id_differs_is_not_shown() -> None:
    other = message(
        gmail_id=GID,
        payload={
            "mimeType": "text/plain",
            "headers": headers(**{"Message-ID": "<someone-else@mail.example.com>"}),
            "body": {"data": b64(SECRET)},
        },
    )
    original = gmail(found(other))[0].read_original(MID)
    assert not original.found and original.reason == "not_found"
    assert SECRET not in repr(original)


def test_an_attachment_only_message_has_no_text_and_lists_its_files() -> None:
    msg = message(
        gmail_id=GID,
        payload={
            "mimeType": "multipart/mixed",
            "headers": headers(),
            "parts": [
                {
                    "mimeType": "application/pdf",
                    "filename": "rfq‮gnp.exe.pdf",
                    "body": {"attachmentId": "att-1", "size": 1234},
                }
            ],
        },
    )
    source, transport = gmail(found(msg))
    original = source.read_original(MID)
    assert original.found and original.body_text == ""
    assert original.attachments == ("rfqgnp.exe.pdf",)  # the bidi override is stripped
    assert not any("attachments" in c[0] for c in transport.calls)  # never opened


def test_a_message_with_nothing_readable_is_unavailable() -> None:
    msg = message(
        gmail_id=GID,
        payload={"mimeType": "multipart/alternative", "headers": headers(), "parts": []},
    )
    original = gmail(found(msg))[0].read_original(MID)
    assert not original.found and original.reason == "unreadable"


def test_html_mail_is_reduced_to_text_and_a_literal_script_stays_inert_text() -> None:
    html = message(
        gmail_id=GID,
        payload={
            "mimeType": "text/html",
            "headers": headers(),
            "body": {
                "data": b64("<p>Need a <b>quote</b></p><script>alert(1)</script><a href='x'>y</a>")
            },
        },
    )
    text = gmail(found(html))[0].read_original(MID).body_text
    assert "<script" not in text.lower() and "<b>" not in text and "<p>" not in text
    plain = message(
        gmail_id=GID,
        payload={
            "mimeType": "text/plain",
            "headers": headers(),
            "body": {"data": b64("<img src=x onerror=alert(1)>\n<script>alert(2)</script>")},
        },
    )
    literal = gmail(found(plain))[0].read_original(MID).body_text
    assert literal == "<img src=x onerror=alert(1)>\n<script>alert(2)</script>"  # data, not markup


def test_a_very_long_message_is_cut_and_says_so() -> None:
    long_body = message(
        gmail_id=GID,
        payload={
            "mimeType": "text/plain",
            "headers": headers(),
            "body": {"data": b64("x" * (BODY_LIMIT_CHARS + 500))},
        },
    )
    original = gmail(found(long_body))[0].read_original(MID)
    assert len(original.body_text) == BODY_LIMIT_CHARS and original.body_truncated


@pytest.mark.parametrize(
    "bad",
    [
        "no-angle-brackets@x",
        "<a b@x>",
        "<a@x> OR in:anywhere",
        "<a@x>\nOR x",
        "<a{b}@x>",
        "<" + "a" * 400 + "@x>",
        "",
    ],
)
def test_an_unvetted_message_id_is_never_put_in_a_search(bad: str) -> None:
    source, transport = gmail(found())
    original = source.read_original(bad)
    assert not original.found and original.reason == "no_message_id"
    assert original.gmail_search_url is None
    assert transport.calls == []


def test_another_mailboxs_token_reads_nothing() -> None:
    source, transport = gmail({"profile": {"emailAddress": "someone.else@example.com"}})
    original = source.read_original(MID)
    assert not original.found and original.reason == "mailbox_mismatch"
    assert [c[0] for c in transport.calls] == ["profile"]
    assert "someone.else" not in repr(original)


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (_Unauthorized("expired"), "auth"),
        (TransientFailure("down"), "gmail_unavailable"),
        (PermanentFailure("boom"), "gmail_unavailable"),
    ],
)
def test_gmail_failures_are_unavailable_with_a_fixed_reason(
    failure: Exception, reason: str
) -> None:
    source, _ = gmail({"profile": failure})
    original = source.read_original(MID)
    assert not original.found and original.reason == reason
    assert "expired" not in repr(original) and "boom" not in repr(original)


def test_links_are_built_only_from_vetted_parts() -> None:
    assert gmail_message_url(MAILBOX, GID) is not None
    assert gmail_message_url(MAILBOX, "../x") is None
    assert gmail_message_url("", GID) is None
    assert gmail_search_url(MAILBOX, "<a@x> OR y") is None
    url = gmail_search_url(MAILBOX, "<a+b@x.y>")
    assert url is not None and "#search/rfc822msgid%3Aa%2Bb%40x.y" in url


# --- the session: eligibility, cache, no side effects ----------------------------------------


class LookupSource:
    """Stands in for the Gmail source: counts lookups, returns a scripted answer."""

    def __init__(self, answer: OriginalMessage | None = None) -> None:
        self.answer = answer or FOUND
        self.lookups: list[str] = []

    def fetch_new(self, *, since: object = None) -> tuple[RawEmail, ...]:
        raise AssertionError("viewing an original must never poll")

    def read_original(self, message_id: str) -> OriginalMessage:
        self.lookups.append(message_id)
        return self.answer


FOUND = OriginalMessage(
    found=True,
    from_address="client@example.com",
    subject="Quote please",
    received_at=datetime(2026, 12, 1, 9, 30, tzinfo=UTC),
    body_text=f"Hello,\n{SECRET}\n\nThanks",
    gmail_url=f"https://mail.google.com/mail/?authuser={MAILBOX}#all/{GID}",
    gmail_search_url=f"https://mail.google.com/mail/?authuser={MAILBOX}#search/rfc822msgid%3Ax",
)


def snapshot(store: InMemoryStore) -> str:
    """Everything the in-memory store holds, as text (its lock is not data)."""
    return json.dumps(
        {
            "requests": {k: v.model_dump_json() for k, v in store._requests.items()},
            "threads": {k: v.model_dump_json() for k, v in store._threads.items()},
            "drafts": {k: v.model_dump_json() for k, v in store._drafts.items()},
            "delivery": store._delivery,
            "claims": sorted(store._claims),
        },
        sort_keys=True,
    )


DESK = threading.Lock()


def read_view(
    session: Any, rid: str = RID, *, authorize: Any = None, lock: Any = None
) -> dict[str, Any]:
    return session.original_message(rid, lock=lock or DESK, authorize=authorize or (lambda: True))  # type: ignore[no-any-return]


def held_session(source: LookupSource | None = None, *rids: str, note: bool = True):  # type: ignore[no-untyped-def]
    store = InMemoryStore()
    for rid in rids or (RID,):
        store.save_request(
            _request(
                rid,
                state=RequestState.MANUAL_REVIEW,
                manual_review_notes=(NOTE,) if note else ("Rates unavailable.",),
            )
        )
        store.save_thread(_thread(rid, MID))
    session, sink = _live(_ops_browser(), store, source=source or LookupSource())
    return session, store, sink


def test_a_held_request_shows_the_original_found_by_its_message_id() -> None:
    source = LookupSource()
    session, _, _ = held_session(source)
    view = read_view(session, RID)
    assert source.lookups == [MID]
    assert view["status"] == "found" and view["source"] == "gmail"
    assert view["from"] == "client@example.com" and view["subject"] == "Quote please"
    assert view["received_at"] == "2026-12-01T09:30:00+00:00"
    assert view["body_text"] == f"Hello,\n{SECRET}\n\nThanks"  # line breaks kept
    assert view["message"] is None and view["attachments"] == []
    assert str(view["gmail_url"]).startswith("https://mail.google.com/mail/?authuser=")


def test_viewing_is_read_only_and_changes_nothing_anywhere() -> None:
    source = LookupSource()
    session, store, sink = held_session(source)
    before = (snapshot(store), len(session.audit.events), session.requests[RID].state)
    read_view(session, RID)
    read_view(session, RID)
    assert snapshot(store) == before[0]  # no write of any kind to the store
    assert len(session.audit.events) == before[1]  # nothing audited
    assert session.requests[RID].state is before[2]
    assert not sink.sent
    assert SECRET not in json.dumps(
        store.__dict__, default=repr
    )  # the body is nowhere in the store


def test_a_second_open_is_served_from_memory_not_fetched_again() -> None:
    source = LookupSource()
    session, _, _ = held_session(source)
    first = read_view(session, RID)
    assert read_view(session, RID) == first
    assert source.lookups == [MID]


def test_the_cache_is_bounded_and_drops_the_oldest() -> None:
    source = LookupSource()
    rids = tuple(f"f:held{i}" for i in range(4))
    session, _, _ = held_session(source, *rids)
    session.ORIGINAL_CACHE_MAX = 2
    for rid in rids:
        read_view(session, rid)
    assert len(session._original_cache) == 2
    assert [k[0] for k in session._original_cache] == ["f:held2", "f:held3"]
    source.lookups.clear()
    read_view(session, "f:held3")  # still cached
    assert source.lookups == []
    read_view(session, "f:held0")  # evicted: asked again
    assert source.lookups == [MID]


def test_an_unavailable_answer_is_not_cached_so_retry_asks_again() -> None:
    source = LookupSource(OriginalMessage.unavailable("gmail_unavailable"))
    session, _, _ = held_session(source)
    view = read_view(session, RID)
    assert view["status"] == "unavailable" and view["reason"] == "gmail_unavailable"
    assert "body_text" not in view and "try again" in str(view["message"]).lower()
    assert not session._original_cache
    read_view(session, RID)
    assert len(source.lookups) == 2


@pytest.mark.parametrize(
    "reason", ["not_found", "ambiguous", "unreadable", "auth", "no_message_id"]
)
def test_every_unavailable_reason_is_explained_without_inventing_content(reason: str) -> None:
    session, _, _ = held_session(LookupSource(OriginalMessage.unavailable(reason)))  # type: ignore[arg-type]
    view = read_view(session, RID)
    assert view["status"] == "unavailable" and view["reason"] == reason
    assert view["message"] and "body_text" not in view and view["attachments"] == []


def test_a_source_that_cannot_look_up_says_so() -> None:
    session, _, _ = held_session(SimpleNamespace())  # type: ignore[arg-type]
    view = read_view(session, RID)
    assert view["status"] == "unavailable" and view["reason"] == "unsupported"


def test_an_attachment_only_original_says_the_body_is_unavailable_and_lists_files() -> None:
    answer = OriginalMessage(
        found=True,
        from_address="client@example.com",
        subject="RFQ",
        received_at=datetime(2026, 12, 1, tzinfo=UTC),
        attachments=("rfq.pdf",),
    )
    view = read_view(held_session(LookupSource(answer))[0])
    assert view["status"] == "found" and view["body_text"] == ""
    assert view["attachments"] == ["rfq.pdf"]
    assert "no readable text" in str(view["message"]) and "Open it in Gmail" in str(view["message"])


@pytest.mark.parametrize("reason", ["gmail_unavailable", "auth", "not_found", "ambiguous"])
def test_a_copy_the_desk_holds_in_memory_is_never_served_in_gmails_place(reason: str) -> None:
    session, _, _ = held_session(LookupSource(OriginalMessage.unavailable(reason)))  # type: ignore[arg-type]
    session.requests[RID].enquiry = RawEmail(
        message_id=MID,
        from_address="client@example.com",
        subject="Quote please",
        body_text=SECRET,
        received_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    view = read_view(session, RID)
    assert view["status"] == "unavailable" and SECRET not in json.dumps(view)


@pytest.mark.parametrize("settled", ["ordinary", "confirmed", "unknown"])
def test_only_a_message_awaiting_its_decision_can_be_read(settled: str) -> None:
    source = LookupSource()
    session, _, _ = held_session(source, note=settled != "ordinary")
    if settled == "confirmed":
        session.requests[RID].intent_confirmation = IntentConfirmation(
            by="sam@example.test", at=datetime.now(UTC), evidence_ids=(MID,)
        )
    rid = "f:nope" if settled == "unknown" else RID
    with pytest.raises(LiveSequenceError):
        read_view(session, rid)
    assert source.lookups == []


# --- who may read it: the handler ------------------------------------------------------------


def handler(username: str | None, *, slot: str | None = None, live: Any = None):  # type: ignore[no-untyped-def]
    sent: list[tuple[dict[str, object], int]] = []
    calls: list[str] = []

    def original_message(rid: str, *, lock: Any, authorize: Any) -> dict[str, object]:
        calls.append(rid)
        assert authorize() is True
        return {"status": "found", "body_text": SECRET}

    cookie = (
        f"{server._SESSION_COOKIE}={server._mint_user_session(KEY, username)}"
        if username
        else f"{server._SESSION_COOKIE}={server._mint_session(KEY)}"
    )
    stub = SimpleNamespace(
        headers={"Cookie": cookie},
        _demo=SimpleNamespace(
            live=live or SimpleNamespace(original_message=original_message),
            lock=__import__("threading").Lock(),
            server_address=("0.0.0.0", 8080),
            session_floor=lambda _user: 0,
        ),
        _dashboard_credential=lambda: SimpleNamespace(key=KEY),
        _roster_allows=lambda _user: (
            True
        ),  # the roster check is exercised in test_roster_session_revocation
        _floor_unavailable=False,
        _session_allows=lambda user, cookie: server.DemoRequestHandler._session_allows(
            stub, user, cookie
        ),
        _send_unauthorized=lambda: server.DemoRequestHandler._send_unauthorized(stub),
        _session_slot=lambda: slot,
        _live_history_scope_allows=lambda *a: True,
        _send_json=lambda payload, status=200: sent.append((payload, status)),
    )
    stub._individual_session_ok = lambda: server.DemoRequestHandler._individual_session_ok(stub)
    stub._require_individual = lambda body, what="decide on this message", **kwargs: (
        server.DemoRequestHandler._require_individual(stub, body, what, **kwargs)
    )
    return stub, sent, calls


def read(stub: Any, request_id: str = "g:R-1") -> None:
    server.DemoRequestHandler._do_live_original(stub, f"request_id={request_id}")


def test_an_individual_reads_the_original_of_their_own_mailbox() -> None:
    stub, sent, calls = handler("sam@example.test", slot="g")
    read(stub)
    assert sent == [({"status": "found", "body_text": SECRET}, 200)] and calls == ["g:R-1"]


def test_the_shared_password_cannot_read_any_original() -> None:
    for slot in (None, "g"):
        stub, sent, calls = handler(None, slot=slot)
        read(stub)
        assert sent[0][1] == 403 and "own account" in str(sent[0][0]["error"])
        assert sent[0][0]["reason"] == "individual_session_required"
        assert "original message" in str(sent[0][0]["error"]) and SECRET not in json.dumps(sent)
        assert calls == []


def test_another_mailboxs_original_is_refused_before_any_lookup() -> None:
    stub, sent, calls = handler("sam@example.test", slot="g")
    read(stub, "f:held")
    assert sent == [({"error": "unauthorized", "reason": "original_unavailable"}, 403)]
    assert calls == []
    unresolved, sent2, calls2 = handler("sam@example.test", slot="\0unresolved")
    read(unresolved, "g:R-1")
    assert sent2 == [({"error": "unauthorized", "reason": "original_unavailable"}, 403)]
    assert calls2 == []


def test_public_original_without_a_credential_is_refused() -> None:
    stub, sent, calls = handler("sam@example.test", slot="g")
    stub._dashboard_credential = lambda: None
    read(stub)
    assert sent == [({"error": "unauthorized", "reason": "original_unavailable"}, 403)]
    assert calls == []


def test_invalid_individual_session_is_refused_before_lookup() -> None:
    stub, sent, calls = handler("sam@example.test", slot="g")
    stub.headers = {"Cookie": "translog_session=invalid"}
    read(stub)
    assert sent[0][1] == 403
    assert sent[0][0]["reason"] == "individual_session_required"
    assert calls == []


def test_a_missing_request_id_and_an_ineligible_request_are_refused_in_words() -> None:
    stub, sent, calls = handler("sam@example.test", slot="g")
    server.DemoRequestHandler._do_live_original(stub, "")
    assert sent[0][1] == 400 and calls == []

    def refuse(rid: str, **_: object) -> dict[str, object]:
        raise LiveSequenceError("The original is shown only for a message awaiting Confirm")

    stub2, sent2, _ = handler(
        "sam@example.test", slot="g", live=SimpleNamespace(original_message=refuse)
    )
    read(stub2)
    assert sent2[0][1] == 409


def test_the_decision_endpoints_keep_their_own_wording() -> None:
    stub, sent, _ = handler(None, slot="g")
    assert stub._require_individual({}) is False
    assert "to decide on this message" in str(sent[0][0]["error"])


# --- the snapshot never carries a held message's text ----------------------------------------


def held_detail(*, shared_view: bool = True) -> dict[str, Any]:
    session, _, _ = held_session()
    request = session.requests[RID]
    mail = RawEmail(
        message_id=MID,
        from_address="client@example.com",
        subject="Quote please",
        body_text=SECRET,
        received_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    request.enquiry = mail
    request.latest_email = mail
    request.late_messages = [mail]
    return live_serialize.request_detail(session, request)


def test_a_held_requests_detail_keeps_sender_and_subject_but_withholds_every_body() -> None:
    detail = held_detail()
    assert detail["intent_decision_open"] is True
    assert SECRET not in json.dumps(detail)  # not in memory-derived fields either
    for key in ("enquiry", "latest_email"):
        assert detail[key]["from"] == "client@example.com"
        assert detail[key]["subject"] == "Quote please"
        assert detail[key]["body_text"] is None and detail[key]["body_withheld"] is True
    assert detail["late_messages"][0]["body_withheld"] is True


def test_an_ordinary_requests_detail_still_shows_its_email() -> None:
    session, _, _ = held_session(note=False)
    request = session.requests[RID]
    request.enquiry = RawEmail(
        message_id=MID,
        from_address="client@example.com",
        subject="s",
        body_text=SECRET,
        received_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    detail = live_serialize.request_detail(session, request)
    assert detail["intent_decision_open"] is False
    assert detail["enquiry"]["body_text"] == SECRET and "body_withheld" not in detail["enquiry"]


# --- wording ---------------------------------------------------------------------------------


@pytest.mark.parametrize("fields", [0, 3])
def test_the_legacy_note_is_reworded_by_what_was_actually_found(fields: int) -> None:
    text = live_serialize.display_note(LEGACY, fields)
    assert "no shipment inferred" not in text and "Quotation intent" in text
    assert "genuine quotation request" in text and "Nothing was priced or sent" in text
    if fields:
        assert "were found" in text
    else:
        assert "No usable shipment details" in text and "Read the original" in text


def test_other_notes_are_untouched_and_stored_records_are_not_rewritten() -> None:
    assert live_serialize.display_note(NOTE, 2) == NOTE
    store = InMemoryStore()
    store.save_request(
        _request(RID, state=RequestState.MANUAL_REVIEW, manual_review_notes=(LEGACY,))
    )
    store.save_thread(_thread(RID, MID))
    session, _ = _live(_ops_browser(), store, source=LookupSource())
    request = session.requests[RID]
    before = snapshot(store)
    detail = live_serialize.request_detail(session, request)
    assert "no shipment inferred" not in " ".join(detail["manual_review_notes"])
    assert request.manual_review_notes == (LEGACY,)  # the record keeps what was written
    assert detail["intent_review_required"] is True and detail["intent_decision_open"] is True
    assert snapshot(store) == before
    summary = live_serialize.request_summary(session, request, None)
    assert "no shipment inferred" not in " ".join(summary["manual_review_notes"])
    assert "unreadable" in str(summary["not_enquiry_reason"]) and "Read the original" in str(
        summary["not_enquiry_reason"]
    )


# --- the Gmail call runs outside the desk lock; concurrency; state changes ----------------------


class Gate(LookupSource):
    """A lookup that blocks until released, and records how many ran at once."""

    def __init__(self, answer: OriginalMessage | None = None) -> None:
        super().__init__(answer)
        self.release = threading.Event()
        self.entered = threading.Event()
        self.running = 0
        self.peak = 0
        self.guard = threading.Lock()
        self.lock_was_held: list[bool] = []

    def read_original(self, message_id: str) -> OriginalMessage:
        with self.guard:
            self.running += 1
            self.peak = max(self.peak, self.running)
            self.lookups.append(message_id)
            self.lock_was_held.append(DESK.locked())
        self.entered.set()
        self.release.wait(10)
        with self.guard:
            self.running -= 1
        return self.answer


def run_threads(n: int, target: Any) -> list[Any]:
    out: list[Any] = [None] * n

    def work(i: int) -> None:
        try:
            out[i] = target(i)
        except Exception as exc:  # collected for the assertions
            out[i] = exc

    threads = [threading.Thread(target=work, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    return out, threads  # type: ignore[return-value]


def test_a_slow_gmail_never_holds_the_desk_lock() -> None:
    gate = Gate()
    session, _, _ = held_session(gate)
    out, threads = run_threads(1, lambda i: read_view(session))
    assert gate.entered.wait(5)
    # While Gmail is "slow", the desk lock is free: a poll or another action can take it at once.
    assert DESK.acquire(timeout=1), "the desk lock was held during the Gmail call"
    DESK.release()
    assert gate.lock_was_held == [False]
    gate.release.set()
    for t in threads:
        t.join(5)
    assert out[0]["status"] == "found"


def test_concurrent_opens_of_one_message_share_a_single_gmail_lookup() -> None:
    gate = Gate()
    session, _, _ = held_session(gate)
    out, threads = run_threads(8, lambda i: read_view(session))
    assert gate.entered.wait(5)
    gate.release.set()
    for t in threads:
        t.join(5)
    assert len(gate.lookups) == 1
    assert all(isinstance(o, dict) and o["status"] == "found" for o in out)
    assert len(session._original_cache) == 1 and not session._original_flights


def test_a_burst_across_many_messages_is_bounded_and_the_cache_stays_consistent() -> None:
    gate = Gate()
    rids = tuple(f"f:held{i}" for i in range(6))
    session, _, _ = held_session(gate, *rids)
    session.ORIGINAL_CACHE_MAX = 4
    out, threads = run_threads(6, lambda i, s=session: read_view(s, rids[i]))
    assert gate.entered.wait(5)
    import time

    time.sleep(0.2)
    assert gate.peak <= session.ORIGINAL_CONCURRENCY  # never more than two at Gmail at once
    gate.release.set()
    for t in threads:
        t.join(10)
    assert all(isinstance(o, dict) and o["status"] == "found" for o in out)
    assert len(session._original_cache) <= 4 and not session._original_flights


def test_followers_give_up_with_unavailable_if_the_first_lookup_hangs() -> None:
    gate = Gate()
    session, _, _ = held_session(gate)
    session.ORIGINAL_WAIT_SECONDS = 0.2
    out, threads = run_threads(1, lambda i: read_view(session))
    assert gate.entered.wait(5)
    follower = read_view(session)
    assert follower["status"] == "unavailable" and follower["reason"] == "gmail_unavailable"
    gate.release.set()
    for t in threads:
        t.join(5)
    assert len(gate.lookups) == 1


class Raising(LookupSource):
    def __init__(self, exc: Exception) -> None:
        super().__init__()
        self.exc = exc

    def read_original(self, message_id: str) -> OriginalMessage:
        self.lookups.append(message_id)
        raise self.exc


@pytest.mark.parametrize(
    "exc", [TimeoutError("t"), ConnectionError("c"), RuntimeError("SECRET-ERR")]
)
def test_a_lookup_that_raises_is_unavailable_and_leaks_nothing(exc: Exception) -> None:
    session, _, _ = held_session(Raising(exc))
    result = read_view(session)
    assert result["status"] == "unavailable" and result["reason"] == "gmail_unavailable"
    assert "SECRET-ERR" not in json.dumps(result)
    assert not session._original_cache and not session._original_flights
    assert DESK.acquire(timeout=1)
    DESK.release()  # the desk lock was never left held
    assert session._original_slots.acquire(timeout=1)  # nor the lookup slot
    session._original_slots.release()


def test_the_lookup_gives_up_between_gmail_calls_after_its_deadline() -> None:
    from translog_quote.adapters.email import gmail as gmail_module

    clock = iter([0.0, 0.0, gmail_module.ORIGINAL_LOOKUP_SECONDS + 1, 999.0, 999.0])
    transport = FakeTransport(found())
    source = GmailEmailSource(
        transport, mailbox_address=MAILBOX, query="in:inbox", monotonic=lambda: next(clock)
    )
    original = source.read_original(MID)
    assert not original.found and original.reason == "gmail_unavailable"
    assert [c[0] for c in transport.calls] == ["profile", "messages"]  # no fetch once out of time


def test_the_token_is_refreshed_once_however_many_threads_ask() -> None:
    import time

    from translog_quote.adapters.email.gmail import HttpxGmailTransport

    transport = HttpxGmailTransport(token_provider=lambda: None, timeout_seconds=5, max_retries=0)  # type: ignore[arg-type,return-value]
    refreshes: list[int] = []

    def slow_refresh() -> str:
        refreshes.append(1)
        time.sleep(0.1)
        return "token"

    transport._refresh_access_token = slow_refresh  # type: ignore[method-assign]
    out, threads = run_threads(8, lambda i: transport._ensure_access_token())
    for t in threads:
        t.join(5)
    assert out == ["token"] * 8 and len(refreshes) == 1


def test_a_request_decided_while_gmail_is_read_shows_and_caches_nothing() -> None:
    gate = Gate()
    session, _, _ = held_session(gate)
    out, threads = run_threads(1, lambda i: read_view(session))
    assert gate.entered.wait(5)
    session.requests[RID].intent_confirmation = IntentConfirmation(
        by="sam@example.test", at=datetime.now(UTC), evidence_ids=(MID,)
    )
    gate.release.set()
    for t in threads:
        t.join(5)
    assert isinstance(out[0], LiveSequenceError)
    assert not session._original_cache and SECRET not in repr(out[0])


def test_a_request_removed_or_repointed_while_gmail_is_read_shows_nothing() -> None:
    for change in ("removed", "repointed"):
        gate = Gate()
        session, _, _ = held_session(gate)
        out, threads = run_threads(1, lambda i, s=session: read_view(s))
        assert gate.entered.wait(5)
        if change == "removed":
            del session.requests[RID]
        else:
            session.requests[RID].messages = ["<another@x>"]
            session.requests[RID].enquiry = None
        gate.release.set()
        for t in threads:
            t.join(5)
        assert isinstance(out[0], LiveSequenceError), change
        assert not session._original_cache, change


def test_authority_withdrawn_before_or_during_the_lookup_shows_nothing() -> None:
    gate = Gate()
    session, _, _ = held_session(gate)
    with pytest.raises(LiveSequenceError):
        read_view(session, authorize=lambda: False)
    assert gate.lookups == []  # refused before any Gmail call
    gate.release.set()
    answers = iter([True, False])  # allowed at the start, withdrawn by the time Gmail answered
    with pytest.raises(LiveSequenceError):
        read_view(session, authorize=lambda: next(answers))
    assert len(gate.lookups) == 1 and not session._original_cache
    # A cached message is also behind the check: a caller who lost their right gets nothing.
    session2, _, _ = held_session(Gate())
    session2._source.release.set()
    read_view(session2)
    with pytest.raises(LiveSequenceError):
        read_view(session2, authorize=lambda: False)


def test_the_handler_reruns_its_own_checks_and_refuses_a_changed_caller() -> None:
    stub, sent, calls = handler("sam@example.test", slot="g")
    seen: list[bool] = []

    def original_message(rid: str, *, lock: Any, authorize: Any) -> dict[str, object]:
        seen.append(authorize())  # before the Gmail call
        stub._session_slot = lambda: "f"  # the roster changed meanwhile
        seen.append(authorize())  # after it
        if not seen[-1]:
            raise LiveSequenceError("The request changed while its original was being read")
        return {"status": "found"}

    stub._demo.live = SimpleNamespace(original_message=original_message)
    read(stub)
    assert seen == [True, False] and sent[0][1] == 409 and calls == []
    shared, sent2, _ = handler(None, slot="g")
    read(shared)
    assert sent2[0][1] == 403

"""The POC web server. Standard library only, local by default.

One `DemoSession` per process, three whitelisted static files, and a fixed set
of demonstration actions. There is deliberately nothing else: no upload, no
redirect, no proxying, no path arithmetic on request URLs — a request either
matches an entry in a literal table or it is a 404.

Credentials cannot reach the browser through this module. Handlers only ever
serialise pipeline outcomes via `serialize`, which cannot see `Settings`, and
the static files are committed source with no templating step to leak into.
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import http.cookies
import json
import os
import signal
import threading
import time
from datetime import date, datetime, timedelta
from datetime import time as time_of_day
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, unquote, urlencode

from translog_quote.domain.quotation import NotADecision
from translog_quote.errors import AutomationStateUnavailable, TranslogError
from translog_quote.interface.web import live_serialize, ops_summary, serialize, shadow_review
from translog_quote.interface.web.admin import AdminConsole, AdminRefused, Credential
from translog_quote.interface.web.admin_store import checked_operator, verify_secret
from translog_quote.interface.web.historical import (
    HistoricalProvider,
    HistoricalView,
    build_historical_provider,
)
from translog_quote.interface.web.live_poller import LivePoller
from translog_quote.interface.web.live_session import (
    LiveSequenceError,
    LiveSession,
    build_live_session,
)
from translog_quote.interface.web.multi_account_session import MultiAccountSession
from translog_quote.interface.web.onboarding import PENDING_TTL_SECONDS, Outcome, slots_payload
from translog_quote.interface.web.onboarding_store import OnboardingRefused
from translog_quote.interface.web.preview_guard import preview_enabled
from translog_quote.interface.web.roster_store import build_roster_store
from translog_quote.interface.web.session import DemoSequenceError, DemoSession
from translog_quote.interface.web.user_store import (
    SessionFloorUnavailableError,
    build_user_store,
)
from translog_quote.observability import describe_failure, get_logger, safe_id
from translog_quote.pipeline.outbound import DeliveryHeld

if TYPE_CHECKING:
    from collections.abc import Callable

    from translog_quote.config import Settings
    from translog_quote.interface.web.onboarding import OnboardingService
    from translog_quote.interface.web.roster_store import RosterStore
    from translog_quote.interface.web.user_store import UserStore

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765

_log = get_logger("interface.web.server")

_STATIC_DIR = Path(__file__).resolve().parent / "static"

#: The whole static surface. A literal table, not a directory walk: a path is
#: served because it is named here, so traversal has nothing to traverse.
_STATIC_FILES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
}

#: The live view's own files. A second table rather than entries in the first,
#: so the scripted POC's static surface is unchanged and the "closed whitelist"
#: test keeps meaning exactly what it meant.
_LIVE_FILES: dict[str, tuple[str, str]] = {
    "/": ("live.html", "text/html; charset=utf-8"),
    "/live.html": ("live.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/live.css": ("live.css", "text/css; charset=utf-8"),
    "/live.js": ("live.js", "text/javascript; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
}

#: The sign-in surface. Served WITHOUT authentication — it is how an operator
#: obtains the session in the first place — so it is a third table checked
#: before the auth gate, never merged into the gated ones. It carries no client
#: data: a static form, its stylesheets and script, and the shared brand icon.
#: `/app.css` is included because the login page reuses the dashboard's design
#: tokens and brand styles from it — WITHOUT it, every `var(--…)` on the page
#: falls back to nothing and the sign-in card renders unstyled. It is pure
#: public styling (committed source, no client data), so exposing it pre-auth is
#: safe. Every asset here is committed source; the CSP forbids inline
#: script/style, so the page's behaviour lives in `/login.js`, same origin.
_PUBLIC_FILES: dict[str, tuple[str, str]] = {
    "/login": ("login.html", "text/html; charset=utf-8"),
    "/login.html": ("login.html", "text/html; charset=utf-8"),
    "/signup": ("signup.html", "text/html; charset=utf-8"),
    "/signup.html": ("signup.html", "text/html; charset=utf-8"),
    "/signup.js": ("signup.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/login.css": ("login.css", "text/css; charset=utf-8"),
    "/login.js": ("login.js", "text/javascript; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
}

#: The HTML pages a browser navigates to (as opposed to `fetch`es). An
#: unauthenticated navigation is answered with a redirect to the sign-in page;
#: an unauthenticated `fetch` (everything else) is answered with a 401 the
#: dashboard script turns into the same redirect. Both are the SAME table the
#: gated static views serve, named here so the two rejection styles stay in one
#: place and never diverge.
_PAGE_PATHS: frozenset[str] = frozenset({"/", "/index.html", "/live.html"})

#: The admin console. Its sign-in surface is public like the dashboard's (a
#: static form and its script; `/app.css` and `/login.css` are already public);
#: the console itself and its script are gated behind the ADMIN session, which
#: an operator session never satisfies. `/admin.css` is plain committed styling.
_ADMIN_PUBLIC_FILES: dict[str, tuple[str, str]] = {
    "/admin/login": ("admin-login.html", "text/html; charset=utf-8"),
    "/admin-login.html": ("admin-login.html", "text/html; charset=utf-8"),
    "/admin-login.js": ("admin-login.js", "text/javascript; charset=utf-8"),
    "/admin.css": ("admin.css", "text/css; charset=utf-8"),
}
_ADMIN_FILES: dict[str, tuple[str, str]] = {
    "/admin": ("admin.html", "text/html; charset=utf-8"),
    "/admin.html": ("admin.html", "text/html; charset=utf-8"),
    "/admin.js": ("admin.js", "text/javascript; charset=utf-8"),
}
_ADMIN_PAGE_PATHS: frozenset[str] = frozenset({"/admin", "/admin.html"})

# These handlers only establish or clear a browser session. All other POSTs
# remain blocked in maintenance, including any new routes added later.
_MAINTENANCE_SESSION_POSTS = frozenset({"/login", "/logout", "/admin/login", "/admin/logout"})
_MAINTENANCE_NOTICE = (
    b'<p class="banner banner-amber" role="status">'
    b"Read-only maintenance. Automated processing and email delivery are paused. "
    b"You can review existing records and reports."
    b" Mailbox histories that are unavailable are excluded from reports; "
    b"report totals cover loaded mailboxes only."
    b"</p>"
)

#: Every admin action: rotating one of the two secrets. It names the person
#: making it and is audited; the validation lives in `AdminConsole`, never here.
_ADMIN_ACTIONS: frozenset[str] = frozenset({"secrets/rotate"})

#: The mailbox-slot actions of the admin console (hosted Gmail onboarding). A
#: separate table from `_ADMIN_ACTIONS` so "the rotation is the only secret
#: action" stays true; each one names a person, is audited by the service and
#: sits behind the same admin session and cross-site guard.
_MAILBOX_ACTIONS: frozenset[str] = frozenset(
    {"invite", "reauth", "disable", "enable", "disconnect"}
)

#: The employee-facing connect page. Public, like the sign-in surface, but
#: served only when onboarding is configured. Committed source, no client data.
_ONBOARD_FILES: dict[str, tuple[str, str]] = {
    "/onboard": ("onboard.html", "text/html; charset=utf-8"),
    "/onboard.html": ("onboard.html", "text/html; charset=utf-8"),
    "/onboard.css": ("onboard.css", "text/css; charset=utf-8"),
    "/onboard.js": ("onboard.js", "text/javascript; charset=utf-8"),
}

#: The binding cookie: set when the employee clicks "Connect with Google" and
#: required when Google redirects back, so a callback replayed from another
#: browser is refused. `SameSite=Lax` because the return is a cross-site
#: top-level navigation, which Strict cookies do not accompany.
_ONBOARD_COOKIE = "translog_onboard"  # noqa: S105 - cookie name, not a secret
_ONBOARD_COOKIE_PATH = "/onboard"
_MAX_CALLBACK_PARAM = 2048

#: Every action a browser may take. Each advances the session through the same
#: methods the tests drive; the approval boundary lives in the session and the
#: workflow behind it, never in this table.
_ACTIONS: dict[str, Callable[[DemoSession], None]] = {
    "approve-clarification": DemoSession.approve_clarification,
    "receive-reply": DemoSession.receive_reply,
    "search-rates": DemoSession.search_rates,
    "approve-quotation": DemoSession.acknowledge_quotation,
}

#: The largest body a live action may send. A decision is a few dozen bytes; a
#: ceiling keeps a stray request from being read into memory unbounded.
_MAX_BODY_BYTES = 4096


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _redact_onboarding_query(request_line: str) -> str:
    """Drop the query string from an ``/onboard`` or archive access-log line.

    Google's redirect carries the one-time ``code`` and the ``state`` in the
    query; neither belongs in a log. The request line looks like
    ``"GET /onboard/callback?code=... HTTP/1.1" 302 -``.
    """
    method, sep, rest = request_line.partition(" ")
    target, sep2, tail = rest.partition(" ")
    if not sep or not sep2 or not target.startswith(("/onboard", "/api/live/archive")):
        return request_line
    path = target.partition("?")[0]
    return f"{method} {path} {tail}" if "?" in target else request_line


def _selected(query: str) -> str | None:
    """The `request_id` from a query string, if there is exactly one.

    Parsed rather than pattern-matched, and never used to build a path: it is
    a dictionary key on the session and nothing else.
    """
    for part in query.split("&"):
        key, _, value = part.partition("=")
        if key == "request_id" and value:
            return unquote(value)
    return None


def _archived(query: str) -> bool:
    """Whether a state read asks for a request past its History window."""
    return parse_qs(query, keep_blank_values=False).get("archived", [""])[-1] == "1"


def _desk_day(value: str, name: str) -> datetime:
    """Midnight IST at the start of a calendar day given as ``YYYY-MM-DD``."""
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{name} must be a date like 2026-01-31") from None
    return datetime.combine(day, time_of_day.min, tzinfo=live_serialize.DESK_TIMEZONE)


def _count(value: str | None, name: str, default: int) -> int:
    if value is None:
        return default
    try:
        number = int(value)
    except ValueError:
        raise ValueError(f"{name} must be a whole number") from None
    if number < 0:
        raise ValueError(f"{name} must not be negative")
    return number


def _archive_query(query: str) -> live_serialize.ArchiveQuery:
    """The archive search a query string asks for, or ValueError in words.

    Parsed, bounded and never used to build a path: the text is matched as a
    plain substring, the days are IST calendar days (``until`` inclusive), and
    the page size is clamped rather than refused.
    """
    params = parse_qs(query, keep_blank_values=False)

    def one(name: str) -> str | None:
        values = params.get(name)
        return values[-1] if values else None

    def choice(name: str, allowed: frozenset[str]) -> str:
        value = one(name) or "all"
        if value not in allowed:
            raise ValueError(f"{name} must be one of " + ", ".join(sorted(allowed)))
        return value

    since = one("since")
    until = one("until")
    return live_serialize.ArchiveQuery(
        text=(one("q") or "")[: live_serialize.ARCHIVE_TEXT_MAX],
        since=_desk_day(since, "since") if since else None,
        until=_desk_day(until, "until") + timedelta(days=1) if until else None,
        stage=choice("stage", live_serialize.ARCHIVE_STAGES),
        bucket=choice("bucket", live_serialize.ARCHIVE_BUCKETS),
        outcome=choice("outcome", live_serialize.ARCHIVE_OUTCOMES),
        direction=choice("direction", live_serialize.ARCHIVE_DIRECTIONS),
        mode=choice("mode", live_serialize.ARCHIVE_MODES),
        load=choice("load", live_serialize.ARCHIVE_LOADS),
        handler=(one("handler") or "")[: live_serialize.ARCHIVE_TEXT_MAX],
        account=(one("account") or "")[: live_serialize.ARCHIVE_TEXT_MAX],
        offset=_count(one("offset"), "offset", 0),
        limit=min(
            max(_count(one("limit"), "limit", live_serialize.ARCHIVE_PAGE), 1),
            live_serialize.ARCHIVE_PAGE_MAX,
        ),
    )


def _live_poll(session: LiveSession | MultiAccountSession, body: dict[str, object]) -> None:
    """Read the mailbox once. Reads and processes; sends nothing.

    The same call `LivePoller` makes on its timer, which is what actually
    drives the demonstration — no page offers this and nobody has to invoke it.
    It stays reachable because it is the one live action with no side effect
    outside the session, and it is how the flow is driven end to end over real
    HTTP in the tests.
    """
    session.poll()


def _live_approve_clarification(
    session: LiveSession | MultiAccountSession, body: dict[str, object]
) -> None:
    """Release a held clarification. Requires a named person; no default.

    `request_id` says which draft. The page has always sent it and this handler
    used to drop it on the floor, which is how approving the request on screen
    could mail a different client about a different shipment.
    """
    session.approve_clarification(
        by=str(body.get("by", "")),
        request_id=_str_or_none(body.get("request_id")),
        # The draft as the operator rewrote it on the card; blank = as composed.
        body_text=_str_or_none(body.get("body_text")),
    )


def _live_decide(session: LiveSession | MultiAccountSession, body: dict[str, object]) -> None:
    """Apply one human decision to the quotation gate.

    Every value comes from the request body and none has a default. An absent
    or unrecognised `decision` reaches `decision_from_choice`, which raises
    rather than resolving to either outcome — so a malformed request can no
    more approve a quotation than it can decline one.
    """
    request_id = _str_or_none(body.get("request_id"))
    if request_id is None:
        raise LiveSequenceError("A decision must name the request it applies to.")
    session.decide(
        request_id,
        choice=str(body.get("decision", "")),
        by=str(body.get("by", "")),
        reason=str(body.get("reason", "")),
        # Which eligible rate to quote ("fastest" / "cheapest"). Absent means
        # the recommended option; anything else is refused by the session.
        option=_str_or_none(body.get("option")),
        # One specific eligible rate from the "other rates" column, by its
        # source_ref. The session refuses anything not in the search's eligible set.
        rate_ref=_str_or_none(body.get("rate_ref")),
        # Optional, plain text, bounded by the session: a note to the client sent
        # with the quotation, and an internal note for the approver email/audit.
        client_note=_str_or_none(body.get("client_note")),
        internal_note=_str_or_none(body.get("internal_note")),
        # The client email as the operator rewrote it in the preview, sent in
        # place of the composed text. Bounded by the session; blank = standard.
        body_text=_str_or_none(body.get("body_text")),
    )


def _live_decide_goods_type(
    session: LiveSession | MultiAccountSession, body: dict[str, object]
) -> None:
    """Record an operator's Goods Type pick for a held request.

    Names the request, the chosen catalog label, and — exactly like
    `quotation/decide` — the operator (`by`). The session refuses a label the
    catalog does not offer and an unnamed operator; nothing here defaults either.
    """
    request_id = _str_or_none(body.get("request_id"))
    if request_id is None:
        raise LiveSequenceError("A goods-type decision must name the request it applies to.")
    session.decide_goods_type(
        request_id,
        goods_type=str(body.get("goods_type", "")),
        by=str(body.get("by", "")),
        # Only a literal JSON true confirms General Cargo for declared DG cargo.
        confirm_general_cargo=body.get("confirm_general_cargo") is True,
    )


#: Every live action a browser may take. A literal table, like the static one.
def _live_reconcile_request(
    session: LiveSession | MultiAccountSession, body: dict[str, object]
) -> None:
    from pydantic import ValidationError

    from translog_quote.domain.conversation.reconciliation import Reconciliation

    try:
        decision = Reconciliation.model_validate(body.get("decision"))
    except ValidationError as exc:
        raise LiveSequenceError("Invalid review decision or missing evidence") from exc
    session.reconcile_request(
        str(body.get("request_id", "")),
        expected_revision=str(body.get("expected_revision", "")),
        decision=decision,
    )


def _live_confirm_enquiry(
    session: LiveSession | MultiAccountSession, body: dict[str, object]
) -> None:
    """Confirm a held message as a genuine enquiry. ``by`` was set by the handler from the signed-in
    individual's session, never from the body."""
    session.confirm_enquiry(
        str(body.get("request_id", "")),
        by=str(body.get("by", "")),
        expected_revision=str(body.get("expected_revision", "")),
        note=str(body.get("note", "") or ""),
    )


#: Decisions about a held message's intent: only a signed-in individual may take them.
_INTENT_DECISIONS = frozenset({"request/confirm-enquiry", "request/reject-enquiry"})


def _live_reject_enquiry(
    session: LiveSession | MultiAccountSession, body: dict[str, object]
) -> None:
    """Record a held message as not an enquiry. ``by`` comes from the signed-in individual."""
    session.reject_enquiry(
        str(body.get("request_id", "")),
        by=str(body.get("by", "")),
        expected_revision=str(body.get("expected_revision", "")),
        note=str(body.get("note", "") or ""),
    )


def _live_resolve_manual_review(
    session: LiveSession | MultiAccountSession, body: dict[str, object]
) -> None:
    """Record the named operator’s resolution of an eligible request."""
    request_id = _str_or_none(body.get("request_id"))
    if request_id is None:
        raise LiveSequenceError("A resolution must name the request it applies to.")
    session.resolve_manual_review(
        request_id, by=str(body.get("by", "")), note=str(body.get("note", "") or "")
    )


def _scope_row_actions(result: dict[str, object], slot: str | None) -> None:
    """Offer a row's actions only where the action would be authorized.

    An admin's archive spans every mailbox, while every live action is
    authorized against the session's own slot (``_do_live_post``). A button
    that can only answer 403 is not offered: the same rule as the POST check,
    no slot meaning all mailboxes."""
    if slot is None:
        return
    items = result.get("items")
    if not isinstance(items, list):
        return
    for row in items:
        if isinstance(row, dict) and not str(row.get("request_id", "")).startswith(slot + ":"):
            row["can_mark_unresolved"] = False


def _live_mark_unresolved(
    session: LiveSession | MultiAccountSession, body: dict[str, object]
) -> None:
    """A named person reopens a completed enquiry. Confirmed explicitly: the
    body must carry ``confirm: true``, the request, the person and a reason."""
    request_id = _str_or_none(body.get("request_id"))
    if request_id is None:
        raise LiveSequenceError("Marking unresolved must name the request.")
    if body.get("confirm") is not True:
        raise LiveSequenceError("Confirm that the request should be marked unresolved.")
    by, reason = body.get("by"), body.get("reason")
    session.mark_unresolved(
        request_id,
        by=by if isinstance(by, str) else "",
        reason=reason if isinstance(reason, str) else "",
    )


def _live_decline_goods_type(
    session: LiveSession | MultiAccountSession, body: dict[str, object]
) -> None:
    """Decline the proposed Goods Type on a held request: VALIDATED -> MANUAL_REVIEW.

    Names the request and the operator (`by`), with an optional `note`. The
    session refuses an unnamed operator and any request not awaiting a Goods Type
    decision; it enqueues no search and sends no email, handing the shipment to
    the existing manual-review workflow."""
    request_id = _str_or_none(body.get("request_id"))
    if request_id is None:
        raise LiveSequenceError("A goods-type decision must name the request it applies to.")
    session.decline_goods_type(
        request_id, by=str(body.get("by", "")), note=str(body.get("note", "") or "")
    )


def _live_send_manual_email(
    session: LiveSession | MultiAccountSession, body: dict[str, object]
) -> None:
    """Send an operator-written email to the customer on a manual-review case.

    Names the request and the operator (`by`), with the `subject` and `body` to
    send. The session refuses an unnamed operator and any request not in manual
    review, validates the recipient and message, and refuses an exact repeat of
    the last send. It never resolves the case, approves a quotation, or resumes
    rate search."""
    request_id = _str_or_none(body.get("request_id"))
    if request_id is None:
        raise LiveSequenceError("A manual email must name the request it applies to.")
    session.send_manual_email(
        request_id,
        by=str(body.get("by", "")),
        subject=str(body.get("subject", "")),
        body=str(body.get("body", "")),
    )


def _live_close_clarification(
    session: LiveSession | MultiAccountSession, body: dict[str, object]
) -> None:
    """Close a request without sending its clarification: NEEDS_INFO -> RESOLVED.

    Names the request and the operator (`by`), with an optional `note`. The
    session refuses an unnamed operator and any request with no draft held;
    it sends nothing."""
    request_id = _str_or_none(body.get("request_id"))
    if request_id is None:
        raise LiveSequenceError("Closing a request must name the request it applies to.")
    session.close_clarification(
        request_id, by=str(body.get("by", "")), note=str(body.get("note", "") or "")
    )


def _live_resolve_ambiguous(
    session: LiveSession | MultiAccountSession, body: dict[str, object]
) -> None:
    """A named person decides where an ambiguous message goes (attach to one of its
    candidate requests, start a new enquiry, or dismiss). Names the message by its
    content-free `ref`. Never decided by the system."""
    ref = _str_or_none(body.get("ref"))
    if ref is None:
        raise LiveSequenceError("Name the ambiguous message by its reference.")
    session.resolve_ambiguous(
        ref,
        by=str(body.get("by", "")),
        action=str(body.get("action", "")),
        request_id=_str_or_none(body.get("request_id")),
        note=str(body.get("note", "") or ""),
    )


def _live_reopen_ambiguous(
    session: LiveSession | MultiAccountSession, body: dict[str, object]
) -> None:
    """Reverse a dismissal, by a named person."""
    ref = _str_or_none(body.get("ref"))
    if ref is None:
        raise LiveSequenceError("Name the ambiguous message by its reference.")
    session.reopen_ambiguous(ref, by=str(body.get("by", "")), note=str(body.get("note", "") or ""))


def _live_escalate_ambiguous(
    session: LiveSession | MultiAccountSession, body: dict[str, object]
) -> None:
    """Flag a decided ambiguous message as wrongly placed (or clear the flag)."""
    ref = _str_or_none(body.get("ref"))
    if ref is None:
        raise LiveSequenceError("Name the ambiguous message by its reference.")
    session.escalate_ambiguous(
        ref,
        by=str(body.get("by", "")),
        note=str(body.get("note", "") or ""),
        clear=body.get("clear") is True,
    )


def _live_pause_automation(
    session: LiveSession | MultiAccountSession, body: dict[str, object]
) -> None:
    """Pause ALL automated processing, desk-wide, on a named person's authority.

    Names the operator (`by`) and an optional `reason`. Enforced by the session
    and the shared flag, not by this handler: every web instance stops reading
    mail at its next poll, the worker holds before its next job, and nothing
    can be queued meanwhile. The session refuses an unnamed operator and a
    second pause over a standing one.
    """
    session.pause_automation(by=str(body.get("by", "")), reason=str(body.get("reason", "") or ""))


def _live_resume_automation(
    session: LiveSession | MultiAccountSession, body: dict[str, object]
) -> None:
    """Resume automated processing, desk-wide, on a named person's authority.
    The session refuses an unnamed operator and a resume when nothing is paused."""
    session.resume_automation(by=str(body.get("by", "")))


_LIVE_ACTIONS: dict[str, Callable[[LiveSession | MultiAccountSession, dict[str, object]], None]] = {
    "poll": _live_poll,
    "clarification/approve": _live_approve_clarification,
    "clarification/close": _live_close_clarification,
    "quotation/decide": _live_decide,
    "goods-type/decide": _live_decide_goods_type,
    "goods-type/decline": _live_decline_goods_type,
    "manual-review/resolve": _live_resolve_manual_review,
    "request/reconcile": _live_reconcile_request,
    "request/confirm-enquiry": _live_confirm_enquiry,
    "request/reject-enquiry": _live_reject_enquiry,
    "request/mark-unresolved": _live_mark_unresolved,
    "manual-review/send-email": _live_send_manual_email,
    "ambiguous/resolve": _live_resolve_ambiguous,
    "ambiguous/reopen": _live_reopen_ambiguous,
    "ambiguous/escalate": _live_escalate_ambiguous,
    # The desk-wide override: stop and restart ALL automated processing.
    "automation/pause": _live_pause_automation,
    "automation/resume": _live_resume_automation,
}


#: Read-only live POST routes: they compose and return something and change
#: nothing (no audit, no state, no email). Kept apart from `_LIVE_ACTIONS` so the
#: list of things that *do* something stays exactly the human gates.
_LIVE_READS: frozenset[str] = frozenset({"quotation/preview"})


#: Below this size gzip saves nothing worth the CPU.
_GZIP_MIN_BYTES = 1024


def _accepts_gzip(header: str | None) -> bool:
    """Whether an Accept-Encoding header allows gzip (q=0 forbids it)."""
    for part in (header or "").split(","):
        name, _, params = part.strip().partition(";")
        if name.strip().lower() not in ("gzip", "x-gzip"):
            continue
        q = 1.0
        for param in params.split(";"):
            key, _, value = param.strip().partition("=")
            if key.strip().lower() == "q":
                try:
                    q = float(value)
                except ValueError:
                    q = 0.0
        return q > 0
    return False


def _etag_matches(header: str | None, etag: str) -> bool:
    """Weak comparison of an If-None-Match list against the current tag."""
    if not header:
        return False
    for candidate in header.split(","):
        candidate = candidate.strip()
        if candidate == "*":
            return True
        if candidate.startswith("W/"):
            candidate = candidate[2:]
        if candidate == etag:
            return True
    return False


_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    (
        "Content-Security-Policy",
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'",
    ),
    ("X-Frame-Options", "DENY"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Cache-Control", "no-store"),
)


class DemoServer(ThreadingHTTPServer):
    """The HTTP server plus the single demonstration session it serves.

    Two modes, one server. The scripted POC (`live_session=None`) is unchanged.
    In live mode the same process additionally serves the real-Gmail view; the
    session it drives is built by the caller, so a misconfigured credential
    fails before anything binds a port rather than as a 500 in front of a room.
    """

    daemon_threads = True
    shutdown_timeout = 25.0

    def __init__(
        self,
        address: tuple[str, int],
        settings: Settings | None = None,
        *,
        live_session: LiveSession | MultiAccountSession | None = None,
        poll_interval_seconds: float | None = None,
        onboarding: OnboardingService | None = None,
        history: HistoricalProvider | None = None,
    ) -> None:
        self._active_requests = 0
        self._request_condition = threading.Condition()
        super().__init__(address, DemoRequestHandler)
        self._settings = settings
        # Hosted Gmail onboarding; None when it is not configured, in which
        # case the /onboard routes and the admin mailbox actions answer 404.
        self.onboarding = onboarding
        self.reconnection = bool(
            settings
            and onboarding
            and (settings.onboarding.reconnect_only or settings.onboarding.active_slots is not None)
        )
        self.lock = threading.Lock()
        self._session: DemoSession | None = None
        self.history = history
        self._history_lock = threading.Lock()
        self.live = live_session
        self.maintenance_read_only = bool(
            settings is not None
            and (settings.demo.maintenance_read_only or settings.demo.history_only)
        )
        # The admin console: the two rotatable secrets. It needs settings for
        # its store; the scripted POC without settings has no console (its
        # routes answer 404 there).
        self.admin: AdminConsole | None = AdminConsole(settings) if settings is not None else None
        # Operator passwords: each named operator sets their own on the signup
        # page, stored here as a salted hash. None in the scripted POC (no
        # settings, no store) — only live mode has per-operator sign-in.
        self.user_store: UserStore | None = (
            build_user_store(settings) if settings is not None else None
        )
        # Dynamic operator roster (email → slot), writable from the admin
        # console. Merged with TRANSLOG_USERS at sign-in time; env var wins.
        self.roster_store: RosterStore | None = (
            build_roster_store(settings) if settings is not None else None
        )
        # M5-S3 shadow reviewer: None unless intent_shadow.review_enabled, in which case its
        # routes answer 404 and no Redis client is ever built for them.
        self.review: shadow_review.ShadowReviewService | None = shadow_review.build_service(
            settings
        )
        self._roster_cache: dict[str, str] | None = None
        self._roster_cache_at: float = 0.0
        self._roster_lock = threading.Lock()
        # The live view has no "check mail": the mailbox is read here, on a
        # timer, under the same lock the request handlers take. Started only
        # when an interval is given, so a test that wants to drive `poll()`
        # itself gets a server that reads nothing behind its back.
        self.poller: LivePoller | None = None
        if (
            live_session is not None
            and poll_interval_seconds is not None
            and not self.maintenance_read_only
        ):
            self.poller = LivePoller(
                live_session, lock=self.lock, interval_seconds=poll_interval_seconds
            )
            self.poller.start()

    @property
    def is_live(self) -> bool:
        return self.live is not None or self.history is not None

    @property
    def session(self) -> DemoSession:
        # Scripted workflows are created only for the scripted dashboard. A
        # historical boot must not construct even a fixture workflow.
        if self._session is None:
            self._session = DemoSession(self._settings)
        return self._session

    def read_view(self) -> LiveSession | MultiAccountSession | HistoricalView | None:
        active = (self.poller.frozen_session if self.poller is not None else None) or self.live
        if self.history is not None:
            with self._history_lock:
                return self.history.view(active)
        return active

    def full_roster(self) -> dict[str, dict[str, str]]:
        """Merged operator roster: TRANSLOG_USERS (static) + roster store (dynamic).

        Dynamic entries are cached for 30 s to avoid a Redis call on every
        /api/live/state poll.  The env-var wins on a conflict so bootstrap
        accounts cannot be displaced by a dynamic write.
        """
        env = _load_users()
        store = self.roster_store
        if store is None:
            return env
        now = time.monotonic()
        with self._roster_lock:
            if self._roster_cache is None or now - self._roster_cache_at > 30.0:
                self._roster_cache = store.all()
                self._roster_cache_at = now
            dynamic = dict(self._roster_cache)
        merged: dict[str, dict[str, str]] = {
            email: {"slot": slot} for email, slot in dynamic.items() if email not in env
        }
        merged.update(env)
        return merged

    def invalidate_roster_cache(self) -> None:
        with self._roster_lock:
            self._roster_cache = None

    def session_floor(self, username: str) -> int:
        """The AUTHORITATIVE second before which ``username``'s sessions are void.

        Read from the store on every call and deliberately never cached: a floor is
        how a revocation reaches a session, and a cached one would let a revoked
        session keep reading customer data or deciding requests for the cache's
        lifetime. 0 means "no floor was ever set" (a successful read); a store that
        cannot be read raises ``SessionFloorUnavailableError``, which callers refuse. This
        release only reads floors; a later release writes them."""
        store = self.user_store
        if store is None:
            return 0
        return store.session_floor(username)

    def reset_session(self) -> None:
        self._session = DemoSession(self._settings)

    def server_close(self) -> None:
        """Close the listener, drain work within the deadline, then close clients."""
        super().server_close()
        deadline = time.monotonic() + self.shutdown_timeout
        poll_stopped = True
        if self.poller is not None:
            poll_stopped = self.poller.stop(timeout=max(0.0, deadline - time.monotonic()))
        with self._request_condition:
            while self._active_requests:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _log.warning(
                        "Shutdown deadline reached with %d active request(s)", self._active_requests
                    )
                    return
                self._request_condition.wait(remaining)
        if not poll_stopped:
            _log.warning("Shutdown deadline reached while a mailbox poll was active")
            return
        if self.live is not None:
            self.live.close()
        if self.history is not None:
            self.history.close()

    def process_request(self, request: object, client_address: object) -> None:
        with self._request_condition:
            self._active_requests += 1
        try:
            super().process_request(request, client_address)  # type: ignore[arg-type]
        except BaseException:
            with self._request_condition:
                self._active_requests -= 1
                self._request_condition.notify_all()
            raise

    def process_request_thread(self, request: object, client_address: object) -> None:
        try:
            super().process_request_thread(request, client_address)  # type: ignore[arg-type]
        finally:
            with self._request_condition:
                self._active_requests -= 1
                self._request_condition.notify_all()


#: Host header values a browser may legitimately send to a loopback server.
#: Anything else is a DNS-rebinding attempt: an attacker domain resolved to
#: 127.0.0.1 so a page it serves can reach this server from the victim's
#: browser. The port is appended at check time.
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]", "::1")

#: Hostnames this server is additionally allowed to be reached under, as a
#: comma-separated list. Empty by default, which leaves the guard exactly as it
#: has always been for a local run.
#:
#: It exists because the guard above is written for a loopback-only server, and
#: a hosted one is reached by name: every state-changing POST to a deployed
#: hostname is refused until that name is declared here. Declaring it is
#: deliberately an explicit act — an allowlist, never a wildcard and never
#: "trust whatever Host arrives", because the check would then defend nothing.
ALLOWED_HOSTS_VAR = "TRANSLOG_ALLOWED_HOSTS"


def _allowed_hosts() -> frozenset[str]:
    """Loopback, plus whatever names the operator has declared."""
    declared = os.environ.get(ALLOWED_HOSTS_VAR, "")
    return frozenset(_LOOPBACK_HOSTS) | {
        name.strip().lower() for name in declared.split(",") if name.strip()
    }


#: A shared secret that, when set, gates every dashboard route behind the
#: sign-in page. Read from the environment like the host allowlist above rather
#: than threaded through `Settings`, so the guard is decided in one place and
#: the value is never copied into a serialised snapshot. Empty or unset means
#: "no password" — which is refused for a non-loopback live bind (see `run`), so
#: an exposed dashboard cannot be left open by omission. The Host allowlist
#: stops a cross-origin browser; this stops anyone who simply knows the URL. The
#: token doubles as the HMAC key that signs session cookies (`_mint_session`),
#: so rotating it silently invalidates every session issued under the old one.
DASHBOARD_TOKEN_VAR = "TRANSLOG_DASHBOARD_TOKEN"  # noqa: S105 - env var name, not a secret

#: The session cookie's name and lifetime. A finite expiry is signed *into* the
#: cookie (see `_mint_session`), so an operator re-authenticates every 12 hours
#: rather than holding an indefinite credential.
_SESSION_COOKIE = "translog_session"  # noqa: S105 - cookie name, not a secret
_SESSION_TTL_SECONDS = 12 * 3600

#: The one body every closed /signup request gets (see `_do_signup`).
_SIGNUP_CLOSED_MESSAGE = (
    "Registration is temporarily closed. Registered operators can sign in; "
    "otherwise ask your administrator."
)

#: The one body every closed password reset gets (see `_do_user_reset`).
_USER_RESET_CLOSED_MESSAGE = (
    "Password reset is disabled while registration is closed, so an account cannot "
    "be left unclaimed."
)

#: The admin console's own session: a separate cookie, signed with the ADMIN
#: secret's key, and shorter-lived — it can rotate both secrets.
_ADMIN_COOKIE = "translog_admin"  # noqa: S105 - cookie name, not a secret
_ADMIN_SESSION_TTL_SECONDS = 2 * 3600

#: The slot a per-user session falls back to when its roster entry has lost its
#: slot — a config typo, or the operator removed from TRANSLOG_USERS while a 12 h
#: cookie is still live. It matches no real account, so the desk shows an empty
#: view rather than silently falling through to the all-accounts one (which is
#: what ``None`` means). Contains a NUL, which no account id ever does.
_UNRESOLVED_SLOT = "\x00unresolved-slot"


SHARED_LOGIN_OFF_VAR = "TRANSLOG_DISABLE_SHARED_LOGIN"


def _shared_login_disabled() -> bool:
    """Whether the shared dashboard password may no longer sign anyone in.

    Off by default, so deploying this changes nothing. When set (``1``/``true``/``yes``),
    only a named operator's own email and password open the desk; the shared value stays
    only the key that signs session cookies."""
    return os.environ.get(SHARED_LOGIN_OFF_VAR, "").strip().lower() in {"1", "true", "yes"}


def _dashboard_token() -> str | None:
    """The configured dashboard password, or None when auth is disabled."""
    return os.environ.get(DASHBOARD_TOKEN_VAR, "").strip() or None


#: The operator roster: who may sign in, and which mailbox slot each one sees.
#: JSON map ``{"alice@acme.com": {"slot": "account-a"}, ...}``. The *password* is
#: NOT here — each operator sets their own on the signup page, stored hashed in
#: the user store. This variable only decides eligibility and scope. Usernames
#: are lower-cased so a login matches however the email was typed. The dashboard
#: token (``TRANSLOG_DASHBOARD_TOKEN``) is no longer a password anyone types; it
#: stays set only as the key that signs session cookies (see `_mint_session`).
USERS_VAR = "TRANSLOG_USERS"  # noqa: S105 - env var name, not a secret


def _roster_entry(value: dict[str, object]) -> dict[str, str]:
    """One roster entry: always a ``slot``, and ``role`` only when it is set, so
    an ordinary operator's entry keeps its minimal ``{"slot": ...}`` shape (what
    the dynamic roster store also produces) and only an admin carries a role."""
    entry = {"slot": str(value.get("slot", ""))}
    role = str(value.get("role", "")).strip().lower()
    if role:
        entry["role"] = role
    return entry


def _load_users() -> dict[str, dict[str, str]]:
    """The operator roster from TRANSLOG_USERS, or {} when not configured.

    Keys are lower-cased emails; each value carries the mailbox ``slot`` and an
    optional ``role``. ``role == "admin"`` grants the all-accounts view and the
    handler column; anything else (the default) is a normal operator scoped to
    one slot. Admin is granted here, in the static env roster, ONLY — never by a
    dynamically added operator. A legacy ``password`` field, if present, is
    ignored — passwords live in the user store now, never in the environment.
    """
    raw = os.environ.get(USERS_VAR, "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {}
        return {
            str(k).strip().lower(): _roster_entry(v) for k, v in data.items() if isinstance(v, dict)
        }
    except (json.JSONDecodeError, KeyError, AttributeError):
        return {}


#: A token shorter than this is warned about at startup (a long random token is
#: the real defence; the limiter below only slows guessing).
_MIN_TOKEN_CHARS = 20

#: Failed sign-ins allowed per client address inside the window before /login
#: answers 429. /login used to answer every guess immediately, so an 8-character
#: token on a public URL could be brute-forced (2026-10-24 review). 10 per 15
#: minutes is ~1,000 guesses a day per address: harmless to an operator who
#: mistypes, useless to a guesser.
_LOGIN_MAX_FAILURES = 10
_LOGIN_WINDOW_SECONDS = 15 * 60


class _LoginLimiter:
    """Failed sign-in attempts per client address, in a sliding window.

    In memory and per process — the dashboard is a single instance. A success
    clears the address's failures."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}

    def _recent(self, key: str, now: float) -> list[float]:
        recent = [t for t in self._failures.get(key, []) if now - t < _LOGIN_WINDOW_SECONDS]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return recent

    def retry_after(self, key: str, *, now: float | None = None) -> int:
        """Seconds until this address may try again; 0 when it may now."""
        now = time.time() if now is None else now
        with self._lock:
            recent = self._recent(key, now)
            if len(recent) < _LOGIN_MAX_FAILURES:
                return 0
            return max(1, int(_LOGIN_WINDOW_SECONDS - (now - recent[0])) + 1)

    def failed(self, key: str, *, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            self._recent(key, now)
            self._failures.setdefault(key, []).append(now)

    def succeeded(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


_LOGIN_LIMITER = _LoginLimiter()

#: Invalid onboarding links and callbacks, per client address. Its own counter,
#: so a guesser at /onboard cannot lock an operator out of /login.
_ONBOARD_LIMITER = _LoginLimiter()

#: How long a readiness verdict is reused. /health/ready is unauthenticated and
#: opened a fresh Redis connection on every hit, so anyone could spend the
#: Redis quota with a loop (2026-10-24 review); now at most one ping per window.
_READINESS_TTL_SECONDS = 30.0
_readiness_cache: tuple[float, dict[str, object], int] | None = None
_readiness_lock = threading.Lock()


def _password_matches(submitted: str, token: str) -> bool:
    """Whether a submitted access key equals the token, in constant time.

    The username is cosmetic (the token is the whole secret), so only the key is
    checked, and `compare_digest` keeps a wrong one from leaking a timing signal.
    The credential is never logged. The submitted key is `.strip()`-ed to match
    the env token, which `_dashboard_token()` already strips — so a key pasted
    with a trailing newline or stray space (the common copy-paste footgun) still
    matches, and no legitimate key is rejected (the real secret can carry no
    surrounding whitespace, having been stripped on the env side).
    """
    return hmac.compare_digest(submitted.strip().encode("utf-8"), token.encode("utf-8"))


def _sign(payload: str, token: str) -> str:
    """The HMAC-SHA256 of `payload` under the dashboard token, hex-encoded."""
    return hmac.new(token.encode("utf-8"), payload.encode("utf-8"), "sha256").hexdigest()


def _mint_session(
    token: str, *, now: float | None = None, ttl_seconds: int = _SESSION_TTL_SECONDS
) -> str:
    """A signed, stateless session value: `"<expiry-epoch>.<hmac>"`.

    No server-side store: the cookie carries its own expiry and a signature the
    server can verify but a client cannot forge without the token. Tampering
    with the expiry breaks the signature; the secret never leaves the process.
    `token` is the signing key: the environment value, or — once rotated in the
    admin console — the stored hash, so a rotation invalidates every session.
    """
    issued = int(now if now is not None else time.time())
    payload = str(issued + ttl_seconds)
    return f"{payload}.{_sign(payload, token)}"


def _mint_user_session(
    token: str,
    username: str,
    *,
    now: float | None = None,
    ttl_seconds: int = _SESSION_TTL_SECONDS,
) -> str:
    """A per-user session: ``"<expiry>.<username>.<hmac>"`` where the HMAC
    signs ``"<expiry>.<username>"``.  The username is embedded in the payload
    so it survives a restart without a server-side store."""
    issued = int(now if now is not None else time.time())
    payload = f"{issued + ttl_seconds}.{username}"
    return f"{payload}.{_sign(payload, token)}"


def _session_username(value: str | None, token: str, *, now: float | None = None) -> str | None:
    """The username embedded in a valid per-user session, or None.

    Returns None for the all-accounts (dashboard-token) session format and for
    any invalid or expired cookie.
    """
    if not _session_is_valid(value, token, now=now) or value is None:
        return None
    payload = value.rpartition(".")[0]  # strip the HMAC
    parts = payload.split(".", 1)
    return parts[1] if len(parts) == 2 else None


def _session_issued_at(value: str) -> int:
    """When a per-user session was issued (epoch seconds): its signed expiry less the fixed
    lifetime. Only call on a cookie that already verified; shared by every release that
    reads session floors, so the lifetime must not change without a floor migration."""
    return int(value.partition(".")[0]) - _SESSION_TTL_SECONDS


def _session_is_valid(value: str | None, token: str, *, now: float | None = None) -> bool:
    """Whether a session cookie value is authentic and unexpired.

    Authentic: its signature recomputes under the current token (a rotated
    token, a tampered payload, or a forged signature all fail `compare_digest`).
    Unexpired: the signed expiry is still in the future. Nothing is trusted from
    the cookie until the signature has been verified.

    Handles two formats:
    - ``"<expiry>.<hmac>"`` — all-accounts operator session
    - ``"<expiry>.<username>.<hmac>"`` — per-user session (username embedded)
    In both cases the HMAC signs the full payload (everything before the last
    ``.``), so the expiry is extracted from the first ``.``-delimited segment.
    """
    if not value:
        return False
    payload, separator, signature = value.rpartition(".")
    if not separator or not hmac.compare_digest(signature, _sign(payload, token)):
        return False
    try:
        expiry = int(payload.split(".", 1)[0])
    except ValueError:
        return False
    return (now if now is not None else time.time()) < expiry


def _cookie_value(header: str | None, name: str) -> str | None:
    """The value of one cookie from a request `Cookie` header, or None.

    Parsed with the stdlib cookie jar rather than split by hand, and a
    malformed header yields None rather than raising into the request loop.
    """
    if not header:
        return None
    jar = http.cookies.SimpleCookie()
    try:
        jar.load(header)
    except http.cookies.CookieError:
        return None
    morsel = jar.get(name)
    return morsel.value if morsel is not None else None


def _set_session_header(
    value: str, *, name: str = _SESSION_COOKIE, ttl_seconds: int = _SESSION_TTL_SECONDS
) -> str:
    """A `Set-Cookie` line establishing the session: HttpOnly, Secure,
    SameSite=Strict, Path=/, and the same finite Max-Age the value is signed
    with. `Secure` is kept even for local use — modern browsers treat
    http://localhost as a secure context, and local dev runs tokenless anyway."""
    return f"{name}={value}; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age={ttl_seconds}"


def _clear_session_header(*, name: str = _SESSION_COOKIE) -> str:
    """A `Set-Cookie` line that expires the session immediately (logout)."""
    return f"{name}=; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=0"


def _binds_publicly(host: str) -> bool:
    """Whether this bind address is reachable from off the machine.

    Loopback is the only address that is not off-box. The all-interfaces
    wildcards (`0.0.0.0`, `::`) *include* loopback but also every other
    interface, so they count as public; a LAN or public IP likewise. Anything
    that is not plainly loopback must not be served without a password.
    """
    cleaned = host.strip().lower().strip("[]")
    is_loopback = cleaned in {"127.0.0.1", "localhost", "::1"} or cleaned.startswith("127.")
    return not is_loopback


class DemoRequestHandler(BaseHTTPRequestHandler):
    server_version = "TranslogPOC/0.1"
    #: Applied to the connection socket, so a client that opens a connection and
    #: stalls cannot hold a thread (and the public /onboard routes) indefinitely.
    timeout = 30

    @property
    def _demo(self) -> DemoServer:
        assert isinstance(self.server, DemoServer)
        return self.server

    def _authenticated(self) -> bool:
        """Whether this request carries a valid session.

        No password configured means auth is off — the local-development case,
        which a non-loopback live bind is separately refused (see `run`), so this
        can only be reached open on loopback. When a password is set, every route
        — data reads and state-changing actions alike — requires a signed,
        unexpired session cookie; there is no Basic-auth header path, so the
        browser's native username/password popup can no longer be provoked.
        """
        self._floor_unavailable = False
        credential = self._dashboard_credential()
        if credential is None:
            return True
        cookie = _cookie_value(self.headers.get("Cookie"), _SESSION_COOKIE)
        if not _session_is_valid(cookie, credential.key):
            return False
        username = _session_username(cookie, credential.key)
        if username is None:
            # The all-accounts dashboard-token session carries no person and is not
            # tied to the roster. It is honoured only while shared sign-in is still
            # allowed: with TRANSLOG_DISABLE_SHARED_LOGIN set, every shared cookie
            # (one issued earlier, or minted by anyone holding the signing key) is
            # refused, so the switch means what it says. Individual sessions and the
            # admin console's own cookie are unaffected.
            return not _shared_login_disabled()
        # A per-user session is only as good as the person's CURRENT roster entry and
        # session floor. The cookie is stateless and outlives a removal or a revocation,
        # so both are asked on every request: a removed operator is signed out at once.
        return self._session_allows(username, cookie)

    #: Set when the last session check refused because the floor could not be READ, so
    #: callers answer 503 (try again) rather than 401 (sign in again).
    _floor_unavailable = False

    def _session_allows(self, username: str, cookie: str | None) -> bool:
        """Whether a verified per-user session is still good: the operator is on the
        current roster AND the session was issued at or after the operator's session
        floor (equality is accepted: a floor is "void everything issued before this
        second"). A floor that cannot be read refuses the session (fail closed)."""
        self._floor_unavailable = False
        if cookie is None or not self._roster_allows(username):
            return False
        try:
            floor = self._demo.session_floor(username)
        except SessionFloorUnavailableError:
            _log.warning("Session floor unreadable; refusing the session (fail closed)")
            self._floor_unavailable = True
            return False
        return _session_issued_at(cookie) >= floor

    def _roster_allows(self, username: str) -> bool:
        """Whether ``username`` is on the authoritative current roster with a
        mailbox slot, the same bar sign-in applies (`_verify_operator`).

        Read on every call, never answered from the cookie: the environment
        roster (TRANSLOG_USERS) is re-read each time, so a removal there applies
        on the very next request. The dynamic store is cached for at most 30 s
        (one store read per window, not per request), so a removal made there
        applies within that window; a failed store read reads as empty and so
        fails closed for dynamic operators."""
        return bool(self._demo.full_roster().get(username, {}).get("slot"))

    def _dashboard_credential(self) -> Credential | None:
        """The dashboard password as currently in force: rotated in the admin
        console, or the environment value, or none (auth off)."""
        if self._demo.admin is not None:
            return self._demo.admin.dashboard_credential()
        token = _dashboard_token()
        if token is None:
            return None
        return Credential(
            verify=lambda submitted: _password_matches(submitted, token), key=token, source="env"
        )

    def _admin_authenticated(self) -> bool:
        """Whether this request carries a valid ADMIN session. Never true
        without a configured admin secret, and never satisfied by an operator
        session — the two cookies are signed with different keys."""
        console = self._demo.admin
        if console is None:
            return False
        credential = console.admin_credential()
        if credential is None:
            return False
        return _session_is_valid(
            _cookie_value(self.headers.get("Cookie"), _ADMIN_COOKIE), credential.key
        )

    def _session_slot(self) -> str | None:
        """The mailbox slot this session is scoped to, or None for the all-accounts operator.

        Returns None in two cases that both MEAN all-accounts: auth is off
        (loopback dev), or the cookie is the all-accounts dashboard-token
        session (no username embedded). A per-user session, by contrast, must
        always resolve to one mailbox: if its roster entry has lost its slot (a
        typo, or the operator dropped from TRANSLOG_USERS mid-session), it falls
        to ``_UNRESOLVED_SLOT`` — which matches no account — NOT to None. A
        per-user session must never widen to every mailbox on a missing slot;
        that is the exact leak this scoping exists to prevent.
        """
        credential = self._dashboard_credential()
        if credential is None:
            return None
        cookie = _cookie_value(self.headers.get("Cookie"), _SESSION_COOKIE)
        username = _session_username(cookie, credential.key)
        if username is None:
            return None
        slot = self._demo.full_roster().get(username, {}).get("slot") or _UNRESOLVED_SLOT
        if slot is _UNRESOLVED_SLOT:
            return slot
        # Roster uses "account-x" format; hosted accounts are keyed by bare letter "x".
        # If the slot doesn't match any session directly, try the bare form.
        if self._demo.history is not None:
            return self._demo.history.resolve_slot(slot)
        live = self._demo.live
        if isinstance(live, MultiAccountSession) and slot not in live.sessions:
            bare = slot.removeprefix("account-")
            if bare in live.sessions:
                return bare
        return slot

    def _is_admin_session(self) -> bool:
        """Whether the signed-in operator is an admin (``role == "admin"`` in
        TRANSLOG_USERS). An admin reads every mailbox's requests and sees who
        handled each; a normal operator reads only their own slot.

        Granted by the static env roster alone: a dynamically added operator
        never carries a role, and the all-accounts dashboard-token session (no
        username embedded) is not an admin either — the handler column stays an
        admin-only view, as it was when it was hidden from the public desk.
        """
        credential = self._dashboard_credential()
        if credential is None:
            return False
        cookie = _cookie_value(self.headers.get("Cookie"), _SESSION_COOKIE)
        username = _session_username(cookie, credential.key)
        if username is None:
            return False
        return self._demo.full_roster().get(username, {}).get("role") == "admin"

    def _do_ops_summary(self) -> None:
        """Content-free health summary for the operational healthcheck. Own bearer
        token only; no session is minted; off (404) unless the token is configured."""
        token = ops_summary.configured_token()
        if token is None:
            self._send_json({"error": "not found"}, status=404)
            return
        client = self.client_address[0]
        wait = _LOGIN_LIMITER.retry_after(client)
        if wait:
            self._send_json({"error": "too many attempts"}, status=429)
            return
        if not ops_summary.bearer_matches(self.headers.get("Authorization"), token):
            _LOGIN_LIMITER.failed(client)
            self._send_json({"error": "unauthorized"}, status=401)
            return
        live = self._demo.read_view()
        if live is None:
            self._send_json({"error": "not found"}, status=404)
            return
        poller = self._demo.poller
        frozen = (
            live
            if isinstance(live, HistoricalView)
            else poller.frozen_session
            if poller is not None
            else None
        )
        if frozen is not None:
            snap = live_serialize.snapshot(frozen, show_handler=False)
        else:
            with self._demo.lock:
                snap = live_serialize.snapshot(live, show_handler=False)
        self._send_json(ops_summary.project(snap))

    def _readiness(self) -> tuple[dict[str, object], int]:
        """Readiness: the dependencies this process needs are reachable.

        Demo/mock modes need nothing external, so ready is immediate. In browser
        mode the dashboard enqueues to Redis, so readiness pings it — a probe
        touches the shared queue, so a verdict is reused for
        ``_READINESS_TTL_SECONDS``. Reports, never raises: an unreachable queue
        is a 503, not a traceback."""
        global _readiness_cache  # noqa: PLW0603 - one process-wide cached verdict
        with _readiness_lock:
            now = time.monotonic()
            if _readiness_cache is not None and now - _readiness_cache[0] < _READINESS_TTL_SECONDS:
                return _readiness_cache[1], _readiness_cache[2]
            payload, status = self._probe_readiness()
            _readiness_cache = (now, payload, status)
            return payload, status

    def _probe_readiness(self) -> tuple[dict[str, object], int]:
        """One uncached readiness probe (see ``_readiness``)."""
        from translog_quote.config import WebCargoMode, load_settings

        settings = load_settings()
        mode = settings.webcargo.mode
        if mode is not WebCargoMode.BROWSER:
            return {"status": "ready", "mode": mode.value}, 200
        try:
            from redis import Redis

            Redis.from_url(
                settings.queue.redis_url, socket_connect_timeout=5, socket_timeout=5
            ).ping()
        except Exception as exc:  # noqa: BLE001 - readiness reports failure as 503
            from translog_quote.observability import get_logger

            get_logger("interface.web").warning(
                "readiness: redis unreachable (%s)", type(exc).__name__
            )
            return {
                "status": "not ready",
                "mode": mode.value,
                "redis": "unreachable",
            }, 503
        return {"status": "ready", "mode": mode.value, "redis": "ok"}, 200

    def log_message(self, fmt: str, *args: object) -> None:  # noqa: N802 - http.server API
        """Route http.server's access log through the structured logger rather
        than stderr, so a deployed run's request lines land with everything
        else the app logs."""
        from translog_quote.observability import get_logger

        get_logger("interface.web").info(
            "%s %s", self.address_string(), _redact_onboarding_query(fmt % args)
        )

    # ------------------------------------------------------------- routing --

    def do_GET(self) -> None:  # noqa: N802 - fixed by http.server
        raw_path, _, query = self.path.partition("?")
        path = raw_path

        # Health probes are unauthenticated on purpose: a monitor carries no
        # dashboard password, and these expose no client data.
        if path == "/health":
            self._send_json({"status": "ok"})
            return
        if path == "/health/ready":
            payload, status = self._readiness()
            self._send_json(payload, status=status)
            return
        if path == ops_summary.OPS_SUMMARY_PATH:
            self._do_ops_summary()
            return

        # The sign-in surface is served WITHOUT auth — it is how a session is
        # obtained. A closed table, exactly like the gated ones, so this opens
        # no path beyond the login page, its assets and the brand icon.
        public = _PUBLIC_FILES.get(path) or _ADMIN_PUBLIC_FILES.get(path)
        if public is not None:
            filename, content_type = public
            self._send_bytes((_STATIC_DIR / filename).read_bytes(), content_type)
            return

        # Hosted Gmail onboarding: the employee's connect page and Google's
        # callback. Public by design (the link is the credential), a closed
        # table, and absent entirely when onboarding is not configured.
        if path in _ONBOARD_FILES or path == "/onboard/callback":
            if (
                path == "/onboard/callback"
                and self._demo.maintenance_read_only
                and not self._demo.reconnection
            ):
                self._send_json({"error": "maintenance mode: writes are disabled"}, status=503)
                return
            self._do_onboard_get(path, query)
            return

        # The admin console: its own gate, its own cookie. An operator session
        # does not open it; a console with no admin secret is not served at all.
        _admin_api = {
            "/api/admin/state",
            "/api/admin/mailboxes",
            "/api/admin/handlers",
            "/api/admin/users",
        }
        if path in _ADMIN_FILES or path in _admin_api:
            self._do_admin_get(path)
            return

        if not self._authenticated():
            self._reject_unauthenticated(path)
            return

        if shadow_review.handles(path):
            self._do_shadow_review("GET", path, query)
            return

        if path == "/api/state" and self._demo.history is not None:
            self._send_json({"error": "not found"}, status=404)
            return
        if path == "/api/state":
            with self._demo.lock:
                self._send_json(serialize.snapshot(self._demo.session))
            return

        if path == "/api/live/state":
            live = self._demo.read_view()
            if live is None:
                self._send_json({"error": "not found"}, status=404)
                return
            is_admin = self._is_admin_session()
            slot = self._session_slot()
            if self._mailbox_unavailable(slot, live):
                return
            poller = self._demo.poller
            # The poller publishes restored state before it starts mailbox I/O.
            # Apply the operator's access scope to every read of that snapshot.
            selected = _selected(query)
            frozen = (
                live
                if isinstance(live, HistoricalView)
                else poller.frozen_session
                if poller is not None
                else None
            )
            if frozen is not None:
                snap = live_serialize.snapshot(
                    frozen,
                    selected=selected,
                    include_archived=_archived(query),
                    show_handler=is_admin,
                    account_filter=slot,
                )
                if is_admin:
                    snap["admin_summary"] = live_serialize.admin_mailboxes_summary(frozen)
            else:
                with self._demo.lock:
                    snap = live_serialize.snapshot(
                        live,
                        selected=selected,
                        include_archived=_archived(query),
                        # The live desk — its tiles, pending list and completed list —
                        # is scoped to the operator's OWN mailbox, admin included. This
                        # keeps the per-slot `received = pending + quoted + closed` and
                        # tile = list invariants intact, and never hands an admin
                        # another mailbox's pending to action (which the 403 ownership
                        # guard would refuse anyway). An admin still sees who handled
                        # each of their own, alongside the cross-mailbox summary.
                        show_handler=is_admin,
                        account_filter=slot,
                    )
                    if is_admin:
                        snap["admin_summary"] = live_serialize.admin_mailboxes_summary(live)
            snap["is_admin"] = is_admin
            self._annotate_history(snap, live, slot)
            self._send_state_json(snap)
            return

        if path == "/api/live/original":
            self._do_live_original(query)
            return

        if path == "/api/live/archive":
            # Search text must not travel in a URL (access and edge logs keep
            # URLs); the desk posts it. A GET still serves filters-only reads.
            if parse_qs(query, keep_blank_values=False).get("q"):
                self._send_json(
                    {"error": "Send search text in a POST request body, not the URL."},
                    status=400,
                )
                return
            self._do_live_archive(query)
            return

        table = _LIVE_FILES if self._demo.is_live else _STATIC_FILES
        static = table.get(path)
        if static is None:
            self._send_json({"error": "not found"}, status=404)
            return
        filename, content_type = static
        self._send_dashboard_asset(filename, content_type)

    def _send_dashboard_asset(self, filename: str, content_type: str) -> None:
        content = (_STATIC_DIR / filename).read_bytes()
        if self._demo.maintenance_read_only and filename in {"live.html", "admin.html"}:
            content = content.replace(b"<!-- maintenance-notice -->", _MAINTENANCE_NOTICE, 1)
            content = content.replace(b"<body>", b'<body data-maintenance="true">', 1)
        self._send_bytes(content, content_type)

    @staticmethod
    def _annotate_history(
        payload: dict[str, object],
        view: LiveSession | MultiAccountSession | HistoricalView,
        slot: str | None,
    ) -> None:
        if isinstance(view, HistoricalView):
            metadata = view.metadata(slot)
            payload["history_availability"] = metadata
            summary = payload.get("admin_summary")
            if isinstance(summary, dict):
                summary["history_availability"] = view.metadata(None)
            if metadata["read_only"] and "mode" in payload:
                payload["mode"] = {
                    "badge": "HISTORICAL RECORDS",
                    "banner": None,
                    "notes": {
                        "inbound": "Stored records; Gmail disconnected",
                        "outbound": "Disabled for historical records",
                    },
                    "approver_address": "",
                }

    def _mailbox_unavailable(
        self,
        slot: str | None,
        live: LiveSession | MultiAccountSession | HistoricalView,
    ) -> bool:
        if isinstance(live, HistoricalView) and not live.sessions:
            self._send_json(
                {
                    "error": "Mailbox history is unavailable. Records have not been changed.",
                    "mailbox_unavailable": True,
                },
                status=503,
            )
            return True
        if (
            slot is not None
            and isinstance(live, (MultiAccountSession, HistoricalView))
            and (self._demo.maintenance_read_only or isinstance(live, HistoricalView))
        ):
            if slot in live.sessions:
                return False
            self._send_json(
                {
                    "error": "Your mailbox history is temporarily unavailable. "
                    "Your records are preserved.",
                    "mailbox_unavailable": True,
                },
                status=503,
            )
            return True
        return False

    def _rejects_cross_site(self) -> bool:
        """Whether this request must be refused as not same-origin.

        Two cheap, standard defences for a localhost-only server, and nothing
        that a legitimate same-origin `fetch` from the served page ever trips:

        - **Host must be loopback, or a name the operator declared** in
          `TRANSLOG_ALLOWED_HOSTS`. Defeats DNS rebinding, where an attacker
          domain resolves to 127.0.0.1 so its page can reach this server.
        - **State-changing POSTs must be `application/json`.** A cross-site HTML
          form can only send `text/plain`, form-encoded or multipart bodies
          without provoking a CORS preflight; this server sends no CORS headers,
          so a preflight fails and the browser never sends the real request.
          Requiring JSON therefore turns away the one CSRF shape that needs no
          preflight. The page's own `fetch` sets this header already.

        Refused requests get a 403 with a fixed body — the reason is not worth
        teaching an attacker to satisfy.
        """
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip().lower()
        if host not in _allowed_hosts():
            return True
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        return content_type != "application/json"

    def do_POST(self) -> None:  # noqa: N802 - fixed by http.server
        path = self.path.split("?", 1)[0]

        # Railway private ingress reaches this same handler. The session
        # handlers still apply their original credential and cross-site checks.
        if (
            self._demo.maintenance_read_only
            and path not in _MAINTENANCE_SESSION_POSTS
            and path != "/api/live/archive"  # a read that travels as a POST
            and not (
                self._demo.reconnection
                and path
                in {
                    "/onboard/inspect",
                    "/onboard/start",
                    "/api/admin/mailboxes/invite",
                    "/api/admin/mailboxes/reauth",
                }
            )
        ):
            self._send_json({"error": "maintenance mode: writes are disabled"}, status=503)
            return

        # Sign-in and sign-out come before the auth gate — one grants a session,
        # the other clears it — but still pass the same cross-site guard every
        # other POST does, so neither can be driven from a foreign origin.
        if path == "/login":
            self._do_login()
            return
        if path == "/signup":
            self._do_signup()
            return
        if path == "/logout":
            self._do_logout()
            return
        if path == "/admin/login":
            self._do_admin_login()
            return
        if path == "/admin/logout":
            self._do_admin_logout()
            return
        if path.startswith("/api/admin/"):
            self._do_admin_post(path.removeprefix("/api/admin/"))
            return
        if path in {"/onboard/inspect", "/onboard/start"}:
            self._do_onboard_post(path.removeprefix("/onboard/"))
            return

        if not self._authenticated():
            # A 401 with NO `WWW-Authenticate` header: the dashboard's own
            # fetch layer redirects to /login on this, and the browser never
            # shows a native credential popup.
            self._send_unauthorized()
            return
        if self._rejects_cross_site():
            self._send_json({"error": "forbidden"}, status=403)
            return
        if shadow_review.handles(path):
            self._do_shadow_review("POST", path, "")
            return
        if path.startswith("/api/live/"):
            name = path.removeprefix("/api/live/")
            if name == "archive":
                self._do_live_archive_post()
            elif name in _LIVE_READS:
                self._do_live_preview()
            else:
                self._do_live_post(name)
            return

        prefix = "/api/action/"
        if self._demo.history is not None and path.startswith(prefix):
            self._send_json({"error": "not found"}, status=404)
            return
        if not path.startswith(prefix):
            self._send_json({"error": "not found"}, status=404)
            return

        name = path.removeprefix(prefix)
        try:
            with self._demo.lock:
                if name == "reset":
                    self._demo.reset_session()
                elif name in _ACTIONS:
                    _ACTIONS[name](self._demo.session)
                else:
                    self._send_json({"error": f"unknown action: {name}"}, status=404)
                    return
                self._send_json(serialize.snapshot(self._demo.session))
        except DemoSequenceError as exc:
            self._send_json({"error": str(exc)}, status=409)
        except TranslogError as exc:
            # The class of failure, never its contents: adapter messages can
            # carry provider detail that does not belong in a browser.
            #
            # Logged in full on the way past, though. Redacting the browser's
            # copy is the point; redacting the operator's too left a 500 whose
            # only trace was the access-log line, and the sentence naming what
            # actually broke was discarded at exactly the moment somebody
            # needed it.
            _log.warning("Live action %s failed: %s", name, exc)
            self._send_json({"error": type(exc).__name__}, status=500)

    # --------------------------------------------------------------- sign-in --

    def _do_login(self) -> None:
        """Establish a session from a submitted email + password, or refuse it.

        Same-origin only (the cross-site guard), JSON body only. When no signing
        credential is configured auth is off (loopback dev), so any sign-in
        succeeds without a cookie. Otherwise the email is matched against the
        operator roster (TRANSLOG_USERS) and the password against the scrypt
        hash that operator set at signup; a match mints a per-user session
        scoped to their one mailbox. The shared dashboard token, if still set,
        is accepted only as an all-accounts recovery password — it is never
        shown on the page. A mismatch is a plain 401 carrying NO
        `WWW-Authenticate` header, so the browser never shows its native popup.
        Neither field is ever logged.
        """
        if self._rejects_cross_site():
            self._send_json({"error": "forbidden"}, status=403)
            return
        try:
            body = self._read_json()
        except ValueError:
            self._send_json({"error": "request body must be a JSON object"}, status=400)
            return

        credential = self._dashboard_credential()
        if credential is None:
            self._send_json({"ok": True})
            return

        client = self._client_key()
        wait = _LOGIN_LIMITER.retry_after(client)
        if wait:
            self._send_json({"error": "too many attempts", "retry_after_seconds": wait}, status=429)
            return
        password = body.get("password")
        username = body.get("username")
        if not isinstance(password, str):
            _LOGIN_LIMITER.failed(client)
            self._send_json({"error": "invalid credentials"}, status=401)
            return
        # A named operator: email on the roster, password matching the stored
        # hash. Verified only against the hash they set — never the environment.
        if isinstance(username, str):
            session = self._verify_operator(username, password)
            if session is not None:
                _LOGIN_LIMITER.succeeded(client)
                self._send_json({"ok": True}, set_cookie=_set_session_header(session))
                return
        # Recovery: the dashboard token, if still set, as an all-accounts
        # password. Not offered on the login page; here for an administrator.
        # Switched off once every operator has an account of their own.
        if not _shared_login_disabled() and credential.verify(password):
            _LOGIN_LIMITER.succeeded(client)
            self._send_json(
                {"ok": True}, set_cookie=_set_session_header(_mint_session(credential.key))
            )
            return
        _LOGIN_LIMITER.failed(client)
        self._send_json({"error": "invalid credentials"}, status=401)

    def _verify_operator(self, username: str, password: str) -> str | None:
        """A minted per-user session when ``username`` is on the roster and
        ``password`` matches the hash that operator set at signup; else None.

        Fails closed: an email off the roster, a roster entry with no mailbox
        slot, no store, or no stored password all yield None, so a roster entry
        alone never signs anyone in and no operator is admitted unscoped.
        """
        email = username.strip().lower()
        if not self._demo.full_roster().get(email, {}).get("slot"):
            return None
        store = self._demo.user_store
        if store is None:
            return None
        record = store.password(email)
        if record is None or not verify_secret(password.strip(), record.hash):
            return None
        credential = self._dashboard_credential()
        if credential is None:
            return None
        return _mint_user_session(credential.key, email)

    def _do_signup(self) -> None:
        """Self-service registration is CLOSED (emergency, security).

        Anyone who knew a roster email could claim that account, so no request can
        register one now: after the same-origin and rate-limit checks every request
        gets the same 403, whatever the email (registered, unregistered, admin,
        unknown) and whatever the body. Nothing is looked up, hashed or stored, and
        the body is not parsed, so the response cannot reveal which addresses exist.
        Registered operators are unaffected: they sign in at /login."""
        if self._rejects_cross_site():
            self._send_json({"error": "forbidden"}, status=403)
            return
        client = "signup:" + self._client_key()
        wait = _LOGIN_LIMITER.retry_after(client)
        if wait:
            self._send_json({"error": "too many attempts", "retry_after_seconds": wait}, status=429)
            return
        # Every attempt counts against the limiter, so the closed endpoint cannot be
        # hammered either. Consume (never parse) the body so the connection stays framed.
        _LOGIN_LIMITER.failed(client)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if 0 < length <= _MAX_BODY_BYTES:
            self.rfile.read(length)
        self._send_json({"error": _SIGNUP_CLOSED_MESSAGE}, status=403)

    def _client_key(self) -> str:
        """The address a sign-in attempt is counted against. Behind Railway's
        proxy the socket is the proxy, so the LAST X-Forwarded-For hop — the one
        the proxy appended, which a client cannot forge — is used; directly
        served, the socket address."""
        forwarded = self.headers.get("X-Forwarded-For") or ""
        hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
        return hops[-1] if hops else self.client_address[0]

    def _do_logout(self) -> None:
        """Clear the session cookie. Same-origin only; always succeeds, so a
        page can sign out without first proving it was signed in."""
        if self._rejects_cross_site():
            self._send_json({"error": "forbidden"}, status=403)
            return
        self._send_json({"ok": True}, set_cookie=_clear_session_header())

    # --------------------------------------------------------------- admin --

    def _do_admin_login(self) -> None:
        """Establish an ADMIN session from the admin secret. Same-origin only,
        rate-limited like the dashboard sign-in (its own counter), and refused
        outright — 503, not open — when no admin secret is configured."""
        if self._rejects_cross_site():
            self._send_json({"error": "forbidden"}, status=403)
            return
        try:
            body = self._read_json()
        except ValueError:
            self._send_json({"error": "request body must be a JSON object"}, status=400)
            return
        console = self._demo.admin
        credential = console.admin_credential() if console is not None else None
        if credential is None:
            self._send_json(
                {"error": "The admin console is not configured. Set TRANSLOG_ADMIN_TOKEN."},
                status=503,
            )
            return
        client = "admin:" + self._client_key()
        wait = _LOGIN_LIMITER.retry_after(client)
        if wait:
            self._send_json({"error": "too many attempts", "retry_after_seconds": wait}, status=429)
            return
        password = body.get("password")
        if not isinstance(password, str) or not credential.verify(password):
            _LOGIN_LIMITER.failed(client)
            self._send_json({"error": "invalid credentials"}, status=401)
            return
        _LOGIN_LIMITER.succeeded(client)
        self._send_json({"ok": True}, set_cookie=self._admin_cookie(credential))

    @staticmethod
    def _admin_cookie(credential: Credential) -> str:
        return _set_session_header(
            _mint_session(credential.key, ttl_seconds=_ADMIN_SESSION_TTL_SECONDS),
            name=_ADMIN_COOKIE,
            ttl_seconds=_ADMIN_SESSION_TTL_SECONDS,
        )

    def _do_admin_logout(self) -> None:
        if self._rejects_cross_site():
            self._send_json({"error": "forbidden"}, status=403)
            return
        self._send_json({"ok": True}, set_cookie=_clear_session_header(name=_ADMIN_COOKIE))

    def _do_admin_get(self, path: str) -> None:
        console = self._demo.admin
        if console is None:
            self._send_json({"error": "not found"}, status=404)
            return
        if console.admin_credential() is None:
            self._send_json(
                {"error": "The admin console is not configured. Set TRANSLOG_ADMIN_TOKEN."},
                status=503,
            )
            return
        if not self._admin_authenticated():
            if path in _ADMIN_PAGE_PATHS:
                self._redirect("/admin/login")
            else:
                self._send_json({"error": "unauthorized"}, status=401)
            return
        static = _ADMIN_FILES.get(path)
        if static is not None:
            filename, content_type = static
            self._send_dashboard_asset(filename, content_type)
            return
        if path == "/api/admin/mailboxes":
            self._send_json(self._mailboxes_state())
            return
        if path == "/api/admin/users":
            self._do_roster_list()
            return
        if path == "/api/admin/handlers":
            with self._demo.lock:
                live = self._demo.read_view()
                if live is None:
                    self._send_json({"error": "not found"}, status=404)
                    return
                report = live_serialize.handlers_report(live)
                self._annotate_history(report, live, None)
                self._send_json(report)
            return
        with self._demo.lock:
            self._send_json(console.state())

    def _mailboxes_state(self) -> dict[str, object]:
        service = self._demo.onboarding
        if service is None:
            if self._demo.history is not None:
                with self._demo._history_lock:
                    view = self._demo.history.view()
                return {
                    "configured": True,
                    "slots": [
                        {
                            "slot": row["account"],
                            "address": row["address"],
                            "state": "historical",
                            "read_only": True,
                            "history_available": row["available"],
                            "history_complete": row["complete"],
                        }
                        for row in view.availability
                    ],
                    "history_availability": view.metadata(None),
                }
            return {"configured": False, "slots": []}
        rows = slots_payload(service.slot_table())
        if self._demo.reconnection:
            rows = [
                dict(row, address=service.bindings[str(row["slot"])], reconnect_only=True)
                for row in rows
                if str(row["slot"]) in service.bindings
            ]
        return {"configured": True, "slots": rows}

    def _do_admin_post(self, name: str) -> None:
        """One admin action: a named person rotating a secret. The console
        validates and audits; a refusal comes back as a 409 sentence. Rotating
        the admin secret re-mints this very session under the new key."""
        console = self._demo.admin
        if name.startswith("mailboxes/"):
            self._do_mailbox_post(name.removeprefix("mailboxes/"))
            return
        if name == "users/reset":
            self._do_user_reset()
            return
        if name == "users/add":
            self._do_roster_add()
            return
        if console is None or name not in _ADMIN_ACTIONS:
            self._send_json({"error": "not found"}, status=404)
            return
        if not self._admin_authenticated():
            self._send_json({"error": "unauthorized"}, status=401)
            return
        if self._rejects_cross_site():
            self._send_json({"error": "forbidden"}, status=403)
            return
        try:
            body = self._read_json()
        except ValueError:
            self._send_json({"error": "request body must be a JSON object"}, status=400)
            return
        try:
            with self._demo.lock:
                fresh = console.rotate(
                    kind=body.get("kind"),
                    current=body.get("current"),
                    new=body.get("new"),
                    by=body.get("by"),
                )
                cookie = self._admin_cookie(fresh) if body.get("kind") == "admin" else None
                self._send_json({"ok": True, "state": console.state()}, set_cookie=cookie)
        except AdminRefused as exc:
            self._send_json({"error": str(exc)}, status=409)
        except TranslogError as exc:
            # Class and location only: the body carries secrets being rotated.
            _log.warning("Admin action %s failed: %s", name, describe_failure(exc))
            self._send_json({"error": type(exc).__name__}, status=500)
        except Exception as exc:  # noqa: BLE001 - the boundary of the process
            _log.error("Unhandled failure in admin action %s: %s", name, describe_failure(exc))
            self._send_json({"error": type(exc).__name__}, status=500)

    def _do_user_reset(self) -> None:
        """Password reset is DISABLED while registration is closed.

        Clearing a password would leave the account unclaimed, and /signup no longer
        lets its owner set a new one, so a reset would lock an operator out (and
        reopen the account to whoever could claim it). Admin-gated and same-origin as
        before; then a 409 with the user store untouched: no password is cleared."""
        if not self._admin_authenticated():
            self._send_json({"error": "unauthorized"}, status=401)
            return
        if self._rejects_cross_site():
            self._send_json({"error": "forbidden"}, status=403)
            return
        self._send_json({"error": _USER_RESET_CLOSED_MESSAGE}, status=409)

    def _do_roster_add(self) -> None:
        """Add an email to the dynamic operator roster (admin-gated).

        The slot is auto-assigned as the next unused one in account-a … account-p
        order. Security: an email must be on the roster before anyone can /signup
        with it. The env-var roster is never modified and wins on a conflict."""
        if not self._admin_authenticated():
            self._send_json({"error": "unauthorized"}, status=401)
            return
        if self._rejects_cross_site():
            self._send_json({"error": "forbidden"}, status=403)
            return
        store = self._demo.roster_store
        if store is None:
            self._send_json({"error": "Roster store not configured."}, status=503)
            return
        try:
            body = self._read_json()
        except ValueError:
            self._send_json({"error": "request body must be a JSON object"}, status=400)
            return
        raw_email = body.get("email")
        raw_by = body.get("by")
        if not isinstance(raw_email, str) or not isinstance(raw_by, str):
            self._send_json({"error": "email and by are required"}, status=400)
            return
        email = raw_email.strip().lower()
        by = raw_by.strip()
        if not email or not by:
            self._send_json({"error": "email and by must not be empty"}, status=400)
            return
        if email in _load_users():
            self._send_json(
                {"error": "This email is already on the static roster (TRANSLOG_USERS)."},
                status=409,
            )
            return
        # Auto-assign: first slot in a-p order not already taken in the full roster.
        all_slots = [f"account-{c}" for c in "abcdefghijklmnop"]
        used_slots = {v.get("slot", "") for v in self._demo.full_roster().values()}
        available = [s for s in all_slots if s not in used_slots]
        if not available:
            self._send_json(
                {"error": "All 16 slots are taken. Remove an operator first."},
                status=409,
            )
            return
        slot = available[0]
        try:
            with self._demo.lock:
                store.set_slot(email, slot)
                self._demo.invalidate_roster_cache()
        except RuntimeError as exc:
            _log.warning("Roster add failed: %s", exc)
            self._send_json({"error": str(exc)}, status=503)
            return
        _log.warning("Admin console: %s added %s → %s to the dynamic roster.", by, email, slot)
        self._send_json({"ok": True, "email": email, "slot": slot})

    def _do_roster_list(self) -> None:
        """Return the full operator roster (static + dynamic) for the admin console."""
        store = self._demo.roster_store
        entries: list[dict[str, str]] = []
        for em, info in _load_users().items():
            entries.append({"email": em, "slot": info.get("slot", ""), "source": "static"})
        if store is not None:
            static_emails = {e["email"] for e in entries}
            for em, sl in store.all().items():
                if em not in static_emails:
                    entries.append({"email": em, "slot": sl, "source": "dynamic"})
        entries.sort(key=lambda x: x["email"])
        self._send_json({"configured": True, "entries": entries})

    def _do_mailbox_post(self, action: str) -> None:
        """One mailbox-slot action by a named admin. The service validates and
        audits; a refusal is a 409 sentence. The invite response carries the full
        link — the one time it is ever shown."""
        service = self._demo.onboarding
        if service is None or action not in _MAILBOX_ACTIONS:
            self._send_json({"error": "not found"}, status=404)
            return
        if self._demo.reconnection and action not in {"invite", "reauth"}:
            self._send_json({"error": "not found"}, status=404)
            return
        if not self._admin_authenticated():
            self._send_json({"error": "unauthorized"}, status=401)
            return
        if self._rejects_cross_site():
            self._send_json({"error": "forbidden"}, status=403)
            return
        try:
            body = self._read_json()
        except ValueError:
            self._send_json({"error": "request body must be a JSON object"}, status=400)
            return
        slot = body.get("slot")
        extra: dict[str, object] = {}
        try:
            operator = checked_operator(body.get("by"))
            if not isinstance(slot, str):
                raise OnboardingRefused("That is not one of the 16 mailbox slots.")
            if action in {"invite", "reauth"}:
                address = body.get("address")
                if not isinstance(address, str):
                    raise OnboardingRefused("That does not look like an email address.")
                issued = service.create_invite(
                    slot=slot, address=address, operator=operator, reauth=action == "reauth"
                )
                extra = {
                    "link": issued.url,
                    "expires_at": issued.expires_at.isoformat() if issued.expires_at else None,
                }
            elif action == "disconnect":
                extra = {"revoked_at_google": service.disconnect(slot=slot, operator=operator)}
            else:
                service.set_disabled(slot=slot, disabled=action == "disable", operator=operator)
            self._send_json({"ok": True, **extra, **self._mailboxes_state()})
        except (AdminRefused, OnboardingRefused) as exc:
            self._send_json({"error": str(exc)}, status=409)
        except Exception as exc:  # noqa: BLE001 - the boundary of the process
            _log.error(
                "Unhandled failure in mailbox action %s for slot %s: %s",
                action,
                safe_id(slot),
                describe_failure(exc),
            )
            self._send_json({"error": type(exc).__name__}, status=500)

    # ------------------------------------------------------------- onboard --

    def _do_onboard_get(self, path: str, query: str) -> None:
        """The connect page and its assets, or Google's callback.

        The callback is authenticated by the server-held `state` and by the
        binding cookie of the browser that started the consent — never by the
        link — and always ends in a 302 to `/onboard?result=<closed set>`: the
        target is built here from the outcome enum, never from request input."""
        service = self._demo.onboarding
        if service is None:
            self._send_json({"error": "not found"}, status=404)
            return
        static = _ONBOARD_FILES.get(path)
        if static is not None:
            filename, content_type = static
            content = (_STATIC_DIR / filename).read_bytes()
            if self._demo.reconnection and filename == "onboard.html":
                content = content.replace(b"<body ", b'<body data-reconnect-only="true" ', 1)
            self._send_bytes(content, content_type)
            return
        client = "onboard:" + self._client_key()
        if _ONBOARD_LIMITER.retry_after(client):
            self._redirect(
                f"/onboard?result={Outcome.UNAVAILABLE.value}",
                set_cookie=self._clear_onboard_cookie(),
            )
            return
        params = parse_qs(query, keep_blank_values=False)

        def first(name: str) -> str | None:
            values = params.get(name)
            return values[0][:_MAX_CALLBACK_PARAM] if values else None

        try:
            result = service.complete(
                code=first("code"),
                state=first("state"),
                error=first("error"),
                binding=_cookie_value(self.headers.get("Cookie"), _ONBOARD_COOKIE),
            )
            outcome = result.outcome
        except Exception as exc:  # noqa: BLE001 - the public edge: a sentence, not a trace
            _log.error(
                "Unhandled failure completing an onboarding callback: %s", describe_failure(exc)
            )
            outcome = Outcome.UNAVAILABLE
        if outcome is Outcome.INVALID_STATE:
            _ONBOARD_LIMITER.failed(client)
        self._redirect(f"/onboard?result={outcome.value}", set_cookie=self._clear_onboard_cookie())

    def _do_onboard_post(self, name: str) -> None:
        """`inspect` (is this link usable, and for which address) and `start`
        (begin consent, return Google's URL). The link travels in the JSON body,
        never a URL; every bad link answers the same 404."""
        service = self._demo.onboarding
        if service is None:
            self._send_json({"error": "not found"}, status=404)
            return
        if self._rejects_cross_site():
            self._send_json({"error": "forbidden"}, status=403)
            return
        try:
            body = self._read_json()
        except ValueError:
            self._send_json({"error": "request body must be a JSON object"}, status=400)
            return
        client = "onboard:" + self._client_key()
        wait = _ONBOARD_LIMITER.retry_after(client)
        if wait:
            self._send_json({"error": "too many attempts", "retry_after_seconds": wait}, status=429)
            return
        link = body.get("link")
        link = link if isinstance(link, str) else ""
        try:
            if name == "inspect":
                view = service.inspect(link)
                if view is None:
                    _ONBOARD_LIMITER.failed(client)
                    self._send_json({"error": "invalid"}, status=404)
                    return
                self._send_json({"status": view.status.value, "address": view.address})
                return
            started = service.start(link)
        except Exception as exc:  # noqa: BLE001 - the public edge
            _log.error("Unhandled failure in onboarding %s: %s", name, describe_failure(exc))
            self._send_json({"error": "unavailable"}, status=503)
            return
        if started is None:
            _ONBOARD_LIMITER.failed(client)
            self._send_json({"error": "invalid"}, status=404)
            return
        self._send_json(
            {"url": started.url},
            set_cookie=(
                f"{_ONBOARD_COOKIE}={started.browser_binding}; HttpOnly; Secure; SameSite=Lax; "
                f"Path={_ONBOARD_COOKIE_PATH}; Max-Age={PENDING_TTL_SECONDS}"
            ),
        )

    @staticmethod
    def _clear_onboard_cookie() -> str:
        return (
            f"{_ONBOARD_COOKIE}=; HttpOnly; Secure; SameSite=Lax; "
            f"Path={_ONBOARD_COOKIE_PATH}; Max-Age=0"
        )

    # ---------------------------------------------------------------- live --

    def _live_history_scope_allows(
        self,
        live: LiveSession | MultiAccountSession,
        slot: str | None,
        request_id: str | None,
    ) -> bool:
        history = self._demo.history
        if history is None:
            return True
        if request_id is not None and request_id not in live.requests:
            return False
        if isinstance(live, MultiAccountSession):
            owner = live.account_of(request_id) if request_id is not None else slot
            if owner is not None:
                active = live.sessions.get(owner)
                return active is not None and history.matches_live_identity(owner, active)
        return True

    def _do_live_post(self, name: str) -> None:
        """The three live actions. Each is a person doing something.

        `poll` reads the mailbox and sends nothing. `clarification/approve` and
        `quotation/decide` are the two human gates, and neither has a default:
        both require a named person in the request body, and the decision is
        applied by the existing pipeline, not by this handler.
        """
        live = self._demo.live
        if live is None or name not in _LIVE_ACTIONS:
            self._send_json({"error": "not found"}, status=404)
            return

        try:
            body = self._read_json()
        except ValueError:
            self._send_json({"error": "request body must be a JSON object"}, status=400)
            return

        slot = self._session_slot()
        request_id = _str_or_none(body.get("request_id"))
        if slot is not None and request_id is not None and not request_id.startswith(slot + ":"):
            self._send_json({"error": "unauthorized"}, status=403)
            return

        if name.startswith("ambiguous/") and not self._authorize_ambiguous(live, slot, body):
            return

        if name in _INTENT_DECISIONS and not self._require_individual(body):
            return

        poller = self._demo.poller
        try:
            with self._demo.lock:
                if not self._live_history_scope_allows(live, slot, request_id):
                    self._send_json({"error": "Historical mailbox is read-only."}, status=409)
                    return
                _LIVE_ACTIONS[name](live, body)
                snap = live_serialize.snapshot(
                    live,
                    selected=request_id,
                    include_archived=body.get("archived") is True,
                    show_handler=False,
                    account_filter=slot,
                )
                # Refresh the frozen copy so this action is immediately visible
                # to the lock-free state reads on subsequent polls.
                if poller is not None:
                    from translog_quote.interface.web.live_poller import _make_frozen

                    poller.frozen_session = _make_frozen(live)
            self._send_json(snap)
        except (LiveSequenceError, NotADecision, DeliveryHeld) as exc:
            # A client error: the operator asked for something out of order, or
            # sent something that is not a decision. Its text is written for a
            # person and carries no provider detail.
            self._send_json({"error": str(exc)}, status=409)
        except AutomationStateUnavailable as exc:
            # The shared pause flag could not be written: the operator must be
            # told in words that the pause (or resume) did NOT take. Its text
            # is written for a person and names no host.
            self._send_json({"error": str(exc)}, status=503)
        except TranslogError as exc:
            # The class of failure, never its contents: adapter messages can
            # carry provider detail that does not belong in a browser.
            #
            # Logged as class, request and code location, never its text: that
            # says whether the send token, the rate or the draft was at fault
            # without copying client correspondence or provider detail into logs.
            _log.warning(
                "Live action %s failed for request %s: %s",
                name,
                safe_id(request_id),
                describe_failure(exc),
            )
            self._send_json({"error": type(exc).__name__}, status=500)
        except Exception as exc:  # noqa: BLE001 - the boundary of the process
            # Not every failure below is a TranslogError — `NotADecision` and
            # the pydantic validation errors raised by domain types are plain
            # ValueErrors. Left uncaught one escapes as an empty 500 with
            # no JSON body, the browser's `response.json()` throws, and the
            # page reports that the server did not respond — which is both
            # wrong and unactionable. The class name is safe and says enough.
            _log.error(
                "Unhandled failure in live action %s for request %s: %s",
                name,
                safe_id(request_id),
                describe_failure(exc),
            )
            self._send_json({"error": type(exc).__name__}, status=500)

    def _require_individual(
        self,
        body: dict[str, object],
        what: str = "decide on this message",
        *,
        original: bool = False,
    ) -> bool:
        """Set ``body["by"]`` from the signed-in individual's session, whatever the body claims.

        The shared dashboard token proves neither a person nor a mailbox, so it is refused; with
        authentication off (loopback development) the typed name stands. Returns False after
        sending the refusal."""
        credential = self._dashboard_credential()
        if credential is None and _binds_publicly(str(self._demo.server_address[0])):
            # Authentication off is only ever meant for loopback development (startup
            # refuses a public bind without a password). If a public bind somehow has
            # none, an anonymous caller still must not decide customer correspondence.
            payload: dict[str, object] = {"error": "unauthorized"}
            if original:
                payload["reason"] = "original_unavailable"
            self._send_json(payload, status=403)
            return False
        if credential is not None:
            cookie = _cookie_value(self.headers.get("Cookie"), _SESSION_COOKIE)
            username = _session_username(cookie, credential.key)
            if username is None:
                # The shared dashboard token (or no valid per-user session) proves no
                # individual and no mailbox. A decision about customer correspondence
                # needs both, so it is refused rather than accepted under a typed name.
                payload = {
                    "error": f"Sign in with your own account to {what}. "
                    "The shared password is not enough."
                }
                if original:
                    payload["reason"] = "individual_session_required"
                self._send_json(payload, status=403)
                return False
            if not self._session_allows(username, cookie):
                # Defence in depth: the request gate already refuses this, but a
                # decision is attributed to a person, so it re-asks the roster and the
                # authoritative session floor.
                self._send_unauthorized()
                return False
            body["by"] = username
        return True

    def _authorize_ambiguous(
        self, live: LiveSession | MultiAccountSession, slot: str | None, body: dict[str, object]
    ) -> bool:
        """Individual and mailbox-level authorization for deciding on an ambiguous message.

        Only a signed-in individual may decide (a per-user session; never the shared
        dashboard token, which proves neither a person nor a mailbox). They are
        recorded under their own username, whatever the body claims, so the audit names
        who really decided. With authentication switched off (local development) the
        typed name is used, as for every other action. A mailbox-scoped operator may
        act only on messages of their own mailbox, and may attach only to a request
        of that mailbox. Returns False after sending the refusal."""
        if not self._require_individual(body):
            return False
        if slot is None:
            return True
        ref = _str_or_none(body.get("ref"))
        owner = getattr(live, "ambiguous_account", None)
        try:
            account = owner(ref) if callable(owner) and ref is not None else None
        except LiveSequenceError:
            account = None
        target = _str_or_none(body.get("request_id"))
        if account != slot or (target is not None and not target.startswith(slot + ":")):
            self._send_json({"error": "unauthorized"}, status=403)
            return False
        return True

    def _individual_session_ok(self) -> bool:
        """The quiet form of ``_require_individual``: whether the caller is still an individual."""
        credential = self._dashboard_credential()
        if credential is None:
            return not _binds_publicly(str(self._demo.server_address[0]))
        cookie = _cookie_value(self.headers.get("Cookie"), _SESSION_COOKIE)
        username = _session_username(cookie, credential.key)
        return username is not None and self._session_allows(username, cookie)

    def _shadow_caller(self, live: MultiAccountSession) -> shadow_review.Caller:
        """Who is asking, for the shadow reviewer, from THIS request's cookie.

        Only a named per-user session counts: not authentication-off, not the shared dashboard
        token, and never the ``/admin`` cookie (signed with a different key, so it cannot parse
        as a desk session). The roster and the session floor are asked again here, whatever the
        request gate already did. The mailbox is the session's own slot, and only if it is one of
        the running desk's sessions; anything else is unresolved and gets no mailbox."""
        credential = self._dashboard_credential()
        cookie = _cookie_value(self.headers.get("Cookie"), _SESSION_COOKIE)
        username = _session_username(cookie, credential.key) if credential is not None else None
        individual = username is not None and self._session_allows(username, cookie)
        slot = self._session_slot() if individual else None
        if slot not in live.sessions:
            slot = None
        accounts = {
            key: (session.account.state_id if session.account is not None else "")
            for key, session in live.sessions.items()
        }

        def held() -> dict[str, str]:
            if slot is None:
                return {}
            with self._demo.lock:
                return live.sessions[slot].held_message_requests()

        return shadow_review.Caller(
            individual=individual,
            username=username or "",
            slot=slot,
            is_admin=individual and self._is_admin_session(),
            accounts=accounts,
            held=held,
        )

    def _do_shadow_review(self, method: str, path: str, query: str) -> None:
        """The shadow reviewer's routes. 404 unless review is switched on AND this is the
        running multi-account desk; everything else is decided in ``shadow_review``."""
        service = self._demo.review
        live = self._demo.live
        if service is None or not isinstance(live, MultiAccountSession):
            self._send_json({"error": "not found"}, status=404)
            return
        body: dict[str, object] = {}
        if method == "POST":
            if not shadow_review.same_origin(
                self.headers.get("Host"),
                self.headers.get_all("Origin") or [],
                self.headers.get_all("Referer") or [],
                self.headers.get_all("Sec-Fetch-Site") or [],
            ):
                self._send_json({"error": "forbidden"}, status=403)
                return
            try:
                body = self._read_json()
            except (ValueError, UnicodeDecodeError):
                self._send_json({"error": "bad request"}, status=400)
                return
        caller = self._shadow_caller(live)
        response = (
            service.get(path, query, caller)
            if method == "GET"
            else service.post(path, body, caller)
        )
        if response.asset is not None:
            filename, content_type = response.asset
            self._send_bytes((_STATIC_DIR / filename).read_bytes(), content_type)
        else:
            self._send_json(response.body or {}, status=response.status)

    def _do_live_original(self, query: str) -> None:
        """The customer message behind a held request, for the person deciding on it.

        A read, but of customer correspondence, so it follows the rule for deciding on it: only an
        individually signed-in person (never the shared dashboard password, which proves neither a
        person nor a mailbox), and only for a request of their own mailbox. Nothing is stored,
        audited or counted; the browser may not cache it (``Cache-Control: no-store``)."""
        live = self._demo.live
        if live is None:
            self._send_json({"error": "not found"}, status=404)
            return
        request_id = _str_or_none(parse_qs(query).get("request_id", [""])[0])
        if request_id is None:
            self._send_json({"error": "A request id is required."}, status=400)
            return
        if not self._require_individual({}, "read the original message", original=True):
            return
        slot = self._session_slot()
        if slot is not None and not request_id.startswith(slot + ":"):
            self._send_json({"error": "unauthorized", "reason": "original_unavailable"}, status=403)
            return

        def authorize() -> bool:
            # Run by the session under the desk lock, before the Gmail call and again after it:
            # still an individual, still this mailbox's request, still a live (not historical) one.
            now_slot = self._session_slot()
            return (
                self._individual_session_ok()
                and (now_slot is None or request_id.startswith(now_slot + ":"))
                and self._live_history_scope_allows(live, now_slot, request_id)
            )

        try:
            # The desk lock is NOT held here: the session takes it only to check, and runs the
            # Gmail call outside it.
            original = live.original_message(request_id, lock=self._demo.lock, authorize=authorize)
            self._send_json({**original})
        except LiveSequenceError as exc:
            self._send_json({"error": str(exc)}, status=409)

    def _do_live_archive(self, query: str) -> None:
        """The archive search, from a GET query string or a POSTed JSON body.

        A read over every request the desk holds, however old. Same sign-in as
        the state read; the filters are parsed and bounded, and a malformed one
        is refused in words rather than guessed at.
        """
        live = self._demo.read_view()
        if live is None:
            self._send_json({"error": "not found"}, status=404)
            return
        try:
            asked = _archive_query(query)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return
        is_admin = self._is_admin_session()
        slot = self._session_slot()
        if self._mailbox_unavailable(slot, live):
            return
        poller = self._demo.poller
        frozen = (
            live
            if isinstance(live, HistoricalView)
            else poller.frozen_session
            if poller is not None
            else None
        )
        account_filter = None if is_admin else slot
        if frozen is not None:
            result = live_serialize.archive(
                frozen, asked, show_handler=is_admin, account_filter=account_filter
            )
        else:
            with self._demo.lock:
                result = live_serialize.archive(
                    live, asked, show_handler=is_admin, account_filter=account_filter
                )
        self._annotate_history(result, live, account_filter)
        _scope_row_actions(result, slot)
        self._send_json(result)

    def _do_live_archive_post(self) -> None:
        """The desk's archive search. A POST only so the search text travels in
        the body, never in a URL; authenticated and cross-site-guarded by the
        caller like every live POST, and read-only like the GET."""
        try:
            body = self._read_json()
        except ValueError:
            self._send_json({"error": "request body must be a JSON object"}, status=400)
            return
        pairs: list[tuple[str, str]] = []
        for name, value in body.items():
            if isinstance(value, bool) or not isinstance(value, str | int):
                self._send_json({"error": f"{name} must be text or a number"}, status=400)
                return
            pairs.append((name, str(value)))
        try:
            query = urlencode(pairs)
        except UnicodeError:  # a lone surrogate: JSON allows it, UTF-8 does not
            self._send_json({"error": "search text is not valid text"}, status=400)
            return
        # Same parser, bounds and refusals as the GET query string.
        self._do_live_archive(query)

    def _do_live_preview(self) -> None:
        """The client email APPROVE would send for the given choice and note.

        Read-only: it composes text with the same code that sends, and changes
        nothing. Authenticated and cross-site-guarded like every live POST (the
        caller already checked both). A POST rather than a GET only so the note
        travels in the body, never in a URL.
        """
        live = self._demo.live
        if live is None:
            self._send_json({"error": "not found"}, status=404)
            return
        try:
            body = self._read_json()
        except ValueError:
            self._send_json({"error": "request body must be a JSON object"}, status=400)
            return
        request_id = _str_or_none(body.get("request_id"))
        if request_id is None:
            self._send_json({"error": "A preview must name the request it is for."}, status=409)
            return
        slot = self._session_slot()
        if slot is not None and not request_id.startswith(slot + ":"):
            self._send_json({"error": "unauthorized"}, status=403)
            return
        try:
            with self._demo.lock:
                if not self._live_history_scope_allows(live, slot, request_id):
                    self._send_json({"error": "Historical mailbox is read-only."}, status=409)
                    return
                preview = live.preview_quotation(
                    request_id,
                    option=_str_or_none(body.get("option")),
                    rate_ref=_str_or_none(body.get("rate_ref")),
                    client_note=_str_or_none(body.get("client_note")),
                )
            self._send_json({**preview})
        except LiveSequenceError as exc:
            self._send_json({"error": str(exc)}, status=409)
        except Exception as exc:  # noqa: BLE001 - the boundary of the process
            _log.error(
                "Unhandled failure in quotation preview for request %s: %s",
                safe_id(request_id),
                describe_failure(exc),
            )
            self._send_json({"error": type(exc).__name__}, status=500)

    def _read_json(self) -> dict[str, object]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > _MAX_BODY_BYTES:
            raise ValueError("body too large")
        loaded = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("body is not an object")
        return loaded

    # ----------------------------------------------------------- responses --

    def _send_json(
        self, payload: dict[str, object], *, status: int = 200, set_cookie: str | None = None
    ) -> None:
        self._send_bytes(
            json.dumps(payload).encode("utf-8"),
            "application/json; charset=utf-8",
            status=status,
            set_cookie=set_cookie,
        )

    def _send_state_json(self, payload: dict[str, object]) -> None:
        """Send the per-operator state snapshot with gzip and a conditional ETag.

        Called only AFTER authentication, the mailbox-scope check and the
        serialisation that applies the session's slot, admin flag and selected
        request. The ETag is a digest of those exact response bytes, so it is
        scoped by construction: two sessions share a tag only if they would
        receive identical bytes, and a client can only present a tag for data it
        was already shown. A 304 therefore reveals nothing a 200 would not.

        The browser must not keep this on disk (`no-store`); the page holds the
        tag in memory and sends `If-None-Match` itself.
        """
        raw = json.dumps(payload).encode("utf-8")
        gzip_ok = len(raw) >= _GZIP_MIN_BYTES and _accepts_gzip(self.headers.get("Accept-Encoding"))
        # A strong tag names a byte sequence, and the gzip bytes differ from the
        # identity bytes, so the encoding is part of the tag.
        etag = '"' + hashlib.sha256(raw).hexdigest()[:32] + ('-gz"' if gzip_ok else '"')
        extra = (
            ("ETag", etag),
            ("Cache-Control", "no-store"),
            ("Vary", "Accept-Encoding, Cookie"),
        )
        if _etag_matches(self.headers.get("If-None-Match"), etag):
            self.send_response(304)
            for header, value in extra:
                self.send_header(header, value)
            for header, value in _SECURITY_HEADERS:
                self.send_header(header, value)
            self.end_headers()
            return
        body = raw
        if gzip_ok:
            body = gzip.compress(raw, compresslevel=6, mtime=0)
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if gzip_ok:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        for header, value in extra:
            self.send_header(header, value)
        for header, value in _SECURITY_HEADERS:
            self.send_header(header, value)
        self.end_headers()
        self.wfile.write(body)

    def _reject_unauthenticated(self, path: str) -> None:
        """Refuse an unauthenticated GET in the shape the caller understands.

        A browser navigating to a page is redirected to the sign-in page. Any
        other request — a `fetch` for JSON or a sub-resource — gets a 401 with
        NO `WWW-Authenticate` header, which the dashboard script turns into the
        same redirect. Neither response can raise the browser's native
        credential popup, because nothing here advertises Basic auth.
        """
        if self._floor_unavailable:
            self._send_floor_unavailable()
            return
        if path in _PAGE_PATHS:
            self._redirect("/login")
            return
        self._send_json({"error": "unauthorized"}, status=401)

    def _send_floor_unavailable(self) -> None:
        """Fail closed when the session floor cannot be read: 503, never access."""
        self._send_json({"error": "Session check unavailable. Please retry shortly."}, status=503)

    def _send_unauthorized(self) -> None:
        if self._floor_unavailable:
            self._send_floor_unavailable()
        else:
            self._send_json({"error": "unauthorized"}, status=401)

    def _redirect(self, location: str, *, set_cookie: str | None = None) -> None:
        """A 302 to a same-origin path, carrying the standard security headers
        and no body."""
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        if set_cookie is not None:
            self.send_header("Set-Cookie", set_cookie)
        for header, value in _SECURITY_HEADERS:
            self.send_header(header, value)
        self.end_headers()

    def _send_bytes(
        self, body: bytes, content_type: str, *, status: int = 200, set_cookie: str | None = None
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if set_cookie is not None:
            self.send_header("Set-Cookie", set_cookie)
        for header, value in _SECURITY_HEADERS:
            self.send_header(header, value)
        self.end_headers()
        self.wfile.write(body)


def run(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    settings: Settings | None = None,
    *,
    live: bool = False,
) -> int:
    """Serve the demonstration until interrupted.

    `live` swaps the scripted scenario for the real Gmail workflow. The session
    is built *before* the port is bound, so a missing credential or approver
    address stops the process with a readable sentence rather than serving a
    page that fails on its first click.

    Building it also fixes the demonstration's cutoff at this moment and starts
    the background poller. Between them that is the whole of "open the
    dashboard and send an enquiry": the mailbox's history is out of scope
    before the first read, and every read after that happens on its own.

    A live dashboard reachable from off the machine must carry a password. If
    the bind is not loopback and no ``TRANSLOG_DASHBOARD_TOKEN`` is set, the
    process refuses to start rather than serve real client data and a working
    "approve and send" button to anyone who knows the URL — the Host allowlist
    stops a cross-origin browser, not a direct request. The token is no longer a
    key anyone types — operators sign in with their own email and password — but
    it remains the key that signs every session cookie (``_mint_session``), so
    removing it does not "turn off the key", it turns off authentication: the
    refusal here keeps that from happening silently. A loopback bind stays open,
    so local development is unchanged.
    """
    if live and _binds_publicly(host) and _dashboard_token() is None:
        print(
            f"Refusing to serve the live dashboard on a non-loopback address ({host}) "
            f"without a session-signing secret. Keep {DASHBOARD_TOKEN_VAR} set (operators "
            "sign in with their own email and password; this only signs the cookie), or "
            "bind to 127.0.0.1 for local use."
        )
        return 2
    token = _dashboard_token()
    if live and _binds_publicly(host) and token is not None and len(token) < _MIN_TOKEN_CHARS:
        _log.warning(
            "%s is %d characters; use a random value of at least %d for a public dashboard.",
            DASHBOARD_TOKEN_VAR,
            len(token),
            _MIN_TOKEN_CHARS,
        )

    # A public bind must be the real workflow, never the scripted POC — which runs
    # on simulated data end to end. Loopback stays open for the local demo, and so
    # does the hosted staging preview, which preview_guard has already checked.
    if _binds_publicly(host) and not live and not preview_enabled(os.environ):
        print(
            f"Refusing to serve the scripted demonstration on a non-loopback address "
            f"({host}): it runs on simulated data. A public bind must run --live; bind "
            "to 127.0.0.1 for the local demo."
        )
        return 2

    if os.environ.get("TRANSLOG_ADMIN_TOKEN", "").strip():
        _log.info("Admin console enabled at /admin (TRANSLOG_ADMIN_TOKEN is set).")
    else:
        _log.info("Admin console disabled: TRANSLOG_ADMIN_TOKEN is not set.")

    live_session = None
    history = None
    server_settings = settings
    interval: float | None = None
    if live:
        from translog_quote.config import WebCargoMode, load_settings

        live_settings = settings or load_settings()
        server_settings = live_settings
        historical_runtime = (
            live_settings.demo.maintenance_read_only or live_settings.demo.history_only
        )
        if live_settings.onboarding.reconnect_only and not (
            live_settings.demo.history_only
            and live_settings.demo.maintenance_read_only
            and not live_settings.gmail.send_enabled
        ):
            print("Disconnected onboarding requires historical read-only operation.")
            return 2
        # A public (production) live bind must run the real WebCargo browser worker,
        # never a simulated provider in-process. Without this guard an unset or
        # mistaken TRANSLOG_WEBCARGO__MODE would silently serve invented rates to
        # real clients — the default mode is `mock`. Loopback binds may still use
        # simulated modes for local development.
        if (
            _binds_publicly(host)
            and not historical_runtime
            and live_settings.webcargo.mode is not WebCargoMode.BROWSER
        ):
            print(
                f"Refusing to serve a live dashboard on a non-loopback address ({host}) "
                f"with WebCargo mode '{live_settings.webcargo.mode.value}': it would search "
                "simulated rates in-process. Set TRANSLOG_WEBCARGO__MODE=browser so real "
                "WebCargo runs in the browser worker."
            )
            return 2
        if live_settings.onboarding.active_slots is not None and (
            historical_runtime
            or live_settings.gmail.send_enabled
            or live_settings.demo.startup_mode != "operations"
            or live_settings.gmail.accounts_dir is None
            or not live_settings.demo.history_manifest_json
        ):
            print("An explicit hosted roster requires read-only Gmail operations with history.")
            return 2
        try:
            if (
                historical_runtime
                or live_settings.demo.history_manifest
                or live_settings.demo.history_manifest_json
            ):
                history = build_historical_provider(live_settings)
            if not historical_runtime:
                if live_settings.onboarding.active_slots is not None:
                    assert history is not None
                    history.require_replay_watermarks(live_settings.onboarding.active_slots)
                live_session = build_live_session(live_settings)
                if history is not None:
                    history.view(live_session)  # validate explicit live identities before binding
                interval = live_settings.demo.poll_interval_seconds
        except TranslogError as exc:
            print(f"Cannot start the live demo: {exc}")
            return 2
        except (ValueError, OSError):
            print("Cannot start historical dashboard: check the explicit namespace manifest.")
            return 2

    onboarding = None
    if (
        live
        and history is not None
        and (
            live_settings.onboarding.reconnect_only
            or live_settings.onboarding.active_slots is not None
        )
    ):
        from translog_quote.interface.web.onboarding import build_reconnection_service

        try:
            onboarding = build_reconnection_service(live_settings, history)
        except (TranslogError, ValueError, OSError):
            print("Cannot start disconnected onboarding: check identity, client and storage.")
            return 2
    elif live_session is not None:
        from translog_quote.interface.web.onboarding import build_onboarding_service

        try:
            onboarding = build_onboarding_service(live_settings, live_session)
        except Exception as exc:  # noqa: BLE001 - a bad key must be read at start-up, not as a 500
            print(f"Cannot start hosted Gmail onboarding: {exc}")
            return 2

    with DemoServer(
        (host, port),
        server_settings,
        live_session=live_session,
        poll_interval_seconds=interval,
        onboarding=onboarding,
        history=history,
    ) as server:
        if history is not None and live_session is None:
            print(f"Translog HISTORICAL — http://{host}:{port}/")
            print("  Stored records only; no Gmail, extraction, pricing or outbound components.")
        elif live_session is None or interval is None:
            # The scripted POC. Both are set together or not at all, so this
            # reads as one condition rather than two: there is no live session
            # without the poll that drives it.
            print(f"Translog POC — http://{host}:{port}/")
            print("  Rates: demo data (no WebCargo request is made)")
            print("  Email: not connected (drafts only; nothing can send)")
        else:
            print(f"Translog LIVE — http://{host}:{port}/")
            print("  Inbound:  real Gmail (read-only credential)")
            print("  Outbound: real Gmail (separate send-only credential)")
            if live_settings.webcargo.mode is WebCargoMode.BROWSER:
                print("  Rates:    real WebCargo (browser worker via the Redis queue)")
            else:
                print("  Rates:    SIMULATED WEBCARGO DATA — DEMO ONLY")
            print(f"  Approver: {live_session.approver_address}")
            print(
                "  Access:   sign-in required (session cookie)"
                if _dashboard_token() is not None
                else "  Access:   no password set — loopback only"
            )
            print("  Approval: human — nothing sends without an explicit click")
            print(f"  Mailbox:  read automatically every {interval:g}s — no button to press")
            print("  Scope:    mail that arrives from now on; the inbox's history is ignored")
        print("  Ctrl+C stops the server.")
        previous_sigterm = None
        if threading.current_thread() is threading.main_thread():

            def stop_on_sigterm(_signum: int, _frame: object) -> None:
                raise KeyboardInterrupt

            previous_sigterm = signal.signal(signal.SIGTERM, stop_on_sigterm)
        try:
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                print("\nStopped.")
        finally:
            if previous_sigterm is not None:
                signal.signal(signal.SIGTERM, previous_sigterm)
    return 0

"""MultiAccountSession — many LiveSessions presented as one (Phase 3c).

Covers: namespaced request ids; one session per enabled account; merged
requests; per-owner routing of decide/approve/goods-type; poll isolation;
unified snapshot tagged by account; and build_live_session's single- vs
multi-account branch. Builders are monkeypatched so no token/network is used.
"""

from __future__ import annotations

import datetime
import json
import threading
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from translog_quote import bootstrap
from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.config import Settings
from translog_quote.config.settings import DemoSettings, GmailSettings, OpenRouterSettings
from translog_quote.domain.email import RawEmail
from translog_quote.domain.quotation import ReviewPacket
from translog_quote.domain.rates import FilterOutcome, Rate, Selection, TransitTime, TransitUnit
from translog_quote.domain.shipment import (
    CargoDimensions,
    RequestSource,
    ShipmentRecord,
)
from translog_quote.domain.validation import ValidationResult
from translog_quote.domain.workflow import RequestState
from translog_quote.interface.demo.gmail_thread import _request_id_for
from translog_quote.interface.web import live_serialize
from translog_quote.interface.web.live_session import (
    LiveRequest,
    LiveSession,
    _namespaced_request_id_for,
    build_live_session,
)
from translog_quote.interface.web.multi_account_session import MultiAccountSession


class _FakeSource:
    def fetch_new(self, *, since: Any = None) -> tuple[Any, ...]:
        return ()


@pytest.fixture(autouse=True)
def offline_builders(monkeypatch: pytest.MonkeyPatch) -> None:
    """No OAuth token, no network, no live model in any session built here."""
    monkeypatch.setattr(bootstrap, "build_extractor", lambda settings: object())
    monkeypatch.setattr(
        bootstrap, "build_gmail_email_sink", lambda settings, *, account=None: object()
    )
    monkeypatch.setattr(
        bootstrap,
        "build_gmail_email_source",
        lambda settings, *, account=None, **_: _FakeSource(),
    )


def _write_accounts(accounts_dir: Path, *specs: tuple[str, bool]) -> None:
    accounts_dir.mkdir(parents=True, exist_ok=True)
    for account_id, enabled in specs:
        (accounts_dir / f"{account_id}.json").write_text(
            json.dumps(
                {
                    "address": f"{account_id}@example.com",
                    "read_token_path": f".secrets/{account_id}_r.json",
                    "send_token_path": f".secrets/{account_id}_s.json",
                    "approver_address": "ops@example.com",
                    "enabled": enabled,
                }
            ),
            encoding="utf-8",
        )


def _multi_settings(tmp_path: Path, *specs: tuple[str, bool]) -> Settings:
    accounts_dir = tmp_path / "config"
    _write_accounts(accounts_dir, *specs)
    return Settings(
        openrouter=OpenRouterSettings(api_key="k"),  # type: ignore[arg-type]
        gmail=GmailSettings(
            accounts_dir=accounts_dir,
            test_address="solo@example.com",
            approver_address="ops@example.com",
            send_enabled=True,
        ),
        demo=DemoSettings(state_dir=tmp_path / "state"),
    )


def _single_settings(tmp_path: Path) -> Settings:
    return Settings(
        openrouter=OpenRouterSettings(api_key="k"),  # type: ignore[arg-type]
        gmail=GmailSettings(
            test_address="solo@example.com", approver_address="ops@example.com", send_enabled=True
        ),
        demo=DemoSettings(state_dir=tmp_path / "state"),
    )


def _live_request(request_id: str) -> LiveRequest:
    return LiveRequest(
        request_id=request_id,
        client_address="client@example.com",
        state=RequestState.EXTRACTED,
        record=ShipmentRecord(request_id=request_id, source=RequestSource.EMAIL),
        validation=ValidationResult(),
    )


# --- namespaced request ids -----------------------------------------------------


def test_namespaced_request_id_prefixes_the_account() -> None:
    email = RawEmail(
        message_id="<m1@x>",
        from_address="c@example.com",
        subject="s",
        body_text="b",
        received_at=datetime.datetime(2026, 9, 20, tzinfo=datetime.UTC),
    )
    factory = _namespaced_request_id_for("sales-in")
    assert factory(email) == "sales-in:" + _request_id_for(email)
    # single-account keeps the unprefixed id (no ':')
    assert ":" not in _request_id_for(email)


# --- build / composition --------------------------------------------------------


def test_build_creates_one_session_per_enabled_account(tmp_path: Path) -> None:
    settings = _multi_settings(tmp_path, ("alpha", True), ("beta", True), ("paused", False))
    ms = MultiAccountSession.build(settings)
    assert set(ms.sessions) == {"alpha", "beta"}  # disabled account excluded
    assert all(isinstance(s, LiveSession) for s in ms.sessions.values())
    assert ms.sessions["alpha"].account is not None
    assert ms.sessions["alpha"].account.account_id == "alpha"


def test_requests_merge_with_namespaced_keys(tmp_path: Path) -> None:
    settings = _multi_settings(tmp_path, ("alpha", True), ("beta", True))
    ms = MultiAccountSession.build(settings)
    ms.sessions["alpha"].requests["alpha:R-1"] = _live_request("alpha:R-1")
    ms.sessions["beta"].requests["beta:R-1"] = _live_request("beta:R-1")
    assert set(ms.requests) == {"alpha:R-1", "beta:R-1"}


def _enquiry_request(request_id: str) -> LiveRequest:
    """A request that looks like an enquiry (has shipment fields), so the desk
    totals count it — unlike the bare ``_live_request``."""
    return LiveRequest(
        request_id=request_id,
        client_address="client@example.com",
        state=RequestState.EXTRACTED,
        record=ShipmentRecord(
            request_id=request_id, source=RequestSource.EMAIL, origin="BLR", destination="DXB"
        ),
        validation=ValidationResult(),
    )


def test_same_email_to_two_mailboxes_counts_once_but_shows_both(tmp_path: Path) -> None:
    # One client email delivered to two mailboxes: each slot gets its own
    # namespaced request sharing the SAME base id (the Message-ID derived
    # R-GMAIL part). The all-accounts totals count the enquiry once; both slots
    # still render their own card.
    settings = _multi_settings(tmp_path, ("alpha", True), ("beta", True))
    ms = MultiAccountSession.build(settings)
    ms.sessions["alpha"].requests["alpha:R-GMAIL-abc"] = _enquiry_request("alpha:R-GMAIL-abc")
    ms.sessions["beta"].requests["beta:R-GMAIL-abc"] = _enquiry_request("beta:R-GMAIL-abc")

    snap = live_serialize.snapshot(ms, account_filter=None)
    assert snap["counts"]["received"] == 1  # the enquiry is counted once
    assert snap["counts"]["pending"] == 1  # and in exactly one bucket
    # Both slots keep their own card, so no operator loses the request.
    shown = {row["request_id"] for row in snap["requests"]}
    assert shown == {"alpha:R-GMAIL-abc", "beta:R-GMAIL-abc"}

    # A single-account (slot-filtered) operator view is unchanged: one copy,
    # counted once.
    scoped = live_serialize.snapshot(ms, account_filter="alpha")
    assert scoped["counts"]["received"] == 1
    assert {row["request_id"] for row in scoped["requests"]} == {"alpha:R-GMAIL-abc"}


# --- routing --------------------------------------------------------------------


def test_decide_routes_to_the_owning_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _multi_settings(tmp_path, ("alpha", True), ("beta", True))
    ms = MultiAccountSession.build(settings)
    calls: dict[str, tuple[str, str, str | None, str | None]] = {}
    for account_id, sess in ms.sessions.items():

        def record(
            request_id: str,
            *,
            choice: str,
            by: str,
            reason: str = "",
            option: str | None = None,
            rate_ref: str | None = None,
            client_note: str | None = None,
            internal_note: str | None = None,
            body_text: str | None = None,
            _a: str = account_id,
        ) -> object:
            calls["decide"] = (_a, request_id, option, rate_ref)
            return object()

        monkeypatch.setattr(sess, "decide", record)

    ms.decide("beta:R-9", choice="approve", by="op", option="cheapest")
    assert calls["decide"] == ("beta", "beta:R-9", "cheapest", None)
    ms.decide("beta:R-9", choice="approve", by="op", rate_ref="webcargo:ref#4")
    assert calls["decide"] == ("beta", "beta:R-9", None, "webcargo:ref#4")


def test_approve_and_goods_type_route_to_the_owning_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _multi_settings(tmp_path, ("alpha", True), ("beta", True))
    ms = MultiAccountSession.build(settings)
    seen: dict[str, str] = {}
    for account_id, sess in ms.sessions.items():
        monkeypatch.setattr(
            sess,
            "approve_clarification",
            lambda *, by, request_id, body_text=None, _a=account_id: seen.__setitem__(
                "approve", _a
            ),
        )
        monkeypatch.setattr(
            sess,
            "decide_goods_type",
            lambda request_id, *, goods_type, by, confirm_general_cargo=False, _a=account_id: (
                seen.__setitem__("goods", _a)
            ),
        )
        monkeypatch.setattr(
            sess,
            "send_manual_email",
            lambda request_id, *, by, subject, body, _a=account_id: seen.__setitem__(
                "manual_email", _a
            ),
        )

    ms.approve_clarification(by="op", request_id="alpha:R-2")
    ms.decide_goods_type("beta:R-3", goods_type="0000 - General Cargo", by="op")
    ms.send_manual_email("alpha:R-9", by="op", subject="Re: x", body="hello")
    assert seen == {"approve": "alpha", "goods": "beta", "manual_email": "alpha"}


def test_approve_without_request_id_is_refused(tmp_path: Path) -> None:
    from translog_quote.interface.web.live_session import LiveSequenceError

    settings = _multi_settings(tmp_path, ("alpha", True), ("beta", True))
    ms = MultiAccountSession.build(settings)
    with pytest.raises(LiveSequenceError):
        ms.approve_clarification(by="op")


# --- poll isolation -------------------------------------------------------------


@pytest.mark.parametrize("fail_first", [False, True])
def test_simultaneous_duplicate_is_routed_once_and_failed_claim_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_first: bool
) -> None:
    ms = MultiAccountSession.build(_multi_settings(tmp_path, ("alpha", True), ("beta", True)))
    email = RawEmail(
        message_id="<duplicate@example.com>",
        from_address="client@example.com",
        subject="Quote",
        body_text="Cargo",
        received_at=datetime.datetime.now(datetime.UTC),
    )
    both_fetching = threading.Barrier(2, timeout=5)
    both_checked = threading.Barrier(2, timeout=5)
    attempts: list[str] = []
    routed: list[str] = []

    for account_id, session in ms.sessions.items():
        def fetch(*, since: object) -> list[RawEmail]:
            both_fetching.wait()
            return [email]

        def make_seen(original: Any) -> Any:
            checked = False

            def seen(message_id: str) -> bool:
                nonlocal checked
                result = original(message_id)
                if not checked:
                    checked = True
                    both_checked.wait()
                return result

            return seen

        def route(message: RawEmail, owner=account_id) -> None:
            attempts.append(owner)
            if fail_first and len(attempts) == 1:
                raise RuntimeError("temporary failure")
            routed.append(owner)

        monkeypatch.setattr(session, "_fetch", fetch)
        monkeypatch.setattr(session, "_covers", lambda at: True)
        monkeypatch.setattr(session, "_extra_seen", make_seen(session._extra_seen))
        monkeypatch.setattr(session, "_route", route)

    ms.poll()

    assert len(routed) == 1
    assert len(attempts) == (2 if fail_first else 1)
    assert sum(email.message_id in session._routed for session in ms.sessions.values()) == 1


def test_one_accounts_failed_poll_does_not_stop_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _multi_settings(tmp_path, ("alpha", True), ("beta", True))
    ms = MultiAccountSession.build(settings)
    polled: list[str] = []

    def boom() -> None:
        raise RuntimeError("token expired")

    monkeypatch.setattr(ms.sessions["alpha"], "poll", boom)
    monkeypatch.setattr(ms.sessions["beta"], "poll", lambda: polled.append("beta"))

    ms.poll()

    assert polled == ["beta"]  # beta still polled
    assert ms.sessions["alpha"].last_poll_error == "RuntimeError"
    assert ms.last_poll_error == "RuntimeError"  # aggregated


def test_a_revoked_mailbox_is_named_and_flagged_for_re_authorising(tmp_path: Path) -> None:
    """Live 2026-10-20: account-a's grant was revoked and the desk only showed
    an amber "Reconnecting" with "Retrying automatically" — which mailbox, and
    that it would never retry its way back, were nowhere on screen."""
    from translog_quote.errors import GmailAuthorizationRevoked

    settings = _multi_settings(tmp_path, ("alpha", True), ("beta", True))
    ms = MultiAccountSession.build(settings)

    def revoked() -> None:
        raise GmailAuthorizationRevoked("Gmail token refresh was rejected (400: invalid_grant).")

    ms.sessions["alpha"].poll = revoked  # type: ignore[method-assign]
    ms.sessions["beta"].poll = lambda: None  # type: ignore[method-assign]
    ms.poll()

    problems = live_serialize.snapshot(ms)["poll"]["mailbox_problems"]  # type: ignore[index]
    assert problems == [
        {
            "account": "alpha",
            "address": "alpha@example.com",
            "needs_reauth": True,
            "health": "auth_required",
        }
    ]


def test_a_transient_poll_failure_is_named_but_not_flagged_for_re_authorising(
    tmp_path: Path,
) -> None:
    settings = _multi_settings(tmp_path, ("alpha", True), ("beta", True))
    ms = MultiAccountSession.build(settings)

    def flaky() -> None:
        raise RuntimeError("timed out")

    ms.sessions["alpha"].poll = lambda: None  # type: ignore[method-assign]
    ms.sessions["beta"].poll = flaky  # type: ignore[method-assign]
    ms.poll()

    problems = live_serialize.snapshot(ms)["poll"]["mailbox_problems"]  # type: ignore[index]
    assert problems == [
        {
            "account": "beta",
            "address": "beta@example.com",
            "needs_reauth": False,
            "health": "polling_failed",
        }
    ]


def test_a_revoked_send_grant_is_flagged_while_the_read_side_polls_fine(tmp_path: Path) -> None:
    """The send token is revoked on its own (live, 2026-11-05): polling is
    healthy, yet replies cannot leave, so the desk must still name the mailbox
    and say it needs reconnecting."""
    settings = _multi_settings(tmp_path, ("alpha", True), ("beta", True))
    ms = MultiAccountSession.build(settings)
    ms.sessions["alpha"].poll = lambda: None  # type: ignore[method-assign]
    ms.sessions["beta"].poll = lambda: None  # type: ignore[method-assign]
    ms.poll()
    ms.sessions["alpha"]._sink = SimpleNamespace(authorization_revoked=True)  # type: ignore[assignment]

    problems = live_serialize.snapshot(ms)["poll"]["mailbox_problems"]  # type: ignore[index]

    assert problems == [
        {
            "account": "alpha",
            "address": "alpha@example.com",
            "needs_reauth": True,
            "health": "auth_required",
        }
    ]
    assert ms.sessions["alpha"].last_poll_error is None


def test_a_sink_that_does_not_track_revocation_reports_no_problem(tmp_path: Path) -> None:
    settings = _multi_settings(tmp_path, ("alpha", True), ("beta", True))
    ms = MultiAccountSession.build(settings)

    assert live_serialize.snapshot(ms)["poll"]["mailbox_problems"] == []  # type: ignore[index]


# --- unified snapshot -----------------------------------------------------------


def test_unified_snapshot_renders_both_accounts_tagged(tmp_path: Path) -> None:
    settings = _multi_settings(tmp_path, ("alpha", True), ("beta", True))
    ms = MultiAccountSession.build(settings)
    ms.sessions["alpha"].requests["alpha:R-1"] = _live_request("alpha:R-1")
    ms.sessions["beta"].requests["beta:R-1"] = _live_request("beta:R-1")

    snap = live_serialize.snapshot(ms)

    rows = list(snap["requests"]) + list(snap["history"])  # type: ignore[operator]
    accounts = {row["account"] for row in rows}  # type: ignore[index]
    ids = {row["request_id"] for row in rows}  # type: ignore[index]
    assert {"alpha", "beta"} <= accounts
    assert {"alpha:R-1", "beta:R-1"} <= ids
    assert snap["mode"]["approver_address"] == "ops@example.com"  # type: ignore[index]


def _snapshot_accounts(ms: MultiAccountSession, account_filter: str | None) -> set[str]:
    """The set of account tags on every row the snapshot renders for a filter."""
    snap = live_serialize.snapshot(ms, account_filter=account_filter)
    rows = list(snap["requests"]) + list(snap["history"])  # type: ignore[operator]
    return {row["account"] for row in rows}  # type: ignore[index]


def test_the_account_filter_scopes_a_session_to_its_own_mailbox(tmp_path: Path) -> None:
    """A per-operator session sees only its own mailbox, never a sibling's — the
    isolation the per-operator login promises (``account_filter`` is the session's
    slot). The server resolves the slot; this proves the slot actually filters.

    The ``None`` case (the all-accounts operator) is asserted too, so the
    scoped cases are a genuine contrast and not green because the data is absent.
    """
    settings = _multi_settings(tmp_path, ("account-a", True), ("account-b", True))
    ms = MultiAccountSession.build(settings)
    ms.sessions["account-a"].requests["account-a:R-1"] = _live_request("account-a:R-1")
    ms.sessions["account-b"].requests["account-b:R-1"] = _live_request("account-b:R-1")

    # Unfiltered: both mailboxes are present, so the data really is there.
    assert _snapshot_accounts(ms, None) == {"account-a", "account-b"}
    # Scoped: each operator sees only their own.
    assert _snapshot_accounts(ms, "account-a") == {"account-a"}
    assert _snapshot_accounts(ms, "account-b") == {"account-b"}


def test_an_unresolved_slot_sees_nothing_rather_than_every_mailbox(tmp_path: Path) -> None:
    """Fail-closed: a session whose slot could not be resolved (a roster typo, or
    an operator dropped from the roster mid-session) must match no account and so
    render an empty desk — never widen to the all-accounts view. The server maps
    that case to ``_UNRESOLVED_SLOT``; here it filters down to nothing."""
    from translog_quote.interface.web.server import _UNRESOLVED_SLOT

    settings = _multi_settings(tmp_path, ("account-a", True), ("account-b", True))
    ms = MultiAccountSession.build(settings)
    ms.sessions["account-a"].requests["account-a:R-1"] = _live_request("account-a:R-1")
    ms.sessions["account-b"].requests["account-b:R-1"] = _live_request("account-b:R-1")

    assert _snapshot_accounts(ms, _UNRESOLVED_SLOT) == set()


def test_unified_snapshot_totals_sum_across_accounts_and_rows_carry_a_profile(
    tmp_path: Path,
) -> None:
    settings = _multi_settings(tmp_path, ("alpha", True), ("beta", True))
    ms = MultiAccountSession.build(settings)
    # Two DISTINCT client enquiries (distinct base ids), one per account, so the
    # totals sum across accounts. A shared base id would be the same email to
    # two mailboxes and count once — covered separately.
    for account, base in (("alpha", "R-1"), ("beta", "R-2")):
        request = _live_request(f"{account}:{base}")
        request.record = request.record.model_copy(
            update={"origin": "Delhi", "destination": "London"}
        )
        ms.sessions[account].requests[request.request_id] = request

    snap = live_serialize.snapshot(ms)

    counts = snap["counts"]  # type: ignore[index]
    assert counts["received"] == 2  # type: ignore[index]
    assert counts["received"] == counts["pending"] + counts["quoted"] + counts["closed"]  # type: ignore[index]
    rows = list(snap["requests"]) + list(snap["history"])  # type: ignore[operator]
    assert all(set(row["profile"]) == {"direction", "mode", "load"} for row in rows)  # type: ignore[index]


# --- build_live_session branch --------------------------------------------------


def test_build_live_session_single_mode_returns_a_live_session(tmp_path: Path) -> None:
    session = build_live_session(_single_settings(tmp_path))
    assert isinstance(session, LiveSession)


def test_build_live_session_multi_mode_returns_a_multi_account_session(tmp_path: Path) -> None:
    settings = _multi_settings(tmp_path, ("alpha", True), ("beta", True))
    session = build_live_session(settings)
    assert isinstance(session, MultiAccountSession)
    assert set(session.sessions) == {"alpha", "beta"}


# --- outbound routing: replying to A uses A's sink, B uses B's (C / D) ----------


def _quotation_ready_request(request_id: str) -> LiveRequest:
    """A request sitting at the quotation gate, with a packet ready to decide."""
    record = ShipmentRecord(
        request_id=request_id,
        source=RequestSource.EMAIL,
        origin="BLR",
        destination="DXB",
        weight_kg=100.0,
        pcs=1,
        commodity="General Cargo",
        dimensions_in=CargoDimensions(length=10, width=10, height=10),
        ship_date=datetime.date(2026, 9, 26),
    )
    rate = Rate(
        carrier_code="QR",
        carrier_name="Qatar Airways",
        product="GEN",
        total_amount=Decimal("100.00"),
        currency="Rs",
        transit=TransitTime(value=10, unit=TransitUnit.HOURS),
        source_ref="ref-1",
    )
    packet = ReviewPacket(
        request_id=request_id,
        record=record,
        validation=ValidationResult(),
        clarification_sent=False,
        rates=FilterOutcome(eligible=(rate,), excluded=()),
        selection=Selection(rate=rate, reason="fastest eligible", runners_up=()),
    )
    request = _live_request(request_id)
    request.state = RequestState.PENDING_APPROVAL
    request.packet = packet
    request.last_message_id = "<enquiry@client>"
    return request


def _per_account_sinks(monkeypatch: pytest.MonkeyPatch) -> dict[str, CollectingEmailSink]:
    """Give every account its own delivering (collecting) sink, keyed by account."""
    sinks: dict[str, CollectingEmailSink] = {}

    def build(settings: Settings, *, account: object = None) -> CollectingEmailSink:
        key = account.account_id if account is not None else "default"  # type: ignore[attr-defined]
        sink = CollectingEmailSink()
        sinks[key] = sink
        return sink

    monkeypatch.setattr(bootstrap, "build_gmail_email_sink", build)
    return sinks


def test_replying_to_an_alpha_request_sends_only_through_alphas_sink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sinks = _per_account_sinks(monkeypatch)
    ms = MultiAccountSession.build(_multi_settings(tmp_path, ("alpha", True), ("beta", True)))
    ms.sessions["alpha"].requests["alpha:R-1"] = _quotation_ready_request("alpha:R-1")

    ms.decide("alpha:R-1", choice="approve", by="Operator")

    # the client quotation left through ALPHA's sink, and nothing left through beta's
    assert any(m.to_address == "client@example.com" for m in sinks["alpha"].sent)
    assert sinks["beta"].sent == []


def test_replying_to_a_beta_request_sends_only_through_betas_sink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sinks = _per_account_sinks(monkeypatch)
    ms = MultiAccountSession.build(_multi_settings(tmp_path, ("alpha", True), ("beta", True)))
    ms.sessions["beta"].requests["beta:R-1"] = _quotation_ready_request("beta:R-1")

    ms.decide("beta:R-1", choice="approve", by="Operator")

    assert any(m.to_address == "client@example.com" for m in sinks["beta"].sent)
    assert sinks["alpha"].sent == []


# --- per-account state and watermark isolation (F) ------------------------------


def test_per_account_state_directories_are_isolated(tmp_path: Path) -> None:
    ms = MultiAccountSession.build(_multi_settings(tmp_path, ("alpha", True), ("beta", True)))
    a, b = ms.sessions["alpha"], ms.sessions["beta"]
    accounts = tmp_path / "state" / "accounts"

    # request/thread store, audit, and demonstration/watermark all in the account's own dir
    assert a._durable.directory == accounts / "alpha"  # type: ignore[attr-defined]
    assert b._durable.directory == accounts / "beta"  # type: ignore[attr-defined]
    assert a.audit.path == accounts / "alpha" / "audit.jsonl"  # type: ignore[union-attr]
    assert b.audit.path == accounts / "beta" / "audit.jsonl"  # type: ignore[union-attr]
    assert a._demonstration.path == accounts / "alpha" / "demonstration.json"
    assert b._demonstration.path == accounts / "beta" / "demonstration.json"
    # and they are genuinely different locations (the watermark lives in demonstration.json)
    assert a._demonstration.path != b._demonstration.path


# --- arbitrary N accounts, including the intended production count of 16 (K) ----


def _ops_multi_settings(tmp_path: Path, *specs: tuple[str, bool]) -> Settings:
    """Multi-account settings in OPERATIONS mode with a seed cutoff, so a restart
    resumes from each account's own watermark rather than starting fresh."""
    base = _multi_settings(tmp_path, *specs)
    return base.model_copy(
        update={
            "demo": DemoSettings(
                state_dir=base.demo.state_dir,
                startup_mode="operations",
                operations_since=datetime.datetime(2026, 9, 20, tzinfo=datetime.UTC),
            )
        }
    )


def test_sixteen_accounts_all_appear_in_one_unified_dashboard(tmp_path: Path) -> None:
    """The production target: 16 mailboxes, one dashboard, every request tagged
    with the account it arrived on. Nothing about the count is special-cased, so
    this is really the arbitrary-N test with N pinned at 16."""
    specs = tuple((f"mbx-{n:02d}", True) for n in range(16))
    ms = MultiAccountSession.build(_multi_settings(tmp_path, *specs))
    assert len(ms.sessions) == 16

    for account_id, sess in ms.sessions.items():
        rid = f"{account_id}:R-1"
        sess.requests[rid] = _live_request(rid)

    snap = live_serialize.snapshot(ms)
    rows = list(snap["requests"]) + list(snap["history"])  # type: ignore[operator]
    assert len(rows) == 16
    # every account is represented exactly once, each row tagged with its owner
    assert {row["account"] for row in rows} == set(ms.sessions)  # type: ignore[index]
    for row in rows:
        assert row["request_id"].startswith(row["account"] + ":")  # type: ignore[index]


def test_a_disabled_account_among_sixteen_is_not_polled_or_shown(tmp_path: Path) -> None:
    specs = [(f"mbx-{n:02d}", True) for n in range(16)]
    specs[7] = ("mbx-07", False)  # one paused mailbox
    ms = MultiAccountSession.build(_multi_settings(tmp_path, *specs))
    assert "mbx-07" not in ms.sessions
    assert len(ms.sessions) == 15


# --- restart / recovery: per-account watermark isolation (H) --------------------


def test_restart_resumes_each_account_from_its_own_persisted_watermark(
    tmp_path: Path,
) -> None:
    """Operations mode: a restart resumes from the watermark each account itself
    persisted, never a shared or default one. Advancing one account's watermark
    and rebuilding must leave the other account exactly where it was."""
    settings = _ops_multi_settings(tmp_path, ("alpha", True), ("beta", True))

    first = build_live_session(settings)
    assert isinstance(first, MultiAccountSession)
    seed = settings.demo.operations_since
    # Both accounts seeded from the same cutoff on the very first boot...
    assert first.sessions["alpha"].demonstration.last_poll_watermark == seed
    assert first.sessions["beta"].demonstration.last_poll_watermark == seed
    # ...then alpha polls forward while beta stays put.
    advanced = datetime.datetime(2026, 9, 21, 12, 0, tzinfo=datetime.UTC)
    first.sessions["alpha"]._demonstration.record_watermark(advanced)
    first.close()

    # Restart: brand-new session objects over the same on-disk state.
    second = build_live_session(settings)
    assert isinstance(second, MultiAccountSession)
    assert second.sessions["alpha"].demonstration.last_poll_watermark == advanced
    assert second.sessions["beta"].demonstration.last_poll_watermark == seed
    second.close()


def test_a_committed_request_is_restored_once_to_its_owning_account(
    tmp_path: Path,
) -> None:
    """Restart/recovery + no duplication: a request committed to one account's
    durable store comes back under that account only, exactly once, and tagged
    to it in the unified snapshot — never resurrected under a sibling mailbox."""
    from translog_quote.adapters.store import JsonFileStore
    from translog_quote.domain.conversation import Thread
    from translog_quote.domain.workflow import QuotationRequest

    settings = _ops_multi_settings(tmp_path, ("alpha", True), ("beta", True))
    # Seed a committed request+thread into ALPHA's own state directory.
    alpha_dir = bootstrap.account_state_dir(settings, "alpha")
    store = JsonFileStore(alpha_dir)
    store.save_request(
        QuotationRequest(
            request_id="alpha:R-7",
            state=RequestState.VALIDATED,
            record=ShipmentRecord(request_id="alpha:R-7", source=RequestSource.EMAIL),
            client_address="client@example.com",
        )
    )
    store.save_thread(Thread(request_id="alpha:R-7", message_ids=("m7@x",)))

    ms = build_live_session(settings)
    assert isinstance(ms, MultiAccountSession)
    # restored under alpha, absent from beta
    assert "alpha:R-7" in ms.sessions["alpha"].requests
    assert "alpha:R-7" not in ms.sessions["beta"].requests
    assert ms.sessions["beta"]._extra_seen("m7@x")

    snap = live_serialize.snapshot(ms)
    rows = list(snap["requests"]) + list(snap["history"])  # type: ignore[operator]
    matches = [row for row in rows if row["request_id"] == "alpha:R-7"]  # type: ignore[index]
    assert len(matches) == 1  # exactly once — not duplicated across accounts
    assert matches[0]["account"] == "alpha"
    ms.close()


# --- detail view carries the source account (B) ---------------------------------


def test_unified_detail_view_is_tagged_with_its_source_account(tmp_path: Path) -> None:
    ms = MultiAccountSession.build(_multi_settings(tmp_path, ("alpha", True), ("beta", True)))
    ms.sessions["alpha"].requests["alpha:R-1"] = _live_request("alpha:R-1")

    snap = live_serialize.snapshot(ms, selected="alpha:R-1")
    assert snap["selected"] is not None
    assert snap["selected"]["account"] == "alpha"  # type: ignore[index]


def test_the_archive_spans_every_account_and_tags_each_row(tmp_path: Path) -> None:
    from translog_quote.interface.web.live_serialize import ArchiveQuery

    settings = _multi_settings(tmp_path, ("alpha", True), ("beta", True))
    ms = MultiAccountSession.build(settings)
    for account in ("alpha", "beta"):
        request = _live_request(f"{account}:R-1")
        request.record = request.record.model_copy(
            update={"origin": "Delhi", "destination": "London"}
        )
        ms.sessions[account].requests[request.request_id] = request

    found = live_serialize.archive(ms, ArchiveQuery())
    assert found["total"] == 2
    assert {row["account"] for row in found["items"]} == {"alpha", "beta"}  # type: ignore[index, union-attr]

    only_beta = live_serialize.archive(ms, ArchiveQuery(text="BETA"))
    assert [row["request_id"] for row in only_beta["items"]] == ["beta:R-1"]  # type: ignore[index, union-attr]

"""M3 engine end to end: reconstruction, analysis, commit, human actions.

The mailbox is a synthetic ``ConversationSource``; identities come from a
configured registry, never from the text. Covers cross-thread association,
forged and foreign messages, the mode-off guarantee (no store, mailbox or model
access at all), restart without re-analysis, and confirm / override / reverse.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from translog_quote import bootstrap
from translog_quote.adapters.store import InMemoryStore
from translog_quote.domain.conversation import Thread
from translog_quote.domain.conversation.observation import (
    Observation,
    ObservationKind,
    ObservationSet,
    normalise_message_id,
)
from translog_quote.domain.conversation.reconstruction import (
    ConversationProbe,
    MailboxConversation,
    MailboxMessage,
)
from translog_quote.domain.conversation.status import BusinessStatus as B
from translog_quote.domain.shipment import RequestSource, ShipmentRecord
from translog_quote.domain.workflow import QuotationRequest, RequestState
from translog_quote.errors import IllegalTransition
from translog_quote.pipeline.conversation.actions import ConversationActions

CLIENT = "buyer@client.example"
DESK = "desk@forwarder.example"
AGENT = "agent@forwarder.example"
T0 = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
AUTH_PASS = (
    "mx.google.com; dkim=pass header.i=@forwarder.example; spf=pass; "
    "dmarc=pass header.from=forwarder.example"
)


def mail(
    key: str,
    sender: str,
    text: str,
    *,
    minutes: int,
    reply_to: str | None = None,
    refs: tuple[str, ...] = (),
    thread: str = "t1",
    sent: bool = False,
    to: tuple[str, ...] = (),
    auth: str = "",
) -> MailboxMessage:
    parent = f"<{reply_to}@mail.example>" if reply_to else None
    return MailboxMessage(
        message_id=f"<{key}@mail.example>",
        gmail_id=key,
        provider_thread=thread,
        labels=("SENT",) if sent else ("INBOX",),
        sender=sender,
        to=to or ((CLIENT,) if sent else (DESK,)),
        sent_at=T0 + timedelta(minutes=minutes),
        in_reply_to=parent,
        references=tuple(f"<{r}@mail.example>" for r in refs) or ((parent,) if parent else ()),
        authentication_results=auth,
        body_text=text,
    )


RFQ = mail("rfq", CLIENT, "Please quote 2 pallets FRA to JFK, 400 kg.", minutes=0)
QUOTE_T2 = mail(
    "quote",
    AGENT,
    "Our rate for FRA-JFK is USD 1,250 all in, valid 7 days.",
    minutes=30,
    reply_to="rfq",
    thread="t2",
    sent=True,
)
ACCEPT = mail(
    "acc",
    CLIENT,
    "We accept your offer, please proceed.",
    minutes=90,
    reply_to="quote",
    thread="t2",
)


class Source:
    def __init__(self, *messages: MailboxMessage, truncated: bool = False) -> None:
        self.messages = messages
        self.truncated = truncated
        self.calls = 0

    def conversation_messages(
        self, thread_id: str, *, anchor: str, client: str, budget: int
    ) -> MailboxConversation:
        self.calls += 1
        return MailboxConversation(
            messages=self.messages, anchor_thread=thread_id, truncated=self.truncated
        )


class Observer:
    def __init__(self, *observations: Observation) -> None:
        self.observations = observations
        self.calls = 0

    def observe_conversation(self, view: Any) -> ObservationSet:
        self.calls += 1
        return ObservationSet(
            observations=self.observations, prompt_version="test-1", model_id="synthetic"
        )


def _store(state: RequestState = RequestState.VALIDATED) -> InMemoryStore:
    store = InMemoryStore()
    store.save_request(
        QuotationRequest(
            request_id="r1",
            state=state,
            record=ShipmentRecord(
                request_id="r1", source=RequestSource.EMAIL, origin="FRA", destination="JFK"
            ),
            client_address=CLIENT,
        )
    )
    store.save_thread(Thread(request_id="r1", message_ids=(RFQ.message_id,)))
    return store


def _analyzer(store: Any, source: Source, mode: str = "shadow", **kw: Any) -> Any:
    return bootstrap.build_conversation_analyzer(
        store=store,
        source=source,
        clock=bootstrap.build_fixed_clock(T0 + timedelta(days=1)),
        mode=mode,
        account_id="acct",
        employees={AGENT: "forwarder.example"},
        company_domains=("forwarder.example",),
        **kw,
    )


# --- reconstruction ----------------------------------------------------------


def test_a_quote_sent_in_another_thread_joins_the_conversation() -> None:
    analysis = _analyzer(_store(), Source(RFQ, QUOTE_T2)).analyse("r1", thread_id="t1")
    quote = analysis.conversation.message(QUOTE_T2.message_id)
    assert quote is not None and quote.cross_thread
    assert quote.role.value == "verified_employee"
    assert analysis.proposal.to_status is B.QUOTED
    assert analysis.proposal.current_quote_message_id == QUOTE_T2.message_id


def test_an_unauthenticated_company_address_is_not_an_employee() -> None:
    forged = mail(
        "forged",
        "boss@forwarder.example",
        "Our rate for FRA-JFK is USD 10 all in.",
        minutes=30,
        reply_to="rfq",
    )
    analysis = _analyzer(_store(), Source(RFQ, forged)).analyse("r1", thread_id="t1")
    assert analysis.conversation.message(forged.message_id).role.value == "unverified_internal"
    assert analysis.proposal.to_status is not B.QUOTED


def test_an_authenticated_inbound_employee_is_verified() -> None:
    inbound = mail(
        "inq",
        AGENT,
        "Our rate for FRA-JFK is USD 1,250 all in.",
        minutes=30,
        reply_to="rfq",
        to=(CLIENT, DESK),
        auth=AUTH_PASS,
    )
    analysis = _analyzer(_store(), Source(RFQ, inbound)).analyse("r1", thread_id="t1")
    assert analysis.conversation.message(inbound.message_id).role.value == "verified_employee"


def test_an_authentication_header_not_from_gmail_is_not_trusted() -> None:
    spoofed = mail(
        "spoof",
        AGENT,
        "Our rate for FRA-JFK is USD 10 all in.",
        minutes=30,
        reply_to="rfq",
        to=(CLIENT, DESK),
        auth=AUTH_PASS.replace("mx.google.com", "mx.attacker.example"),
    )
    analysis = _analyzer(_store(), Source(RFQ, spoofed)).analyse("r1", thread_id="t1")
    assert analysis.conversation.message(spoofed.message_id).role.value != "verified_employee"
    assert analysis.proposal.to_status is not B.QUOTED


def test_a_message_of_another_enquiry_is_foreign() -> None:
    store = _store()
    other = mail("other", CLIENT, "A new shipment: MUC to ORD please.", minutes=40)
    store.save_thread(Thread(request_id="r2", message_ids=(other.message_id,)))
    analysis = _analyzer(store, Source(RFQ, other)).analyse("r1", thread_id="t1")
    assert analysis.conversation.message(other.message_id) is None
    assert analysis.conversation.foreign_in_provider_thread == 1


def test_an_unlinked_message_is_not_guessed_into_the_conversation() -> None:
    stray = mail("stray", CLIENT, "We accept.", minutes=40, thread="t9")
    analysis = _analyzer(_store(), Source(RFQ, stray)).analyse("r1", thread_id="t1")
    assert analysis.conversation.message(stray.message_id) is None


def test_no_anchor_means_no_decision() -> None:
    analysis = _analyzer(_store(), Source(QUOTE_T2)).analyse("r1", thread_id="t1")
    assert analysis.skipped == "anchor_not_found"
    assert analysis.proposal is None


def test_a_truncated_mailbox_is_incomplete_history() -> None:
    analysis = _analyzer(_store(), Source(RFQ, QUOTE_T2, truncated=True)).analyse(
        "r1", thread_id="t1"
    )
    assert not analysis.conversation.completeness.history_complete
    assert analysis.proposal.level != "auto_eligible"


# --- mode off ----------------------------------------------------------------


class _Refuse:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"mode off touched {name}")


def test_mode_off_touches_nothing() -> None:
    analyzer = bootstrap.build_conversation_analyzer(
        store=_Refuse(), source=_Refuse(), clock=bootstrap.build_fixed_clock(T0), mode="off"
    )
    assert analyzer.restore() == 0
    assert analyzer.run("r1", thread_id="t1") == (None, None)


def test_production_settings_allow_only_mode_off() -> None:
    from pydantic import ValidationError

    from translog_quote.config.settings import ConversationSettings

    assert ConversationSettings().mode == "off"
    with pytest.raises(ValidationError):
        ConversationSettings(mode="auto")  # type: ignore[arg-type]


def test_an_unknown_mode_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown conversation mode"):
        _analyzer(_store(), Source(RFQ), mode="on")


# --- analysis, idempotency, restart -----------------------------------------


def test_shadow_records_without_changing_status_or_workflow() -> None:
    store = _store()
    analysis, outcome = _analyzer(store, Source(RFQ, QUOTE_T2)).run("r1", thread_id="t1")
    assert outcome.result == "shadow_recorded"
    assert store.ci_status("r1") is None
    assert store.ci_shadow("r1").to_status is B.QUOTED
    assert store.get_request("r1").state is RequestState.VALIDATED


def test_an_unchanged_conversation_is_not_analysed_again_even_after_restart() -> None:
    store = _store()
    acc_obs = Observation(
        kind=ObservationKind.QUOTE_ACCEPTED,
        message_id=ACCEPT.message_id,
        span="We accept your offer",
    )
    for mode in ("shadow", "suggest"):
        source = Source(RFQ, QUOTE_T2, ACCEPT)
        observer = Observer(acc_obs)
        first = _analyzer(store, source, mode, observer=observer, max_model_calls=5)
        first.run("r1", thread_id="t1")
        # Suggest reuses the observation shadow stored in ci:observations.
        expected = 1 if mode == "shadow" else 0
        assert observer.calls == expected
        assert first.analyse("r1", thread_id="t1").skipped == "unchanged"
        restarted = _analyzer(store, source, mode, observer=observer, max_model_calls=5)
        assert restarted.analyse("r1", thread_id="t1").skipped == "unchanged"
        assert observer.calls == expected, mode


def test_a_model_acceptance_is_suggested_and_a_person_confirms_it() -> None:
    store = _store(RequestState.VALIDATED)
    observer = Observer(
        Observation(
            kind=ObservationKind.QUOTE_ACCEPTED,
            message_id=ACCEPT.message_id,
            span="We accept your offer",
        )
    )
    analyzer = _analyzer(
        store, Source(RFQ, QUOTE_T2, ACCEPT), "suggest", observer=observer, max_model_calls=1
    )
    analysis, outcome = analyzer.run("r1", thread_id="t1")
    assert analysis.proposal.to_status is B.ACCEPTED
    assert analysis.record.level == "suggest"
    assert outcome.result == "applied"
    row = store.ci_status("r1")
    assert row.status is B.OPEN  # a suggestion changes nothing until a person confirms
    assert store.get_request("r1").state is RequestState.VALIDATED

    actions = ConversationActions(store, bootstrap.build_fixed_clock(T0), account_id="acct")
    with pytest.raises(IllegalTransition, match="named person"):
        actions.confirm(analysis.record.decision_id, by="system", note="x", expected_version=1)
    with pytest.raises(IllegalTransition, match="changed"):
        actions.confirm(analysis.record.decision_id, by="Ana", note="ok", expected_version=0)
    confirmed = actions.confirm(
        analysis.record.decision_id, by="Ana", note="Customer accepted.", expected_version=1
    )
    assert confirmed.level == "human" and confirmed.supersedes == analysis.record.decision_id
    assert store.ci_status("r1").status is B.ACCEPTED
    # VALIDATED -> RESOLVED is the legal edge for a closing outcome (§10.3).
    assert store.get_request("r1").state is RequestState.RESOLVED
    assert store.get_request("r1").resolved_by == "Ana"


def test_a_model_failure_is_no_observation_never_a_decision() -> None:
    from translog_quote.errors import TransientFailure

    class Broken:
        def observe_conversation(self, view: Any) -> Any:
            raise TransientFailure("down")

    analysis = _analyzer(
        _store(), Source(RFQ, QUOTE_T2, ACCEPT), "suggest", observer=Broken(), max_model_calls=1
    ).analyse("r1", thread_id="t1")
    assert analysis.model_calls == 1
    assert analysis.proposal.to_status is not B.ACCEPTED


def test_an_override_pins_and_a_reverse_returns_to_visibility() -> None:
    store = _store()
    actions = ConversationActions(store, bootstrap.build_fixed_clock(T0), account_id="acct")
    with pytest.raises(IllegalTransition, match="reason category"):
        actions.override(
            "r1",
            to_status=B.DECLINED,
            owner="none",
            by="Ana",
            note="x",
            reason_category=" ",
            expected_version=0,
        )
    record = actions.override(
        "r1",
        to_status=B.DECLINED,
        owner="none",
        by="Ana",
        note="Told us by phone.",
        reason_category="offline",
        expected_version=0,
    )
    row = store.ci_status("r1")
    assert (row.status, row.pinned_by_human) == (B.DECLINED, True)
    assert store.get_request("r1").state is RequestState.VALIDATED  # status only
    actions.reverse(record.decision_id, by="Ben", note="Wrong enquiry.", expected_version=1)
    row = store.ci_status("r1")
    assert (row.status, row.owner) == (B.OPEN, "us")
    assert len(store.ci_decisions("r1")) == 2  # append-only


def test_reversing_a_workflow_decision_creates_a_successor() -> None:
    store = _store()
    observer = Observer(
        Observation(
            kind=ObservationKind.QUOTE_ACCEPTED,
            message_id=ACCEPT.message_id,
            span="We accept your offer",
        )
    )
    analysis, _ = _analyzer(
        store, Source(RFQ, QUOTE_T2, ACCEPT), "suggest", observer=observer, max_model_calls=1
    ).run("r1", thread_id="t1")
    actions = ConversationActions(store, bootstrap.build_fixed_clock(T0), account_id="acct")
    confirmed = actions.confirm(
        analysis.record.decision_id, by="Ana", note="Accepted.", expected_version=1
    )
    assert store.get_request("r1").state is RequestState.RESOLVED
    actions.reverse(confirmed.decision_id, by="Ben", note="Not this shipment.", expected_version=2)
    # The workflow never moves backwards; a successor carries the work.
    assert store.get_request("r1").state is RequestState.RESOLVED
    row = store.ci_status("r1")
    successor = store.get_request(row.successor_request_id)
    assert successor is not None and successor.request_id.startswith("r1~r")
    assert successor.state is RequestState.MANUAL_REVIEW
    assert "Ben" in successor.manual_review_notes[0]


def test_only_the_latest_decision_can_be_reversed() -> None:
    store = _store()
    actions = ConversationActions(store, bootstrap.build_fixed_clock(T0), account_id="acct")
    first = actions.override(
        "r1",
        to_status=B.DECLINED,
        owner="none",
        by="Ana",
        note="a",
        reason_category="c",
        expected_version=0,
    )
    actions.override(
        "r1",
        to_status=B.OPEN,
        owner="us",
        by="Ana",
        note="b",
        reason_category="c",
        expected_version=1,
    )
    with pytest.raises(IllegalTransition, match="later decision"):
        actions.reverse(first.decision_id, by="Ben", note="x", expected_version=2)


def test_the_offline_transport_answers_only_the_engine_sent_search() -> None:
    from pathlib import Path

    from translog_quote.evaluation.conversation.dataset import load_dataset
    from translog_quote.evaluation.conversation.gmail_payload import (
        OfflineGmailTransport,
        OfflineTransportError,
    )

    case = load_dataset(Path(__file__).resolve().parents[1] / "fixtures" / "conversations").cases[0]
    transport = OfflineGmailTransport(case)
    ok = transport.get_json(
        "messages", {"q": "in:sent {to:a@b.example cc:a@b.example} after:0", "maxResults": 5}
    )
    assert "messages" in ok
    for query in (
        "in:inbox",
        "in:sent {to:a@b.example cc:c@d.example} after:0",
        "in:sent {to:a@b.example cc:a@b.example} after:0 OR label:x",
    ):
        with pytest.raises(OfflineTransportError):
            transport.get_json("messages", {"q": query, "maxResults": 5})
    with pytest.raises(OfflineTransportError):
        transport.get_json("messages", {"q": "in:sent {to:a@b.example cc:a@b.example} after:0"})


def _accepted_by_a_person() -> tuple[InMemoryStore, Observer]:
    store = _store()
    observer = Observer(
        Observation(
            kind=ObservationKind.QUOTE_ACCEPTED,
            message_id=ACCEPT.message_id,
            span="We accept your offer",
        )
    )
    analysis, _ = _analyzer(
        store, Source(RFQ, QUOTE_T2, ACCEPT), "suggest", observer=observer, max_model_calls=5
    ).run("r1", thread_id="t1")
    ConversationActions(store, bootstrap.build_fixed_clock(T0), account_id="acct").confirm(
        analysis.record.decision_id, by="Ana", note="Accepted.", expected_version=1
    )
    return store, observer


def test_re_analysis_after_a_decision_does_not_replay_its_own_evidence() -> None:
    """The confirm moved the request, so the next poll analyses again. The
    customer's acceptance is history then, not a reply after the close."""
    store, observer = _accepted_by_a_person()
    analysis, outcome = _analyzer(
        store, Source(RFQ, QUOTE_T2, ACCEPT), "suggest", observer=observer, max_model_calls=5
    ).run("r1", thread_id="t1")
    assert analysis.proposal.level == "none"
    row = store.ci_status("r1")
    assert (row.status, row.owner) == (B.ACCEPTED, "none")


def test_a_new_customer_message_after_the_close_still_surfaces() -> None:
    store, observer = _accepted_by_a_person()
    later = mail(
        "later",
        CLIENT,
        "One more thing about the pickup address.",
        minutes=600,
        reply_to="acc",
        thread="t2",
    )
    _analyzer(store, Source(RFQ, QUOTE_T2, ACCEPT, later), "suggest", observer=observer).run(
        "r1", thread_id="t1"
    )
    assert store.ci_status("r1").owner == "us"


def test_a_legacy_close_bounds_history_for_a_suggestion_row() -> None:
    store = _store(RequestState.RESOLVED)
    request = store.get_request("r1")
    store.save_request(request.model_copy(update={"settled_at": T0 + timedelta(hours=5)}))
    for _ in range(2):
        analysis, _ = _analyzer(store, Source(RFQ, QUOTE_T2, ACCEPT), "suggest").run(
            "r1", thread_id="t1"
        )
        assert analysis.proposal is None or analysis.proposal.level == "none"


def test_the_model_is_asked_only_when_an_outcome_is_held_for_review() -> None:
    """Prefilter (§14.4): a quotation alone never costs a model call."""
    observer = Observer()
    _analyzer(_store(), Source(RFQ, QUOTE_T2), "suggest", observer=observer, max_model_calls=5).run(
        "r1", thread_id="t1"
    )
    assert observer.calls == 0
    _analyzer(
        _store(), Source(RFQ, QUOTE_T2, ACCEPT), "suggest", observer=observer, max_model_calls=5
    ).run("r1", thread_id="t1")
    assert observer.calls == 1


def test_a_spent_daily_budget_defers_instead_of_deciding() -> None:
    store = _store()
    observer = Observer()
    analyzer = _analyzer(
        store, Source(RFQ, QUOTE_T2, ACCEPT), "suggest", observer=observer, max_model_calls=0
    )
    analysis, outcome = analyzer.run("r1", thread_id="t1")
    assert analysis.skipped == "deferred" and outcome is None
    assert observer.calls == 0 and store.ci_decisions() == ()
    # Not recorded as analysed: it is retried when the budget returns.
    assert analyzer.analyse("r1", thread_id="t1").skipped == "deferred"


def test_a_restart_knows_which_conversations_need_no_mailbox_read() -> None:
    """G14: the analysed thread length survives the restart, so the desk can
    skip the mailbox read for an unchanged conversation."""
    for mode in ("shadow", "suggest"):
        store = _store()
        source = Source(RFQ, QUOTE_T2)
        _analyzer(store, source, mode).run("r1", thread_id="t1")
        restarted = _analyzer(store, source, mode)
        restarted.restore()
        assert restarted.analysed_counts == {"r1": 1}, mode


class ProbingSource(Source):
    """A source that also answers the §14.2 probe."""

    def __init__(self, *messages: MailboxMessage) -> None:
        super().__init__(*messages)
        self.history = "100"
        self.sent: tuple[str, ...] = ()
        self.probes = 0

    def conversation_messages(
        self, thread_id: str, *, anchor: str, client: str, budget: int
    ) -> MailboxConversation:
        self.calls += 1
        return MailboxConversation(
            messages=self.messages,
            anchor_thread=thread_id,
            history_id=self.history,
            sent_after=0,
            sent_ids=self.sent,
        )

    def conversation_probe(
        self, thread_id: str, *, client: str, after: int, budget: int
    ) -> ConversationProbe:
        self.probes += 1
        return ConversationProbe(history_id=self.history, sent_ids=self.sent)


def test_an_unmoved_conversation_is_probed_not_read() -> None:
    """§14.2: the same historyId and Sent ids mean no full read."""
    source = ProbingSource(RFQ, QUOTE_T2)
    analyzer = _analyzer(_store(), source, "suggest")
    analyzer.run("r1", thread_id="t1")
    assert source.calls == 1
    assert analyzer.analyse("r1", thread_id="t1").skipped == "unchanged"
    assert (source.calls, source.probes) == (1, 1)
    source.history = "101"  # anything moved in the anchor thread
    analyzer.analyse("r1", thread_id="t1")
    assert source.calls == 2
    source.sent = ("sent-new",)  # a new Sent message elsewhere
    analyzer.analyse("r1", thread_id="t1")
    assert source.calls == 3


def test_observations_persist_and_are_pruned_after_thirty_days() -> None:
    store = _store()
    observer = Observer()
    source = Source(RFQ, QUOTE_T2, ACCEPT)
    _analyzer(store, source, "suggest", observer=observer, max_model_calls=5).run(
        "r1", thread_id="t1"
    )
    assert observer.calls == 1 and len(store.ci_observation_keys()) == 1
    # A fresh process with no budget still has the stored observation.
    other = _store()
    for key, raw in store.ci_observation_keys().items():
        other.set_ci_observation(key, raw)
    fresh = _analyzer(other, source, "suggest", observer=observer, max_model_calls=0)
    assert fresh.analyse("r1", thread_id="t1").skipped != "deferred"
    assert observer.calls == 1
    # An older entry for the same request goes; its latest stays.
    store.set_ci_observation(
        "old", json.dumps({"request_id": "r1", "stored_at": "2000-01-01T00:00:00+00:00", "set": {}})
    )
    assert _analyzer(store, source, "suggest").prune_observations() == 1
    assert len(store.ci_observation_keys()) == 1


def test_message_facts_are_kept_without_bodies() -> None:
    store = _store()
    _analyzer(store, Source(RFQ, QUOTE_T2), "suggest").run("r1", thread_id="t1")
    facts = store.ci_messages((normalise_message_id(QUOTE_T2.message_id),))
    (raw,) = facts.values()
    record = json.loads(raw)
    assert record["request_id"] == "r1" and record["role"]
    assert QUOTE_T2.body_text not in raw


def test_a_deferred_analysis_is_read_again_not_probed_away() -> None:
    """A DEFER leaves the old key: the next pass must not trust the probe."""
    source = ProbingSource(RFQ, QUOTE_T2)
    store = _store()
    observer = Observer()
    _analyzer(store, source, "suggest").run("r1", thread_id="t1")
    source.messages = (RFQ, QUOTE_T2, ACCEPT)
    source.history = "200"
    broke = _analyzer(store, source, "suggest", observer=observer, max_model_calls=0)
    broke.restore()
    assert broke.analyse("r1", thread_id="t1").skipped == "deferred"
    broke._model_budget = 5  # budget returns; nothing moved in the mailbox
    again = broke.analyse("r1", thread_id="t1")
    assert again.skipped != "unchanged"
    assert observer.calls == 1


def test_the_gmail_source_answers_the_second_check_with_a_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wiring (§14.2): the real ``GmailEmailSource`` reaches the probe, so an
    unmoved conversation costs ``format=minimal`` and no ``format=full``."""
    from pathlib import Path

    from translog_quote import bootstrap
    from translog_quote.evaluation.conversation import replay
    from translog_quote.evaluation.conversation.dataset import load_dataset
    from translog_quote.evaluation.conversation.gmail_payload import OfflineGmailTransport

    calls: list[tuple[str, dict[str, Any] | None]] = []

    class Recording(OfflineGmailTransport):
        def get_json(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
            calls.append((path, params))
            return super().get_json(path, params)

    built: list[Any] = []
    real_build = bootstrap.build_conversation_analyzer

    def capture(**kwargs: Any) -> Any:
        built.append(real_build(**kwargs))
        return built[-1]

    monkeypatch.setattr(replay, "OfflineGmailTransport", Recording)
    monkeypatch.setattr(bootstrap, "build_conversation_analyzer", capture)
    case = load_dataset(Path(__file__).resolve().parents[1] / "fixtures" / "conversations").cases[0]
    replay.replay_case(case, engine=True)
    (analyzer,) = built
    thread = next(t for t in analyzer._store.all_threads() if t.message_ids)
    anchor = next(m for m in case.messages if m.message_id == thread.message_ids[0])
    calls.clear()
    second = analyzer.analyse(thread.request_id, thread_id=anchor.thread)
    assert second is not None and second.skipped == "unchanged"
    formats = [p.get("format") for path, p in calls if path.startswith("threads/") and p]
    assert formats == ["minimal"]

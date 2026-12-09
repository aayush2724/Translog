"""M3 rollback safety (plan §13): what the new code writes, old code reads.

Rolling the web service back to 2bbbe4f must leave a working desk. The engine
writes only existing request states, existing audit event types and new
``ci:*`` keys that old code never reads. This test writes the riskiest shapes
through the new code (an automatic RESOLVED, a person's confirm, a reversal
successor ``r1~r1``) and loads them through the persisted models and the
read-only history reader, which reject anything malformed. The persisted model
fingerprints pin the field sets to 2bbbe4f, so a new stored field cannot slip
in without this test changing in the same commit.
"""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from typing import Any

from tests.unit import test_conversation_engine as e
from tests.unit.fake_redis_watch import WatchingRedis

from translog_quote import bootstrap
from translog_quote.adapters.store.redis import RedisStore
from translog_quote.domain.clarification.pending import DraftSnapshot
from translog_quote.domain.conversation import Thread
from translog_quote.domain.conversation.observation import Observation, ObservationKind
from translog_quote.domain.conversation.roles import IdentityRegistry
from translog_quote.domain.shipment import RequestSource, ShipmentRecord
from translog_quote.domain.workflow import QuotationRequest, RequestState
from translog_quote.interface.web.history_store import HistoryMailbox, RedisHistoryReader
from translog_quote.pipeline.audit import AuditEvent, AuditEventType
from translog_quote.pipeline.conversation.actions import ConversationActions
from translog_quote.pipeline.conversation.analyzer import ConversationAnalyzer
from translog_quote.pipeline.conversation.reconstructor import ConversationReconstructor

#: sha256 of the sorted field names at 2bbbe4f (production web baseline).
PERSISTED_AT_BASELINE = {
    "QuotationRequest": "caba7098d7cfc111",
    "Thread": "d8273400cc2000b0",
    "DraftSnapshot": "b3e8cd336a962b6d",
    "ShipmentRecord": "a1b69c2781e2a6ba",
    "AuditEvent": "8e0ba28bcfb46bfc",
}
AUDIT_TYPES_AT_BASELINE = "fe0da848bd403c1f"
DESK_ADDRESS = "desk@forwarder.example"
NS = f"a-{hashlib.sha256(DESK_ADDRESS.encode()).hexdigest()[:12]}"


def _digest(values: Any) -> str:
    return hashlib.sha256(json.dumps(sorted(values)).encode()).hexdigest()[:16]


def test_no_persisted_model_changed_since_the_baseline() -> None:
    for model in (QuotationRequest, Thread, DraftSnapshot, ShipmentRecord, AuditEvent):
        assert _digest(model.model_fields) == PERSISTED_AT_BASELINE[model.__name__], model
    assert _digest(t.value for t in AuditEventType) == AUDIT_TYPES_AT_BASELINE


def _seed(redis: WatchingRedis, rid: str) -> RedisStore:
    store = RedisStore(redis, account_id=NS)
    store.save_request(
        QuotationRequest(
            request_id=rid,
            state=RequestState.VALIDATED,
            record=ShipmentRecord(
                request_id=rid, source=RequestSource.EMAIL, origin="FRA", destination="JFK"
            ),
            client_address=e.CLIENT,
        )
    )
    store.save_thread(Thread(request_id=rid, message_ids=(e.RFQ.message_id,)))
    return store


def _observer() -> e.Observer:
    return e.Observer(
        Observation(
            kind=ObservationKind.QUOTE_GIVEN,
            message_id=e.QUOTE_T2.message_id,
            span="Our rate for FRA-JFK is USD 1,250 all in",
            amount=("USD", "1,250"),
        ),
        Observation(
            kind=ObservationKind.QUOTE_ACCEPTED,
            message_id=e.ACCEPT.message_id,
            span="We accept your offer",
        ),
    )


def test_what_the_engine_writes_loads_in_the_rollback_readers() -> None:
    redis = WatchingRedis()
    clock = bootstrap.build_fixed_clock(e.T0 + timedelta(days=1))
    source = e.Source(e.RFQ, e.QUOTE_T2, e.ACCEPT)

    # 1. An automatic close (auto mode, the category raised to auto).
    auto_store = _seed(redis, "r1")
    registry = IdentityRegistry(
        employees={e.AGENT: "forwarder.example"}, company_domains=frozenset({"forwarder.example"})
    )
    analyzer = ConversationAnalyzer(
        store=auto_store,
        reconstructor=ConversationReconstructor(source, registry, account_id=NS),
        clock=clock,
        mode="auto",
        account_id=NS,
        observer=_observer(),
        max_model_calls=5,
        ceilings={"customer_accepted": "auto"},
    )
    analysis, outcome = analyzer.run("r1", thread_id="t1")
    assert analysis.record.level == "auto", analysis.proposal
    assert outcome.result == "applied"
    automatic = auto_store.get_request("r1")
    assert automatic.state is RequestState.RESOLVED
    assert automatic.resolved_by.startswith("Automatic (rule ")

    # 2. A person reverses it: a successor carries the work.
    actions = ConversationActions(auto_store, clock, account_id=NS)
    version = auto_store.ci_status("r1").version
    actions.reverse(analysis.record.decision_id, by="Ben", note="Wrong.", expected_version=version)
    successor_id = auto_store.ci_status("r1").successor_request_id
    assert successor_id == "r1~r1"
    redis.set(f"translog:store:{NS}:watermark", json.dumps({"started_at": None}))

    # Old code reads the same keys through the same models and the strict reader.
    reloaded = RedisStore(redis, account_id=NS)
    assert reloaded.get_request("r1").state is RequestState.RESOLVED
    assert reloaded.get_request(successor_id).state is RequestState.MANUAL_REVIEW
    history = RedisHistoryReader(redis).read(
        HistoryMailbox(slot="a", roster_slot="account-a", address=DESK_ADDRESS, namespace=NS)
    )
    assert history.problems == []
    assert {"r1", successor_id} <= set(history.requests)
    events = [ev for ev in history.events if ev.request_id == "r1"]
    assert any(ev.detail.get("automatic") is True and "by" not in ev.detail for ev in events)
    # The desk's "handled by" (2bbbe4f code) never names a person for an
    # automatic decision.
    from translog_quote.interface.web.live_serialize import handled_by_request

    assert "r1" not in handled_by_request(e for e in events if e.detail.get("automatic"))

    # The ledger the new code wrote is consistent with the requests (the M3
    # storage-class integrity check, over this synthetic Redis only).
    from translog_quote.domain.conversation.integrity import check_ci_integrity

    integrity = check_ci_integrity(
        reloaded.ci_dump(), {r.request_id: r for r in reloaded.all_requests()}
    )
    assert integrity.problems == [], integrity.problems
    assert integrity.counts == {"status": 1, "decisions": 2, "shadow": 0, "archive": 1}


def test_old_code_ignores_ci_keys_entirely() -> None:
    redis = WatchingRedis()
    store = _seed(redis, "r1")
    redis.hset(f"translog:store:{NS}:ci:status", "r1", "{not json")
    redis.commands.clear()
    RedisStore(redis, account_id=NS).get_request("r1")
    assert not [c for c in redis.commands if ":ci:" in c]
    assert store.ci_status("r1") is None  # malformed rows load as absent (S-5)

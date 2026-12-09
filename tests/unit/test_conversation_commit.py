"""M3 decision commit protocol (plan §11.4–11.8) on every store.

The same contract on the in-memory, JSON-file and Redis stores: revision and
version checks (stale), idempotency (already_applied), shadow isolation, the
delivery gate, legal workflow edges only, the archive of the pre-image, and an
atomic abort on a concurrent Redis write (WatchError -> stale).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from tests.unit.fake_redis_watch import WatchingRedis

from translog_quote.adapters.store import InMemoryStore, JsonFileStore
from translog_quote.adapters.store.conversation_local import delivery_intents
from translog_quote.adapters.store.redis import RedisStore
from translog_quote.domain.conversation import Thread
from translog_quote.domain.conversation.decision import (
    DecisionCommit,
    DecisionPlan,
    DecisionRecord,
)
from translog_quote.domain.conversation.status import BusinessStatus, ConversationStatus
from translog_quote.domain.shipment import RequestSource, ShipmentRecord
from translog_quote.domain.workflow import QuotationRequest, RequestState

AT = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)


def _request(rid: str = "r1", state: RequestState = RequestState.VALIDATED) -> QuotationRequest:
    return QuotationRequest(
        request_id=rid,
        state=state,
        record=ShipmentRecord(request_id=rid, source=RequestSource.EMAIL),
        client_address="buyer@client.example",
    )


@pytest.fixture
def real_redis(tmp_path: Path) -> Iterator[Any]:
    """A disposable local ``redis-server`` (as in test_backlog_reconciliation).
    Skipped where the binary is absent; CI installs it."""
    from redis import Redis
    from redis.exceptions import ConnectionError as RedisConnectionError

    binary = shutil.which("redis-server")
    if not binary:
        pytest.skip("disposable Redis binary unavailable")
    sock = str(tmp_path / "ci.sock")
    proc = subprocess.Popen(
        [binary, "--port", "0", "--unixsocket", sock, "--save", "", "--appendonly", "no"],
        stdout=subprocess.DEVNULL,
    )
    client = Redis(unix_socket_path=sock)
    for _ in range(100):
        try:
            client.ping()
            break
        except RedisConnectionError:
            time.sleep(0.02)
    yield client
    client.close()
    proc.terminate()
    proc.wait(timeout=5)


@pytest.fixture(params=["memory", "json", "redis_fake", "redis_real"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    if request.param == "memory":
        s: Any = InMemoryStore()
    elif request.param == "json":
        s = JsonFileStore(tmp_path)
    elif request.param == "redis_fake":
        s = RedisStore(WatchingRedis(), account_id="acct")
    else:
        client = request.getfixturevalue("real_redis")
        s = RedisStore(client, account_id="ci-test-" + uuid4().hex)
    s.save_request(_request())
    s.save_thread(Thread(request_id="r1", message_ids=("<rfq@mail.example>",)))
    return s


def _commit(
    store: Any,
    *,
    did: str = "d1",
    to: BusinessStatus = BusinessStatus.QUOTED,
    shadow: bool = False,
    effect: RequestState | None = None,
    version: int = 0,
    revision: str | None = None,
) -> DecisionCommit:
    level = "shadow" if shadow else ("auto" if effect else "suggest")
    record = DecisionRecord(
        decision_id=did,
        request_id="r1",
        level=level,  # type: ignore[arg-type]
        from_status=BusinessStatus.OPEN,
        to_status=to,
        workflow_effect=effect,
        owner="customer",
        at=AT,
    )
    current = store.get_request("r1")
    return DecisionCommit(
        record=record,
        plan=DecisionPlan(True, level, not shadow, effect, (), shadow_only=shadow),  # type: ignore[arg-type]
        status=ConversationStatus(
            request_id="r1", status=to, owner="customer", last_decision_id=did, version=version + 1
        ),
        expected_request_revision=revision or store.request_revision("r1"),
        expected_status_version=version,
        workflow_request=current.model_copy(update={"state": effect}) if effect else None,
    )


def test_a_status_decision_applies_once(store: Any) -> None:
    commit = _commit(store)
    assert store.commit_decision(commit).result == "applied"
    assert store.ci_status("r1").status is BusinessStatus.QUOTED
    assert [d.decision_id for d in store.ci_decisions("r1")] == ["d1"]
    # Re-running the same analysis is a no-op, never a second decision.
    again = _commit(store, version=1)
    assert store.commit_decision(again).result == "already_applied"
    assert len(store.ci_decisions()) == 1
    assert store.get_request("r1").state is RequestState.VALIDATED


def test_a_shadow_decision_never_touches_status_or_workflow(store: Any) -> None:
    outcome = store.commit_decision(_commit(store, shadow=True))
    assert outcome.result == "shadow_recorded"
    assert store.ci_status("r1") is None
    assert store.ci_shadow("r1").decision_id == "d1"
    assert store.get_request("r1").state is RequestState.VALIDATED


def test_a_changed_request_makes_the_decision_stale(store: Any) -> None:
    commit = _commit(store)
    store.save_request(_request().model_copy(update={"client_address": "new@client.example"}))
    assert store.commit_decision(commit).result == "stale"
    assert store.ci_decisions() == ()


def test_a_changed_status_version_makes_the_decision_stale(store: Any) -> None:
    assert store.commit_decision(_commit(store)).result == "applied"
    # Another decision computed against version 0 after version 1 exists.
    late = _commit(store, did="d2", to=BusinessStatus.NEEDS_REVIEW, version=0)
    assert store.commit_decision(late).result == "stale"


def test_a_legal_workflow_edge_applies_and_archives_the_preimage(store: Any) -> None:
    commit = _commit(store, to=BusinessStatus.CANCELLED, effect=RequestState.RESOLVED)
    assert store.commit_decision(commit).result == "applied"
    assert store.get_request("r1").state is RequestState.RESOLVED
    archived = store.ci_archive("d1")
    assert archived["request"]["state"] == "validated"


def test_an_illegal_workflow_edge_is_refused(store: Any) -> None:
    commit = _commit(store, to=BusinessStatus.ACCEPTED, effect=RequestState.ACCEPTED)
    outcome = store.commit_decision(commit)
    assert (outcome.result, outcome.reason) == ("refused", "illegal workflow edge")
    assert store.get_request("r1").state is RequestState.VALIDATED
    assert store.ci_decisions() == ()


@pytest.mark.parametrize("kind", ["quotation", "no_rates"])
def test_a_pending_delivery_blocks_any_workflow_effect(store: Any, kind: str) -> None:
    intent = next(k for k in delivery_intents("r1") if json.loads(k)[0] == kind)
    store.claim_delivery(intent, json.dumps({"state": "pending"}))
    commit = _commit(store, to=BusinessStatus.CANCELLED, effect=RequestState.RESOLVED)
    outcome = store.commit_decision(commit)
    assert (outcome.result, outcome.reason) == ("refused", "G-DELIVERY")
    assert store.get_request("r1").state is RequestState.VALIDATED


def test_an_accepted_delivery_does_not_block(store: Any) -> None:
    intent = delivery_intents("r1")[1]
    store.claim_delivery(intent, json.dumps({"state": "accepted"}))
    commit = _commit(store, to=BusinessStatus.CANCELLED, effect=RequestState.RESOLVED)
    assert store.commit_decision(commit).result == "applied"


def test_a_concurrent_redis_write_aborts_the_transaction() -> None:
    redis = WatchingRedis()
    store = RedisStore(redis, account_id="acct")
    store.save_request(_request())
    commit = _commit(store, to=BusinessStatus.CANCELLED, effect=RequestState.RESOLVED)
    # A poll writes the request between the checks and EXEC.
    redis.before_exec = lambda: redis.hset("translog:store:acct:requests", "r1", "{}")
    outcome = store.commit_decision(commit)
    assert outcome.result == "stale"
    assert store.ci_decisions() == ()
    assert store.ci_status("r1") is None


def test_a_concurrent_write_on_real_redis_aborts_the_transaction(
    real_redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from redis.client import Pipeline

    namespace = "ci-test-" + uuid4().hex
    store = RedisStore(real_redis, account_id=namespace)
    store.save_request(_request())
    commit = _commit(store, to=BusinessStatus.CANCELLED, effect=RequestState.RESOLVED)
    original = Pipeline.execute

    def racing(self: Any, *args: Any, **kwargs: Any) -> Any:
        if self.explicit_transaction:  # only the WATCHed MULTI block
            real_redis.hset(f"translog:store:{namespace}:requests", "r1", "{}")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Pipeline, "execute", racing)
    assert store.commit_decision(commit).result == "stale"
    monkeypatch.undo()
    assert store.ci_decisions() == ()


def test_a_redis_key_of_the_wrong_type_refuses() -> None:
    redis = WatchingRedis()
    store = RedisStore(redis, account_id="acct")
    store.save_request(_request())
    commit = _commit(store)
    redis.set("translog:store:acct:ci:status", "oops")
    assert store.commit_decision(commit).result == "refused"


def test_a_redis_store_reads_no_ci_key_until_asked() -> None:
    redis = WatchingRedis()
    store = RedisStore(redis, account_id="acct")
    store.save_request(_request())
    store.get_request("r1")
    assert not [c for c in redis.commands if ":ci:" in c]


def test_the_json_ledger_survives_a_restart(tmp_path: Path) -> None:
    first = JsonFileStore(tmp_path)
    first.save_request(_request())
    assert first.commit_decision(_commit(first)).result == "applied"
    second = JsonFileStore(tmp_path)
    assert second.ci_status("r1").status is BusinessStatus.QUOTED
    assert [d.decision_id for d in second.ci_decisions()] == ["d1"]


def test_a_json_store_writes_no_ci_file_until_a_decision(tmp_path: Path) -> None:
    store = JsonFileStore(tmp_path)
    store.save_request(_request())
    store.ci_status("r1")
    assert not (tmp_path / "conversation-intelligence.json").exists()


# --- §11.8: an automatic RESOLVED and an Approve/Close cannot both succeed ----


def _needs_info_with_draft(store: Any) -> Any:
    from translog_quote.domain.clarification.model import ClarificationMessage
    from translog_quote.domain.clarification.pending import DraftSnapshot, PendingDraft

    request = _request().model_copy(update={"state": RequestState.NEEDS_INFO})
    store.save_request(request)
    thread = next(t for t in store.all_threads() if t.request_id == "r1")
    message = ClarificationMessage(
        request_id="r1", subject="Re: Shipment", body_text="Confirm?", unresolved=()
    )
    snapshot = DraftSnapshot(
        request=request,
        thread=thread,
        draft=PendingDraft(
            message=message,
            to_address=request.client_address,
            subject=message.subject,
            in_reply_to="<rfq@mail.example>",
        ),
        round_number=1,
        subject=message.subject,
        previous_state=RequestState.NEEDS_INFO,
        previous_message_ids=thread.message_ids,
    )
    store.save_draft(snapshot)
    return snapshot


def test_an_automatic_close_first_makes_the_approve_claim_fail(store: Any) -> None:
    snapshot = _needs_info_with_draft(store)
    commit = _commit(store, to=BusinessStatus.CANCELLED, effect=RequestState.RESOLVED)
    assert store.commit_decision(commit).result == "applied"
    # Approve and Close both start with this claim; it must now be refused.
    assert store.claim_draft(snapshot) is False
    assert store.get_request("r1").state is RequestState.RESOLVED
    assert store.ci_archive("d1")["draft"] is not None  # the exact draft is kept


def test_an_approve_claim_first_refuses_the_automatic_close(store: Any) -> None:
    snapshot = _needs_info_with_draft(store)
    commit = _commit(store, to=BusinessStatus.CANCELLED, effect=RequestState.RESOLVED)
    assert store.claim_draft(snapshot) is True
    outcome = store.commit_decision(commit)
    assert outcome.result in ("refused", "stale")
    assert store.get_request("r1").state is RequestState.NEEDS_INFO
    assert store.ci_decisions() == ()


def test_a_claim_racing_inside_the_redis_transaction_aborts_it() -> None:
    redis = WatchingRedis()
    store = RedisStore(redis, account_id="acct")
    store.save_request(_request())
    store.save_thread(Thread(request_id="r1", message_ids=("<rfq@mail.example>",)))
    snapshot = _needs_info_with_draft(store)
    commit = _commit(store, to=BusinessStatus.CANCELLED, effect=RequestState.RESOLVED)
    redis.before_exec = lambda: store.claim_draft(snapshot)
    assert store.commit_decision(commit).result == "stale"
    assert store.get_request("r1").state is RequestState.NEEDS_INFO


def test_message_facts_and_observations_round_trip(store: Any) -> None:
    """§13.2 caches: ``ci:messages`` (HMGET/HSET) and ``ci:observations``."""
    assert store.ci_messages(("<a@x>", "<b@x>")) == {}
    store.set_ci_messages({"<a@x>": '{"role":"client"}'})
    store.set_ci_messages({})
    assert store.ci_messages(("<a@x>", "<b@x>")) == {"<a@x>": '{"role":"client"}'}
    assert store.ci_observation("k1") is None
    store.set_ci_observation("k1", "one")
    store.set_ci_observation("k2", "two")
    assert store.ci_observation("k1") == "one"
    assert store.ci_observation_keys() == {"k1": "one", "k2": "two"}
    assert store.delete_ci_observations(("k1", "missing")) == 1
    assert store.delete_ci_observations(()) == 0
    assert store.ci_observation_keys() == {"k2": "two"}

"""A Gmail POST can succeed even when its caller sees no acknowledgement."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from tests.unit.fake_redis import FakeRedis
from tests.unit.test_manual_email import _manual_review
from tests.unit.test_quotation_stage import APPROVER_MAILBOX, CLOCK, StubApproval, approved, run

from translog_quote.adapters.email import CollectingEmailSink
from translog_quote.adapters.email.gmail_send import GmailEmailSink
from translog_quote.adapters.store.json_file import JsonFileStore
from translog_quote.adapters.store.redis import RedisStore
from translog_quote.domain.email import OutboundMessage
from translog_quote.pipeline.outbound import DeliveryHeld, deliver_once
from translog_quote.pipeline.quotation import QuotationStage


class Transport:
    def __init__(self):
        self.posts = []

    def post_json(self, path, payload):
        pytest.fail("delivery used the retrying Gmail method")

    def post_json_once(self, path, payload):
        self.posts.append(payload)
        return {"id": "accepted"}


def gmail(transport):
    return GmailEmailSink(transport, sender_address="desk@example.invalid")


def test_quote_accepted_then_process_dies_before_completion(monkeypatch):
    wire = FakeRedis()
    transport = Transport()

    def stage():
        return QuotationStage(
            sink=gmail(transport),
            approval=StubApproval(approved()),
            clock=CLOCK,
            approver_address=APPROVER_MAILBOX,
            delivery_store=RedisStore(wire, account_id="e"),
        )

    write = wire.hset

    def crash(key, field, value):
        if '"quotation"' in field and '"accepted"' in value:
            raise SystemExit
        return write(key, field, value)

    monkeypatch.setattr(wire, "hset", crash)
    with pytest.raises(SystemExit):
        run(stage())
    monkeypatch.setattr(wire, "hset", write)
    with pytest.raises(DeliveryHeld, match="Check Gmail Sent"):
        run(stage())
    assert len(transport.posts) == 2  # one review and one customer quotation


def test_manual_accepted_then_gmail_times_out_across_sessions(monkeypatch):
    wire = FakeRedis()

    class LostReply(Transport):
        def post_json_once(self, path, payload):
            super().post_json_once(path, payload)
            raise TimeoutError

    transport = LostReply()
    for _ in range(2):
        session, req, _, _ = _manual_review(CollectingEmailSink(), monkeypatch)
        session._durable = RedisStore(wire, account_id="f")
        session._sink = gmail(transport)
        with pytest.raises(DeliveryHeld):
            session.send_manual_email(
                req.request_id, by="Operator", subject="Update", body="Details"
            )
    assert len(transport.posts) == 1


@pytest.mark.parametrize("applied", [True, False])
def test_failed_redis_claim_never_contacts_gmail(monkeypatch, applied):
    wire = FakeRedis()
    transport = Transport()
    original = wire.hsetnx

    def fail(*args):
        if applied:
            original(*args)
        raise TimeoutError

    msg = OutboundMessage(
        request_id="q", to_address="client@example.invalid", subject="s", body_text="b"
    )
    monkeypatch.setattr(wire, "hsetnx", fail)
    with pytest.raises(DeliveryHeld):
        deliver_once(gmail(transport), RedisStore(wire), "manual", msg)
    assert not transport.posts
    if applied:
        monkeypatch.setattr(wire, "hsetnx", original)
        with pytest.raises(DeliveryHeld):
            deliver_once(gmail(transport), RedisStore(wire), "manual", msg)
        assert not transport.posts


def test_accepted_no_rates_notice_is_idempotent_across_replay():
    wire, transport = FakeRedis(), Transport()
    store = RedisStore(wire, account_id="f")
    msg = OutboundMessage(
        request_id="q-no-rates",
        to_address="client@example.invalid",
        subject="Unable to quote",
        body_text="Please contact us.",
    )

    deliver_once(gmail(transport), store, "no_rates", msg)
    deliver_once(gmail(transport), store, "no_rates", msg)

    assert len(transport.posts) == 1


def test_uncertain_no_rates_notice_stays_claimed_and_is_not_retried():
    wire = FakeRedis()

    class LostReply(Transport):
        def post_json_once(self, path, payload):
            super().post_json_once(path, payload)
            raise TimeoutError

    transport = LostReply()
    store = RedisStore(wire, account_id="g")
    msg = OutboundMessage(
        request_id="q-uncertain-no-rates",
        to_address="client@example.invalid",
        subject="Unable to quote",
        body_text="Please contact us.",
    )

    with pytest.raises(DeliveryHeld):
        deliver_once(gmail(transport), store, "no_rates", msg)
    with pytest.raises(DeliveryHeld):
        deliver_once(gmail(transport), store, "no_rates", msg)

    assert len(transport.posts) == 1


def test_overlapping_file_sessions_do_not_send_twice(tmp_path):
    started, release = Event(), Event()

    class Waiting(Transport):
        def post_json_once(self, path, payload):
            started.set()
            assert release.wait(5)
            return super().post_json_once(path, payload)

    transport = Waiting()
    msg = OutboundMessage(
        request_id="q", to_address="client@example.invalid", subject="s", body_text="b"
    )

    def attempt():
        deliver_once(gmail(transport), JsonFileStore(tmp_path), "manual", msg)

    with ThreadPoolExecutor(2) as pool:
        winner = pool.submit(attempt)
        try:
            assert started.wait(5)
            with pytest.raises(DeliveryHeld):
                attempt()
        finally:
            release.set()
        winner.result()
    with pytest.raises(DeliveryHeld):
        attempt()
    assert len(transport.posts) == 1


def test_commit_failure_after_manual_acceptance_keeps_restart_fenced(monkeypatch):
    from translog_quote import bootstrap

    wire, transport = FakeRedis(), Transport()
    for attempt in range(2):
        session, req, _, _ = _manual_review(CollectingEmailSink(), monkeypatch)
        session._durable = RedisStore(wire, account_id="g")
        session._sink = gmail(transport)
        with monkeypatch.context() as failure:
            if attempt == 0:

                def fail(*args):
                    raise ConnectionError("business commit failed")

                failure.setattr(bootstrap, "commit_request", fail)
            with pytest.raises(ConnectionError if attempt == 0 else DeliveryHeld):
                session.send_manual_email(
                    req.request_id, by="Operator", subject="Reply", body="Details"
                )
    assert len(transport.posts) == 1

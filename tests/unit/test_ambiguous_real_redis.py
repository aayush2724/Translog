"""The ambiguous-message flow against a real Redis, as a user with production's denials.

Skipped when no ``redis-server`` binary exists (CI has one)."""

from __future__ import annotations

import pytest
from tests.unit.test_ambiguous_messages import (
    ambiguous_records,
    inbox_with_ambiguous_reply,
    reach_ambiguous,
    resolve_target,
)
from tests.unit.test_checkpoint_independence import make_session
from tests.unit.test_mailbox_intake_progress import redis_client  # noqa: F401 - fixture

#: What production's Upstash user refuses (TYPE, SCAN, HKEYS, ACL); everything the app
#: uses for this feature (HGETALL, HSET, HDEL, non-transactional pipelines) is allowed.
RESTRICTED = ["on", ">pw", "~*", "&*", "+@all", "-type", "-scan", "-hkeys", "-acl", "-keys"]


@pytest.fixture
def restricted(redis_client, monkeypatch):  # noqa: F811
    from redis import Redis

    redis_client.execute_command("ACL", "SETUSER", "appuser", *RESTRICTED)
    redis_client.execute_command("ACL", "LOG", "RESET")
    path = redis_client.connection_pool.connection_kwargs["path"]
    client = Redis(unix_socket_path=path, username="appuser", password="pw")
    monkeypatch.setattr("translog_quote.bootstrap.build_redis_client", lambda _: client)
    return redis_client


def test_the_whole_flow_runs_under_the_production_acl_and_survives_a_restart(
    restricted, tmp_path
) -> None:
    inbox = inbox_with_ambiguous_reply()
    session = reach_ambiguous(inbox, tmp_path)
    ref, record = resolve_target(session)
    key = session._demonstration._ambiguous_key
    stored = restricted.hgetall(key)
    assert list(stored) == [record.gmail_id.encode()]
    assert not restricted.hgetall(session._demonstration._held_replies_key)

    session.resolve_ambiguous(ref, by="Sam", action="dismiss")
    restarted = make_session(inbox, tmp_path)
    restarted.poll()
    assert ambiguous_records(restarted)[0].resolution == "dismissed"
    restarted.reopen_ambiguous(ref, by="Sam")
    assert ambiguous_records(make_session(inbox, tmp_path))[0].resolution is None

    denied = restricted.execute_command("ACL", "LOG")
    assert denied == [], f"the feature used a command production refuses: {denied}"

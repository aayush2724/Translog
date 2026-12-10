"""The held checkpoint is explained: a hash, a time and a reason, never content."""

from __future__ import annotations

import logging
from hashlib import sha256

import pytest
from tests.unit.test_checkpoint_independence import (
    DatedInbox,
    make_session,
    minute,
    redis,  # noqa: F401 - fixture used through usefixtures
    watermark,
)

from translog_quote.pipeline.inbound import RoutedMessage

pytestmark = pytest.mark.usefixtures("redis")


def _ambiguous(real_route, victim: str):
    def route(email, **kw):
        if email.message_id == victim:
            return RoutedMessage(
                request_id=None,
                is_reply=False,
                needs_manual_review=True,
                reason="The reply's headers place it in more than one known request.",
            )
        return real_route(email, **kw)

    return route


def test_an_ambiguous_message_holds_the_checkpoint_and_is_named_without_content(
    tmp_path, caplog
) -> None:
    inbox = DatedInbox([["newer", "mystery77", "enquiry"]])
    inbox.messages["newer"] = inbox.mail("newer", 60 * 24 * 5)
    session = make_session(inbox, tmp_path)
    victim = "<mystery77@example.test>"
    session._router.route = _ambiguous(session._router.route, victim)  # type: ignore[method-assign]
    session._hold_ambiguous = lambda *_a: None  # type: ignore[method-assign]  # no Gmail id: stays unrecorded

    with caplog.at_level(logging.WARNING):
        session.poll()

    blocker = session.pin_blocker
    assert blocker is not None
    assert blocker["reason"] == "ambiguous_correlation"
    assert blocker["kind"] == "message"
    assert blocker["id_hash"] == sha256(victim.encode()).hexdigest()[:12]
    assert watermark(session) < minute(60 * 24)  # held behind the unrecorded message
    line = next(r.getMessage() for r in caplog.records if "Checkpoint held" in r.getMessage())
    assert blocker["id_hash"] in line and "ambiguous_correlation" in line
    for private in ("example.test", "mystery77", "Subject", "@"):
        assert private not in line, f"{private!r} leaked into the diagnostic"


def test_the_same_pin_is_logged_once_not_every_poll(tmp_path, caplog) -> None:
    inbox = DatedInbox([["ambiguous", "enquiry"]])
    session = make_session(inbox, tmp_path)
    session._router.route = _ambiguous(session._router.route, "<ambiguous@example.test>")  # type: ignore[method-assign]
    session._hold_ambiguous = lambda *_a: None  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        for _ in range(4):
            session.poll()
    assert sum("Checkpoint held" in r.getMessage() for r in caplog.records) == 1


def test_no_pin_means_no_blocker_and_no_log(tmp_path, caplog) -> None:
    inbox = DatedInbox([["enquiry"]])
    session = make_session(inbox, tmp_path)
    with caplog.at_level(logging.WARNING):
        session.poll()
    assert session.pin_blocker is None
    assert not any("Checkpoint held" in r.getMessage() for r in caplog.records)

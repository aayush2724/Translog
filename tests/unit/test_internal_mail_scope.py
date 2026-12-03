"""Synthetic company senders are skipped before extraction and request creation."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tests.unit.test_gmail_email_source import MAILBOX, PagingTransport, dated
from tests.unit.test_operations_restart import _base_settings, _operations
from tests.unit.test_operations_starvation import INCOMPLETE, AlwaysExtractor

from translog_quote import bootstrap
from translog_quote.adapters.clock import FixedClock
from translog_quote.adapters.email import CollectingEmailSink, GmailEmailSource
from translog_quote.adapters.store import InMemoryStore
from translog_quote.config.settings import GmailSettings
from translog_quote.domain.email import RawEmail
from translog_quote.interface.web.live_session import (
    INTERNAL_SUBJECT_PREFIX,
    LiveSession,
    _is_internal,
)

SEED = datetime(2026, 8, 20, tzinfo=UTC)


@pytest.mark.parametrize(
    ("sender", "internal"),
    [
        ("colleague@company.example", True),
        ("COLLEAGUE@COMPANY.EXAMPLE", True),
        ("client@gmail.com", False),
        ("client@notcompany.example", False),
        ("client@company.example.evil.example", False),
        ("client@sub.company.example", False),
    ],
)
def test_exact_sender_domain(sender: str, internal: bool) -> None:
    email = RawEmail(
        message_id="<synthetic@example.test>",
        from_address=sender,
        subject="RFQ",
        body_text="100kg BOM-SIN",
        received_at=SEED,
    )
    assert _is_internal(email, company_domains=frozenset({"company.example"})) is internal
    assert not _is_internal(email)
    assert _is_internal(email.model_copy(update={"subject": INTERNAL_SUBJECT_PREFIX + " review"}))


def test_company_domains_default_off() -> None:
    assert GmailSettings().company_domains == []


@pytest.mark.parametrize("account_scoped", [False, True])
def test_internal_ingest_skips_budget_and_request_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, account_scoped: bool
) -> None:
    from tests.unit.test_live_session_account import _account

    settings = _operations(_base_settings(tmp_path), since=SEED)
    settings.gmail.company_domains = [" COMPANY.EXAMPLE "]
    settings.gmail.test_address = "desk@gmail.com"
    bodies = {}
    for mid, sender in [
        ("internal", "Colleague <ops@company.example>"),
        ("external", "Client <client@gmail.com>"),
    ]:
        msg = dated(mid, "Mon, 24 Aug 2026 09:00:00 +0000", f"<{mid}@example.test>")
        for header in msg["payload"]["headers"]:
            if header["name"] == "From":
                header["value"] = sender
        bodies[f"messages/{mid}"] = msg
    transport = PagingTransport([(["external", "internal"], None)], bodies)
    settings.gmail.fetch_cap = 1

    def build_source(settings: Any, **kwargs: Any) -> GmailEmailSource:
        return GmailEmailSource(
            transport,
            mailbox_address=MAILBOX,
            max_results=kwargs["max_results"],
            is_internal=kwargs["is_internal"],
        )

    monkeypatch.setattr(bootstrap, "build_gmail_email_source", build_source)
    extractor = AlwaysExtractor(INCOMPLETE)
    sink = CollectingEmailSink()
    session = LiveSession(
        settings,
        account=_account() if account_scoped else None,
        sink=sink,
        extractor=extractor,
        durable=InMemoryStore(),
        clock=FixedClock(datetime(2026, 8, 28, tzinfo=UTC)),
    )
    session.poll()
    assert len(extractor.calls) == 1
    assert len(session.requests) == 1
    assert next(iter(session.requests.values())).enquiry.message_id == "<external@example.test>"
    assert sink.sent == []
    assert session.demonstration.last_poll_watermark > SEED


def test_company_domains_load_from_explicit_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from translog_quote.config import Settings

    monkeypatch.setenv("TRANSLOG_GMAIL__COMPANY_DOMAINS", '["company.example"]')
    monkeypatch.setenv("TRANSLOG_GMAIL__TEST_ADDRESS", "desk@gmail.com")
    settings = Settings(_env_file=None)
    assert settings.gmail.company_domains == ["company.example"]


def test_injected_source_also_drops_internal_mail(tmp_path: Path) -> None:
    from tests.unit.test_gmail_thread import StubSource

    settings = _operations(_base_settings(tmp_path), since=SEED)
    settings.gmail.company_domains = ["company.example"]
    internal = RawEmail(
        message_id="<internal@example.test>",
        from_address="ops@company.example",
        subject="RFQ BOM-SIN",
        body_text="100 kg",
        received_at=SEED,
    )
    external = internal.model_copy(
        update={"message_id": "<external@example.test>", "from_address": "client@gmail.com"}
    )
    extractor = AlwaysExtractor(INCOMPLETE)
    session = LiveSession(
        settings,
        source=StubSource(internal, external),
        sink=CollectingEmailSink(),
        extractor=extractor,
        durable=InMemoryStore(),
        clock=FixedClock(SEED),
    )
    session.poll()
    assert session.skipped_internal == 1
    assert len(extractor.calls) == 1
    assert len(session.requests) == 1
    assert next(iter(session.requests.values())).enquiry == external

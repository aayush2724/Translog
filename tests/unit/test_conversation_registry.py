"""§7.1 / Q6: the identity and alias registry file (synthetic data only)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from translog_quote import bootstrap
from translog_quote.domain.conversation.observation import Role
from translog_quote.domain.conversation.registry import parse_registry
from translog_quote.domain.conversation.roles import IdentityRegistry, MessageFacts, assign_role

EXAMPLE = Path(__file__).resolve().parents[2] / "deploy" / "conversation-registry.example.json"


def test_the_example_file_parses() -> None:
    registry = bootstrap.load_conversation_registry(EXAMPLE)
    assert registry.employees["ops.desk@forwarder.example"] == "forwarder.example"
    assert registry.organisation_of("Logistics@ACME.example") == "acme-imports"
    assert registry.organisation_of("anyone@acme-group.example") == "acme-imports"
    assert registry.organisation_of("someone@else.example") is None


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"unknown_key": 1}, "typo"),
        ({"schema_version": 2}, "future schema"),
        ({"employees": {"not-an-address": "forwarder.example"}}, "bad employee"),
        ({"automated_senders": ["no at sign"]}, "bad automated"),
        ({"organisations": {"a": ["x@one.example"], "b": ["x@one.example"]}}, "two orgs"),
        ({"organisations": {"a": ["pricing@forwarder.example"]}}, "ours as alias"),
        ({"organisations": {"a": ["@forwarder.example"]}}, "our domain as alias"),
        ({"automated_senders": ["pricing@forwarder.example"]}, "employee and automated"),
    ],
)
def test_a_malformed_registry_is_refused(change: dict[str, object], why: str) -> None:
    data = json.loads(EXAMPLE.read_text())
    data.update(change)
    with pytest.raises(ValidationError):
        parse_registry(json.dumps(data))


def test_an_alias_of_the_clients_organisation_is_the_customer() -> None:
    registry = parse_registry(EXAMPLE.read_text())
    colleague = MessageFacts(sender="Logistics <logistics@acme.example>")
    assert assign_role(colleague, registry, enquiry_client="buyer@acme.example") is Role.CUSTOMER
    # Without the registry the same message is an unknown third party.
    assert (
        assign_role(colleague, IdentityRegistry(), enquiry_client="buyer@acme.example")
        is Role.UNKNOWN
    )
    # Another organisation is never the customer through an alias.
    agent = MessageFacts(sender="ops@agent-one.example")
    assert assign_role(agent, registry, enquiry_client="buyer@acme.example") is Role.UNKNOWN


def test_reviewed_automated_senders_include_whole_domains() -> None:
    registry = parse_registry(EXAMPLE.read_text())
    for sender in ("noreply@carrier-tracking.example", "status@notifications.airline.example"):
        assert (
            assign_role(MessageFacts(sender=sender), registry, enquiry_client="buyer@acme.example")
            is Role.AUTOMATED
        )


def test_the_registry_is_merged_into_the_analyzer_identities() -> None:
    from tests.unit.test_conversation_engine import Source, _store

    analyzer = bootstrap.build_conversation_analyzer(
        store=_store(),
        source=Source(),
        clock=bootstrap.build_system_clock(),
        mode="shadow",
        employees={"extra@forwarder.example": "forwarder.example"},
        registry=parse_registry(EXAMPLE.read_text()),
    )
    merged = analyzer._reconstructor._registry
    assert set(merged.employees) >= {"extra@forwarder.example", "pricing@forwarder.example"}
    assert merged.aliases["buyer@acme.example"] == "acme-imports"


def test_mode_off_never_reads_the_registry_file(tmp_path: Path) -> None:
    from tests.unit.test_conversation_live import _engine_on, _session
    from tests.unit.test_live_browser_bridge import _settings

    from translog_quote.adapters.email import CollectingEmailSink
    from translog_quote.adapters.store import InMemoryStore
    from translog_quote.config import WebCargoMode

    missing = tmp_path / "absent.json"

    def with_registry(settings: object) -> object:
        conversation = settings.conversation.model_copy(update={"registry_path": missing})  # type: ignore[attr-defined]
        return settings.model_copy(update={"conversation": conversation})  # type: ignore[attr-defined]

    off = _session(
        with_registry(_settings(WebCargoMode.MOCK)), InMemoryStore(), CollectingEmailSink()
    )  # type: ignore[arg-type]
    assert off._engine is None  # the absent file was never opened
    # With the engine on, a missing registry stops the start instead of
    # running with identities nobody configured.
    on_settings = with_registry(_engine_on(_settings(WebCargoMode.MOCK)))
    with pytest.raises(FileNotFoundError):
        bootstrap.load_conversation_registry(on_settings.conversation.registry_path)  # type: ignore[attr-defined]

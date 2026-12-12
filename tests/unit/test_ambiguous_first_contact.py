"""A first contact whose every detail is ambiguous is kept for a person, never counted.

It may be a real enquiry the model could not read with confidence, so it must not vanish.
It is listed for confirmation like an attachment-only message, creates no shipment facts,
prices and sends nothing, and does not raise Received until a person confirms it.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from tests.unit.test_active_exit_paths import StubSource, _live
from tests.unit.test_end_to_end_regressions import TODAY, _email
from tests.unit.test_live_browser_bridge import QueueSpy, _forbid_demo_provider, _install_queue
from tests.unit.test_reply_gate_and_extraction_isolation import ProviderExtractor, _ops_browser

from translog_quote.adapters.store import InMemoryStore
from translog_quote.domain.extraction import ExtractedValue, ExtractionResult
from translog_quote.interface.web import live_serialize

ENQUIRY = _email("<amb@c.example>", "Rate request", "enquiry", TODAY - timedelta(hours=2))


def _desk(result: ExtractionResult) -> tuple[Any, Any]:
    spy = QueueSpy()
    session, sink = _live(
        _ops_browser(),
        InMemoryStore(),
        source=StubSource(ENQUIRY),
        extractor=ProviderExtractor({"enquiry": result}),
    )
    session.poll()
    return live_serialize.snapshot(session, now=TODAY), (sink, spy)


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_queue(monkeypatch, QueueSpy())
    _forbid_demo_provider(monkeypatch)


def test_ambiguous_only_is_kept_for_a_person_and_not_counted() -> None:
    result = ExtractionResult(weight_kg=ExtractedValue[float].ambiguous(note="500 or 600 kg"))
    snap, (sink, _) = _desk(result)
    [row] = snap["requests"]
    assert row["status"]["state"] == "manual_review"
    assert row["uncertain"] is True and row["counted"] is False
    assert any("requires review" in n for n in row["manual_review_notes"])
    assert snap["counts"]["received"] == 0, "unverified mail is never counted automatically"
    assert row["shipment_fields"] == 0, "no shipment facts are invented from it"
    assert not sink.sent, "nothing is sent"


def test_a_message_with_nothing_stated_is_still_ignored() -> None:
    snap, _ = _desk(ExtractionResult())
    assert snap["requests"] == [] and snap["counts"]["received"] == 0


def test_stated_content_beside_an_ambiguous_field_follows_the_normal_path() -> None:
    result = ExtractionResult(
        pcs=ExtractedValue[int].stated(3),
        weight_kg=ExtractedValue[float].ambiguous(note="500 or 600 kg"),
    )
    snap, _ = _desk(result)
    [row] = snap["requests"]
    assert row["status"]["state"] == "needs_info" and row["counted"] is True
    assert snap["counts"]["received"] == 1

"""Seed an actual Redis DraftSnapshot through the production LiveSession code."""

from __future__ import annotations

import sys
from datetime import UTC, datetime

from translog_quote import bootstrap
from translog_quote.config import load_settings
from translog_quote.domain.email import RawEmail
from translog_quote.domain.extraction import ExtractedValue, ExtractionResult
from translog_quote.domain.shipment import CargoDimensions
from translog_quote.interface.jobs.automation import AutomationStatus
from translog_quote.interface.web.live_session import LiveSession


class OneEmail:
    def fetch_new(self, *, since: object = None) -> tuple[RawEmail, ...]:
        del since
        return (
            RawEmail(
                message_id="<synthetic-container-draft@translog.invalid>",
                from_address="synthetic-client@translog.invalid",
                subject="Synthetic air freight enquiry",
                body_text="Mumbai to Paris, 400 kg, 20 x 30 x 40 cm, general cargo",
                received_at=datetime.now(UTC),
            ),
        )


class MissingShipmentFields:
    def extract_shipment(
        self,
        _text: str,
        *,
        asked_about: tuple[str, ...] = (),
        subject: str | None = None,
    ) -> ExtractionResult:
        del asked_about, subject
        return ExtractionResult(
            origin=ExtractedValue[str].stated("Mumbai"),
            destination=ExtractedValue[str].stated("Paris"),
            weight_kg=ExtractedValue[float].stated(400.0),
            dimensions_in=ExtractedValue[CargoDimensions].stated(
                CargoDimensions(length=40, width=30, height=20)
            ),
            cargo_type=ExtractedValue[str].stated("general cargo"),
        )


class RunningAutomation:
    def status(self) -> AutomationStatus:
        return AutomationStatus.running()

    def history(self, *, limit: int = 20) -> list[object]:
        del limit
        return []


def main() -> None:
    if len(sys.argv) != 1:
        raise SystemExit("usage: seed_synthetic_draft.py")
    settings = load_settings()
    if settings.gmail.send_enabled:
        raise SystemExit("refusing to seed with outbound sending enabled")
    session = LiveSession(
        settings,
        source=OneEmail(),  # type: ignore[arg-type]
        extractor=MissingShipmentFields(),  # type: ignore[arg-type]
        automation=RunningAutomation(),  # type: ignore[arg-type]
    )
    session.poll()
    request = next(iter(session.requests.values()))
    if not request.awaiting_clarification_approval:
        raise SystemExit("synthetic enquiry did not create a pending clarification draft")
    durable = bootstrap.build_persistent_store(settings)
    drafts = durable.all_drafts()
    if len(drafts) != 1 or drafts[0].request.request_id != request.request_id:
        raise SystemExit("DraftSnapshot was not durably written to isolated Redis")
    print(f"Persisted one synthetic pending draft: {request.request_id}")
    print(f"PENDING_DRAFT_REQUEST_ID={request.request_id}")


if __name__ == "__main__":
    main()

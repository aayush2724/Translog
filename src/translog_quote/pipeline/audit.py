"""The audit trail's vocabulary.

Distinct from the application log, and conflating the two is a mistake worth
naming. The application log is developer diagnostics — freeform and discardable.
The audit trail is append-only evidence that the workflow ran as designed, and it
is a deliverable of the demo: it is how a stakeholder verifies the AI did not
decide anything it was not supposed to.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict


class AuditEventType(StrEnum):
    REQUEST_RECONCILED = "request_reconciled"
    EMAIL_RECEIVED = "email_received"
    EXTRACTION_CALLED = "extraction_called"
    SHIP_DATE_YEAR_RESOLVED = "ship_date_year_resolved"
    EXTRACTION_UNAVAILABLE = "extraction_unavailable"
    OUTBOUND_UNAVAILABLE = "outbound_unavailable"
    SHIP_DATE_IN_PAST = "ship_date_in_past"
    MANUAL_REVIEW_RESOLVED = "manual_review_resolved"
    MANUAL_REPLY_DETECTED = "manual_reply_detected"
    REPLY_NOT_ACCEPTED = "reply_not_accepted"
    RECORD_MERGED = "record_merged"
    VALIDATED = "validated"
    CLARIFICATION_DRAFTED = "clarification_drafted"
    CLARIFICATION_APPROVED = "clarification_approved"
    CLARIFICATION_EDITED = "clarification_edited"
    CLARIFICATION_CLOSED = "clarification_closed"
    CLARIFICATION_SENT = "clarification_sent"
    CLARIFICATION_FOLLOWUP_SENT = "clarification_followup_sent"
    FAILURE_NOTICE_SENT = "failure_notice_sent"
    LOCATION_UNRESOLVED = "location_unresolved"
    CONFLICT_DETECTED = "conflict_detected"
    MSDS_UNAVAILABLE = "msds_unavailable"
    RATES_FETCHED = "rates_fetched"
    RATES_NORMALIZED = "rates_normalized"
    RATES_FILTERED = "rates_filtered"
    GOODS_TYPE_DECIDED = "goods_type_decided"
    RATE_SELECTED = "rate_selected"
    RATE_OPTION_CHOSEN = "rate_option_chosen"
    QUOTATION_NOTE = "quotation_note"
    QUOTATION_EDITED = "quotation_edited"
    NO_RATES_NOTICE_SENT = "no_rates_notice_sent"
    APPROVAL_REQUESTED = "approval_requested"
    APPROVAL_DECIDED = "approval_decided"
    QUOTATION_SENT = "quotation_sent"
    CLIENT_RESPONDED = "client_responded"
    MANUAL_REVIEW_ESCALATED = "manual_review_escalated"
    # A message whose headers place it in more than one known request: kept, never
    # merged into a guess. Held when it is durably recorded; resolved or reopened
    # only by a named person.
    AMBIGUOUS_MESSAGE_HELD = "ambiguous_message_held"
    AMBIGUOUS_MESSAGE_RESOLVED = "ambiguous_message_resolved"
    AMBIGUOUS_MESSAGE_REOPENED = "ambiguous_message_reopened"
    AMBIGUOUS_MESSAGE_ESCALATED = "ambiguous_message_escalated"
    MANUAL_EMAIL_SENT = "manual_email_sent"
    STATE_CHANGED = "state_changed"
    RATE_SEARCH_RERUN_AFTER_RESTART = "rate_search_rerun_after_restart"
    FAILED = "failed"
    # Desk-wide, not per request: an operator paused or resumed ALL automated
    # processing. Recorded against the system request id (see
    # ``interface.jobs.automation.SYSTEM_REQUEST_ID``) in the shared pause
    # audit, with who, when and why.
    AUTOMATION_PAUSED = "automation_paused"
    AUTOMATION_RESUMED = "automation_resumed"
    # The admin console: a secret rotation. Desk-wide, recorded in the admin
    # audit against the same system request id (who and which, never the value).
    ADMIN_SECRET_ROTATED = "admin_secret_rotated"
    # Hosted Gmail onboarding: desk-wide, recorded in the admin audit against the
    # system request id. The detail names the slot and the outcome kind, never a
    # token, a link or an address.
    ONBOARD_INVITED = "onboard_invited"
    ONBOARD_CONNECTED = "onboard_connected"
    ONBOARD_DENIED = "onboard_denied"
    ONBOARD_EXPIRED = "onboard_expired"
    MAILBOX_RECONNECT_REQUIRED = "mailbox_reconnect_required"
    MAILBOX_DISCONNECTED = "mailbox_disconnected"
    MAILBOX_DISABLED = "mailbox_disabled"
    MAILBOX_ENABLED = "mailbox_enabled"


class AuditEvent(BaseModel):
    """One entry. Append-only; entries are never edited or removed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: str
    event: AuditEventType
    at: datetime
    detail: dict[str, Any] = {}


class AuditSink(Protocol):
    def record(self, event: AuditEvent) -> None: ...

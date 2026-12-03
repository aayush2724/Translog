"""The approval envelope and its restart snapshot."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict

from translog_quote.domain.clarification.model import ClarificationMessage
from translog_quote.domain.conversation import Thread
from translog_quote.domain.email import RawEmail
from translog_quote.domain.workflow import QuotationRequest, RequestState


class PendingDraft(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message: ClarificationMessage
    to_address: str
    subject: str
    in_reply_to: str


class DraftSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    request: QuotationRequest
    thread: Thread | None
    draft: PendingDraft
    round_number: int
    subject: str
    enquiry: RawEmail | None = None
    checkpoint_at: datetime | None = None
    previous_state: RequestState | None = None
    previous_message_ids: tuple[str, ...] = ()

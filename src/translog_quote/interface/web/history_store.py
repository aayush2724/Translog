"""Read-only dashboard repository. No StorePort, queue or credential access.

Only explicitly configured keys are read. In particular this reader never scans
Redis or discovers mailbox ownership from a key prefix. Missing/corrupt evidence
is reported separately from an empty collection; reads never repair records.
Like redis_state, this interface projection joins pipeline audit and dashboard
watermarks with domain records; it is not a general-purpose StorePort adapter.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, model_validator

from translog_quote.domain.clarification.pending import DraftSnapshot
from translog_quote.domain.conversation import Thread
from translog_quote.domain.workflow import QuotationRequest
from translog_quote.interface.jobs.automation import (
    AUTOMATION_PAUSE_KEY,
    AutomationStatus,
    PauseRecord,
)
from translog_quote.interface.web.demonstration import Demonstration
from translog_quote.pipeline.audit import AuditEvent

if TYPE_CHECKING:
    from datetime import datetime


Collection = Literal["requests", "threads", "audit", "watermark", "clarification-drafts"]
KEY_TYPES = {
    "requests": "hash",
    "threads": "hash",
    "audit": "list",
    "watermark": "string",
    "clarification-drafts": "hash",
    "clarification-claims": "hash",
}


class HistoryMailbox(BaseModel):
    """Owner-supplied mapping, verified against the durable-state inventory.

    The Gmail address is identity metadata, never an OAuth credential. Hosted
    namespace validation mirrors ResolvedGmailAccount.state_id, but does not
    discover a mapping: both the exact namespace AND address must be supplied.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    slot: str
    roster_slot: str
    address: str
    namespace: str
    kind: Literal["hosted", "file"] = "hosted"
    required: tuple[Collection, ...] = ("requests", "threads", "audit", "watermark")

    @model_validator(mode="after")
    def exact_mapping(self) -> HistoryMailbox:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", self.slot):
            raise ValueError("invalid historical mailbox slot")
        if self.roster_slot != (f"account-{self.slot}" if self.kind == "hosted" else self.slot):
            raise ValueError("historical roster alias must be explicit and canonical")
        address = self.address.strip().lower()
        if address != self.address or address.count("@") != 1:
            raise ValueError("historical address must be a normalized mailbox address")
        digest = hashlib.sha256(address.encode()).hexdigest()[:12]
        expected = f"{self.slot}-{digest}" if self.kind == "hosted" else self.slot
        if self.namespace != expected:
            raise ValueError("historical namespace does not match the configured mailbox identity")
        if not self.required or len(set(self.required)) != len(self.required):
            raise ValueError("declare the nonempty set of keys present in the verified inventory")
        return self


class HistoryManifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    version: Literal[1] = 1
    mailboxes: tuple[HistoryMailbox, ...]

    @model_validator(mode="after")
    def unique_owners(self) -> HistoryManifest:
        for name in ("slot", "roster_slot", "namespace", "address"):
            values = [getattr(row, name) for row in self.mailboxes]
            if len(values) != len(set(values)):
                raise ValueError(f"duplicate historical {name}")
        if {r.slot for r in self.mailboxes} & {
            r.roster_slot for r in self.mailboxes if r.slot != r.roster_slot
        }:
            raise ValueError("ambiguous historical roster alias")
        return self


@dataclass
class MailboxHistory:
    mapping: HistoryMailbox
    requests: dict[str, QuotationRequest] = field(default_factory=dict)
    threads: dict[str, Thread] = field(default_factory=dict)
    drafts: dict[str, DraftSnapshot] = field(default_factory=dict)
    claims: frozenset[str] = frozenset()
    events: list[AuditEvent] = field(default_factory=list)
    demonstration: Demonstration = field(default_factory=Demonstration)
    counts: dict[str, int] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    available: bool = False


def _text(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def _timestamps(*values: datetime | None) -> None:
    # A timezone cannot be reconstructed without inventing evidence. Refuse an
    # ambiguous timestamp rather than treating a naive time as server-local.
    if any(value is not None and value.utcoffset() is None for value in values):
        raise ValueError("historical timestamp has no recorded timezone")


class RedisHistoryReader:
    """An intentionally narrow adapter: TYPE, GET, HGETALL and LRANGE only.

    The injected client may use read-only Redis credentials. No pipeline/MULTI,
    scripts, TTL changes, locks, stores with write methods, or RQ dependencies.
    Errors expose collection names, never raw payloads or exception messages.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    def automation_status(self) -> AutomationStatus:
        try:
            raw = self._client.get(AUTOMATION_PAUSE_KEY)
            return (
                AutomationStatus.paused_by(PauseRecord.model_validate_json(raw))
                if raw is not None
                else AutomationStatus.running()
            )
        except Exception:  # noqa: BLE001 - fail closed, sanitize provider diagnostics
            return AutomationStatus.unknown("historical pause record unavailable")

    def read(self, mapping: HistoryMailbox) -> MailboxHistory:
        result = MailboxHistory(mapping)
        for name, expected_type in KEY_TYPES.items():
            key = f"translog:store:{mapping.namespace}:{name}"
            try:
                actual = _text(self._client.type(key))
                if actual == "none":
                    if name in mapping.required:
                        result.problems.append(f"{name}: missing inventory key")
                    continue
                if actual != expected_type:
                    result.problems.append(f"{name}: unexpected key type")
                    continue
                if actual == "hash":
                    rows = self._client.hgetall(key)
                    result.counts[name] = len(rows)
                    for field_id, raw in rows.items():
                        try:
                            identity = _text(field_id)
                            if name == "requests":
                                request = QuotationRequest.model_validate_json(raw)
                                _timestamps(
                                    request.settled_at,
                                    request.resolved_at,
                                    request.failure_notice_sent_at,
                                    request.clarification_followup_sent_at,
                                )
                                if (
                                    request.request_id != identity
                                    or request.record.request_id != identity
                                ):
                                    raise ValueError("request hash identity mismatch")
                                result.requests[identity] = request
                            elif name == "threads":
                                thread = Thread.model_validate_json(raw)
                                if thread.request_id != identity:
                                    raise ValueError("thread hash identity mismatch")
                                result.threads[identity] = thread
                            elif name == "clarification-drafts":
                                draft = DraftSnapshot.model_validate_json(raw)
                                _timestamps(
                                    draft.checkpoint_at,
                                    draft.enquiry.received_at if draft.enquiry else None,
                                )
                                if (
                                    draft.request.request_id != identity
                                    or draft.draft.message.request_id != identity
                                ):
                                    raise ValueError("draft hash identity mismatch")
                                result.drafts[identity] = draft
                            else:
                                result.claims = result.claims | {identity}
                        except (ValueError, TypeError, UnicodeError):
                            result.problems.append(f"{name}: malformed record")
                elif name == "audit":
                    rows = self._client.lrange(key, 0, -1)
                    result.counts[name] = len(rows)
                    for raw in rows:
                        try:
                            event = AuditEvent.model_validate_json(raw)
                            _timestamps(event.at)
                            result.events.append(event)
                        except (ValueError, TypeError):
                            result.problems.append("audit: malformed record")
                else:
                    raw = self._client.get(key)
                    result.demonstration = Demonstration.model_validate_json(raw)
                    _timestamps(
                        result.demonstration.started_at, result.demonstration.last_poll_watermark
                    )
                    result.counts[name] = 1
            except Exception:  # noqa: BLE001 - one namespace cannot hide all other histories
                result.problems.append(f"{name}: read unavailable")
        # Required keys disappearing must never masquerade as an empty mailbox.
        result.available = all(name in result.counts for name in mapping.required)
        return result

    def close(self) -> None:
        self._client.close()

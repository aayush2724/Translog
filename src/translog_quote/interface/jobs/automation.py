"""The system-wide automation pause, shared by every web instance and the worker.

Until this existed, the only way to stop the desk doing things on its own was
to take a process down: the web kept polling the mailbox, extracting, drafting,
enqueueing searches and sending the automatic client notices for as long as it
ran, and the worker kept draining the queue. An operator who saw something
wrong had no button. This is that button, and its two rules are the whole
design:

- **One flag, in shared state.** The pause is a single record — who, when,
  why — in the store every process already shares (Redis in production, the
  state directory for a local or demo run), never a process-local boolean. Each
  web instance reads it at the top of every poll and the worker reads it
  between jobs, so all of them agree within one interval of each other.
- **Unknown means paused.** A read that fails, or a flag that exists but cannot
  be parsed, is reported as ``unknown`` and treated exactly like ``paused``:
  nothing automated starts until the state can actually be read. A broker blip
  can therefore hold the desk for a moment; it can never let it run blind.

What a pause stops is *automation*: reading new mail, extraction, drafting,
the follow-up sweep, queueing rate searches, applying their results and the
automatic client notices that follow. What it deliberately leaves alone is a
person's own named action on an open case — approving or closing a draft,
deciding a quotation, picking a goods type, writing to a client from a manual
review, marking it resolved — because those are the operator doing the work
by hand, which is the point of pausing. The approval gate before any
quotation is unchanged either way.

Every pause and resume is an :class:`AuditEvent` (``AUTOMATION_PAUSED`` /
``AUTOMATION_RESUMED``) appended to a shared, append-only audit beside the
flag, carrying the operator's name and the reason, so the record says who
stopped the desk and who started it again.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict

from translog_quote.errors import AutomationStateUnavailable
from translog_quote.interface.jobs.retry import with_retry
from translog_quote.observability import get_logger
from translog_quote.pipeline.audit import AuditEvent, AuditEventType

if TYPE_CHECKING:
    from pathlib import Path

    from translog_quote.config import Settings

_log = get_logger("interface.jobs.automation")

#: The pause flag. Present (a `PauseRecord` as JSON) = paused; absent =
#: running. Beside the other desk-wide keys (`translog:rate-search:*`), and
#: deliberately WITHOUT a TTL: a pause ends when a person resumes it, never by
#: itself.
AUTOMATION_PAUSE_KEY = "translog:automation:paused"  # noqa: S105 - key name, not a secret

#: The append-only pause/resume audit: RPUSH of `AuditEvent` JSON, the same
#: shape and the same discipline as the per-account audit lists.
AUTOMATION_AUDIT_KEY = "translog:automation:audit"  # noqa: S105 - key name, not a secret

#: The filesystem equivalents, rooted in ``demo.state_dir`` beside the durable
#: store, the demonstration file and ``audit.jsonl``. Desk-wide, so never
#: per account.
AUTOMATION_FILE = "automation-pause.json"
AUTOMATION_AUDIT_FILE = "automation-audit.jsonl"

#: The request id desk-wide events carry. The audit vocabulary is per request;
#: a pause belongs to no request, so it names the desk itself.
SYSTEM_REQUEST_ID = "desk"

#: A pause reason is a short line for the record, not a document.
REASON_MAX_CHARS = 500

#: How many past pause/resume events a history read returns by default.
HISTORY_LIMIT = 20


class PauseRecord(BaseModel):
    """Who paused automation, when, and why. The value stored under the flag."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    by: str
    at: datetime
    reason: str = ""


AutomationState = Literal["running", "paused", "unknown"]


class AutomationStatus(BaseModel):
    """What the shared flag says right now, as every process should read it.

    ``running`` is the only state in which automation may act. ``paused``
    carries the record. ``unknown`` means the flag could not be read (or not
    parsed); ``problem`` names the class of failure — never provider detail —
    and automation is held exactly as if paused.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: AutomationState
    pause: PauseRecord | None = None
    problem: str | None = None

    @property
    def allows_automation(self) -> bool:
        """True only for a flag that was read and says running. Unknown holds."""
        return self.state == "running"

    @classmethod
    def running(cls) -> AutomationStatus:
        return cls(state="running")

    @classmethod
    def paused_by(cls, record: PauseRecord) -> AutomationStatus:
        return cls(state="paused", pause=record)

    @classmethod
    def unknown(cls, problem: str) -> AutomationStatus:
        return cls(state="unknown", problem=problem)

    def describe(self) -> str:
        """One sentence for a log line or a refusal, written for a person."""
        if self.state == "running":
            return "automation is running"
        if self.pause is not None:
            why = f": {self.pause.reason}" if self.pause.reason else ""
            return (
                f"automation is paused by {self.pause.by} since "
                f"{self.pause.at.isoformat(timespec='minutes')}{why}"
            )
        return (
            "the automation pause state could not be read "
            f"({self.problem or 'unknown problem'}); automation is held until it can be"
        )


class AutomationControl(Protocol):
    """The shared pause flag, as the web session, the queue and the worker use it.

    ``status`` never raises: a failed read is an ``unknown`` status, which holds
    automation. ``pause`` and ``resume`` raise ``AutomationStateUnavailable``
    when the write fails, because a pause that was not recorded must be told to
    the person who asked for it.
    """

    def status(self) -> AutomationStatus: ...

    def pause(self, *, by: str, reason: str, at: datetime) -> AutomationStatus: ...

    def resume(self, *, by: str, at: datetime) -> AutomationStatus: ...

    def history(self, *, limit: int = HISTORY_LIMIT) -> list[AuditEvent]: ...


def as_text(value: Any) -> str:
    """A Redis reply as text: the client is built without ``decode_responses``,
    so values arrive as bytes (a fake may hand back ``str`` already)."""
    if isinstance(value, bytes | bytearray):
        return value.decode("utf-8", "replace")
    return str(value)


def _parse_record(raw: Any) -> AutomationStatus:
    try:
        return AutomationStatus.paused_by(PauseRecord.model_validate_json(as_text(raw)))
    except ValueError:
        # A flag that exists but cannot be read is NOT "running": somebody set
        # it. Hold, and say that it is unreadable so a person can clear it.
        return AutomationStatus.unknown("unreadable pause record")


def _pause_detail(by: str, reason: str) -> dict[str, Any]:
    return {"by": by, "reason": reason}


def _resume_detail(by: str, previous: AutomationStatus) -> dict[str, Any]:
    pause = previous.pause
    return {
        "by": by,
        "paused_by": pause.by if pause else None,
        "paused_at": pause.at.isoformat() if pause else None,
        "reason": pause.reason if pause else None,
        # A resume that cleared an unreadable flag says so, so the record
        # explains a resume with no matching pause.
        "cleared_unknown": previous.state == "unknown",
    }


def _event(event: AuditEventType, at: datetime, detail: dict[str, Any]) -> AuditEvent:
    return AuditEvent(request_id=SYSTEM_REQUEST_ID, event=event, at=at, detail=detail)


class RedisAutomationControl:
    """The flag and its audit as two Redis keys, on the queue's own connection.

    Used by the web (when its durable backend is Redis), by the enqueue path and
    by the worker — on whatever client each already holds — so there is exactly
    one place the pause lives in production.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    def status(self) -> AutomationStatus:
        # The same bounded retry the queue uses, so one transient Upstash drop
        # is absorbed rather than read as "unknown" (which would hold the desk
        # and refuse an enqueue for a blip). A persistent failure still holds.
        try:
            raw = with_retry(lambda: self._client.get(AUTOMATION_PAUSE_KEY))
        except Exception as exc:  # noqa: BLE001 - a read must never raise; it holds
            _log.warning("Automation pause flag unreadable (%s); holding automation", exc)
            return AutomationStatus.unknown(type(exc).__name__)
        if raw is None:
            return AutomationStatus.running()
        return _parse_record(raw)

    def pause(self, *, by: str, reason: str, at: datetime) -> AutomationStatus:
        """Set the flag atomically (``SET NX``): two operators pausing in the
        same instant cannot overwrite each other — the loser gets the standing
        pause back, unrecorded, and the caller sees whose it is. A flag that
        exists but cannot be read is nobody's pause and IS replaced."""
        record = PauseRecord(by=by, at=at, reason=reason)
        value = record.model_dump_json()
        try:
            if not self._client.set(AUTOMATION_PAUSE_KEY, value, nx=True):
                standing = self.status()
                if standing.state == "paused":
                    _log.warning("Automation pause by %s refused: %s", by, standing.describe())
                    return standing
                self._client.set(AUTOMATION_PAUSE_KEY, value)  # an unreadable flag, replaced
        except Exception as exc:
            raise AutomationStateUnavailable(
                "The shared automation state could not be reached; the pause was NOT "
                "recorded. Try again, or stop the processes directly."
            ) from exc
        _log.warning("Automation PAUSED by %s: %s", by, reason or "(no reason given)")
        self._record(_event(AuditEventType.AUTOMATION_PAUSED, at, _pause_detail(by, reason)))
        return AutomationStatus.paused_by(record)

    def resume(self, *, by: str, at: datetime) -> AutomationStatus:
        previous = self.status()
        try:
            self._client.delete(AUTOMATION_PAUSE_KEY)
        except Exception as exc:
            raise AutomationStateUnavailable(
                "The shared automation state could not be reached; automation is still "
                "paused. Try again."
            ) from exc
        _log.warning("Automation RESUMED by %s", by)
        self._record(_event(AuditEventType.AUTOMATION_RESUMED, at, _resume_detail(by, previous)))
        return AutomationStatus.running()

    def history(self, *, limit: int = HISTORY_LIMIT) -> list[AuditEvent]:
        try:
            entries = self._client.lrange(AUTOMATION_AUDIT_KEY, -limit, -1) or []
        except Exception as exc:  # noqa: BLE001 - history is evidence, never a gate
            _log.warning("Could not read the automation audit (%s)", exc)
            return []
        return _parse_events(entries)

    def _record(self, event: AuditEvent) -> None:
        # Like the per-account audit logs: the flag write is what matters and
        # already happened; a lost audit line is logged, never raised.
        try:
            self._client.rpush(AUTOMATION_AUDIT_KEY, event.model_dump_json())
        except Exception as exc:  # noqa: BLE001 - see above
            _log.warning("Could not append %s to the automation audit (%s)", event.event, exc)


class FileAutomationControl:
    """The flag as one small JSON file and its audit as one JSONL file.

    For the filesystem durable backend (local, demo, the test suite): the same
    semantics as the Redis control, rooted in the state directory beside the
    durable store so a restart keeps a pause in force.
    """

    def __init__(self, directory: Path) -> None:
        self._path = directory / AUTOMATION_FILE
        self._audit_path = directory / AUTOMATION_AUDIT_FILE

    @property
    def path(self) -> Path:
        return self._path

    def status(self) -> AutomationStatus:
        try:
            if not self._path.exists():
                return AutomationStatus.running()
            raw = self._path.read_text(encoding="utf-8")
        except OSError as exc:
            _log.warning("Automation pause file unreadable (%s); holding automation", exc)
            return AutomationStatus.unknown(type(exc).__name__)
        return _parse_record(raw)

    def pause(self, *, by: str, reason: str, at: datetime) -> AutomationStatus:
        """Create the file atomically (``O_EXCL``), the file-system twin of
        ``SET NX``: a standing pause is returned unrecorded; an unreadable one
        is replaced."""
        record = PauseRecord(by=by, at=at, reason=reason)
        value = record.model_dump_json(indent=2)
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            try:
                with self._path.open("x", encoding="utf-8") as stream:
                    stream.write(value)
            except FileExistsError:
                standing = self.status()
                if standing.state == "paused":
                    _log.warning("Automation pause by %s refused: %s", by, standing.describe())
                    return standing
                self._path.write_text(value, encoding="utf-8")  # an unreadable flag, replaced
        except OSError as exc:
            raise AutomationStateUnavailable(
                f"The automation pause could not be recorded at {self._path}; the pause was "
                "NOT recorded."
            ) from exc
        _log.warning("Automation PAUSED by %s: %s", by, reason or "(no reason given)")
        self._record(_event(AuditEventType.AUTOMATION_PAUSED, at, _pause_detail(by, reason)))
        return AutomationStatus.paused_by(record)

    def resume(self, *, by: str, at: datetime) -> AutomationStatus:
        previous = self.status()
        try:
            self._path.unlink(missing_ok=True)
        except OSError as exc:
            raise AutomationStateUnavailable(
                f"The automation pause at {self._path} could not be cleared; automation is "
                "still paused."
            ) from exc
        _log.warning("Automation RESUMED by %s", by)
        self._record(_event(AuditEventType.AUTOMATION_RESUMED, at, _resume_detail(by, previous)))
        return AutomationStatus.running()

    def history(self, *, limit: int = HISTORY_LIMIT) -> list[AuditEvent]:
        try:
            if not self._audit_path.exists():
                return []
            lines = self._audit_path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            _log.warning("Could not read the automation audit (%s)", exc)
            return []
        return _parse_events([line for line in lines if line.strip()][-limit:])

    def _record(self, event: AuditEvent) -> None:
        try:
            self._audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self._audit_path.open("a", encoding="utf-8") as stream:
                stream.write(event.model_dump_json() + "\n")
        except OSError as exc:  # pragma: no cover - filesystem failure
            _log.warning("Could not append %s to the automation audit (%s)", event.event, exc)


def _parse_events(entries: list[Any]) -> list[AuditEvent]:
    events: list[AuditEvent] = []
    for number, entry in enumerate(entries, start=1):
        try:
            events.append(AuditEvent.model_validate_json(as_text(entry)))
        except ValueError:
            _log.warning("Skipping unreadable automation audit entry %d", number)
    return events


def pause_reason(reason: str | None) -> str:
    """A reason as it will be recorded: trimmed, bounded, never cut silently."""
    text = (reason or "").replace("\r\n", "\n").strip()
    if len(text) > REASON_MAX_CHARS:
        raise ValueError(
            f"A pause reason can be at most {REASON_MAX_CHARS} characters; "
            f"this one is {len(text)}."
        )
    return text


def build_automation_control(settings: Settings) -> AutomationControl:
    """The shared pause flag for a web session: Redis when the durable backend
    is Redis (production — the same client the queue and the store use), else
    the state directory.

    Chosen by ``demo.durable_backend`` exactly as the store, the watermark and
    the audit log are, so the four always live together. The worker and the
    enqueue path do not come through here: they read the Redis flag on the
    queue connection they already hold, which is the production flag. A
    browser-mode web run on the *filesystem* backend (a developer's machine
    against a Redis worker) therefore shares nothing with that worker — its
    pause stops its own polling and enqueueing, and the worker honours only the
    Redis flag. Set ``durable_backend=redis``, as production does, for one flag.
    """
    from translog_quote import bootstrap

    if settings.demo.durable_backend == "redis":
        return RedisAutomationControl(bootstrap.build_redis_client(settings))
    return FileAutomationControl(settings.demo.state_dir)


def read_pause_record(raw: Any) -> PauseRecord | None:
    """Decode a stored flag value for a read-only tool (the health check);
    ``None`` when it is unreadable. Never raises."""
    try:
        return PauseRecord.model_validate_json(as_text(raw))
    except ValueError:
        return None


__all__ = [
    "AUTOMATION_AUDIT_FILE",
    "as_text",
    "AUTOMATION_AUDIT_KEY",
    "AUTOMATION_FILE",
    "AUTOMATION_PAUSE_KEY",
    "HISTORY_LIMIT",
    "REASON_MAX_CHARS",
    "SYSTEM_REQUEST_ID",
    "AutomationControl",
    "AutomationState",
    "AutomationStatus",
    "FileAutomationControl",
    "PauseRecord",
    "RedisAutomationControl",
    "build_automation_control",
    "pause_reason",
    "read_pause_record",
]

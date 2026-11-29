"""Email the approver when the browser worker stops serving rate searches.

The dashboard already *shows* "worker needs sign-in" / "worker offline", but
only to someone looking at it. On 2026-10-19 WebCargo ended the worker's login
while the desk was quiet, and nobody knew until a client's enquiry sat at
"Searching WebCargo…". This sends one plain email to the approver address so a
person can sign in within minutes, not hours.

When it sends:

- ``needs_login`` — at once: the worker parked itself and nothing will run
  until an operator signs in.
- ``offline`` — only after it has lasted ``OFFLINE_GRACE``, because every
  redeploy takes the worker away for a minute or two.
- ``online`` — never; seeing the worker back re-arms the alert.
- ``unknown`` (Redis unreadable) — never; it cannot tell what is wrong.

One email per outage, however many mailboxes the dashboard polls and across
web restarts: whoever first claims ``WORKER_ALERT_KEY`` (``SET NX``) sends.
The key lives ``ALERT_REPEAT`` so an outage nobody fixes is re-sent once a
day. Best-effort throughout: a failed send or an unreachable Redis is logged
and never raised into the mailbox poll.
"""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING, Any

from translog_quote.domain.email import OutboundMessage
from translog_quote.interface.jobs import shared_redis
from translog_quote.interface.jobs.queue import (
    WORKER_NEEDS_LOGIN,
    WORKER_OFFLINE,
    WORKER_ONLINE,
)
from translog_quote.observability import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

    from translog_quote.config import Settings
    from translog_quote.ports import EmailSink

_log = get_logger("interface.web.worker_alert")

WORKER_ALERT_KEY = "translog:rate-search:worker-alert-sent"

#: How long a worker must stay offline before the approver is told. Longer than
#: a redeploy's gap, short enough that a crashed worker is noticed quickly.
OFFLINE_GRACE = datetime.timedelta(minutes=15)

#: How long one alert covers an outage. Still down after this → sent again.
ALERT_REPEAT = datetime.timedelta(hours=24)

_RUNBOOK = "docs/railway-deployment.md, Runbooks: Session expired"


def worker_alert_message(reason: str, *, to_address: str) -> OutboundMessage:
    """The alert, plain text. Internal only: it goes to the approver address."""
    if reason == WORKER_NEEDS_LOGIN:
        subject = "Translog: the WebCargo worker needs a sign-in"
        what = (
            "The rate-search worker has stopped because WebCargo signed it out.\n"
            "No rate search will run until someone signs in again. New enquiries\n"
            'wait at "Searching WebCargo…" and run as soon as it is back.'
        )
        fix = f"To fix it, run the worker's login mode and sign in to WebCargo\n({_RUNBOOK})."
    else:
        minutes = int(OFFLINE_GRACE.total_seconds() // 60)
        subject = "Translog: the WebCargo worker is offline"
        what = (
            f"The rate-search worker has not been running for over {minutes} minutes.\n"
            "No rate search will run until it is back. New enquiries wait at\n"
            '"Searching WebCargo…".'
        )
        fix = "Check the translog-worker service and its latest deploy logs on Railway."
    body = (
        f"{what}\n\n{fix}\n\n"
        "You will not get this email again for the same outage unless it is\n"
        "still unresolved tomorrow.\n\n"
        "— Translog quotation desk (automatic message)\n"
    )
    return OutboundMessage(to_address=to_address, subject=subject, body_text=body)


class WorkerAlert:
    """Watches the worker status each poll and emails the approver once per outage."""

    def __init__(
        self,
        *,
        settings: Settings,
        sink: EmailSink,
        approver_address: str,
        redis_factory: Callable[[Settings], Any] = shared_redis,
    ) -> None:
        self._settings = settings
        self._sink = sink
        self._approver = approver_address
        self._redis_factory = redis_factory
        self._offline_since: datetime.datetime | None = None
        self._last_status: str | None = None

    def observe(self, status: str, now: datetime.datetime) -> bool:
        """Note this poll's worker status. Returns whether an alert was sent."""
        from translog_quote.pipeline.outbound import DisabledEmailSink

        if isinstance(self._sink, DisabledEmailSink):
            return False
        previous, self._last_status = self._last_status, status
        if status == WORKER_ONLINE:
            self._offline_since = None
            if previous != WORKER_ONLINE:
                self._rearm()
            return False
        if status == WORKER_NEEDS_LOGIN:
            return self._send_once(WORKER_NEEDS_LOGIN)
        if status == WORKER_OFFLINE:
            if self._offline_since is None:
                self._offline_since = now
            if now - self._offline_since >= OFFLINE_GRACE:
                return self._send_once(WORKER_OFFLINE)
        return False

    def _rearm(self) -> None:
        """The worker is back: the next outage is a new one and gets its email."""
        try:
            self._redis_factory(self._settings).delete(WORKER_ALERT_KEY)
        except Exception as exc:  # noqa: BLE001 - never raise into the poll
            _log.warning("Could not re-arm the worker alert: %s", exc)

    def _send_once(self, reason: str) -> bool:
        if not self._approver:
            return False
        try:
            claimed = self._redis_factory(self._settings).set(
                WORKER_ALERT_KEY, reason, nx=True, ex=int(ALERT_REPEAT.total_seconds())
            )
        except Exception as exc:  # noqa: BLE001 - no dedupe → no send, never spam
            _log.warning("Worker alert not sent; Redis unavailable: %s", exc)
            return False
        if not claimed:
            return False  # already sent for this outage (here or by another mailbox)
        try:
            self._sink.send(worker_alert_message(reason, to_address=self._approver))
        except Exception as exc:  # noqa: BLE001 - release the claim so a later poll retries
            _log.warning("Worker alert could not be sent (%s); will retry", exc)
            self._rearm()
            return False
        _log.warning("Worker %s: alert emailed to the approver", reason)
        return True

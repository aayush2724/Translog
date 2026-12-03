"""The worker-side job function RQ executes, one search per invocation.

The domain boundary, kept: the provider supplies candidates and decides
nothing. `filter_rates` and `select_rate` run *here*, in the worker's
application layer, so eligibility and fastest-transit selection stay
deterministic domain code no matter which adapter produced the rates.

The provider is installed once by the worker entrypoint and reused for every
job — that is the persistent-session requirement travelling through the code:
`set_provider` is called at startup, never per job.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from translog_quote.domain.rates import FASTEST_ELIGIBLE, filter_rates, select_rate
from translog_quote.interface.jobs import RateSearchJobRequest, RateSearchJobResult

if TYPE_CHECKING:
    from translog_quote.ports import RateSearchPort

_provider: RateSearchPort | None = None

#: Every keep-alive job id starts with this, so the worker can tell one from a
#: client's search (a keep-alive that meets a login page is never requeued).
KEEPALIVE_JOB_PREFIX = "webcargo-keepalive-"

#: When this worker last finished using the browser session (a search or a
#: keep-alive), on the monotonic clock. Written on the job thread, read by the
#: keep-alive scheduler's thread; a float assignment, so no lock is needed.
_last_activity: float = time.monotonic()


def last_activity() -> float:
    """When the browser session was last used, on `time.monotonic()`."""
    return _last_activity


def _touch() -> None:
    global _last_activity  # noqa: PLW0603 - the worker process's one activity clock
    _last_activity = time.monotonic()


def set_provider(provider: RateSearchPort | None) -> None:
    """Install the provider every job on this worker uses.

    Called once by the worker entrypoint after it builds the (persistent)
    provider, and with ``None`` on shutdown. Jobs never build a browser.
    """
    global _provider  # noqa: PLW0603 - the worker process's one shared provider
    _provider = provider


def _resolve_provider() -> RateSearchPort:
    if _provider is not None:
        return _provider

    # A job executed outside our entrypoint (a bare `rq worker`, a test)
    # still gets the *configured* provider — and browser mode still routes
    # through the one builder allowed to construct it, which today refuses
    # until the extraction layer exists.
    from translog_quote import bootstrap
    from translog_quote.config import WebCargoMode

    settings = bootstrap.load_settings()
    if settings.webcargo.mode is WebCargoMode.BROWSER:
        return bootstrap.build_browser_rate_provider(settings)
    return bootstrap.build_rate_provider(settings)


def run_rate_search(payload: dict[str, Any]) -> dict[str, Any]:
    """One queued search: validate, search, filter, select, serialise.

    The return value is what RQ stores and what
    `GET /api/rate-search/{job_id}` hands back — the full accountability
    trail, not just a winner.
    """
    from pydantic import ValidationError

    try:
        request = RateSearchJobRequest.model_validate(payload)
    except ValidationError as exc:
        # Mixed-version guard: a job enqueued before the goods-type update, now
        # read by the new worker. If the ONLY problem is the missing goods_type
        # (an otherwise-valid old-format payload), fail with a plain message —
        # not a raw "field required". It is superseded automatically: after
        # deploy the dashboard re-enqueues each request under a new idempotency
        # key (goods_type changes the digest), so this orphaned job expires. A
        # genuinely malformed payload still raises ValidationError. See the
        # deploy-order runbook.
        errors = exc.errors()
        only_goods_type_missing = len(errors) == 1 and (
            errors[0].get("loc") == ("goods_type",) and errors[0].get("type") == "missing"
        )
        if only_goods_type_missing:
            from translog_quote.errors import PermanentFailure

            raise PermanentFailure(
                "This rate search was queued before the goods-type update and cannot "
                "run; it will be re-submitted automatically."
            ) from exc
        raise
    provider = _resolve_provider()

    query = request.to_query()
    try:
        result = provider.search(query)
    finally:
        _touch()  # the session was just used, whatever the outcome

    filtered = filter_rates(
        result.rates,
        cargo_is_liquid=request.cargo_is_liquid,
        requires_door_delivery=request.requires_door_delivery,
    )
    selection = select_rate(filtered.eligible, FASTEST_ELIGIBLE)

    return RateSearchJobResult(
        adapter_id=result.adapter_id,
        is_simulated=result.is_simulated,
        returned=len(result.rates),
        query=query,
        filtered=filtered,
        selection=selection,
        completeness=result.completeness,
    ).model_dump(mode="json")


def keep_session_alive() -> None:
    """One keep-alive, queued by the worker's own scheduler when it has been idle.

    Runs on the worker like any job — serially, on the one browser session,
    never alongside a search. A provider without a browser session (mock,
    demo) has nothing to keep alive. A login page raises
    `WebCargoSessionLost`, which the worker handles exactly as for a search:
    it parks and publishes needs_login (but does not requeue this job).
    """
    provider = _resolve_provider()
    keep_alive = getattr(provider, "keep_alive", None)
    try:
        if callable(keep_alive):
            keep_alive()
    finally:
        _touch()

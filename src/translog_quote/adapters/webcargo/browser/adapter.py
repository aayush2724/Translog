"""WebCargoBrowserAdapter — the real `RateSearchPort`, over the persistent session.

What this class does: lease one fresh page from the long-lived authenticated
session, run one search, capture what WebCargo displayed, normalise it, and
hand the candidates back. What it never does: filter, rank, or choose — the
port's contract ("implementations filter nothing and rank nothing") is the
domain's guarantee that no provider decides a quotation.

Session semantics, made concrete:

    persistent SESSION   — `ManagedBrowser` launches once; every job reuses it
    disposable PAGE      — `job_page()` creates and always closes per job
    expired SESSION      — detected, reported, never re-logged-in from here

Every result is `is_simulated=False`: these are the provider's own displayed
figures, captured verbatim in `raw_payload` for audit, with the provider's
own candidate-set statement carried in `completeness` so nobody downstream
can promote "the N rates WebCargo returned" into "all rates that exist".
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from translog_quote.adapters.routing import StatedLocationResolver
from translog_quote.adapters.webcargo.browser.mapper import ADAPTER_ID, map_records
from translog_quote.adapters.webcargo.browser.pages import (
    COUNT_STABLE_SECONDS,
    is_authenticated,
    login_page_visible,
    run_rate_search,
)
from translog_quote.adapters.webcargo.browser.reauth import run_operator_login
from translog_quote.domain.rates import RateSearchResult
from translog_quote.errors import WebCargoSessionLost, WebCargoUnreachable

if TYPE_CHECKING:
    from collections.abc import Callable

    from translog_quote.adapters.webcargo.browser.manager import ManagedBrowser
    from translog_quote.adapters.webcargo.browser.pages import BrowserDriver
    from translog_quote.domain.rates import RateQuery
    from translog_quote.ports import LocationResolverPort


class WebCargoBrowserAdapter:
    """A `RateSearchPort` that reads the live WebCargo eBooking surface."""

    adapter_id = ADAPTER_ID

    def __init__(
        self,
        *,
        manager: ManagedBrowser[Any],
        base_url: str,
        wrap_page: Callable[[Any], BrowserDriver],
        search_timeout_seconds: float,
        navigation_timeout_seconds: float,
        resolver: LocationResolverPort | None = None,
        capture_legs: bool = False,
        count_stable_seconds: float = COUNT_STABLE_SECONDS,
    ) -> None:
        self._manager = manager
        self._base_url = base_url
        self._wrap_page = wrap_page
        self._search_timeout = search_timeout_seconds
        self._navigation_timeout = navigation_timeout_seconds
        # Default keeps the client's wording (no code) — the production browser
        # provider injects CanonicalLocationResolver via the composition root.
        self._resolver = resolver if resolver is not None else StatedLocationResolver()
        self._capture_legs = capture_legs
        # How long WebCargo's rate count must hold still before rows are read
        # (see `pages.COUNT_STABLE_SECONDS`). Overridable for the test fakes.
        self._count_stable_seconds = count_stable_seconds

    def _resolved(self, query: RateQuery) -> RateQuery:
        """Resolve the stated places to what WebCargo's autocomplete recognises.

        Runs immediately before any browser work, so an unresolved or ambiguous
        place raises `UnresolvedLocation` and no search is attempted. The
        client's original wording stays on each `LocationRef.stated`; only a
        provider `code` is added — never guessed. The queued job payload is
        untouched: this resolves the transient query, at worker execution time."""
        origin = self._resolver.resolve(query.origin.stated)
        destination = self._resolver.resolve(query.destination.stated)
        return query.model_copy(update={"origin": origin, "destination": destination})

    def search(self, query: RateQuery) -> RateSearchResult:
        """One search on one fresh page. The session outlives it; the page
        does not (`job_page` closes it unconditionally)."""
        query = self._resolved(query)
        with self._manager.job_page() as page:
            driver = self._wrap_page(page)
            try:
                result_set = run_rate_search(
                    driver,
                    query,
                    base_url=self._base_url,
                    search_timeout_seconds=self._search_timeout,
                    navigation_timeout_seconds=self._navigation_timeout,
                    capture_legs=self._capture_legs,
                    count_stable_seconds=self._count_stable_seconds,
                )
            except WebCargoSessionLost as expiry:
                # Fail this job with the reason and make every later job
                # fail fast too — the operator command is the only way back
                # to an authenticated profile. No login page is revisited.
                self._manager.mark_session_expired(str(expiry))
                raise

        return RateSearchResult(
            rates=map_records(result_set.records),
            adapter_id=ADAPTER_ID,
            raw_payload=result_set.model_dump(mode="json"),
            is_simulated=False,
            completeness=result_set.stated_phrase or None,
        )

    def ensure_authenticated(
        self, *, interactive: bool, prompt: Callable[[str], str] = input
    ) -> None:
        """Bring the long-lived session to the authenticated search surface
        before any job runs — on the SAME context the worker serves from.

        Leases one page (closed here); the context, and its in-memory session
        cookie, stay alive so every later job rides the very session the
        operator signed into. No cookie is ever exported or re-injected.

        ``interactive=True``  — an operator may sign in, in the open window,
        once; only a visible search form counts as success.
        ``interactive=False`` — an unauthenticated session is refused (raised
        as `WebCargoSessionLost`), never logged into automatically and never on
        a new browser. The refusal is reported, NOT recorded on the manager,
        so the worker's startup probe can be retried on this same context.
        """
        with self._manager.job_page() as page:
            driver = self._wrap_page(page)
            if is_authenticated(
                driver, base_url=self._base_url, timeout_seconds=self._navigation_timeout
            ):
                return
            if not interactive:
                # The form is not visible. Only a REAL login page (a password
                # field) is a session-loss that needs an operator sign-in; a
                # page that loaded as neither the form nor a login page (a blank
                # /error/interstitial page — typical when the network is only
                # half-up) is unreachable, and must NOT write needs_login. The
                # probe is bounded by the navigation timeout: a half-loaded page
                # that never answers is "unreachable", not a hung worker.
                if not login_page_visible(driver, timeout_seconds=self._navigation_timeout):
                    raise WebCargoUnreachable(
                        "WebCargo loaded neither the search form nor a login page at "
                        "startup; treating as unreachable rather than needs-login"
                    )
                # A real login page at STARTUP is raised, never marked on the
                # manager. Marking it expired here poisoned the worker's retry:
                # the second probe met `ensure_ready()`'s fail-fast
                # `PermanentFailure` instead of probing again, which nothing
                # caught — an exit-1 crash and a systemd restart loop, never the
                # exit-78 needs-login path (journal, 2026-09-28/29). Startup
                # needs no sticky state: once the probes are spent the process
                # exits 78 anyway. A session lost MID-JOB (`search`) still marks
                # expired, because there the worker keeps running.
                raise WebCargoSessionLost(
                    "the WebCargo session is not authenticated at worker startup; "
                    "start the worker with --login so an operator can sign in"
                )
            try:
                run_operator_login(
                    driver,
                    base_url=self._base_url,
                    navigation_timeout_seconds=self._navigation_timeout,
                    prompt=prompt,
                )
            except WebCargoSessionLost:
                self._manager.mark_session_expired(
                    "operator sign-in did not reach the WebCargo search form"
                )
                raise

    def keep_alive(self) -> None:
        """Load the search surface once on the live session, so an idle worker
        still shows WebCargo activity and its login does not lapse unseen.

        Read-only, like the startup probe: it navigates to the search URL and
        checks for the form — never fills, submits or signs in. Same outcomes
        as a job, so the worker treats them the same way:

        - the form renders: the session is alive (and was just used);
        - a real login page: the session has expired — marked on the manager
          and raised as `WebCargoSessionLost`, so the worker parks and the
          dashboard shows "needs sign-in" before a client's enquiry finds out;
        - neither: `WebCargoUnreachable`, a transient condition that must not
          write needs_login; the next keep-alive tries again.
        """
        with self._manager.job_page() as page:
            driver = self._wrap_page(page)
            if is_authenticated(
                driver, base_url=self._base_url, timeout_seconds=self._navigation_timeout
            ):
                return
            if not login_page_visible(driver, timeout_seconds=self._navigation_timeout):
                raise WebCargoUnreachable(
                    "WebCargo loaded neither the search form nor a login page during "
                    "the keep-alive; treating as unreachable rather than needs-login"
                )
            reason = "the WebCargo session expired while the worker was idle (keep-alive)"
            self._manager.mark_session_expired(reason)
            raise WebCargoSessionLost(reason)

    def close(self) -> None:
        """Shut the persistent session down. The worker calls this once, at
        process exit — never between jobs."""
        self._manager.close()

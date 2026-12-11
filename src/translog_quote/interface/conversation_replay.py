"""Historical replay (plan M4): proposed business statuses for a backlog.

Runs against a *copy* of a desk's Redis (an export loaded into a local Redis),
never against production:

- The source is opened through a read-only client that refuses every write
  command and logs every read (``adapters/store/readonly_redis.py``), and that
  refuses any host but loopback or a unix socket.
- Everything the analyzer writes goes to a scratch in-memory store seeded from
  the copy. The analyzer runs in ``shadow`` mode only.
- Mail is read only through a source the caller supplies. The command line
  supplies none, so no mailbox and no customer email is ever read from here.
  Proposals then rest on the stored workflow and ``ci:*`` rows (the §10.1
  derivation).
- The report holds request ids, statuses and counts, never addresses or text.
  It is written only under ``evaluation/reports/`` (git-ignored).

A1 and A2 need labelled conversations (M1-B) and are reported as not measured.

Usage::

    python -m translog_quote.interface.conversation_replay --redis-url redis://127.0.0.1:6390/0
        [--account <state-id> ...] [--out evaluation/reports/replay.json]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from translog_quote import bootstrap
from translog_quote.domain.conversation.business_view import (
    TILES,
    BusinessView,
    RequestFacts,
    business_view,
    kpis,
)
from translog_quote.domain.conversation.status import ConversationStatus
from translog_quote.interface.web.live_serialize import freight_by_request
from translog_quote.pipeline.audit import AuditEvent

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

_PREFIX = "translog:store:"
_REQUESTS_SUFFIX = ":requests"
REPORTS_DIR = Path("evaluation") / "reports"


def discover_accounts(client: Any) -> list[str]:
    """Every store namespace in the copy that holds requests."""
    found = set()
    for key in client.scan_iter(match=f"{_PREFIX}*{_REQUESTS_SUFFIX}"):
        text = key.decode() if isinstance(key, bytes) else str(key)
        found.add(text.removeprefix(_PREFIX).removesuffix(_REQUESTS_SUFFIX))
    return sorted(found)


def _audit(client: Any, account: str) -> list[AuditEvent]:
    events = []
    for raw in client.lrange(f"{_PREFIX}{account}:audit", 0, -1) or ():
        try:
            events.append(AuditEvent.model_validate_json(raw))
        except ValueError:
            continue  # an unknown event shape is not a reason to stop
    return events


def _tiles(views: Sequence[BusinessView]) -> dict[str, Any]:
    totals = kpis(views)
    return {
        "received": len(totals.received),
        "tiles": {tile: totals.count(tile) for tile in TILES},
        "by_freight": totals.by_freight,
        "excluded_by_category": totals.excluded_by_category,
    }


def replay_account(
    client: Any,
    account: str,
    *,
    clock: Any,
    source: Any = None,
    employees: Mapping[str, str] | None = None,
    company_domains: tuple[str, ...] = (),
) -> dict[str, Any]:
    """One namespace of the copy. ``source``: a read-only conversation source
    (synthetic in tests); without one, no mailbox is read."""
    copy = bootstrap.build_store_over(client, account_id=account)
    scratch = bootstrap.build_memory_store()
    bootstrap.seed_store(scratch, copy)
    rows: dict[str, ConversationStatus] = dict(copy.ci_all_status())
    reviews = copy.all_reconciliations()
    events = _audit(client, account)
    freight = freight_by_request(events)
    first_seen: dict[str, datetime] = {}
    for event in events:
        first_seen.setdefault(event.request_id, event.at)
    requests = {r.request_id: r for r in scratch.all_requests()}

    def facts(rid: str) -> RequestFacts:
        request = requests[rid]
        review = reviews.get(rid)
        return RequestFacts(
            request_id=rid,
            account_id=account,
            state=request.state,
            legacy_reconciliation=review.kind if review is not None else None,
            notes=tuple(request.manual_review_notes),
            received_at=first_seen.get(rid),
            freight=freight.get(rid, "air"),  # type: ignore[arg-type]
        )

    current = [business_view(facts(rid), rows.get(rid)) for rid in sorted(requests)]
    proposed_rows = dict(rows)
    analysed: Counter[str] = Counter()
    if source is not None:
        analyzer = bootstrap.build_conversation_analyzer(
            store=scratch,
            source=source,
            clock=clock,
            mode="shadow",
            account_id=account,
            employees=employees,
            company_domains=company_domains,
        )
        thread_of = getattr(source, "enquiry_thread", None)
        for thread in scratch.all_threads():
            if not thread.message_ids or not callable(thread_of):
                analysed["no_anchor"] += 1
                continue
            thread_id = thread_of(thread.message_ids[0])
            if not thread_id:
                analysed["no_thread"] += 1
                continue
            analysis, _outcome = analyzer.run(thread.request_id, thread_id=thread_id)
            proposal = analysis.proposal if analysis is not None else None
            if proposal is None:
                analysed[analysis.skipped if analysis is not None else "off"] += 1
                continue
            analysed[f"proposed:{proposal.level}"] += 1
            base = rows.get(thread.request_id) or ConversationStatus(request_id=thread.request_id)
            proposed_rows[thread.request_id] = base.model_copy(
                update={"status": proposal.to_status, "owner": proposal.owner}
            )
    proposed = [business_view(facts(rid), proposed_rows.get(rid)) for rid in sorted(requests)]
    before, after = _tiles(current), _tiles(proposed)
    return {
        "account": account,
        "requests": len(requests),
        "status_rows": len(rows),
        "mailbox_source": "supplied" if source is not None else "none",
        "analysed": dict(sorted(analysed.items())),
        "current": before,
        "proposed": after,
        "delta": {tile: after["tiles"][tile] - before["tiles"][tile] for tile in TILES},
        "proposed_statuses": dict(sorted(Counter(v.status.value for v in proposed).items())),
        "changes": [
            {
                "request_id": a.request_id,
                "from": b.status.value,
                "to": a.status.value,
                "owner": a.owner,
            }
            for b, a in zip(current, proposed, strict=True)
            if (b.status, b.owner) != (a.status, a.owner)
        ],
    }


def replay(
    client: Any,
    *,
    accounts: Sequence[str] = (),
    clock: Any = None,
    source_for: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Every requested namespace (all, when none are named)."""
    clock = clock or bootstrap.build_system_clock()
    names = list(accounts) or discover_accounts(client)
    per_account = [
        replay_account(client, name, clock=clock, source=source_for(name) if source_for else None)
        for name in names
    ]
    return {
        "kind": "conversation-historical-replay",
        "generated_at": clock.now().isoformat(),
        "read_only": True,
        "accounts": per_account,
        "a1_a2": "not measured: needs the M1-B labelled subset",
    }


def _report_path(out: str | None, now: datetime) -> Path:
    path = Path(out) if out else REPORTS_DIR / f"replay-{now:%Y%m%dT%H%M%SZ}.json"
    resolved = path.resolve()
    if REPORTS_DIR.resolve() not in resolved.parents:
        raise ValueError(f"Reports are written only under {REPORTS_DIR}/ (git-ignored).")
    return resolved


def main(argv: Sequence[str] | None = None, *, client: Any = None) -> int:
    parser = argparse.ArgumentParser(prog="conversation_replay", description=__doc__)
    parser.add_argument("--redis-url", required=True, help="a LOCAL Redis holding the copy")
    parser.add_argument("--account", action="append", default=[], help="state id (repeatable)")
    parser.add_argument("--out", help=f"report path under {REPORTS_DIR}/")
    args = parser.parse_args(argv)
    try:
        reader = bootstrap.build_readonly_redis(args.redis_url, client=client)
        path = _report_path(args.out, datetime.now(UTC))
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    report = replay(reader, accounts=args.account)
    report["source_commands"] = dict(sorted(Counter(reader.commands).items()))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for account in report["accounts"]:
        print(
            f"{account['account']}: {account['requests']} requests, "
            f"received {account['current']['received']} -> {account['proposed']['received']}"
        )
    print(f"report: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

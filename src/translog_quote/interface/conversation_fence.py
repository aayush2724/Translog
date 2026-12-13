"""Operator command for the rollback fence and the ledger check (plan §13.7).

    python -m translog_quote.interface.conversation_fence status [--account ID]
    python -m translog_quote.interface.conversation_fence record --by NAME [--write]
    python -m translog_quote.interface.conversation_fence lift --by NAME --note TEXT [--write]

``status`` is read-only: the fence assessment and the ``ci:*`` integrity
report for one account. ``record`` and ``lift`` print what they would do and
change nothing unless ``--write`` is given; both need a named person. Nothing
here sends mail, enqueues work or changes a request's workflow state. The
procedure around it (pause, read-only deploy, sending disabled) is in
``docs/railway-deployment.md``.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from translog_quote import bootstrap
from translog_quote.config import Settings
from translog_quote.domain.conversation.integrity import check_ci_integrity
from translog_quote.interface.web.audit_log import build_audit_log
from translog_quote.pipeline.conversation.fence import assess, lift, plan_fence, record_fence


def _report(store: Any, audit_len: int) -> dict[str, Any]:
    assessment = assess(store, audit_len=audit_len)
    requests = {r.request_id: r for r in store.all_requests()}
    integrity = check_ci_integrity(store.ci_dump(), requests)
    return {
        "fence_state": assessment.state,
        "auto_allowed": assessment.auto_allowed,
        "changed_requests": list(assessment.changed),
        "audit_grew_by": assessment.audit_grew_by,
        "integrity": {
            "ok": integrity.ok,
            "problems": integrity.problems,
            "future_rows": integrity.future_rows,
            "counts": integrity.counts,
        },
    }


def main(argv: list[str] | None = None, *, store: Any = None, audit: Any = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m translog_quote.interface.conversation_fence")
    parser.add_argument("command", choices=("status", "record", "lift"))
    parser.add_argument("--account", default=None, help="account state id (multi-account)")
    parser.add_argument("--by", default="", help="the named person (record, lift)")
    parser.add_argument("--note", default="", help="why (lift)")
    parser.add_argument("--write", action="store_true", help="apply; without it, a dry run")
    args = parser.parse_args(argv)

    if store is None or audit is None:
        settings = Settings()
        store = store or bootstrap.build_persistent_store(settings, account_id=args.account)
        audit = audit or build_audit_log(settings, account_id=args.account)
    audit_len = len(audit.events)
    clock = bootstrap.build_system_clock()

    if args.command == "status":
        print(json.dumps(_report(store, audit_len), indent=2, sort_keys=True))
        return 0
    if not args.by.strip():
        print("A named person is required (--by).", file=sys.stderr)
        return 2
    if args.command == "record":
        planned = plan_fence(store, by=args.by, audit_len=audit_len, clock=clock)
        if args.write:
            record_fence(store, by=args.by, audit_len=audit_len, clock=clock)
        summary = {k: v for k, v in planned.items() if k != "revisions"}
        print(json.dumps({"written": args.write, "fence": summary}, indent=2, sort_keys=True))
        return 0
    if not args.note.strip():
        print("Say why (--note).", file=sys.stderr)
        return 2
    if not args.write:
        print(json.dumps({"written": False, "would_lift": _report(store, audit_len)}, indent=2))
        return 0
    report = lift(
        store,
        by=args.by,
        note=args.note,
        audit_len=audit_len,
        clock=clock,
        account_id=args.account or "",
    )
    print(
        json.dumps(
            {
                "written": True,
                "stale": report.stale,
                "rederived": report.rederived,
                "integrity_problems": report.integrity_problems,
                "auto_allowed": report.auto_allowed,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

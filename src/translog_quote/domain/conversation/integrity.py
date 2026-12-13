"""Integrity of the conversation ledger against the requests (plan §11.7, §13).

Pure and read-only: it takes the raw ``ci:*`` rows (as the store holds them)
and the account's requests, and reports. Nothing here repairs anything.

``check_ci_integrity`` is the fsck-like check named in the M3 acceptance row.
``rebuild_links`` is the restart rebuild of §11.7: it turns the link fields of
the status rows into router aliases and fails loudly on a link to a missing,
foreign-account or cyclic request, as ``_restore_reconciliations`` does for
the legacy reviews.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pydantic import ValidationError

from translog_quote.domain.conversation.decision import DecisionRecord
from translog_quote.domain.conversation.status import (
    STATUS_SCHEMA_VERSION,
    ConversationStatus,
)
from translog_quote.domain.conversation.successor import root_of

if TYPE_CHECKING:
    from collections.abc import Mapping

    from translog_quote.domain.workflow import QuotationRequest

#: The raw ledger: collection name -> field -> stored JSON.
CiDump = dict[str, dict[str, str]]


class LinkIntegrityError(ValueError):
    """A ``ci:status`` link that cannot be trusted. Restart must stop on it."""


@dataclass
class IntegrityReport:
    problems: list[str] = field(default_factory=list)
    #: Rows written by a newer schema: counted, never treated as errors (S-5).
    future_rows: int = 0
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.problems


def _account(request_id: str) -> str:
    """The account prefix of a namespaced id (``acct:...``), or ``""``."""
    head, sep, _ = request_id.partition(":")
    return head if sep else ""


def _rows(raw: Mapping[str, str], report: IntegrityReport) -> dict[str, ConversationStatus]:
    import json

    rows: dict[str, ConversationStatus] = {}
    for rid, value in raw.items():
        try:
            data = json.loads(value)
        except ValueError:
            report.problems.append(f"status {rid}: malformed row")
            continue
        if isinstance(data, dict) and int(data.get("schema_version", 0)) > STATUS_SCHEMA_VERSION:
            report.future_rows += 1
            continue
        try:
            rows[rid] = ConversationStatus.model_validate(data)
        except ValidationError:
            report.problems.append(f"status {rid}: malformed row")
    return rows


def _records(
    raw: Mapping[str, str], name: str, report: IntegrityReport
) -> dict[str, DecisionRecord]:
    records: dict[str, DecisionRecord] = {}
    for key, value in raw.items():
        try:
            records[key] = DecisionRecord.model_validate_json(value)
        except ValidationError:
            report.problems.append(f"{name} {key}: malformed record")
    return records


def _link_problem(
    rid: str, target: str | None, kind: str, requests: Mapping[str, QuotationRequest]
) -> str | None:
    if not target:
        return None
    if target == rid:
        return f"{kind} of {rid} points to itself"
    if _account(target) != _account(rid):
        return f"{kind} of {rid} crosses mailbox ownership"
    if target not in requests:
        return f"{kind} of {rid} names a missing request"
    if kind in ("successor", "split_from") and root_of(target) != root_of(rid):
        return f"{kind} of {rid} is not in the same enquiry"
    if kind == "canonical":
        own, other = requests.get(rid), requests[target]
        if own is not None and own.client_address.casefold() != other.client_address.casefold():
            return f"canonical of {rid} belongs to another client"
    return None


def check_ci_integrity(dump: CiDump, requests: Mapping[str, QuotationRequest]) -> IntegrityReport:
    report = IntegrityReport()
    rows = _rows(dump.get("status", {}), report)
    decisions = _records(dump.get("decisions", {}), "decision", report)
    shadow = _records(dump.get("shadow", {}), "shadow", report)
    archive = dump.get("archive", {})
    report.counts = {name: len(dump.get(name, {})) for name in ("status", "decisions", "shadow")}
    report.counts["archive"] = len(archive)

    for rid, row in sorted(rows.items()):
        if row.request_id != rid:
            report.problems.append(f"status {rid}: row names {row.request_id}")
        if rid not in requests:
            report.problems.append(f"status {rid}: request missing")
        if row.version < 1:
            report.problems.append(f"status {rid}: version {row.version}")
        if row.last_decision_id:
            last = decisions.get(row.last_decision_id)
            if last is None:
                report.problems.append(f"status {rid}: last decision missing")
            elif last.request_id != rid:
                report.problems.append(f"status {rid}: last decision is another request's")
            elif last.level in ("auto", "human") and last.to_status is not row.status:
                report.problems.append(
                    f"status {rid}: {row.status.value} but its last decision says "
                    f"{last.to_status.value}"
                )
        for kind, target in (
            ("successor", row.successor_request_id),
            ("split_from", row.split_from),
            ("canonical", row.canonical_request_id),
        ):
            if (problem := _link_problem(rid, target, kind, requests)) is not None:
                report.problems.append(f"status {problem}")
    try:
        rebuild_links(rows, requests)
    except LinkIntegrityError as exc:
        if "cycle" in str(exc):
            report.problems.append(f"status {exc}")

    for did, record in sorted(decisions.items()):
        if record.decision_id != did:
            report.problems.append(f"decision {did}: record names {record.decision_id}")
        if record.request_id not in requests:
            report.problems.append(f"decision {did}: request {record.request_id} missing")
        if record.workflow_effect is not None and did not in archive:
            report.problems.append(f"decision {did}: workflow effect without an archive")
    for rid, record in sorted(shadow.items()):
        if record.request_id != rid or rid not in requests:
            report.problems.append(f"shadow {rid}: request missing or mismatched")
    for did in sorted(archive):
        if did not in decisions:
            report.problems.append(f"archive {did}: no such decision")
    return report


def rebuild_links(
    rows: Mapping[str, ConversationStatus], requests: Mapping[str, QuotationRequest]
) -> dict[str, str]:
    """Router aliases from ``ci:status`` (§11.7): a LINKED request's mail
    routes to its canonical request. Successors need no alias: the router
    derives them from the stored request ids. Every link is validated."""
    aliases: dict[str, str] = {}
    for rid, row in rows.items():
        for kind, target in (
            ("successor", row.successor_request_id),
            ("split_from", row.split_from),
            ("canonical", row.canonical_request_id),
        ):
            if (problem := _link_problem(rid, target, kind, requests)) is not None:
                raise LinkIntegrityError(problem)
        if row.canonical_request_id:
            aliases[rid] = row.canonical_request_id
    for start in aliases:
        seen = {start}
        node = aliases[start]
        while node in aliases:
            if node in seen:
                raise LinkIntegrityError(f"canonical links of {start} form a cycle")
            seen.add(node)
            node = aliases[node]
        aliases[start] = node  # resolve chains to the final canonical request
    return aliases

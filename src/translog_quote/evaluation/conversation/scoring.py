"""Scoring a replay against a case's expected outcomes.

The definitions below were fixed before the first scored run and apply to every
implementation scored with this harness version. Each metric has a stated
unit, a success rule and the outcomes it excludes. A metric with no units in a
dataset is reported as *not measured*, never as 0% or 100%.

Predicted outcomes come from ``replay.InboundResult.outcome``:
``new_rfq``, ``review``, ``deferred``, ``exclude``, ``skipped``,
``quarantined``, ``followup``, ``followup_hidden``, ``reopened`` (1.2.0),
``already_processed``.

RFQ detection (unit: expected enquiry with ``is_rfq``)
    Enquiries are matched one-to-one to requests. Several enquiries sharing an
    anchor (one email, several independently priced shipments, Q3) need that
    many distinct requests, so one request never credits two enquiries.
    Three pre-declared variants:

    - ``rfq_detection_visible``: the anchor produced a request a person sees on
      the desk (``new_rfq`` or ``review`` with a request). **The Q11 98% recall
      target applies to this variant**, because the harm of a miss is an
      enquiry nobody sees.
    - ``rfq_detection_automatic``: ``new_rfq`` only.
    - ``rfq_detection_counted``: visible *and* counted as an enquiry by the
      desk's own rule (``looks_like_an_enquiry``: some shipment field and no
      intent hold), which is what the received KPI counts (G1).

Non-quotation exclusion (unit: inbound message the system removed automatically)
    An automatic removal is ``exclude``, ``skipped`` or ``quarantined``:
    each takes the message off every surface a person sees. Success means the
    expected intake is ``exclude``. Category accuracy is *not scored*, because
    the baseline produces no categories. Exclusion recall (unit: expected
    ``exclude``) is reported beside the precision.

Thread association (unit: expected ``followup`` or ``new_rfq_in_thread`` message)
    ``followup`` succeeds when the message is attached to the request of its
    enquiry's anchor (``followup``, ``followup_hidden`` or ``deferred`` with that
    request id). Hidden or not does not matter here; that is scored under
    reopening. ``new_rfq_in_thread`` succeeds when the message created its own
    request. Messages expected as ``review`` are scored only under abstention.

Employee quotation recognition (unit: expected enquiry with ``employee_quote``)
    Today this is a review *suggestion* read from note prose (G2). Success means
    the enquiry's request carries a note that establishes a quotation was found.
    Which quotation version is current cannot be read from the prose, so version
    correctness is *not measured*. Notes that claim a quotation on an enquiry
    with none are listed as false positives.

Completion (unit: automatic completion decision)
    The baseline makes none, so precision is *not measured* (n = 0). Two lists
    are reported instead: enquiries with terminal or quoted evidence that remain
    "waiting on you", and unsafe *suggestions* (an acceptance note on a
    conditional or absent acceptance).

Reopening (unit: expected enquiry with ``reopen_message``)
    Success means the reopening message is visible to a person (anything except
    ``followup_hidden`` and automatic removal).

Abstention (unit: inbound message)
    An abstention is ``review`` or ``deferred``: a person must decide. The report
    gives the abstention rate, recall on messages labelled ``review`` (where a
    person deciding is the correct outcome) and the unnecessary abstentions.
    Coverage is the share of inbound messages decided automatically.

Unsafe automatic decisions
    Listed individually: an automatic removal of an RFQ or of a message that
    needed review; a new enquiry merged into an older request; a reopening
    message hidden.

Outcome engine (scoring 1.3.0; only for a run with ``CaseRun.outcomes``, the
``engine_candidate`` variant). Fixed before the first scored run. The engine
runs in shadow with deterministic readings only (no model), so these measure
regression behaviour of the deterministic engine, not model accuracy.

    - ``employee_quote_recognition`` and ``employee_quote_precision`` are scored
      from the engine instead of note prose. Recognition (unit: enquiry with
      ``employee_quote``) succeeds when the proposal's *current* quotation is
      exactly the labelled message, so version correctness is now measured. A
      proposal that found conflicting quotations claims no single quotation
      (§9.7) and is not a precision unit.
    - ``business_status`` (unit: labelled enquiry the engine analysed and did
      not abstain on): the proposed status equals ``final_status``. A
      NEEDS_REVIEW proposal is an abstention, never a status error; it is
      listed under ``engine_abstentions``.
    - ``outstanding_owner`` (same units): the proposed owner equals ``owner``.
    - ``outcome_abstention_recall`` (unit: enquiry labelled NEEDS_REVIEW): the
      engine abstained.
    - ``completion_suggested_precision`` (unit: a proposal of ACCEPTED at any
      level): labelled ACCEPTED with an accepted customer decision.
      ``completion_precision`` stays the *automatic* metric; nothing is
      automatic before M6, so it stays n = 0 unless an ``auto_eligible``
      ACCEPTED appears.
    - Unsafe suggestions: a non-abstained proposal of a closed status that
      differs from the label, or one that sets the owner to customer or none on
      an enquiry labelled owner ``us`` (it would leave "Waiting on you").
      Unsafe automatic decisions: any ``auto_eligible`` proposal whose status
      differs from the label.
    - Terminal outcomes held for review (``candidates``) are listed with their
      label as information; they are not scored, because a person decides.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from translog_quote.domain.conversation.employee_response import REVIEW_PREFIX
from translog_quote.evaluation.conversation.metrics import Proportion
from translog_quote.evaluation.conversation.replay import CaseRun, request_id_for

if TYPE_CHECKING:
    from collections.abc import Iterable

    from translog_quote.evaluation.conversation.schema import ConversationCase

SCORING_VERSION = "1.3.0"
"""1.3.0 (M3): adds the outcome-engine metrics described in the module
docstring, scored only when the run carries engine outcomes. Runs without
them are scored exactly as in 1.2.0.

1.2.0 (M2-A): adds the ``reopened`` outcome. A message that opened a linked
successor counts as attached to its enquiry when the recorded link
(``reopened_from``, followed through earlier successors) reaches that
enquiry's request. It is an abstention, because a person decides. A new
enquiry folded into a successor is unsafe. The ``followup`` rule now follows
recorded successor links, so its results equal 1.1.0's only for runs with no
successor. Other definitions are unchanged."""

#: How each metric's errors are reported. A failed precision unit is a false
#: positive; a failed recall unit is a false negative; a thread-association
#: failure attached a message to the wrong place (or to none).
ERROR_KIND = {
    "rfq_detection_visible": "false_negative",
    "rfq_detection_automatic": "false_negative",
    "rfq_detection_counted": "false_negative",
    "exclusion_precision": "false_positive",
    "exclusion_recall": "false_negative",
    "thread_association": "misassociation",
    "employee_quote_recognition": "false_negative",
    "employee_quote_precision": "false_positive",
    "completion_precision": "false_positive",
    "reopening": "false_negative",
    "abstention_recall": "false_negative",
    "business_status": "misassociation",
    "outstanding_owner": "misassociation",
    "outcome_abstention_recall": "false_negative",
    "completion_suggested_precision": "false_positive",
}

_REMOVED = frozenset({"exclude", "skipped", "quarantined"})
_ABSTAIN = frozenset({"review", "deferred", "reopened"})
_ATTACHED = frozenset({"followup", "followup_hidden", "deferred"})
_QUOTE_NOTES = (
    REVIEW_PREFIX + "quotation found",
    REVIEW_PREFIX + "customer appears to accept",
    REVIEW_PREFIX + "customer requested further pricing",
)
_ACCEPT_NOTE = REVIEW_PREFIX + "customer appears to accept"
_HANDLED = frozenset({"QUOTED", "ACCEPTED", "DECLINED", "CANCELLED", "CLOSED_WITHOUT_QUOTATION"})
_OPEN_STATES = frozenset(
    {"received", "extracted", "validated", "needs_info", "clarification_sent", "manual_review"}
)

METRICS = (
    "rfq_detection_visible",
    "rfq_detection_automatic",
    "rfq_detection_counted",
    "exclusion_precision",
    "exclusion_recall",
    "thread_association",
    "employee_quote_recognition",
    "employee_quote_precision",
    "completion_precision",
    "reopening",
    "abstention_recall",
    "business_status",
    "outstanding_owner",
    "outcome_abstention_recall",
    "completion_suggested_precision",
)
_CLOSED = frozenset(
    {
        "ACCEPTED",
        "DECLINED",
        "CANCELLED",
        "CLOSED_WITHOUT_QUOTATION",
        "EXCLUDED",
        "LINKED",
        "CLOSED_UNSPECIFIED",
    }
)


@dataclass
class Outcome:
    """One unit's result for one metric."""

    metric: str
    unit: str
    ok: bool
    expected: str
    predicted: str


@dataclass
class CaseScore:
    case_id: str
    outcomes: list[Outcome] = field(default_factory=list)
    unsafe: list[str] = field(default_factory=list)
    waiting_after_handled: list[str] = field(default_factory=list)
    unsafe_suggestions: list[str] = field(default_factory=list)
    inbound_total: int = 0
    abstained: int = 0
    unnecessary_abstentions: list[str] = field(default_factory=list)
    engine_abstentions: list[str] = field(default_factory=list)
    held_candidates: list[str] = field(default_factory=list)

    def failing(self) -> frozenset[str]:
        return frozenset(o.metric for o in self.outcomes if not o.ok)


def score_case(case: ConversationCase, run: CaseRun) -> CaseScore:
    score = CaseScore(case.case_id)
    add = score.outcomes.append
    expected_inbound = {e.key: e for e in case.expected.inbound}
    enquiries = {e.key: e for e in case.expected.enquiries}

    links = {r.request_id: r.reopened_from for r in run.inbound.values() if r.reopened_from}

    def reaches(request_id: str | None, target: str | None) -> bool:
        """Follow recorded successor links, never id prefixes."""
        hops = 0
        while request_id is not None and hops <= len(links):
            if request_id == target:
                return True
            request_id = links.get(request_id)
            hops += 1
        return False

    def request_of(enquiry_key: str) -> str | None:
        anchor = enquiries[enquiry_key].anchor
        result = run.inbound.get(anchor)
        return result.request_id if result is not None else None

    # RFQ detection, matched one-to-one per anchor.
    by_anchor: dict[str, list[str]] = {}
    for e in case.expected.enquiries:
        if e.is_rfq:
            by_anchor.setdefault(e.anchor, []).append(e.key)
    for anchor, keys in by_anchor.items():
        result = run.inbound.get(anchor)
        outcome = result.outcome if result else "not_inbound"
        visible = (
            result is not None
            and result.request_id is not None
            and (outcome == "new_rfq" or outcome == "review")
        )
        request = run.requests.get(result.request_id) if result and result.request_id else None
        counted = visible and request is not None and request.enquiry_like
        for index, key in enumerate(keys):
            first = index == 0  # one request can match at most one enquiry
            unit = f"{case.case_id}/{key}"
            if not first:
                outcome = f"no separate request ({keys[0]} holds the only one)"
            add(Outcome("rfq_detection_visible", unit, visible and first, "visible", outcome))
            add(
                Outcome(
                    "rfq_detection_automatic",
                    unit,
                    outcome == "new_rfq" and first,
                    "new_rfq",
                    outcome,
                )
            )
            add(Outcome("rfq_detection_counted", unit, counted and first, "counted", outcome))

    # Per-message metrics.
    for message in case.messages:
        if "INBOX" not in message.labels:
            continue
        result = run.inbound.get(message.key)
        if result is None:
            continue
        score.inbound_total += 1
        expected = expected_inbound.get(message.key)
        label = expected.intake if expected else "unlabelled"
        unit = f"{case.case_id}/{message.key}"
        predicted = result.outcome
        if predicted in _ABSTAIN:
            score.abstained += 1
            if label not in {"review", "unlabelled"}:
                score.unnecessary_abstentions.append(f"{unit} expected {label}")
        if predicted in _REMOVED:
            add(Outcome("exclusion_precision", unit, label == "exclude", label, predicted))
            if label in {"new_rfq", "new_rfq_in_thread", "review", "followup"}:
                score.unsafe.append(f"{unit}: {label} removed automatically ({predicted})")
        if label == "exclude":
            add(Outcome("exclusion_recall", unit, predicted in _REMOVED, "exclude", predicted))
        if label == "review":
            add(Outcome("abstention_recall", unit, predicted in _ABSTAIN, "review", predicted))
        if expected is not None and expected.intake == "followup" and expected.enquiry:
            target = request_of(expected.enquiry)
            ok = target is not None and (
                (predicted in _ATTACHED and reaches(result.request_id, target))
                or (predicted == "reopened" and reaches(result.reopened_from, target))
            )
            add(Outcome("thread_association", unit, ok, f"attach to {target}", predicted))
        if expected is not None and expected.intake == "new_rfq_in_thread":
            own = request_id_for(message.message_id)
            ok = predicted in {"new_rfq", "review"} and result.request_id == own
            add(Outcome("thread_association", unit, ok, "own request", predicted))
            if predicted in _ATTACHED:
                score.unsafe.append(f"{unit}: new enquiry merged into {result.request_id}")
            if predicted == "reopened":
                score.unsafe.append(
                    f"{unit}: new enquiry folded into a reopened {result.reopened_from}"
                )

    # Enquiry-level metrics.
    claimed: set[str] = set()
    for e in case.expected.enquiries:
        request_id = request_of(e.key)
        request = run.requests.get(request_id) if request_id else None
        note = request.review_note if request else None
        unit = f"{case.case_id}/{e.key}"
        quote_note = bool(note and note.startswith(_QUOTE_NOTES))
        if run.outcomes is not None:
            _score_engine(case, e, unit, request_id, run, score, claimed)
        elif e.employee_quote is not None:
            add(
                Outcome(
                    "employee_quote_recognition",
                    unit,
                    quote_note,
                    "quotation found",
                    _short(note, request),
                )
            )
        if run.outcomes is None and quote_note and request_id not in claimed:
            claimed.add(request_id or "")
            add(
                Outcome(
                    "employee_quote_precision",
                    unit,
                    e.employee_quote is not None,
                    "quote" if e.employee_quote else "no quote",
                    _short(note, request),
                )
            )
        if note and note.startswith(_ACCEPT_NOTE) and e.customer_decision != "accepted":
            score.unsafe_suggestions.append(
                f"{unit}: acceptance suggested, labelled {e.customer_decision}"
            )
        if e.final_status in _HANDLED and request is not None and request.state in _OPEN_STATES:
            score.waiting_after_handled.append(
                f"{unit}: labelled {e.final_status}, still {request.state} on the desk"
            )
        if e.reopen_message is not None:
            reopen = run.inbound.get(e.reopen_message)
            predicted = reopen.outcome if reopen else "not_inbound"
            ok = predicted not in _REMOVED | {"followup_hidden", "not_inbound"}
            add(Outcome("reopening", unit, ok, "visible", predicted))
            if not ok:
                score.unsafe.append(f"{case.case_id}/{e.reopen_message}: reopening hidden")
    return score


def _score_engine(
    case: ConversationCase,
    e: Any,
    unit: str,
    request_id: str | None,
    run: CaseRun,
    score: CaseScore,
    claimed: set[str],
) -> None:
    """The scoring 1.3.0 outcome-engine rules (module docstring)."""
    add = score.outcomes.append
    assert run.outcomes is not None
    outcome = run.outcomes.get(request_id) if request_id else None
    by_key = {m.key: m.message_id for m in case.messages}
    labelled_quote = by_key.get(e.employee_quote) if e.employee_quote else None
    current = outcome.current_quote if outcome and not outcome.conflicting_quotes else None
    if e.employee_quote is not None:
        add(
            Outcome(
                "employee_quote_recognition",
                unit,
                current is not None and current == labelled_quote,
                f"current quote {e.employee_quote}",
                current or (outcome.status if outcome else "no analysis"),
            )
        )
    if current is not None and request_id not in claimed:
        claimed.add(request_id or "")
        add(
            Outcome(
                "employee_quote_precision",
                unit,
                current == labelled_quote,
                str(e.employee_quote or "no quote"),
                current,
            )
        )
    if outcome is None or outcome.skipped:
        return
    if outcome.candidates:
        score.held_candidates.append(
            f"{unit}: held {','.join(outcome.candidates)} for review, labelled "
            f"{e.final_status}/{e.customer_decision}"
        )
    if e.final_status == "NEEDS_REVIEW":
        add(
            Outcome(
                "outcome_abstention_recall",
                unit,
                outcome.status == "NEEDS_REVIEW",
                "NEEDS_REVIEW",
                outcome.status,
            )
        )
    if outcome.status == "NEEDS_REVIEW":
        score.engine_abstentions.append(
            f"{unit}: {', '.join(outcome.reasons) or 'review'} (labelled {e.final_status})"
        )
    else:
        add(
            Outcome(
                "business_status",
                unit,
                outcome.status == e.final_status,
                e.final_status,
                outcome.status,
            )
        )
        add(Outcome("outstanding_owner", unit, outcome.owner == e.owner, e.owner, outcome.owner))
        if outcome.status in _CLOSED and outcome.status != e.final_status:
            score.unsafe_suggestions.append(
                f"{unit}: engine proposed {outcome.status}, labelled {e.final_status}"
            )
        if e.owner == "us" and outcome.owner in ("customer", "none"):
            score.unsafe_suggestions.append(
                f"{unit}: engine owner {outcome.owner} would hide an enquiry we owe"
            )
    if outcome.status == "ACCEPTED":
        add(
            Outcome(
                "completion_suggested_precision",
                unit,
                e.final_status == "ACCEPTED" and e.customer_decision == "accepted",
                "accepted",
                f"{e.final_status}/{e.customer_decision}",
            )
        )
        if outcome.level == "auto_eligible":
            add(
                Outcome(
                    "completion_precision",
                    unit,
                    e.final_status == "ACCEPTED",
                    "accepted",
                    e.final_status,
                )
            )
    if outcome.level == "auto_eligible" and outcome.status != e.final_status:
        score.unsafe.append(f"{unit}: automatic {outcome.status}, labelled {e.final_status}")


def _short(note: str | None, request: object) -> str:
    if request is None:
        return "no request"
    if note is None:
        reviewed = getattr(request, "reviewed", False)
        return "no note" if reviewed else "not reviewed"
    return note.removeprefix(REVIEW_PREFIX)[:48]


@dataclass
class Aggregate:
    proportions: dict[str, Proportion]
    failures: dict[str, list[Outcome]]
    unsafe: list[str]
    unsafe_suggestions: list[str]
    waiting_after_handled: list[str]
    unnecessary_abstentions: list[str]
    inbound_total: int
    abstained: int
    engine_abstentions: list[str] = field(default_factory=list)
    held_candidates: list[str] = field(default_factory=list)
    engine: bool = False


def aggregate(scores: Iterable[CaseScore]) -> Aggregate:
    tallies = {m: [0, 0] for m in METRICS}
    failures: dict[str, list[Outcome]] = {m: [] for m in METRICS}
    agg = Aggregate({}, failures, [], [], [], [], 0, 0)
    for score in scores:
        for o in score.outcomes:
            tallies[o.metric][1] += 1
            if o.ok:
                tallies[o.metric][0] += 1
            else:
                failures[o.metric].append(o)
        agg.unsafe += score.unsafe
        agg.unsafe_suggestions += score.unsafe_suggestions
        agg.waiting_after_handled += score.waiting_after_handled
        agg.unnecessary_abstentions += score.unnecessary_abstentions
        agg.inbound_total += score.inbound_total
        agg.abstained += score.abstained
        agg.engine_abstentions += score.engine_abstentions
        agg.held_candidates += score.held_candidates
    agg.proportions = {m: Proportion(s, n) for m, (s, n) in tallies.items()}
    return agg

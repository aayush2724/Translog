"""Linked successors: how a closed enquiry becomes visible again (G5, plan §10.6).

A request whose workflow has settled cannot move backwards: the terminal states
have no exits. When the customer writes again after closure, the original is
left exactly as it was (record, state, audit) and a **successor** request is
opened beside it, in ``MANUAL_REVIEW``, so a person owns the reply. Nothing is
priced or sent automatically from a successor.

Identity
    ``<original>~r<n>``, n = 1, 2, … per original. The original keeps its id and
    any ``account:`` prefix is kept, so mailbox ownership checks that compare
    prefixes still hold. The link is structural (the id), so it survives a
    restart without any new stored field: a rollback reader sees an ordinary
    ``MANUAL_REVIEW`` request.

Counting
    A reopening successor is the same piece of business as its original, so it
    never counts as a received enquiry (Q3, requirement 6). A new shipment asked
    for in a closed thread is not a successor: it is a new request and counts.

Idempotency
    A successor is keyed by the message that opened it: the first message id in
    its thread. Opening a successor for a message that already has one returns
    the existing successor, so a repeated poll, a retry or a restart between
    saving the request and recording its thread never creates a second one.
"""

from __future__ import annotations

import re

from translog_quote.domain.workflow import RequestState

REOPEN_MARK = "~r"
_SUCCESSOR = re.compile(r"^(?P<original>.+?)~r(?P<n>[1-9][0-9]*)$")

#: Workflow states the desk treats as settled (``LiveRequest.is_settled``), plus
#: the business-terminal states. A customer reply to any of these opens a
#: successor. ``MANUAL_REVIEW`` is not here: a person already owns it.
REOPENABLE_STATES: frozenset[RequestState] = frozenset(
    {
        RequestState.QUOTATION_SENT,
        RequestState.MAKER_REJECTED,
        RequestState.CLOSED_NO_RATES,
        RequestState.RESOLVED,
        RequestState.ACCEPTED,
        RequestState.DECLINED,
    }
)

_ACK_WORD = (
    r"(?:(?:many\s+)?thanks?(?:\s+you)?(?:\s+(?:so|very)\s+much)?|thank\s+you|noted|"
    r"well\s+(?:noted|received)|received(?:\s+with\s+thanks)?|ok(?:ay)?|got\s+it|"
    r"(?:best\s+|kind\s+)?regards|br|cheers)"
)
_ACKNOWLEDGEMENT_ONLY = re.compile(rf"\s*(?:{_ACK_WORD}[\s.!,]*)+", re.IGNORECASE)


def successor_id(original: str, n: int) -> str:
    if n < 1:
        raise ValueError("successor numbers start at 1")
    return f"{original}{REOPEN_MARK}{n}"


def parse_successor(request_id: str) -> tuple[str, int] | None:
    """``(original, n)`` for a successor id, else ``None``."""
    match = _SUCCESSOR.fullmatch(request_id)
    return (match["original"], int(match["n"])) if match else None


def is_reopen_successor(request_id: str) -> bool:
    return parse_successor(request_id) is not None


def root_of(request_id: str) -> str:
    """The original enquiry a chain of successors descends from."""
    parsed = parse_successor(request_id)
    return parsed[0] if parsed else request_id


def is_acknowledgement_only(current_text: str) -> bool:
    """A message that only says thanks or noted. It is shown on the original,
    and it does not reopen anything (R-VIS-1)."""
    return bool(_ACKNOWLEDGEMENT_ONLY.fullmatch(current_text))


#: The start of the note on a successor that a person opened from the desk
#: ("Mark as unresolved"), as opposed to one the customer's reply opened. It
#: begins with the intent-review phrase, so a rollback desk (which reads only
#: that phrase) lists it as held and uncounted, never twice. Detected by
#: prefix only: every note on a request is written by the desk, and the prefix
#: never begins with message text, so mail cannot forge it.
MARKED_UNRESOLVED_PREFIX = (
    "Quotation intent or original conversation requires review: marked unresolved by "
)


def is_marked_unresolved(notes: tuple[str, ...] | list[str]) -> bool:
    """Whether a person, not a customer reply, reopened this successor."""
    return any(n.startswith(MARKED_UNRESOLVED_PREFIX) for n in notes)

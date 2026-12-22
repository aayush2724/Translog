"""The one definition of M5-S2/M5-S3 shadow key names, shared by the writer and the reader.

All keys are account-scoped and live under ``ci:ishadow*``, outside every hash the
rollback fence, ``commit_decision`` and ``ci_dump`` read, and nothing in the code base
lists keys by pattern (the production user refuses ``SCAN`` and ``KEYS`` anyway):

* ``<ns>:<account>:ci:ishadow-inspections:<day>``  daily budget counter (integer)
* ``<ns>:<account>:ci:ishadow:<day>:<digest>``     one record, ``SET ... EX``
* ``<ns>:<account>:ci:ishadow-index:<day>``        sorted set, ``<13-digit ms>:<digest>``, score 0
* ``<ns>:<account>:ci:ishadow-verdicts:<day>``     hash, ``<digest>:<reviewer hash>`` -> JSON
"""

from __future__ import annotations

import hashlib
from datetime import datetime  # noqa: TC003 - a runtime parameter type

from translog_quote.adapters.store.redis import STORE_NAMESPACE

DAY_FORMAT = "%Y%m%d"


def shadow_account(account_id: str) -> str:
    """The account label of a key. The writer is given ``LiveSession.account.state_id``
    (empty without an account), and so must every reader: a hosted slot's ``state_id``
    carries an address hash, so a slot handed to another person never sees old records."""
    return account_id or "default"


def message_digest(message_id: str) -> str:
    return hashlib.sha256(message_id.encode("utf-8")).hexdigest()[:24]


def reviewer_hash(reviewer: str) -> str:
    return hashlib.sha256(reviewer.strip().casefold().encode("utf-8")).hexdigest()[:16]


def index_member(at: datetime, digest: str) -> str:
    return f"{int(at.timestamp() * 1000):013d}:{digest}"


def _prefix(account_id: str) -> str:
    return f"{STORE_NAMESPACE}:{shadow_account(account_id)}:ci:"


def charge_prefix(account_id: str) -> str:
    return f"{_prefix(account_id)}ishadow-inspections:"


def record_prefix(account_id: str) -> str:
    return f"{_prefix(account_id)}ishadow:"


def record_key(account_id: str, day: str, digest: str) -> str:
    return f"{record_prefix(account_id)}{day}:{digest}"


def index_key(account_id: str, day: str) -> str:
    return f"{_prefix(account_id)}ishadow-index:{day}"


def verdicts_key(account_id: str, day: str) -> str:
    return f"{_prefix(account_id)}ishadow-verdicts:{day}"

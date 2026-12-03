"""Failure taxonomy (docs/architecture.md §12).

Business *outcomes* are result types, not exceptions: an incomplete shipment, an
empty eligible-rate set, a maker rejection and a client decline are all the
workflow behaving correctly. Only the classes below are raised, and each one means
the surrounding infrastructure or a contract is broken.
"""

from translog_quote.errors.taxonomy import (
    AutomationPaused,
    AutomationStateUnavailable,
    ContractViolation,
    ExtractionUnavailable,
    GmailAuthorizationRevoked,
    IllegalTransition,
    OutboundUnavailable,
    PermanentFailure,
    TransientFailure,
    TranslogError,
    UnresolvedLocation,
    WebCargoSessionLost,
    WebCargoUnreachable,
)

__all__ = [
    "AutomationPaused",
    "AutomationStateUnavailable",
    "ContractViolation",
    "ExtractionUnavailable",
    "GmailAuthorizationRevoked",
    "IllegalTransition",
    "OutboundUnavailable",
    "PermanentFailure",
    "TransientFailure",
    "TranslogError",
    "UnresolvedLocation",
    "WebCargoSessionLost",
    "WebCargoUnreachable",
]

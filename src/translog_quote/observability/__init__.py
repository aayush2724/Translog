"""Logging setup.

Two distinct streams. This module owns the *application log* — developer
diagnostics, freeform, discardable. The *audit trail* is a different thing
entirely and lives in `pipeline.audit`.

Never log a secret, a credential or a raw API key.
"""

from translog_quote.observability.logging import (
    configure_logging,
    describe_failure,
    get_logger,
    safe_id,
)

__all__ = ["configure_logging", "describe_failure", "get_logger", "safe_id"]

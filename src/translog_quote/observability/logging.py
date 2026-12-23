"""Application logging."""

from __future__ import annotations

import logging
import re
import sys
import traceback

_CONFIGURED = False


def configure_logging(level: str = "INFO") -> None:
    """Configure the root logger once. Idempotent."""
    global _CONFIGURED
    if _CONFIGURED:
        return

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s"))
    root = logging.getLogger("translog_quote")
    root.setLevel(level)
    root.handlers = [handler]
    root.propagate = False
    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"translog_quote.{name}")


#: The shapes the desk mints: a slot (``a``, ``account-b``), or a request id
#: (``R-GMAIL-1a2b3c4d5e``) with an optional slot prefix (``account-b:R-…``).
_SLOT = r"[a-z0-9][a-z0-9-]{0,31}"
_SAFE_ID = re.compile(rf"(?:{_SLOT}:)?R-[A-Za-z0-9-]{{1,64}}|{_SLOT}")


def safe_id(value: object) -> str:
    """A slot or request id from a request body, fit for a log line, or a placeholder.

    Only the shapes the desk mints pass; anything else (an address, a sentence,
    a key or token pasted into the wrong field) is logged as ``<invalid>``."""
    if value is None:
        return "-"
    return value if isinstance(value, str) and _SAFE_ID.fullmatch(value) else "<invalid>"


def _where(frame: traceback.FrameSummary) -> str:
    path = frame.filename.replace("\\", "/")
    for marker in ("/translog_quote/", "/site-packages/"):
        if marker in path:
            path = path.rsplit(marker, 1)[1]
            break
    else:
        path = path.rsplit("/", 1)[-1]
    return f"{path}:{frame.lineno} in {frame.name}"


def describe_failure(exc: BaseException) -> str:
    """What failed and where, never what the exception says.

    Exception text can carry client correspondence, operator input or provider
    detail (pydantic's includes the offending input), so only code facts are
    kept: the class, the innermost frame in this package, the innermost frame
    overall when that is elsewhere (a library), and the class of the cause.
    """
    frames = traceback.extract_tb(exc.__traceback__)
    ours = [f for f in frames if "/translog_quote/" in f.filename.replace("\\", "/")]
    parts = [type(exc).__name__]
    if ours:
        parts.append(f"at {_where(ours[-1])}")
    if frames and (not ours or frames[-1] is not ours[-1]):
        parts.append(f"raised in {_where(frames[-1])}")
    cause = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    if cause is not None:
        parts.append(f"(cause: {type(cause).__name__})")
    return " ".join(parts)

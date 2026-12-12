"""An approved drift baseline for the intent shadow (plan §18.4).

Versioned and append-only: a new baseline is a new version that names the one
it supersedes, and it is set current only by an explicit, attributed action
that states which version it expects to replace. Content-free: rates, counts,
and each message's reading class keyed by message id. No span or text.
"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 - pydantic resolves the annotation at runtime

from pydantic import BaseModel, ConfigDict, Field

BASELINE_SCHEMA_VERSION = 1
CURRENT_FIELD = "current"


class DriftBaseline(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = BASELINE_SCHEMA_VERSION
    version: str
    supersedes: str | None = None
    window_since: datetime | None = None
    window_until: datetime | None = None
    model_id: str | None = None
    prompt_version: str = ""
    created_at: datetime
    approved_by: str
    reason: str = Field(min_length=1, max_length=500)
    readings: int = 0
    metrics: dict[str, float | None] = {}
    classes: dict[str, str] = {}

"""Loading a conversation dataset, with manifest integrity.

A dataset is a directory holding ``manifest.json`` and ``cases/*.json``. The
manifest names the dataset version, the schema version and the SHA-256 of every
case file. Loading refuses a missing, extra or altered file, so a score always
names exactly what was scored (requirement 5: a material dataset change
invalidates earlier evidence).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

from translog_quote.evaluation.conversation.schema import (
    DATASET_SCHEMA_VERSION,
    ConversationCase,
)

if TYPE_CHECKING:
    from pathlib import Path


class Manifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    dataset_version: str
    schema_version: int
    description: str = ""
    files: dict[str, str]
    """Case file name (relative to ``cases/``) -> SHA-256 hex digest."""


class DatasetIntegrityError(ValueError):
    """The dataset on disk does not match its manifest."""


@dataclass(frozen=True)
class Dataset:
    manifest: Manifest
    cases: tuple[ConversationCase, ...]
    digest: str
    """SHA-256 over the sorted (name, file digest) pairs: the dataset's identity."""


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def dataset_digest(files: dict[str, str]) -> str:
    joined = "\n".join(f"{name} {digest}" for name, digest in sorted(files.items()))
    return hashlib.sha256(joined.encode()).hexdigest()


def build_manifest(root: Path, *, dataset_version: str, description: str = "") -> Manifest:
    """A manifest for the case files currently on disk (used when freezing)."""
    files = {p.name: file_digest(p) for p in sorted((root / "cases").glob("*.json"))}
    return Manifest(
        dataset_version=dataset_version,
        schema_version=DATASET_SCHEMA_VERSION,
        description=description,
        files=files,
    )


def load_dataset(root: Path) -> Dataset:
    manifest = Manifest.model_validate_json((root / "manifest.json").read_text())
    if manifest.schema_version != DATASET_SCHEMA_VERSION:
        raise DatasetIntegrityError(
            f"manifest schema {manifest.schema_version} != {DATASET_SCHEMA_VERSION}"
        )
    on_disk = {p.name for p in (root / "cases").glob("*.json")}
    listed = set(manifest.files)
    if on_disk != listed:
        raise DatasetIntegrityError(
            f"case files differ from manifest: missing {sorted(listed - on_disk)}, "
            f"unlisted {sorted(on_disk - listed)}"
        )
    cases = []
    for name in sorted(listed):
        path = root / "cases" / name
        if file_digest(path) != manifest.files[name]:
            raise DatasetIntegrityError(f"{name} does not match its manifest digest")
        case = ConversationCase.model_validate(json.loads(path.read_text()))
        if f"{case.case_id}.json" != name:
            raise DatasetIntegrityError(f"{name} holds case {case.case_id}")
        cases.append(case)
    return Dataset(manifest, tuple(cases), dataset_digest(manifest.files))

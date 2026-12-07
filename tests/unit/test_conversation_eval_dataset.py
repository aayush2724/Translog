"""The conversation dataset: schema rules, manifest integrity, synthetic-only fixtures."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError

from translog_quote.evaluation.conversation.dataset import (
    DatasetIntegrityError,
    build_manifest,
    load_dataset,
)
from translog_quote.evaluation.conversation.schema import (
    DATASET_SCHEMA_VERSION,
    ConversationCase,
    Provenance,
)

DATASET = Path(__file__).resolve().parents[1] / "fixtures" / "conversations"


@pytest.fixture
def copy(tmp_path: Path) -> Path:
    target = tmp_path / "ds"
    shutil.copytree(DATASET, target)
    return target


def _raw(name: str = "REG-001.json") -> dict[str, object]:
    return json.loads((DATASET / "cases" / name).read_text())


def test_the_committed_dataset_loads_and_matches_its_manifest() -> None:
    dataset = load_dataset(DATASET)
    assert dataset.manifest.schema_version == DATASET_SCHEMA_VERSION
    assert len(dataset.cases) == len(dataset.manifest.files) > 0
    assert build_manifest(DATASET, dataset_version="x").files == dataset.manifest.files


def test_every_committed_case_is_synthetic_and_never_claims_human_review() -> None:
    for case in load_dataset(DATASET).cases:
        assert case.provenance.kind == "synthetic"
        assert case.provenance.label_source == "author_specified_synthetic"


def test_fixture_addresses_use_reserved_example_domains_only() -> None:
    for case in load_dataset(DATASET).cases:
        for message in case.messages:
            for address in (message.sender, *message.to, *message.cc):
                assert address.endswith(".example"), (case.case_id, address)


def test_an_altered_case_file_is_refused(copy: Path) -> None:
    path = copy / "cases" / "REG-001.json"
    path.write_text(path.read_text().replace("2.85", "2.95"))
    with pytest.raises(DatasetIntegrityError, match="digest"):
        load_dataset(copy)


def test_an_unlisted_case_file_is_refused(copy: Path) -> None:
    shutil.copy(copy / "cases" / "REG-001.json", copy / "cases" / "REG-999.json")
    with pytest.raises(DatasetIntegrityError, match="unlisted"):
        load_dataset(copy)


def test_a_missing_case_file_is_refused(copy: Path) -> None:
    (copy / "cases" / "REG-001.json").unlink()
    with pytest.raises(DatasetIntegrityError, match="missing"):
        load_dataset(copy)


def test_a_synthetic_case_cannot_claim_human_labels() -> None:
    with pytest.raises(ValidationError, match="cannot claim human labelling"):
        Provenance(kind="synthetic", author="a", label_source="human_double_adjudicated")


def test_a_real_case_needs_recorded_human_labels() -> None:
    with pytest.raises(ValidationError, match="needs recorded human labels"):
        Provenance(
            kind="authorized_redacted", author="a", label_source="author_specified_synthetic"
        )


def test_unknown_fields_are_refused() -> None:
    raw = _raw()
    raw["surprise"] = 1
    with pytest.raises(ValidationError):
        ConversationCase.model_validate(raw)


def test_an_unknown_schema_version_is_refused() -> None:
    raw = _raw()
    raw["schema_version"] = DATASET_SCHEMA_VERSION + 1
    with pytest.raises(ValidationError, match="not supported"):
        ConversationCase.model_validate(raw)


def test_a_reference_to_an_unknown_message_key_is_refused() -> None:
    raw = _raw()
    raw["messages"][2]["in_reply_to"] = "nonexistent"  # type: ignore[index]
    with pytest.raises(ValidationError, match="unknown reference"):
        ConversationCase.model_validate(raw)


def test_an_expected_followup_needs_an_enquiry() -> None:
    raw = _raw()
    raw["expected"]["inbound"][1].pop("enquiry")  # type: ignore[index]
    with pytest.raises(ValidationError, match="enquiry must be set"):
        ConversationCase.model_validate(raw)


def test_messages_out_of_time_order_are_refused() -> None:
    raw = _raw()
    messages = raw["messages"]
    messages[0]["at"], messages[1]["at"] = messages[1]["at"], messages[0]["at"]  # type: ignore[index]
    with pytest.raises(ValidationError, match="time order"):
        ConversationCase.model_validate(raw)

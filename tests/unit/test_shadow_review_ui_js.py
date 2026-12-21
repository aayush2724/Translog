"""The M5-S3 reviewer page, driven as JavaScript under node (``tests/js/shadow_review_ui.test.js``).
The node suite is skipped where node is unavailable; the page checks below always run."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "tests" / "js" / "shadow_review_ui.test.js"
STATIC = ROOT / "src" / "translog_quote" / "interface" / "web" / "static"

requires_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is not installed; the reviewer-UI suite cannot run"
)


def test_the_harness_and_the_three_assets_are_present() -> None:
    assert HARNESS.is_file()
    for name in ("shadow-review.html", "shadow-review.js", "shadow-review.css"):
        assert (STATIC / name).is_file(), name


def test_the_page_script_never_builds_markup_or_polls() -> None:
    code = "\n".join(
        line
        for line in (STATIC / "shadow-review.js").read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith(("*", "/*", "//"))
    )
    for banned in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "eval(",
        "setInterval",
        "setTimeout",
    ):
        assert banned not in code, banned


@requires_node
def test_the_reviewer_page_script_behaves() -> None:
    result = subprocess.run(  # noqa: S603 - a fixed path, no shell, no user input
        [shutil.which("node") or "node", str(HARNESS)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"\n{result.stdout}\n{result.stderr}"
    assert result.stdout.count("  ok   ") >= 12, result.stdout

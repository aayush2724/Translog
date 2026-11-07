"""The employee mailbox-connection page, driven as JavaScript under node (see
``tests/js/onboard_ui.test.js``). Skipped where node is unavailable."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

HARNESS = Path(__file__).resolve().parents[1] / "js" / "onboard_ui.test.js"

requires_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is not installed; the onboarding-UI suite cannot run"
)


def test_the_harness_is_present() -> None:
    assert HARNESS.is_file(), f"no JavaScript test harness at {HARNESS}"


@requires_node
def test_the_onboarding_page_behaves() -> None:
    result = subprocess.run(  # noqa: S603 - a fixed path, no shell, no user input
        [shutil.which("node") or "node", str(HARNESS)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"\n{result.stdout}\n{result.stderr}"
    assert result.stdout.count("  ok   ") >= 10, result.stdout

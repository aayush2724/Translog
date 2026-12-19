"""The closed signup page, driven as JavaScript under node (see ``tests/js/signup_ui.test.js``).
The node suite is skipped where node is unavailable; the page checks below always run."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "tests" / "js" / "signup_ui.test.js"
HTML = ROOT / "src" / "translog_quote" / "interface" / "web" / "static" / "signup.html"

requires_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is not installed; the signup-UI suite cannot run"
)


def test_the_harness_is_present() -> None:
    assert HARNESS.is_file(), f"no JavaScript test harness at {HARNESS}"


def test_the_page_says_registration_is_closed_and_still_carries_the_ids_its_script_needs() -> None:
    html = HTML.read_text(encoding="utf-8")
    assert "Registration is temporarily closed" in html
    assert re.search(r'<form id="signup-form"[^>]*\bhidden\b', html)
    for needed in ("signup-error", "signup-submit", "signup-username", "signup-password"):
        assert f'id="{needed}"' in html
    assert 'href="/login"' in html  # registered operators are pointed at sign-in


@requires_node
def test_the_signup_page_script_behaves_against_the_closed_page() -> None:
    result = subprocess.run(  # noqa: S603 - a fixed path, no shell, no user input
        [shutil.which("node") or "node", str(HARNESS)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"\n{result.stdout}\n{result.stderr}"
    assert result.stdout.count("  ok   ") >= 5, result.stdout

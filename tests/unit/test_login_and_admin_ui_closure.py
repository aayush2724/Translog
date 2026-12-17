"""UI wording while registration and password reset are closed (login page, admin console)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src" / "translog_quote" / "interface" / "web" / "static"
HARNESS = ROOT / "tests" / "js" / "admin_reset_ui.test.js"

requires_node = pytest.mark.skipif(
    shutil.which("node") is None,
    reason="node is not installed; the admin reset UI suite cannot run",
)


def test_the_login_page_no_longer_points_at_signup() -> None:
    html = (STATIC / "login.html").read_text(encoding="utf-8")
    assert "/signup" not in html
    assert "Set your password" not in html
    assert "Registration is temporarily closed" in html
    assert "Password resets are temporarily unavailable" in html
    # the sign-in form and the script's ids are untouched
    for needed in ("login-form", "login-submit", "forgot-link", "forgot-info"):
        assert f'id="{needed}"' in html


def test_no_other_served_page_offers_the_signup_route() -> None:
    for page in STATIC.glob("*.html"):
        if page.name == "signup.html":
            continue
        assert 'href="/signup"' not in page.read_text(encoding="utf-8"), page.name


@requires_node
def test_the_admin_console_reset_control_is_disabled_and_labelled() -> None:
    result = subprocess.run(  # noqa: S603 - a fixed path, no shell, no user input
        [shutil.which("node") or "node", str(HARNESS)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"\n{result.stdout}\n{result.stderr}"
    assert result.stdout.count("  ok   ") == 3, result.stdout


def test_the_admin_console_no_longer_tells_operators_to_use_signup() -> None:
    for name in ("admin.html", "admin.js"):
        text = (STATIC / name).read_text(encoding="utf-8")
        assert "/signup" not in text, name

"""``deploy/railway/`` stays consistent with the worker's runtime contract.

The Railway files are configuration that executes: a drift between the
entrypoint's restart wait and the Redis lock TTL, or between the pinned
Playwright wheel and the base image's browsers, would surface only as a
production restart loop or a browser that fails to launch. These tests pin
the invariants the systemd unit documents, against the same settings defaults
the worker reads.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from translog_quote.config.settings import QueueSettings

ROOT = Path(__file__).resolve().parents[2]
RAILWAY = ROOT / "deploy" / "railway"
WEB_CONFIG = RAILWAY / "web.railway.json"
WORKER_CONFIG = RAILWAY / "worker.railway.json"
ENTRYPOINTS = (RAILWAY / "web-entrypoint.sh", RAILWAY / "worker-entrypoint.sh")
HELPERS = (RAILWAY / "pack-secret-files.sh", RAILWAY / "pack-browser-profile.sh")

#: The systemd unit's TimeoutStopSec: how long a warm shutdown may take.
STOP_TIMEOUT_SECONDS = 200


def _load(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def test_both_services_build_from_their_own_dockerfile_as_a_single_replica() -> None:
    for config in (WEB_CONFIG, WORKER_CONFIG):
        data = _load(config)
        assert data["build"]["builder"] == "DOCKERFILE", config.name
        assert (ROOT / data["build"]["dockerfilePath"]).is_file(), config.name
        assert data["deploy"]["numReplicas"] == 1, config.name
        assert data["deploy"]["restartPolicyType"] == "ON_FAILURE", config.name


def test_web_service_is_healthchecked_on_the_liveness_route() -> None:
    deploy = _load(WEB_CONFIG)["deploy"]
    assert deploy["healthcheckPath"] == "/health"


def test_worker_has_no_http_healthcheck_and_drains_longer_than_a_warm_shutdown() -> None:
    deploy = _load(WORKER_CONFIG)["deploy"]
    assert "healthcheckPath" not in deploy
    assert deploy["overlapSeconds"] == 0
    assert deploy["drainingSeconds"] >= STOP_TIMEOUT_SECONDS
    assert deploy["drainingSeconds"] > QueueSettings().worker_lock_ttl_seconds


def test_worker_entrypoint_waits_out_the_lock_ttl_before_a_restart() -> None:
    text = (RAILWAY / "worker-entrypoint.sh").read_text(encoding="utf-8")
    match = re.search(r"TRANSLOG_RESTART_WAIT_SECONDS:-(\d+)", text)
    assert match is not None
    assert int(match.group(1)) > QueueSettings().worker_lock_ttl_seconds


def test_worker_entrypoint_honours_the_exit_code_contract() -> None:
    text = (RAILWAY / "worker-entrypoint.sh").read_text(encoding="utf-8")
    assert "78)" in text, "needs-login must park, never restart-loop"
    assert "trap forward TERM INT" in text, "SIGTERM must reach the Python worker"
    assert "--login" in text, "login mode must reuse the worker's own --login"


def test_playwright_pin_matches_the_worker_base_image() -> None:
    pinned = re.search(r"^playwright==(\S+)", (RAILWAY / "constraints.txt").read_text(), re.M)
    assert pinned is not None
    dockerfile = (RAILWAY / "Dockerfile.worker").read_text(encoding="utf-8")
    assert f"mcr.microsoft.com/playwright/python:v{pinned.group(1)}-" in dockerfile


def test_scripts_are_executable_and_parse() -> None:
    bash = shutil.which("bash")
    for script in (*ENTRYPOINTS, *HELPERS):
        assert os.access(script, os.X_OK), script.name
        if bash is not None:
            subprocess.run([bash, "-n", str(script)], check=True)
    if bash is None:
        pytest.skip("bash not available; syntax check skipped")


@pytest.mark.parametrize("flag", ["true", "TRUE", "1", "yes", "on"])
def test_historical_entrypoint_preserves_files_without_provisioning_gmail(
    tmp_path: Path,
    flag: str,
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    # Exercise the unprivileged entrypoint regardless of the test runner UID.
    identity = fake_bin / "id"
    identity.write_text("#!/bin/sh\necho 1000\n")
    identity.chmod(0o755)
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    marker = secrets / "preserved-marker"
    marker.write_text("preserve existing volume contents")
    accounts = tmp_path / "accounts"
    env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "TRANSLOG_DEMO__MAINTENANCE_READ_ONLY": flag,
        "TRANSLOG_SECRET_FILES_DIR": str(secrets),
        "TRANSLOG_GMAIL__ACCOUNTS_DIR": str(accounts),
        "TRANSLOG_SECRET_FILES_TGZ_B64": "invalid-bundle-tripwire",
    }
    result = subprocess.run(
        ["bash", str(RAILWAY / "web-entrypoint.sh"), "/bin/true"],
        env=env,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert marker.read_text() == "preserve existing volume contents"
    assert not accounts.exists()
    assert list(secrets.iterdir()) == [marker]


def test_dockerignore_keeps_secrets_and_sessions_out_of_the_image() -> None:
    lines = {
        line.strip() for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    }
    for required in (".secrets/", ".browser/", ".env", ".env.*", "docs/ai/"):
        assert required in lines, required


# --- the pip install is retried as a whole, and bounded ------------------------------

DOCKERFILES = (RAILWAY / "Dockerfile.worker", RAILWAY / "Dockerfile.web")


def _pip_install_script(dockerfile: Path) -> str:
    """The shell of the ``RUN`` instruction that installs the package, with
    Dockerfile line continuations joined back into one command line."""
    text = dockerfile.read_text(encoding="utf-8")
    match = re.search(r"^RUN (for attempt in .*?exit 1)$", text, re.M | re.S)
    assert match is not None, f"{dockerfile.name}: no retried pip install"
    return match.group(1).replace("\\\n", " ")


def _run_with_fake_pip(tmp_path: Path, script: str, *, failures: int) -> tuple[int, int]:
    """Run ``script`` with a ``pip`` that fails ``failures`` times then succeeds,
    and a ``sleep`` that returns at once. Returns (exit code, pip calls)."""
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not available")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    (bin_dir / "pip").write_text(
        "#!/bin/sh\n"
        f'n=$(cat "{calls}" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "{calls}"\n'
        f'[ "$n" -gt {failures} ]\n',
        encoding="utf-8",
    )
    (bin_dir / "sleep").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    for tool in ("pip", "sleep"):
        (bin_dir / tool).chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    # The Dockerfile's RUN uses /bin/sh; `sh` is the same here.
    done = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603, S607
    return done.returncode, int(calls.read_text(encoding="utf-8"))


@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: p.name)
def test_pip_install_survives_transient_failures(dockerfile: Path, tmp_path: Path) -> None:
    """Two cut-short downloads in a row (as on 2026-10-17 and -19) no longer
    fail the build: the third attempt installs."""
    code, calls = _run_with_fake_pip(tmp_path, _pip_install_script(dockerfile), failures=2)

    assert (code, calls) == (0, 3)


@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: p.name)
def test_pip_install_stops_after_three_attempts(dockerfile: Path, tmp_path: Path) -> None:
    """A real problem (a bad pin, PyPI down) still fails the build, after three tries."""
    code, calls = _run_with_fake_pip(tmp_path, _pip_install_script(dockerfile), failures=99)

    assert (code, calls) == (1, 3)


@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: p.name)
def test_pip_install_runs_once_when_it_succeeds(dockerfile: Path, tmp_path: Path) -> None:
    code, calls = _run_with_fake_pip(tmp_path, _pip_install_script(dockerfile), failures=0)

    assert (code, calls) == (0, 1)


@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: p.name)
def test_pip_also_retries_each_connection(dockerfile: Path) -> None:
    text = dockerfile.read_text(encoding="utf-8")
    assert "PIP_RETRIES=10" in text
    assert "PIP_DEFAULT_TIMEOUT=60" in text
    assert "PIP_NO_CACHE_DIR=1" in text  # a retry must not reuse a cut-short download

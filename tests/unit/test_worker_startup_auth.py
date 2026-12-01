"""Worker startup authenticates the ONE live browser context, in-process.

Option 1: the operator signs in on the same persistent context the worker
serves from — there is no separate login process whose exit would drop the
in-memory session cookie. These pin the wiring:

- the bootstrap gate delegates to the browser adapter and no-ops otherwise;
- `--login` runs the worker with interactive auth, in the SAME process, and
  never prints a premature "session saved".

All fakes — no Playwright, no Redis, no WebCargo.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.unit.test_browser_manager import FakeHandle, Launcher
from tests.unit.test_webcargo_adapter import adapter_over
from tests.unit.test_webcargo_extraction import FakeDriver

from translog_quote import bootstrap
from translog_quote.adapters.webcargo.browser import SessionState


def test_the_gate_is_a_noop_for_a_provider_that_needs_no_browser() -> None:
    class Simple:
        adapter_id = "mock"

        def search(self, query: object) -> object:  # pragma: no cover - never called
            raise AssertionError

    # No adapter, no browser, no error: the gate simply does not apply.
    bootstrap.ensure_worker_session_authenticated(Simple(), interactive=True)  # type: ignore[arg-type]


def test_the_gate_authenticates_the_webcargo_adapter_on_its_live_context() -> None:
    handle = FakeHandle(1)
    launcher = Launcher(handle)
    adapter, _ = adapter_over(launcher, [FakeDriver(authenticated=True)])

    bootstrap.ensure_worker_session_authenticated(adapter, interactive=True, prompt=lambda _m: "")

    assert launcher.calls == 1
    assert not handle.closed  # context stays alive for the worker to serve on
    assert adapter._manager.state is SessionState.READY  # noqa: SLF001


def test_login_flag_runs_the_worker_with_interactive_auth_in_one_process(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from translog_quote.interface.worker import __main__ as entry
    from translog_quote.interface.worker import main as worker_main

    seen: dict[str, Any] = {}
    monkeypatch.setattr(
        bootstrap, "load_settings", lambda env_file=None: SimpleNamespace(log_level="INFO")
    )
    monkeypatch.setattr(
        worker_main,
        "run_worker",
        lambda settings, *, interactive_login=False: (
            seen.update(interactive=interactive_login),
            0,
        )[1],
    )

    assert entry.main(["--login"]) == 0
    assert seen["interactive"] is True
    # the old, misleading unconditional success message is gone:
    assert "Session saved" not in capsys.readouterr().out


def test_without_login_the_worker_expects_an_already_authenticated_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from translog_quote.interface.worker import __main__ as entry
    from translog_quote.interface.worker import main as worker_main

    seen: dict[str, Any] = {}
    monkeypatch.setattr(
        bootstrap, "load_settings", lambda env_file=None: SimpleNamespace(log_level="INFO")
    )
    monkeypatch.setattr(
        worker_main,
        "run_worker",
        lambda settings, *, interactive_login=False: (
            seen.update(interactive=interactive_login),
            0,
        )[1],
    )

    assert entry.main([]) == 0
    assert seen["interactive"] is False


def test_the_worker_entry_point_configures_application_logging_before_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without this every `_log.info` on the worker path was dropped — the package
    logger had no handler — and the journal for the 2026-10-12 22:53 IST start held
    nothing between systemd's start line and the shutdown traceback. Same wiring
    as the web entry point: configure from `settings.log_level`, then run."""
    from translog_quote import observability
    from translog_quote.interface.worker import __main__ as entry
    from translog_quote.interface.worker import main as worker_main

    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(
        bootstrap, "load_settings", lambda env_file=None: SimpleNamespace(log_level="DEBUG")
    )
    monkeypatch.setattr(
        observability, "configure_logging", lambda level: seen.append((str(level), "configured"))
    )
    monkeypatch.setattr(
        worker_main,
        "run_worker",
        lambda settings, *, interactive_login=False: (seen.append(("run", "ran")), 0)[1],
    )

    assert entry.main([]) == 0
    assert seen == [("DEBUG", "configured"), ("run", "ran")]


def test_read_only_maintenance_worker_exits_before_opening_runtime_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from translog_quote.config import Settings
    from translog_quote.interface.worker import main as worker_main

    base = Settings(_env_file=None)
    settings = base.model_copy(
        update={"demo": base.demo.model_copy(update={"maintenance_read_only": True})}
    )
    monkeypatch.setattr(
        worker_main,
        "acquire_worker_lock",
        lambda _: pytest.fail("maintenance worker must not open Redis or acquire its lock"),
    )

    assert worker_main.run_worker(settings) == 0


@pytest.mark.parametrize("maintenance_value", ("true", "True", "1", "yes", " true ", "typo"))
def test_worker_entrypoint_parks_before_touching_profile_or_starting_xvfb(
    maintenance_value: str,
) -> None:
    entrypoint = Path(__file__).parents[2] / "deploy/railway/worker-entrypoint.sh"
    env = {"TRANSLOG_DEMO__MAINTENANCE_READ_ONLY": maintenance_value, "PATH": ""}
    result = subprocess.run(
        ["/bin/bash", str(entrypoint)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 0
    assert "parked before volume or queue access" in result.stderr

@pytest.mark.parametrize(
    "overrides",
    [
        {"TRANSLOG_WORKER_LOGIN": "1"},
        {"TRANSLOG_QUEUE__REDIS_URL": "redis://production.invalid:6379/0"},
        {"TRANSLOG_WORKER_VERIFY_REDIS_URL": ""},
        {"TRANSLOG_WEBCARGO__MODE": "mock"},
        {"TRANSLOG_GMAIL__SEND_ENABLED": "true"},
    ],
)
def test_verification_entrypoint_rejects_unsafe_configuration(overrides):
    endpoint = "redis://translog-worker-test-redis.railway.internal:6379/0"
    env = {
        "PATH": "",
        "TRANSLOG_WORKER_VERIFY": "1",
        "TRANSLOG_WORKER_LOGIN": "0",
        "TRANSLOG_QUEUE__REDIS_URL": endpoint,
        "TRANSLOG_WORKER_VERIFY_REDIS_URL": endpoint,
        "TRANSLOG_WEBCARGO__MODE": "browser",
        "TRANSLOG_GMAIL__SEND_ENABLED": "false",
    }
    env.update(overrides)
    entrypoint = Path(__file__).parents[2] / "deploy/railway/worker-entrypoint.sh"
    result = subprocess.run(["/bin/bash", str(entrypoint)], env=env, capture_output=True, text=True)
    assert result.returncode == 1
    assert "verification configuration rejected" in result.stderr


def test_verification_authenticates_without_redis_or_job_consumption(monkeypatch):
    from translog_quote.config import Settings, WebCargoMode
    from translog_quote.interface.worker import main

    endpoint = "redis://translog-worker-test-redis.railway.internal:6379/0"
    monkeypatch.setenv("TRANSLOG_WORKER_VERIFY", "1")
    monkeypatch.setenv("TRANSLOG_WORKER_LOGIN", "0")
    monkeypatch.setenv("TRANSLOG_WORKER_VERIFY_REDIS_URL", endpoint)
    settings = Settings()
    settings.queue.redis_url = endpoint
    settings.webcargo.mode = WebCargoMode.BROWSER
    settings.gmail.send_enabled = False

    class Provider:
        closed = False

        def close(self):
            self.closed = True

    provider = Provider()
    monkeypatch.setattr(main, "build_provider", lambda _: provider)
    monkeypatch.setattr(main, "_authenticate_with_retry", lambda *args, **kwargs: None)
    monkeypatch.setattr(main, "acquire_worker_lock", lambda _: pytest.fail("Redis accessed"))
    monkeypatch.setattr(main, "Queue", lambda *args, **kwargs: pytest.fail("queue created"))

    assert main.run_worker(settings) == 0
    assert provider.closed

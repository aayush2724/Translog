"""The shared dashboard password can be switched off as a way to sign in."""

from __future__ import annotations

import pytest

from translog_quote.interface.web import server


@pytest.mark.parametrize("value", ["1", "true", "TRUE", " yes "])
def test_set_values_switch_the_shared_login_off(monkeypatch, value) -> None:
    monkeypatch.setenv(server.SHARED_LOGIN_OFF_VAR, value)
    assert server._shared_login_disabled() is True


@pytest.mark.parametrize("value", [None, "", "0", "false", "no", "off"])
def test_unset_or_falsy_leaves_it_on_so_deploying_changes_nothing(monkeypatch, value) -> None:
    if value is None:
        monkeypatch.delenv(server.SHARED_LOGIN_OFF_VAR, raising=False)
    else:
        monkeypatch.setenv(server.SHARED_LOGIN_OFF_VAR, value)
    assert server._shared_login_disabled() is False

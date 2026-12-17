"""The synthetic preview desk shows the ambiguous-enquiry lifecycle and cannot run unguarded."""

from __future__ import annotations

from pathlib import Path

import pytest

from translog_quote.ops import preview_desk


def test_lifecycle_counts_each_enquiry_once_claims_no_quote_and_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # check() keeps its state under ./runs/state. Run it in scratch space so the
    # test never writes into the source tree (which can be read-only).
    monkeypatch.chdir(tmp_path)
    out = preview_desk.check()
    held = {"received": 1, "pending": 1, "quoted": 0, "closed": 0}
    assert {k: out["arrival"][k] for k in held} == held, "the held enquiry is not counted"
    assert out["arrival"]["open_rows"] == ["manual_review", "needs_info"], "irrelevant mail: no row"
    assert out["after_redelivery"] == out["arrival"], "a redelivered email changes nothing"
    confirmed = {"received": 2, "pending": 2, "quoted": 0, "closed": 0}
    assert {k: out["after_confirmation"][k] for k in confirmed} == confirmed
    assert out["after_confirmation_and_redelivery"] == out["after_confirmation"]
    resolved = {"received": 2, "pending": 1, "quoted": 0, "closed": 1}
    assert {k: out["after_resolution"][k] for k in resolved} == resolved, "resolving stays counted"
    assert out["emails_sent"] == 0


def test_it_refuses_to_run_without_the_preview_flag_or_with_live_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TRANSLOG_PREVIEW", raising=False)
    assert preview_desk.main(["check"]) == 2
    monkeypatch.setenv("TRANSLOG_PREVIEW", "true")
    monkeypatch.setenv("TRANSLOG_QUEUE__REDIS_URL", "redis://never")
    assert preview_desk.main(["check"]) == 2


# --- the synthetic original-message lookup is preview-only ----------------------------------------


def _mid(name: str) -> str:
    """The Message-ID of a scenario message: the default three live on client.example."""
    if name.startswith("orig-"):
        index = preview_desk._ORIGINAL_SCENARIOS.index(name[5:])
        return f"<{name}@other{index}.example>"
    return f"<{name}@client.example>"


def _source(monkeypatch: pytest.MonkeyPatch, *, preview: bool, scenario: bool = False):  # type: ignore[no-untyped-def]
    if preview:
        monkeypatch.setenv("TRANSLOG_PREVIEW", "true")
    else:
        monkeypatch.delenv("TRANSLOG_PREVIEW", raising=False)
    from datetime import UTC, datetime

    return preview_desk._Source(preview_desk._emails(datetime.now(UTC), originals=scenario))


def test_the_synthetic_lookup_is_inert_without_the_preview_flag(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    for flag in ("false", "", "0"):
        monkeypatch.setenv("TRANSLOG_PREVIEW", flag)
        source = preview_desk._Source([])
        result = source.read_original("<ambiguous@client.example>")
        assert not result.found and result.reason == "unsupported" and not result.body_text
    source = _source(monkeypatch, preview=False)
    assert source.read_original("<ambiguous@client.example>").reason == "unsupported"


def test_the_extra_scenario_messages_exist_only_in_preview_serve_mode(
    monkeypatch,
) -> None:  # type: ignore[no-untyped-def]
    assert len(_source(monkeypatch, preview=True).emails) == 3  # the default desk is unchanged
    assert (
        len(_source(monkeypatch, preview=False, scenario=True).emails) == 3
    )  # without the preview flag: no extras
    assert len(_source(monkeypatch, preview=True, scenario=True).emails) == 3 + 6


def test_every_scenario_answers_from_its_script_without_the_network(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import socket

    def no_network(*a: object, **k: object) -> None:
        raise AssertionError("the synthetic lookup must never open a connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    source = _source(monkeypatch, preview=True, scenario=True)
    want = {
        "ambiguous": ("found", None),
        "orig-attach": ("found", None),
        "orig-missing": ("unavailable", "not_found"),
        "orig-ambiguous-match": ("unavailable", "ambiguous"),
        "orig-unreadable": ("unavailable", "unreadable"),
        "orig-auth": ("unavailable", "auth"),
    }
    for name, (status, reason) in want.items():
        result = source.read_original(_mid(name))
        assert (("found" if result.found else "unavailable"), result.reason) == (status, reason), (
            name
        )
    first = source.read_original(_mid("orig-flaky"))
    second = source.read_original(_mid("orig-flaky"))
    assert first.reason == "gmail_unavailable" and second.found  # fails once, then Try again works
    hostile = source.read_original("<ambiguous@client.example>")
    assert (
        "<script>" in hostile.body_text
        and hostile.gmail_url
        and "preview.invalid" in hostile.gmail_url
    )
    attach = source.read_original(_mid("orig-attach"))
    assert attach.body_text == "" and attach.attachments == ("rfq-march.pdf", "packing list.xlsx")
    assert not source.read_original("<unknown@x.example>").found


def test_no_production_module_imports_the_preview_desk_or_its_source() -> None:
    from pathlib import Path

    root = Path(preview_desk.__file__).resolve().parents[1]
    offenders = [
        str(path.relative_to(root))
        for path in root.rglob("*.py")
        if path.name != "preview_desk.py"
        and "preview_desk" in path.read_text(encoding="utf-8")
        and "ops/" not in str(path.relative_to(root))
    ]
    assert offenders == []  # only ops/ tooling may name it; bootstrap and the web server never do


def test_the_production_source_builder_is_the_gmail_adapter_never_the_synthetic_one() -> None:
    import inspect

    from translog_quote import bootstrap

    text = inspect.getsource(bootstrap)
    assert "preview_desk" not in text and "_Source" not in text
    assert "GmailEmailSource" in inspect.getsource(bootstrap.build_gmail_email_source)


def test_serve_also_refuses_without_the_preview_flag_or_with_live_credentials(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("TRANSLOG_PREVIEW", raising=False)
    assert preview_desk.main(["serve"]) == 2
    monkeypatch.setenv("TRANSLOG_PREVIEW", "true")
    monkeypatch.setenv("TRANSLOG_GMAIL__TEST_ADDRESS", "someone@example.com")
    monkeypatch.setenv("TRANSLOG_GMAIL__TOKEN_PATH", "/tmp/real-token.json")
    assert preview_desk.main(["serve"]) == 2

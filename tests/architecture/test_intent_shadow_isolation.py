"""M5-S2 stays where it was put: the gated builder is the only way in, and the
desk's authentication, roster, serialization and preview guard never see it."""

from __future__ import annotations

from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "translog_quote"


def _files_mentioning(*needles: str) -> set[str]:
    return {
        str(p.relative_to(SRC))
        for p in SRC.rglob("*.py")
        if any(n in p.read_text(encoding="utf-8") for n in needles)
    }


def test_the_runner_is_built_only_by_the_gated_builder() -> None:
    assert _files_mentioning("build_intent_shadow_runner") == {
        "bootstrap.py",
        "interface/web/live_session.py",
    }
    assert _files_mentioning("ShadowRunner") == {"bootstrap.py", "pipeline/intent_shadow_runner.py"}
    assert _files_mentioning("ShadowChatTransport") == {
        "bootstrap.py",
        "adapters/extraction/shadow_transport.py",
    }
    assert _files_mentioning("RedisIntentShadowStore") == {
        "bootstrap.py",
        "adapters/store/intent_shadow_redis.py",
    }


def test_the_runner_holds_no_store_sink_network_or_environment() -> None:
    text = (SRC / "pipeline/intent_shadow_runner.py").read_text(encoding="utf-8")
    for forbidden in (
        "redis",
        "httpx",
        "ports.store",
        "EmailSink",
        "os.environ",
        "Approved",
        "QuotationStage",
    ):
        assert forbidden not in text, forbidden


def test_nothing_that_authenticates_serializes_or_guards_the_desk_knows_about_shadow() -> None:
    """Stage A and the live-state egress surface are untouched: none of these files
    names the shadow settings, keys, records or runner."""
    protected = (
        "interface/web/server.py",
        "interface/web/live_serialize.py",
        "interface/web/serialize.py",
        "interface/web/user_store.py",
        "interface/web/roster_store.py",
        "interface/web/admin.py",
        "interface/web/admin_store.py",
        "interface/web/onboarding.py",
        "interface/web/onboarding_store.py",
        "interface/web/preview_guard.py",
        "interface/web/multi_account_session.py",
        "interface/web/redis_state.py",
        "interface/web/static/live.js",
        "pipeline/inbound.py",
        "pipeline/intent_decider.py",
    )
    for rel in protected:
        text = (SRC / rel).read_text(encoding="utf-8").lower()
        for needle in ("ishadow", "intent_shadow_runner", "intentshadowsettings", "shadowrunner"):
            assert needle not in text, f"{rel} mentions {needle}"


def test_the_live_session_only_reaches_shadow_through_the_runner_it_was_given() -> None:
    text = (SRC / "interface/web/live_session.py").read_text(encoding="utf-8")
    assert "RedisIntentShadowStore" not in text and "ShadowChatTransport" not in text

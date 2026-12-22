"""M5-S2 stays where it was put: the gated builder is the only way in, and the
desk's authentication, roster, serialization and preview guard never see it."""

from __future__ import annotations

import ast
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


# --------------------------------------------------------------------- M5-S3: the reviewer

REVIEW_MODULES = (
    "domain/conversation/intent_shadow_review.py",
    "ports/intent_shadow_review.py",
    "adapters/store/intent_shadow_keys.py",
    "adapters/store/intent_shadow_review_redis.py",
    "interface/web/shadow_review.py",
)


def test_the_reviewer_is_built_only_by_the_gated_builder() -> None:
    assert _files_mentioning("build_intent_shadow_review_stores") == {
        "bootstrap.py",
        "interface/web/shadow_review.py",
    }
    assert _files_mentioning("RedisShadowReviewStore") == {
        "bootstrap.py",
        "adapters/store/intent_shadow_review_redis.py",
    }
    assert _files_mentioning("ShadowReviewService") == {
        "interface/web/server.py",
        "interface/web/shadow_review.py",
    }


def test_the_server_names_the_reviewer_module_and_nothing_behind_it() -> None:
    """The one approved seam: server.py imports ``shadow_review`` and nothing else of M5-S3."""
    text = (SRC / "interface/web/server.py").read_text(encoding="utf-8")
    assert "from translog_quote.interface.web import" in text and "shadow_review" in text
    for forbidden in (
        "intent_shadow_review",
        "intent_shadow_keys",
        "RedisShadowReviewStore",
        "RedisIntentShadowStore",
        "ShadowVerdict",
        "ShadowRunner",
        "ishadow",
        "build_intent_shadow_review_stores",
        "review_show_evidence",
    ):
        assert forbidden not in text, forbidden


def _code_names(rel: str) -> tuple[set[str], set[str]]:
    """(imported module paths, every identifier and attribute used), from the AST: prose in a
    docstring explaining what the module does not do cannot trip the rule."""
    tree = ast.parse((SRC / rel).read_text(encoding="utf-8"))
    modules: set[str] = set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            modules.add(base)
            modules.update(f"{base}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
    return modules, names


def test_the_reviewer_holds_no_workflow_outbox_mail_audit_or_provider_code() -> None:
    forbidden_modules = (
        "translog_quote.pipeline",
        "translog_quote.adapters.gmail",
        "translog_quote.adapters.extraction",
        "translog_quote.adapters.webcargo",
        "translog_quote.domain.workflow",
        "translog_quote.domain.quotation",
        "translog_quote.ports.store",
        "translog_quote.ports.email",
        "httpx",
        "requests",
        "subprocess",
        "smtplib",
    )
    forbidden_names = {
        "EmailSink", "Approved", "Rejected", "Quotation", "AuditEvent", "AuditLog",
        "save_request", "save_thread", "save_draft", "send", "send_email", "environ", "getenv",
    }  # fmt: skip
    for rel in REVIEW_MODULES:
        modules, names = _code_names(rel)
        for module in modules:
            assert not module.startswith(forbidden_modules), f"{rel} imports {module}"
        assert not names & forbidden_names, f"{rel} uses {names & forbidden_names}"


def test_the_reviewer_never_scans_or_lists_keys_by_pattern() -> None:
    refused = {"scan", "scan_iter", "keys", "type", "hkeys", "hgetall", "smembers", "acl_whoami"}
    for rel in (
        "adapters/store/intent_shadow_review_redis.py",
        "adapters/store/intent_shadow_redis.py",
    ):
        tree = ast.parse((SRC / rel).read_text(encoding="utf-8"))
        # a command is an attribute of the client (``self._client.scan``); a bare name such as
        # the ``keys`` module alias is not one
        used = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        assert not used & refused, f"{rel} uses {used & refused}"


def test_the_domain_and_port_layers_stay_free_of_redis_and_web_code() -> None:
    for rel in ("domain/conversation/intent_shadow_review.py", "ports/intent_shadow_review.py"):
        text = (SRC / rel).read_text(encoding="utf-8")
        for needle in ("import redis", "from redis", "interface", "fastapi", "adapters"):
            assert needle not in text, f"{rel} mentions {needle}"


def test_the_new_key_families_stay_outside_every_ledger_the_fence_and_commit_read() -> None:
    text = (SRC / "adapters/store/intent_shadow_keys.py").read_text(encoding="utf-8")
    for family in ("ishadow-inspections", "ishadow:", "ishadow-index", "ishadow-verdicts"):
        assert family in text, family
    for ledger in ("ci:status", "ci:decisions", "ci:shadow", "ci:archive", "ci:meta"):
        assert ledger not in text, ledger


def test_the_reviewer_page_loads_no_third_party_code_and_builds_no_html_strings() -> None:
    static = SRC / "interface/web/static"
    script = (static / "shadow-review.js").read_text(encoding="utf-8")
    page = (static / "shadow-review.html").read_text(encoding="utf-8")
    code = "\n".join(
        line for line in script.splitlines() if not line.lstrip().startswith(("*", "/*"))
    )
    for needle in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function",
    ):
        assert needle not in code, needle
    assert "setInterval" not in code and "setTimeout" not in code, "the page never polls"
    assert "http://" not in page + script and "https://" not in page + script
    assert "<script>" not in page and " style=" not in page and "onclick" not in page.lower()

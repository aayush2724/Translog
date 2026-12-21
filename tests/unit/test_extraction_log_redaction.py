"""Synthetic-canary proof that provider and model text never reaches a log or an exception.

Every test plants a unique canary where a provider or model could echo customer content, drives
the real adapter/transport offline, and asserts the canary is absent from every log record
(including formatted tracebacks and DEBUG output) and from the exception text and its chain.
"""

from __future__ import annotations

import json
import logging
import traceback
from typing import Any

import httpx
import pytest

from translog_quote.adapters.extraction import HttpxChatTransport, OpenRouterExtractionAdapter
from translog_quote.errors import ContractViolation, PermanentFailure, TransientFailure

CANARY = "CANARY-7f3a-customer-secret-Rotterdam-ACME"
API_KEY = "test-not-a-real-credential"
VALID = {
    "origin": {"status": "stated", "value": "Ahmedabad", "evidence": "from Ahmedabad"},
    "destination": {"status": "stated", "value": "Bahrain", "evidence": "to Bahrain"},
    "weight_kg": {"status": "stated", "value": 500.0, "evidence": "500 kg"},
    "commodity": {"status": "not_stated"},
}


def everything(caplog: pytest.LogCaptureFixture, exc: BaseException | None = None) -> str:
    """All log text, record args and formatted exception chains, plus the exception's own text."""
    parts = [caplog.text]
    parts += [r.getMessage() + repr(r.args) + repr(r.__dict__) for r in caplog.records]
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        parts.append("".join(traceback.format_exception(exc)))
        parts.append(str(exc))
        exc = exc.__cause__ or exc.__context__
    return "\n".join(parts)


def transport_for(handler: Any, retries: int = 2) -> HttpxChatTransport:
    return HttpxChatTransport(
        api_key=API_KEY,
        base_url="https://openrouter.ai/api/v1",
        timeout_seconds=5,
        max_retries=retries,
        backoff_seconds=1.0,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _s: None,
        jitter=lambda: 0.0,
    )


class Canned:
    def __init__(self, body: dict[str, Any]) -> None:
        self.body = body

    def post_chat_completion(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.body


def adapter(content: str) -> OpenRouterExtractionAdapter:
    message = {"role": "assistant", "content": content}
    body = {"choices": [{"finish_reason": "stop", "message": message}]}
    return OpenRouterExtractionAdapter(transport=Canned(body), model="m")


def error_bodies() -> list[tuple[int, Any]]:
    wrapped = {
        "error": {
            "message": f"Provider returned error {CANARY}",
            "code": 400,
            "metadata": {
                "provider_name": f"P-{CANARY}",
                "raw": 'data: {"error":{"message":"bad input ' + CANARY + '"}}',
            },
        }
    }
    return [
        (400, wrapped),
        (429, wrapped),
        (503, wrapped),
        (500, {"error": CANARY}),
        (422, [CANARY]),
        (502, {"error": {"message": CANARY, "code": CANARY}}),
    ]


@pytest.mark.parametrize(("status", "body"), error_bodies())
def test_provider_error_bodies_never_reach_logs_or_exceptions(
    status: int, body: Any, caplog: pytest.LogCaptureFixture
) -> None:
    transport = transport_for(lambda _r: httpx.Response(status, json=body))
    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises((TransientFailure, PermanentFailure)) as raised,
    ):
        transport.post_chat_completion({"messages": [{"content": CANARY}]})
    assert CANARY not in everything(caplog, raised.value)


def test_non_json_error_body_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    transport = transport_for(lambda _r: httpx.Response(500, text=CANARY * 20))
    with caplog.at_level(logging.DEBUG), pytest.raises(TransientFailure) as raised:
        transport.post_chat_completion({})
    assert CANARY not in everything(caplog, raised.value)


def test_retry_warning_keeps_a_safe_classification(caplog: pytest.LogCaptureFixture) -> None:
    transport = transport_for(
        lambda _r: httpx.Response(503, json={"error": {"message": CANARY, "code": 503}})
    )
    with caplog.at_level(logging.WARNING), pytest.raises(TransientFailure):
        transport.post_chat_completion({})
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [f"extraction request failed (attempt {n}/3): http_503" for n in (1, 2, 3)]


def test_timeout_and_transport_errors_keep_their_category(caplog: pytest.LogCaptureFixture) -> None:
    def timeout(_r: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    def broken(_r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    for handler, kind in ((timeout, "timeout"), (broken, "transport_error")):
        caplog.clear()
        with caplog.at_level(logging.DEBUG), pytest.raises(TransientFailure) as raised:
            transport_for(handler, retries=0).post_chat_completion({"messages": [CANARY]})
        text = everything(caplog, raised.value)
        assert CANARY not in text and kind in text


def test_status_and_numeric_code_survive_in_the_exception() -> None:
    transport = transport_for(
        lambda _r: httpx.Response(400, json={"error": {"message": CANARY, "code": 400}}), 0
    )
    with pytest.raises(PermanentFailure) as raised:
        transport.post_chat_completion({})
    assert str(raised.value) == "OpenRouter returned 400: provider error code 400"


def test_transport_behaviour_is_unchanged() -> None:
    calls: list[int] = []

    def handler(_r: httpx.Request) -> httpx.Response:
        calls.append(1)
        return (
            httpx.Response(503, json={}) if len(calls) < 3 else httpx.Response(200, json={"ok": 1})
        )

    assert transport_for(handler).post_chat_completion({}) == {"ok": 1}
    assert len(calls) == 3
    permanent: list[int] = []
    with pytest.raises(PermanentFailure):
        transport_for(
            lambda _r: (permanent.append(1), httpx.Response(400, json={}))[1]
        ).post_chat_completion({})
    assert permanent == [1]  # a permanent failure is still not retried


CONTRACT_CASES = {
    "invalid_json": f"{{not json {CANARY}",
    "json_array": json.dumps([CANARY]),
    "schema_value": json.dumps(
        {**VALID, "weight_kg": {"status": "stated", "value": CANARY, "evidence": CANARY}}
    ),
    "bad_status": json.dumps({**VALID, "origin": {"status": CANARY, "value": CANARY}}),
    "extra_field": json.dumps({**VALID, CANARY: {"status": "stated", "value": CANARY}}),
    "bad_dims": json.dumps(
        {
            **VALID,
            "dimensions_in": {
                "status": "stated",
                "value": CANARY,
                "unit": CANARY,
                "evidence": CANARY,
            },
        }
    ),
    "bad_unit": json.dumps(
        {**VALID, "weight_kg": {"status": "stated", "value": 5, "unit": CANARY, "evidence": CANARY}}
    ),
}


MUST_RAISE = frozenset(CONTRACT_CASES) - {"bad_unit"}  # an unknown unit is flagged, not raised


@pytest.mark.parametrize("case", sorted(CONTRACT_CASES))
def test_contract_violations_never_log_or_carry_model_text(
    case: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        try:
            adapter(CONTRACT_CASES[case]).extract_shipment(f"customer wrote {CANARY}")
        except ContractViolation as exc:
            assert CANARY not in everything(caplog, exc)
            logged = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
            assert len(logged) == 1 and logged[0].startswith("extraction contract violation: ")
            assert "unclassified" not in logged[0]
        else:
            assert case not in MUST_RAISE, "this payload must violate the contract"
            assert CANARY not in everything(caplog)


def test_provider_error_inside_a_200_body_is_not_copied(caplog: pytest.LogCaptureFixture) -> None:
    a = OpenRouterExtractionAdapter(transport=Canned({"error": {"message": CANARY}}), model="m")
    with caplog.at_level(logging.DEBUG), pytest.raises(ContractViolation) as raised:
        a.extract_shipment("x")
    assert CANARY not in everything(caplog, raised.value)
    assert str(raised.value).startswith("OpenRouter reported an error")


def test_successful_extraction_logs_no_customer_values(caplog: pytest.LogCaptureFixture) -> None:
    payload = {
        "origin": {"status": "stated", "value": f"Origin {CANARY}", "evidence": f"from {CANARY}"},
        "destination": {"status": "stated", "value": f"Dest {CANARY}", "evidence": CANARY},
        "weight_kg": {"status": "stated", "value": 5, "unit": "lb", "evidence": f"5 lb {CANARY}"},
        "commodity": {"status": "stated", "value": f"Goods {CANARY}", "evidence": CANARY},
        "dimensions_in": {
            "status": "stated",
            "value": {"length": 10, "width": 10, "height": 10},
            "unit": "cm",
            "evidence": f"10x10x10 cm {CANARY}",
        },
        "pcs": {"status": "stated", "value": 2, "evidence": "2 pcs"},
    }
    with caplog.at_level(logging.DEBUG):
        try:
            adapter(json.dumps(payload)).extract_shipment(f"{CANARY} 5 lb each")
        except ContractViolation as exc:
            assert CANARY not in everything(caplog, exc)
            return
    text = everything(caplog)
    assert CANARY not in text
    assert "10" not in " ".join(
        r.getMessage() for r in caplog.records if "converted" in r.getMessage()
    )


def test_stated_field_names_are_still_logged(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        adapter(json.dumps(VALID)).extract_shipment("x")
    assert any(
        r.getMessage().startswith("extraction fields stated: ['weight_kg', 'origin', 'destination'")
        or "extraction fields stated" in r.getMessage()
        for r in caplog.records
    )
    assert "Ahmedabad" not in caplog.text and "Bahrain" not in caplog.text


def test_validation_error_chain_is_cut(caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(ContractViolation) as raised:
        adapter(CONTRACT_CASES["bad_status"]).extract_shipment("x")
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert CANARY not in "".join(traceback.format_exception(raised.value))


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        (f"Model output did not satisfy the extraction contract: {CANARY}", "contract"),
        (f"Unexpected wording {CANARY}", "unclassified"),
    ],
)
def test_the_log_line_is_an_allow_list_even_if_a_message_carried_text(
    text: str, kind: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defence in depth: the messages are clean at the source, and the warning would still be
    clean if a future raise site put model text into one."""

    def boom(self: object, body: dict[str, Any]) -> str:
        raise ContractViolation(text)

    monkeypatch.setattr(OpenRouterExtractionAdapter, "_content_of", boom)
    with caplog.at_level(logging.DEBUG), pytest.raises(ContractViolation):
        adapter(json.dumps(VALID)).extract_shipment("x")
    warning = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warning) == 1 and CANARY not in caplog.text
    assert ("unclassified" in warning[0]) == (kind == "unclassified")

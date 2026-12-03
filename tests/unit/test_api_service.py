"""The rate-search API contract: a bearer-token gate, 202-and-poll, honest
failure codes.

The queue functions are stubbed at the app module's boundary, so these tests
exercise the HTTP contract — the access gate, validation, idempotent
acceptance, polling, 404, and a down queue — without Redis. Skipped wholesale
where the `api` extra is not installed; the core suite must pass on a clean
checkout.
"""

from __future__ import annotations

from typing import Any

import pytest
from tests.unit.test_rate_search_jobs import request

pytest.importorskip("fastapi")
redis_exceptions = pytest.importorskip("redis.exceptions")

from fastapi.testclient import TestClient  # noqa: E402

from translog_quote.config import Settings  # noqa: E402
from translog_quote.interface.api import app as app_module  # noqa: E402
from translog_quote.interface.jobs import JobState, JobStatus  # noqa: E402

VALID = request().model_dump(mode="json")
TOKEN = "test-token-not-a-real-credential"


def client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    enqueue: Any = None,
    fetch: Any = None,
    token: str | None = TOKEN,
    present: str | None = TOKEN,
) -> TestClient:
    """A client against an app configured with ``token`` (``None`` = no token
    configured) that presents ``present`` on every request (``None`` = nothing)."""
    if enqueue is not None:
        monkeypatch.setattr(app_module, "enqueue_rate_search", enqueue)
    if fetch is not None:
        monkeypatch.setattr(app_module, "fetch_job_status", fetch)
    monkeypatch.delenv(app_module.API_TOKEN_VAR, raising=False)
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    # ``api_token=""`` keeps create_app from reading the environment while
    # standing for "nothing configured": a blank token is no token.
    app = app_module.create_app(settings, api_token=token if token is not None else "")
    headers = {"Authorization": f"Bearer {present}"} if present is not None else {}
    return TestClient(app, headers=headers)


# --- the access gate -------------------------------------------------------------


def test_every_api_route_needs_the_bearer_token(monkeypatch: pytest.MonkeyPatch) -> None:
    def exploding_enqueue(req: object, settings: object) -> tuple[str, bool]:
        raise AssertionError("the queue must not be reached without a token")

    anonymous = client(monkeypatch, enqueue=exploding_enqueue, present=None)
    assert anonymous.post("/api/rate-search", json=VALID).status_code == 401
    assert anonymous.get("/api/rate-search/rate-search-abc").status_code == 401

    wrong = client(monkeypatch, enqueue=exploding_enqueue, present="not-the-token")
    assert wrong.post("/api/rate-search", json=VALID).status_code == 401

    basic = client(monkeypatch, enqueue=exploding_enqueue, present=None)
    assert (
        basic.post(
            "/api/rate-search", json=VALID, headers={"Authorization": f"Basic {TOKEN}"}
        ).status_code
        == 401
    )


def test_no_configured_token_refuses_every_request_rather_than_opening_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def exploding_enqueue(req: object, settings: object) -> tuple[str, bool]:
        raise AssertionError("the queue must not be reached")

    api = client(monkeypatch, enqueue=exploding_enqueue, token=None, present=TOKEN)

    response = api.post("/api/rate-search", json=VALID)
    assert response.status_code == 503
    assert app_module.API_TOKEN_VAR in response.json()["detail"]
    assert api.get("/api/rate-search/rate-search-abc").status_code == 503


def test_health_probes_stay_open_without_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    assert client(monkeypatch, token=None, present=None).get("/health").status_code == 200


def test_the_token_is_read_from_the_environment_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(app_module.API_TOKEN_VAR, "from-the-environment-123")
    api = TestClient(app_module.create_app(Settings(_env_file=None)))  # type: ignore[call-arg]
    monkeypatch.setattr(
        app_module, "fetch_job_status", lambda job_id, settings: None
    )
    assert api.get("/api/rate-search/x").status_code == 401
    assert (
        api.get(
            "/api/rate-search/x", headers={"Authorization": "Bearer from-the-environment-123"}
        ).status_code
        == 404
    )


def test_run_refuses_to_start_without_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(app_module.API_TOKEN_VAR, raising=False)
    monkeypatch.setattr(
        "uvicorn.run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not serve"))
    )
    assert app_module.run(Settings(_env_file=None), host="127.0.0.1", port=0) == 2  # type: ignore[call-arg]


# --- POST: validate, enqueue, 202 --------------------------------------------------


def test_a_valid_request_is_accepted_with_a_job_id(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []

    def fake_enqueue(req: object, settings: object) -> tuple[str, bool]:
        seen.append(req)
        return "rate-search-abc", True

    response = client(monkeypatch, enqueue=fake_enqueue).post("/api/rate-search", json=VALID)

    assert response.status_code == 202
    body = response.json()
    assert body == {
        "job_id": "rate-search-abc",
        "created": True,
        "status_url": "/api/rate-search/rate-search-abc",
    }
    assert len(seen) == 1  # exactly one enqueue for one POST


def test_read_only_maintenance_rejects_enqueue_before_queue_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def exploding_enqueue(req: object, settings: object) -> tuple[str, bool]:
        raise AssertionError("maintenance mode must reject before the queue is reached")

    base = Settings(_env_file=None)  # type: ignore[call-arg]
    maintenance = base.model_copy(
        update={"demo": base.demo.model_copy(update={"maintenance_read_only": True})}
    )
    monkeypatch.delenv(app_module.API_TOKEN_VAR, raising=False)
    app = app_module.create_app(maintenance, api_token=TOKEN)
    monkeypatch.setattr(app_module, "enqueue_rate_search", exploding_enqueue)
    api = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})

    response = api.post("/api/rate-search", json=VALID)

    assert response.status_code == 503
    assert "maintenance mode" in response.json()["detail"]


def test_a_repeated_request_joins_the_existing_job(monkeypatch: pytest.MonkeyPatch) -> None:
    """`created=False` is the idempotency contract answering, not an error."""
    response = client(
        monkeypatch, enqueue=lambda req, settings: ("rate-search-abc", False)
    ).post("/api/rate-search", json=VALID)

    assert response.status_code == 202
    assert response.json()["created"] is False


def test_an_invalid_request_is_rejected_before_the_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def exploding_enqueue(req: object, settings: object) -> tuple[str, bool]:
        raise AssertionError("the queue must not be reached")

    api = client(monkeypatch, enqueue=exploding_enqueue)

    assert api.post("/api/rate-search", json={}).status_code == 422
    assert (
        api.post("/api/rate-search", json={**VALID, "weight_kg": -1}).status_code == 422
    )
    assert (
        api.post("/api/rate-search", json={**VALID, "airport_code": "BLR"}).status_code
        == 422
    )


def test_a_down_queue_is_503_not_a_stack_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    def down(req: object, settings: object) -> tuple[str, bool]:
        raise redis_exceptions.ConnectionError("connection refused")

    response = client(monkeypatch, enqueue=down).post("/api/rate-search", json=VALID)

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "unavailable" in detail
    assert "refused" not in detail  # the transport error's own text stays inside


# --- GET: poll -----------------------------------------------------------------------


def test_polling_a_known_job_returns_its_state(monkeypatch: pytest.MonkeyPatch) -> None:
    status = JobStatus(job_id="rate-search-abc", state=JobState.FAILED, error="X: reason")

    response = client(monkeypatch, fetch=lambda job_id, settings: status).get(
        "/api/rate-search/rate-search-abc"
    )

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "failed"
    assert body["error"] == "X: reason"
    assert body["result"] is None


def test_polling_an_unknown_job_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    response = client(monkeypatch, fetch=lambda job_id, settings: None).get(
        "/api/rate-search/nope"
    )

    assert response.status_code == 404

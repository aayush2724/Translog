"""Session floors, READ side only (Stage A).

A floor is "sessions issued before this second are void" for one operator. This release
never writes one; it honours floors a later release stores, and fails closed when it
cannot tell. The same facts must hold for the Redis and the file store. All synthetic.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

import pytest
from tests.unit.seeded_login import login_cookie
from tests.unit.test_admin_routes import (
    ENV_DESK,
    admin_cookie,
    call,
    offline,  # noqa: F401 - autouse fixture: patches bootstrap, sets the tokens
    server,  # noqa: F401 - fixture
)

from translog_quote.interface.web import server as server_module
from translog_quote.interface.web.server import (
    _LIVE_ACTIONS,
    _LIVE_READS,
    _PAGE_PATHS,
    _SESSION_TTL_SECONDS,
    USERS_VAR,
    DemoServer,
    _mint_user_session,
    _session_issued_at,
)
from translog_quote.interface.web.user_store import (
    SESSION_FLOORS_FILE,
    USER_SESSION_FLOORS_KEY,
    VOID_FLOOR,
    FileUserStore,
    RedisUserStore,
    SessionFloorUnavailableError,
    UserStore,
    parse_floor,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

ROSTER = json.dumps(
    {"alice@example.com": {"slot": "account-a"}, "bob@example.com": {"slot": "account-b"}}
)
ALICE = "alice@example.com"
BOB = "bob@example.com"


class FakeRedis:
    """Just enough of a Redis client; records every command so writes can be ruled out."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, Any]] = {}
        self.commands: list[str] = []
        self.fail = False

    def hget(self, key: str, field: str) -> Any:
        self.commands.append("hget")
        if self.fail:
            raise ConnectionError("synthetic outage")
        return self.hashes.get(key, {}).get(field)

    def hset(self, key: str, field: str, value: Any) -> int:
        self.commands.append("hset")
        self.hashes.setdefault(key, {})[field] = value
        return 1

    def hdel(self, key: str, field: str) -> int:
        self.commands.append("hdel")
        return int(self.hashes.get(key, {}).pop(field, None) is not None)


@pytest.fixture(autouse=True)
def _roster(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv(USERS_VAR, ROSTER)
    monkeypatch.setattr(server_module, "_LOGIN_LIMITER", server_module._LoginLimiter())
    yield


# A "backend" is (store, put(username, raw), break_it()): the same scenarios run on both.
class Backend:
    def __init__(self, name: str, tmp_path: Path) -> None:
        self.name = name
        self.redis = FakeRedis()
        self.dir = tmp_path / "floors"
        self.dir.mkdir()
        self.store: UserStore = (
            RedisUserStore(self.redis) if name == "redis" else FileUserStore(self.dir)
        )

    def put(self, username: str, raw: Any) -> None:
        """Store ``raw`` exactly as a later release would have (valid or not)."""
        if self.name == "redis":
            self.redis.hashes.setdefault(USER_SESSION_FLOORS_KEY, {})[username] = raw
            return
        path = self.dir / SESSION_FLOORS_FILE
        data = json.loads(path.read_text()) if path.exists() else {}
        data[username] = raw
        path.write_text(json.dumps(data))

    def remove(self, username: str) -> None:
        if self.name == "redis":
            self.redis.hashes.get(USER_SESSION_FLOORS_KEY, {}).pop(username, None)
        else:
            path = self.dir / SESSION_FLOORS_FILE
            data = json.loads(path.read_text())
            data.pop(username, None)
            path.write_text(json.dumps(data))

    def break_storage(self) -> None:
        if self.name == "redis":
            self.redis.fail = True
        else:
            (self.dir / SESSION_FLOORS_FILE).write_text("{ not json")

    def repair_storage(self) -> None:
        if self.name == "redis":
            self.redis.fail = False
        else:
            (self.dir / SESSION_FLOORS_FILE).write_text("{}")


@pytest.fixture(params=["file", "redis"])
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> Backend:
    return Backend(request.param, tmp_path)


# --- the store: missing vs malformed vs unavailable --------------------------------


def test_a_missing_floor_is_zero_not_an_error(backend: Backend) -> None:
    assert backend.store.session_floor(ALICE) == 0
    backend.put(BOB, 5)
    assert backend.store.session_floor(ALICE) == 0  # another user's floor is not hers


def test_a_valid_floor_is_returned_exactly(backend: Backend) -> None:
    # Redis stores text; the file stores a JSON integer. Both mean the same second.
    backend.put(ALICE, "1700000000" if backend.name == "redis" else 1700000000)
    assert backend.store.session_floor(ALICE) == 1700000000


@pytest.mark.parametrize(
    "raw",
    ["abc", "", "-5", "1.5", "12 ", " 12", "1e9", "9" * 30, "0x10", "١٢٣", None, [], {}, True],
)
def test_a_malformed_floor_voids_the_sessions(backend: Backend, raw: Any) -> None:
    if backend.name == "redis" and raw is None:
        pytest.skip("Redis cannot store a null; an absent field is the missing case")
    backend.put(ALICE, raw)
    assert backend.store.session_floor(ALICE) == VOID_FLOOR


def test_a_float_or_negative_integer_in_the_file_voids_too(tmp_path: Path) -> None:
    store = FileUserStore(tmp_path)
    (tmp_path / SESSION_FLOORS_FILE).write_text(json.dumps({ALICE: 1.5, BOB: -3}))
    assert store.session_floor(ALICE) == VOID_FLOOR
    assert store.session_floor(BOB) == VOID_FLOOR


def test_parse_floor_edges() -> None:
    assert parse_floor(b"42") == 42
    assert parse_floor("0") == 0
    assert parse_floor(0) == 0
    assert parse_floor(b"\xff") == VOID_FLOOR
    assert parse_floor(VOID_FLOOR) == VOID_FLOOR
    assert parse_floor(2**70) == VOID_FLOOR


def test_an_unreadable_store_is_unavailable_not_zero(backend: Backend) -> None:
    backend.break_storage()
    with pytest.raises(SessionFloorUnavailableError):
        backend.store.session_floor(ALICE)


def test_a_floors_file_that_is_not_an_object_is_unavailable(tmp_path: Path) -> None:
    (tmp_path / SESSION_FLOORS_FILE).write_text("[1, 2]")
    with pytest.raises(SessionFloorUnavailableError):
        FileUserStore(tmp_path).session_floor(ALICE)


def test_a_floors_path_that_cannot_be_read_is_unavailable(tmp_path: Path) -> None:
    (tmp_path / SESSION_FLOORS_FILE).mkdir()  # exists, but is a directory
    with pytest.raises(SessionFloorUnavailableError):
        FileUserStore(tmp_path).session_floor(ALICE)


def test_reading_floors_never_writes_anything(backend: Backend) -> None:
    backend.put(ALICE, 7 if backend.name == "file" else "7")
    before = sorted(p.name for p in backend.dir.iterdir())
    backend.store.session_floor(ALICE)
    backend.store.session_floor(BOB)
    assert sorted(p.name for p in backend.dir.iterdir()) == before
    assert set(backend.redis.commands) <= {"hget"}


# --- Stage B persisted state ---------------------------------------------------------


def test_state_written_by_the_permanent_release_is_read_as_written(tmp_path: Path) -> None:
    """Redis hash ``translog:users:session_floors`` and file ``user_session_floors.json``,
    shaped exactly as the next release stores them (verified against that branch)."""
    (tmp_path / SESSION_FLOORS_FILE).write_text(json.dumps({ALICE: 1_790_000_000}))
    assert FileUserStore(tmp_path).session_floor(ALICE) == 1_790_000_000
    redis = FakeRedis()
    redis.hashes[USER_SESSION_FLOORS_KEY] = {ALICE: b"1790000000"}
    assert RedisUserStore(redis).session_floor(ALICE) == 1_790_000_000
    assert USER_SESSION_FLOORS_KEY == "translog:users:session_floors"
    assert SESSION_FLOORS_FILE == "user_session_floors.json"


def test_an_unreadable_value_the_next_release_would_void_is_voided_here_too(
    tmp_path: Path,
) -> None:
    redis = FakeRedis()
    redis.hashes[USER_SESSION_FLOORS_KEY] = {ALICE: b"garbage"}
    assert RedisUserStore(redis).session_floor(ALICE) == VOID_FLOOR


# --- the session: boundaries ---------------------------------------------------------


def test_issue_time_has_whole_second_precision_and_equality_is_accepted() -> None:
    cookie = _mint_user_session(ENV_DESK, ALICE, now=1000.9)
    assert _session_issued_at(cookie) == 1000  # truncated, never rounded up
    assert _session_issued_at(cookie) >= 1000  # a floor of exactly that second keeps it
    assert not (_session_issued_at(cookie) >= 1001)  # one second later voids it


def test_an_email_with_dots_does_not_confuse_the_issue_time() -> None:
    cookie = _mint_user_session(ENV_DESK, "first.last@sub.example.com", now=5.0)
    assert _session_issued_at(cookie) == 5


def test_the_lifetime_the_floor_arithmetic_relies_on_is_twelve_hours() -> None:
    # A later release derives the same issue time from the same constant; changing it
    # would silently shift every floor decision, so this is pinned.
    assert _SESSION_TTL_SECONDS == 12 * 3600


# --- the session: server enforcement --------------------------------------------------


def _use(server: DemoServer, backend: Backend) -> None:  # noqa: F811
    server.user_store = backend.store


def _issued(cookie: str) -> int:
    value = cookie.partition("=")[2]
    return _session_issued_at(value)


def test_no_floor_allows_and_floor_equal_to_issue_time_allows(
    server: DemoServer,  # noqa: F811
    backend: Backend,
) -> None:
    _use(server, backend)
    cookie = login_cookie(server, ALICE)
    assert call(server, "GET", "/api/live/state", cookie=cookie)[0] == 200
    backend.put(ALICE, _issued(cookie) if backend.name == "file" else str(_issued(cookie)))
    assert call(server, "GET", "/api/live/state", cookie=cookie)[0] == 200


def test_a_floor_one_second_after_issue_voids_the_session(
    server: DemoServer,  # noqa: F811
    backend: Backend,
) -> None:
    _use(server, backend)
    cookie = login_cookie(server, ALICE)
    backend.put(ALICE, _issued(cookie) + 1 if backend.name == "file" else str(_issued(cookie) + 1))
    assert call(server, "GET", "/api/live/state", cookie=cookie)[0] == 401


def test_a_raised_floor_takes_effect_on_the_very_next_request_with_no_cache_window(
    server: DemoServer,  # noqa: F811
    backend: Backend,
) -> None:
    """Floors are read on every request. A cached floor would let a revoked session keep
    reading customer data, so there is deliberately no stale window to describe."""
    _use(server, backend)
    cookie = login_cookie(server, ALICE)
    for _ in range(3):
        assert call(server, "GET", "/api/live/state", cookie=cookie)[0] == 200
    backend.put(ALICE, VOID_FLOOR - 1 if backend.name == "file" else str(VOID_FLOOR - 1))
    assert call(server, "GET", "/api/live/state", cookie=cookie)[0] == 401
    backend.remove(ALICE)  # lowering it restores the session: nothing was remembered
    assert call(server, "GET", "/api/live/state", cookie=cookie)[0] == 200


def test_a_floor_is_per_operator(server: DemoServer, backend: Backend) -> None:  # noqa: F811
    _use(server, backend)
    alice = login_cookie(server, ALICE)
    bob = login_cookie(server, BOB)
    backend.put(ALICE, VOID_FLOOR - 1 if backend.name == "file" else str(VOID_FLOOR - 1))
    assert call(server, "GET", "/api/live/state", cookie=alice)[0] == 401
    assert call(server, "GET", "/api/live/state", cookie=bob)[0] == 200


def test_a_malformed_floor_voids_only_that_operators_sessions(
    server: DemoServer,  # noqa: F811
    backend: Backend,
) -> None:
    _use(server, backend)
    alice = login_cookie(server, ALICE)
    bob = login_cookie(server, BOB)
    backend.put(ALICE, "garbage" if backend.name == "redis" else {"x": 1})
    assert call(server, "GET", "/api/live/state", cookie=alice)[0] == 401
    assert call(server, "GET", "/api/live/state", cookie=bob)[0] == 200


def test_an_unreadable_floor_store_is_a_503_not_a_401_and_not_access(
    server: DemoServer,  # noqa: F811
    backend: Backend,
) -> None:
    _use(server, backend)
    cookie = login_cookie(server, ALICE)
    backend.break_storage()
    status, payload, _ = call(server, "GET", "/api/live/state", cookie=cookie)
    assert status == 503
    assert "unavailable" in payload["error"]
    backend.repair_storage()
    assert call(server, "GET", "/api/live/state", cookie=cookie)[0] == 200  # nothing latched


def test_stage_a_never_writes_a_floor_through_login_or_requests(
    server: DemoServer,  # noqa: F811
    backend: Backend,
) -> None:
    _use(server, backend)
    cookie = login_cookie(server, ALICE)
    call(server, "GET", "/api/live/state", cookie=cookie)
    call(server, "POST", "/api/admin/users/reset", {"username": ALICE}, cookie=admin_cookie(server))
    assert not (backend.dir / SESSION_FLOORS_FILE).exists()
    assert (
        USER_SESSION_FLOORS_KEY not in backend.redis.hashes
    )  # (passwords are seeded; floors never)


# --- every authenticated route is covered ---------------------------------------------

_GET_ROUTES = [
    "/api/state",
    "/api/live/state",
    "/api/live/archive",
    "/api/live/original?request_id=account-a:R-X",
    *sorted(_PAGE_PATHS),
]
_POST_ROUTES = [
    *[f"/api/live/{name}" for name in sorted(_LIVE_ACTIONS)],
    *[f"/api/live/{name}" for name in sorted(_LIVE_READS)],
    "/api/action/reset",
    "/api/action/anything",
]


def _revoke(backend: Backend, who: str) -> None:
    backend.put(who, VOID_FLOOR - 1 if backend.name == "file" else str(VOID_FLOOR - 1))


@pytest.mark.parametrize("path", _GET_ROUTES)
def test_every_authenticated_read_refuses_a_revoked_session(
    server: DemoServer,  # noqa: F811
    backend: Backend,
    path: str,
) -> None:
    _use(server, backend)
    cookie = login_cookie(server, ALICE)
    _revoke(backend, ALICE)
    status, _, _ = call(server, "GET", path, cookie=cookie)
    assert status == (302 if path in _PAGE_PATHS else 401)


@pytest.mark.parametrize("path", _POST_ROUTES)
def test_every_state_changing_route_refuses_a_revoked_session(
    server: DemoServer,  # noqa: F811
    backend: Backend,
    path: str,
) -> None:
    _use(server, backend)
    cookie = login_cookie(server, ALICE)
    _revoke(backend, ALICE)
    assert call(server, "POST", path, {"by": "x", "request_id": "r"}, cookie=cookie)[0] == 401


@pytest.mark.parametrize("path", _GET_ROUTES)
def test_every_authenticated_read_fails_closed_when_the_floor_is_unavailable(
    server: DemoServer,  # noqa: F811
    backend: Backend,
    path: str,
) -> None:
    _use(server, backend)
    cookie = login_cookie(server, ALICE)
    backend.break_storage()
    assert call(server, "GET", path, cookie=cookie)[0] == 503


@pytest.mark.parametrize("path", _POST_ROUTES)
def test_every_state_changing_route_fails_closed_when_the_floor_is_unavailable(
    server: DemoServer,  # noqa: F811
    backend: Backend,
    path: str,
) -> None:
    _use(server, backend)
    cookie = login_cookie(server, ALICE)
    backend.break_storage()
    assert call(server, "POST", path, {"by": "x", "request_id": "r"}, cookie=cookie)[0] == 503


def test_a_decision_re_reads_the_authoritative_floor_after_the_request_gate(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate passes, then the floor becomes unreadable before the decision is attributed
    to a person: the second, independent read refuses it (503) and nothing is decided."""
    cookie = login_cookie(server, ALICE)
    reads = {"n": 0}
    real = DemoServer.session_floor

    def flaky(self: DemoServer, username: str) -> int:
        reads["n"] += 1
        if reads["n"] >= 2:
            raise SessionFloorUnavailableError("synthetic")
        return real(self, username)

    monkeypatch.setattr(DemoServer, "session_floor", flaky)
    status, _, _ = call(
        server,
        "POST",
        "/api/live/request/confirm-enquiry",
        {"request_id": "account-a:R-X", "by": "Mallory"},
        cookie=cookie,
    )
    assert status == 503
    assert reads["n"] == 2


def test_the_original_message_read_re_reads_the_floor_too(
    server: DemoServer,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cookie = login_cookie(server, ALICE)
    calls = {"n": 0}
    real = DemoServer.session_floor

    def counting(self: DemoServer, username: str) -> int:
        calls["n"] += 1
        return real(self, username)

    monkeypatch.setattr(DemoServer, "session_floor", counting)
    call(server, "GET", "/api/live/original?request_id=account-a:R-X", cookie=cookie)
    assert calls["n"] >= 2  # the request gate and the individual-session check


# --- what floors do NOT touch ----------------------------------------------------------


def test_shared_and_admin_sessions_are_not_per_user_so_floors_do_not_apply(
    server: DemoServer,  # noqa: F811
    backend: Backend,
) -> None:
    _use(server, backend)
    backend.break_storage()
    shared = server_module._mint_session(ENV_DESK)
    assert call(server, "GET", "/api/live/state", cookie=f"translog_session={shared}")[0] in {
        200,
        401,
        403,
    }
    # The admin console has its own cookie and gate; a broken floor store does not lock it.
    assert call(server, "GET", "/api/admin/state", cookie=admin_cookie(server))[0] == 200


def test_a_floor_does_not_revoke_a_session_already_compromised_by_a_stolen_signing_key(
    server: DemoServer,  # noqa: F811
    backend: Backend,
) -> None:
    """Honest limit, pinned: a cookie forged with the signing key can claim ANY issue time,
    so a floor stops a stolen genuine cookie, not a forged one. Closing that needs the
    separate session-signing-key work (or rotating the dashboard credential)."""
    _use(server, backend)
    login_cookie(server, ALICE)
    _revoke(backend, ALICE)
    far_future = float(2**40)
    forged = _mint_user_session(ENV_DESK, ALICE, now=far_future - _SESSION_TTL_SECONDS)
    # Expiry is far in the future, so the forged value verifies and its issue time is
    # also far in the future: it clears any realistic floor.
    assert _session_issued_at(forged) >= VOID_FLOOR - 1 or _session_issued_at(forged) > 10**12


def test_sessions_that_embed_the_other_cookie_shape_are_unaffected_by_the_regex() -> None:
    assert re.fullmatch(r"\d+\..+\.[0-9a-f]{64}", _mint_user_session(ENV_DESK, ALICE))

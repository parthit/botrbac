"""A store that accepts a connection and then never answers.

The request that asked must end in seconds, and end refused: only the rate limiter may
carry on without the store."""

import os
import socket
import threading
import time

import httpx
import pytest
from starlette.testclient import TestClient

from scoped_drive_mcp.ratelimit import allow
from scoped_drive_mcp.server import build_app
from scoped_drive_mcp.store import MemoryStore, PostgresStore, RedisStore, backends
from scoped_drive_mcp.store import pg_connection as pg_module
from scoped_drive_mcp.store import redis as redis_module
from tests.conftest import BASE_URL, OWNER_EMAIL, build_tree, make_settings
from tests.dash import client, login, post
from tests.terminal_helpers import bearer as terminal_bearer
from tests.terminal_helpers import connect_terminal
from tests.test_mcp_oauth import INIT, bearer, connect

DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture
def silent_url():
    """An http:// address that takes every connection and never says a word."""
    server = socket.create_server(("127.0.0.1", 0), backlog=50)
    held: list[socket.socket] = []

    def hold() -> None:
        while True:
            try:
                held.append(server.accept()[0])
            except OSError:
                return

    threading.Thread(target=hold, daemon=True).start()
    yield f"http://127.0.0.1:{server.getsockname()[1]}"
    server.close()
    for conn in held:
        conn.close()


@pytest.fixture
def silent_store(silent_url, monkeypatch) -> RedisStore:
    monkeypatch.setattr(redis_module, "UPSTASH_TIMEOUT", httpx.Timeout(0.3))
    return RedisStore(silent_url, "token")


# ---- Upstash ------------------------------------------------------------------------


def test_the_upstash_client_in_use_has_a_timeout() -> None:
    """upstash-redis builds its HTTP client with none, and has no setting for it."""
    store = RedisStore("https://example.upstash.io", "token")
    live = store._redis._http._client.timeout
    assert (live.connect, live.read, live.write, live.pool) == (3.0, 5.0, 5.0, 5.0)


def test_readiness_says_no_within_seconds(silent_store) -> None:
    c = client(build_app(make_settings(), build_tree(), store=silent_store))
    started = time.monotonic()
    r = c.get("/health/ready")
    assert r.status_code == 503 and r.json() == {"status": "unavailable"}
    assert time.monotonic() - started < 3


def test_the_rate_limiter_lets_a_request_through(silent_store) -> None:
    """On purpose: a limiter outage must not take down sign-in (ratelimit.py)."""
    assert allow(silent_store, "login", "someone", 1, 60) is True


# ---- Postgres -----------------------------------------------------------------------


@pytest.fixture
def slow_postgres(monkeypatch) -> PostgresStore:
    if not DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set")
    store = PostgresStore(DATABASE_URL)
    store.get("warm")  # the tables exist before the clock gets tight
    monkeypatch.setattr(pg_module, "PG_ANSWER_SECONDS", 0.4)
    yield store
    store.close()


def test_a_statement_that_gets_no_answer_is_given_up_once(slow_postgres) -> None:
    """Also when the connection was reused: a read is not sent again for this."""
    assert len(slow_postgres._idle) == 1
    started = time.monotonic()
    with pytest.raises(pg_module.NoAnswerError):
        slow_postgres._read(lambda conn: conn.execute("SELECT pg_sleep(20)"))
    assert time.monotonic() - started < 2
    assert slow_postgres._idle == []
    assert slow_postgres.get("warm") is None  # the next call opens a new connection


def test_a_transaction_that_gets_no_answer_does_not_wait_again_to_roll_back(slow_postgres) -> None:
    seen = []

    def stuck(conn) -> None:
        seen.append(conn)
        with conn.transaction():
            conn.execute("SELECT pg_sleep(20)")

    started = time.monotonic()
    with pytest.raises(pg_module.NoAnswerError):
        slow_postgres._run(stuck)
    assert time.monotonic() - started < 2
    assert seen[0].closed and slow_postgres._idle == []


def test_requests_side_by_side_do_not_wait_for_each_other_in_turn(monkeypatch) -> None:
    """A database that signs people in and then goes quiet, on a new instance: every page
    needs the tables first, and only one request at a time looks after that."""
    if not DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set")
    monkeypatch.setattr(pg_module, "PG_ANSWER_SECONDS", 0.6)
    # A lock of its own: the server holds it until its statement ends, client or no client.
    monkeypatch.setattr(backends, "PG_SCHEMA_LOCK", 251)
    store = PostgresStore(DATABASE_URL)
    monkeypatch.setattr(store, "_create_schema", lambda conn: conn.execute("SELECT pg_sleep(8)"))
    ready = threading.Barrier(8)
    took: list[float] = []

    def read() -> None:
        ready.wait()
        started = time.monotonic()
        with pytest.raises(pg_module.NoAnswerError):
            store.get("anything")
        took.append(time.monotonic() - started)

    threads = [threading.Thread(target=read) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(took) == 8 and max(took) < 2  # one after the other is 4.8 seconds
    # The next request asks for itself: the database may be back.
    monkeypatch.undo()
    assert store.get("anything") is None
    store.close()


# ---- everything but the limiter refuses ---------------------------------------------


class Falters:
    """A MemoryStore whose nth call from now (and, with `for_good`, every later one)
    times out the way the Upstash client does."""

    kind = "memory"

    def __init__(self) -> None:
        self._real = MemoryStore()
        self._lock = threading.Lock()
        self.at: int | None = None
        self.for_good = False
        self.calls = 0

    def __getattr__(self, name: str):
        real = getattr(self._real, name)
        if name.startswith("_") or not callable(real):
            return real

        def call(*args, **kwargs):
            with self._lock:
                n, self.calls = self.calls, self.calls + 1
            if self.at is not None and (n == self.at or (self.for_good and n > self.at)):
                raise httpx.ReadTimeout("The read operation timed out")
            return real(*args, **kwargs)

        return call


@pytest.fixture
def faltering(world, oauth):
    store = Falters()
    app = build_app(
        make_settings(root_folder_id=None, allowlist_cache_ttl=0),
        world.as_user(OWNER_EMAIL),
        store=store,
        owner_drive_factory=lambda token: world.as_user(OWNER_EMAIL),
        oauth=oauth,
    )
    # As a browser sees it: an error nothing caught is a plain 500.
    c = TestClient(app, base_url=BASE_URL, follow_redirects=False, raise_server_exceptions=False)
    assert login(c).status_code == 303
    return c, store


def _at_every_call(store: Falters, send) -> list[httpx.Response]:
    """`send()` again and again, with the store failing one call later each time, until a
    run ends before the failing call is reached."""
    answers = []
    for for_good in (False, True):
        for at in range(200):
            store.at, store.for_good, store.calls = at, for_good, 0
            answers.append(send())
            if store.calls <= at:
                break
        else:
            raise AssertionError("the request never ran to its end")
    store.at = None
    return answers


def _read_file(c, token: str, file_id: str) -> httpx.Response:
    return c.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "read_file", "arguments": {"file_id": file_id}},
        },
        headers=bearer(token),
    )


def test_a_file_off_the_list_stays_unread_whichever_call_times_out(faltering) -> None:
    c, store = faltering
    post(c, "/grant", file_id="proj")
    token = connect(c)[1]["access_token"]
    allowed = _read_file(c, token, "proj-notes").text
    assert '"isError":true' not in allowed.replace(" ", "") and "structuredContent" in allowed
    answers = _at_every_call(store, lambda: _read_file(c, token, "priv-secret"))
    assert len(answers) > 6
    for r in answers:
        assert r.status_code != 200 or '"isError":true' in r.text.replace(" ", ""), r.text


def test_a_disconnected_assistant_stays_out_whichever_call_times_out(faltering) -> None:
    c, store = faltering
    token = connect(c)[1]["access_token"]
    assert c.post("/mcp", json=INIT, headers=bearer(token)).status_code == 200
    (grant,) = c.app.state.dashboard.mcp_oauth.list_grants(OWNER_EMAIL)
    assert c.app.state.dashboard.mcp_oauth.revoke(grant.id, OWNER_EMAIL)
    assert c.post("/mcp", json=INIT, headers=bearer(token)).status_code == 401
    answers = _at_every_call(store, lambda: c.post("/mcp", json=INIT, headers=bearer(token)))
    assert all(r.status_code != 200 for r in answers)


def test_a_disconnected_terminal_stays_out_whichever_call_times_out(faltering) -> None:
    c, store = faltering
    issued = connect_terminal(c)

    def ask() -> httpx.Response:
        return c.get("/api/terminal/policy", headers=terminal_bearer(issued))

    assert ask().status_code == 200
    post(c, f"/terminal/t/{issued['terminal_id']}/revoke")
    assert ask().status_code == 401
    assert all(r.status_code != 200 for r in _at_every_call(store, ask))


def test_nobody_gets_in_while_the_store_says_nothing(faltering) -> None:
    c, store = faltering
    post(c, "/grant", file_id="proj")
    token = connect(c)[1]["access_token"]
    issued = connect_terminal(c)
    store.at, store.for_good, store.calls = 0, True, 0
    assert c.get("/overview").status_code != 200
    assert _read_file(c, token, "proj-notes").status_code != 200
    assert c.get("/api/terminal/policy", headers=terminal_bearer(issued)).status_code != 200

"""A slow Activity write holds up only its own call, and the CDN keeps the public pages."""

import threading
import time

import anyio
import pytest

from scoped_drive_mcp.server import build_app
from scoped_drive_mcp.store import ActivityLog, MemoryStore, PrefixedStore
from tests.conftest import OWNER_EMAIL, make_settings
from tests.dash import MCP_HEADERS, client, login, post
from tests.test_mcp_oauth import LIST, bearer, connect

BAD_TOKEN = "x" * 43
GUIDES = ("/docs", "/docs/security", "/docs/roles", "/faq", "/about")
LEGAL = ("/terms", "/privacy")


class SlowStore(MemoryStore):
    """A store that can be told to hold its next read, or its next Activity row, until
    `release`. It gives up in the end, so a caller that waits for it is not stuck."""

    def __init__(self) -> None:
        super().__init__()
        self.slow = ""
        self.reached = threading.Event()
        self.gate = threading.Event()
        self.gave_up = False

    def hold(self, kind: str) -> None:
        self.slow = kind

    def release(self) -> None:
        self.gate.set()

    def _pass(self, kind: str) -> None:
        if self.slow != kind:
            return
        self.slow = ""
        self.reached.set()
        if not self.gate.wait(timeout=2.5):
            self.gave_up = True

    def get(self, key):
        self._pass("read")
        return super().get(key)

    def hget(self, key, field):
        self._pass("read")
        return super().hget(key, field)

    def read_many(self, reads):
        self._pass("read")
        return super().read_many(reads)

    def log_row(self, key, *args, **kwargs):
        self._pass("row")
        return super().log_row(key, *args, **kwargs)

    def rows(self) -> list[dict]:
        return ActivityLog(PrefixedStore(self)).recent()


@pytest.fixture
def store() -> SlowStore:
    return SlowStore()


@pytest.fixture
def app(world, store, oauth):
    return build_app(
        make_settings(root_folder_id=None, allowlist_cache_ttl=0),
        world.as_user(OWNER_EMAIL),
        store=store,
        owner_drive_factory=lambda _token: world.as_user(OWNER_EMAIL),
        oauth=oauth,
    )


def tool_call(tool: str, **arguments) -> dict:
    params = {"name": tool, "arguments": arguments}
    return {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": params}


def kept_by_the_cdn(response) -> bool:
    """Whether Vercel's CDN stores this answer: its published rules for one with
    `s-maxage`. (https://vercel.com/docs/caching/cdn-cache#cacheable-response-criteria)"""
    cache = response.headers.get("cache-control", "").lower()
    vary = [name.strip() for name in response.headers.get("vary", "").lower().split(",")]
    return (
        response.status_code == 200
        and "s-maxage=300" in cache
        and not any(word in cache for word in ("private", "no-store", "no-cache"))
        and "set-cookie" not in response.headers
        and "cookie" not in vary
        and "*" not in vary
    )


# ---- the feature ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "good_token", "row"),
    [
        (tool_call("list_allowed"), True, {"tool": "list_allowed", "decision": "allow"}),
        (
            tool_call("read_file", file_id="priv-secret"),
            True,
            {"tool": "read_file", "decision": "deny", "reason": "out_of_scope"},
        ),
        (LIST, False, {"event": "auth", "reason": "invalid_token"}),
    ],
    ids=["a call", "a refused call", "a refused token"],
)
def test_a_slow_activity_row_holds_up_only_its_own_call(app, store, body, good_token, row) -> None:
    with client(app) as c:  # one event loop for everything this client sends
        assert login(c).status_code == 303
        assert post(c, "/grant", file_id="proj").status_code == 303
        _id, token = connect(c)
        headers = bearer(token["access_token"] if good_token else BAD_TOKEN)
        answers = []
        caller = threading.Thread(
            target=lambda: answers.append(c.post("/mcp", json=body, headers=headers))
        )
        store.hold("row")
        caller.start()
        assert store.reached.wait(timeout=5)
        other = c.get("/health")
        waited = store.gave_up
        store.release()
        caller.join(timeout=5)
        assert other.status_code == 200
        assert not waited, "another request waited for this call's Activity row"
        assert answers[0].status_code == (200 if good_token else 401)
        assert any(row.items() <= saved.items() for saved in store.rows())


def test_the_cdn_keeps_the_legal_pages_and_nothing_personal(app) -> None:
    c = client(app)
    for path in LEGAL:
        assert kept_by_the_cdn(c.get(path)), path
    for path in ("/", "/login"):
        assert "s-maxage" not in c.get(path).headers.get("cache-control", ""), path
    assert login(c).status_code == 303
    for path in (*GUIDES, "/overview", "/connections", "/activity"):
        page = c.get(path)
        assert page.status_code == 200
        assert not (OWNER_EMAIL in page.text and "s-maxage" in page.headers["cache-control"]), path


# ---- what the original shipped --------------------------------------------------------


@pytest.mark.parametrize("path", GUIDES)
def test_the_cdn_keeps_the_guides(app, path) -> None:
    page = client(app).get(path)
    assert kept_by_the_cdn(page), {
        name: page.headers.get(name) for name in ("cache-control", "vary", "set-cookie")
    }


def test_a_refused_token_is_recorded_when_its_caller_hangs_up(app, store) -> None:
    """The caller goes away while its token is being looked up in the store."""
    sent = {**MCP_HEADERS, "Host": "drive-test.example.com", "Authorization": f"Bearer {BAD_TOKEN}"}
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "root_path": "",
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in sent.items()],
        "client": ("203.0.113.9", 50000),
        "server": ("drive-test.example.com", 443),
    }

    async def receive() -> dict:
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(_message) -> None:
        return None

    async def hang_up() -> None:
        async with anyio.create_task_group() as request:
            request.start_soon(app, scope, receive, send)
            while not store.reached.is_set():
                await anyio.sleep(0.005)
            request.cancel_scope.cancel()
            store.release()
        # The server goes on running, so a row written after the caller left counts too.
        until = time.monotonic() + 2
        while not store.rows() and time.monotonic() < until:
            await anyio.sleep(0.02)

    store.hold("read")
    anyio.run(hang_up)
    assert [(r.get("event"), r.get("reason")) for r in store.rows()] == [("auth", "invalid_token")]

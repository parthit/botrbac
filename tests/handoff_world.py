"""Two people with two assistants each, for the tests of handoffs/: the real pages, the real
/mcp and any of the three stores."""

import threading
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from botrbac_server.auth import current_actor
from botrbac_server.handoffs.records import HandoffError
from botrbac_server.store import MemoryStore, PrefixedStore, RedisStore
from tests.conftest import EVE, OWNER_EMAIL
from tests.dash import client, login, post
from tests.test_external_sharing import _error, _pair
from tests.test_limits import _PerThread
from tests.test_mcp_oauth import CLAUDE, GROK, connect
from tests.test_multi_user import CAROL, _app, _mcp
from tests.test_store_backends import REDIS_URL

NOTES = "proj-notes"  # on the owner's Allowed list, inside the folder they allowed
BESIDE = "proj-other"  # in the same folder, allowed as well, and never handed over
SECRET = "sk_live_" + "4eC39HqLyjWDarjtT1zdp7dc"


class Someone:
    """A person: their browser and their two connected assistants."""

    def __init__(self, app: Any, email: str, code: str) -> None:
        self.app, self.email = app, email
        self.page = client(app)
        assert login(self.page, code).status_code == 303
        self.tokens: dict[str, str] = {}
        self.grants: dict[str, str] = {}

    def add(self, name: str, role: str, *on: str) -> None:
        redirect = CLAUDE if "Claude" in name else GROK
        _, token = connect(self.page, redirect, name, role=role)
        self.tokens[name] = token["access_token"]
        for grant in self.app.state.dashboard.mcp_oauth.list_grants(self.email):
            if grant.client_name == name:
                self.grants[name] = grant.id
        if on:
            self.switch(name, **dict.fromkeys(on, True))

    def switch(self, name: str, **features: bool) -> None:
        form = {f"feature_{k}": "on" for k, v in features.items() if v}
        shown = ",".join(features)
        r = post(
            self.page,
            "/oauth/grants/features",
            grant_id=self.grants[name],
            features_shown=shown,
            **form,
        )
        assert r.status_code == 303, r.text

    def raw(self, name: str, tool: str, **arguments: Any) -> dict[str, Any]:
        return _mcp(self.page, self.tokens[name], tool, **arguments)

    def call(self, name: str, tool: str, **arguments: Any) -> dict[str, Any]:
        out = self.raw(name, tool, **arguments)
        assert out["isError"] is False, out
        return out["structuredContent"]

    def refused(self, name: str, tool: str, **arguments: Any) -> dict[str, Any]:
        return _error(self.raw(name, tool, **arguments))


class World:
    def __init__(self, world: Any, store: Any, oauth: Any) -> None:
        self.drive = world
        world.add(BESIDE, "beside.txt", "text/plain", ["proj"], b"beside quartz", owner=OWNER_EMAIL)
        self.app = _app(world, store, oauth)
        self.book = self.app.state.handoffs
        self.store = self.book.store
        self.told: list[tuple[str, str]] = []
        self.book.notify = lambda who, what: self.told.append((who, what))
        self.now: float | None = None
        self.ada = Someone(self.app, OWNER_EMAIL, "owner-code")
        self.eve = Someone(self.app, EVE, "eve-code")
        self.ada.add("Ada Claude", "editor", "handoffs_send")
        self.ada.add("Ada Grok", "viewer")
        self.eve.add("Eve Claude", "editor")
        self.eve.add("Eve Grok", "viewer")
        assert post(self.ada.page, "/grant", file_id="proj").status_code == 303
        self.link = _pair(self.app, OWNER_EMAIL, EVE)

    def third(self) -> Someone:
        return Someone(self.app, CAROL, "carol-code")

    def later(self, seconds: float) -> None:
        """Let time pass for handoffs, without waiting for it."""
        self.now = (self.now or self.book.clock()) + seconds
        now = self.now
        self.book.clock = lambda: now
        self.book.book.clock = lambda: now

    # As a person on a page: with their address as the actor and no assistant calling.
    def by(self, email: str, name: str, *args: Any, **more: Any) -> Any:
        token = current_actor.set(email)
        try:
            return getattr(self.book, name)(*([email, *args]), **more)
        finally:
            current_actor.reset(token)

    def no(self, email: str, name: str, *args: Any, **more: Any) -> str:
        try:
            self.by(email, name, *args, **more)
        except HandoffError as exc:
            return exc.code
        raise AssertionError(f"{name} was not refused")

    def draft(self, may: str = "edit", to: str = EVE, **more: Any) -> str:
        """The owner's Claude writes one for Eve."""
        out = self.ada.call(
            "Ada Claude",
            "create_handoff",
            to=to,
            title="Fix the notes",
            brief="Make the notes say beta.",
            files=[{"id": NOTES, "may": may}],
            **more,
        )
        return str(out["handoff_id"])

    def send(self, handoff_id: str) -> dict[str, Any]:
        _, digest = self.by(OWNER_EMAIL, "preview", handoff_id)
        return self.by(OWNER_EMAIL, "approve", handoff_id, digest)

    def accept(self, handoff_id: str, name: str = "Eve Claude", turn: int = 1) -> dict[str, Any]:
        return self.by(EVE, "accept", handoff_id, turn, self.eve.grants[name])

    def open(self, may: str = "edit", **more: Any) -> str:
        """One that Eve's Claude is working on."""
        handoff_id = self.draft(may, **more)
        self.send(handoff_id)
        self.accept(handoff_id)
        return handoff_id

    def run_free(self) -> None:
        for email in (OWNER_EMAIL, EVE):
            token = current_actor.set(email)
            try:
                self.book.free.set_pairing(email, self.link, True)
            finally:
                current_actor.reset(token)

    def state(self, handoff_id: str) -> str:
        return str(self.book._current(handoff_id)["state"])

    def rows(self, email: str) -> list[dict[str, Any]]:
        token = current_actor.set(email)
        try:
            return list(self.app.state.dashboard.activity.recent(200))
        finally:
            current_actor.reset(token)


def at_once(calls: list[Callable[[], Any]]) -> list[str]:
    """Run them at the same moment: "ok" or the refusal's code for each."""
    gate = threading.Barrier(len(calls))

    def one(call: Callable[[], Any]) -> str:
        gate.wait()
        try:
            call()
        except HandoffError as exc:
            return exc.code
        return "ok"

    with ThreadPoolExecutor(len(calls)) as pool:
        return list(pool.map(one, calls))


@pytest.fixture(params=["memory", "postgres", "redis"])
def store(request: Any) -> Any:
    """Each of the three stores, with names of its own that no other test uses."""
    space = f"t{uuid.uuid4().hex[:12]}:"
    if request.param == "memory":
        return MemoryStore()
    if request.param == "postgres":
        return PrefixedStore(request.getfixturevalue("pg_store"), prefix=space)
    if not REDIS_URL:
        pytest.skip("TEST_REDIS_URL is not set")
    redis = RedisStore.__new__(RedisStore)
    redis._redis = _PerThread()
    return PrefixedStore(redis, prefix=space)

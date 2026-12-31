"""Two people with two assistants each, for the tests of handoffs/: the real pages, the real
/mcp and any of the three stores."""

import base64
import json
import secrets
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from botrbac_cli import identity
from botrbac_cli.handoffs import bundle, seal
from botrbac_server.auth import current_actor
from botrbac_server.handoffs.code import PIECE
from botrbac_server.handoffs.records import HandoffError
from botrbac_server.store import MemoryStore, PrefixedStore, RedisStore
from tests.conftest import EVE, OWNER_EMAIL
from tests.dash import client, login, post
from tests.test_external_sharing import _error, _pair
from tests.test_limits import _PerThread
from tests.test_mcp_oauth import CLAUDE, GROK, LIST, bearer, connect
from tests.test_multi_user import CAROL, _app, _mcp
from tests.test_store_backends import REDIS_URL

NOTES = "proj-notes"  # on the owner's Allowed list, inside the folder they allowed
BESIDE = "proj-other"  # in the same folder, allowed as well, and never handed over
SECRET = "_".join(("sk", "live", "4eC39HqLyjWD" + "arjtT1zdp7dc"))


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
        self.switch(name, **dict.fromkeys(("handoffs", *on), True))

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

    def arguments(self, name: str, tool: str) -> dict[str, Any]:
        """The arguments the tool takes, as tools/list says."""
        listed = self.page.post("/mcp", json=LIST, headers=bearer(self.tokens[name]))
        tools = {t["name"]: t["inputSchema"] for t in listed.json()["result"]["tools"]}
        return dict(tools[tool]["properties"])

    def refused(self, name: str, tool: str, **arguments: Any) -> dict[str, Any]:
        return _error(self.raw(name, tool, **arguments))


class World:
    def __init__(self, world: Any, store: Any, oauth: Any, **settings: Any) -> None:
        self.drive = world
        world.add(BESIDE, "beside.txt", "text/plain", ["proj"], b"beside quartz", owner=OWNER_EMAIL)
        self.app = _app(world, store, oauth, settings=settings)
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

    def draft(
        self, may: str = "edit", to: str = EVE, limits: dict[str, Any] | None = None, **more: Any
    ) -> str:
        """The owner's Claude writes one for Eve. The limits are the owner's to choose."""
        out = self.ada.call(
            "Ada Claude",
            "create_handoff",
            to=to,
            title="Fix the notes",
            brief="Make the notes say beta.",
            files=[{"id": NOTES, "may": may}],
            **more,
        )
        if limits is not None:
            self.by(OWNER_EMAIL, "change_draft", out["handoff_id"], {"limits": limits})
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
                self.book.free.set_pairing(email, self.link, True, where="any", warned=True)
            finally:
                current_actor.reset(token)

    def call_or_error(
        self, who: Someone, name: str, handoff_id: str, kind: str, text: str
    ) -> dict[str, Any]:
        """A message by an assistant: the answer, or the refusal."""
        said: dict[str, Any] = {"handoff_id": handoff_id, "kind": kind, "text": text}
        if kind == "again":
            said["turn"] = self.book._current(handoff_id)["turn"]
        out = who.raw(name, "message_handoff", **said)
        return _error(out) if out["isError"] else dict(out["structuredContent"])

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


# ---- computers ---------------------------------------------------------------------------

PATCH = b"""diff --git a/src/add.py b/src/add.py
index 1111111..2222222 100644
--- a/src/add.py
+++ b/src/add.py
@@ -1,2 +1,2 @@
 def add(a, b):
-    return a - b
+    return a + b
"""


class Computer:
    """A computer logged in as one person, with keys of its own. It signs what it sends."""

    def __init__(self, w: "World", who: Someone, name: str) -> None:
        self.w, self.who, self.name = w, who, name
        self.sign_key = Ed25519PrivateKey.generate()
        self.seal_key = X25519PrivateKey.generate()
        c = who.page
        started = c.post("/api/terminal/device", json={"hostname": name, "os": "Linux"}).json()
        code = started["user_code"]
        form = {"code": code, "role_id": "read-only", "name": name}
        assert post(c, "/device/approve", **form).status_code == 303
        issued = c.post(
            "/api/terminal/token",
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "device_code": started["device_code"],
                "public_key": identity.public_text(self.sign_key),
            },
        ).json()
        self.id, self.token = issued["terminal_id"], issued["access_token"]
        assert self.ask("key", key=identity.public_text(self.seal_key)) == {"registered": True}

    def send(self, action: str, **body: Any) -> Any:
        path, content = f"{identity.HANDOFFS_PATH}{action}", json.dumps(body).encode()
        ts, nonce = str(int(time.time())), secrets.token_urlsafe(18)
        kid = identity.key_id(identity.public_text(self.sign_key))
        said = identity.canonical("POST", path, content, ts, nonce, kid)
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "X-Botrbac-Signature": "ed25519=" + base64.b64encode(self.sign_key.sign(said)).decode(),
            "X-Botrbac-Key-Id": kid,
            "X-Botrbac-Timestamp": ts,
            "X-Botrbac-Nonce": nonce,
        }
        return self.who.page.post(path, content=content, headers=headers)

    def ask(self, action: str, **body: Any) -> dict[str, Any]:
        r = self.send(action, **body)
        assert r.status_code == 200, r.text
        return dict(r.json())

    def no(self, action: str, **body: Any) -> str:
        r = self.send(action, **body)
        assert r.status_code >= 400, r.text
        return str(r.json()["error"])

    # As `botrbac handoff create` and `return` do it.
    def fields(self, to: str, made: bundle.Bundle | None = None, **more: Any) -> tuple[Any, str]:
        made = made or bundle.Bundle("a" * 40, "b" * 40, PATCH, title="Fix add", brief="Finish.")
        text = bundle.dump(made)
        body = {
            "to": to, "kind": "code", "sealed": False, "title": made.title, "brief": made.brief,
            "parts": len(cut(text)), "size": len(text), "check": bundle.check_code(text),
            "files": [{"path": c.path, "change": c.what} for c in made.changes()],
            "base": made.base, "patch_sha256": made.patch_sha256, **more,
        }  # fmt: skip
        return body, text

    def upload(self, handoff_id: str, turn: int, direction: str, pieces: list[str]) -> Any:
        last = None
        for seq, data in enumerate(pieces, 1):
            last = self.ask(
                "part", id=handoff_id, turn=turn, direction=direction, seq=seq, data=data
            )
        return last

    def create(self, to: str, made: bundle.Bundle | None = None, **more: Any) -> str:
        body, text = self.fields(to, made, **more)
        handoff_id = self.ask("create", **body)["id"]
        self.upload(handoff_id, 1, "out", cut(text))
        return str(handoff_id)

    def give(
        self, handoff_id: str, turn: int = 1, notes: str = "Done.", **more: Any
    ) -> dict[str, Any]:
        back = bundle.Bundle(
            "a" * 40, "c" * 40, PATCH, title="Fix add", notes=notes, over="b" * 40,
            claimed=("src/add.py",),
        )  # fmt: skip
        text = bundle.dump(back)
        self.upload(handoff_id, turn, "back", cut(text))
        return self.ask(
            "return", id=handoff_id, turn=turn, parts=len(cut(text)), size=len(text),
            summary=notes, claimed=["src/add.py"], patch_sha256=back.patch_sha256, **more,
        )  # fmt: skip

    def own(self) -> seal.Own:
        return seal.Own(
            seal.Computer(
                self.who.email,
                self.id,
                identity.public_text(self.seal_key),
                identity.public_text(self.sign_key),
            ),
            self.seal_key,
            self.sign_key,
        )


def cut(text: str) -> list[str]:
    return [text[i : i + PIECE] for i in range(0, len(text), PIECE)]

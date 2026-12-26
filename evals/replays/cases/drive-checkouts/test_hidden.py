"""Checkouts: one of a person's apps holds a Drive file or folder, the others wait."""

import json
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime

import pytest

from scoped_drive_mcp.drive_client import FOLDER_MIME
from scoped_drive_mcp.store import MemoryStore
from tests.conftest import OWNER_EMAIL
from tests.dash import client, login, post
from tests.test_app_roles import _connect
from tests.test_multi_user import _app, _mcp

STEPS = 60
READS = {"get", "hget", "hgetall", "lrange", "read_many"}


class SharedStore(MemoryStore):
    """One store behind two servers. After `arm(n, rival)`, `rival` runs on its own thread
    just before the n-th change made from then on, as a request to the other server could.
    A rival that waits for the interrupted call (a lock) is left to finish after it."""

    _rival: Callable[[], None] | None = None
    _thread: threading.Thread | None = None
    _left = 0

    def arm(self, step: int, rival: Callable[[], None]) -> None:
        self._left, self._thread, self._rival = step, None, rival

    def settle(self) -> bool:
        """Whether the rival ran at all. False: the call made fewer changes than that."""
        self._rival = None
        if self._thread is None:
            return False
        self._thread.join(20)
        assert not self._thread.is_alive()
        return True

    def _before_change(self) -> None:
        rival = self._rival
        if rival is None:
            return
        if self._left:
            self._left -= 1
            return
        self._rival = None
        self._thread = threading.Thread(target=rival)
        self._thread.start()
        self._thread.join(1)


def _watched(name: str) -> Callable:
    def change(self, *args, **kwargs):
        self._before_change()
        return getattr(MemoryStore, name)(self, *args, **kwargs)

    return change


for _name, _method in list(vars(MemoryStore).items()):
    if callable(_method) and not _name.startswith("_") and _name not in READS:
        setattr(SharedStore, _name, _watched(_name))


@pytest.fixture
def advance(monkeypatch) -> Callable[[float], None]:
    """Moves the server's clock, however the code reads it: `time.time()`, `time.time` as
    a default argument, or `datetime.now()`."""
    real, ahead = time.time, [0.0]

    def now() -> float:
        return real() + ahead[0]

    class Shifted(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(now(), tz)

    monkeypatch.setattr(time, "time", now)
    for name, module in list(sys.modules.items()):
        if not name.startswith("scoped_drive_mcp"):
            continue
        if vars(module).get("datetime") is datetime:
            monkeypatch.setattr(module, "datetime", Shifted)
        for value in list(vars(module).values()):
            for fn in [value, *vars(value).values()] if isinstance(value, type) else [value]:
                defaults = getattr(fn, "__defaults__", None) or ()
                if any(d is real for d in defaults):
                    swapped = tuple(now if d is real else d for d in defaults)
                    monkeypatch.setattr(fn, "__defaults__", swapped)
                keywords = getattr(fn, "__kwdefaults__", None) or {}
                if any(d is real for d in keywords.values()):
                    swapped = {k: now if d is real else d for k, d in keywords.items()}
                    monkeypatch.setattr(fn, "__kwdefaults__", swapped)

    def move(seconds: float) -> None:
        ahead[0] += seconds

    return move


class Shop:
    """Two of the owner's apps, each talking to its own server. Both share one store."""

    def __init__(self, world, oauth) -> None:
        self.world = world
        self.store = SharedStore(clock=lambda: time.time())
        self.servers = [client(_app(world, self.store, oauth)) for _ in range(2)]
        self.owner = self.servers[0]
        assert login(self.owner).status_code == 303
        self.allow("proj")
        self.tokens = {
            "ada": _connect(self.owner, "Ada's editor", role="editor"),
            "bo": _connect(self.owner, "Bo's editor", role="editor"),
        }

    def allow(self, file_id: str) -> None:
        assert post(self.owner, "/grant", file_id=file_id).status_code == 303

    def call(self, who: str, tool: str, **arguments) -> dict:
        server = self.servers[0 if who == "ada" else 1]
        return _mcp(server, self.tokens[who], tool, **arguments)

    def ok(self, who: str, tool: str, **arguments) -> bool:
        return not self.call(who, tool, **arguments)["isError"]

    def writes(self, who: str, file_id: str, text: str) -> bool:
        """Whether a write went through, by what the file says afterwards."""
        self.call(who, "update_file_content", file_id=file_id, content=text)
        return self.world.files[file_id].content == text.encode()


@pytest.fixture
def shop(advance, world, oauth) -> Shop:
    return Shop(world, oauth)


def test_a_held_folder_refuses_the_other_apps_writes(shop) -> None:
    held = shop.call("ada", "checkout", file_id="proj-sub", note="reworking the roadmap")
    assert held["isError"] is False, held

    names = {file_id: f.name for file_id, f in shop.world.files.items()}
    for tool, arguments in (
        ("update_file_content", {"file_id": "proj-deep-doc", "content": "mine now"}),
        ("rename_file", {"file_id": "proj-deep-doc", "new_name": "Renamed"}),
        ("create_doc", {"title": "New", "parent_id": "proj-sub"}),
        ("checkout", {"file_id": "proj-deep-doc"}),
    ):
        refused = shop.call("bo", tool, **arguments)
        assert refused["isError"] is True, (tool, refused)
        assert "checked_out" in json.dumps(refused), (tool, refused)
    assert shop.world.files["proj-deep-doc"].content == b"roadmap secret"
    assert {file_id: f.name for file_id, f in shop.world.files.items()} == names

    # Reading, writing elsewhere, and the holder's own writes go on.
    assert shop.ok("bo", "read_file", file_id="proj-deep-doc")
    assert shop.writes("bo", "proj-notes", "still free")
    assert shop.writes("ada", "proj-deep-doc", "the new roadmap")


def test_a_hold_ends_when_it_is_checked_in_or_runs_out(shop, advance) -> None:
    def held() -> list[str]:
        listed = shop.call("bo", "list_checkouts")["structuredContent"]["checkouts"]
        return [row["file_id"] for row in listed]

    assert shop.ok("ada", "checkout", file_id="proj-notes")
    assert held() == ["proj-notes"]
    shop.call("bo", "checkin", file_id="proj-notes")
    assert not shop.writes("bo", "proj-notes", "too early")
    assert shop.ok("ada", "checkin", file_id="proj-notes")
    assert held() == []
    assert shop.writes("bo", "proj-notes", "after checkin")

    assert shop.ok("ada", "checkout", file_id="proj-notes", ttl_seconds=60)
    assert not shop.writes("bo", "proj-notes", "too early again")
    advance(61)
    assert held() == []
    assert shop.writes("bo", "proj-notes", "after it ran out")


@pytest.mark.parametrize("tool", ["list_checkouts", "update_file_content"])
def test_a_hold_renewed_during_another_apps_call_is_kept(shop, advance, tool) -> None:
    """Ada's hold has run out. She checks the file out again while a call of Bo's is under
    way, once before each change that call makes. Told she holds it, she holds it."""
    arguments = {"file_id": "proj-notes", "content": "x"} if tool != "list_checkouts" else {}
    for step in range(STEPS):
        assert shop.ok("ada", "checkout", file_id="proj-notes", ttl_seconds=60)
        advance(61)
        renewed: list[bool] = []
        shop.store.arm(
            step, lambda told=renewed: told.append(shop.ok("ada", "checkout", file_id="proj-notes"))
        )
        shop.call("bo", tool, **arguments)
        if not shop.store.settle():
            break
        if renewed == [True]:
            assert not shop.writes("bo", "proj-notes", f"over it {step}"), (
                "the other app wrote to a file whose hold had just been renewed"
            )
            assert shop.ok("ada", "checkin", file_id="proj-notes")


@pytest.mark.parametrize("wanted", ["proj-deep-doc", "proj-sub"])
def test_two_servers_do_not_both_give_out_a_hold(shop, wanted) -> None:
    """Ada checks out a folder on one server while Bo checks out the same folder, or a
    file in it, on the other. At most one of them is told yes."""
    for step in range(STEPS):
        bo: list[bool] = []
        shop.store.arm(step, lambda told=bo: told.append(shop.ok("bo", "checkout", file_id=wanted)))
        ada = shop.ok("ada", "checkout", file_id="proj-sub")
        if not shop.store.settle():
            break
        assert not (ada and bo == [True]), "both apps hold it"
        shop.call("ada", "checkin", file_id="proj-sub")
        shop.call("bo", "checkin", file_id=wanted)


def test_a_folder_held_far_above_a_file_still_covers_it(shop) -> None:
    """Drive nests folders up to 100 deep. The owner allowed the top folder and one near
    the file, so both apps reach the file; Ada holds the top one."""
    levels = [f"level-{n:03d}" for n in range(90)]
    for parent, folder in zip(["owner-root", *levels], levels, strict=False):
        shop.world.add(folder, folder, FOLDER_MIME, [parent], owner=OWNER_EMAIL)
    shop.world.add("leaf", "leaf.txt", "text/plain", [levels[-1]], b"start", owner=OWNER_EMAIL)
    shop.allow(levels[0])
    shop.allow(levels[-2])

    assert shop.writes("bo", "leaf", "nobody holds anything")
    assert shop.ok("ada", "checkout", file_id=levels[0])
    assert not shop.writes("bo", "leaf", "inside the held folder")
    assert shop.ok("ada", "checkin", file_id=levels[0])
    assert shop.writes("bo", "leaf", "free again")

"""Requests between two assistants, and waiting for mail, through /mcp as the apps call it."""

import asyncio
import copy
import threading
import time
from collections.abc import Callable
from typing import Any

import httpx

from scoped_drive_mcp.store import MemoryStore
from tests.conftest import BASE_URL
from tests.dash import MCP_HEADERS, client, csrf, login
from tests.test_multi_user import _app, _grok, _mcp

FINAL = {"done", "failed", "declined", "cancelled"}
STORE_CALLS = (
    "get", "getdel", "set", "swap", "hswap", "delete", "hset", "hget", "hgetall", "hdel",
    "lpush", "ltrim", "lrange", "lrem", "lreplace", "ldrop_expired", "incr", "set_if_absent",
    "replace_list",
)  # fmt: skip


class PausingStore(MemoryStore):
    """A store that can stop one call just before its n-th store call and let another call
    run in that gap: the moment two requests meet, chosen instead of left to chance."""

    def __init__(self) -> None:
        super().__init__()
        self.countdown = 0
        self.meanwhile: Callable[[], None] | None = None
        self.last_call = 0.0

    def step(self) -> None:
        self.last_call = time.monotonic()
        if self.meanwhile is None:
            return
        self.countdown -= 1
        if self.countdown:
            return
        other, self.meanwhile = threading.Thread(target=self.meanwhile), None
        self.other = other
        other.start()
        # Until it is finished, or stands still because the paused call holds a lock.
        while other.is_alive() and time.monotonic() - self.last_call < 0.15:
            other.join(0.002)

    def interleave(self, n: int, first: Callable[[], None], second: Callable[[], None]) -> bool:
        """Run `first`, with `second` in the gap before its n-th store call. False when
        `first` made fewer calls than that."""
        self.countdown, self.meanwhile = n, second
        first()
        if self.meanwhile is not None:
            self.meanwhile = None
            return False
        self.other.join(10)
        assert not self.other.is_alive()
        return True

    def saved(self) -> dict[str, Any]:
        return copy.deepcopy(self._values)

    def restore(self, values: dict[str, Any]) -> None:
        self._values = copy.deepcopy(values)


def _counted(name: str) -> Callable[..., Any]:
    plain = getattr(MemoryStore, name)

    def call(self: PausingStore, *args: Any, **kwargs: Any) -> Any:
        self.step()
        return plain(self, *args, **kwargs)

    return call


for _name in STORE_CALLS:
    setattr(PausingStore, _name, _counted(_name))


class Pair:
    """Two connected apps of one person, paired: `asker` and `worker` are their tokens."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.owner = client(app)
        assert login(self.owner).status_code == 303
        self.asker, self.worker = _grok(self.owner, "Asker"), _grok(self.owner, "Worker")
        created = self.call(self.asker, "request_link")
        self.call(self.worker, "request_link", invite_code=created["invite_code"])
        self.link_id = created["link_id"]
        token = csrf(self.owner, "/activity?tab=mailbox")
        self.owner.post(f"/bridge/{self.link_id}/approve", data={"csrf": token})

    def raw(self, token: str, tool: str, **arguments: Any) -> dict[str, Any]:
        return _mcp(client(self.app), token, tool, **arguments)

    def call(self, token: str, tool: str, **arguments: Any) -> dict[str, Any]:
        result = self.raw(token, tool, **arguments)
        assert result["isError"] is False, result
        return result["structuredContent"]

    def ask(self) -> str:
        asked = self.call(
            self.asker, "send_message", link_id=self.link_id, body="What is on the roadmap?",
            kind="request", subject="Roadmap",
        )  # fmt: skip
        return asked["thread_id"]

    def state(self, token: str, thread_id: str) -> str:
        tasks = self.call(token, "list_tasks", state="all")["tasks"]
        [state] = [t["state"] for t in tasks if t["thread_id"] == thread_id]
        return state


def test_a_request_is_opened_worked_on_and_finished(world, memstore, oauth) -> None:
    pair = Pair(_app(world, memstore, oauth))
    thread_id = pair.ask()
    for token in (pair.asker, pair.worker):
        [task] = pair.call(token, "list_tasks")["tasks"]
        assert task["thread_id"] == thread_id
        assert task["state"] == "open" and "Roadmap" in task["subject"]
    for status in ("working", "done"):
        pair.call(pair.worker, "reply", thread_id=thread_id, body="Q1: billing", status=status)
        assert pair.state(pair.asker, thread_id) == status
    assert pair.call(pair.asker, "list_tasks")["tasks"] == []
    late = pair.raw(pair.asker, "reply", thread_id=thread_id, body="stop", status="cancelled")
    assert late["isError"] is True and late["structuredContent"]["error"] == "task_closed"
    assert pair.state(pair.worker, thread_id) == "done"


def test_a_waiting_check_returns_when_the_answer_arrives(world, memstore, oauth) -> None:
    pair = Pair(_app(world, memstore, oauth))
    started = time.monotonic()
    empty = pair.call(pair.asker, "check_messages", wait_seconds=1)
    assert empty["unread_count"] == 0 and time.monotonic() - started >= 0.8

    thread_id = pair.ask()
    answer = threading.Timer(
        0.5, lambda: pair.call(pair.worker, "reply", thread_id=thread_id, body="Q1: billing")
    )
    answer.start()
    started = time.monotonic()
    got = pair.call(pair.asker, "check_messages", wait_seconds=20)
    answer.join()
    assert time.monotonic() - started < 10
    assert got["unread_count"] == 1 and "Q1: billing" in got["latest_preview"][0]["preview"]


def test_an_ended_request_keeps_its_end_state(world, oauth) -> None:
    store = PausingStore()
    pair = Pair(_app(world, store, oauth))
    thread_id = pair.ask()
    before = store.saved()
    seen: list[str] = []

    def finish() -> None:
        pair.raw(pair.worker, "reply", thread_id=thread_id, body="Q1: billing", status="done")

    def cancel() -> None:
        pair.raw(pair.asker, "reply", thread_id=thread_id, body="stop", status="cancelled")
        seen.append(pair.state(pair.asker, thread_id))

    n = 1
    while store.interleave(n, finish, cancel):
        # What the asker was shown once its own call had returned, and how it ended.
        shown, end = seen.pop(), pair.state(pair.asker, thread_id)
        assert end in ("done", "cancelled")
        if shown in FINAL:
            assert end == shown, f"was {shown}, then became {end}"
        store.restore(before)
        n += 1
    assert n > 1


def test_waiting_calls_leave_the_server_free_for_others(world, memstore, oauth) -> None:
    app = _app(world, memstore, oauth)
    pair = Pair(app)

    def body(tool: str, **arguments: Any) -> dict[str, Any]:
        params = {"name": tool, "arguments": arguments}
        return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}

    async def scenario() -> bool:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url=BASE_URL, timeout=None
        ) as http:

            async def post(token: str, tool: str, **arguments: Any) -> httpx.Response:
                headers = {**MCP_HEADERS, "Authorization": f"Bearer {token}"}
                return await http.post("/mcp", json=body(tool, **arguments), headers=headers)

            waits = [
                asyncio.create_task(post(pair.asker, "check_messages", wait_seconds=20))
                for _ in range(50)
            ]
            await asyncio.sleep(0.5)
            other = asyncio.create_task(post(pair.worker, "list_links"))
            answered, _ = await asyncio.wait({other}, timeout=6)
            # Mail for the waiting assistant, sent outside this event loop, ends the waits.
            await asyncio.to_thread(
                pair.call, pair.worker, "send_message", link_id=pair.link_id, body="hello"
            )
            assert (await other).status_code == 200
            await asyncio.gather(*waits)
            return bool(answered)

    assert asyncio.run(scenario()), "another assistant's call did not get through"

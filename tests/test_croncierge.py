"""Croncierge 0.2.0 behind the gateway: the real server (from PyPI, through uvx), and two
real `botrbac gateway` processes with the roles the website offers as templates."""

import asyncio
import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from mcp import Client, MCPError, StdioServerParameters

from botrbac_cli import policy, state
from botrbac_cli.events import (
    FORBIDDEN,
    LIST,
    POLL,
    STREAM,
    ListParams,
    NotificationFilter,
    PollParams,
    StreamParams,
)
from botrbac_cli.main import SERVER_TEMPLATES
from botrbac_cli.queue import AuditQueue
from botrbac_server.terminal.roles import TEMPLATES
from tests.terminal_helpers import cache_policy, log_in_offline

CRONCIERGE = ["uvx", "--python", "3.12", "croncierge==0.2.0"]
ROLES = {name: chosen for name, _what, chosen in TEMPLATES}
pytestmark = pytest.mark.skipif(shutil.which("uvx") is None, reason="needs uvx")


@pytest.fixture(scope="module")
def croncierge(tmp_path_factory) -> Iterator[str]:
    """One server for both agents, as docs/croncierge.md sets it up."""
    got = subprocess.run(  # noqa: S603 (fixed argv)
        [*CRONCIERGE, "--help"], capture_output=True, text=True, timeout=110
    )
    if got.returncode != 0:
        pytest.skip(f"uvx could not get croncierge: {got.stderr.strip()[-200:]}")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    folder = tmp_path_factory.mktemp("croncierge")
    log = (folder / "log").open("w")
    program = subprocess.Popen(  # noqa: S603 (fixed argv)
        [*CRONCIERGE, "--port", str(port), "--db", str(folder / "events.db")],
        stdout=log,
        stderr=log,
    )
    try:
        for _ in range(300):
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 1):
                break
            assert program.poll() is None, (folder / "log").read_text()
            time.sleep(0.1)
        else:
            raise AssertionError((folder / "log").read_text())
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        program.terminate()
        program.wait(30)
        log.close()


@pytest.fixture(autouse=True)
def _no_session(monkeypatch) -> None:
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")


class Agent:
    def __init__(self, client: Client, home: Path):
        self.client = client
        self.home = home
        self.heard: asyncio.Queue[Any] = asyncio.Queue()

    async def call(self, tool: str, **arguments: Any) -> str:
        """The answer's text; raises AssertionError with it when the call was refused."""
        said = await self.client.call_tool(f"croncierge__{tool}", arguments)
        text = "".join(getattr(part, "text", "") for part in said.content)
        assert not said.is_error, text
        return text

    async def refused(self, tool: str, **arguments: Any) -> str:
        said = await self.client.call_tool(f"croncierge__{tool}", arguments)
        assert said.is_error, said
        return str(said.content[0].text)

    async def events(self) -> list[str]:
        try:
            return [e["name"] for e in (await self.client.request(LIST, ListParams())).events]
        except MCPError as exc:
            raise AssertionError(exc.error) from exc


@contextlib.asynccontextmanager
async def agent(url: str, home: Path, patterns: list[str], computer: str) -> AsyncIterator[Agent]:
    """An agent whose computer has this role, with a `botrbac gateway` process of its own."""
    previous = os.environ.get("BOTRBAC_HOME")
    os.environ["BOTRBAC_HOME"] = str(home)
    try:
        log_in_offline()
        cache_policy(patterns)
        saved = state.read_json("policy.json")
        saved["policy"]["terminal"] = {"id": f"t_{computer}", "name": computer}
        state.write_json("policy.json", saved)
        entry = {**SERVER_TEMPLATES["croncierge"], "url": url}
        state.write_json("config.json", {"servers": {"croncierge": entry}})
        program = StdioServerParameters(
            command=sys.executable,
            args=["-m", "botrbac_cli.main", "gateway", "--agent", "claude-code"],
            env=dict(os.environ),
        )
        heard: list[Agent] = []

        def keep(message: Any) -> Any:
            heard[0].heard.put_nowait(message)

        client = Client(program, cache=None, middleware=[NotificationFilter(keep)])
        heard.append(Agent(client, home))
        async with client:
            yield heard[0]
    finally:
        if previous is None:
            del os.environ["BOTRBAC_HOME"]
        else:
            os.environ["BOTRBAC_HOME"] = previous


def rows(home: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    monkeypatch.setenv("BOTRBAC_HOME", str(home))
    return AuditQueue().pending()


@pytest.mark.anyio
async def test_a_worker_takes_and_finishes_a_task_that_a_viewer_can_only_watch(
    croncierge, tmp_path, monkeypatch
) -> None:
    lead_role = [*ROLES["Croncierge worker"], "croncierge/create_task", "croncierge/post"]
    async with (
        agent(croncierge, tmp_path / "lead", lead_role, "lead") as lead,
        agent(croncierge, tmp_path / "work", ROLES["Croncierge worker"], "work") as worker,
        agent(croncierge, tmp_path / "view", ROLES["Croncierge viewer"], "view") as viewer,
    ):
        assert await worker.events() == ["croncierge__messages", "croncierge__tasks"]
        listening = asyncio.create_task(
            worker.client.request(
                STREAM,
                StreamParams(name="croncierge__tasks", arguments={"boards": ["reviews"]}),
            )
        )
        first = await asyncio.wait_for(worker.heard.get(), 20)
        assert first.method == "notifications/events/active"

        made = await lead.call("create_task", board="reviews", title="Read it", **{"from": "ceo"})
        assert '"ceo"' not in made and "claude-code/lead-" in made
        got = await asyncio.wait_for(worker.heard.get(), 20)
        assert got.method == "notifications/events/event"
        assert got.params["name"] == "croncierge__tasks"
        assert got.params["data"]["type"] == "task.available"
        task = got.params["data"]["payload"]["task_id"]

        # The worker acts as itself, whoever it says it is.
        await worker.call("claim_task", task_id=task, **{"from": "claude-code/lead"})
        shown = await viewer.call("list_tasks")
        assert "claude-code/work-" in shown and "Read it" in shown
        await worker.call("finish_task", task_id=task, result="Fine.")
        await lead.call("create_task", board="reviews", title="Still here")

        # A viewer changes nothing and is woken by nothing.
        for tool, arguments in (
            ("delete_board", {"board": "reviews"}),
            ("claim_task", {"task_id": task}),
            ("post", {"channel": "general", "message": "hi"}),
        ):
            said = await viewer.refused(tool, **arguments)
            assert "Blocked by Bot RBAC" in said and f"add croncierge/{tool}" in said
        assert "Still here" in await viewer.call("list_tasks")
        assert await viewer.events() == []
        for ask in (
            viewer.client.request(POLL, PollParams(name="croncierge__tasks")),
            viewer.client.request(STREAM, StreamParams(name="croncierge__messages")),
        ):
            with pytest.raises(MCPError) as refused:
                await ask
            assert refused.value.error.code == FORBIDDEN
        assert "croncierge__delete_board" not in {
            t.name for t in (await viewer.client.list_tools()).tools
        }
        # A worker has what its template says and no more.
        assert "Blocked by Bot RBAC" in await worker.refused("delete_board", board="reviews")
        with pytest.raises(MCPError) as refused:
            await worker.client.request(POLL, PollParams(name="croncierge__pings"))
        assert refused.value.error.code == FORBIDDEN

        # What is for the lead does not reach the worker, whatever name it asks under.
        for arguments in ({"agent": "claude-code/lead", "all": True}, {"all": True}):
            with pytest.raises(MCPError, match="all is not allowed"):
                await worker.client.request(
                    POLL, PollParams(name="croncierge__tasks", arguments=arguments)
                )
        listening.cancel()
        await asyncio.wait({listening})

    logged = rows(tmp_path / "view", monkeypatch)
    denied = [r["tool"] for r in logged if r["decision"] == "deny"]
    assert denied == [
        "croncierge/delete_board",
        "croncierge/claim_task",
        "croncierge/post",
        "event/croncierge/tasks",
        "event/croncierge/messages",
    ]
    logged = rows(tmp_path / "work", monkeypatch)
    assert "event/croncierge/tasks" in {r["tool"] for r in logged if r["decision"] == "allow"}
    assert "Read it" not in json.dumps(logged) and task not in json.dumps(logged)


# What docs/croncierge.md says about names. A new release that adds one fails here.
SENDS_AS = {
    "claim_task", "create_task", "delete_message", "edit_message", "finish_task",
    "label_message", "mark_read", "post", "reply", "update_task",
}  # fmt: skip
READS_AS = {
    "read_board": {"agent", "unread_by"},
    "read_channel": {"agent", "unread_by"},
    "show_board": {"agent"},
    "show_tasks": {"agent"},
}


@pytest.mark.anyio
async def test_the_documented_names_are_the_servers(croncierge) -> None:
    async with Client(croncierge, cache=None) as direct:
        tools = {t.name: t for t in (await direct.list_tools()).tools}
        listed = (await direct.request(LIST, ListParams())).events
    takes = {name: set(t.input_schema.get("properties", {})) for name, t in tools.items()}
    assert {name for name, given in takes.items() if "from" in given} == SENDS_AS
    reads = {name: given & {"agent", "unread_by"} for name, given in takes.items()}
    assert {name: given for name, given in reads.items() if given} == READS_AS
    assert all("from" in tools[name].input_schema["required"] for name in SENDS_AS)
    named = {e["name"] for e in listed if "agent" in e["inputSchema"]["properties"]}
    assert named == {"messages", "tasks"}
    # The viewer has exactly the tools the server says only read.
    reading = {n for n, t in tools.items() if t.annotations and t.annotations.read_only_hint}
    viewer = {p.partition("/")[2] for p in ROLES["Croncierge viewer"] if p[0:10] == "croncierge"}
    assert viewer == reading, viewer ^ reading


@pytest.mark.anyio
async def test_messages_reach_only_the_agent_they_are_for(croncierge, tmp_path) -> None:
    talks = [*ROLES["Croncierge worker"], "croncierge/post"]
    async with (
        agent(croncierge, tmp_path / "a", talks, "alpha") as alpha,
        agent(croncierge, tmp_path / "b", talks, "beta") as beta,
        agent(croncierge, tmp_path / "c", talks, "gamma") as gamma,
    ):
        shown = next(
            t for t in (await beta.client.list_tools()).tools if t.name == "croncierge__post"
        )
        assert "from" not in shown.input_schema["required"]

        async def mail(who: Agent, cursor: str | None = None, agent: str = "me") -> Any:
            ask = PollParams(name="croncierge__messages", arguments={"agent": agent}, cursor=cursor)
            return await who.client.request(POLL, ask)

        beta_from, gamma_from = (await mail(beta)).cursor, (await mail(gamma)).cursor
        # Beta says something, so alpha learns the name to write to.
        said = json.loads(await beta.call("post", channel="general", message="here"))
        beta_is = said["data"]["payload"]["from"]
        assert beta_is.startswith("claude-code/beta-")
        await alpha.call("post", channel="general", message="for beta", to=[beta_is])
        [got] = [e for e in (await mail(beta, beta_from)).events]
        assert got["data"]["payload"]["message"] == "for beta"
        assert got["data"]["payload"]["from"].startswith("claude-code/alpha-")
        # Gamma asks as beta, and gets its own mail: none.
        assert (await mail(gamma, gamma_from, agent=beta_is)).events == []

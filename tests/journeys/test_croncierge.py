"""Run 9: the real Croncierge behind `botrbac gateway`, with the website's two role templates.

Two computers log in to the app, and Ann gives one the worker role and one the viewer role on
the website. tests/test_croncierge.py goes further into what the gateway does with it."""

import json
import re
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

import pytest
from mcp import Client, MCPError, StdioServerParameters

from botrbac_cli.events import FORBIDDEN, POLL, PollParams
from tests.journeys.world import Computer, Person, World
from tests.test_croncierge import Agent, croncierge  # noqa: F401 - a fixture
from tests.test_croncierge import pytestmark as needs_uvx

pytestmark = [pytest.mark.anyio, needs_uvx]


def _computer(ann: Person, folder: Path, name: str, template: str, url: str, *more: str) -> Client:
    """A computer logged in to the app, with this role template, its gateway started."""
    computer = Computer(folder, name)
    computer.log_in(ann)
    computer.run("servers", "add", "croncierge", "--template", "croncierge", "--url", url)
    ann.role_from_template(template, computer, *more)
    computer.run("sync")
    line = computer.line("gateway", "--agent", "claude-code")
    return Client(
        StdioServerParameters(command=line[0], args=line[1:], env=computer.env), cache=None
    )


async def test_run_9_croncierge(
    w: World,
    croncierge: str,  # noqa: F811
    tmp_path: Path,
    saw: Callable[[str], None],
) -> None:
    assert urlparse(croncierge).hostname == "127.0.0.1"
    ann = w.person("ann")
    makes = ("croncierge/create_task", "croncierge/create_board")
    async with (
        _computer(ann, tmp_path, "worker", "Croncierge worker", croncierge, *makes) as one,
        _computer(ann, tmp_path, "viewer", "Croncierge viewer", croncierge) as two,
    ):
        worker, viewer = Agent(one, tmp_path), Agent(two, tmp_path)
        board = {"boards": ["boxes"]}
        start = await one.request(POLL, PollParams(name="croncierge__tasks", arguments=board))
        made = json.loads(await worker.call("create_task", board="boxes", title="Count them"))
        task = re.findall(r'"task_id": ?"?([\w-]+)', json.dumps(made))[0]
        ask = PollParams(name="croncierge__tasks", arguments=board, cursor=start.cursor)
        heard = await one.request(POLL, ask)
        assert [e["data"]["type"] for e in heard.events] == ["task.available"]
        await worker.call("claim_task", task_id=task)
        await worker.call("finish_task", task_id=task, result="There are 80.")
        assert "Count them" in await viewer.call("list_tasks")
        saw("the worker was woken, claimed and finished a task the viewer can see")

        for tool, how in (("delete_board", {"board": "boxes"}), ("claim_task", {"task_id": task})):
            assert "Blocked by Bot RBAC" in await viewer.refused(tool, **how)
        assert "Blocked by Bot RBAC" in await worker.refused("delete_board", board="boxes")
        assert "Count them" in await viewer.call("list_tasks")
        assert await viewer.events() == []
        for event in ("tasks", "messages", "pings"):
            with pytest.raises(MCPError) as no:
                await two.request(POLL, PollParams(name=f"croncierge__{event}"))
            assert no.value.error.code == FORBIDDEN
    saw("the viewer could not delete the board, claim, or get any event")

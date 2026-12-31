"""Run 9: the real Croncierge behind `botrbac gateway`, with the website's two role templates.

Three computers log in to the app, and Ann gives one the worker role, one the viewer role and one
the worker role with leave to add tasks, on the website. tests/test_croncierge.py goes further
into what the gateway does with it."""

import json
import re
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

import anyio
import pytest
from mcp import Client, MCPError, StdioServerParameters

from botrbac_cli.events import FORBIDDEN, POLL, PollParams
from tests.journeys.world import Computer, Person, World
from tests.test_croncierge import Agent, croncierge  # noqa: F401 - a fixture
from tests.test_croncierge import pytestmark as needs_uvx

pytestmark = [pytest.mark.anyio, needs_uvx]


def _gateway(ann: Person, computer: Computer, template: str, url: str, *more: str) -> Client:
    """Croncierge added to a computer that has this role template, and its gateway started."""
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
    lead, worker, viewer = every = [Computer(tmp_path, n) for n in ("lead", "worker", "viewer")]
    async with anyio.create_task_group() as logging_in:
        for computer in every:
            logging_in.start_soon(anyio.to_thread.run_sync, computer.log_in, ann)
    works, looks = "Croncierge worker", "Croncierge viewer"
    async with (
        _gateway(ann, lead, works, croncierge, "croncierge/create_task") as zero,
        _gateway(ann, worker, works, croncierge) as one,
        _gateway(ann, viewer, looks, croncierge) as two,
    ):
        lead, worker, viewer = (Agent(each, tmp_path) for each in (zero, one, two))
        board = {"boards": ["boxes"]}
        start = await one.request(POLL, PollParams(name="croncierge__tasks", arguments=board))
        made = json.loads(await lead.call("create_task", board="boxes", title="Count them"))
        task = re.findall(r'"task_id": ?"?([\w-]+)', json.dumps(made))[0]
        ask = PollParams(name="croncierge__tasks", arguments=board, cursor=start.cursor)
        heard = await one.request(POLL, ask)
        assert [e["data"]["type"] for e in heard.events] == ["task.available"]
        await worker.call("claim_task", task_id=task)
        assert "Count them" in await viewer.call("list_tasks")
        await worker.call("finish_task", task_id=task, result="There are 80.")
        await lead.call("create_task", board="boxes", title="Count again")
        saw("the worker was woken, claimed and finished a task the viewer can see")

        for tool, how in (("delete_board", {"board": "boxes"}), ("claim_task", {"task_id": task})):
            assert "Blocked by Bot RBAC" in await viewer.refused(tool, **how)
        assert "Blocked by Bot RBAC" in await worker.refused("delete_board", board="boxes")
        assert "Count again" in await viewer.call("list_tasks")
        assert await viewer.events() == []
        for event in ("tasks", "messages", "pings"):
            with pytest.raises(MCPError) as no:
                await two.request(POLL, PollParams(name=f"croncierge__{event}"))
            assert no.value.error.code == FORBIDDEN
    saw("the viewer could not delete the board, claim, or get any event")

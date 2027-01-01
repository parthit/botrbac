"""Run 5: "20 reads, then ask me", and 25 reads at the same moment."""

import json
from collections.abc import Callable

import anyio
import pytest

from tests.journeys.world import World

pytestmark = pytest.mark.anyio


async def test_run_5_limits(w: World, saw: Callable[[str], None]) -> None:
    ann = w.person("ann")
    ann.allow("ann-work")
    claude = ann.connect("Claude")
    ann.press("/connections", "/limits/set", subject=f"app:{claude.grant}", reads="20",
              at_limit="ask")  # fmt: skip
    assert "20 reads, then ask me." in ann.page("/connections")

    async with claude.session() as agent:
        worked: list[str] = []
        stopped: list[dict] = []

        async def read(number: int) -> None:
            file = ("ann-budget", "ann-plan", "ann-notes")[number % 3]
            failed, said = await agent._call("read_file", {"file_id": file})
            if failed:
                stopped.append(said)
            else:
                assert "forty-two" in said["content"]
                worked.append(file)

        async with anyio.create_task_group() as at_once:
            for number in range(25):
                at_once.start_soon(read, number)
        assert (len(worked), len(stopped)) == (20, 5)
        assert {said["error"] for said in stopped} == {"limit_reached"}
        assert "forty-two" not in json.dumps(stopped)
        items = ann.inbox("limit")
        assert len(items) == 1, items
        assert (await agent.refused("read_file", file_id="ann-plan"))["error"] == "limit_reached"
        assert ann.inbox("limit") == items
        saw("25 reads at once: 20 worked, 5 refused, one Inbox item")

        ann.press(f"/inbox?item={items[0]}", "/limits/more", "Allow 20 more")
        assert ann.inbox("limit") == []
        await agent.do("read_file", file_id="ann-plan")
        for _ in range(19):
            await agent.do("read_file", file_id="ann-plan")
        await agent.refused("read_file", file_id="ann-plan")
        [item] = ann.inbox("limit")
        ann.press(f"/inbox?item={item}", "/limits/stop", "Stop here")
        assert (await agent.refused("read_file", file_id="ann-plan"))["error"] == "limit_reached"
        assert ann.inbox("limit") == []
    saw("Allow 20 more gave exactly 20; Stop here keeps refusing")

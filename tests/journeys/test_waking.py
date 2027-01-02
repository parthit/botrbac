"""Runs 1, 2, 11, 12 and 15: an agent is woken, one goes quiet, clocks ring, older clients work,
and the person hears of work and wake-ups that stopped."""

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import anyio
import pytest

from tests.journeys.world import HOOK, Person, Session, World, world

pytestmark = pytest.mark.anyio
Saw = Callable[[str], None]


async def _refused_then_approved(w: World, agent: Session, file: str) -> str:
    """The agent is refused a file; the id of the request that waits for its person."""
    said = await agent.refused("read_file", file_id=file)
    assert said["error"] == "access_required", said
    assert "forty-two" not in json.dumps(said)
    return str(said["request_id"])


async def test_run_1_approve_and_carry_on_by_polling(w: World, saw: Saw) -> None:
    ann = w.person("ann")
    async with ann.connect("Claude").session() as agent:
        await agent.poll("access.approved")  # listening, from now on
        request = await _refused_then_approved(w, agent, "ann-budget")
        assert await agent.poll("access.approved") == []

        async def carries_on() -> None:
            event = await agent.until("access.approved", request)
            assert set(event["data"]) == {"type", "id", "at"}
            read = await agent.do("read_file", file_id="ann-budget")
            assert "the budget says forty-two" in read["content"]

        async with anyio.create_task_group() as both:
            both.start_soon(carries_on)
            await anyio.to_thread.run_sync(
                lambda: ann.press(f"/requests/{request}", f"/requests/{request}/approve")
            )
        saw("refused, approved, woken by a poll and read the file")

        ann.press("/files", "/revoke", having={"file_id": "ann-budget"})
        said = await agent.refused("read_file", file_id="ann-budget")
        assert said["error"] == "access_required"
        assert await agent.poll("access.approved") == []
    saw("removed: refused, and nothing more was heard")


async def test_run_1_approve_and_carry_on_by_webhook(w: World, saw: Saw) -> None:
    ann = w.person("ann")
    async with ann.connect("Claude").session() as agent:
        # An address nobody has approved yet is asked about, and not contacted.
        await agent.subscribe_waits("access.approved", "/agent/claude")
        ann.press("/activity?tab=mailbox", "/events/action", "Approve", {"action": "approve"})
        await agent.subscribe("access.approved", "/agent/claude")

        request = await _refused_then_approved(w, agent, "ann-plan")
        assert w.receiver.events == []
        ann.press(f"/requests/{request}", f"/requests/{request}/approve")
        [event] = w.receiver.wait(1)
        assert event["data"]["id"] == request and set(event["data"]) == {"type", "id", "at"}
        assert "plan" not in json.dumps(event)
        assert "forty-two" in (await agent.do("read_file", file_id="ann-plan"))["content"]
        saw("the host was approved first; refused, approved, woken by a signed post, read")

        ann.press("/files", "/revoke", having={"file_id": "ann-plan"})
        await agent.refused("read_file", file_id="ann-plan")
        w.advance(minutes=10)
        assert w.tick() == 200
        assert len(w.receiver.events) == 1
    saw("removed: refused, and nothing more was posted")


async def test_run_2_agent_goes_quiet(w: World, saw: Saw) -> None:
    ann = w.person("ann")
    parts = ("tasks", "tasks_create", "tasks_claim")
    first, second = ann.connect("First", *parts), ann.connect("Second", *parts)
    async with second.session() as two:
        async with first.session() as one:
            await two.poll("task.available")
            task = (await one.do("add_task", title="Count the boxes"))["task_id"]
            await two.until("task.available", task)
            claim = (await one.do("claim_task", task_id=task))["claim"]
            await one.do("update_task", task_id=task, claim=claim, note="Counted 40 so far")
            assert (await two.refused("claim_task", task_id=task))["error"] != "lease_lost"
        # The first one is gone: its connection is closed, and nobody renews.
        w.advance(minutes=31)
        await two.until("task.available", task)
        got = await two.do("claim_task", task_id=task)
        assert "Counted 40 so far" in json.dumps(got) and got["claim"] != claim
        await two.do("finish_task", task_id=task, claim=got["claim"], result="There are 80.")
        saw("claimed and left; 31 minutes later the second heard, got the note and finished it")

        async with first.session() as late:
            for tool, more in (
                ("update_task", {"note": "back"}),
                ("finish_task", {"result": "There are 40."}),
                ("release_task", {}),
            ):
                said = await late.refused(tool, task_id=task, claim=claim, **more)
                assert said["error"] == "lease_lost", said
        shown = json.dumps(await two.do("find_tasks", task_id=task))
        assert "There are 80." in shown and "There are 40." not in shown
    assert "Count the boxes" not in ann.activity()
    saw("back late, the first was refused (lease_lost) and the result stands")


PARIS = ZoneInfo("Europe/Paris")


@pytest.mark.parametrize(
    ("change", "start", "rings"),
    [
        # 02:30 does not exist on 28 March: it rings when the clocks jump to 03:00.
        ("forward", "2027-03-27T12:00", ["2027-03-28T03:00+02:00", "2027-03-29T02:30+02:00"]),
        # 02:30 comes twice on 31 October: it rings the first time only.
        ("back", "2027-10-30T12:00", ["2027-10-31T02:30+02:00", "2027-11-01T02:30+01:00"]),
    ],
)
async def test_run_11_clocks(change: str, start: str, rings: list[str], saw: Saw) -> None:
    at = datetime.fromisoformat(start).replace(tzinfo=PARIS)
    with world(at=at.isoformat()) as w:
        ann = w.person("ann")
        claude = ann.connect("Claude", "alarms")
        async with claude.session() as agent:
            await agent.poll("clock.due")
            made = await agent.do("set_alarm", note="Back up", zone="Europe/Paris", at="02:30")
            alarm = made["alarm_id"]
            heard: list[str] = []
            for _ in range(48 * 2):  # two days, half an hour at a time
                w.advance(minutes=30)
                for event in await agent.poll("clock.due"):
                    assert event["data"]["id"] == alarm
                    heard.append(_local(w.order("now")))
            assert [h[:16] for h in heard] == [r[:16] for r in rings], heard
            assert [h[-6:] for h in heard] == [r[-6:] for r in rings]
        saw(f"clocks {change}: rang {' and '.join(rings)}, once each")


def _local(now: float) -> str:
    return datetime.fromtimestamp(now, PARIS).isoformat(timespec="minutes")


async def test_run_11_clocks_a_missed_tick_and_a_double_one(w: World, saw: Saw) -> None:
    ann = w.person("ann")
    async with ann.connect("Claude", "alarms").session() as agent:
        await agent.subscribe_waits("clock.due", "/agent/claude")
        ann.press("/activity?tab=mailbox", "/events/action", "Approve", {"action": "approve"})
        await agent.subscribe("clock.due", "/agent/claude")
        await agent.do("set_alarm", note="Look at the queue", zone="UTC", every_minutes=15)
        w.advance(minutes=16)
        async with anyio.create_task_group() as twice:  # two schedulers at the same moment
            for _ in range(2):
                twice.start_soon(anyio.to_thread.run_sync, w.tick)
        assert w.tick() == 200  # and once more after them
        assert len(w.receiver.wait(1)) == len(w.receiver.events) == 1
        saw("three ticks for one round: one ring")

        w.advance(minutes=61)  # four rounds with no tick at all
        assert w.tick() == 200
        w.receiver.wait(2)
        assert w.tick() == 200 and len(w.receiver.events) == 2
        [alarm] = (await agent.do("list_alarms"))["alarms"]
        assert alarm["missed"] >= 3, alarm
    assert w.tick("not-the-secret-of-this-server") == 401
    saw(f"an hour without a tick: one ring, {alarm['missed']} counted as missed")


async def test_run_12_old_clients(saw: Saw) -> None:
    with world(listed="hooks.example.com") as w:
        ann = w.person("ann")
        ann.allow("ann-budget")
        sender, reader = ann.connect("Sender", "mailbox"), ann.connect("Reader", "mailbox")
        # A client of the older protocol, which opens with `initialize`.
        async with sender.session(mode="legacy") as old:
            assert old.client.protocol_version == "2025-11-25"
            tools = {tool.name for tool in (await old.client.list_tools()).tools}
            assert "read_file" in tools and "find_tasks" not in tools
            assert "forty-two" in (await old.do("read_file", file_id="ann-budget"))["content"]
            said = await old.refused("read_file", file_id="ann-payroll")
            assert said["error"] == "access_required"
            saw("a 2025-11-25 client lists, reads and is refused as before")

            # An existing wake-up: a URL and a key pasted on Connections, no events.
            this = {"app": reader.grant, "action": "save"}
            ann.press("/connections", "/bridge/webhook", having=this,
                      url=f"{HOOK}/wake/reader", sender_key="wake-key-1234")  # fmt: skip
            async with reader.session() as new:
                await _pair(ann, old, new)
                before = len(w.receiver.pings)
                sent = await old.do("send_message", to="Reader", body="The boxes came.")
                w.receiver.wait(before + 1, "pings")
                assert "boxes" not in json.dumps(w.receiver.pings)
                got = await new.do("get_thread", thread_id=sent["thread_id"])
                assert "The boxes came." in json.dumps(got)
            assert w.receiver.events == []
            assert len(w.receiver.pings) == before + 1
        saw("its message woke the other one through a saved wake-up, once, with ids only")


def test_run_12_old_clients_the_sdk_before_2(w: World, saw: Saw) -> None:
    """mcp 1.30 itself, as an app that has not been updated runs it."""
    if shutil.which("uv") is None:
        pytest.skip("needs uv")
    ann = w.person("ann")
    ann.allow("ann-budget")
    token = ann.connect("Older app").token
    line = ["uv", "run", "--no-project", "--with", "mcp==1.30.0", "python",
            str(Path(__file__).with_name("old_client.py"))]  # fmt: skip
    about = [f"{w.base}/mcp", token, "ann-budget", "ann-payroll"]
    done = subprocess.run(  # noqa: S603 - our own script
        [*line, *about], capture_output=True, text=True, timeout=110, check=False,
        cwd=Path(__file__).parent, env={**os.environ, "NO_PROXY": "127.0.0.1"},
    )  # fmt: skip
    if "Failed to fetch" in done.stderr:
        pytest.skip(f"uv could not get mcp 1.30: {done.stderr.strip()[-200:]}")
    assert done.returncode == 0, done.stderr[-3000:]
    said = json.loads(done.stdout.splitlines()[-1])
    assert said["sdk"] == "1.30.0" and "read_file" in said["tools"]
    assert not said["read"][0] and "forty-two" in said["read"][1]
    assert said["refused"][0] and "access_required" in said["refused"][1]
    saw(f"mcp {said['sdk']} on {said['protocol']}: lists, reads, and is refused the file beside it")


async def test_run_15_the_person_hears_of_quiet_work_and_a_dead_wake_up(saw: Saw) -> None:
    with world(listed="hooks.example.com") as w:
        ann = w.person("ann")
        sender, reader = ann.connect("Sender", "mailbox"), ann.connect("Reader", "mailbox")
        this = {"app": reader.grant}
        ann.press("/connections", "/bridge/webhook", having={**this, "action": "save"},
                  url=f"{HOOK}/wake/reader", sender_key="wake-key-1234")  # fmt: skip
        async with sender.session() as one, reader.session() as two:
            await _pair(ann, one, two)
            asked = await one.do("send_message", to="Reader", body="Count the boxes.",
                                 kind="request", subject="Boxes")  # fmt: skip
            w.receiver.wait(1, "pings")
            w.advance(hours=71)
            ann.back_again()
            assert ann.inbox("nudge") == [] and ann.inbox("wake-failed") == []
            w.advance(hours=2)
            ann.back_again()
            [nudge] = ann.inbox("nudge")
            shown = ann.words(f"/inbox?item={nudge}")
            assert "Quiet for 3 days: what Sender asked Reader" in shown and "Boxes" in shown
            assert ann.inbox("nudge") == []  # opening it read it
            w.advance(hours=73)
            ann.back_again()
            assert ann.inbox("nudge") == [nudge]  # still quiet three days on
            await two.do("reply", thread_id=asked["thread_id"], body="There are 80.", status="done")
            assert "Quiet for" not in ann.words("/inbox?show=all")
            saw("a request nobody answered was in the Inbox after 3 days, again after 6, then done")

            w.receiver.down = True
            sent = await one.do("send_message", to="Reader", body="Are you there?")
            assert sent["wake"]["status"] == "failed", sent
            assert ann.inbox("wake-failed") == [f"wake-failed:{reader.grant}"]
            shown = ann.words(f"/inbox?item=wake-failed:{reader.grant}")
            assert "Reader could not be woken" in shown and "hooks.example.com" in shown
            assert "/wake/reader" not in shown and "wake-key" not in shown
            w.receiver.down = False
            ann.press("/connections", "/bridge/webhook", having={**this, "action": "test"})
            assert "could not be woken" not in ann.words("/inbox?show=all")
        saw("a wake-up that answered 500 was in the Inbox, by its host, until a test got through")


async def _pair(ann: Person, one: Session, two: Session) -> None:
    """Two of a person's own assistants, paired as docs/mailbox.md says."""
    made = await one.do("request_link")
    link = (await two.do("request_link", invite_code=made["invite_code"]))["link_id"]
    ann.press("/activity?tab=mailbox", f"/bridge/{link}/approve")

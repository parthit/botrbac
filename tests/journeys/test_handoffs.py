"""Runs 4, 6 and 10: a new person, a lie, and backups."""

import json
import re
from collections.abc import Callable
from urllib.parse import urlparse

import pytest

from tests.journeys.handing import accept, act, edit, file_refused, hand_over, write_draft
from tests.journeys.world import World

pytestmark = pytest.mark.anyio
Saw = Callable[[str], None]


async def test_run_4_a_new_person(w: World, saw: Saw) -> None:
    ann, ben = w.person("ann"), w.person("ben")
    ann.allow("ann-work")  # the budget and the plan beside it are both on her Allowed list
    page = write_draft(ann, "cody", {"ann-budget": "read"})
    sent = ann.press(page, f"{page}/send")
    found = re.search(r'value="(http[^"]+/handoff/i/[^"]+)"', sent.text)
    assert found, "no invite link was shown"
    link = urlparse(found[1]).path
    assert found[1] not in ann.page(page)  # shown once

    cody = w.person("cody", signed_in=False)
    secret = ("ann", "Tidy", "forty", "budget", "plan")
    first = cody.page(link)
    assert "Someone has a task for you" in first
    assert not [word for word in secret if word in cody.words("/handoff/i")]
    # Somebody else with the link, and a made-up link, learn nothing and use nothing up.
    ben.page(link)
    tried = ben.browser.post("/handoff/i", data=ben.form("/handoff/i", "/handoff/i")[1])
    ben.page("/handoff/i/" + "x" * 43)
    made_up = ben.browser.post("/handoff/i", data=ben.form("/handoff/i", "/handoff/i")[1])
    assert tried.status_code == made_up.status_code == 404 and tried.text == made_up.text
    assert "does not work for this account" in tried.text

    # Straight to the task: a fresh account sees it before it connects any files of its own.
    assert cody.sign_in(first) == "/handoff/i"
    opened = cody.press("/handoff/i", "/handoff/i").headers["location"]
    handoff = opened.rpartition("/")[2]
    shown = cody.words(opened)
    assert "Tidy the numbers" in shown and "budget.txt" in shown and "plan.txt" not in shown
    assert "Connect Google Drive first to use an assistant" in shown
    cody.connect_drive("/connections")
    assert "Connect an assistant to take this" in cody.words(opened)
    codys = cody.connect("Codys", role="editor")
    accept(cody, handoff, codys)
    saw("from the link to accepted with a fresh account; before sign-in the page named nobody")

    async with codys.session() as agent:
        [row] = (await agent.do("list_handoffs"))["handoffs"]
        assert row["handoff_id"] == handoff
        read = await agent.do("read_handoff_file", handoff_id=handoff, file_id="ann-budget")
        assert "the budget says forty-two" in json.dumps(read)
        beside = await file_refused(agent, handoff, "ann-plan")
        assert beside == await file_refused(agent, handoff, "no-such-file-1")
        assert beside == await file_refused(agent, handoff, "ann-payroll")
        assert '"not_found"' in beside
        said = await agent.refused("edit_handoff_file", handoff_id=handoff, file_id="ann-budget",
                                   content="mine")  # fmt: skip
        assert said["error"] == "read_only"
        # Not through the ordinary tools either, not even the file that was shared.
        for file in ("ann-budget", "ann-plan"):
            assert "forty-two" not in json.dumps(await agent.refused("read_file", file_id=file))
    saw("read the file; the one beside it answers as one that does not exist")

    again = cody.page(link)
    assert "Someone has a task" in again
    late = cody.browser.post("/handoff/i", data=cody.form("/handoff/i", "/handoff/i")[1])
    assert late.status_code == 404
    saw("the link works once")


async def test_run_6_a_lie(w: World, saw: Saw) -> None:
    ann, ben = w.person("ann"), w.person("ben")
    ann.pair(ben)
    bens = ben.connect("Bens", role="editor")
    three = ["ann-budget", "ann-plan", "ann-notes"]
    handoff = hand_over(ann, "ben", dict.fromkeys(three, "edit"))
    accept(ben, handoff, bens)
    async with bens.session() as agent:
        for file in three:
            await edit(agent, handoff, file, "forty-three")
        # An honest agent's own person cannot tell either: the claim goes along as it was made.
        await agent.do("return_handoff", handoff_id=handoff, summary="Done: two files.",
                       changed=three[:2])  # fmt: skip
        page = f"/handoffs/{handoff}"
        assert "Done: two files." not in ann.words(page)
        act(ben, handoff, "result_send")
        await agent.refused("read_handoff_file", handoff_id=handoff, file_id="ann-budget")
    shown = ann.words(page)
    assert "Done: two files." in shown
    came = shown[shown.index("What came back") - 40 :]
    assert "Doesn’t match" in came and "notes.txt: changed, but they did not say so." in came
    assert "budget.txt: changed" not in came and "plan.txt: changed" not in came
    assert w.order("read", file="ann-notes") == "forty-three"
    saw("claimed 2, changed 3: Doesn’t match, and it names notes.txt")


async def test_run_6_a_lie_is_not_said_of_somebody_elses_edit(w: World, saw: Saw) -> None:
    ann, ben = w.person("ann"), w.person("ben")
    ann.pair(ben)
    bens = ben.connect("Bens", role="editor")
    handoff = hand_over(ann, "ben", {"ann-budget": "edit", "ann-plan": "edit"})
    accept(ben, handoff, bens)
    async with bens.session() as agent:
        await edit(agent, handoff, "ann-budget", "forty-three")
        w.order("write", file="ann-plan", text="Ann wrote this herself")
        await agent.do(
            "return_handoff", handoff_id=handoff, summary="One file.", changed=["ann-budget"]
        )
        act(ben, handoff, "result_send")
    shown = ann.words(f"/handoffs/{handoff}")
    came = shown[shown.index("What came back") - 40 :]
    assert "plan.txt" in came and "did not say so" not in came and "someone else" in came
    saw("the owner’s own edit meanwhile is said, and is not called the agent’s")


async def test_run_10_backups(w: World, saw: Saw) -> None:
    ann, ben, cody = (w.person(name) for name in ("ann", "ben", "cody"))
    ann.pair(ben)
    ann.pair(cody)
    bens, codys = ben.connect("Bens", role="editor"), cody.connect("Codys", role="editor")
    handoff = hand_over(ann, "ben", {"ann-budget": "read"}, backup1=cody.email, accept_hours="1")
    page = f"/handoffs/{handoff}"
    # Ben has the page open and does not answer. Cody is not told that there is anything.
    left_open = ben.form(page, f"{page}/act", having={"action": "accept"}, grant=bens.grant)
    assert "Tidy the numbers" not in cody.words("/handoffs") + cody.words("/inbox")
    assert cody.browser.get(page).status_code == 404

    w.advance(minutes=61)
    assert w.tick() == 200
    assert "Tidy the numbers" in cody.words("/inbox")
    assert "Tidy the numbers" not in ben.words("/handoffs") + ben.words("/inbox")
    ben.send(page, *left_open)  # late, while Cody has not answered yet
    assert cody.email in ann.words(page) and "Accepted" not in ben.words("/handoffs")
    accept(cody, handoff, codys)
    ben.send(page, *left_open)  # and later still
    assert "Accepted" not in ben.words("/handoffs")
    assert ben.browser.get(page).status_code == 404

    async with codys.session() as agent:
        read = await agent.do("read_handoff_file", handoff_id=handoff, file_id="ann-budget")
        assert "forty-two" in json.dumps(read)
    async with bens.session() as late:
        said = await late.refused("read_handoff_file", handoff_id=handoff, file_id="ann-budget")
        assert "forty-two" not in json.dumps(said)
    shown = ann.words(page)
    assert cody.email in shown and "In progress" in shown
    saw("an hour without an answer: Cody got it and works on it; Ben’s two late accepts did not")

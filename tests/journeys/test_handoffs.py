"""Runs 4, 6, 10 and 13: a new person, a lie, backups, and two agents that run freely."""

import json
import re
from collections.abc import Callable
from urllib.parse import urlparse

import pytest

from tests.journeys.world import Assistant, Person, Session, World, address

pytestmark = pytest.mark.anyio
Saw = Callable[[str], None]


def _write(ann: Person, to: str, files: dict[str, str], **more: str) -> str:
    """New handoff, filled in on its page; the draft's page."""
    filled = {
        "email": address(to), "title": "Tidy the numbers", "brief": "Make them say forty-three.",
        **{f"file:{one}": may for one, may in files.items()}, **more,
    }  # fmt: skip
    sent = ann.press("/handoffs/new", "/handoffs/new", **filled, action="save")
    return str(sent.headers["location"])


def _hand_over(ann: Person, to: str, files: dict[str, str], **more: str) -> str:
    """Written, read through and sent; its id."""
    page = _write(ann, to, files, **more)
    ann.press(page, f"{page}/send")
    return page.rpartition("/")[2]


def _act(who: Person, handoff: str, action: str, **filled: str) -> None:
    page = f"/handoffs/{handoff}"
    who.press(page, f"{page}/act", having={"action": action}, **filled)


def _accept(who: Person, handoff: str, with_: Assistant) -> None:
    _act(who, handoff, "accept", grant=with_.grant)


async def _edit(agent: Session, handoff: str, file: str, text: str) -> None:
    await agent.do("edit_handoff_file", handoff_id=handoff, file_id=file, content=text)


async def _file_refused(agent: Session, handoff: str, file: str) -> str:
    """What reading it says, with the id taken out."""
    said = await agent.refused("read_handoff_file", handoff_id=handoff, file_id=file)
    return json.dumps(said, sort_keys=True).replace(file, "<id>")


async def test_run_4_a_new_person(w: World, saw: Saw) -> None:
    ann, ben = w.person("ann"), w.person("ben")
    ann.allow("ann-work")  # the budget and the plan beside it are both on her Allowed list
    page = _write(ann, "cody", {"ann-budget": "read"})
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

    # A fresh account is asked to connect Google Drive first, and that leads back here.
    asked = cody.sign_in(first)
    assert asked.startswith("/connect?")
    assert cody.connect_drive(asked) == "/handoff/i"
    opened = cody.press("/handoff/i", "/handoff/i").headers["location"]
    handoff = opened.rpartition("/")[2]
    shown = cody.words(opened)
    assert "Tidy the numbers" in shown and "budget.txt" in shown and "plan.txt" not in shown
    assert "Connect an assistant to take this" in shown
    codys = cody.connect("Codys", role="editor")
    _accept(cody, handoff, codys)
    saw("from the link to accepted with a fresh account; before sign-in the page named nobody")

    async with codys.session() as agent:
        [row] = (await agent.do("list_handoffs"))["handoffs"]
        assert row["handoff_id"] == handoff
        read = await agent.do("read_handoff_file", handoff_id=handoff, file_id="ann-budget")
        assert "the budget says forty-two" in json.dumps(read)
        beside = await _file_refused(agent, handoff, "ann-plan")
        assert beside == await _file_refused(agent, handoff, "no-such-file-1")
        assert beside == await _file_refused(agent, handoff, "ann-payroll")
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
    handoff = _hand_over(ann, "ben", dict.fromkeys(three, "edit"))
    _accept(ben, handoff, bens)
    async with bens.session() as agent:
        for file in three:
            await _edit(agent, handoff, file, "forty-three")
        # An honest agent's own person cannot tell either: the claim goes along as it was made.
        await agent.do("return_handoff", handoff_id=handoff, summary="Done: two files.",
                       changed=three[:2])  # fmt: skip
        page = f"/handoffs/{handoff}"
        assert "Done: two files." not in ann.words(page)
        _act(ben, handoff, "result_send")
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
    handoff = _hand_over(ann, "ben", {"ann-budget": "edit", "ann-plan": "edit"})
    _accept(ben, handoff, bens)
    async with bens.session() as agent:
        await _edit(agent, handoff, "ann-budget", "forty-three")
        w.order("write", file="ann-plan", text="Ann wrote this herself")
        await agent.do(
            "return_handoff", handoff_id=handoff, summary="One file.", changed=["ann-budget"]
        )
        _act(ben, handoff, "result_send")
    shown = ann.words(f"/handoffs/{handoff}")
    came = shown[shown.index("What came back") - 40 :]
    assert "plan.txt" in came and "did not say so" not in came and "someone else" in came
    saw("the owner’s own edit meanwhile is said, and is not called the agent’s")


async def test_run_10_backups(w: World, saw: Saw) -> None:
    ann, ben, cody = (w.person(name) for name in ("ann", "ben", "cody"))
    ann.pair(ben)
    ann.pair(cody)
    bens, codys = ben.connect("Bens", role="editor"), cody.connect("Codys", role="editor")
    handoff = _hand_over(ann, "ben", {"ann-budget": "read"}, backup1=cody.email, accept_hours="1")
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
    _accept(cody, handoff, codys)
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


def _free(who: Person, link: str, on: bool = True, **more: str) -> None:
    """Sharing, Run freely: this person's half."""
    page = f"/handoffs/with/{link}"
    action, fields = who.form(page, page)
    fields.pop("free", None)
    who.send(page, action, {**fields, **({"free": "on"} if on else {}), **more})


async def test_run_13_run_freely(w: World, saw: Saw) -> None:
    ann, ben = w.person("ann"), w.person("ben")
    ann.allow("ann-work")
    link = ann.pair(ben)
    anns, bens = ann.connect("Anns", role="editor"), ben.connect("Bens", role="editor")
    _free(ann, link)
    _free(ben, link, accept=bens.grant)
    async with anns.session() as a, bens.session() as b:
        for agent in (a, b):
            for name in ("handoff.offered", "mail.received", "handoff.returned", "handoff.ended"):
                await agent.poll(name)
        handoff = _hand_over(ann, "ben", {"ann-budget": "edit"}, mode="free", reads="50",
                             changes="10", assistant=anns.grant)  # fmt: skip
        # From here to the result nobody taps anything.
        await b.until("handoff.offered", handoff)
        got = await b.do("get_handoff", handoff_id=handoff)
        assert "forty-three" in json.dumps(got) and got["mode"] == "free"
        for turn in range(5):
            for one, other, kind in ((b, a, "question"), (a, b, "answer")):
                text = f"{kind} number {turn} of {one.who.name}"
                await one.do("message_handoff", handoff_id=handoff, kind=kind, text=text)
                await other.until("mail.received", handoff)
                assert text in json.dumps(await other.do("get_handoff", handoff_id=handoff))
        await _edit(b, handoff, "ann-budget", "forty-four")
        await b.do("return_handoff", handoff_id=handoff, summary="First go",
                   changed=["ann-budget"])  # fmt: skip
        await a.until("handoff.returned", handoff)
        await a.do("message_handoff", handoff_id=handoff, kind="again", text="It says four")
        await b.until("mail.received", handoff)
        await _edit(b, handoff, "ann-budget", "forty-three")
        await b.do("return_handoff", handoff_id=handoff, summary="Second go",
                   changed=["ann-budget"])  # fmt: skip
        await a.until("handoff.returned", handoff)
        result = await a.do("get_handoff", handoff_id=handoff)
        assert result["proof"]["return"]["answer"] == "matches", result["proof"]
        assert w.order("read", file="ann-budget") == "forty-three"
        said = [m for m in result["messages"] if m["kind"] in ("question", "answer")]
        assert len(said) == 10
        saw("accepted by itself, 10 messages, one round of changes, result Matches, no taps")


async def test_run_13_run_freely_needs_both_sides(w: World, saw: Saw) -> None:
    ann, ben = w.person("ann"), w.person("ben")
    link = ann.pair(ben)
    anns, bens = ann.connect("Anns", role="editor"), ben.connect("Bens", role="editor")
    for both, halves in ((False, ()), (False, (ann,)), (False, (ben,)), (True, (ann, ben))):
        for who in (ann, ben):
            _free(who, link, who in halves, accept=bens.grant if who is ben else "")
        mode = "free" if ann in halves else "ask"
        handoff = _hand_over(ann, "ben", {"ann-budget": "read"}, mode=mode, reads="5",
                             assistant=anns.grant)  # fmt: skip
        async with bens.session() as b:
            if not both:
                await b.refused("get_handoff", handoff_id=handoff)  # it was not accepted by itself
                _accept(ben, handoff, bens)
                said = await b.refused("message_handoff", handoff_id=handoff, kind="message",
                                       text="Hello")  # fmt: skip
                assert said["error"] == "permission_denied"
            else:
                await b.do("message_handoff", handoff_id=handoff, kind="message", text="Hello")
        _act(ann, handoff, "stop")
    saw("with one side on, nothing is accepted or said without a person")


async def _running_free(w: World, **more: str) -> tuple[Person, Person, Assistant, Assistant, str]:
    ann, ben = w.person("ann"), w.person("ben")
    ann.allow("ann-work")
    link = ann.pair(ben)
    anns, bens = ann.connect("Anns", role="editor"), ben.connect("Bens", role="editor")
    _free(ann, link)
    _free(ben, link, accept=bens.grant)
    handoff = _hand_over(ann, "ben", {"ann-budget": "edit"}, mode="free", assistant=anns.grant,
                         **{"reads": "50", "changes": "10", **more})  # fmt: skip
    return ann, ben, anns, bens, handoff


async def test_run_13_run_freely_another_file_waits(w: World, saw: Saw) -> None:
    ann, _ben, anns, bens, handoff = await _running_free(w)
    async with anns.session() as a, bens.session() as b:
        await _file_refused(b, handoff, "ann-notes")
        await b.refused("read_file", service="shared", owner=ann.email, file_id="ann-notes")
        await b.do("message_handoff", handoff_id=handoff, kind="question",
                   text="May I have ann-notes too?")  # fmt: skip
        # Ann's assistant has the file itself, and still cannot give it.
        assert "forty-two" in (await a.do("read_file", file_id="ann-notes"))["content"]
        await _file_refused(b, handoff, "ann-notes")
        waiting = ann.words("/inbox")
        assert "notes" in waiting, waiting
        page = f"/handoffs/{handoff}/files"
        ann.press(page, page, **{"file:ann-notes": "read"}, action="add")
        read = await b.do("read_handoff_file", handoff_id=handoff, file_id="ann-notes")
        assert "forty-two" in json.dumps(read)
        await _file_refused(b, handoff, "ann-plan")
    saw("another file: refused and waiting in Ann’s Inbox, opened once she added it")


async def test_run_13_run_freely_message_limit(w: World, saw: Saw) -> None:
    ann, ben, anns, bens, handoff = await _running_free(w, messages="4")
    async with anns.session() as a, bens.session() as b:
        for n in range(4):
            await (a, b)[n % 2].do("message_handoff", handoff_id=handoff, kind="message",
                                   text=f"Message {n}")  # fmt: skip
        said = await a.refused("message_handoff", handoff_id=handoff, kind="message", text="5th")
        assert said["error"] == "limit_reached" and said["paused"] == "limit"
        for tool, more in (
            ("message_handoff", {"kind": "message", "text": "6th"}),
            ("read_handoff_file", {"file_id": "ann-budget"}),
            ("edit_handoff_file", {"file_id": "ann-budget", "content": "x"}),
            ("return_handoff", {"summary": "x", "changed": []}),
        ):
            said = await b.refused(tool, handoff_id=handoff, **more)
            assert said["error"] == "limit_reached", said
        for who in (ann, ben):
            assert "Paused" in who.words(f"/handoffs/{handoff}")
        assert "Tidy the numbers" in ann.words("/inbox")
        _act(ann, handoff, "more")
        await b.do("message_handoff", handoff_id=handoff, kind="message", text="On again")
    saw("4 messages, then paused for both until Ann let it go on")


@pytest.mark.parametrize("stopper", ["ann", "ben"])
async def test_run_13_run_freely_stop(w: World, saw: Saw, stopper: str) -> None:
    ann, ben, anns, bens, handoff = await _running_free(w)
    async with anns.session() as a, bens.session() as b:
        await b.do("read_handoff_file", handoff_id=handoff, file_id="ann-budget")
        await a.do("message_handoff", handoff_id=handoff, kind="message", text="Go on")
        _act({"ann": ann, "ben": ben}[stopper], handoff, "stop")
        for agent, tool, more in (
            (a, "message_handoff", {"kind": "message", "text": "Still there?"}),
            (b, "message_handoff", {"kind": "message", "text": "Still there?"}),
            (b, "read_handoff_file", {"file_id": "ann-budget"}),
            (b, "edit_handoff_file", {"file_id": "ann-budget", "content": "x"}),
            (b, "return_handoff", {"summary": "x", "changed": []}),
        ):
            said = await agent.refused(tool, handoff_id=handoff, **more)
            assert said["error"] == "invalid_state", said
    assert "forty-two" in w.order("read", file="ann-budget")
    saw("the next call of both was refused")

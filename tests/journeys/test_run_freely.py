"""Run 13: two people let their agents run freely, and what still stops them."""

import json
from collections.abc import Callable

import pytest

from tests.journeys.handing import accept, act, edit, file_refused, hand_over
from tests.journeys.world import Assistant, Person, World

pytestmark = pytest.mark.anyio
Saw = Callable[[str], None]


# These assistants are connected by signing in, so nobody can say that they run isolated.
ANY = {"where": "any", "warned": "on"}


def _free(who: Person, link: str, on: bool = True, place: dict[str, str] = ANY,
          **more: str) -> None:  # fmt: skip
    """Sharing, Run freely: this person's half."""
    page = f"/handoffs/with/{link}"
    action, fields = who.form(page, page)
    fields.pop("free", None)
    who.send(page, action, {**fields, **({"free": "on", **place} if on else {}), **more})


async def test_run_13_run_freely(w: World, saw: Saw) -> None:
    ann, ben = w.person("ann"), w.person("ben")
    ann.allow("ann-work")
    link = ann.pair(ben)
    anns, bens = ann.connect("Anns", role="editor"), ben.connect("Bens", role="editor")
    _free(ann, link)
    _free(ben, link, accept=bens.grant)
    async with anns.session() as a, bens.session() as b:
        assert "handoff.offered" not in await a.events()  # off until its person turns it on
    anns = ann.connect("Anns again", "handoffs", role="editor")
    async with anns.session() as a, bens.session() as b:
        for agent in (a, b):
            for name in ("handoff.offered", "handoff.message", "handoff.returned", "handoff.ended"):
                await agent.poll(name)
        handoff = hand_over(ann, "ben", {"ann-budget": "edit"}, mode="free", reads="50",
                             changes="10", assistant=anns.grant, **ANY)  # fmt: skip
        # From here to the result nobody taps anything.
        await b.until("handoff.offered", handoff)
        got = await b.do("get_handoff", handoff_id=handoff)
        assert "forty-three" in json.dumps(got) and got["mode"] == "free"
        for turn in range(5):
            for one, other, kind in ((b, a, "question"), (a, b, "answer")):
                text = f"{kind} number {turn} of {one.who.name}"
                await one.do("message_handoff", handoff_id=handoff, kind=kind, text=text)
                await other.until("handoff.message", handoff)
                assert text in json.dumps(await other.do("get_handoff", handoff_id=handoff))
        await edit(b, handoff, "ann-budget", "forty-four")
        await b.do("return_handoff", handoff_id=handoff, summary="First go",
                   changed=["ann-budget"])  # fmt: skip
        await a.until("handoff.returned", handoff)
        await a.do("message_handoff", handoff_id=handoff, kind="again", turn=1,
                   text="It says four")  # fmt: skip
        await b.until("handoff.message", handoff)
        await edit(b, handoff, "ann-budget", "forty-three")
        await b.do("return_handoff", handoff_id=handoff, summary="Second go",
                   changed=["ann-budget"])  # fmt: skip
        await a.until("handoff.returned", handoff)
        result = await a.do("get_handoff", handoff_id=handoff)
        assert result["proof"]["return"]["answer"] == "matches", result["proof"]
        assert w.order("read", file="ann-budget") == "forty-three"
        said = [m for m in result["messages"] if m["kind"] in ("question", "answer")]
        assert len(said) == 10
        saw("accepted by itself, 10 messages, one round of changes, Matches, no taps")


async def test_run_13_run_freely_needs_both_sides(w: World, saw: Saw) -> None:
    ann, ben = w.person("ann"), w.person("ben")
    link = ann.pair(ben)
    anns, bens = ann.connect("Anns", role="editor"), ben.connect("Bens", role="editor")
    for both, halves in ((False, ()), (False, (ann,)), (False, (ben,)), (True, (ann, ben))):
        for who in (ann, ben):
            _free(who, link, who in halves, accept=bens.grant if who is ben else "")
        mode = "free" if ann in halves else "ask"
        handoff = hand_over(ann, "ben", {"ann-budget": "read"}, mode=mode, reads="5",
                             assistant=anns.grant, **(ANY if mode == "free" else {}))  # fmt: skip
        async with bens.session() as b:
            if not both:
                await b.refused("get_handoff", handoff_id=handoff)  # it was not accepted by itself
                accept(ben, handoff, bens)
                said = await b.refused("message_handoff", handoff_id=handoff, kind="message",
                                       text="Hello")  # fmt: skip
                assert said["error"] == "permission_denied"
            else:
                await b.do("message_handoff", handoff_id=handoff, kind="message", text="Hello")
        act(ann, handoff, "stop")
    saw("with one side on, nothing is accepted or said without a person")


async def test_run_13_run_freely_isolated_is_the_default(w: World, saw: Saw) -> None:
    """As the forms stand, only an agent in the sandbox runs freely. These two do not."""
    ann, ben = w.person("ann"), w.person("ben")
    link = ann.pair(ben)
    anns, bens = ann.connect("Anns", role="editor"), ben.connect("Bens", role="editor")
    _free(ann, link)
    _free(ben, link, place={}, accept=bens.grant)
    handoff = hand_over(ann, "ben", {"ann-budget": "edit"}, mode="free", reads="50",
                         assistant=anns.grant, **ANY)  # fmt: skip
    page = f"/handoffs/{handoff}"
    async with anns.session() as a, bens.session() as b:
        await b.refused("get_handoff", handoff_id=handoff)  # not accepted by itself
        accept(ben, handoff, bens)
        await b.do("read_handoff_file", handoff_id=handoff, file_id="ann-budget")
        ben.press(page, f"{page}/act", having={"action": "free"})  # with isolated, as it stands
        assert "Waits for you: it does not run isolated" in ben.words(page)
        said = await b.refused("message_handoff", handoff_id=handoff, kind="message", text="Hi")
        assert said["error"] == "permission_denied", said
        await b.do("return_handoff", handoff_id=handoff, summary="Quietly back", changed=[])
        waits = await a.do("get_handoff", handoff_id=handoff)
        assert "Quietly back" not in json.dumps(waits) and waits["state"] != "returned"
        assert "Quietly back" not in ann.words(page)
        # Any assistant is a choice of its own, and it takes the tick beside it.
        ben.press(page, f"{page}/act", having={"action": "free"}, where="any")
        assert "You allowed: isolated only" in ben.words(page)
        assert "Quietly back" not in ann.words(page)
        act(ben, handoff, "result_send")
        assert "Quietly back" in ann.words(page)
    saw("isolated as it stands: not accepted by itself, no message, the result waited for Ben")


async def _running_free(w: World, **more: str) -> tuple[Person, Person, Assistant, Assistant, str]:
    ann, ben = w.person("ann"), w.person("ben")
    ann.allow("ann-work")
    link = ann.pair(ben)
    anns, bens = ann.connect("Anns", role="editor"), ben.connect("Bens", role="editor")
    _free(ann, link)
    _free(ben, link, accept=bens.grant)
    handoff = hand_over(ann, "ben", {"ann-budget": "edit"}, mode="free", assistant=anns.grant,
                         **{"reads": "50", "changes": "10", **ANY, **more})  # fmt: skip
    return ann, ben, anns, bens, handoff


def _decide(who: Person, page: str, action: str, file: str) -> None:
    """There is one such button for each file that was asked for."""
    who.press(page, f"{page}/act", having={"action": action, "id": file})


async def test_run_13_run_freely_another_file_waits(w: World, saw: Saw) -> None:
    ann, ben, anns, bens, handoff = await _running_free(w)
    page = f"/handoffs/{handoff}"
    async with anns.session() as a, bens.session() as b:
        assert "Tidy the numbers" not in ann.words("/inbox")
        for file in ("ann-notes", "ann-plan"):
            await file_refused(b, handoff, file)
        # Ann's assistant can open the file itself, and still cannot give it.
        assert "forty-two" in (await a.do("read_file", file_id="ann-notes"))["content"]
        await b.do("message_handoff", handoff_id=handoff, kind="question", text="May I have it?")
        await a.do("message_handoff", handoff_id=handoff, kind="answer", text="Yes, take it")
        await file_refused(b, handoff, "ann-notes")
        assert "Tidy the numbers" in ann.words("/inbox")
        shown = ann.words(page)
        assert "They ask for a file notes.txt Read" in shown and "plan.txt" in shown
        assert "ask for a file" not in ben.words(page)

        _decide(ann, page, "file_add", "ann-notes")
        _decide(ann, page, "file_deny", "ann-plan")
        read = await b.do("read_handoff_file", handoff_id=handoff, file_id="ann-notes")
        assert "forty-two" in json.dumps(read)
        await file_refused(b, handoff, "ann-plan")
        assert "ask for a file" not in ann.words(page)
    saw("two other files waited in Ann’s Inbox: the one she added opened, the one she denied not")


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
        act(ann, handoff, "more")
        await b.do("message_handoff", handoff_id=handoff, kind="message", text="On again")
    saw("4 messages, then paused for both until Ann let it go on")


@pytest.mark.parametrize("stopper", ["ann", "ben"])
async def test_run_13_run_freely_stop(w: World, saw: Saw, stopper: str) -> None:
    ann, ben, anns, bens, handoff = await _running_free(w)
    async with anns.session() as a, bens.session() as b:
        await b.do("read_handoff_file", handoff_id=handoff, file_id="ann-budget")
        await a.do("message_handoff", handoff_id=handoff, kind="message", text="Go on")
        act({"ann": ann, "ben": ben}[stopper], handoff, "stop")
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

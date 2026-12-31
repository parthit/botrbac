"""Run 14: a task list two people share, and the files its tasks open."""

import json
from collections.abc import Callable

import pytest

from tests.journeys.handing import edit, file_refused
from tests.journeys.world import Assistant, Person, Session, World

pytestmark = pytest.mark.anyio
Saw = Callable[[str], None]
PARTS = ("tasks", "tasks_create", "tasks_claim")


def _side(who: Person, link: str, agent: Assistant, **more: str) -> None:
    """The person's half: their folder, which assistant, the note ticked."""
    page = f"/handoffs/list/{link}"
    who.press(page, page, folder=f"{who.name}-work", warned="on",
              **{f"with:{agent.grant}": "on", **more})  # fmt: skip


def _act(who: Person, link: str, action: str, **having: str) -> None:
    page = f"/handoffs/list/{link}"
    who.press(page, f"{page}/act", having={"action": action, **having})


async def _both(w: World, **more: str) -> tuple[Person, Person, Assistant, Assistant, str]:
    ann, ben = w.person("ann"), w.person("ben")
    link = ann.pair(ben)
    anns = ann.connect("Anns", *PARTS, role="editor")
    bens = ben.connect("Bens", *PARTS, role="editor")
    _side(ann, link, anns, **{"may": "edit", "reads": "50", "changes": "10", **more})
    _side(ben, link, bens, may="read")
    return ann, ben, anns, bens, link


async def _add(agent: Session, other: Person, title: str, *files: str) -> str:
    made = await agent.do("add_task", title=title, files=list(files), with_person=other.email)
    return str(made["task_id"])


async def _opens(agent: Session, task: str, file: str) -> str:
    return json.dumps(await agent.do("read_handoff_file", handoff_id=task, file_id=file))


async def test_run_14_shared_list(w: World, saw: Saw) -> None:
    ann, ben, anns, bens, link = await _both(w)
    async with anns.session() as a, bens.session() as b:
        await b.poll("task.available")
        await a.poll("task.finished")
        # From here nobody taps anything.
        tasks = {}
        for file in ("ann-budget", "ann-plan", "ann-notes"):
            tasks[file] = await _add(a, ben, f"Correct {file}", file)
        heard: set[str] = set()
        while heard != set(tasks.values()):  # one poll may bring more than one
            heard |= {event["data"]["id"] for event in await b.poll("task.available")}
        for file, task in tasks.items():
            shown = await b.do("find_tasks", with_person=ann.email)
            assert task in json.dumps(shown)
            claim = (await b.do("claim_task", task_id=task))["claim"]
            assert "forty-two" in await _opens(b, task, file)
            await edit(b, task, file, "forty-three")
            await b.do("finish_task", task_id=task, claim=claim, result=f"{file} is right now",
                       changed=[file])  # fmt: skip
            await a.until("task.finished", task)
            found = json.dumps(await a.do("find_tasks", task_id=task, with_person=ben.email))
            assert f"{file} is right now" in found
            assert w.order("read", file=file) == "forty-three"
            await file_refused(b, task, file)  # finished, so it is closed again
        for who in (ann, ben):
            assert who.words(f"/handoffs/list/{link}").count("Matches") == 3
    saw("three tasks added, claimed, done, Matches, closed again, no taps")


async def test_run_14_shared_list_one_side_is_not_enough(w: World, saw: Saw) -> None:
    ann, ben = w.person("ann"), w.person("ben")
    link = ann.pair(ben)
    anns = ann.connect("Anns", *PARTS, role="editor")
    _side(ann, link, anns, may="edit")
    async with anns.session() as a:
        await a.refused("add_task", title="Too early", with_person=ben.email)
    saw("with one side on, no task can be added")


async def test_run_14_shared_list_only_the_folder(w: World, saw: Saw) -> None:
    ann, ben, anns, bens, link = await _both(w)
    async with anns.session() as a, bens.session() as b:
        # A file from outside waits for the person whose it is.
        outside = await _add(a, ben, "Look at the payroll", "ann-payroll")
        await b.refused("claim_task", task_id=outside)
        await file_refused(b, outside, "ann-payroll")
        assert f"Shared task list with {ben.email}" in ann.words("/inbox")
        page = f"/handoffs/list/{link}"
        assert "Look at the payroll" in ann.words(page)
        assert "payroll.txt" in ann.words(page) and "payroll.txt" not in ben.words(page)
        assert "file_yes" not in ben.page(page)  # it is hers to give, not his
        assert f"Shared task list with {ann.email}" not in ben.words("/inbox")

        task = await _add(a, ben, "Look at the budget", "ann-budget")
        await file_refused(b, task, "ann-budget")  # not claimed yet
        await b.do("claim_task", task_id=task)
        assert "forty-two" in await _opens(b, task, "ann-budget")
        closed = {f: await file_refused(b, task, f) for f in ("ann-plan", "ann-payroll", "nothing")}
        assert len(set(closed.values())) == 1, closed  # none of them says whether it exists
        await b.refused("read_file", file_id="ann-budget")  # only as the task's file

        w.order("move", file="ann-budget", to="ann-private")
        await file_refused(b, task, "ann-budget")
        said = await b.refused("edit_handoff_file", handoff_id=task, file_id="ann-budget",
                               content="x")  # fmt: skip
        assert said["error"] != "limit_reached"
        assert "forty-two" in w.order("read", file="ann-budget")
        w.order("move", file="ann-budget", to="ann-work")
        assert "forty-two" in await _opens(b, task, "ann-budget")

        # Ann says yes to that one, for reading, and no to another.
        _act(ann, link, "file_yes", task=outside)
        await b.do("claim_task", task_id=outside)
        assert "forty-two" in await _opens(b, outside, "ann-payroll")
        said = await b.refused("edit_handoff_file", handoff_id=outside, file_id="ann-payroll",
                               content="x")  # fmt: skip
        assert said["error"] == "read_only", said
        again = await _add(a, ben, "The payroll once more", "ann-payroll")
        _act(ann, link, "file_no", task=again)
        await b.refused("claim_task", task_id=again)
        await file_refused(b, again, "ann-payroll")
        assert f"Shared task list with {ben.email}" not in ann.words("/inbox")
    saw("outside: waited for Ann, opened on her yes, not on her no. Moved out or not named: closed")


async def test_run_14_shared_list_named_first_by_the_other_side(w: World, saw: Saw) -> None:
    """Being in the folder is not enough: her side hands a file over, his can only ask."""
    ann, ben, anns, bens, link = await _both(w)
    async with anns.session() as a, bens.session() as b:
        said = {}
        wants = {"ann-notes": "Read notes", "ann-payroll": "Add salaries", "no-such-1": "Guess"}
        for file, title in wants.items():
            made = await b.do("add_task", title=title, files=[file], with_person=ann.email)
            task = str(made["task_id"])
            await b.refused("claim_task", task_id=task)
            await file_refused(b, task, file)
            words = json.dumps({k: v for k, v in made.items() if not k.endswith("_at")})
            for own in (task, title, file):  # what he wrote himself
                words = words.replace(own, "<his>")
            said[file] = words
        assert len(set(said.values())) == 1, said  # he cannot tell which of them exists
        assert f"Shared task list with {ben.email}" in ann.words("/inbox")
        assert "notes.txt" not in ben.words(f"/handoffs/list/{link}")

        # Once her side named it, his may name it too, and nobody is asked.
        await _add(a, ben, "Look at the plan", "ann-plan")
        made = await b.do("add_task", title="The plan again", files=["ann-plan"],
                          with_person=ann.email)  # fmt: skip
        await b.do("claim_task", task_id=made["task_id"])
        assert "forty-two" in await _opens(b, made["task_id"], "ann-plan")
    saw("his task naming her file waited for her, and he could not tell if there is such a file")


async def test_run_14_shared_list_total_limit(w: World, saw: Saw) -> None:
    ann, ben, anns, bens, link = await _both(w, reads="3")
    async with anns.session() as a, bens.session() as b:
        tasks = []
        for file in ("ann-budget", "ann-plan", "ann-notes"):
            tasks.append((await _add(a, ben, f"Read {file}", file), file))
        for task, _file in tasks:
            await b.do("claim_task", task_id=task)
        for task, file in tasks:  # one from each: no task is over anything by itself
            await _opens(b, task, file)
        said = await b.refused("read_handoff_file", handoff_id=tasks[0][0], file_id=tasks[0][1])
        assert said["error"] == "limit_reached", said
        await a.refused("add_task", title="One more", with_person=ben.email)
        for who in (ann, ben):
            assert "Paused" in who.words(f"/handoffs/list/{link}")
        for task, file in tasks:
            await b.refused("read_handoff_file", handoff_id=task, file_id=file)
        _act(ann, link, "more")
        await _opens(b, *tasks[0])
    saw("three reads over three tasks; the fourth paused it for both until Ann let it go on")


@pytest.mark.parametrize("stopper", ["ann", "ben"])
async def test_run_14_shared_list_stop(w: World, saw: Saw, stopper: str) -> None:
    ann, ben, anns, bens, link = await _both(w)
    async with anns.session() as a, bens.session() as b:
        held = []
        for file in ("ann-budget", "ann-plan"):
            task = await _add(a, ben, f"Correct {file}", file)
            claim = (await b.do("claim_task", task_id=task))["claim"]
            await _opens(b, task, file)
            held.append((task, claim, file))
        _act({"ann": ann, "ben": ben}[stopper], link, "stop")

        async def all_closed() -> None:
            for task, claim, file in held:
                await file_refused(b, task, file)
                await b.refused("edit_handoff_file", handoff_id=task, file_id=file, content="x")
                await b.refused("update_task", task_id=task, claim=claim, renew=True)
                await b.refused("finish_task", task_id=task, claim=claim, result="x", changed=[])
                await b.refused("claim_task", task_id=task)
                assert "forty-two" in w.order("read", file=file)

        await all_closed()
        await a.refused("add_task", title="One more", with_person=ben.email)
        # A list started afterwards is another one: nothing of the old one comes back.
        _side(ann, link, anns, may="edit")
        _side(ben, link, bens, may="read")
        await all_closed()
        task = await _add(a, ben, "A new one", "ann-budget")
        await b.do("claim_task", task_id=task)
        assert "forty-two" in await _opens(b, task, "ann-budget")
    saw("both open files closed at once, and stayed closed after a new start")

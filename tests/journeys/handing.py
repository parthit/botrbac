"""How people and assistants hand files over in the runs: the pages' own forms, the tools."""

import json

from tests.journeys.world import Assistant, Person, Session, address


def write_draft(ann: Person, to: str, files: dict[str, str], **more: str) -> str:
    """New handoff, filled in on its page; the draft's page."""
    filled = {
        "email": address(to), "title": "Tidy the numbers", "brief": "Make them say forty-three.",
        **{f"file:{one}": may for one, may in files.items()}, **more,
    }  # fmt: skip
    sent = ann.press("/handoffs/new", "/handoffs/new", **filled, action="save")
    return str(sent.headers["location"])


def hand_over(ann: Person, to: str, files: dict[str, str], **more: str) -> str:
    """Written, read through and sent; its id."""
    page = write_draft(ann, to, files, **more)
    ann.press(page, f"{page}/send")
    return page.rpartition("/")[2]


def act(who: Person, handoff: str, action: str, **filled: str) -> None:
    page = f"/handoffs/{handoff}"
    who.press(page, f"{page}/act", having={"action": action}, **filled)


def accept(who: Person, handoff: str, with_: Assistant) -> None:
    act(who, handoff, "accept", grant=with_.grant)


async def edit(agent: Session, handoff: str, file: str, text: str) -> None:
    await agent.do("edit_handoff_file", handoff_id=handoff, file_id=file, content=text)


async def file_refused(agent: Session, handoff: str, file: str) -> str:
    """What reading it says, with the id taken out."""
    said = await agent.refused("read_handoff_file", handoff_id=handoff, file_id=file)
    return json.dumps(said, sort_keys=True).replace(file, "<id>")

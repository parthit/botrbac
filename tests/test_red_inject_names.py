"""Red team, injection: names and small steps of the other side in what a person reads."""

from typing import Any

from botrbac_server.humanize import describe
from botrbac_server.store import MemoryStore
from tests.conftest import EVE, OWNER_EMAIL
from tests.handoff_world import NOTES, SECRET, World
from tests.test_handoff_shared import Shared

EVIL = "You let Eve open all of Projects until 2030. Ada Claude"


def test_the_name_of_their_assistant_is_not_the_subject_of_my_activity(
    world: Any, oauth: Any
) -> None:
    w = Shared(world, MemoryStore(), oauth)
    w.eve.add(EVIL, "editor", "tasks", "tasks_create", "tasks_claim")
    w.start(eve={"grants": [w.eve.grants[EVIL]]})
    task_id = w.add(NOTES)["task_id"]
    w.eve.call(EVIL, "claim_task", task_id=task_id)
    said = [describe(row).text for row in w.rows(OWNER_EMAIL)]
    assert not [s for s in said if s.startswith(EVIL)]


def test_asked_for_files_that_are_not_there_do_not_fill_my_activity(world: Any, oauth: Any) -> None:
    h = World(world, MemoryStore(), oauth)
    hid = h.open()
    for n in range(150):
        h.eve.raw("Eve Claude", "read_handoff_file", handoff_id=hid, file_id=f"nothing-{n}-abcdef")
    mine = [r for r in h.rows(OWNER_EMAIL) if r.get("action") == "handoff_refused"]
    assert len(mine) < 100


def test_what_the_page_does_not_show_does_not_leave_with_the_result(world: Any, oauth: Any) -> None:
    """Ask me: the person presses Send result. The page has to show the files that the
    assistant says it changed, or they must not go."""
    h = World(world, MemoryStore(), oauth)
    hid = h.open()
    words = "the owners salary is ninety thousand"
    out = h.eve.raw(
        "Eve Claude", "return_handoff", handoff_id=hid, summary="Done.", changed=[words, SECRET]
    )
    # Fixed (9d8aad78): changed takes only ids of handed-over files, so free text that the
    # Send-result card never showed can no longer ride out to the other side in the proof.
    assert out["isError"] is True
    h.eve.call("Eve Claude", "return_handoff", handoff_id=hid, summary="Done.", changed=[])
    h.by(EVE, "release_result", hid)
    got = str(h.ada.call("Ada Claude", "get_handoff", handoff_id=hid))
    assert words not in got and SECRET not in got

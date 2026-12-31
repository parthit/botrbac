"""Attacks on the task list two people share: a file opens only through a task held now, named
by its own side and in that side's folder now, or with its person's yes for that task."""

import json

import pytest

from botrbac_server.auth import current_actor
from botrbac_server.drive_client import FOLDER_MIME, SHORTCUT_MIME
from tests.conftest import EVE, OWNER_EMAIL
from tests.dash import post
from tests.handoff_world import BESIDE, CAROL, NOTES, store  # noqa: F401
from tests.test_events import ask
from tests.test_external_sharing import _pair
from tests.test_handoff_shared import (
    ADA,
    FOR_ADA,
    GROK,
    HERS,
    HERS2,
    NOWHERE,
    ON,
    PAYROLL,
    PLAN,
    Shared,
)  # fmt: skip
from tests.test_store_backends import pg_store  # noqa: F401 (fixture)


@pytest.fixture
def w(store, world, oauth) -> Shared:  # noqa: F811
    return Shared(world, store, oauth)


def _events(w: Shared, who, name: str, event: str, cursor: str | None = None) -> dict:
    more = {"cursor": cursor} if cursor else {}
    said = ask(who.page, "events/poll", who.tokens[name], name=event, **more)
    return said.get("result") or said


def test_one_with_handoffs_off_hears_of_no_shared_task(w: Shared) -> None:
    w.start()
    start = _events(w, w.eve, HERS, "task.available")["cursor"]
    w.eve.switch(HERS, **ON, handoffs=False)
    assert "shared_with" not in w.eve.call(HERS, "find_tasks")
    w.add(NOTES)
    assert _events(w, w.eve, HERS, "task.available", start)["events"] == []


def test_a_held_task_closes_when_claiming_is_switched_off(w: Shared) -> None:
    w.start()
    task_id, _ = w.working()
    w.read(task_id)
    w.eve.switch(HERS, tasks=True, tasks_create=True, tasks_claim=False, handoffs=True)
    assert w.eve.raw(HERS, "claim_task", task_id=w.add(BESIDE)["task_id"])["isError"]
    args = {"handoff_id": task_id, "file_id": NOTES}
    assert w.eve.raw(HERS, "read_handoff_file", **args)["isError"]


def test_without_a_switch_nothing_is_added_or_claimed(w: Shared) -> None:
    w.start()
    task_id = w.add(NOTES)["task_id"]
    off = {"tasks_create": False, "tasks_claim": False}
    w.eve.switch(HERS, tasks=True, handoffs=True, **off)
    assert w.eve.raw(HERS, "claim_task", task_id=task_id)["isError"]
    assert w.eve.raw(HERS, "add_task", title="t", with_person=OWNER_EMAIL)["isError"]
    w.eve.switch(HERS, handoffs=True, tasks=False, **off)
    assert w.eve.raw(HERS, "find_tasks", task_id=task_id)["isError"]
    assert w.eve.raw(HERS, "read_handoff_file", handoff_id=task_id, file_id=NOTES)["isError"]


@pytest.mark.parametrize(
    "how", ["shortcut", "folder", "folder binned", "folder moved out", "elsewhere", "no drive"]
)
def test_what_a_file_or_its_folder_became_counts_now(w: Shared, how: str) -> None:
    w.drive.add("in", "in", FOLDER_MIME, ["proj"], owner=OWNER_EMAIL)
    w.drive.add("deep", "deep.txt", "text/plain", ["in"], b"deep words", owner=OWNER_EMAIL)
    w.start()
    task_id, _ = w.working("deep")
    assert "deep words" in w.read(task_id, "deep")["content"]
    files = w.drive.files
    if how == "shortcut":
        files["deep"].mime_type, files["deep"].shortcut_target = SHORTCUT_MIME, PAYROLL
    elif how == "folder":
        files["deep"].mime_type = FOLDER_MIME
    elif how == "folder binned":
        files["in"].trashed = True
    elif how == "folder moved out":
        files["in"].parents = ["root"]
    elif how == "elsewhere":
        files["deep"].parents = []
    else:
        post(w.ada.page, "/disconnect/google_drive")
        if w.book.has_drive(OWNER_EMAIL):
            w.book.has_drive = lambda email: email != OWNER_EMAIL
    assert w.no_read(task_id, "deep")["error"] == "not_found"
    args = {"handoff_id": task_id, "file_id": "deep", "content": "x"}
    assert w.eve.raw(HERS, "edit_handoff_file", **args)["isError"]


def test_a_shortcut_in_the_folder_leads_nowhere(w: Shared) -> None:
    w.drive.add("way", "way", SHORTCUT_MIME, ["proj"], owner=OWNER_EMAIL)
    w.drive.files["way"].shortcut_target = PAYROLL
    w.start()
    out = w.add("way")
    assert out["state"] == "held"
    assert w.eve.raw(HERS, "claim_task", task_id=out["task_id"])["isError"]
    for one in ("way", PAYROLL):
        assert w.no_read(out["task_id"], one)["error"] in ("lease_lost", "not_found")


def test_only_the_holder_reads_and_only_what_its_task_names(w: Shared) -> None:
    both = [w.eve.grants[HERS], w.eve.grants[HERS2]]
    w.start(eve={"grants": both})
    task_id, claim = w.working()
    other = w.add(BESIDE)["task_id"]
    for name in (HERS, HERS2):
        args = {"handoff_id": other, "file_id": BESIDE}
        assert w.eve.refused(name, "read_handoff_file", **args)["error"] == "lease_lost"
    args = {"handoff_id": task_id, "file_id": NOTES}
    assert w.eve.refused(HERS2, "read_handoff_file", **args)["error"] == "lease_lost"
    for who, name in ((w.ada, ADA), (w.ada, GROK)):
        assert who.raw(name, "read_handoff_file", **args)["isError"], name
    for one in (BESIDE, "proj", PLAN, PAYROLL, NOWHERE):
        assert w.no_read(task_id, one)["error"] == "not_found"
    seen = json.dumps(w.eve.call(HERS2, "find_tasks", task_id=task_id, with_person=OWNER_EMAIL))
    assert claim not in seen
    for tool, more in (
        ("read_file", {"file_id": NOTES}),
        ("read_shared_file", {"owner": OWNER_EMAIL, "file_id": NOTES}),
        ("list_folder", {"folder_id": "proj"}),
        ("get_handoff", {"handoff_id": task_id}),
        ("return_handoff", {"handoff_id": task_id, "summary": "s", "changed": []}),
        ("watch_item", {"service": "drive", "item": NOTES}),
    ):
        assert w.eve.raw(HERS, tool, **more)["isError"], tool


def test_two_lists_of_one_person_do_not_mix(w: Shared) -> None:
    """Eve shares a list with Ada and one with Carol. Neither learns of the other's."""
    w.start()
    carol = w.third()
    carol.add("Carol Claude", "editor", *ON)
    w.drive.add("carol-dir", "Carol's", FOLDER_MIME, ["carol-root"], owner=CAROL)
    w.drive.add("carol-doc", "c.txt", "text/plain", ["carol-dir"], b"carols", owner=CAROL)
    first, second = w.link, _pair(w.app, EVE, CAROL)
    w.link = second
    side = {"may": "edit", "warned": True}
    grants = [carol.grants["Carol Claude"]]
    w.by_list(CAROL, "save_side", folder="carol-dir", grants=grants, **side)
    half = w.by_list(EVE, "save_side", folder=FOR_ADA, grants=[w.eve.grants[HERS]], **side)
    assert half["state"] == "on"
    mine = w.add(NOTES)["task_id"]
    fake = mine[:-4] + "zzzz"
    for tool, more in (
        ("claim_task", {}),
        ("find_tasks", {}),
        ("find_tasks", {"with_person": EVE}),
        ("update_task", {"claim": "x", "note": "n"}),
        ("finish_task", {"claim": "x", "result": "n"}),
        ("cancel_task", {}),
    ):
        there = carol.refused("Carol Claude", tool, task_id=mine, **more)
        assert there == carol.refused("Carol Claude", tool, task_id=fake, **more), tool
    args = {"file_id": NOTES}
    there = carol.refused("Carol Claude", "read_handoff_file", handoff_id=mine, **args)
    assert there == carol.refused("Carol Claude", "read_handoff_file", handoff_id=fake, **args)
    no_one = carol.refused("Carol Claude", "find_tasks", with_person=OWNER_EMAIL)
    assert no_one == carol.refused("Carol Claude", "find_tasks", with_person="x@example.com")
    # A task of one list is no need of the other, and says no more than one that is not there.
    more = {"title": "t", "with_person": CAROL}
    crossed = w.eve.refused(HERS, "add_task", needs=[mine], **more)
    more["title"] = "Another one"
    absent = w.eve.refused(HERS, "add_task", needs=[fake], **more)
    assert crossed["error"] == absent["error"]
    # Named on Ada's list, it is not named on Carol's: nobody there is even asked in Ada's name.
    more["title"] = "Something else for Carol"
    out = w.eve.call(HERS, "add_task", files=[NOTES], **more)
    assert out["state"] == "held"
    asked = w.by_list(CAROL, "overview")["tasks"][0]
    assert asked["asked_files"] == [{"id": NOTES, "name": ""}]
    # Nor may a person of one list touch the other by its id.
    w.link = first
    for name, args in (
        ("overview", ()), ("setup", ()), ("stop", ()), ("allow_more", ()),
        ("cancel_task", (mine,)), ("settle", (mine, True)), ("send_held", ("held_x",)),
    ):  # fmt: skip
        with pytest.raises(Exception, match="not here any more"):
            w.by_list(CAROL, name, *args)
    w.link = second
    for name, args in (("cancel_task", (mine,)), ("settle", (mine, True))):
        with pytest.raises(Exception) as refused:
            w.by_list(CAROL, name, *args)
        assert getattr(refused.value, "code", "") == "not_found", name


def test_a_yes_goes_no_further_than_its_task_and_its_side(w: Shared) -> None:
    w.start()
    first, second = (w.add(PAYROLL)["task_id"] for _ in range(2))
    # The other person cannot say yes for a file that is not theirs.
    with pytest.raises(Exception) as refused:
        w.by_list(EVE, "settle", first, True)
    assert getattr(refused.value, "code", "") == "not_found"
    w.by_list(OWNER_EMAIL, "settle", first, True)
    w.take(first)
    w.read(first, PAYROLL)
    args = {"handoff_id": first, "file_id": PAYROLL, "content": "x"}
    assert w.eve.refused(HERS, "edit_handoff_file", **args)["error"] == "read_only"
    assert w.eve.raw(HERS, "claim_task", task_id=second)["isError"]
    assert w.no_read(second, PAYROLL)["error"] == "lease_lost"
    again = w.eve.call(
        HERS, "add_task", title="again", files=[PAYROLL], needs=[first], with_person=OWNER_EMAIL
    )
    assert again["state"] == "held"
    # Another folder is another set-up: the yes was for the one before.
    w.half(OWNER_EMAIL, folder="proj", may="read")
    w.drive.files[PAYROLL].trashed = True
    assert w.no_read(first, PAYROLL)["error"] == "not_found"


def test_a_new_pairing_of_the_same_two_brings_nothing_back(w: Shared) -> None:
    w.start()
    task_id, claim = w.working()
    old = w.link
    w.app.state.mailbox.revoke(OWNER_EMAIL, old)
    assert w.lists.get(old) is None
    w.link = _pair(w.app, OWNER_EMAIL, EVE)
    assert w.by_list(EVE, "setup")["state"] == "off"
    w.start()
    assert w.no_read(task_id)["error"] == "not_found"
    late = {"task_id": task_id, "claim": claim, "result": "r"}
    assert w.eve.refused(HERS, "finish_task", **late)["error"] == "not_found"
    out = w.eve.call(HERS, "add_task", title="t", files=[NOTES], with_person=OWNER_EMAIL)
    assert out["state"] == "held"  # named before, on a list that is gone


def test_a_side_whose_person_said_nothing_new_is_not_started_again(w: Shared) -> None:
    """Ada's end came. She sets another; Eve's half was for the list that ended."""
    w.start(ada={"hours": 1})
    w.working()
    w.later(3601)
    said = w.half(OWNER_EMAIL, hours=5)
    assert said["state"] == "waiting", said


def test_a_stop_while_the_file_is_on_its_way(w: Shared) -> None:
    w.start()
    task_id, _ = w.working()
    real = w.book.files.edit

    def meanwhile(opened, file_id, content):
        w.by_list(OWNER_EMAIL, "stop")
        return real(opened, file_id, content)

    w.book.files.edit = meanwhile
    before = w.drive.files[NOTES].content
    args = {"handoff_id": task_id, "file_id": NOTES, "content": "late"}
    assert w.eve.raw(HERS, "edit_handoff_file", **args)["isError"]
    assert w.drive.files[NOTES].content == before


@pytest.mark.parametrize("how", ["read only", "moved", "off list"])
def test_what_changed_while_an_edit_is_on_its_way(w: Shared, how: str) -> None:
    w.start()
    task_id, _ = w.working()
    real = w.lists._change_work
    done = []

    def meanwhile(record, one, edit):
        if not done:
            done.append(1)
            if how == "read only":
                w.half(OWNER_EMAIL, may="read")
            elif how == "moved":
                w.half(OWNER_EMAIL, folder="proj", grants=[w.ada.grants[GROK]], may="read")
            else:
                w.half(EVE, grants=[w.eve.grants[HERS2]])
        return real(record, one, edit)

    w.lists._change_work = meanwhile
    args = {"handoff_id": task_id, "file_id": NOTES, "content": "late"}
    assert w.eve.raw(HERS, "edit_handoff_file", **args)["isError"]
    assert w.drive.files[NOTES].content != b"late"


def test_the_limit_form_lifts_nothing_of_a_list(w: Shared) -> None:
    w.start(ada={"limits": {"reads": 1}})
    task_id, _ = w.working()
    w.read(task_id)
    name = "list:" + w.lists.get(w.link)["id"]
    for page in (w.ada.page, w.eve.page):
        post(page, "/limits/clear", subject=name)
        post(page, "/limits/set", subject=name, reads="500", then="ask")
    assert w.eve.raw(HERS, "read_handoff_file", handoff_id=task_id, file_id=NOTES)["isError"]


# ---- the fixes of earlier findings ---------------------------------------------------------


def _rule(w: Shared, email: str, **more) -> None:
    token = current_actor.set(email)
    try:
        w.book.free.set_pairing(email, w.link, True, where="any", warned=True, **more)
    finally:
        current_actor.reset(token)


def test_an_event_from_before_the_switch_is_not_delivered_after_it(w: Shared) -> None:
    w.start()
    start = _events(w, w.eve, HERS, "task.available")["cursor"]
    w.add(NOTES)
    w.eve.switch(HERS, **ON, handoffs=False)
    assert _events(w, w.eve, HERS, "task.available", start)["events"] == []
    w.eve.switch(HERS, **ON, handoffs=True)
    assert len(_events(w, w.eve, HERS, "task.available", start)["events"]) == 1


def test_a_task_goes_back_when_its_holder_may_not_work_any_more(w: Shared) -> None:
    w.start()
    task_id, _ = w.working()
    w.eve.switch(HERS, tasks=True, tasks_create=True, tasks_claim=False, handoffs=True)
    args = {"handoff_id": task_id, "file_id": NOTES}
    for tool, more in (("edit_handoff_file", {"content": "x"}), ("read_handoff_file", {})):
        assert w.eve.refused(HERS, tool, **args, **more)["error"] == "lease_lost"
    assert w.on(EVE)["tasks"][0]["state"] == "open"


@pytest.mark.parametrize("way", ["files", "more", "extend", "small steps"])
def test_nothing_goes_beyond_the_numbers_of_accept_by_itself(w: Shared, way: str) -> None:
    _rule(w, OWNER_EMAIL)
    numbers = {"reads": 5, "changes": 1, "hours": 2, "open": 1}
    _rule(w, EVE, accept_with=w.eve.grants[HERS], limits=numbers)
    one = w.draft("read", limits={"reads": 5, "changes": 1}, hours=1)
    w.send(one)
    assert w.state(one) == "accepted"
    args = {"handoff_id": one, "file_id": NOTES}
    if way in ("extend", "small steps"):
        for hours in (3, 700) if way == "extend" else (1, 2, 2, 2):
            w.by(OWNER_EMAIL, "extend", one, hours)
        record = w.book.book.get(one)
        assert record["ends_at"] - record["accepted_at"] <= 2 * 3600
        return
    if way == "files":
        w.by(OWNER_EMAIL, "add_items", one, [{"id": BESIDE, "may": "edit"}])
    for _ in range(5):
        w.eve.call(HERS, "read_handoff_file", **args)
    assert w.eve.raw(HERS, "read_handoff_file", **args)["isError"]
    w.by(OWNER_EMAIL, "allow_more", one)
    assert w.eve.raw(HERS, "read_handoff_file", **args)["isError"]


def test_a_choice_for_an_assistant_switches_on_only_ones_own(w: Shared) -> None:
    w.eve.switch(HERS, **ON, handoffs=False)
    one = w.draft("read")
    w.send(one)
    stranger = {"action": "accept", "turn": "1", "grant": w.eve.grants[HERS]}
    post(w.ada.page, f"/handoffs/{one}/act", **stranger)
    post(w.ada.page, "/handoffs/new", action="save", title="t", email=EVE, grant=w.eve.grants[HERS])
    assert not w.book.is_on(w.eve.grants[HERS]) and w.state(one) == "offered"
    post(w.eve.page, f"/handoffs/{one}/act", **{**stranger, "turn": "9"})
    assert not w.book.is_on(w.eve.grants[HERS])

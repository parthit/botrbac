"""The page of the task list two people share: each sets up their half, reads every task and
decides what waits, on the real pages and through the real tools."""

import re

import pytest

from botrbac_server.auth import current_actor
from botrbac_server.handoffs.shared import IN_VAIN
from botrbac_server.pages.shared_list import list_waits
from botrbac_server.store import MemoryStore
from tests.conftest import EVE, OWNER_EMAIL
from tests.dash import post
from tests.handoff_world import NOTES, SECRET
from tests.test_handoff_shared import ADA, FOR_ADA, GROK, HERS, PAYROLL, PLAN, Shared

HALF = {
    "may": "edit",
    "reads": "20",
    "changes": "5",
    "messages": "200",
    "hours": "168",
    "tasks_open": "20",
    "tasks_a_day": "50",
    "warned": "on",
}


@pytest.fixture
def w(world, oauth):
    return Shared(world, MemoryStore(), oauth)


def at(w):
    return f"/handoffs/list/{w.link}"


def read(w, who, status=200):
    r = who.page.get(at(w))
    assert r.status_code == status, r.text
    return r.text


def save(w, who, **changes):
    ada = who is w.ada
    chosen = who.grants[ADA if ada else HERS]
    form = {**HALF, "folder": "proj" if ada else FOR_ADA, f"with:{chosen}": "on", **changes}
    return post(who.page, at(w), **{k: v for k, v in form.items() if v is not None})


def both_on(w, **more):
    for who in (w.ada, w.eve):
        assert save(w, who, **more).status_code == 303


def act(w, who, action, **form):
    return post(who.page, f"{at(w)}/act", action=action, **form)


def glance(w):
    token = current_actor.set(OWNER_EMAIL)
    try:
        return w.lists.glance(OWNER_EMAIL)
    finally:
        current_actor.reset(token)


def on(who, name, part):
    return who.app.state.dashboard.mcp_oauth.features_of(who.grants[name])[part]


def test_each_sets_up_a_half_and_reads_what_is_missing(w):
    assert "Both of you have to turn it on." in read(w, w.ada)
    page = read(w, w.ada)
    assert "Only put things in it that you’re fine with them seeing." in page
    assert "Bot RBAC can’t stop it sharing those." in page and ">Stop<" not in page
    assert f"/handoffs/list/{w.link}" in w.ada.page.get("/sharing").text
    assert save(w, w.ada).status_code == 303
    assert f"Waiting for {EVE}." in read(w, w.ada)
    hers = read(w, w.eve)
    assert "Waiting for you." in hers and ">Stop<" in hers
    # What it is called on the other side is told once both are on.
    assert "Projects" not in hers
    inbox = w.eve.page.get("/inbox").text
    assert f"{OWNER_EMAIL} wants to share a task list with you" in inbox
    assert save(w, w.eve).status_code == 303
    hers = read(w, w.eve)
    assert "Projects" in hers and "No tasks yet." in hers and "Waiting for" not in hers
    assert "wants to share a task list" not in w.eve.page.get("/inbox").text


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"warned": None}, "tick it"),
        ({"folder": ""}, "folder"),
        ({"folder": NOTES}, "Choose a folder"),
        ({"folder": "root"}, "folder"),
        ({"may": "own"}, "read or edit"),
        ({"hours": "0"}, "720 hours"),
        ({"hours": ""}, "720 hours"),
        ({"reads": "-1"}, "whole number"),
        ({"tasks_open": ""}, "Choose a number"),
    ],
)
def test_a_half_that_is_not_whole_is_not_turned_on(w, changes, says):
    """And what was typed is still there."""
    for part in ("handoffs", "tasks"):
        w.ada.switch(ADA, **{part: False})
    r = save(w, w.ada, **{**changes, "tasks_a_day": "7"})
    assert r.status_code == 400 and says in r.text
    assert 'name="tasks_a_day" value="7"' in r.text
    assert w.by_list(OWNER_EMAIL, "setup")["state"] == "off"
    assert not on(w.ada, ADA, "handoffs") and not on(w.ada, ADA, "tasks")


def test_choosing_an_assistant_turns_on_what_it_needs_and_nothing_else(w):
    w.ada.switch(ADA, handoffs=False, tasks=False, tasks_create=False, tasks_claim=False)
    assert "turns on Handoffs and Shared tasks" in read(w, w.ada)
    # Somebody else's assistant, and nobody at all.
    mine, hers = w.ada.grants[ADA], w.eve.grants[HERS]
    assert save(w, w.ada, **{f"with:{mine}": None, f"with:{hers}": "on"}).status_code == 400
    assert save(w, w.ada, **{f"with:{mine}": None}).status_code == 400
    save(w, w.ada)
    assert on(w.ada, ADA, "handoffs") and on(w.ada, ADA, "tasks")
    assert not on(w.ada, ADA, "tasks_create") and not on(w.ada, ADA, "tasks_claim")
    assert "It can’t add tasks or take tasks." in read(w, w.ada)


def test_only_the_two_people_reach_the_page(w):
    both_on(w)
    carol = w.third()
    assert carol.page.get(at(w)).status_code == 404
    assert post(carol.page, at(w), **HALF, folder="proj").status_code == 404
    act(w, carol, "stop")
    assert w.by_list(EVE, "setup")["state"] == "on"
    assert w.ada.page.post(f"{at(w)}/act", data={"action": "stop"}).status_code == 403
    act(w, w.ada, "stop", hours="3")  # a field that this button does not send
    act(w, w.ada, "erase")
    assert w.by_list(EVE, "setup")["state"] == "on"


def test_both_read_who_did_a_task_and_what_it_opened(w):
    both_on(w)
    task_id, claim = w.working(NOTES)
    w.read(task_id)
    w.eve.call(
        HERS, "finish_task", task_id=task_id, claim=claim, result="<b>All</b> good", changed=[]
    )
    for who in (w.ada, w.eve):
        page = read(w, who)
        assert "Look at it" in page and "notes.txt" in page and "read 1" in page
        assert HERS in page and "Matches" in page
        assert "&lt;b&gt;All" in page and "<b>All" not in page


def test_a_file_from_outside_waits_for_its_person(w):
    both_on(w)
    task_id = w.add(PAYROLL)["task_id"]
    page = read(w, w.ada)
    assert "A task asks for a file" in page and "payroll.txt" in page
    inbox = w.ada.page.get("/inbox").text
    assert f"Shared task list with {EVE}" in inbox and "A task to decide" in inbox
    theirs = read(w, w.eve)
    assert "payroll.txt" not in theirs and f"Waiting for {OWNER_EMAIL}" in theirs
    assert "A task to decide" not in w.eve.page.get("/inbox").text
    act(w, w.eve, "file_yes", task=task_id)
    act(w, w.third(), "file_yes", task=task_id)
    assert "A task asks for a file" in read(w, w.ada)
    act(w, w.ada, "file_yes", task=task_id)
    assert "A task asks for a file" not in read(w, w.ada)
    w.take(task_id)
    assert w.read(task_id, PAYROLL)
    again = w.add(PAYROLL, title="Once more")["task_id"]
    act(w, w.ada, "file_no", task=again)
    assert w.eve.raw(HERS, "claim_task", task_id=again)["isError"] is True


def test_a_limit_pauses_it_for_both_until_its_person_goes_on(w):
    both_on(w)
    save(w, w.ada, reads="1")
    task_id, _claim = w.working(NOTES)
    w.read(task_id)
    assert w.eve.raw(HERS, "read_handoff_file", handoff_id=task_id, file_id=NOTES)["isError"]
    assert "Paused: a limit is used up." in read(w, w.ada)
    assert "Allow 1 more" in read(w, w.ada)
    theirs = read(w, w.eve)
    assert f"{OWNER_EMAIL} decides whether it goes on." in theirs and "Allow 1" not in theirs
    inbox = w.ada.page.get("/inbox").text
    assert "Paused" in inbox and inbox.count(f"Shared task list with {EVE}") >= 1
    act(w, w.eve, "more")
    assert "Paused: a limit" in read(w, w.ada)
    act(w, w.ada, "more")
    assert "Paused: a limit" not in read(w, w.ada)
    assert w.read(task_id)


def test_what_looks_like_a_secret_waits_for_its_own_person(w):
    both_on(w)
    w.add(NOTES, title="Use this", detail=f"key {SECRET}")
    page = read(w, w.ada)
    assert "Not sent yet" in page and SECRET in page
    assert "Not sent yet" not in read(w, w.eve) and SECRET not in read(w, w.eve)
    assert "To check" in w.ada.page.get("/inbox").text
    held = re.search(r'value="held_drop">.*?name="id" value="([^"]+)"', page, re.S)[1]
    act(w, w.eve, "held_send", id=held)
    assert SECRET not in read(w, w.eve)
    act(w, w.ada, "held_drop", id=held)
    assert "Not sent yet" not in read(w, w.ada)


@pytest.mark.parametrize("who", ["ada", "eve"])
def test_either_person_stops_it(w, who):
    both_on(w)
    task_id, _claim = w.working(NOTES)
    act(w, getattr(w, who), "stop")
    assert w.eve.raw(HERS, "read_handoff_file", handoff_id=task_id, file_id=NOTES)["isError"]
    for one in (w.ada, w.eve):
        page = read(w, one)
        assert "Stopped. Both of you have to turn it on again." in page
        assert "Look at it" not in page and ">Cancel<" not in page and ">Stop<" not in page


def test_the_other_person_hears_that_it_was_stopped(w):
    both_on(w)
    act(w, w.eve, "stop")
    assert f"{EVE} stopped the shared task list" in w.ada.page.get("/inbox").text
    assert "stopped the shared task list" not in w.eve.page.get("/inbox").text
    # It is a notice: nothing waits, so the menu does not count it. A new set-up ends it.
    assert not any(map(list_waits, glance(w)))
    save(w, w.ada)
    assert "stopped the shared task list" not in w.ada.page.get("/inbox").text


def test_a_stopped_list_asks_nothing(w):
    both_on(w)
    w.add(PAYROLL)
    assert "A task asks for a file" in read(w, w.ada)
    act(w, w.ada, "stop")
    page = read(w, w.ada)
    assert "A task asks for" not in page and ">Add<" not in page and ">Deny<" not in page


def test_it_says_what_to_tell_an_assistant(w):
    """Only the address of the other person: nothing they typed gets into it."""
    said = f"Add a task to my shared list with {EVE}: "
    assert said not in read(w, w.ada)
    both_on(w)
    page = read(w, w.ada)
    assert f'data-copy="{said}"' in page and "Your assistant " in page
    act(w, w.ada, "stop")
    assert said not in read(w, w.ada)


def test_either_person_takes_a_task_off(w):
    both_on(w)
    task_id = w.add(NOTES)["task_id"]
    act(w, w.eve, "cancel", task=task_id)
    assert w.eve.raw(HERS, "claim_task", task_id=task_id)["isError"] is True
    assert "Cancelled" in read(w, w.ada)


def test_looking_changes_nothing(w):
    both_on(w)
    w.add(PAYROLL)
    raw = w.store.get(w.lists.key(w.link))
    for who in (w.ada, w.eve):
        read(w, who)
        who.page.get("/inbox")
    assert w.store.get(w.lists.key(w.link)) == raw


def test_find_keeps_what_was_typed(w):
    r = save(w, w.ada, action="find", q="Proj", tasks_open="9", warned=None)
    assert r.status_code == 200 and 'name="tasks_open" value="9"' in r.text
    assert re.search(r'value="proj" selected', r.text)
    assert w.by_list(OWNER_EMAIL, "setup")["state"] == "off"
    assert GROK in r.text and PLAN not in r.text


def test_drive_that_does_not_answer_is_not_the_persons_mistake(w, monkeypatch):
    lost = "Google Drive did not answer."
    monkeypatch.setattr(w.book.files, "marks", lambda _email, ids: dict.fromkeys(ids, lost))
    r = save(w, w.ada)
    assert r.status_code == 400 and "Google Drive did not answer. Try again." in r.text
    assert w.by_list(OWNER_EMAIL, "setup")["state"] == "off"


def test_a_task_that_gets_nowhere_waits_for_its_person(w):
    both_on(w)
    task_id = w.add(NOTES)["task_id"]
    for _ in range(IN_VAIN):
        claim = w.eve.call(HERS, "claim_task", task_id=task_id)["claim"]
        w.eve.call(HERS, "release_task", task_id=task_id, claim=claim)
    w.eve.raw(HERS, "claim_task", task_id=task_id)
    page = read(w, w.ada)
    assert "A task gets nowhere" in page and "A task to decide" in w.ada.page.get("/inbox").text
    assert "A task gets nowhere" not in read(w, w.eve)
    act(w, w.eve, "again", task=task_id)
    assert "A task gets nowhere" in read(w, w.ada)
    act(w, w.ada, "again", task=task_id)
    assert "A task gets nowhere" not in read(w, w.ada)
    assert w.eve.call(HERS, "claim_task", task_id=task_id)["claim"]

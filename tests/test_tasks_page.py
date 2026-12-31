"""The Tasks page: what a person sees of the work their assistants share, their alarms, watches
and events, and that each of them can be stopped there and nowhere by anybody else."""

import html
import re

import pytest

from tests.conftest import EVE, OWNER_EMAIL
from tests.dash import client, csrf, login, post
from tests.test_events import APPROVED, MAIL, Person, ok
from tests.test_mcp_oauth import call_tool, connect
from tests.test_tasks_and_time_tools import ALL, ticked

BAD = "<img src=x onerror=alert(1)><b>bold</b>"
LONG = "x" * (2000 - len(BAD))


@pytest.fixture
def c(p2_app):
    browser = client(p2_app)
    login(browser)
    return browser


@pytest.fixture
def token(c):
    return connect(c, name="Grok", **ticked(*ALL))[1]["access_token"]


def said(c, token: str, tool: str, **args) -> dict:
    out = call_tool(c, token, tool, **args)
    assert not out.get("isError"), out
    return out["structuredContent"]


def main(c, path: str = "/tasks") -> str:
    r = c.get(path)
    assert r.status_code == 200
    return r.text.split("<main", 1)[1].split("</main>", 1)[0]


def eve(p2_app):
    browser = client(p2_app)
    login(browser, "eve-code")
    return browser


# ---- tasks ----


def test_a_task_shows_its_state_holder_and_last_note(c, token) -> None:
    assert "No tasks yet." in main(c)
    task = said(c, token, "add_task", title="Count the boxes", detail="All three rooms")
    assert ">Open<" in main(c) and "Added by Grok" in main(c)
    claim = said(c, token, "claim_task", task_id=task["task_id"])["claim"]
    for note in ("Room one", "Room two"):
        said(c, token, "update_task", task_id=task["task_id"], claim=claim, note=note)
    page = main(c)
    assert "Working" in page and re.search(r"Grok, until <time", page)
    assert '<p class="work-note" dir="auto">Room two</p>' in page
    assert "All three rooms" in page and "Room one" in page
    assert claim not in page  # the key to the task is nobody's to see
    said(c, token, "finish_task", task_id=task["task_id"], claim=claim, result="41 boxes")
    page = main(c)
    assert "Nothing to do." in page and "Finished" in page and "41 boxes" in page
    assert "/tasks/cancel" not in page


def test_one_click_cancels_a_task_somebody_works_on(c, token) -> None:
    task = said(c, token, "add_task", title="Count")["task_id"]
    claim = said(c, token, "claim_task", task_id=task)["claim"]
    form = main(c).split('action="/tasks/cancel"', 1)[1].split("</form>", 1)[0]
    assert "data-confirm" not in form
    assert post(c, "/tasks/cancel", task=task).status_code == 303
    assert "Cancelled “Count”." in c.get("/tasks").text
    late = call_tool(c, token, "finish_task", task_id=task, claim=claim, result="x")
    assert late["isError"]
    assert "You cancelled a shared task." in c.get("/activity").text
    # Again, or one that never was: said plainly, and nothing changes.
    post(c, "/tasks/cancel", task=task)
    assert "already cancelled" in c.get("/tasks").text
    post(c, "/tasks/cancel", task="tsk_nothing")
    assert "no longer there" in c.get("/tasks").text


def test_what_an_assistant_wrote_is_text(c, token) -> None:
    task = said(c, token, "add_task", title=BAD[:100], detail=BAD + LONG)["task_id"]
    claim = said(c, token, "claim_task", task_id=task)["claim"]
    said(c, token, "update_task", task_id=task, claim=claim, note="\u202e" + BAD)
    said(c, token, "set_alarm", note=BAD, zone="UTC", every_minutes=60)
    for path in ("/tasks", "/tasks?tab=alarms"):
        page = main(c, path)
        assert "<img" not in page and "<b>bold" not in page
        assert "onerror=alert(1)" in html.unescape(page)
        assert "\u202e" not in page


# ---- alarms and watches ----


def rows(app, kind: str) -> list[dict]:
    ctx = app.state.dashboard
    return {"alarm": ctx.clocks, "watch": ctx.monitors}[kind].overview(OWNER_EMAIL)


def test_alarms_and_watches_pause_resume_and_go(p2_app, c, token) -> None:
    post(c, "/grant", file_id="proj")
    assert "No alarms or watches." in main(c, "/tasks?tab=alarms")
    said(c, token, "set_alarm", note="Water", zone="Europe/Paris", at="09:00", days=[0, 2])
    said(c, token, "watch_item", service="drive", item="proj-notes")
    page = main(c, "/tasks?tab=alarms")
    assert "Mon, Wed at 09:00, Europe/Paris" in page and "Google Drive" in page
    assert "An alarm can be late." in page  # nothing runs on the server between requests
    for kind in ("alarm", "watch"):
        [row] = rows(p2_app, kind)
        act = {"kind": kind, "id": row[f"{kind}_id"]}
        post(c, "/tasks/alarms", action="pause", **act)
        assert rows(p2_app, kind)[0]["paused"]
        assert "Paused" in main(c, "/tasks?tab=alarms")
        post(c, "/tasks/alarms", action="resume", **act)
        assert not rows(p2_app, kind)[0]["paused"]
        post(c, "/tasks/alarms", action="erase", **act)
        assert rows(p2_app, kind)
        post(c, "/tasks/alarms", action="delete", **act)
        assert rows(p2_app, kind) == []
        activity = c.get("/activity").text
        for did in ("paused", "resumed", "deleted"):
            assert f"You {did} an assistant’s {kind}." in activity
        post(c, "/tasks/alarms", action="pause", **act)
        assert f"That {kind} is no longer there." in c.get("/tasks?tab=alarms").text


# ---- events ----


def test_who_listens_for_what_and_ending_it(p2_app) -> None:
    me = Person(p2_app)
    c = me.browser
    assert "No assistant is listening." in main(c, "/tasks?tab=events")
    me.poll(APPROVED)
    ok(me.subscribe(MAIL, me.other))
    page = main(c, "/tasks?tab=events")
    assert "<h2>Grok Bot</h2>" in page and "<h2>Claude</h2>" in page
    assert "Asks here" in page and f"/connections#app-{me.grant}" in page
    sub = re.search(r'name="id" value="([^"]+)"', page)
    assert sub and "/events/action" in page
    r = post(c, "/events/action", action="end", id=sub[1], next="/tasks?tab=events")
    assert r.headers["location"] == "/tasks?tab=events"
    page = main(c, "/tasks?tab=events")
    assert "/events/action" not in page and "Claude" not in page


# ---- nobody else ----


def test_somebody_else_sees_and_stops_nothing(p2_app, c, token) -> None:
    task = said(c, token, "add_task", title="Private plan")["task_id"]
    said(c, token, "set_alarm", note="Private alarm", zone="UTC", every_minutes=60)
    alarm = rows(p2_app, "alarm")[0]["alarm_id"]
    other = eve(p2_app)
    assert "Private" not in main(other) + main(other, "/tasks?tab=alarms")
    post(other, "/tasks/cancel", task=task)
    post(other, "/tasks/alarms", kind="alarm", id=alarm, action="delete")
    assert "Private plan" in main(c) and rows(p2_app, "alarm")
    assert p2_app.state.dashboard.tasks.overview(EVE) == []


def test_every_form_needs_the_csrf_token_and_a_session(p2_app, c, token) -> None:
    task = said(c, token, "add_task", title="Stays")["task_id"]
    said(c, token, "set_alarm", note="Stays", zone="UTC", every_minutes=60)
    alarm = {"kind": "alarm", "id": rows(p2_app, "alarm")[0]["alarm_id"], "action": "delete"}
    csrf(c)
    for path, form in (("/tasks/cancel", {"task": task}), ("/tasks/alarms", alarm)):
        assert c.post(path, data={"csrf": "wrong", **form}).status_code == 403
        assert client(p2_app).post(path, data=form).status_code in (303, 401, 403)
    assert "Stays" in main(c) and rows(p2_app, "alarm")
    r = client(p2_app).get("/tasks")
    assert r.status_code == 303 and "Stays" not in r.text


def test_looking_changes_nothing(p2_app, c, token, memstore) -> None:
    said(c, token, "add_task", title="Old")
    said(c, token, "set_alarm", note="n", zone="UTC", every_minutes=60)
    ctx = p2_app.state.dashboard
    real = ctx.tasks.clock
    ctx.tasks.clock = lambda: real() + 400 * 86400  # long past what the list keeps
    [index] = [key for key in memstore.scan_keys("sdm:") if key.endswith("tasks:index")]
    before = memstore.hgetall(index)
    assert before
    assert "Old" not in main(c)
    assert memstore.hgetall(index) == before
    assert c.post("/tasks").status_code == 405


def test_a_look_in_the_background_leaves_the_message_for_the_page(c, token) -> None:
    task = said(c, token, "add_task", title="Count")["task_id"]
    post(c, "/tasks/cancel", task=task)
    assert "Cancelled “Count”." not in c.get("/tasks?peek=1").text
    assert "Cancelled “Count”." in c.get("/tasks").text

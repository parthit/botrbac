"""Shared tasks, alarms and watches through the running server: the switches on an
assistant's card, what is refused, access requests for named files, and each service's own
check behind a watch."""

import json

import pytest

from botrbac_server.policy import ALARM_TOOLS, FEATURE_DEFAULTS, TASK_TOOLS, tools_off
from botrbac_server.server import build_app
from tests import test_gmail, test_notion, test_onedrive, test_outlook
from tests.conftest import EVE, OWNER_EMAIL, make_settings
from tests.dash import client, csrf, login, mcp_call, post
from tests.test_mcp_oauth import call_tool, connect, tool_names
from tests.worklists import Heard

ALL = ("tasks", "tasks_create", "tasks_claim", "alarms")


def ticked(*parts: str) -> dict[str, str]:
    shown = {"features_shown": ",".join((*ALL, "gmail", "outlook"))}
    return shown | {f"feature_{part}": "on" for part in parts}


@pytest.fixture
def services():
    return {
        "gmail": test_gmail.FakeGmail(),
        "onedrive": test_onedrive.FakeOneDrive(),
        "notion": test_notion.FakeNotion(),
        "outlook": test_outlook.FakeOutlook(),
    }


@pytest.fixture
def app(world, memstore, oauth, services):
    notion_oauth = test_notion.FakeNotionOAuth()
    notion_oauth.world = services["notion"]
    return build_app(
        make_settings(root_folder_id=None, allowlist_cache_ttl=0, scope_cache_ttl=0),
        world.as_user(OWNER_EMAIL),
        store=memstore,
        owner_drive_factory=lambda _token: world.as_user(OWNER_EMAIL),
        oauth=oauth,
        gmail_api_factory=services["gmail"].factory,
        gmail_oauth=test_gmail.FakeGmailOAuth(services["gmail"]),
        onedrive_api_factory=services["onedrive"].factory,
        onedrive_oauth=test_onedrive.FakeOneDriveOAuth(services["onedrive"]),
        notion_api_factory=services["notion"].factory,
        notion_oauth=notion_oauth,
        outlook_api_factory=services["outlook"].factory,
        outlook_oauth=test_outlook.FakeOutlookOAuth(services["outlook"]),
    )


@pytest.fixture
def c(app):
    browser = client(app)
    login(browser)
    return browser


def assistant(c, name: str, *parts: str, role: str = "viewer") -> str:
    return connect(c, name=name, role=role, **ticked(*parts))[1]["access_token"]


def ok(c, token: str, tool: str, **args) -> dict:
    out = call_tool(c, token, tool, **args)
    assert not out.get("isError"), out
    return out["structuredContent"]


def error(c, token: str, tool: str, **args) -> dict:
    out = call_tool(c, token, tool, **args)
    assert out.get("isError"), out
    return out["structuredContent"]


def grants(app) -> dict[str, str]:
    listed = app.state.dashboard.mcp_oauth.list_grants(OWNER_EMAIL)
    return {grant.client_name: grant.id for grant in listed}


# ---- the switches ---------------------------------------------------------------------------


def test_everything_is_off_until_it_is_ticked(app, c) -> None:
    assert not any(FEATURE_DEFAULTS[part] for part in ALL)
    token = connect(c)[1]["access_token"]  # an app that was asked nothing
    assert not set(tool_names(c, token)) & (TASK_TOOLS | ALARM_TOOLS)
    for tool, args in {
        "find_tasks": {},
        "add_task": {"title": "x"},
        "claim_task": {"task_id": "tsk_x"},
        "update_task": {"task_id": "tsk_x", "claim": "c", "note": "x"},
        "finish_task": {"task_id": "tsk_x", "claim": "c", "result": "x"},
        "release_task": {"task_id": "tsk_x", "claim": "c"},
        "cancel_task": {"task_id": "tsk_x"},
        "set_alarm": {"note": "x", "zone": "UTC", "every_minutes": 60},
        "list_alarms": {},
        "delete_alarm": {"alarm_id": "alm_x"},
        "watch_item": {"service": "drive", "item": "proj"},
        "list_watches": {},
        "stop_watch": {"watch_id": "wch_x"},
    }.items():
        assert error(c, token, tool, **args)["error"] == "permission_denied", tool


def test_each_switch_gives_its_own_tools(c) -> None:
    looks = assistant(c, "Looks", "tasks")
    assert set(tool_names(c, looks)) & TASK_TOOLS == {"find_tasks"}
    adds = assistant(c, "Adds", "tasks", "tasks_create")
    task_id = ok(c, adds, "add_task", title="Count the boxes")["task_id"]
    assert error(c, adds, "claim_task", task_id=task_id)["error"] == "permission_denied"
    works = assistant(c, "Works", "tasks", "tasks_claim")
    assert error(c, works, "add_task", title="More")["error"] == "permission_denied"
    claim = ok(c, works, "claim_task", task_id=task_id)["claim"]
    assert claim not in json.dumps(ok(c, looks, "find_tasks", task_id=task_id))
    # The other two give nothing without the first.
    alone = assistant(c, "Alone", "tasks_create", "tasks_claim")
    for tool in ("find_tasks", "add_task", "claim_task"):
        assert tool in tools_off({"tasks": False, "tasks_create": True, "tasks_claim": True})
        assert tool not in tool_names(c, alone)


def test_a_switch_that_goes_off_refuses_the_next_call(app, c) -> None:
    token = assistant(c, "Works", *ALL)
    task_id = ok(c, token, "add_task", title="Count")["task_id"]
    grant = grants(app)["Works"]
    page = c.get("/connections").text
    assert "Work on tasks without asking you at each step" in page
    r = post(c, "/oauth/grants/features", grant_id=grant, **ticked("tasks"))
    assert r.status_code == 303
    assert error(c, token, "claim_task", task_id=task_id)["error"] == "permission_denied"
    assert ok(c, token, "find_tasks")["tasks"]


def test_an_api_token_never_gets_them(c) -> None:
    for tool, args in (
        ("find_tasks", {}),
        ("add_task", {"title": "x"}),
        ("list_alarms", {}),
        ("watch_item", {"service": "drive", "item": "proj"}),
    ):
        out = mcp_call(c, tool, role="admin", **args)
        assert out["structuredContent"]["error"] == "permission_denied", tool


def test_working_without_asking_is_not_changed_by_these_switches(app, c) -> None:
    """Whether a pairing's messages are worked on without asking compares what the two may do.
    An assistant with every one of these switches counts as no more than one with none."""
    assistant(c, "Every", *ALL)
    assistant(c, "None")
    ids, access_of = grants(app), app.state.mailbox.access_of
    assert access_of(ids["Every"]) == access_of(ids["None"])


# ---- tasks ------------------------------------------------------------------------------------


def test_a_named_file_gives_nothing_and_asks_in_the_ordinary_way(app, c, world) -> None:
    adds = assistant(c, "Adds", "tasks", "tasks_create")
    works = assistant(c, "Works", "tasks", "tasks_claim")
    assert post(c, "/grant", file_id="proj").status_code == 303
    task_id = ok(c, adds, "add_task", title="Sum up", files=["loose-doc", "proj-notes"])["task_id"]
    ctx = app.state.dashboard
    assert ctx.requests.recent(10) == []  # naming one asks for nothing yet
    taken = ok(c, works, "claim_task", task_id=task_id)
    text = json.dumps(taken)
    assert "/requests/" in text
    [asked] = ctx.requests.recent(10)
    assert (asked.file_id, asked.tool) == ("loose-doc", "claim_task")
    assert error(c, works, "read_file", file_id="loose-doc")["error"] == "access_required"
    # Asking again, by claiming again, is the same request.
    ok(c, works, "release_task", task_id=task_id, claim=taken["claim"])
    ok(c, works, "claim_task", task_id=task_id)
    assert len(ctx.requests.recent(10)) == 1


def test_a_disconnected_assistants_work_goes_back_on_the_list(app, c) -> None:
    gone = assistant(c, "Gone", *ALL)
    stays = assistant(c, "Stays", *ALL)
    task_id = ok(c, gone, "add_task", title="Count")["task_id"]
    ok(c, gone, "claim_task", task_id=task_id)
    ok(c, gone, "set_alarm", note="x", zone="UTC", every_minutes=60)
    post(c, "/grant", file_id="proj")
    ok(c, stays, "set_alarm", note="y", zone="UTC", every_minutes=60)
    post(c, "/oauth/grants/revoke", grant_id=grants(app)["Gone"])
    assert ok(c, stays, "find_tasks")["tasks"][0]["state"] == "open"
    ctx = app.state.dashboard
    assert [row["assistant"] for row in ctx.clocks.overview(OWNER_EMAIL)] == ["Stays"]


def test_activity_names_the_task_and_not_its_text(app, c) -> None:
    token = assistant(c, "Works", *ALL)
    task_id = ok(c, token, "add_task", title="Fire the gardener")["task_id"]
    claim = ok(c, token, "claim_task", task_id=task_id)["claim"]
    error(c, token, "update_task", task_id=task_id, claim="clm_wrong", note="too late")
    ok(c, token, "finish_task", task_id=task_id, claim=claim, result="Did it")
    rows = app.state.dashboard.activity.recent()
    mine = [row for row in rows if str(row.get("tool", "")).endswith("_task")]
    assert [(r["tool"], r["decision"]) for r in reversed(mine)] == [
        ("add_task", "allow"),
        ("claim_task", "allow"),
        ("update_task", "deny"),
        ("finish_task", "allow"),
    ]
    text = json.dumps(mine)
    assert task_id in text and "gardener" not in text and claim not in text
    page = c.get("/activity").text
    assert "finished a shared task" in page


def test_the_lease_length_is_set_on_connections(app, c) -> None:
    assert 'action="/tasks/lease"' not in c.get("/connections").text  # nobody has the list
    token = assistant(c, "Works", *ALL)
    assert post(c, "/tasks/lease", minutes="45").status_code == 303
    assert 'value="45" min="5" max="1440"' in c.get("/connections").text
    task_id = ok(c, token, "add_task", title="Count")["task_id"]
    assert ok(c, token, "claim_task", task_id=task_id)["minutes"] == 45
    ctx = app.state.dashboard
    for wrong in ("4", "1441", "", "-5", "1e3", "٣٠", "99999999999999999999"):
        post(c, "/tasks/lease", minutes=wrong)
        assert ctx.tasks.lease_minutes(OWNER_EMAIL) == 45, wrong
    csrf(c, "/connections")
    r = c.post("/tasks/lease", data={"csrf": "wrong", "minutes": "60"})
    assert r.status_code == 403 and ctx.tasks.lease_minutes(OWNER_EMAIL) == 45
    signed_out = client(app).post("/tasks/lease", data={"minutes": "60"})
    assert signed_out.status_code in (303, 401, 403)
    assert ctx.tasks.lease_minutes(OWNER_EMAIL) == 45
    assert ctx.tasks.lease_minutes(EVE) == 30


def test_the_persons_data_has_them(app, c) -> None:
    token = assistant(c, "Works", *ALL)
    ok(c, token, "add_task", title="Count the boxes")
    ok(c, token, "set_alarm", note="Look in", zone="UTC", every_minutes=60)
    out = c.get("/settings/data.json").text
    assert "Count the boxes" in out and "Look in" in out


# ---- watches, each through its service ------------------------------------------------------


def _drive(c, world, fakes):
    post(c, "/grant", file_id="proj")
    item = world.files["proj-notes"]

    def change() -> None:
        item.modified = "2026-02-02T00:00:00Z"

    return item.id, "loose-doc", change, lambda: post(c, "/revoke", file_id="proj")


def _onedrive(c, world, fakes):
    drive = fakes["onedrive"]
    test_onedrive.connect(c)
    test_onedrive.allow(c, test_onedrive.SCHOOL)

    def change() -> None:
        drive.items[test_onedrive.ESSAY]["eTag"] = "changed"

    return (
        test_onedrive.ESSAY,
        test_onedrive.DIARY,
        change,
        lambda: post(c, "/onedrive/remove", file_id=test_onedrive.SCHOOL),
    )


def _notion(c, world, fakes):
    test_notion.connect_notion(c)
    test_notion.allow(c, test_notion.TOP)

    def change() -> None:
        page = fakes["notion"].objects[test_notion.CHILD]
        page["last_edited_time"] = "2027-01-01T00:00:00Z"

    return (
        test_notion.CHILD,
        test_notion.OTHER,
        change,
        lambda: post(c, "/notion/remove", page_id=test_notion.TOP),
    )


def _gmail(c, world, fakes):
    mail = fakes["gmail"]
    test_gmail.connect(c)
    test_gmail.allow(c, f"label:{test_gmail.ASSISTANT}")

    def change() -> None:
        new = test_gmail._message("m9", ["INBOX", test_gmail.ASSISTANT], "New", "body", when=9)
        mail.messages = {"m9": new, **mail.messages}

    return (
        test_gmail.ASSISTANT,
        test_gmail.WORK,
        change,
        lambda: post(c, "/gmail/remove", label=f"label:{test_gmail.ASSISTANT}"),
    )


def _outlook(c, world, fakes):
    mail = fakes["outlook"]
    test_outlook.connect(c)
    test_outlook.allow(c, f"folder:{test_outlook.ASSISTANT}")

    def change() -> None:
        new = test_outlook._message("m9", test_outlook.ASSISTANT, "New", "body", when=9)
        mail.messages["m9"] = new

    return (
        test_outlook.ASSISTANT,
        test_outlook.WORK,
        change,
        lambda: test_outlook.remove(c, f"folder:{test_outlook.ASSISTANT}"),
    )


@pytest.mark.parametrize(
    ("service", "event", "set_up", "refusal"),
    [
        ("drive", "file.changed", _drive, "access_required"),
        ("onedrive", "file.changed", _onedrive, "access_required"),
        ("notion", "file.changed", _notion, "not_allowed"),
        ("gmail", "message.arrived", _gmail, "gmail_not_allowed"),
        ("outlook", "message.arrived", _outlook, "outlook_not_allowed"),
    ],
)
def test_a_watch_goes_through_the_services_own_check(
    app, c, world, services, service, event, set_up, refusal
) -> None:
    item, other, change, remove = set_up(c, world, services)
    token = assistant(c, "Watcher", "alarms", "gmail", "outlook")
    monitors, heard = app.state.dashboard.monitors, Heard()
    monitors.emit = heard
    refused = error(c, token, "watch_item", service=service, item=other)
    assert refused["error"] == refusal, refused
    watch_id = ok(c, token, "watch_item", service=service, item=item)["watch_id"]

    ahead = 0

    def tick() -> None:
        nonlocal ahead
        ahead += 400
        now = monitors.clock() + ahead
        monitors.run(OWNER_EMAIL, now, grant=None, deadline=now)

    tick()
    assert not heard
    change()
    tick()
    tick()
    assert [(row[1], row[2]) for row in heard] == [(event, watch_id)]
    remove()
    change()
    tick()
    [row] = ok(c, token, "list_watches")["watches"]
    assert "not allowed" in row["stopped"] and len(heard) == 1


def test_a_folder_and_a_service_without_its_switch_cannot_be_watched(c, world, services) -> None:
    post(c, "/grant", file_id="proj")
    _gmail(c, world, services)
    token = assistant(c, "Watcher", "alarms")
    out = error(c, token, "watch_item", service="drive", item="proj")
    assert out["error"] == "invalid_input"
    out = error(c, token, "watch_item", service="gmail", item=test_gmail.ASSISTANT)
    assert out["error"] == "forbidden"


def test_hours_leave_a_watch_waiting_and_do_not_stop_it(app, c, world) -> None:
    item, _, change, _ = _drive(c, world, {})
    token = assistant(c, "Watcher", "alarms")
    ok(c, token, "watch_item", service="drive", item=item)
    ctx, heard = app.state.dashboard, Heard()
    ctx.monitors.emit = heard
    change()
    grant = grants(app)["Watcher"]
    once = {"tz": "UTC", "repeat": "once", "date": "2099-01-01", "start": "05:00", "end": "05:05"}
    r = post(c, "/hours/add", grant_id=grant, what="alarms", **once)
    assert r.status_code == 303
    now = ctx.monitors.clock() + 400
    ctx.monitors.run(OWNER_EMAIL, now, grant=None, deadline=now)
    [row] = ctx.monitors.overview(OWNER_EMAIL)
    assert "stopped" not in row and not heard
    assert error(c, token, "list_watches")["error"] == "outside_hours"

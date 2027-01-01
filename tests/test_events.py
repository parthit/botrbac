"""MCP Events through `/mcp` (events/extension.py), as an app, an API token and a named role
see them, and what each is refused."""

import json
import time
from datetime import UTC, datetime

import pytest

from botrbac_server.audit import app_tag
from botrbac_server.auth import current_actor
from botrbac_server.events.log import EVENTS, Kind
from botrbac_server.server import build_app
from tests.conftest import OWNER_EMAIL, TOKENS, FakeClock, make_settings
from tests.dash import client, login, post
from tests.event_receiver import SECRET, URL, Receiver
from tests.mail import SENDER, self_pair
from tests.test_mcp_oauth import DONE, bearer, call_tool, connect
from tests.test_protocol_eras import modern
from tests.wire_record import Wire, prepared

ID = "io.modelcontextprotocol/events"
APPROVED, MAIL = "access.approved", "mail.received"


# An event whose tool this server does not have.
MISSING = Kind("no_such_tool", "Missing", "Nothing here.", "An id")


@pytest.fixture
def p2_settings():
    return make_settings(root_folder_id=None, allowlist_cache_ttl=0)


class Person:
    """The owner, signed in, with two apps connected."""

    def __init__(self, app) -> None:
        self.app = app
        self.events = app.state.events
        self.receiver = Receiver()
        if self.events is not None and self.events.webhooks is not None:
            self.events.webhooks.wake = self.receiver.settings()
        self.browser = client(app)
        assert login(self.browser).status_code == 303
        self.oauth = app.state.dashboard.mcp_oauth
        self.token = connect(self.browser, name="Grok Bot")[1]["access_token"]
        self.grant = self.oauth.list_grants(OWNER_EMAIL)[0].id
        self.other = connect(self.browser, DONE, name="Claude")[1]["access_token"]

    def ask(self, method: str, token: str | None = None, **params) -> dict:
        """One request on the new protocol: the whole JSON-RPC answer."""
        return ask(self.browser, method, token or self.token, **params)

    def poll(self, name: str = APPROVED, token: str | None = None, **params) -> dict:
        return ok(self.ask("events/poll", token, name=name, **params))

    def subscribe(self, name: str = MAIL, token: str | None = None, **more) -> dict:
        delivery = {"mode": "webhook", "url": URL, "secret": SECRET, **more.pop("delivery", {})}
        return self.ask("events/subscribe", token, name=name, delivery=delivery, **more)

    def request(self, token: str | None = None, file_id: str = "proj-notes") -> str:
        """Be refused a file. The id of the request it filed."""
        said = call_tool(self.browser, token or self.token, "read_file", file_id=file_id)
        return json.loads(said["content"][0]["text"])["request_id"]


def ask(c, method: str, token: str, path: str = "/mcp", headers=None, **params) -> dict:
    key = "io.modelcontextprotocol/"
    about = {
        f"{key}protocolVersion": "2026-07-28",
        f"{key}clientCapabilities": {},
        f"{key}clientInfo": {"name": "t", "version": "0"},
    }
    sent = {**bearer(token), "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": method}
    if "name" in params:
        sent["Mcp-Name"] = params["name"]
    sent = {k: v for k, v in {**sent, **(headers or {})}.items() if v is not None}
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": about}}
    answer = c.post(path, json=body, headers=sent)
    return {**answer.json(), "http": answer.status_code}


def ok(answer: dict) -> dict:
    assert "result" in answer, answer
    return answer["result"]


def code(answer: dict) -> int:
    assert "error" in answer, answer
    return answer["error"]["code"]


@pytest.fixture
def me(p2_app) -> Person:
    return Person(p2_app)


# ---- the point of it ----


def test_refused_then_approved_then_the_agent_hears_of_it_and_reads(me) -> None:
    start = me.poll()
    assert start["events"] == [] and start["nextPollMs"] == 30_000 and not start["hasMore"]
    request = me.request()
    waiting = me.poll(cursor=start["cursor"])
    assert waiting["events"] == [] and waiting["nextPollMs"] == 3_000
    assert post(me.browser, f"/requests/{request}/approve", target="proj-notes").status_code == 303
    heard = me.poll(cursor=waiting["cursor"])
    [event] = heard["events"]
    assert event["name"] == APPROVED
    assert event["data"] == {"type": APPROVED, "id": request, "at": event["timestamp"]}
    said = call_tool(me.browser, me.token, "check_access_request", request_id=request)
    assert json.loads(said["content"][0]["text"])["status"] == "approved"
    assert not call_tool(me.browser, me.token, "read_file", file_id="proj-notes").get("isError")
    # Heard once, and not by the person's other assistant.
    assert me.poll(cursor=heard["cursor"])["events"] == []
    # Taken away again: refused, and nothing is said about it.
    post(me.browser, "/revoke", file_id="proj-notes")
    assert call_tool(me.browser, me.token, "read_file", file_id="proj-notes")["isError"]
    assert me.poll(cursor=heard["cursor"])["events"] == []


def test_a_no_is_heard_of_too(me) -> None:
    start = me.poll("access.denied")
    request = me.request()
    post(me.browser, f"/requests/{request}/deny")
    [event] = me.poll("access.denied", cursor=start["cursor"])["events"]
    assert event["data"]["id"] == request


def test_nothing_in_an_event_names_anyone_or_anything(me) -> None:
    start = me.poll()
    request = me.request()
    post(me.browser, f"/requests/{request}/approve", target="proj-notes")
    said = json.dumps(me.poll(cursor=start["cursor"])["events"])
    for word in (OWNER_EMAIL, "notes", "Grok", "Claude", me.grant):
        assert word not in said


def test_an_approval_reaches_the_web_address_of_the_app_that_asked(me) -> None:
    ok(me.subscribe(APPROVED))
    ok(me.subscribe(APPROVED, me.other))
    request = me.request()
    assert me.receiver.got == []
    post(me.browser, f"/requests/{request}/approve", target="proj-notes")
    assert me.receiver.ids() == [request]


# ---- the list ----


def test_the_list_shows_what_this_caller_can_read_here(me, monkeypatch) -> None:
    monkeypatch.setitem(EVENTS, "tool.missing", MISSING)
    listed = {e["name"]: e for e in ok(me.ask("events/list"))["events"]}
    assert {APPROVED, "access.denied", MAIL, "plan.your_turn", "plan.finished"} <= set(listed)
    for event in listed.values():
        assert event["delivery"] == ["poll", "webhook"]
        assert event["inputSchema"]["additionalProperties"] is False
        assert set(event["payloadSchema"]["properties"]) == {"type", "id", "at"}
    # Tasks, alarms, watches and handoffs are off for an app until its human turns them on, and
    # a tool this server does not have has no events here either.
    off = ("task.", "clock.", "file.", "handoff.")
    assert not {name for name in listed if name.startswith(off)}
    on = {"tasks": True, "tasks_claim": True, "alarms": True, "handoffs": True}
    assert me.oauth.set_features(me.grant, OWNER_EMAIL, on)
    listed = {event["name"] for event in ok(me.ask("events/list"))["events"]}
    assert listed == {n for n, kind in EVENTS.items() if me.app.state.mcp.offers(kind.tool)}
    assert {"task.available", "clock.due", "file.changed", "message.arrived"} <= listed
    assert "tool.missing" not in listed and "handoff.offered" in listed
    assert code(me.ask("events/list", cursor="more")) == -32602


def test_an_api_token_is_offered_only_what_can_be_for_it(me) -> None:
    listed = {
        e["name"]: e["delivery"] for e in ok(me.ask("events/list", TOKENS["viewer"]))["events"]
    }
    assert listed == {APPROVED: ["poll"], "access.denied": ["poll"]}
    refused = me.ask("events/poll", TOKENS["viewer"], name=MAIL)
    assert code(refused) == -32024 and "signing in" in refused["error"]["message"]


def test_every_event_is_read_with_a_tool_and_words(me) -> None:
    from botrbac_server.policy import ALL_TOOLS

    here = {kind.tool for kind in EVENTS.values() if me.app.state.mcp.offers(kind.tool)}
    assert here <= ALL_TOOLS
    assert all(kind.title and kind.description.endswith(".") for kind in EVENTS.values())


def test_a_part_switched_off_takes_its_events_away_at_the_next_poll(me) -> None:
    cursor = me.poll(MAIL)["cursor"]
    assert me.oauth.set_features(me.grant, OWNER_EMAIL, {"mailbox": False})
    refused = me.ask("events/poll", name=MAIL, cursor=cursor)
    assert code(refused) == -32024 and "'get_thread' is switched off" in refused["error"]["message"]
    assert code(me.subscribe(MAIL)) == -32024
    assert MAIL not in {e["name"] for e in ok(me.ask("events/list"))["events"]}
    assert me.receiver.sent == []


def test_a_disconnected_app_is_not_let_in_and_its_address_hears_no_more(me) -> None:
    ok(me.subscribe(MAIL))
    before = len(me.receiver.sent)
    assert me.oauth.revoke(me.grant, OWNER_EMAIL)
    assert me.browser.post("/mcp", json={}, headers=bearer(me.token)).status_code == 401
    me.events.emit(OWNER_EMAIL, MAIL, "msg_1", to=me.grant, once="m")
    assert len(me.receiver.sent) == before
    assert me.events.subscriptions(OWNER_EMAIL) == []


# ---- what is refused ----


def test_another_apps_event_and_another_apps_cursor(me) -> None:
    mine, theirs = me.poll()["cursor"], me.poll(token=me.other)["cursor"]
    request = me.request()
    post(me.browser, f"/requests/{request}/approve", target="proj-notes")
    assert me.poll(token=me.other, cursor=theirs)["events"] == []
    assert len(me.poll(cursor=mine)["events"]) == 1
    assert code(me.ask("events/poll", me.other, name=APPROVED, cursor=mine)) == -32602
    assert code(me.ask("events/poll", name="access.denied", cursor=mine)) == -32602
    assert code(me.ask("events/poll", name=APPROVED, cursor="made-up")) == -32602
    assert code(me.subscribe("access.denied", cursor=mine)) == -32602


def test_an_api_token_polls_for_its_own_and_cannot_subscribe(me) -> None:
    token = TOKENS["viewer"]
    start, app = me.poll(token=token), me.poll()
    request = me.request(token)
    assert me.poll(token=token, cursor=start["cursor"])["nextPollMs"] == 3_000
    post(me.browser, f"/requests/{request}/approve", target="proj-notes")
    assert len(me.poll(token=token, cursor=start["cursor"])["events"]) == 1
    assert me.poll(token=TOKENS["editor"], cursor=None)["events"] == []
    assert me.poll(cursor=app["cursor"])["events"] == []
    assert code(me.subscribe(APPROVED, token)) == -32024
    unsubscribe = {"name": APPROVED, "delivery": {"url": URL}}
    assert code(me.ask("events/unsubscribe", token, **unsubscribe)) == -32024
    assert me.receiver.sent == []


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"name": "made.up"}, -32023),
        ({"name": "access.asked"}, -32023),
        ({"name": "file.changed"}, -32024),
        ({"name": "tool.missing"}, -32023),
        ({"name": APPROVED, "arguments": {"who": "eve"}}, -32602),
        ({"name": APPROVED, "maxEvents": 0}, -32602),
        ({"name": APPROVED, "maxAgeMs": -1}, -32602),
        ({"name": APPROVED, "cursor": 7}, -32602),
    ],
)
def test_a_poll_that_makes_no_sense(me, params, expected, monkeypatch) -> None:
    monkeypatch.setitem(EVENTS, "tool.missing", MISSING)
    assert code(me.ask("events/poll", **params)) == expected


def test_a_header_that_names_another_event_is_refused(me) -> None:
    for method, more in (
        ("events/poll", {}),
        ("events/subscribe", {"delivery": {"mode": "webhook", "url": URL, "secret": SECRET}}),
        ("events/unsubscribe", {"delivery": {"url": URL}}),
    ):
        for header in (MAIL, None):
            answer = me.ask(method, name=APPROVED, headers={"Mcp-Name": header}, **more)
            assert code(answer) == -32020 and answer["http"] == 400
    assert me.receiver.sent == []


def test_push_is_not_offered(me) -> None:
    assert code(me.ask("events/stream", name=APPROVED)) == -32601
    refused = me.subscribe(delivery={"mode": "push"})
    assert code(refused) == -32026
    assert refused["error"]["data"] == {"feature": "delivery.mode", "value": "push"}


def test_what_is_wrong_with_a_subscription_is_said(me) -> None:
    for delivery, expected in (
        ({"url": "http://hooks.example.com/x"}, -32602),
        ({"url": "https://10.0.0.1/x"}, -32602),
        ({"url": None}, -32602),
        ({"secret": "short"}, -32602),
        ({"url": "https://elsewhere.example/x"}, -32024),
    ):
        assert code(me.subscribe(delivery=delivery)) == expected, delivery
    me.receiver.echo = False
    refused = me.subscribe()
    assert code(refused) == -32027
    assert refused["error"]["data"] == {"reason": "challenge_failed"}


def test_without_the_events_nothing_is_there(world, memstore, oauth) -> None:
    settings = make_settings(root_folder_id=None, events_enabled=False)
    app = build_app(
        settings,
        world.as_user(OWNER_EMAIL),
        store=memstore,
        owner_drive_factory=lambda _token: world.as_user(OWNER_EMAIL),
        oauth=oauth,
    )
    me = Person(app)
    assert ID not in ok(me.ask("server/discover"))["capabilities"].get("extensions", {})
    assert code(me.ask("events/poll", name=APPROVED)) == -32601
    me.request()
    assert not [key for key in memstore.scan_keys("", "list") if "events:" in key]


# ---- subscribing ----


def test_subscribe_again_and_end(me) -> None:
    first = ok(me.subscribe(ttlMs=None))
    assert first["refreshBefore"].endswith("Z") and "deliveryStatus" not in first
    again = ok(me.subscribe())
    assert again["id"] == first["id"] and again["deliveryStatus"]["active"] is True
    ended = {"name": MAIL, "delivery": {"url": URL}}
    assert code(me.ask("events/unsubscribe", me.other, **ended)) == -32023
    ok(me.ask("events/unsubscribe", **ended))
    assert code(me.ask("events/unsubscribe", **ended)) == -32023


def test_both_protocols_answer(me) -> None:
    wire = Wire(me.app)
    old = wire.rpc("events/poll", {"name": APPROVED}, me.token)["body"]["result"]
    new = modern(wire, "events/poll", {"name": APPROVED}, me.token)["body"]["result"]
    assert set(old) - {"resultType"} == set(new) - {"resultType", "_meta"}


def test_a_named_role_hears_only_of_what_its_tools_read() -> None:
    wire, callers = prepared()
    token, path = callers["named role"]
    listed = modern(wire, "events/list", {}, token, path=path)["body"]["result"]["events"]
    # A file list files no access requests, and this one's mailbox is off.
    names = {event["name"] for event in listed}
    assert names <= {APPROVED, "access.denied"}
    refused = modern(wire, "events/poll", {"name": MAIL}, token, path=path)["body"]
    assert refused["error"]["code"] == -32024


# ---- outside its hours ----


def test_outside_its_hours_a_poll_is_empty_and_what_waits_is_kept(me, monkeypatch) -> None:
    from botrbac_server.events import extension

    start = me.poll()
    request = me.request()
    post(me.browser, f"/requests/{request}/approve", target="proj-notes")
    monkeypatch.setattr(extension, "closed_now", lambda *_a: object())
    closed = me.poll(cursor=start["cursor"])
    assert closed["events"] == [] and closed["nextPollMs"] == 30_000 and not closed["truncated"]
    monkeypatch.undo()
    assert len(me.poll(cursor=closed["cursor"])["events"]) == 1


# ---- mail and plans ----


def _two(box) -> tuple[str, str]:
    """A pairing of the person's two assistants, and the reader's grant."""
    self_pair(box)
    return SENDER.grant_id, "grant-claude"


def test_a_message_and_a_plan_are_told_to_the_right_side(p2_app) -> None:
    from botrbac_server.bridge import as_assistant

    box, log = p2_app.state.mailbox, p2_app.state.events.log
    writer, reader = _two(box)
    began = log.read(OWNER_EMAIL, MAIL, app_tag(reader), None).last

    def heard(name: str, grant: str) -> list[str]:
        from botrbac_server.events.log import Place

        place = Place(began, log.clock())
        return [row.id for row in log.read(OWNER_EMAIL, name, app_tag(grant), place).events]

    token = current_actor.set(OWNER_EMAIL)
    try:
        with as_assistant(SENDER):
            sent = box.send_message(OWNER_EMAIL, None, "hello")
            box.send_message(OWNER_EMAIL, None, "for later", priority="low")
            plan = box.start_plan(
                OWNER_EMAIL,
                "A plan",
                [{"title": "One", "owner": "me"}, {"title": "Two", "owner": "them", "after": [1]}],
            )["plan_id"]
        assert heard(MAIL, reader)[0] == sent["msg_id"] and heard(MAIL, writer) == []
        assert len(heard(MAIL, reader)) <= 2  # the low one is no reason to start
        # Its own first step is no news to the one that made the plan.
        assert heard("plan.your_turn", writer) == heard("plan.your_turn", reader) == []
        with as_assistant(SENDER):
            box.update_step(OWNER_EMAIL, plan, 1, "done", "made it")
        assert heard("plan.your_turn", reader) == [plan]
        from tests.mail import READER

        with as_assistant(READER):
            box.update_step(OWNER_EMAIL, plan, 2, "done", "me too")
        assert heard("plan.finished", reader) == heard("plan.finished", writer) == [plan]
    finally:
        current_actor.reset(token)


# ---- what the person sees ----


def test_the_person_allows_a_host_on_the_page_and_ends_what_it_sends(me) -> None:
    me.events.webhooks.wake = me.receiver.settings("api2.cursor.sh")
    refused = me.subscribe(APPROVED)
    assert code(refused) == -32024 and "/activity?tab=mailbox" in refused["error"]["message"]
    [ask] = me.events.host_asks(OWNER_EMAIL)
    assert "Grok Bot wants events sent to hooks.example.com" in me.browser.get("/inbox").text
    page = me.browser.get("/activity?tab=mailbox").text
    assert f'id="event-ask-{ask["id"]}"' in page and "/agent/one" not in page
    form = {"action": "approve", "grant": ask["grant"], "ask": ask["id"]}
    # Without the form's token nothing is decided.
    assert me.browser.post("/events/action", data=form).status_code in (400, 403)
    assert me.events.host_asks(OWNER_EMAIL) == [ask]
    assert post(me.browser, "/events/action", **form).status_code == 303
    assert me.events.host_asks(OWNER_EMAIL) == []
    sub = ok(me.subscribe(APPROVED))["id"]
    card = me.browser.get("/connections").text
    assert "Access approved, sent to hooks.example.com" in card and "/agent/one" not in card
    post(me.browser, "/events/action", action="end", id=sub)
    assert me.events.subscriptions(OWNER_EMAIL) == []
    assert "sent to hooks.example.com" not in me.browser.get("/connections").text
    rows = me.browser.get("/activity").text
    assert "You ended an assistant’s events." in rows
    assert "You let an assistant get events at hooks.example.com." in rows


def test_a_denied_host_stays_out(me) -> None:
    me.events.webhooks.wake = me.receiver.settings("api2.cursor.sh")
    me.subscribe(APPROVED)
    [ask] = me.events.host_asks(OWNER_EMAIL)
    post(me.browser, "/events/action", action="deny", grant=ask["grant"], ask=ask["id"])
    assert code(me.subscribe(APPROVED)) == -32024
    assert me.events.host_asks(OWNER_EMAIL) == [] and me.receiver.sent == []


def test_a_known_host_that_was_used_at_once_is_in_the_inbox(me) -> None:
    ok(me.subscribe(APPROVED))
    assert "Grok Bot gets events at hooks.example.com" in me.browser.get("/inbox").text


@pytest.mark.parametrize("tool", ["poll", "subscribe", "unsubscribe", "deliver"])
@pytest.mark.parametrize(
    ("decision", "reason"),
    [
        ("allow", "ok"),
        ("deny", "events_not_allowed"),
        ("deny", "events_needs_app"),
        ("deny", "events_host_waiting"),
        ("deny", "events_access_ended"),
        ("error", "events_not_delivered"),
    ],
)
def test_activity_says_it_in_words(tool, decision, reason) -> None:
    from botrbac_server.humanize import describe

    about = {"about": APPROVED, "host": "hooks.example.com"}
    row = describe(
        {
            "event": "tool_call",
            "tool": f"events_{tool}",
            "decision": decision,
            "reason": reason,
            **about,
        }
    )
    assert "Access approved" in row.text and "events_" not in row.text
    assert "{" not in row.text and "it isn’t allowed" not in row.text
    assert "this server refused it" not in row.text


def test_a_copy_of_the_persons_data_names_the_host_only(me) -> None:
    ok(me.subscribe(APPROVED))
    from botrbac_server.account_data import account_data

    data = json.dumps(account_data(me.app.state.dashboard, OWNER_EMAIL))
    assert "hooks.example.com" in data and "/agent/one" not in data and SECRET not in data


# ---- tasks and alarms, in the real app ----


@pytest.fixture
def timed(me) -> FakeClock:
    """The app's own parts, on a clock the test moves. Both apps have the switches on."""
    clock = FakeClock()
    clock.now = time.time()
    ctx = me.app.state.dashboard
    for part in (ctx.tasks, ctx.clocks, ctx.monitors, me.events.log, me.events.runner):
        part.clock = clock
    on = {"tasks": True, "tasks_create": True, "tasks_claim": True, "alarms": True}
    for grant in me.oauth.list_grants(OWNER_EMAIL):
        assert me.oauth.set_role(grant.id, OWNER_EMAIL, "editor")
        assert me.oauth.set_features(grant.id, OWNER_EMAIL, on)
    return clock


def tool(me, token: str, name: str, **arguments) -> dict:
    said = call_tool(me.browser, token, name, **arguments)
    assert not said.get("isError"), said
    return said["structuredContent"]


def test_a_task_whose_holder_went_quiet_wakes_another_assistant_once(me, timed) -> None:
    ok(me.subscribe("task.available", me.other))
    task = tool(me, me.token, "add_task", title="Sort the notes")["task_id"]
    assert me.receiver.ids() == [task]  # it is open for the other one
    start = me.poll("task.available", me.other)
    tool(me, me.token, "claim_task", task_id=task)
    timed.advance(29 * 60)
    me.events.runner.tick()
    assert me.receiver.ids() == [task]
    timed.advance(2 * 60)
    for _ in range(3):
        me.events.runner.tick()
    assert me.receiver.ids() == [task, task]
    assert len({body["eventId"] for body in me.receiver.got}) == 2
    # The same through a poll, and it can take the task now.
    [event] = me.poll("task.available", me.other, cursor=start["cursor"])["events"]
    assert event["eventId"] == me.receiver.got[1]["eventId"] and event["data"]["id"] == task
    tool(me, me.other, "claim_task", task_id=task)
    assert "Sort" not in json.dumps(me.receiver.got)


def test_a_poll_alone_finds_a_lease_that_ended(me, timed) -> None:
    task = tool(me, me.token, "add_task", title="Sort the notes")["task_id"]
    tool(me, me.token, "claim_task", task_id=task)
    start = me.poll("task.available", me.other)
    timed.advance(31 * 60)
    heard = me.poll("task.available", me.other, cursor=start["cursor"])
    assert [event["data"]["id"] for event in heard["events"]] == [task]
    again = me.poll("task.available", me.other, cursor=heard["cursor"])
    assert again["events"] == []


def test_an_available_task_is_only_told_to_who_may_claim(me, timed) -> None:
    ok(me.subscribe("task.available", me.other))
    [other] = [g for g in me.oauth.list_grants(OWNER_EMAIL) if g.id != me.grant]
    only_look = {"tasks": True, "tasks_create": True, "tasks_claim": False, "alarms": True}
    me.oauth.set_features(other.id, OWNER_EMAIL, only_look)
    before = len(me.receiver.sent)
    tool(me, me.token, "add_task", title="Sort the notes")
    assert len(me.receiver.sent) == before
    refused = me.ask("events/poll", me.other, name="task.available")
    assert code(refused) == -32024 and "claim_task" in refused["error"]["message"]


@pytest.mark.parametrize("first", ["poll", "tick"])
def test_an_alarm_rings_once_through_a_poll_and_the_tick(me, timed, first) -> None:
    ok(me.subscribe("clock.due"))
    start, others = me.poll("clock.due"), me.poll("clock.due", me.other)
    at = datetime.fromtimestamp(timed.now + 600, UTC).strftime("%Y-%m-%dT%H:%M")
    alarm = tool(me, me.token, "set_alarm", note="Stretch", zone="UTC", when=at)["alarm_id"]
    assert me.poll("clock.due", cursor=start["cursor"])["events"] == []
    timed.advance(661)
    if first == "tick":
        me.events.runner.tick()
        assert me.receiver.ids() == [alarm]
    [event] = me.poll("clock.due", cursor=start["cursor"])["events"]
    for _ in range(2):
        me.events.runner.tick()
        assert me.poll("clock.due", cursor=start["cursor"])["events"] == [event]
    assert event["data"]["id"] == alarm and me.receiver.ids() == [alarm]
    assert "Stretch" not in json.dumps(me.receiver.got)
    # It is the alarm of the one that set it.
    assert me.poll("clock.due", me.other, cursor=others["cursor"])["events"] == []


def test_an_alarm_of_an_app_that_was_disconnected_rings_for_nobody(me, timed) -> None:
    ok(me.subscribe("clock.due"))
    at = datetime.fromtimestamp(timed.now + 600, UTC).strftime("%Y-%m-%dT%H:%M")
    tool(me, me.token, "set_alarm", note="Stretch", zone="UTC", when=at)
    before = len(me.receiver.sent)
    me.oauth.revoke(me.grant, OWNER_EMAIL)
    timed.advance(661)
    me.events.runner.tick()
    assert len(me.receiver.sent) == before

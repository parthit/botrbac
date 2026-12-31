"""One account that uses everything: each service connected, two assistants, another person
to share with, a terminal, a key, messages, a plan. For the suites that ask one question of
the whole app (test_when_things_break.py), so that a new page or tool is asked it too.

`World.fail` makes one service fail from then on.
"""

import dataclasses
import json
import re
from collections.abc import Callable, Iterator
from typing import Any

import httpx
from starlette.applications import Starlette
from starlette.routing import Mount, Route
from starlette.testclient import TestClient

from botrbac_server.policy import FEATURES
from botrbac_server.server import build_app
from botrbac_server.store import KEY_PREFIX, MemoryStore
from tests import (
    test_gmail,
    test_google_calendar,
    test_keys,
    test_mcp_oauth,
    test_notion,
    test_onedrive,
    test_outlook,
    test_twitter,
)
from tests.conftest import EVE, OWNER_EMAIL, FakeOAuth, build_world, make_settings
from tests.dash import client, csrf, login
from tests.terminal_helpers import connect_terminal

SERVICES = (
    "drive",
    "notion",
    "onedrive",
    "twitter",
    "gmail",
    "outlook_calendar",
    "outlook",
    "google_calendar",
    "keys",
)


# One of two parameters is needed, which a schema does not say.
ALSO = {
    "get_thread": ["thread_id"], "reply": ["msg_id"], "list_attachments": ["thread_id"],
    "upload_file": ["content_text"], "update_file_content": ["content"],
    "send_file": ["content_text"], "change_plan": ["add_steps"], "vault_save": ["value"],
    "set_alarm": ["every_minutes"], "update_task": ["renew"],
}  # fmt: skip


class Failing:
    """Passes every call on, until there is a fault to raise."""

    def __init__(
        self,
        inner: Any,
        fault: Callable[[], Exception | None],
        after: list[Callable[[str], None]],
    ) -> None:
        self._inner, self._fault, self._after = inner, fault, after

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._inner, name)
        if not callable(value) or name in ("close", "as_user"):
            return value

        def call(*args: Any, **kwargs: Any) -> Any:
            if (exc := self._fault()) is not None:
                raise exc
            answer = value(*args, **kwargs)
            for look in self._after:
                look(name)
            return answer

        return call


@dataclasses.dataclass
class World:
    app: Starlette
    store: MemoryStore
    owner: TestClient
    eve: TestClient
    token: str  # the owner's assistant, allowed everything
    eve_token: str
    other_token: str
    ids: dict[str, str]
    faults: dict[str, Exception]
    cookies: dict[str, str] = dataclasses.field(default_factory=dict)
    fakes: dict[str, Any] = dataclasses.field(default_factory=dict)  # what each service holds
    signs_in: dict[str, Any] = dataclasses.field(default_factory=dict)  # each one's OAuth
    sent: list[tuple[str, str]] = dataclasses.field(default_factory=list)  # (service, token)
    # Told the name of each call a service has just answered.
    after: list[Callable[[str], None]] = dataclasses.field(default_factory=list)

    def page(self, path: str, method: str = "GET", **given: Any) -> httpx.Response:
        """`path` as the owner opens it, signed in whatever page was opened before."""
        self.owner.cookies.clear()
        self.owner.cookies.update(self.cookies)
        return self.owner.request(method, path, **given)

    def call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        return test_mcp_oauth.call_tool(self.owner, self.token, tool, **arguments)

    def other(self, tool: str, **arguments: Any) -> dict[str, Any]:
        """As the owner's other assistant, paired with the first."""
        return test_mcp_oauth.call_tool(self.owner, self.other_token, tool, **arguments)

    def eve_call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        return test_mcp_oauth.call_tool(self.eve, self.eve_token, tool, **arguments)

    def tools(self) -> list[dict[str, Any]]:
        r = self.owner.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers=test_mcp_oauth.bearer(self.token),
        )
        assert r.status_code == 200, r.text
        return r.json()["result"]["tools"]

    def fail(self, service: str, exc: Exception | None) -> None:
        self.faults.pop(service, None)
        if exc is not None:
            self.faults[service] = exc

    def arguments(self, tool: dict[str, Any]) -> dict[str, Any]:
        """Arguments that make sense for a tool, from the names of its parameters."""
        name = tool["name"]
        service = next((s for s in SERVICES if name.startswith(s)), "drive")
        schema = tool["inputSchema"]
        needed = [*schema.get("required", []), *ALSO.get(name, ())]
        given = {}
        for param in needed:
            kind = schema["properties"][param].get("type")
            plain = {"integer": 1, "number": 1, "array": ["a1"], "boolean": True}.get(kind, "a1")
            given[param] = self.ids.get(
                f"{name}:{param}", self.ids.get(f"{service}:{param}", self.ids.get(param, plain))
            )
        return given


def _addresses(app: Starlette, ids: dict[str, str], method: str) -> list[str]:
    """Every address that takes `method`, with the ids it needs filled in."""

    def walk(routes: Any, prefix: str = "") -> Iterator[str]:
        for route in routes:
            if isinstance(route, Mount):
                yield from walk(route.app.routes, prefix + route.path)  # type: ignore[attr-defined]
            elif isinstance(route, Route) and method in (route.methods or ()):
                yield prefix + route.path

    return [
        re.sub(r"\{(\w+)(:\w+)?\}", lambda m: ids.get(m[1], "a1"), path)
        for path in walk(app.routes)
    ]


def takes_forms(app: Starlette, ids: dict[str, str]) -> list[str]:
    """Every address a page's form can post to."""
    return [p for p in _addresses(app, ids, "POST") if not re.match(r"/(mcp|api|oauth)\b", p)]


def pages(app: Starlette, ids: dict[str, str]) -> list[str]:
    """Every page the app answers."""
    found = _addresses(app, ids, "GET")
    tabs = (
        "drive", "notion", "onedrive", "twitter", "gmail", "google_calendar", "outlook",
        "outlook_calendar",
        "vault", "shared",
    )  # fmt: skip
    return list(
        dict.fromkeys(
            [
                *found,
                *(f"/files?tab={t}" for t in tabs),
                "/sharing?tab=people",
                "/sharing?tab=assistants",
                "/browse?folder=proj",
            ]
        )
    )


def _found(result: dict[str, Any], *names: str) -> str:
    """The first of `names` in a tool's answer, which must be a good one."""
    assert not result.get("isError"), result
    text = json.dumps(result["structuredContent"])
    for name in names:
        if found := re.search(rf'"{name}": "([^"]+)"', text):
            return found[1]
    raise AssertionError(f"no {names} in {text[:300]}")


def build(store: MemoryStore, **settings: Any) -> World:
    faults: dict[str, Exception] = {}
    sent: list[tuple[str, str]] = []
    after: list[Callable[[str], None]] = []
    drive, notion, onedrive = build_world(), test_notion.FakeNotion(), test_onedrive.FakeOneDrive()
    cal = test_google_calendar.FakeCalendars()
    x, g, oauth = test_twitter.FakeTwitter(), test_gmail.FakeGmail(), FakeOAuth()
    notion_oauth = test_notion.FakeNotionOAuth()
    notion_oauth.world = notion
    o = test_outlook.FakeOutlook()
    signs_in = {
        "notion": notion_oauth,
        "onedrive": test_onedrive.FakeOneDriveOAuth(onedrive),
        "twitter": test_twitter.FakeTwitterOAuth(x),
        "gmail": test_gmail.FakeGmailOAuth(g),
        "google_calendar": test_google_calendar.FakeCalendarOAuth(cal),
        "outlook": test_outlook.FakeOutlookOAuth(o),
    }

    def over(service: str, make: Callable[[str], Any]) -> Callable[[str], Any]:
        def asked(token: str) -> Any:
            sent.append((service, token))
            return Failing(make(token), lambda: faults.get(service), after)

        return asked

    app = build_app(
        make_settings(
            **{
                "root_folder_id": None,
                "google_oauth_refresh_token": None,
                "allowlist_cache_ttl": 0,
                "keys_enabled": True,
                "notion_allow_create": True,
                "twitter_allow_post": True,
                "twitter_allow_engage": True,
                "mcp_rate_limit": 100_000,
                "dashboard_rate_limit": 100_000,
                **settings,
            }
        ),
        store=store,
        owner_drive_factory=over("drive", lambda token: drive.as_user(token.removeprefix("rt-"))),
        bot_drive_factory=over("drive", lambda token: drive.as_user(token.removeprefix("rt-"))),
        oauth=oauth,
        notion_api_factory=over("notion", notion.factory),
        notion_oauth=notion_oauth,
        onedrive_api_factory=over("onedrive", onedrive.factory),
        onedrive_oauth=signs_in["onedrive"],
        twitter_api_factory=over("twitter", x.factory),
        twitter_oauth=signs_in["twitter"],
        gmail_api_factory=over("gmail", g.factory),
        gmail_oauth=signs_in["gmail"],
        google_calendar_api_factory=over("google_calendar", cal.factory),
        google_calendar_oauth=signs_in["google_calendar"],
        outlook_api_factory=over("outlook", o.factory),
        outlook_oauth=signs_in["outlook"],
        keys_lookup=lambda host: test_keys.PUBLIC,
        keys_sender=test_keys.FakeApi(),
    )
    owner, eve = client(app), client(app)
    login(owner)
    login(eve, "eve-code")
    test_notion.connect_notion(owner)
    test_notion.allow(owner, test_notion.TOP)
    test_onedrive.connect(owner)
    test_onedrive.allow(owner, test_onedrive.SCHOOL)
    test_twitter.connect(owner)
    test_twitter.allow(owner, "@bob")
    test_gmail.connect(owner)
    test_gmail.allow(owner, f"label:{test_gmail.ASSISTANT}")
    test_google_calendar.connect(owner, events=True)
    test_google_calendar.allow(owner, test_google_calendar.MAIN)
    test_outlook.connect(owner, "outlook", write=True)
    test_outlook.allow(owner, test_outlook.ASSISTANT)
    test_outlook.connect(owner, "outlook_calendar", write=True)
    test_outlook.allow(owner, test_outlook.MAIN, "outlook_calendar")
    for item in ("proj", "loose-doc"):
        owner.post("/grant", data={"csrf": csrf(owner), "file_id": item})
    key_id = test_keys.add_key(owner)
    everything = {
        "role": "admin",
        "features_shown": ",".join(FEATURES),
        **{f"feature_{name}": "on" for name in FEATURES},
    }
    _, first = test_mcp_oauth.connect(owner, name="Grok Bot", **everything)
    _, second = test_mcp_oauth.connect(owner, name="Claude", **everything)
    _, eves = test_mcp_oauth.connect(eve, name="Grok Eve", role="editor")
    connect_terminal(owner)
    world = World(
        app,
        store,
        owner,
        eve,
        first["access_token"],
        eves["access_token"],
        second["access_token"],
        {},
        faults,
        signs_in=signs_in,
        sent=sent,
        after=after,
    )

    def pair(a: Callable[..., Any], b: Callable[..., Any], also: str) -> str:
        made = a("request_link", new_invite=True)["structuredContent"]
        b("request_link", invite_code=made["invite_code"])
        for person in {OWNER_EMAIL, also}:
            app.state.mailbox.decide(person, made["link_id"], "approve")
        return str(made["link_id"])

    link = pair(world.call, world.other, OWNER_EMAIL)
    pair(world.call, world.eve_call, EVE)
    owner.post("/sharing/add", data={"csrf": csrf(owner), "file_id": "proj"})
    message = world.other(
        "send_message", link_id=link, body="hello", kind="request", subject="Read this"
    )
    msg_id = _found(message, "msg_id", "message_id")
    thread = _found(message, "thread_id")
    world.call("write_board", link_id=link, key="plan", text="us")
    plan = world.call(
        "start_plan", link_id=link, title="Trip", steps=[{"title": "Book", "owner": "me"}]
    )
    asked = world.call("request_access", description="payroll", reason="tax", file_id="priv-secret")
    upload = world.call(
        "start_upload", name="a.txt", mime_type="text/plain", size=3, sha256="0" * 64
    )
    # One task for each tool that ends one or changes who holds it: each is called once.
    tasks: dict[str, Any] = {}
    for tool in ("claim_task", "cancel_task", "update_task", "finish_task", "release_task"):
        tasks[f"{tool}:task_id"] = one = _found(
            world.call("add_task", title="Book a table"), "task_id"
        )
        if tool not in ("claim_task", "cancel_task"):
            tasks[f"{tool}:claim"] = _found(world.call("claim_task", task_id=one), "claim")
    alarm = {"note": "Look again", "zone": "UTC", "every_minutes": 60}
    rings = world.call("set_alarm", **alarm)
    watch = world.call("watch_item", service="drive", item="proj-notes")
    # Work from the other assistant, one for each tool that changes one.
    handed: dict[str, Any] = {}
    for tool in ("get_handoff", "edit_handoff_file", "message_handoff", "return_handoff"):
        given = world.other(
            "create_handoff",
            to="Grok Bot",
            title="Tidy the list",
            brief="Put it in order.",
            files=[{"id": "proj-notes", "may": "edit"}],
        )
        handed[f"{tool}:handoff_id"] = one = _found(given, "handoff_id", "id")
        world.call("get_handoff", handoff_id=one)  # which starts the work
    handed["handoff_id"] = handed["get_handoff:handoff_id"]
    world.cookies = dict(owner.cookies)
    world.fakes = {
        "drive": drive, "notion": notion, "onedrive": onedrive, "twitter": x, "gmail": g,
        "google_calendar": cal,
        "outlook": o,
    }  # fmt: skip
    world.ids |= tasks | handed | {f"set_alarm:{param}": given for param, given in alarm.items()}
    world.ids |= {
        "alarm_id": _found(rings, "alarm_id"), "watch_id": _found(watch, "watch_id"),
        "watch_item:service": "drive", "watch_item:item": "proj-deep-doc",
        "create_handoff:to": "Claude", "brief": "Put it in order.", "summary": "Done.",
        "message_handoff:kind": "status",
        "link_id": link, "msg_id": msg_id, "message_id": msg_id, "thread_id": thread,
        "plan_id": _found(plan, "plan_id"), "request_id": _found(asked, "request_id"),
        "rid": _found(asked, "request_id"), "upload_id": _found(upload, "upload_id"),
        "key_id": key_id, "key": "plan", "file_id": "proj-notes", "owner": EVE, "to": EVE,
        "content_text": "x", "value": "x", "method": "GET", "path": "/customers",
        "export_file:file_id": "proj-deep-doc", "save_export:file_id": "proj-deep-doc",
        "trash_file:file_id": "loose-doc", "rename_file:file_id": "loose-doc",
        "mark_read:msg_ids": [msg_id], "status": "done", "update_step:step": 1,
        "start_plan:steps": [{"title": "Book", "owner": "me"}], "sha256": "0" * 64,
        "change_plan:add_steps": [{"title": "Pack", "owner": "me"}],
        "gmail_create_draft:to": ["a@example.com"], "twitter:source": "@bob",
        "notion:parent_page_id": test_notion.TOP, "notion:page_id": test_notion.TOP,
        "notion:parent_id": test_notion.TOP, "onedrive:file_id": test_onedrive.ESSAY,
        "gmail:message_id": "m1", "gmail:thread_id": "t1", "twitter:post_id": "1",
        "google_calendar:calendar_id": test_google_calendar.MAIN,
        "google_calendar:event_id": "e1",
        "google_calendar:start": test_google_calendar.day(0),
        "google_calendar:end": test_google_calendar.day(1),
        "outlook:message_id": "m1", "outlook:thread_id": "t1",
        "outlook_create_draft:to": ["a@example.com"],
        "outlook_calendar:calendar_id": test_outlook.MAIN, "outlook_calendar:event_id": "e1",
        "outlook_calendar:start": "2027-01-01", "outlook_calendar:end": "2027-01-02",
        "query": "notes", "name": "new.txt", "new_name": "newer.txt", "content": "x",
        "mime_type": "text/plain", "text": "hi", "body": "hi", "title": "New",
    }  # fmt: skip
    return world


__all__ = ["KEY_PREFIX", "SERVICES", "World", "build", "pages"]

"""What an assistant is shown and told: which tools are listed for what this person has set
up, how much there is to read, and the words, hints and errors a tool comes with.

Listing is about size. Permission is tested in test_policy.py and must not depend on it:
the tests here call hidden tools and compare."""

import ast
import json
import re
from pathlib import Path

import pytest

from botrbac_server import policy
from botrbac_server.bridge import as_assistant
from botrbac_server.external import acting_as
from botrbac_server.gmail.client import SCOPES as GMAIL_SCOPES
from botrbac_server.google_calendar.client import SCOPES as CALENDAR_SCOPES
from botrbac_server.pages.common import ROLE_LABELS
from botrbac_server.policy import (
    BOARD_TOOLS,
    CHECKOUT_TOOLS,
    ERROR_ACTIONS,
    GMAIL_TOOLS,
    GOOGLE_CALENDAR_TOOLS,
    GUEST_TOOLS,
    KEYS_TOOLS,
    LEVEL_NAMES,
    NOTION_TOOLS,
    ONEDRIVE_TOOLS,
    OUTLOOK_CALENDAR_TOOLS,
    OUTLOOK_TOOLS,
    PLAN_TOOLS,
    TWITTER_TOOLS,
    VAULT_TOOLS,
    WAKEUP_TOOLS,
    complete_error,
)
from botrbac_server.server import build_app
from botrbac_server.tool_families import DRIVE, FOLDED, as_called
from botrbac_server.tool_families import FAMILIES as SAME_JOB
from botrbac_server.tool_listing import (
    FEATURES,
    PAIRING_TOOLS,
    RECEIVED_TOOLS,
    TEAMWORK_TOOLS,
    ToolListing,
)
from tests.conftest import OWNER_EMAIL, make_settings
from tests.dash import client, login, post
from tests.mail import SENDER, cross_pair, self_pair
from tests.test_keys import PUBLIC, add_key
from tests.test_mcp_oauth import INIT, LIST, bearer, call_tool, connect, tool_names
from tests.test_role_mailbox import role_connect, save_role, tools_at

MAILBOX = next(f for f in FEATURES if f.key == "mailbox").tools
PEOPLE = next(f for f in FEATURES if f.key == "people").tools
# The attachment tools have switches of their own, off to start.
ATTACHMENTS = {"list_attachments", "get_attachment"}


def ticked(*parts: str) -> dict[str, str]:
    return {"features_shown": ",".join(parts), **{f"feature_{part}": "on" for part in parts}}


# Every switch the consent page and an app's card had before "Plans, board and checkouts",
# but for acting on X.
MOST = (
    "mailbox",
    "shared",
    "x",
    "gmail",
    "gmail_drafts",
    "google_calendar",
    "google_calendar_events",
    "outlook",
    "outlook_drafts",
    "outlook_calendar",
    "outlook_calendar_events",
    "keys",
    "vault",
    "vault_save",
    "attachments_send",
    "attachments_read",
)
EVERY_SWITCH = ticked(*MOST)
TEAM = ticked(*MOST, "teamwork")


@pytest.fixture
def full_app(world, memstore, oauth):
    """A server that offers everything, for a person who has set up only Drive."""
    client_id = "11111111-2222-3333-4444-555555555555"
    settings = make_settings(
        root_folder_id=None,
        allowlist_cache_ttl=0,
        keys_enabled=True,
        notion_allow_create=True,
        twitter_allow_post=True,
        twitter_allow_engage=True,
        **{
            f"{name}_oauth_client_{part}": value
            for name in ("notion", "onedrive", "twitter", "gmail", "google_calendar", "outlook")
            for part, value in (("id", client_id), ("secret", "a-real~secret-value"))
        },
    )
    return build_app(
        settings,
        world.as_user(OWNER_EMAIL),
        store=memstore,
        owner_drive_factory=lambda _token: world.as_user(OWNER_EMAIL),
        oauth=oauth,
        keys_lookup=lambda host: PUBLIC,
    )


@pytest.fixture
def c(full_app):
    browser = client(full_app)
    assert login(browser).status_code == 303
    return browser


def app_token(c, role: str = "admin", **switches) -> str:
    return connect(c, role=role, **(switches or EVERY_SWITCH))[1]["access_token"]


def listing(c, token: str) -> tuple[list[dict], int]:
    r = c.post("/mcp", json=LIST, headers=bearer(token))
    assert r.status_code == 200, r.text
    return r.json()["result"]["tools"], len(r.content)


def told(c, token: str) -> str:
    r = c.post("/mcp", json=INIT, headers=bearer(token))
    assert r.status_code == 200, r.text
    return r.json()["result"]["instructions"]


def connect_service(app, service: str) -> None:
    vault = app.state.dashboard.vault
    with acting_as(OWNER_EMAIL):
        if service == "notion":
            vault.set_notion("t", None, OWNER_EMAIL)
        elif service == "gmail":
            vault.set_gmail("t", "r", OWNER_EMAIL, 4e9, " ".join(GMAIL_SCOPES))
        elif service == "google_calendar":
            vault.set_google_calendar("t", "r", OWNER_EMAIL, 4e9, " ".join(CALENDAR_SCOPES))
        elif service in ("outlook", "outlook_calendar"):
            scope = {"outlook": "mail.read", "outlook_calendar": "calendars.read"}[service]
            vault.set_outlook(service, "t", "r", OWNER_EMAIL, 4e9, "ms", OWNER_EMAIL, scope)
        else:
            getattr(vault, f"set_{service}")("t", "r", OWNER_EMAIL, 4e9)


def everything_on(app, c) -> None:
    for service in (
        "notion",
        "onedrive",
        "twitter",
        "gmail",
        "google_calendar",
        "outlook",
        "outlook_calendar",
    ):
        connect_service(app, service)
    add_key(c)
    self_pair(app.state.mailbox)
    cross_pair(app.state.mailbox)


# ---- how much an assistant reads --------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "most", "most_bytes"),
    [("viewer", 11, 7_300), ("editor", 21, 13_800), ("admin", 22, 14_200)],
)
def test_with_only_drive_set_up_the_list_is_short(c, role, most, most_bytes) -> None:
    # Every service is offered here, none is connected: over 50 and 75 tools, 53 and 76 KB,
    # before the list followed what is set up. An app has its first consent's switches.
    token = connect(c, role=role)[1]["access_token"]
    tools, size = listing(c, token)
    assert len(tools) <= most and size <= most_bytes, (len(tools), size)
    # A new tool that needs nothing but Drive raises these; say so in the commit.
    assert len(told(c, token)) <= 1_300


# A new tool changes the count on purpose, and may raise the bytes by about its own size.
# 65, 93 and 94 tools (51, 74 and 74 KB) before the services shared one set of file tools.
@pytest.mark.parametrize(
    ("role", "count", "most_bytes"),
    [("viewer", 53, 37_700), ("editor", 73, 55_100), ("admin", 74, 55_500)],
)
def test_the_whole_list_has_a_budget(full_app, c, role, count, most_bytes) -> None:
    everything_on(full_app, c)
    tools, size = listing(c, app_token(c, role))
    assert len(tools) == count, f"{role} sees {len(tools)} tools with everything on"
    assert size <= most_bytes, f"{role}: {size} bytes"


@pytest.mark.parametrize(
    ("role", "count", "most_bytes"),
    [("viewer", 65, 46_500), ("editor", 90, 66_600), ("admin", 91, 67_100)],
)
def test_every_box_ticked_has_a_budget_too(full_app, c, role, count, most_bytes) -> None:
    """Acting on X, plans, the board, checkouts and wake-ups as well: the most there is."""
    everything_on(full_app, c)
    tools, size = listing(c, app_token(c, role, **ticked(*MOST, "x_write", "teamwork")))
    assert len(tools) == count and size <= most_bytes, (len(tools), size)


# ---- what is listed follows what is set up ----------------------------------------------


def test_with_nothing_set_up_only_the_way_to_pair_is_listed(c) -> None:
    names = tool_names(c, app_token(c))
    assert names >= PAIRING_TOOLS | VAULT_TOOLS | {"read_file", "trash_file", "start_upload"}
    for feature in FEATURES:
        if feature.key != "vault":
            assert not names & feature.tools, feature.key


@pytest.mark.parametrize(
    ("service", "tools", "says"),
    [
        ("notion", NOTION_TOOLS, "Notion:"),
        ("onedrive", ONEDRIVE_TOOLS, "OneDrive:"),
        ("twitter", TWITTER_TOOLS, "X:"),
        ("gmail", GMAIL_TOOLS, "Gmail:"),
        ("google_calendar", GOOGLE_CALENDAR_TOOLS, "Google Calendar:"),
        ("outlook", OUTLOOK_TOOLS, "Outlook"),
        ("outlook_calendar", OUTLOOK_CALENDAR_TOOLS, "Outlook"),
    ],
)
def test_connecting_a_service_lists_its_tools(full_app, c, service, tools, says) -> None:
    token = app_token(c)
    before = tool_names(c, token)
    assert not before & tools and f" {says}" not in told(c, token)
    connect_service(full_app, service)
    after = tool_names(c, token)
    assert tools <= after and f" {says}" in told(c, token)
    family = {"twitter": "twitter_"}.get(service, f"{service}_")
    assert all(name.startswith(family) for name in after - before)


def test_a_saved_api_key_lists_the_keys_tools(c) -> None:
    token = app_token(c)
    assert not tool_names(c, token) & KEYS_TOOLS and "keys_list" not in told(c, token)
    add_key(c)
    assert tool_names(c, token) >= KEYS_TOOLS and "keys_list" in told(c, token)


def test_an_approved_pair_of_your_own_assistants_lists_the_mailbox(full_app, c) -> None:
    token = app_token(c)
    link_id = self_pair(full_app.state.mailbox, approve=False)
    assert not tool_names(c, token) & MAILBOX  # waiting for the person is not on
    assert "Mailbox (" not in told(c, token)
    full_app.state.mailbox.decide(OWNER_EMAIL, link_id, "approve")
    names = tool_names(c, token)
    assert names >= MAILBOX and not names & (PEOPLE | TEAMWORK_TOOLS)
    assert "Mailbox (" in told(c, token) and "Shared with me" not in told(c, token)
    # A pairing that ended takes them away again.
    full_app.state.mailbox.revoke(OWNER_EMAIL, link_id)
    assert not tool_names(c, token) & MAILBOX


def test_an_approved_pair_with_a_person_lists_sharing_not_mail(full_app, c) -> None:
    token = app_token(c)
    cross_pair(full_app.state.mailbox)
    names = tool_names(c, token)
    assert names >= PEOPLE | RECEIVED_TOOLS | GUEST_TOOLS and not names & MAILBOX
    assert "Shared with me" in told(c, token) and "Mailbox (" not in told(c, token)


def test_a_file_already_sent_stays_reachable_without_a_pairing(full_app, c, monkeypatch) -> None:
    token = app_token(c)
    monkeypatch.setattr(full_app.state.drops, "received", lambda limit=None: [{"id": "d"}])
    names = tool_names(c, token)
    assert names >= RECEIVED_TOOLS and not names & PEOPLE


def test_a_named_role_gets_mail_tools_once_its_own_app_is_paired(full_app, c) -> None:
    assert post(c, "/grant", file_id="proj").status_code == 303
    save_role(c, "Reader", "proj")
    token = role_connect(c, "reader")[1]["access_token"]
    names = tools_at(c, "reader", token)
    assert "read_file" in names and names >= PAIRING_TOOLS and "send_message" not in names
    # A pairing of two other apps is not the role's.
    self_pair(full_app.state.mailbox)
    assert "send_message" not in tools_at(c, "reader", token)


# ---- listing is not permission ----------------------------------------------------------


def test_a_tool_that_is_not_listed_answers_as_if_it_were(c, monkeypatch) -> None:
    token = app_token(c)
    calls = {
        "notion_search": {"query": "x"},
        "onedrive_list_folder": {},
        "gmail_search": {"query": "x"},
        "keys_list": {},
        "check_messages": {},
        "list_shared_with_me": {},
        "send_message": {"link_id": "lnk_x", "body": "x"},
    }
    hidden = tool_names(c, token)
    assert not hidden & set(calls)
    unlisted = {name: call_tool(c, token, name, **args) for name, args in calls.items()}
    monkeypatch.setattr(ToolListing, "missing", lambda self, principal, registered: frozenset())
    assert set(calls) <= tool_names(c, token)
    assert {n: call_tool(c, token, n, **a) for n, a in calls.items()} == unlisted
    assert unlisted["notion_search"]["structuredContent"]["action"] == "reauthorize"
    assert not unlisted["check_messages"].get("isError")


def test_the_list_never_adds_what_the_level_does_not_allow(full_app, c) -> None:
    everything_on(full_app, c)
    names = tool_names(c, app_token(c, "viewer"))
    assert not names & {"trash_file", "create_doc", "onedrive_upload_file", "gmail_create_draft"}
    quiet = app_token(c, "admin", features_shown="mailbox,shared,twitter,gmail,keys,vault")
    names = tool_names(c, quiet)
    assert not names & (MAILBOX | GUEST_TOOLS | GMAIL_TOOLS | KEYS_TOOLS | VAULT_TOOLS)


def test_a_store_error_lists_everything_the_level_allows(full_app, c, monkeypatch) -> None:
    token = app_token(c)

    def down(self, principal, asked):
        raise ConnectionError("store unavailable")

    monkeypatch.setattr(ToolListing, "_present", down)
    names = tool_names(c, token)
    assert names >= MAILBOX | TEAMWORK_TOOLS | PEOPLE | NOTION_TOOLS | ONEDRIVE_TOOLS | GMAIL_TOOLS
    assert "Mailbox (" in told(c, token)


def test_calling_a_tool_does_not_read_what_is_set_up(c, monkeypatch) -> None:
    token = app_token(c)

    def asked(self, principal, registered):
        raise AssertionError("read what is set up for a call")

    monkeypatch.setattr(ToolListing, "missing", asked)
    assert call_tool(c, token, "check_messages").get("isError") is not True


def test_one_persons_setup_does_not_show_in_another_request(full_app, c) -> None:
    connect_service(full_app, "notion")
    with_notion = app_token(c)
    without = app_token(c, features_shown="mailbox")
    for _ in range(2):
        assert "Notion:" in told(c, with_notion)
        assert "Mailbox (" not in told(c, without)


# ---- one tool for the same job on several services --------------------------------------


def by_name(c, token: str) -> dict[str, dict]:
    return {t["name"]: t for t in listing(c, token)[0]}


def test_a_service_is_an_option_of_the_drive_tool_not_a_second_tool(full_app, c) -> None:
    token = app_token(c)
    assert "service" not in by_name(c, token)["read_file"]["inputSchema"]["properties"]
    everything_on(full_app, c)
    tools = by_name(c, token)
    assert not set(tools) & set(FOLDED)
    for name, variants in SAME_JOB.items():
        args = tools[name]["inputSchema"]["properties"]
        assert set(args["service"]["enum"]) == {DRIVE, *variants}, name
        for variant in variants.values():
            assert all(ours in args for ours in variant.renames), name
    assert tools["read_file"]["title"] == "Files: read a file as text"
    assert "OneDrive" in tools["read_file"]["description"]
    # It says what the most far-reaching of them can do.
    assert tools["create_doc"]["annotations"]["openWorldHint"] is True
    assert tools["read_file"]["annotations"]["readOnlyHint"] is True


def test_only_the_services_a_connection_has_are_offered(full_app, c) -> None:
    connect_service(full_app, "onedrive")
    token = app_token(c)
    args = by_name(c, token)["read_file"]["inputSchema"]["properties"]
    assert args["service"]["enum"] == ["google_drive", "onedrive"] and "owner" not in args
    cross_pair(full_app.state.mailbox)
    args = by_name(c, token)["read_file"]["inputSchema"]["properties"]
    assert args["service"]["enum"] == ["google_drive", "onedrive", "shared", "received"]
    assert "owner" in args
    quiet = app_token(c, features_shown="shared")  # Shared with me off for this app
    args = by_name(c, quiet)["read_file"]["inputSchema"]["properties"]
    assert args["service"]["enum"] == ["google_drive", "onedrive"]


# What each tool behind another needs, by the listed tool's names for it.
FAMILY_ARGS = {
    "search_files": {"query": "x"},
    "list_folder": {"folder_id": "x"},
    "read_file": {"file_id": "x"},
    "download_file": {"file_id": "x"},
    "create_folder": {"name": "x", "parent_id": "x"},
    "create_doc": {"title": "x", "parent_id": "x"},
    "upload_file": {"name": "x.txt", "mime_type": "text/plain", "content_text": "x"},
    "update_file_content": {"file_id": "x", "content": "x"},
    "rename_file": {"file_id": "x", "new_name": "y"},
    "start_upload": {"name": "x.txt", "mime_type": "text/plain", "size": 1, "sha256": "0" * 64},
}


@pytest.mark.parametrize(
    ("listed", "service"), [(name, s) for name, variants in SAME_JOB.items() for s in variants]
)
def test_a_service_is_checked_as_the_tool_behind_it(c, monkeypatch, listed, service) -> None:
    """Each goes through that tool's own check, under its own name: refused for the level,
    the app's switch and a named role exactly as a call by the old name is."""
    variant = SAME_JOB[listed][service]
    args = {**FAMILY_ARGS[listed], "service": service}
    if service == "shared":
        args["owner"] = "eve@example.com"
    old = {variant.renames.get(k, k): v for k, v in args.items() if k != "service"}
    if service == "onedrive":
        old.pop("mime_type", None)  # the listed tool requires it; OneDrive's does not have it
    rows: list[dict] = []
    monkeypatch.setattr(policy, "audit", lambda **row: rows.append(row))
    tokens = [app_token(c, "viewer"), app_token(c, "admin")]
    tokens.append(app_token(c, "admin", features_shown="shared"))
    for token in tokens:
        rows.clear()
        new_way = call_tool(c, token, listed, **args)
        old_way = call_tool(c, token, variant.tool, **old)
        assert [row["tool"] for row in rows] == [variant.tool] * 2
        assert rows[0] == rows[1]
        # The same refusal, in the words of the tool each call named.
        body = old_way["structuredContent"]
        said = as_called(body["message"], variant.tool, listed)
        assert new_way["structuredContent"] == {**body, "message": said}
        assert variant.tool not in json.dumps(new_way)
    if variant.tool in policy.GUEST_TOOLS | policy.GUEST_WRITE_TOOLS | RECEIVED_TOOLS:
        assert rows[0]["decision"] == "deny" and "switched off" in rows[0]["reason"]


def test_a_service_that_does_not_fit_is_said_plainly(full_app, c) -> None:
    token = app_token(c)

    def said(tool: str, **args) -> str:
        body = call_tool(c, token, tool, **args)["structuredContent"]
        assert (body["error"], body["action"]) == ("invalid_input", "fix_arguments")
        return body["message"]

    assert "service must be one of: google_drive, onedrive, shared, received" in said(
        "read_file", file_id="x", service="dropbox"
    )
    assert "one of: google_drive, shared." in said("create_doc", title="x", service="onedrive")
    assert 'read_file with service "shared" needs owner.' in said(
        "read_file", file_id="x", service="shared"
    )
    assert 'read_file with service "received" needs file_id.' in said(
        "read_file", service="received"
    )
    assert 'owner goes with service "shared"' in said(
        "read_file", file_id="x", service="onedrive", owner="eve@example.com"
    )
    assert "needs owner" in said(
        "start_upload", name="x", mime_type="text/plain", size=1, sha256="0", service="shared"
    )


def test_an_argument_a_tool_does_not_take_is_refused_not_ignored(full_app, c, monkeypatch) -> None:
    rows: list[dict] = []
    monkeypatch.setattr(policy, "audit", lambda **row: rows.append(row))
    token = app_token(c)

    def said(tool: str, **args) -> str:
        rows.clear()
        out = call_tool(c, token, tool, **args)
        body = out["structuredContent"]
        assert (body["error"], body["action"]) == ("invalid_input", "fix_arguments")
        # On Activity, with nothing of what was sent.
        assert [(r["decision"], r["reason"]) for r in rows] == [("error", "invalid_input")]
        assert "private" not in json.dumps([out, rows])
        return body["message"]

    # Once ignored: the assistant asked for OneDrive and got the Drive file.
    text = said("get_metadata", file_id="private", service="onedrive", owner="private@x.example")
    assert "get_metadata does not take service or owner. It takes: file_id." in text
    assert "does not take service." in said("trash_file", file_id="private", service="shared")
    # A name the caller made up is not repeated either.
    text = said("read_file", file_id="x", private_words="private")
    assert "read_file does not take some of the arguments it was sent." in text
    # One the listed tool has, but not for this service.
    text = said("read_file", file_id="private", service="received", offset=9)
    assert 'read_file with service "received" does not take offset.' in text
    assert "does not take content_base64" in said(
        "update_file_content", file_id="private", content_base64="private"
    )
    # Refusals of the other checks before a tool runs are on Activity too.
    said("read_file", file_id="private", service="private")
    said("read_file")
    assert rows[0]["tool"] == "read_file" and rows[0]["app"]


def test_arguments_filled_in_with_nothing_are_left_out(full_app, c) -> None:
    """Some clients send every argument of the list, at null or at its default."""
    token = app_token(c)
    for nothing in (None, ""):
        out = call_tool(c, token, "read_file", file_id="x", service=nothing, owner=nothing)
        assert out["structuredContent"]["error"] == "access_required"
    args = {"file_id": "x", "service": "received", "offset": 0, "max_chars": None, "owner": None}
    assert call_tool(c, token, "read_file", **args)["structuredContent"]["error"] == "not_found"


def test_a_refusal_names_the_tool_that_was_called(full_app, c) -> None:
    token = app_token(c)
    out = call_tool(c, token, "read_file", file_id="x", service="received")
    assert out["content"][0]["text"].startswith("Error executing tool read_file: {")
    out = call_tool(
        c,
        app_token(c, "viewer"),
        "upload_file",
        name="x",
        mime_type="text/plain",
        content_text="x",
        service="onedrive",
    )
    assert "'upload_file' (service onedrive) needs Read and edit access" in str(out)
    # Called by its own name, it keeps that name.
    out = call_tool(c, token, "read_drop", drop_id="x")
    assert out["content"][0]["text"].startswith("Error executing tool read_drop: ")


def test_what_the_server_says_never_names_a_tool_that_is_not_listed(full_app, c) -> None:
    """In the list itself, the instructions, and every sentence in the source."""
    everything_on(full_app, c)
    token = app_token(c, **TEAM)
    unlisted = re.compile(r"\b(" + "|".join(FOLDED) + r")\b")
    assert not unlisted.search(json.dumps(listing(c, token)[0])) and not unlisted.search(
        told(c, token)
    )
    found = []
    for path in sorted(Path(policy.__file__).parent.rglob("*.py")):
        tree = ast.parse(path.read_text())
        # A docstring is for whoever reads the code; a tool's is in the list, seen above.
        docs = {
            id(node.body[0].value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
            and node.body
            and isinstance(node.body[0], ast.Expr)
        }
        found += [
            f"{path.name}:{node.lineno}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docs
            and " " in node.value
            and unlisted.search(node.value)
        ]
    assert not found, f"name the listed tool and its service instead: {found}"


def test_the_row_of_a_received_file_says_which_file(full_app, c, monkeypatch) -> None:
    rows: list[dict] = []
    monkeypatch.setattr(policy, "audit", lambda **row: rows.append(row))
    call_tool(c, app_token(c), "read_file", file_id="drop1", service="received")
    assert (rows[-1]["tool"], rows[-1]["drop_id"]) == ("read_drop", "drop1")


# ---- plans, the board, checkouts and wake-ups -------------------------------------------


def grant_of(app, c) -> str:
    return app.state.dashboard.mcp_oauth.list_grants(OWNER_EMAIL)[0].id


def write_note(app, link_id: str) -> None:
    with as_assistant(SENDER):
        app.state.mailbox.write_board(OWNER_EMAIL, "k", "t", link_id=link_id)


def test_close_work_is_listed_once_someone_uses_it(full_app, c) -> None:
    link_id = self_pair(full_app.state.mailbox)
    token = app_token(c)
    assert not tool_names(c, token) & TEAMWORK_TOOLS and "list_plans" not in told(c, token)
    # Not listed is not refused: this app is in no pair, which is all it is told.
    out = call_tool(c, token, "write_board", key="k", text="t", link_id=link_id)
    assert out["structuredContent"]["error"] == "not_found"
    write_note(full_app, link_id)
    names = tool_names(c, token)
    assert names >= BOARD_TOOLS and not names & (PLAN_TOOLS | CHECKOUT_TOOLS | WAKEUP_TOOLS)
    assert "read_board" in told(c, token)
    # It stays once the note is gone, for the person's other apps too.
    with as_assistant(SENDER):
        full_app.state.mailbox.erase_board(OWNER_EMAIL, "k", link_id=link_id)
    assert tool_names(c, app_token(c)) >= BOARD_TOOLS


def test_people_who_used_it_before_the_switch_keep_it(full_app, c, memstore) -> None:
    """A hold that was checked in left nothing but its row on Activity."""
    self_pair(full_app.state.mailbox)
    token = app_token(c)
    row = {"tool": "checkout", "decision": "allow", "reason": "ok"}
    memstore.lpush("sdm:activity:changes", json.dumps(row))
    memstore.lpush("sdm:activity:changes", json.dumps({**row, "tool": "start_plan"}))
    memstore.lpush(
        "sdm:activity:changes", json.dumps({**row, "tool": "write_board", "decision": "deny"})
    )
    names = tool_names(c, token)
    assert names >= CHECKOUT_TOOLS | PLAN_TOOLS and not names & BOARD_TOOLS
    memstore.delete("sdm:activity:changes")
    assert tool_names(c, token) == names


def test_a_wake_up_lists_its_tools_for_the_app_that_has_it(full_app, c) -> None:
    self_pair(full_app.state.mailbox)
    token = app_token(c)
    gid = grant_of(full_app, c)
    full_app.state.mailbox.store.set(f"bridge:hook:{OWNER_EMAIL}#{gid}", "{}")
    names = tool_names(c, token)
    assert names >= WAKEUP_TOOLS and not names & (PLAN_TOOLS | BOARD_TOOLS | CHECKOUT_TOOLS)
    assert not tool_names(c, app_token(c, client_name="Other")) & WAKEUP_TOOLS


def test_the_switch_lists_them_and_turns_them_off(full_app, c) -> None:
    self_pair(full_app.state.mailbox)
    token = app_token(c)
    gid = grant_of(full_app, c)
    parts = [*MOST, "teamwork"]
    assert 'value="on" checked> <span>Plans, board' not in c.get("/connections").text
    save = {"grant_id": gid, "features_shown": ",".join(parts)}
    on = {f"feature_{part}": "on" for part in parts}
    assert post(c, "/oauth/grants/features", **save, **on).status_code == 303
    assert tool_names(c, token) >= TEAMWORK_TOOLS
    assert 'name="feature_teamwork" value="on" checked' in c.get("/connections").text
    on.pop("feature_teamwork")
    assert post(c, "/oauth/grants/features", **save, **on).status_code == 303
    names = tool_names(c, token)
    assert not names & TEAMWORK_TOOLS and "send_message" in names
    for tool, args in {"list_plans": {}, "checkout": {"file_id": "x"}, "get_webhook": {}}.items():
        out = call_tool(c, token, tool, **args)["structuredContent"]
        assert out["error"] == "permission_denied" and "switched off" in out["message"], tool
    more = call_tool(c, token, "list_allowed")["structuredContent"]["more_features"]
    team = next(m for m in more if m["feature"] == "Plans, board and checkouts")
    assert team["status"] == "off_for_this_app" and "by name" not in team["how"]


def test_saving_another_change_does_not_turn_them_off(full_app, c) -> None:
    """The box of an app nobody was asked about: unticked until it is used, then ticked."""
    link_id = self_pair(full_app.state.mailbox)
    token = app_token(c)
    gid = grant_of(full_app, c)
    parts = [*MOST, "teamwork"]
    save = {"grant_id": gid, "features_shown": ",".join(parts)}
    on = {f"feature_{part}": "on" for part in MOST if part != "gmail"}
    assert post(c, "/oauth/grants/features", **save, **on).status_code == 303
    assert "gmail_search" not in tool_names(c, token)
    write_note(full_app, link_id)
    assert 'name="feature_teamwork" value="on" checked' in c.get("/connections").text
    # Now it showed ticked, so unticked means off.
    assert post(c, "/oauth/grants/features", **save, **on).status_code == 303
    out = call_tool(c, token, "read_board")["structuredContent"]
    assert out["error"] == "permission_denied"


def test_what_only_a_switch_allows_is_not_described_without_it(full_app, c) -> None:
    self_pair(full_app.state.mailbox)
    token = app_token(c, **ticked("mailbox"))
    args = by_name(c, token)["send_message"]["inputSchema"]["properties"]
    assert "attachments" not in args and "overflow" not in args and "body" in args
    more = call_tool(c, token, "list_allowed")["structuredContent"]["more_features"]
    assert any(m["feature"] == "Files on messages" for m in more)
    assert "attachments" in by_name(c, app_token(c))["send_message"]["inputSchema"]["properties"]


# ---- list_allowed says what is left out -------------------------------------------------


def test_list_allowed_names_what_could_be_turned_on(full_app, c) -> None:
    token = app_token(c, "viewer")
    out = call_tool(c, token, "list_allowed")["structuredContent"]
    assert (out["access_level"], out["role"]) == ("Read only", "viewer")
    assert "Read and edit" in out["change_access_level"]
    assert "Connections, Assistants" in out["change_access_level"]
    more = {m["feature"]: m for m in out["more_features"]}
    assert set(more) == {
        "OneDrive",
        "Notion",
        "X",
        "Gmail",
        "Google Calendar",
        "Outlook", "Outlook Calendar", "Keys",
        "Mailbox",
        "Shared with me",
    }  # fmt: skip
    assert all(m["status"] == "not_set_up" and "Your human can" in m["how"] for m in more.values())
    assert "request_link" in more["Mailbox"]["how"]
    assert "refresh" in out["more_features_note"]
    assert "shared_with_me" not in out["services"]

    everything_on(full_app, c)
    out = call_tool(c, token, "list_allowed")["structuredContent"]
    assert "shared_with_me" in out["services"]
    [team] = out["more_features"]  # everything else is on
    assert (team["feature"], team["status"]) == ("Plans, board and checkouts", "not_listed")
    assert "turn on Plans, board and checkouts for this app" in team["how"]
    assert "start_plan" in team["how"] and "checkin" not in team["how"]  # not at this level
    ticked_all = call_tool(c, app_token(c, "viewer", **TEAM), "list_allowed")["structuredContent"]
    assert "more_features" not in ticked_all
    full = call_tool(c, app_token(c, "admin"), "list_allowed")["structuredContent"]
    assert full["access_level"] == "Full" and "change_access_level" not in full


def test_list_allowed_says_when_only_the_apps_switch_is_off(full_app, c) -> None:
    everything_on(full_app, c)
    token = app_token(c, "admin", features_shown="gmail,keys")
    out = call_tool(c, token, "list_allowed")["structuredContent"]
    more = {m["feature"]: m for m in out["more_features"]}
    assert more["Gmail"]["status"] == more["Keys"]["status"] == "off_for_this_app"
    assert "turn on Gmail for this app" in more["Gmail"]["how"]


# ---- the words, hints and arguments of every tool ---------------------------------------


@pytest.fixture
def tools(full_app) -> dict[str, dict]:
    mcp = full_app.state.mcp
    registered = mcp._tool_manager.list_tools()
    return {
        t.name: {
            "title": t.title,
            "description": t.description,
            "schema": t.parameters,
            "hints": t.annotations,
        }
        for t in registered
    }


def test_every_argument_has_a_description(tools) -> None:
    assert len(tools) > 90
    bare = [
        f"{name}.{arg}"
        for name, tool in tools.items()
        for arg, schema in tool["schema"].get("properties", {}).items()
        if len(schema.get("description") or "") < 8
    ]
    assert not bare


def test_every_tool_has_a_short_title_and_a_tidy_description(tools) -> None:
    titles = [t["title"] for t in tools.values()]
    assert all(title and len(title) <= 60 for title in titles)
    assert len(set(titles)) == len(titles)
    for name, tool in tools.items():
        text = tool["description"]
        assert 20 <= len(text) <= 900, (name, len(text))
        assert "\n " not in text and "  " not in text, name


FAMILIES = {
    "notion_": "Notion",
    "onedrive_": "OneDrive",
    "twitter_": "X",
    "gmail_": "Gmail",
    "google_calendar_": "Google Calendar",
    "outlook_calendar_": "Outlook Calendar",
    "outlook_": "Outlook",
    "keys_": "Keys",
    "vault_": "Vault",
}


def test_a_tools_family_is_in_its_title_and_opens_its_description(tools) -> None:
    for name, tool in tools.items():
        for prefix, family in FAMILIES.items():
            if name.startswith(prefix):  # the longer name first, and only that one
                assert tool["title"].startswith(f"{family}: "), name
                assert re.match(rf"{family}\b", tool["description"]), name
                break


def test_assistants_read_the_dashboards_words_not_the_stored_ones(full_app, c, tools) -> None:
    for role, label in LEVEL_NAMES.items():
        assert ROLE_LABELS[str(role)].startswith(label)
    everything_on(full_app, c)
    text = json.dumps([[t["title"], t["description"], t["schema"]] for t in tools.values()])
    text += told(c, app_token(c))
    assert not re.search(r"\b([Vv]iewer|[Ee]ditor|[Aa]dmin)s?\b", text)
    # One word for the person: "your human".
    assert not re.search(r"\b[Tt]he (human|user|owner)\b", text)


def test_hints_tell_a_client_what_a_tool_can_do(tools) -> None:
    hints = {name: tool["hints"] for name, tool in tools.items()}
    assert all(h is not None and h.read_only_hint is not None for h in hints.values())
    reaches_out = {
        "twitter_create_post",
        "twitter_like",
        "twitter_repost",
        "gmail_create_draft",
        "google_calendar_create_event",
        "outlook_create_draft",
        "send_file",
        "set_webhook",
        "request_link",
        "keys_call",
    }
    for name in reaches_out:
        assert hints[name].open_world_hint is True and hints[name].read_only_hint is False, name
    for name in ("trash_file", "erase_board", "clear_webhook", "update_file_content"):
        assert hints[name].destructive_hint is True, name
    # Hands a secret's value to the assistant: never a call to approve without looking.
    assert hints["vault_read"].read_only_hint is False
    # A local write is not marked as reaching out, so the hint still tells them apart.
    assert hints["create_doc"].open_world_hint is False


def test_tools_that_look_alike_say_which_is_which(tools) -> None:
    """The words that tell an assistant which of two similar tools it wants."""
    for name, words in {
        "read_file": ("text",),
        "download_file": ("base64",),
        "export_file": ("google doc, sheet",),
        "save_export": ("new file",),
        "read_shared_file": ("shared",),
        "read_drop": ("sent",),
        "list_folder": ("allowed",),
        "list_shared_folder": ("shared",),
        "list_inbox": ("message",),
        "check_messages": ("unread",),
        "search_messages": ("find messages",),
        "gmail_create_draft": ("it is not sent",),
        "outlook_create_draft": ("it is not sent",),
        "outlook_calendar_create_event": ("no guests",),
        "start_upload": ("upload_file",),
        "send_file": ("person",),
        "send_message": ("assistant",),
        "vault_read": ("secret",),
        "keys_call": ("key",),
    }.items():
        text = tools[name]["description"].lower()
        for word in words:
            assert word.lower() in text, (name, word)
    openings = [t["description"].split(". ")[0] for t in tools.values()]
    assert len(set(openings)) == len(openings)


def test_fixed_values_are_enums_and_limits_are_in_the_schema(full_app, c, tools) -> None:
    # A value the server lowers or reads loosely still works: the schema only informs.
    allowed = tools["request_access"]["schema"]["properties"]["service"]
    assert "enum" in json.dumps(allowed)
    token = app_token(c)
    out = call_tool(c, token, "list_folder", max_results=100_000)
    assert not out.get("isError"), out


# ---- errors -----------------------------------------------------------------------------


def test_every_error_carries_the_same_four_fields(c) -> None:
    viewer = app_token(c, "viewer")
    cases = [
        ("read_file", {"file_id": "loose-doc"}, "access_required", "show_url"),
        ("trash_file", {"file_id": "x"}, "permission_denied", "tell_human"),
        ("search_files", {"query": "q" * 201}, "invalid_input", "fix_arguments"),
        ("read_file", {}, "invalid_input", "fix_arguments"),
        ("no_such_tool", {}, "unknown_tool", "fix_arguments"),
        ("notion_search", {"query": "x"}, None, "reauthorize"),
        ("send_message", {"link_id": "lnk_x", "body": "x"}, None, None),
    ]
    for name, args, code, action in cases:
        out = call_tool(c, viewer, name, **args)
        assert out["isError"] is True, name
        body = out["structuredContent"]
        assert {"error", "message", "retryable", "action"} <= set(body), (name, body)
        assert isinstance(body["retryable"], bool) and body["action"] in ERROR_ACTIONS
        assert body["message"] and out["content"][0]["text"]
        assert code is None or body["error"] == code, body
        assert action is None or body["action"] == action, body


def test_a_missing_or_wrong_argument_is_said_plainly(c) -> None:
    token = app_token(c)
    cases = [
        ("read_file", {}, "read_file needs file_id."),
        ("upload_file", {}, "upload_file needs name and mime_type."),
        ("send_file", {"content_text": "x"}, "send_file needs to, name and mime_type."),
        ("read_file", {"file_id": "x", "offset": "s3cret"}, "needs offset to be a whole number."),
        ("read_file", {"file_id": {"s3cret": 1}}, "needs file_id to be text."),
        ("mark_read", {"msg_ids": "s3cret"}, "needs msg_ids to be a list."),
        ("check_messages", {"full": "s3cret"}, "needs full to be true or false."),
        ("keys_call", {"key_id": "k", "method": "GET", "path": "/", "headers": {"s3cret": []}},
         "needs headers to be"),
        ("vault_save", {"name": "n", "description": "d", "value": ["s3cret"]},
         "needs value to be text."),
        ("request_access", {"description": "d", "reason": "r", "service": "s3cret"},
         "needs service to be one of: 'google_drive' or 'onedrive'"),
    ]  # fmt: skip
    for name, args, sentence in cases:
        out = call_tool(c, token, name, **args)
        body = out["structuredContent"]
        assert out["isError"] is True and sentence in body["message"], body
        assert (body["error"], body["action"]) == ("invalid_input", "fix_arguments")
        assert "It takes: " in body["message"]
        text = json.dumps(out)
        assert not re.search(r"s3cret|pydantic|input_value|validation error", text), text


def test_a_wrong_pairing_id_names_the_tool_that_has_them(full_app, c) -> None:
    self_pair(full_app.state.mailbox)
    token = app_token(c)
    for tool, args in {
        "send_message": {"body": "x"},
        "read_board": {},
        "list_inbox": {},
        "start_plan": {"title": "t", "steps": [{"title": "s"}]},
    }.items():
        out = call_tool(c, token, tool, link_id="lnk_wrong", **args)["structuredContent"]
        assert out["error"] == "not_found" and "list_links" in out["message"], (tool, out)


def test_a_level_refusal_names_the_level_and_where_to_change_it(c) -> None:
    out = call_tool(c, app_token(c, "viewer"), "trash_file", file_id="x")
    message = out["structuredContent"]["message"]
    assert "'trash_file' needs Full access" in message and "has Read only access" in message
    assert "Connections, Assistants" in message
    assert "viewer" not in json.dumps(out) and "admin" not in json.dumps(out)


def test_an_error_that_may_not_be_retried_never_says_retry() -> None:
    kept = complete_error({"error": "upstream_error", "message": "m", "retryable": False})
    assert kept["action"] == "tell_human"
    assert complete_error({"error": "upstream_error", "message": "m"})["action"] == "retry_later"
    odd = complete_error({"error": "something_new", "message": "m"})
    assert odd["action"] == "tell_human" and odd["retryable"] is False

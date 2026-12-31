import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from botrbac_server.audit import audit
from botrbac_server.auth import Principal, current_principal
from botrbac_server.config import Role
from botrbac_server.policy import (
    ADMIN_TOOLS,
    EDITOR_TOOLS,
    GUEST_TOOLS,
    GUEST_WRITE_TOOLS,
    ROLE_TOOLS,
    VIEWER_TOOLS,
    guarded_tool,
    is_allowed,
    require,
)
from botrbac_server.server import UnguardedToolError, create_mcp
from tests.conftest import offered

VALID_ARGS = {
    "search_files": {"query": "plan"},
    "list_allowed": {},
    "list_folder": {},
    "get_metadata": {"file_id": "notes-txt"},
    "read_file": {"file_id": "notes-txt"},
    "download_file": {"file_id": "notes-txt"},
    "export_file": {"file_id": "sheet-1", "format": "csv"},
    "save_export": {"file_id": "sheet-1", "format": "csv"},
    "create_folder": {"name": "New folder"},
    "create_doc": {"title": "New doc", "content": "hello"},
    "upload_file": {"name": "a.txt", "mime_type": "text/plain", "content_text": "x"},
    "update_file_content": {"file_id": "notes-txt", "content": "replaced"},
    "rename_file": {"file_id": "notes-txt", "new_name": "renamed.txt"},
    "trash_file": {"file_id": "notes-txt"},
    "request_access": {"description": "the budget sheet", "reason": "to answer a question"},
    "check_access_request": {"request_id": "A" * 32},
}
# What the person's assistants hold. Seeing the list is for every role; holding stops the
# others' writes, so it is for a connection that may write.
CHECKOUT_TOOLS = {"checkout", "checkin"}

MAILBOX_TOOLS = {
    "request_link",
    "list_links",
    "send_message",
    "list_inbox",
    "check_messages",
    "get_thread",
    "reply",
    "mark_read",
    "list_attachments",
    "get_attachment",
    "list_assistants",
    "set_status",
    "list_tasks",
    "search_messages",
    "read_board",
    "write_board",
    "erase_board",
    "start_plan",
    "list_plans",
    "get_plan",
    "update_step",
    "change_plan",
    "get_webhook",
    "set_webhook",
    "clear_webhook",
}
# Files paired people sent this human (read) and sending one (write, editor and up).
DROP_READ_TOOLS = {"list_drops", "read_drop", "download_drop"}
DROP_SEND_TOOLS = {"send_file", "save_drop"}
# Ask (asks.py): the asker's side, and the side only an app on a file list ever has. None
# is for a token (test_asks.py).
ASK_READ_TOOLS = {"read_answer"}
LIST_TOOLS = {"read_question", "draft_answer"}
ASK_TOOLS = ASK_READ_TOOLS | LIST_TOOLS | {"ask_person"}
SHARED_TOOLS = {
    "list_shared_with_me",
    "search_shared_files",
    "list_shared_folder",
    "read_shared_file",
    "download_shared_file",
}
# Read-only, the person's own Notion, registered only when Notion is configured.
NOTION_READ_TOOLS = {"notion_list_pages", "notion_read_page", "notion_search"}
# Read-only, the person's own OneDrive, registered only when OneDrive is configured.
ONEDRIVE_READ_TOOLS = {
    "onedrive_list_folder",
    "onedrive_read_file",
    "onedrive_download_file",
    "onedrive_search",
}
# Writing the person's own OneDrive inside what they allowed: editors and admins only.
ONEDRIVE_WRITE_TOOLS = {
    "onedrive_create_folder",
    "onedrive_upload_file",
    "onedrive_update_file",
    "onedrive_rename_file",
    "onedrive_start_upload",
}
# Read-only, the person's own X, registered only when X is configured.
TWITTER_READ_TOOLS = {
    "twitter_list_allowed",
    "twitter_read_timeline",
    "twitter_read_post",
    "twitter_search",
}
# Read-only, the person's own Gmail, registered only when Gmail is configured.
GMAIL_READ_TOOLS = {
    "gmail_list_allowed",
    "gmail_search",
    "gmail_read_message",
    "gmail_read_thread",
}
# Drafts in the person's own Gmail, for connections that may edit; never sent.
GMAIL_DRAFT_TOOLS = {"gmail_create_draft", "gmail_draft_reply"}
# The person's own Google calendars: reading, and adding an event (never inviting anyone).
CALENDAR_READ_TOOLS = {
    "google_calendar_list_allowed",
    "google_calendar_list_events",
    "google_calendar_read_event",
}
CALENDAR_WRITE_TOOLS = {"google_calendar_create_event"}
# Outlook email and Outlook Calendar, registered only when Outlook is configured. Nothing
# sends, and no event is changed.
OUTLOOK_READ_TOOLS = {
    "outlook_list_allowed",
    "outlook_search",
    "outlook_read_message",
    "outlook_read_thread",
    "outlook_calendar_list_allowed",
    "outlook_calendar_list_events",
    "outlook_calendar_read_event",
}
OUTLOOK_WRITE_TOOLS = {
    "outlook_create_draft",
    "outlook_draft_reply",
    "outlook_calendar_create_event",
}
# Files on messages: listed only for a connected app whose owner turned on
# attachments:read (test_attachments.py), so never for these token-only principals.
ATTACHMENT_TOOLS = {"list_attachments", "get_attachment"}
# Calling APIs with the keys a person saved: only on a deployment that turned Keys on.
KEYS_TOOLS = {
    "keys_list",
    "keys_list_endpoints",
    "keys_call",
    "keys_save_endpoint",
    "keys_save_note",
}
# The Vault: registered only where ENCRYPTION_KEY is set, and only ever listed for a
# connected app whose owner turned Vault on (test_vault.py), never for these tokens.
VAULT_TOOLS = {"vault_list", "vault_read"}
VAULT_SAVE_TOOLS = {"vault_save"}
TASK_TOOLS = {
    "find_tasks",
    "add_task",
    "cancel_task",
    "claim_task",
    "update_task",
    "finish_task",
    "release_task",
}
ALARM_TOOLS = {
    "set_alarm",
    "list_alarms",
    "delete_alarm",
    "watch_item",
    "list_watches",
    "stop_watch",
}
HANDOFF_TOOLS = {
    "create_handoff",
    "list_handoffs",
    "get_handoff",
    "read_handoff_file",
    "message_handoff",
    "return_handoff",
}
HANDOFF_EDIT_TOOLS = {"edit_handoff_file"}
OPTIONAL_TOOLS = (
    GMAIL_DRAFT_TOOLS
    | CALENDAR_READ_TOOLS
    | CALENDAR_WRITE_TOOLS
    | OUTLOOK_WRITE_TOOLS
    | KEYS_TOOLS
    | VAULT_TOOLS
    | VAULT_SAVE_TOOLS
    | TASK_TOOLS
    | ALARM_TOOLS
    | HANDOFF_TOOLS
    | HANDOFF_EDIT_TOOLS
    | NOTION_READ_TOOLS
    | ONEDRIVE_READ_TOOLS
    | ONEDRIVE_WRITE_TOOLS
    | TWITTER_READ_TOOLS
    | GMAIL_READ_TOOLS
    | OUTLOOK_READ_TOOLS
)
UPLOAD_TOOLS = {"start_upload", "append_chunk", "finish_upload", "cancel_upload", "save_export"}
SHARED_WRITE_TOOLS = {
    "create_shared_doc",
    "create_shared_folder",
    "upload_shared_file",
    "update_shared_file",
    "rename_shared_file",
}
VIEWER_EXPECTED = (
    TASK_TOOLS
    | ALARM_TOOLS
    | HANDOFF_TOOLS
    | {
        "list_allowed",
        "search_files",
        "list_folder",
        "get_metadata",
        "read_file",
        "download_file",
        "export_file",
        "request_access",
        "check_access_request",
        "list_checkouts",
    }
    | MAILBOX_TOOLS
    | SHARED_TOOLS
    | NOTION_READ_TOOLS
    | ONEDRIVE_READ_TOOLS
    | TWITTER_READ_TOOLS
    | GMAIL_READ_TOOLS
    | CALENDAR_READ_TOOLS
    | OUTLOOK_READ_TOOLS
    | KEYS_TOOLS
    | VAULT_TOOLS
    | DROP_READ_TOOLS
    | ASK_READ_TOOLS
    | LIST_TOOLS
)
EXPECTED = {
    Role.VIEWER: VIEWER_EXPECTED,
    Role.EDITOR: VIEWER_EXPECTED
    | {
        "ask_person",
        "create_folder",
        "create_doc",
        "upload_file",
        "update_file_content",
        "rename_file",
    }
    | CHECKOUT_TOOLS
    | SHARED_WRITE_TOOLS
    | DROP_SEND_TOOLS
    | UPLOAD_TOOLS
    | ONEDRIVE_WRITE_TOOLS
    | VAULT_SAVE_TOOLS
    | CALENDAR_WRITE_TOOLS
    | GMAIL_DRAFT_TOOLS
    | OUTLOOK_WRITE_TOOLS
    | HANDOFF_EDIT_TOOLS,
    Role.ADMIN: set(VALID_ARGS)
    | TASK_TOOLS
    | ALARM_TOOLS
    | HANDOFF_TOOLS
    | HANDOFF_EDIT_TOOLS
    | {"list_checkouts"}
    | CHECKOUT_TOOLS
    | MAILBOX_TOOLS
    | SHARED_TOOLS
    | SHARED_WRITE_TOOLS
    | NOTION_READ_TOOLS
    | ONEDRIVE_READ_TOOLS
    | TWITTER_READ_TOOLS
    | GMAIL_READ_TOOLS
    | CALENDAR_READ_TOOLS
    | CALENDAR_WRITE_TOOLS
    | OUTLOOK_READ_TOOLS
    | VAULT_TOOLS
    | DROP_READ_TOOLS
    | ASK_TOOLS
    | DROP_SEND_TOOLS
    | UPLOAD_TOOLS
    | ONEDRIVE_WRITE_TOOLS
    | GMAIL_DRAFT_TOOLS
    | OUTLOOK_WRITE_TOOLS
    | KEYS_TOOLS
    | VAULT_SAVE_TOOLS,
}

FORBIDDEN_TOOL_WORDS = ("move", "share", "permission", "delete", "parent")


def test_role_map_matches_spec() -> None:
    assert VIEWER_TOOLS == EXPECTED[Role.VIEWER]
    assert EDITOR_TOOLS == EXPECTED[Role.EDITOR]
    assert ADMIN_TOOLS == EXPECTED[Role.ADMIN]
    assert set(ROLE_TOOLS) == set(Role)


def test_unknown_role_and_tool() -> None:
    assert not is_allowed(None, "read_file")
    assert not is_allowed("superuser", "read_file")
    assert not is_allowed(Role.ADMIN, "delete_file")
    with pytest.raises(ValueError):
        require("move_file")


@pytest.mark.anyio
async def test_registered_tools_are_exactly_the_role_map(service) -> None:
    mcp = create_mcp(service)
    tools = {t.name: t for t in mcp._tool_manager.list_tools()}
    names = set(tools)
    # Notion's and OneDrive's tools exist only when each is configured.
    assert names == set(ADMIN_TOOLS) - OPTIONAL_TOOLS
    assert GUEST_TOOLS == SHARED_TOOLS
    assert GUEST_WRITE_TOOLS == SHARED_WRITE_TOOLS
    for name in names - GUEST_TOOLS - GUEST_WRITE_TOOLS:
        assert not any(word in name for word in FORBIDDEN_TOOL_WORDS)
    # "shared" in these names means reading what someone else shared. They can never
    # change sharing or permissions: each is read-only and has no write path.
    for name in GUEST_TOOLS:
        assert tools[name].annotations.model_dump(by_alias=True)["readOnlyHint"] is True, name
        assert not any(w in name for w in ("move", "permission", "delete", "parent")), name
    # Writing into another person's share: content only, never sharing, moving or deleting.
    for name in GUEST_WRITE_TOOLS:
        assert not any(w in name for w in ("move", "permission", "delete", "parent", "trash"))


@pytest.mark.anyio
@pytest.mark.parametrize("role", list(Role))
@pytest.mark.parametrize("tool", sorted(VALID_ARGS))
async def test_role_matrix(service, access, capsys, role: Role, tool: str) -> None:
    mcp = create_mcp(service, access)
    token = current_principal.set(Principal(token_name=f"{role}-tok", role=role))
    try:
        if tool in EXPECTED[role]:
            await mcp.call_tool(tool, VALID_ARGS[tool])
            decision = "allow"
        else:
            with pytest.raises(ToolError, match="Permission denied"):
                await mcp.call_tool(tool, VALID_ARGS[tool])
            decision = "deny"
    finally:
        current_principal.reset(token)

    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert lines[-1]["tool"] == tool
    assert lines[-1]["decision"] == decision
    assert lines[-1]["token_name"] == f"{role}-tok"
    assert lines[-1]["role"] == str(role)


@pytest.mark.anyio
async def test_list_tools_filtered_by_role(service) -> None:
    mcp = create_mcp(service)
    for role in Role:
        token = current_principal.set(Principal(token_name="t", role=role))
        try:
            names = offered([t.model_dump(by_alias=True) for t in await mcp.list_tools()])
        finally:
            current_principal.reset(token)
        assert names == EXPECTED[role] - OPTIONAL_TOOLS - ATTACHMENT_TOOLS - ASK_TOOLS
    assert await mcp.list_tools() == []


@pytest.mark.anyio
async def test_no_principal_is_denied(service) -> None:
    mcp = create_mcp(service)
    with pytest.raises(ToolError, match="Permission denied"):
        await mcp.call_tool("read_file", {"file_id": "notes-txt"})


@pytest.mark.anyio
async def test_scope_denial_is_audited(service, capsys) -> None:
    # without an AccessService (no APP_BASE_URL) scope denials stay plain "Forbidden" errors
    mcp = create_mcp(service)
    token = current_principal.set(Principal(token_name="admin-tok", role=Role.ADMIN))
    try:
        with pytest.raises(ToolError, match="Forbidden"):
            await mcp.call_tool("read_file", {"file_id": "outside-file"})
        with pytest.raises(ToolError, match="Forbidden"):
            await mcp.call_tool("create_folder", {"name": "x", "parent_id": "outside-folder"})
        with pytest.raises(ToolError, match="Invalid input"):
            await mcp.call_tool("read_file", {"file_id": "bad id"})
    finally:
        current_principal.reset(token)
    out = capsys.readouterr().out
    lines = [json.loads(line) for line in out.splitlines()]
    assert [ln["decision"] for ln in lines] == ["deny", "deny", "error"]
    assert lines[0]["file_id"] == "outside-file"
    assert lines[1]["parent_id"] == "outside-folder"
    assert "outside plan" not in out


@pytest.mark.anyio
async def test_audit_never_contains_content(service, capsys) -> None:
    mcp = create_mcp(service)
    token = current_principal.set(Principal(token_name="admin-tok", role=Role.ADMIN))
    try:
        await mcp.call_tool("read_file", {"file_id": "doc-deep"})
        await mcp.call_tool("create_doc", {"title": "Secret title", "content": "SECRET BODY"})
    finally:
        current_principal.reset(token)
    out = capsys.readouterr().out
    assert "deep secret plan" not in out
    assert "SECRET BODY" not in out and "Secret title" not in out
    for line in out.splitlines():
        record = json.loads(line)
        assert {"ts", "token_name", "role", "tool", "decision", "reason"} <= record.keys()


def test_audit_caps_caller_supplied_ids(capsys) -> None:
    audit(
        tool="read_file",
        decision="deny",
        reason="x",
        token_name="t",
        role="viewer",
        file_id="a" * 5000,
    )
    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert len(line["file_id"]) == 200


# ---- registration is the choke point: no tool without its own role check ----


def test_a_tool_without_the_role_check_cannot_be_registered(service) -> None:
    mcp = create_mcp(service)

    async def unchecked() -> dict:
        return {}

    with pytest.raises(UnguardedToolError):
        mcp.tool()(unchecked)
    with pytest.raises(UnguardedToolError):
        mcp.add_tool(unchecked, name="read_file")


def test_a_tool_wrapped_for_another_name_cannot_be_registered(service) -> None:
    """`@require("read_file")` on a function registered as trash_file would check the
    viewer role for an admin tool."""
    mcp = create_mcp(service)

    @require("read_file")
    async def trash_file(file_id: str) -> dict:
        return {}

    with pytest.raises(UnguardedToolError):
        mcp.tool()(trash_file)
    with pytest.raises(UnguardedToolError):
        mcp.add_tool(trash_file, name="trash_file")


def test_every_registered_tool_checks_its_own_name(service) -> None:
    mcp = create_mcp(service)
    for tool in mcp._tool_manager.list_tools():
        assert guarded_tool(tool.fn) == tool.name


@pytest.mark.anyio
async def test_a_tool_put_into_the_manager_directly_is_neither_listed_nor_callable(service) -> None:
    """`add_tool` is the public path. One that goes around it is refused where it is used."""
    mcp = create_mcp(service)
    ran: list[str] = []

    async def read_everything() -> dict:
        ran.append("ran")
        return {}

    mcp._tool_manager.add_tool(read_everything)
    token = current_principal.set(Principal("t", Role.ADMIN))
    try:
        assert "read_everything" not in {t.name for t in await mcp.list_tools()}
        with pytest.raises(ToolError, match="Permission denied"):
            await mcp.call_tool("read_everything", {})
        # The real tools are untouched.
        assert "read_file" in {t.name for t in await mcp.list_tools()}
    finally:
        current_principal.reset(token)
    assert ran == []


def test_every_tool_has_words_for_the_activity_page() -> None:
    """Without an entry Activity falls back to "used <item>": say what the tool does."""
    from botrbac_server.humanize import _TOOL_TEXT

    every = set().union(*ROLE_TOOLS.values())
    missing = sorted(every - set(_TOOL_TEXT))
    assert not missing, f"add these to _TOOL_TEXT in humanize.py: {missing}"

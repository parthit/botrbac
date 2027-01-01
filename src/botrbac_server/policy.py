"""Role-to-tool map and the `require(tool)` decorator that enforces it and writes the audit log."""

import functools
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, ParamSpec, TypeVar

import anyio
import anyio.to_thread
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from .apikeys.shape import READ_METHODS
from .audit import Decision, app_tag, audit
from .auth import Principal, current_principal
from .config import Role
from .drive_client import (
    DRIVE_CONNECTION_ENDED,
    DRIVE_UNAVAILABLE,
    BotNotConnectedError,
    DriveNoAnswerError,
    is_connection_ended,
    is_drive_unavailable,
)
from .gmail.client import GmailApiError
from .google_calendar.client import CalendarApiError
from .half_characters import arguments_were_cut, has_half
from .hours import ALL as ALL_HOURS
from .hours import Closed
from .limits import (
    BYTES,
    CHANGES,
    MESSAGES,
    READS,
    TIME,
    LimitError,
    Meter,
    may_have_happened,
    metering,
    size_of,
)
from .notion.client import NotionApiError
from .observability import reference_note
from .onedrive.client import OneDriveApiError
from .org_activity import note_call, note_result
from .outlook.client import OutlookApiError
from .scope import ForbiddenError, InvalidInputError, OutOfScopeError, TrashedError
from .twitter.client import TwitterApiError
from .untrusted import safe_labels

logger = logging.getLogger(__name__)

# Reading what another person shared with paired assistants. These run as that person's
# guest: read-only, limited to their external list, whatever role this connection has.
GUEST_TOOLS: frozenset[str] = frozenset(
    {
        "list_shared_with_me",
        "search_shared_files",
        "list_shared_folder",
        "read_shared_file",
        "download_shared_file",
    }
)

# Reading the person's own Notion, limited to what they allowed (notion/service.py). Read-only.
NOTION_TOOLS: frozenset[str] = frozenset({"notion_list_pages", "notion_read_page", "notion_search"})
# Creating a new page under an allowed Notion page, or a row in an allowed database
# (notion/service.py). Never edits or deletes one.
# Off unless the deployment sets NOTION_ALLOW_CREATE: see OPT_IN_TOOLS below.
NOTION_WRITE_TOOLS: frozenset[str] = frozenset({"notion_create_page"})

# Reading the person's own OneDrive, limited to what they allowed (onedrive/service.py). Read-only.
ONEDRIVE_TOOLS: frozenset[str] = frozenset(
    {"onedrive_list_folder", "onedrive_read_file", "onedrive_download_file", "onedrive_search"}
)

# Reading the person's own X, limited to the accounts and lists they allowed (twitter/service.py).
TWITTER_TOOLS: frozenset[str] = frozenset(
    {"twitter_list_allowed", "twitter_read_timeline", "twitter_read_post", "twitter_search"}
)
# Posting on the person's X account (twitter/service.py). Off unless the deployment sets
# TWITTER_ALLOW_POST: see OPT_IN_TOOLS below.
TWITTER_POST_TOOLS: frozenset[str] = frozenset({"twitter_create_post"})
# Liking and reposting posts by allowed accounts (twitter/service.py). Off unless the deployment
# sets TWITTER_ALLOW_ENGAGE. Nothing on X follows, messages or deletes.
TWITTER_ENGAGE_TOOLS: frozenset[str] = frozenset({"twitter_like", "twitter_repost"})
# Every X write. On top of the role, each needs the person to have turned that action on
# (twitter.ACTIONS, Files → X); the service checks it on every call.
TWITTER_WRITE_TOOLS: frozenset[str] = TWITTER_POST_TOOLS | TWITTER_ENGAGE_TOOLS

# Reading the person's own Gmail, limited to the labels they allowed (gmail/service.py).
GMAIL_TOOLS: frozenset[str] = frozenset(
    {"gmail_list_allowed", "gmail_search", "gmail_read_message", "gmail_read_thread"}
)
# Saving a draft in the person's Gmail: a new email, or a reply to a message they allowed.
# Only for a connection allowed to edit, with its own switch ("gmail_drafts", off), and only
# once the person granted Google's compose scope. Nothing sends mail or changes a draft.
GMAIL_DRAFT_TOOLS: frozenset[str] = frozenset({"gmail_create_draft", "gmail_draft_reply"})

# Reading the person's own Google calendars, limited to those they allowed
# (google_calendar/service.py).
GOOGLE_CALENDAR_TOOLS: frozenset[str] = frozenset(
    {"google_calendar_list_allowed", "google_calendar_list_events", "google_calendar_read_event"}
)
# Adding an event to an allowed calendar the person owns. Only for a connection allowed to
# edit, with its own switch ("google_calendar_events", off), and only once the person granted
# Google's wider scope. Nothing invites anyone, or changes or deletes an event.
GOOGLE_CALENDAR_WRITE_TOOLS: frozenset[str] = frozenset({"google_calendar_create_event"})

# Reading the person's own Outlook email, limited to the folders they allowed (outlook/mail.py),
# and saving drafts in it. The same rules as Gmail's.
OUTLOOK_TOOLS: frozenset[str] = frozenset(
    {"outlook_list_allowed", "outlook_search", "outlook_read_message", "outlook_read_thread"}
)
OUTLOOK_DRAFT_TOOLS: frozenset[str] = frozenset({"outlook_create_draft", "outlook_draft_reply"})
# Reading the person's own Outlook Calendar, limited to the calendars they allowed
# (outlook/calendar.py), and adding an event to one, without guests. Adding is only for a
# connection allowed to edit, with its own switch ("outlook_calendar_events", off), and only
# once the person granted it. Nothing changes or deletes an event.
OUTLOOK_CALENDAR_TOOLS: frozenset[str] = frozenset(
    {
        "outlook_calendar_list_allowed",
        "outlook_calendar_list_events",
        "outlook_calendar_read_event",
    }
)
OUTLOOK_EVENT_TOOLS: frozenset[str] = frozenset({"outlook_calendar_create_event"})

# Keys (apikeys/service.py): calling an API with a key the person saved, which the
# assistant never holds. Offered only when the deployment sets KEYS_ENABLED, and off for
# every app until its owner turns Keys on for it (FEATURE_DEFAULTS). A read-only
# connection makes read calls only: the service checks the method of every call against
# the connection's level and the key's own limits.
KEYS_TOOLS: frozenset[str] = frozenset(
    {"keys_list", "keys_list_endpoints", "keys_call", "keys_save_endpoint", "keys_save_note"}
)

# The Vault (item_vault.py): items the person stored for their assistants. vault_list
# gives names and descriptions only; vault_read hands out one value and is logged every
# time. Each app has its own switch for both ("vault"), which starts off; a pre-shared API
# token and a named role never get them.
VAULT_TOOLS: frozenset[str] = frozenset({"vault_list", "vault_read"})
# Adding an item to the Vault (never changing or deleting one). For a connection that may
# edit, with its own switch ("vault_save", off). An app with that switch on can list and
# read the items that name it, which the ones it saved do, even with "vault" off.
VAULT_SAVE_TOOLS: frozenset[str] = frozenset({"vault_save"})
# Not a tool: in a connection's tools_off when its "vault" switch is off, so the Vault
# can tell an app that reads every item from one that reads only the items naming it.
VAULT_ALL = "vault:all"

# The task list a person's own assistants share (tasks.py). Three switches, all off for every
# app until its owner ticks them: seeing the list, adding to it, and claiming work from it.
# None of them opens a file: a task only names files, and the usual checks decide.
TASK_ADD_TOOLS: frozenset[str] = frozenset({"add_task", "cancel_task"})
TASK_CLAIM_TOOLS: frozenset[str] = frozenset(
    {"claim_task", "update_task", "finish_task", "release_task"}
)
TASK_TOOLS: frozenset[str] = TASK_ADD_TOOLS | TASK_CLAIM_TOOLS | {"find_tasks"}
# Alarms (clocks.py) and watches on items the app may already read (monitors.py). One switch,
# off for every app.
ALARM_TOOLS: frozenset[str] = frozenset(
    {"set_alarm", "list_alarms", "delete_alarm", "watch_item", "list_watches", "stop_watch"}
)

# Handoffs (handoffs/): work given to another assistant with exactly the files it needs. What a
# caller may do with one is decided by the handoff's own record on every call. Writing one is a
# switch of its own, off for every app.
HANDOFF_CREATE_TOOLS: frozenset[str] = frozenset({"create_handoff"})
HANDOFF_EDIT_TOOLS: frozenset[str] = frozenset({"edit_handoff_file"})
HANDOFF_TOOLS: frozenset[str] = frozenset(
    {
        "list_handoffs",
        "get_handoff",
        "read_handoff_file",
        "message_handoff",
        "return_handoff",
    }
)
HANDOFF_ALL: frozenset[str] = HANDOFF_TOOLS | HANDOFF_CREATE_TOOLS | HANDOFF_EDIT_TOOLS

# Tools that belong to one connected app, so an API token has none of them. First those that
# use or hand out a secret the person stored (Keys, the Vault), so they are
# only for a connected app whose owner turned the feature's switch on. A pre-shared API
# token has no switch to turn on and never gets them; a named role does not carry them
# (AGENT_ROLE_TOOLS). Then those that go by which assistant is calling: tasks, alarms and
# watches. A named role does not carry these either.
APP_ONLY_TOOLS: frozenset[str] = (
    KEYS_TOOLS | VAULT_TOOLS | VAULT_SAVE_TOOLS | TASK_TOOLS | ALARM_TOOLS | HANDOFF_ALL
)

# Ask (asks.py): one question to a paired person and one answer. Writing a question is
# for a connection that may edit, like send_file; reading the answer to your own is not.
ASK_TOOLS: frozenset[str] = frozenset({"ask_person", "read_answer"})
# The side that was asked. Only an app connected through a file list ever has these: the
# person asked chooses one list per question, and asks.py checks it is this one.
LIST_ONLY_TOOLS: frozenset[str] = frozenset({"read_question", "draft_answer"})

# Files on mailbox messages (bridge/attachments.py). Two permissions, each off for every
# app and named role until its owner turns it on (FEATURE_DEFAULTS, AgentRole):
# attachments:send, to attach files to send_message and reply (and overflow="attach");
# attachments:read, to list and open the files on messages. They are not tools: a
# connection's switches name them like tools (tools_off), and `has_permission` checks them.
ATTACHMENT_SEND = "attachments:send"
ATTACHMENT_READ = "attachments:read"
ATTACHMENT_PERMISSIONS: tuple[str, ...] = (ATTACHMENT_SEND, ATTACHMENT_READ)
ATTACHMENT_READ_TOOLS: frozenset[str] = frozenset({"list_attachments", "get_attachment"})

VIEWER_TOOLS: frozenset[str] = (
    GUEST_TOOLS
    | NOTION_TOOLS
    | ONEDRIVE_TOOLS
    | TWITTER_TOOLS
    | GMAIL_TOOLS
    | GOOGLE_CALENDAR_TOOLS
    | OUTLOOK_TOOLS
    | OUTLOOK_CALENDAR_TOOLS
    | KEYS_TOOLS
    | VAULT_TOOLS
    | TASK_TOOLS
    | ALARM_TOOLS
    | HANDOFF_TOOLS
    | HANDOFF_CREATE_TOOLS
    | frozenset(
        {
            # What this connection can reach, in one call (tools/discovery.py).
            "list_allowed",
            "search_files",
            "list_folder",
            "get_metadata",
            "read_file",
            "download_file",
            "export_file",
            "request_access",
            "check_access_request",
            "request_link",
            "list_links",
            "send_message",
            "list_inbox",
            "check_messages",
            "get_thread",
            "reply",
            "mark_read",
            # Files on messages; each also needs attachments:read (has_permission).
            "list_attachments",
            "get_attachment",
            # Working together (bridge/collab.py): who is around, requests, the board.
            "list_assistants",
            "set_status",
            "list_tasks",
            "search_messages",
            "read_board",
            "write_board",
            "erase_board",
            # Work in several steps (bridge/plans.py).
            "start_plan",
            "list_plans",
            "get_plan",
            "update_step",
            "change_plan",
            # What the person's assistants hold (bridge/holds.py).
            "list_checkouts",
            "get_webhook",
            "set_webhook",
            "clear_webhook",
            # Files paired people sent this human (drops.py), marked untrusted.
            "list_drops",
            "read_drop",
            "download_drop",
            # The answer to a question this app asked a paired person (asks.py).
            "read_answer",
        }
    )
    | LIST_ONLY_TOOLS
)
# Writing into an item another person shared with this person's assistant and marked
# editable. The owner's "edit" setting is checked on the server for every call; the
# assistant's own connection must also be allowed to edit.
GUEST_WRITE_TOOLS: frozenset[str] = frozenset(
    {
        "create_shared_doc",
        "create_shared_folder",
        "upload_shared_file",
        "update_shared_file",
        "rename_shared_file",
    }
)
# A file sent in pieces (uploads.py), and a Google file exported and saved as a new file.
# The same scope checks as upload_file, so the same role.
UPLOAD_TOOLS: frozenset[str] = frozenset(
    {"start_upload", "append_chunk", "finish_upload", "cancel_upload", "save_export"}
)
# Changing the person's own OneDrive, inside what they allowed (onedrive/service.py). Like the
# Drive writes: only for a connection allowed to edit. Nothing deletes, moves or shares.
ONEDRIVE_WRITE_TOOLS: frozenset[str] = frozenset(
    {
        "onedrive_create_folder",
        "onedrive_upload_file",
        "onedrive_update_file",
        "onedrive_rename_file",
        # A new file sent in pieces; append_chunk and finish_upload are in UPLOAD_TOOLS.
        "onedrive_start_upload",
    }
)
# Sending one file to a paired person (drops.py), and saving one sent to this human into
# their own Drive. Like the writes above, only for a connection allowed to edit.
DROP_TOOLS: frozenset[str] = frozenset({"send_file", "save_drop"})

EDITOR_TOOLS: frozenset[str] = (
    VIEWER_TOOLS
    | HANDOFF_EDIT_TOOLS
    | GUEST_WRITE_TOOLS
    | DROP_TOOLS
    | UPLOAD_TOOLS
    | ONEDRIVE_WRITE_TOOLS
    | GMAIL_DRAFT_TOOLS
    | GOOGLE_CALENDAR_WRITE_TOOLS
    | OUTLOOK_DRAFT_TOOLS
    | OUTLOOK_EVENT_TOOLS
    | VAULT_SAVE_TOOLS
    | {
        "create_folder",
        "create_doc",
        "upload_file",
        "update_file_content",
        "rename_file",
        # Holding a file or folder stops the other assistants' writes to it, so only a
        # connection that may write can hold one.
        "checkout",
        "checkin",
        # Words for another person leave only after this human sends them (asks.py).
        "ask_person",
    }
)
ADMIN_TOOLS: frozenset[str] = EDITOR_TOOLS | {"trash_file"}

ROLE_TOOLS: dict[Role, frozenset[str]] = {
    Role.VIEWER: VIEWER_TOOLS,
    Role.EDITOR: EDITOR_TOOLS,
    Role.ADMIN: ADMIN_TOOLS,
}

ALL_TOOLS = ADMIN_TOOLS

# Working closely together: listed only once in use, or once the owner ticks the "teamwork"
# switch for the app (tool_listing.py). The switch also turns them off.
PLAN_TOOLS: frozenset[str] = frozenset(
    {"start_plan", "list_plans", "get_plan", "update_step", "change_plan"}
)
BOARD_TOOLS: frozenset[str] = frozenset({"read_board", "write_board", "erase_board"})
CHECKOUT_TOOLS: frozenset[str] = frozenset({"checkout", "checkin", "list_checkouts"})
WAKEUP_TOOLS: frozenset[str] = frozenset({"get_webhook", "set_webhook", "clear_webhook"})
TEAMWORK_TICKED = "teamwork_ticked"
# Not a tool: in a connection's tools_off unless its owner ticked "teamwork".
TEAMWORK_ALL = "teamwork:all"

# Parts of a connection the owner can switch off for one app (consent page, Settings).
# "mailbox": messages and pairings between the owner's own assistants, and wake-ups.
# "shared": what paired people share with the owner, and files they send.
# "x", "x_write": the owner's X, and writing on it (see below).
FEATURE_TOOLS: dict[str, frozenset[str]] = {
    "mailbox": frozenset(
        {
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
            # Working together (bridge/collab.py): who is around, requests, the board.
            "list_assistants",
            "set_status",
            "list_tasks",
            "search_messages",
            "read_board",
            "write_board",
            "erase_board",
        }
    )
    | PLAN_TOOLS
    | WAKEUP_TOOLS,
    "shared": GUEST_TOOLS
    | GUEST_WRITE_TOOLS
    | frozenset({"list_drops", "read_drop", "download_drop", "send_file", "save_drop"})
    | ASK_TOOLS,
    # "x": the person's X at all, for this app. "x_write": posting, replying, liking and
    # reposting on X for this app (what the person also turned on on Files → X).
    "x": TWITTER_TOOLS | TWITTER_WRITE_TOOLS,
    "x_write": TWITTER_WRITE_TOOLS,
    # "gmail": the person's Gmail at all (reading the labels they allowed) for this app.
    # "gmail_drafts": saving drafts in it, which the person sends themselves.
    "gmail": GMAIL_TOOLS | GMAIL_DRAFT_TOOLS,
    "gmail_drafts": GMAIL_DRAFT_TOOLS,
    # "google_calendar": the person's Google Calendar at all, for this app.
    # "google_calendar_events": adding events to it.
    "google_calendar": GOOGLE_CALENDAR_TOOLS | GOOGLE_CALENDAR_WRITE_TOOLS,
    "google_calendar_events": GOOGLE_CALENDAR_WRITE_TOOLS,
    # The same two for Outlook email, and for Outlook Calendar: reading it at all, and
    # adding events to it.
    "outlook": OUTLOOK_TOOLS | OUTLOOK_DRAFT_TOOLS,
    "outlook_drafts": OUTLOOK_DRAFT_TOOLS,
    "outlook_calendar": OUTLOOK_CALENDAR_TOOLS | OUTLOOK_EVENT_TOOLS,
    "outlook_calendar_events": OUTLOOK_EVENT_TOOLS,
    # "keys": calling APIs with the keys the person keeps in the Vault for that, for this app.
    "keys": KEYS_TOOLS,
    # "vault": the items the person stored in their Vault, for this app.
    "vault": VAULT_TOOLS | {VAULT_ALL},
    # "vault_save": adding items to the Vault, for this app.
    "vault_save": VAULT_SAVE_TOOLS,
    # Files on mailbox messages: sending them, and opening them. Both need "mailbox" too.
    "attachments_send": frozenset({ATTACHMENT_SEND}),
    "attachments_read": ATTACHMENT_READ_TOOLS | {ATTACHMENT_READ},
    # "teamwork": plans, the board, checkouts and wake-ups, for this app. The first two and
    # the last need "mailbox" too.
    "teamwork": PLAN_TOOLS | BOARD_TOOLS | CHECKOUT_TOOLS | WAKEUP_TOOLS,
    # Not a switch of its own: whether the owner ticked "teamwork" for this app, rather
    # than never having been asked (chosen_features). It refuses nothing.
    TEAMWORK_TICKED: frozenset({TEAMWORK_ALL}),
    # "tasks": the task list of the person's own assistants at all, for this app. The other
    # two need it: adding tasks, and working on them without being asked each time.
    "tasks": TASK_TOOLS,
    "tasks_create": TASK_ADD_TOOLS,
    "tasks_claim": TASK_CLAIM_TOOLS,
    # "alarms": being told at a time, or when an item it may read changes.
    "alarms": ALARM_TOOLS,
    # "handoffs": work this very app was given, and following it. "handoffs_send": writing a
    # handoff, for another assistant or for its person to send to somebody.
    "handoffs": HANDOFF_ALL,
    "handoffs_send": HANDOFF_CREATE_TOOLS,
}
FEATURES: tuple[str, ...] = tuple(FEATURE_TOOLS)
# A part with no saved choice for an app is on, as for every app connected before the
# switches existed, except these: acting on X in the person's name, and reading their
# mail, are chosen per app.
# Files on messages are new: every app connected before them starts without them.
# Using a saved API key spends the person's money and acts in their name: per app too.
FEATURE_DEFAULTS: dict[str, bool] = {
    "keys": False,
    "x_write": False,
    "gmail": False,
    "gmail_drafts": False,
    "google_calendar": False,
    "google_calendar_events": False,
    "outlook": False,
    "outlook_drafts": False,
    "outlook_calendar": False,
    "outlook_calendar_events": False,
    # Handing an app stored secrets is chosen per app, never assumed.
    "vault": False,
    "vault_save": False,
    "attachments_send": False,
    "attachments_read": False,
    # Every app connected before the "teamwork" switch may still use those tools; what is
    # not known is whether its owner wants them listed.
    TEAMWORK_TICKED: False,
    "tasks": False,
    "tasks_create": False,
    "tasks_claim": False,
    "alarms": False,
    "handoffs": False,
    "handoffs_send": False,
}


# The parts of a connection its owner can set hours for (hours.py), and the tools of each.
# Coarser than the switches above: "x" covers writing on X too. Every tool is in one,
# except the few that only say what there is or ask for more; "all" closes those as well.
_ALWAYS_THERE: frozenset[str] = frozenset(
    {"list_allowed", "request_access", "check_access_request"}
)
HOUR_PARTS: dict[str, frozenset[str]] = {
    # Everything no switch covers: Google Drive, OneDrive and Notion, and holding a file.
    "files": (
        (ADMIN_TOOLS | NOTION_WRITE_TOOLS).difference(*FEATURE_TOOLS.values()) - _ALWAYS_THERE
    )
    | CHECKOUT_TOOLS,
    "mailbox": FEATURE_TOOLS["mailbox"] | set(ATTACHMENT_PERMISSIONS),
    "shared": FEATURE_TOOLS["shared"],
    "x": FEATURE_TOOLS["x"],
    "gmail": FEATURE_TOOLS["gmail"],
    "google_calendar": FEATURE_TOOLS["google_calendar"],
    "outlook": FEATURE_TOOLS["outlook"],
    "outlook_calendar": FEATURE_TOOLS["outlook_calendar"],
    "keys": KEYS_TOOLS,
    "vault": VAULT_TOOLS | VAULT_SAVE_TOOLS,
    "tasks": TASK_TOOLS,
    "alarms": ALARM_TOOLS,
    "handoffs": HANDOFF_ALL,
}


def feature_default(name: str) -> bool:
    return FEATURE_DEFAULTS.get(name, True)


def chosen_features(form: Mapping[str, str], current: Mapping[str, bool]) -> dict[str, bool]:
    """The parts of an app after a form with its switches: a part the form showed
    (`features_shown`) is on when its box was ticked, and any other stays as it is."""
    shown = set((form.get("features_shown") or "").split(","))
    out = {
        name: form.get(f"feature_{name}") == "on" if name in shown else current[name]
        for name in FEATURES
    }
    if "teamwork" in shown:
        out[TEAMWORK_TICKED] = out["teamwork"]
    return out


def switches_off(features: Mapping[str, bool]) -> str:
    """The switches that are off, for an Activity row."""
    return ",".join(n for n, on in features.items() if not on and n != TEAMWORK_TICKED) or "-"


def tools_off(features: dict[str, bool] | None) -> frozenset[str]:
    """The tools a connection may not call because its owner switched that part off."""
    if not features:
        return frozenset()
    off: frozenset[str] = frozenset()
    for name, tools in FEATURE_TOOLS.items():
        if features.get(name) is False:
            off |= tools
    if features.get("vault_save") is True:
        # An app that may save still lists and reads the items that name it.
        off -= VAULT_TOOLS
    return off


# What a call made through a named role (agent_roles.py) may use: the tools for this
# person's own Drive files, which the role cuts down to its own items. Access requests and
# other people's shared files are not part of a role, so a role-limited agent is not
# offered them. The mailbox is separate: see AGENT_ROLE_MAIL_TOOLS below.
AGENT_ROLE_TOOLS: frozenset[str] = (
    frozenset(
        {
            "list_allowed",
            "search_files",
            "list_folder",
            "get_metadata",
            "read_file",
            "download_file",
            "export_file",
            "save_export",
            "create_folder",
            "create_doc",
            "upload_file",
            # A file sent in pieces into the role's own folders. Into another person's folder
            # (owner) or OneDrive these stay refused: that needs a tool a role does not carry.
            "start_upload",
            "append_chunk",
            "finish_upload",
            "cancel_upload",
            "update_file_content",
            "rename_file",
            "trash_file",
        }
    )
    | LIST_ONLY_TOOLS
)

# What a named role adds when its owner turned on "message your other assistants" for it
# (AgentRole.mailbox) and the caller is a connected app: the mailbox between this person's
# own assistants. The mailbox narrows itself for such a caller (bridge: Assistant.scoped):
# it pairs only with this person's other assistants and sees only its own pairings.
AGENT_ROLE_MAIL_TOOLS: frozenset[str] = FEATURE_TOOLS["mailbox"]


def has_permission(principal: Principal | None, permission: str) -> bool:
    """`holds_permission`, and inside the hours its owner set for the app."""
    return (
        principal is not None
        and holds_permission(principal, permission)
        and closed_now(principal, permission) is None
    )


def holds_permission(principal: Principal | None, permission: str) -> bool:
    """Whether this call holds one of ATTACHMENT_PERMISSIONS. Only a connected app can:
    through a named role, when its owner turned the permission on for the role (and the
    role's mailbox); otherwise when its owner turned it on for the app. API tokens and
    calls with no sign-in never do."""
    if principal is None or principal.grant_id is None or off_its_role(principal):
        return False
    if permission not in ATTACHMENT_PERMISSIONS:
        return False
    # Files go only on mailbox messages: with the mailbox off, neither switch gives
    # anything, not even an upload meant for a message.
    if principal.agent_role is not None:
        return principal.role_mailbox and permission in principal.role_attachments
    return "send_message" not in principal.tools_off and permission not in principal.tools_off


def closed_now(principal: Principal, tool: str) -> Closed | None:
    """Why this connection's hours refuse the tool right now, or None. Hours on a single
    Vault item are checked where the item is (item_vault.py, apikeys/service.py)."""
    parts = (name for name, tools in HOUR_PARTS.items() if tool in tools)
    for what in (ALL_HOURS, *parts):
        closed = principal.hours.closed(what)
        if closed is not None:
            return closed
    return None


# What the two attachment switches of an app turn off (FEATURE_TOOLS). Through a named
# role, the role's own boxes decide instead (AgentRole.attachments_*, has_permission): the
# consent page for a role's address shows no switches, so the app's would always be off.
_ATTACHMENT_SWITCHED: frozenset[str] = (
    FEATURE_TOOLS["attachments_send"] | FEATURE_TOOLS["attachments_read"]
)


def _switched_off(principal: Principal, tool: str) -> bool:
    if principal.agent_role is not None and tool in _ATTACHMENT_SWITCHED:
        return False
    return tool in principal.tools_off


def _needs_permission(principal: Principal, tool: str) -> str | None:
    """The permission a tool also needs that this call does not hold, if any."""
    if tool in ATTACHMENT_READ_TOOLS and not holds_permission(principal, ATTACHMENT_READ):
        return ATTACHMENT_READ
    return None


def _app_only(principal: Principal, tool: str) -> bool:
    """A tool for connected apps alone, called with an API token."""
    return tool in APP_ONLY_TOOLS | ASK_TOOLS | LIST_ONLY_TOOLS and principal.grant_id is None


def outside_its_role(principal: Principal, tool: str) -> bool:
    """A call made through a named role, for a tool that role does not carry; or a call
    on plain /mcp, for a tool that only a role carries."""
    if tool in LIST_ONLY_TOOLS:
        return principal.agent_role is None
    if principal.agent_role is None or tool in AGENT_ROLE_TOOLS:
        return False
    return not (principal.role_mailbox and tool in AGENT_ROLE_MAIL_TOOLS)


# Tools that are not in the role sets above and exist only when a deployment turns them on
# with a setting; tools/ registers them only then. Until it does, there is no such tool
# to list or call, whatever this says. Like create_doc, they are for connections that may
# edit.
OPT_IN_TOOLS: dict[Role, frozenset[str]] = {
    Role.EDITOR: NOTION_WRITE_TOOLS | TWITTER_WRITE_TOOLS,
    Role.ADMIN: NOTION_WRITE_TOOLS | TWITTER_WRITE_TOOLS,
}
_OPT_IN_NAMES: frozenset[str] = frozenset().union(*OPT_IN_TOOLS.values())

# Tools whose result is a new item: its id goes into the audit record.
# Calls that change something, or reach someone, for which every allowed call is kept on
# Activity: they are never folded or counted against the app's hourly row budget, so a
# bot cannot hide them behind a burst of reads (store.records.ActivityLog).
SENDING_TOOLS: frozenset[str] = frozenset(
    {
        "request_access",
        "request_link",
        "send_message",
        "reply",
        "set_webhook",
        "clear_webhook",
        "write_board",
        "erase_board",
        "start_plan",
        "update_step",
        "change_plan",
        "checkout",
        "checkin",
        # A call with a saved key reaches an outside API, and a saved endpoint or note is
        # what the next call goes by: each one is kept, whatever its method.
        "keys_call",
        "keys_save_endpoint",
        "keys_save_note",
        # A value handed out of the Vault: every one stays on Activity.
        "vault_read",
        # An answer for another person, handed to this human to check.
        "draft_answer",
        # Work on the shared list, and what will wake an assistant later.
        *(TASK_TOOLS - {"find_tasks"}),
        *(ALARM_TOOLS - {"list_alarms", "list_watches"}),
        # What goes to another assistant or another person.
        "create_handoff",
        "message_handoff",
        "return_handoff",
    }
)


def changes_something(tool: str) -> bool:
    if tool == ATTACHMENT_SEND:
        return True
    if tool in (ATTACHMENT_READ, "events_deliver"):
        # The second is an event sent to an assistant's web address (events/webhooks.py).
        return False
    return tool != "append_chunk" and (tool not in VIEWER_TOOLS or tool in SENDING_TOOLS)


# What a call counts as where a person set a limit (limits.py). Every tool is in exactly one
# of these four sets (tests/test_limits.py).
#
# A read hands over contents: a file, a message, a page, a stored value. Each part of a
# long file is one read, because each is one call that returns contents.
READ_CALLS: frozenset[str] = frozenset(
    {
        "read_file",
        "download_file",
        "export_file",
        "read_shared_file",
        "download_shared_file",
        "read_drop",
        "download_drop",
        "notion_read_page",
        "onedrive_read_file",
        "onedrive_download_file",
        # Whole posts, also when they are found by searching.
        "twitter_read_timeline",
        "twitter_read_post",
        "twitter_search",
        "gmail_read_message",
        "gmail_read_thread",
        "outlook_read_message",
        "outlook_read_thread",
        "google_calendar_read_event",
        "outlook_calendar_read_event",
        "vault_read",
        # Messages between the person's own assistants, and what they share.
        "check_messages",
        "get_thread",
        "get_attachment",
        "get_plan",
        "read_board",
        "read_answer",
        "read_question",
        "get_handoff",
        "read_handoff_file",
    }
)
# A change writes to a service, or to what is kept here for others to read. An upload in
# pieces is one change, counted when it is finished.
CHANGE_CALLS: frozenset[str] = frozenset(
    {
        "create_folder",
        "create_doc",
        "upload_file",
        "update_file_content",
        "rename_file",
        "trash_file",
        "save_export",
        "finish_upload",
        "create_shared_doc",
        "create_shared_folder",
        "upload_shared_file",
        "update_shared_file",
        "rename_shared_file",
        "onedrive_create_folder",
        "onedrive_upload_file",
        "onedrive_update_file",
        "onedrive_rename_file",
        "gmail_create_draft",
        "gmail_draft_reply",
        "outlook_create_draft",
        "outlook_draft_reply",
        "google_calendar_create_event",
        "outlook_calendar_create_event",
        "notion_create_page",
        "twitter_create_post",
        "twitter_like",
        "twitter_repost",
        "vault_save",
        "save_drop",
        # A file sent to another person.
        "send_file",
        "write_board",
        "erase_board",
        # A read when it only asks (`call_kind`): the method decides.
        "keys_call",
        "edit_handoff_file",
    }
)
MESSAGE_CALLS: frozenset[str] = frozenset(
    {
        "send_message",
        "reply",
        "ask_person",
        "draft_answer",
        "create_handoff",
        "message_handoff",
        "return_handoff",
    }
)
# Listing, searching, asking for access, and what an assistant notes about its own work.
FREE_CALLS: frozenset[str] = frozenset(
    {
        "list_allowed",
        "search_files",
        "list_folder",
        "get_metadata",
        "request_access",
        "check_access_request",
        "list_shared_with_me",
        "list_shared_folder",
        "search_shared_files",
        "list_drops",
        "notion_list_pages",
        "notion_search",
        "onedrive_list_folder",
        "onedrive_search",
        "twitter_list_allowed",
        "gmail_list_allowed",
        "gmail_search",
        "outlook_list_allowed",
        "outlook_search",
        "google_calendar_list_allowed",
        "google_calendar_list_events",
        "outlook_calendar_list_allowed",
        "outlook_calendar_list_events",
        "vault_list",
        "keys_list",
        "keys_list_endpoints",
        # Notes on how to call an API: nothing leaves the server.
        "keys_save_endpoint",
        "keys_save_note",
        # Nothing is written before finish_upload.
        "start_upload",
        "onedrive_start_upload",
        "append_chunk",
        "cancel_upload",
        "list_links",
        "request_link",
        "list_assistants",
        "list_inbox",
        "list_attachments",
        "list_tasks",
        "search_messages",
        "mark_read",
        "set_status",
        "list_plans",
        "start_plan",
        "update_step",
        "change_plan",
        "checkout",
        "checkin",
        "list_checkouts",
        "get_webhook",
        "set_webhook",
        "clear_webhook",
        # The task list, alarms and watches: notes about work, and no file's contents.
        *TASK_TOOLS,
        *ALARM_TOOLS,
        "list_handoffs",
    }
)


def call_kind(tool: str, arguments: Mapping[str, Any] | None = None) -> str:
    """What one call of `tool` counts as (limits.py). TIME: it is free."""
    if tool == "keys_call" and str((arguments or {}).get("method", "")).upper() in READ_METHODS:
        return READS
    if tool in READ_CALLS:
        return READS
    if tool in CHANGE_CALLS:
        return CHANGES
    return MESSAGES if tool in MESSAGE_CALLS else TIME


# Refusals a tool returns as a payload (PayloadToolError) that are a permission saying no,
# not a bad call: audited as `deny`, like a role check, not as `error`.
OUTSIDE_HOURS = "outside_hours"
DENIED_PAYLOAD_CODES: frozenset[str] = frozenset(
    {
        "attachments_not_allowed",
        "attachment_blocked",
        # Keys: outside the key's limits, the connection's level or the person's choices.
        "access_required",
        "keys_read_only",
        "keys_endpoint_blocked",
        "keys_daily_limit",
        "keys_too_many_waiting",
        # The Vault said no: the item is paused, ended, used up or not there.
        "vault_item_unavailable",
        "vault_rate_limited",
        # Outside the hours the person set for the assistant or the item.
        "outside_hours",
        # What the person allowed of it is used up, or could not be checked.
        "limit_reached",
        "limit_unavailable",
        # Tasks, alarms and watches: a change that came too late, or a limit.
        "lease_lost",
        "not_your_task",
        "tasks_full",
        "too_many_alarms",
        "too_many_watches",
        # A handoff: a file for reading only, something its person decides, or a pause.
        "read_only",
        "permission_denied",
        "handoff_paused",
    }
)


LIMIT_CODES: frozenset[str] = frozenset({"limit_reached", "limit_unavailable"})

NEW_ITEM_TOOLS: frozenset[str] = frozenset(
    {"finish_upload", "save_export", "onedrive_create_folder", "onedrive_upload_file"}
)

_AUDITED_ID_ARGS = (
    "file_id",
    "folder_id",
    "parent_id",
    "request_id",
    "owner",
    "page_id",
    "parent_page_id",
    "upload_id",
    "source",
    "post_id",
    "reply_to",
    # Mailbox: which message, thread and pairing a call was about.
    "msg_id",
    "thread_id",
    "link_id",
    "plan_id",
    "attachment_id",
    # Keys: which key, and the method and path template of the call. A template holds
    # names only (/customers/{id}); the values of a call are never written down.
    "key_id",
    "method",
    "path",
    # The Vault: which item a value was asked for.
    "item_id",
    # A file a paired person sent.
    "drop_id",
    # A question between two people (asks.py). Never its words.
    "question_id",
    "task_id",
    "alarm_id",
    "watch_id",
    "handoff_id",
)

# (file_id, tool, token_name) -> access_required payload; runs in a worker thread.
ScopeDeniedHandler = Callable[[str, str, str | None], dict[str, Any]]
# The same for a OneDrive item refused with `onedrive_not_allowed`. None keeps the refusal.
OneDriveDeniedHandler = Callable[[str, str, str | None], dict[str, Any] | None]

P = ParamSpec("P")
R = TypeVar("R")


# Set by `require` on the wrapper it returns: the tool name whose role it checks. The
# server refuses to register a tool function that does not carry its own name here.
GUARDED_ATTR = "__botrbac_guarded_tool__"


def guarded_tool(fn: object) -> str | None:
    """The tool name `require` checks for this function, or None if it is not wrapped."""
    name = getattr(fn, GUARDED_ATTR, None)
    return name if isinstance(name, str) else None


class PermissionDeniedError(Exception):
    """The caller's role does not include this tool."""


class OutsideHoursError(PermissionDeniedError):
    """The caller may use this tool, but not at this time."""

    def __init__(self, closed: Closed) -> None:
        super().__init__(closed.sentence())
        self.payload = outside_hours(closed)


def outside_hours(closed: Closed) -> dict[str, Any]:
    """The refusal an assistant gets. It is told to come back only if there is a time to."""
    return {
        "error": OUTSIDE_HOURS,
        "message": closed.sentence(),
        "retryable": closed.opens_at is not None,
        **closed.fields(),
    }


def is_allowed(role: Role | str | None, tool: str) -> bool:
    if role is None:
        return False
    try:
        known = Role(role)
    except ValueError:
        return False
    return tool in ROLE_TOOLS[known] or tool in OPT_IN_TOOLS.get(known, frozenset())


def off_its_role(principal: Principal) -> bool:
    """A connection approved for one named role, on a call not running under that role.
    AgentRoleMiddleware refuses these before any tool; this is the same check again."""
    return principal.bound_role is not None and principal.agent_role != principal.bound_role


def may_call(principal: Principal | None, tool: str) -> bool:
    """The level check, plus the shorter tool list of a call made through a named role.
    Hours are left out: a tool is listed while it is closed, since an app reads the list
    once and would not see it when it opens. `may_call_now` adds them."""
    if principal is None or off_its_role(principal):
        return False
    if outside_its_role(principal, tool):
        return False
    if _switched_off(principal, tool):
        return False
    if _needs_permission(principal, tool) or _app_only(principal, tool):
        return False
    return is_allowed(principal.role, tool)


def may_call_now(principal: Principal | None, tool: str) -> bool:
    return principal is not None and may_call(principal, tool) and not closed_now(principal, tool)


# What the dashboard calls each level. Assistants are told these names, never the stored
# ones; tests/test_tool_surface.py checks them against the dashboard's own labels.
LEVEL_NAMES: dict[Role, str] = {
    Role.VIEWER: "Read only",
    Role.EDITOR: "Read and edit",
    Role.ADMIN: "Full",
}


def level_name(role: Role | str | None) -> str | None:
    try:
        return None if role is None else LEVEL_NAMES[Role(role)]
    except ValueError:
        return None


def where_level_is_set(principal: Principal) -> str:
    """Where the human changes this connection's level."""
    if principal.agent_role is not None:
        return (
            f"in Bot RBAC under Connections, on the role '{principal.agent_role}' and on "
            "this app under Assistants (the lower of the two counts)"
        )
    if principal.grant_id is None:
        return "in the server's API_TOKENS setting: this connection uses an API token"
    return "in Bot RBAC under Connections, Assistants, on this assistant's card"


def _level_refusal(principal: Principal, tool: str) -> str:
    needed = next((LEVEL_NAMES[r] for r in LEVEL_NAMES if is_allowed(r, tool)), None)
    if needed is None:
        return f"'{tool}' is not available"
    return (
        f"'{tool}' needs {needed} access, and this connection has "
        f"{level_name(principal.role) or 'no'} access. Your human can change it "
        f"{where_level_is_set(principal)}"
    )


def check_permission(principal: Principal | None, tool: str) -> Principal:
    if principal is None:
        raise PermissionDeniedError("not authenticated")
    if off_its_role(principal):
        raise PermissionDeniedError("this connection only works through its named role")
    if outside_its_role(principal, tool):
        if tool in AGENT_ROLE_MAIL_TOOLS and principal.grant_id is not None:
            raise PermissionDeniedError(
                f"'{tool}' is not available through a named role unless your human lets the "
                "role message their other assistants (Bot RBAC Connections, Roles)"
            )
        if tool in LIST_ONLY_TOOLS:
            raise PermissionDeniedError(f"'{tool}' only works through a file list's address")
        raise PermissionDeniedError(f"'{tool}' is not available through a named role")
    if _switched_off(principal, tool):
        raise PermissionDeniedError(
            f"'{tool}' is switched off for this app; your human can turn it on in Bot RBAC "
            "under Connections, Assistants"
        )
    if not is_allowed(principal.role, tool):
        raise PermissionDeniedError(_level_refusal(principal, tool))
    if _app_only(principal, tool):
        raise PermissionDeniedError(
            f"'{tool}' is only for an app connected by signing in"
            + (
                ", with its switch turned on for it in Bot RBAC Connections"
                if tool in APP_ONLY_TOOLS
                else ""
            )
            + "; an API token cannot use it"
        )
    missing = _needs_permission(principal, tool)
    if missing:
        raise PermissionDeniedError(
            f"'{tool}' needs the {missing} permission, which is off for this connection; "
            "your human can turn it on in Bot RBAC Connections"
        )
    # Last: an app that may never use a tool is not told when it opens.
    closed = closed_now(principal, tool)
    if closed is not None:
        raise OutsideHoursError(closed)
    return principal


# What an assistant does about an error, beside its `error` code: one word to act on.
SHOW_URL = "show_url"  # show approval_url to the human, wait, then retry
TELL_HUMAN = "tell_human"  # only the human (or nobody) can change this: say what happened
FIX_ARGUMENTS = "fix_arguments"  # change the call, or use the tool the message names
RETRY_LATER = "retry_later"  # the same call may work after a wait
REAUTHORIZE = "reauthorize"  # the human connects the service, or signs in, again
ERROR_ACTIONS: tuple[str, ...] = (SHOW_URL, TELL_HUMAN, FIX_ARGUMENTS, RETRY_LATER, REAUTHORIZE)

_CODE_ACTIONS: dict[str, str] = {
    "access_required": SHOW_URL,
    "gmail_drafts_not_granted": REAUTHORIZE,
    "google_calendar_events_not_granted": REAUTHORIZE,
    "notion_cannot_create": REAUTHORIZE,
    "onedrive_read_only": REAUTHORIZE,
    "outlook_calendar_events_not_granted": REAUTHORIZE,
    "outlook_drafts_not_granted": REAUTHORIZE,
    "not_connected": REAUTHORIZE,
    "twitter_cannot_engage": REAUTHORIZE,
    "twitter_cannot_post": REAUTHORIZE,
    "unauthenticated": REAUTHORIZE,
    **dict.fromkeys(
        (
            "busy",
            "checked_out",
            "checkout_unknown",
            "gmail_unavailable",
            "google_calendar_unavailable",
            "keys_daily_limit",
            "limit_unavailable",
            "onedrive_locked",
            "onedrive_unavailable",
            "outlook_calendar_unavailable",
            "outlook_unavailable",
            "retry",
            "unavailable",
            "upload_busy",
            "upload_unavailable",
            "upstream_error",
            "vault_unavailable",
            "drive_unavailable",
        ),
        RETRY_LATER,
    ),
    **dict.fromkeys(
        (
            "already_paired",
            "ambiguous",
            "attachment_too_large",
            "attachment_type_mismatch",
            "attachment_type_unsupported",
            "attachments_too_large",
            "body_too_large",
            "chunk_conflict",
            "direct_unavailable",
            "idempotency_conflict",
            "integrity_mismatch",
            "invalid_chunk",
            "invalid_cursor",
            "invalid_input",
            "invalid_state",
            "invalid_webhook_url",
            "invite_not_found",
            "missing_chunks",
            "name_taken",
            "not_a_request",
            "not_found",
            "not_your_step",
            "note_exists",
            "onedrive_changed",
            "own_drive",
            "plan_closed",
            "read_only",
            "shared_with_you",
            "task_closed",
            "task_exists",
            "thread_mismatch",
            "too_large",
            "too_many_attachments",
            "too_many_checkouts",
            "too_many_uploads",
            "unknown_tool",
            "upload_not_found",
            "upload_not_received",
            "version_conflict",
            "keys_not_found",
            # The message says which call gives a task that can be worked on.
            "lease_lost",
            "not_your_task",
            "task_not_open",
        ),
        FIX_ARGUMENTS,
    ),
}


def complete_error(payload: dict[str, Any]) -> dict[str, Any]:
    """`payload` with the four fields every error carries: `error`, `message`, `retryable`
    and `action`. What the payload already says is kept. `retryable` means the same call,
    unchanged and with nobody doing anything, may work later. A code with no action of
    its own is the human's to hear about: never a reason to loop."""
    code = str(payload.get("error") or "error")
    action = payload.get("action") or _CODE_ACTIONS.get(code)
    if action is None:
        if code.endswith(("_not_connected", "_reconnect")):
            action = REAUTHORIZE
        elif code.endswith("rate_limited"):
            action = RETRY_LATER
        else:
            action = TELL_HUMAN
    retryable = bool(payload.get("retryable", action == RETRY_LATER))
    if retryable and action == TELL_HUMAN:
        action = RETRY_LATER
    elif not retryable and action == RETRY_LATER:
        action = TELL_HUMAN  # it may have been done: a blind retry could do it twice
    message = payload.get("message") or f"The call failed ({code})."
    return {**payload, "error": code, "message": message, "retryable": retryable, "action": action}


class PayloadToolError(ToolError):
    """A tool error with a machine-readable payload (`{"error": code, "message": ...}`).

    `require` turns it into an error result that carries the payload as structuredContent,
    and keeps the text the MCP SDK always used (`Error executing tool <name>: <json>`), so
    clients that parse the text keep working.
    """

    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__(json.dumps(payload))
        self.payload = payload


def invalid_input(message: str, **extra: Any) -> PayloadToolError:
    """The refusal for an argument the caller can correct."""
    return PayloadToolError({"error": "invalid_input", "message": message, **extra})


class CodedToolError(ToolError):
    """A plain tool error that also has a stable code (`permission_denied`, `forbidden`,
    `invalid_input`, ...). The text is unchanged; `coded_error_result` adds the code as
    structuredContent, so an assistant can branch on it instead of parsing prose."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable

    def payload(self) -> dict[str, Any]:
        return complete_error(
            {"error": self.code, "message": str(self), "retryable": self.retryable}
        )


def coded_error_result(text: str, exc: CodedToolError) -> CallToolResult:
    """The error result for a CodedToolError: the text a client always saw, plus the
    machine-readable payload."""
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=exc.payload(),
        is_error=True,
    )


def payload_error_result(tool: str, payload: dict[str, Any]) -> CallToolResult:
    payload = complete_error(safe_labels(payload))
    return CallToolResult(
        content=[
            TextContent(type="text", text=f"Error executing tool {tool}: {json.dumps(payload)}")
        ],
        structured_content=payload,
        is_error=True,
    )


def access_required_result(payload: dict[str, Any]) -> CallToolResult:
    payload = complete_error(safe_labels(payload))
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload))],
        structured_content=payload,
        is_error=True,
    )


def _unencodable(value: Any, depth: int = 0) -> bool:
    """Whether any string in a tool's arguments holds a lone surrogate. Arguments nested
    deeper than any tool takes are not searched further: they count as holding one."""
    if isinstance(value, str):
        return has_half(value)
    if depth > 8:
        return isinstance(value, dict | list | tuple)
    if isinstance(value, dict):
        return any(_unencodable(v, depth + 1) for kv in value.items() for v in kv)
    if isinstance(value, list | tuple):
        return any(_unencodable(v, depth + 1) for v in value)
    return False


async def _record(**row: Any) -> None:
    """`audit(**row)`, off the event loop. The Activity row is a store round trip, and a
    tool's wrapper runs on the loop: written there, every other request this instance is
    serving waited for it (forty calls at once took forty round trips, one after another).

    It is awaited, so the row is written before the tool's answer goes out, and
    shielded, so a call that was cancelled (the client went away) is still recorded. The
    worker thread gets a copy of this call's context: the person, the app, the request id."""
    with anyio.CancelScope(shield=True):
        await anyio.to_thread.run_sync(functools.partial(_audit_row, row))


def _audit_row(row: dict[str, Any]) -> None:
    # Looked up when called, so a test that replaces `policy.audit` still sees every row.
    audit(**row)


def _caller(principal: Principal | None) -> dict[str, str | None]:
    """Who made a call, for its Activity row."""
    who = {
        "token_name": principal.token_name if principal else None,
        "role": str(principal.role) if principal else None,
    }
    if principal and principal.grant_id:
        # Which connection made the call: two apps may register the same name.
        who["app"] = app_tag(principal.grant_id)
    if principal and principal.workload:
        # Which agent of a trusted issuer (WAG): many agents share one connection.
        who["agent"] = principal.workload
    if principal and principal.agent_role:
        who["agent_role"] = principal.agent_role
    return who


async def record_bad_arguments(tool: str) -> None:
    """The Activity row of a call refused for its arguments before the tool's own wrapper ran
    (server.py). Nothing the caller sent is in it."""
    who = _caller(current_principal.get())
    await _record(tool=tool, decision="error", reason="invalid_input", **who)


async def _within_limits[R](
    principal: Principal | None,
    tool: str,
    fn: Callable[..., Awaitable[R]],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> R:
    """Run the tool within what its owner allowed this app (limits.py). Counted before the
    action, given back when it is refused or fails; bytes before they are handed over. The
    counting is store round trips, so it runs off the event loop. An app with no limit
    pays nothing: that there is none was read with its connection."""
    held = principal.limits if principal is not None else None
    if held is None:
        return await fn(*args, **kwargs)
    meter = Meter(held)
    kind = call_kind(tool, kwargs)
    # What a change or a message brings is written or sent: all of it counts, so that no
    # argument can be forgotten here. A file by upload_id is counted when its bytes are read
    # back (tools/uploads.py, service.py).
    inline = size_of(kwargs) if meter.counts_bytes and kind in (CHANGES, MESSAGES) else 0
    try:
        await anyio.to_thread.run_sync(meter.start, kind, inline)
        with metering(meter):
            result = await fn(*args, **kwargs)
        if meter.counts_bytes and (kind == READS or tool == "keys_call"):
            if isinstance(result, dict) and "download_url" in result:
                # A link to the whole file would hand over bytes nobody counted. Without it
                # the file is read a part at a time.
                result.pop("download_url")
                result.pop("download_expires_in_seconds", None)
            await anyio.to_thread.run_sync(meter.charge, BYTES, size_of(result))
        if tool == "check_messages" and isinstance(result, dict) and not result.get("unread_count"):
            # Nothing was there to read: looking is free, or waiting for mail used it all up.
            await anyio.to_thread.run_sync(meter.give_back)
        return result
    except Exception as exc:
        if not may_have_happened(exc):
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(meter.give_back)
        raise


def require(
    tool: str,
    *,
    on_scope_denied: ScopeDeniedHandler | None = None,
    on_onedrive_denied: OneDriveDeniedHandler | None = None,
) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
    """Wrap an async tool: check the caller's role, audit the call, and map errors.

    Role denials are plain errors. Scope denials (OutOfScopeError) become an
    `access_required` tool error with an approval link when `on_scope_denied` is set, and
    so do OneDrive refusals (`onedrive_not_allowed`) when `on_onedrive_denied` is set.
    The wrapper keeps the original signature (via functools.wraps) so the MCP SDK still
    generates the right input schema.
    """
    if tool not in ALL_TOOLS and tool not in _OPT_IN_NAMES:
        raise ValueError(
            f"tool {tool!r} is not in the role map: add it to VIEWER_TOOLS, EDITOR_TOOLS or "
            "ADMIN_TOOLS in policy.py"
        )

    def decorator(fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        @functools.wraps(fn)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            principal = current_principal.get()
            ids: dict[str, Any] = {
                k: kwargs.get(k) if isinstance(kwargs.get(k), str) else None
                for k in _AUDITED_ID_ARGS
            }
            who = _caller(principal)
            if principal is not None and principal.org:
                note_call(kwargs)
            named_role = principal.agent_role if principal else None
            try:
                check_permission(principal, tool)
            except OutsideHoursError as exc:
                await _record(tool=tool, decision="deny", reason=OUTSIDE_HOURS, **who, **ids)
                return payload_error_result(tool, exc.payload)  # type: ignore[return-value]
            except PermissionDeniedError as exc:
                await _record(tool=tool, decision="deny", reason=str(exc), **who, **ids)
                raise CodedToolError("permission_denied", f"Permission denied: {exc}") from None

            if arguments_were_cut.get() or _unencodable((args, kwargs)):
                # Half of a surrogate pair cannot be written as UTF-8: stored, it broke
                # every page and tool answer that later showed it, the other person's too.
                await _record(tool=tool, decision="deny", reason="invalid_input", **who, **ids)
                raise CodedToolError(
                    "invalid_input",
                    "Invalid input: the text holds a character that is not valid Unicode "
                    "(half of a surrogate pair), or is nested too deeply to check. Send it "
                    "again without that character.",
                )

            try:
                # Names and titles in the answer were written by other people and apps, and
                # stand outside the untrusted markers (untrusted.py).
                result = safe_labels(await _within_limits(principal, tool, fn, args, kwargs))
            except LimitError as exc:
                # The refusal that found the limit used up wrote its own Activity row: one,
                # however many calls follow it (limits.py).
                if exc.code != "limit_reached":
                    await _record(tool=tool, decision="deny", reason=exc.code, **who)
                return payload_error_result(tool, exc.payload())  # type: ignore[return-value]
            except OutOfScopeError as exc:
                await _record(tool=tool, decision="deny", reason="out_of_scope", **who, **ids)
                if named_role:
                    # No access request: approving one adds to the allowlist, not to the
                    # role, so the retry would be refused again. The owner edits the role.
                    raise CodedToolError(
                        "role_scope",
                        f"Forbidden: not available to the role '{named_role}'. "
                        "Your human chooses the role's files in Bot RBAC Connections.",
                    ) from None
                if on_scope_denied is None:
                    raise CodedToolError("forbidden", f"Forbidden: {exc}") from None
                try:
                    payload = await anyio.to_thread.run_sync(
                        on_scope_denied, exc.file_id, tool, who["token_name"]
                    )
                except Exception:
                    logger.exception("could not record an access request")
                    raise CodedToolError("forbidden", f"Forbidden: {exc}") from None
                return access_required_result(payload)  # type: ignore[return-value]
            except TrashedError as exc:
                await _record(tool=tool, decision="deny", reason="trashed", **who, **ids)
                raise CodedToolError("trashed", f"Not found: {exc}") from None
            except ForbiddenError as exc:
                await _record(tool=tool, decision="deny", reason=str(exc), **who, **ids)
                raise CodedToolError("forbidden", f"Forbidden: {exc}") from None
            except InvalidInputError as exc:
                await _record(tool=tool, decision="error", reason=str(exc), **who, **ids)
                raise CodedToolError("invalid_input", f"Invalid input: {exc}") from None
            except PayloadToolError as exc:
                reason = str(exc.payload.get("error") or "error")
                decision: Decision = "deny" if reason in DENIED_PAYLOAD_CODES else "error"
                if reason in LIMIT_CODES:
                    # Somebody else's limit on what they share. Without the file, so that
                    # many refusals are one row (store.records.ActivityLog).
                    ids = dict.fromkeys(ids)
                await _record(tool=tool, decision=decision, reason=reason, **who, **ids)
                if reason == "onedrive_not_allowed":
                    item_id = exc.payload.get("file_id")
                    # A named role gets no request, as for Drive above.
                    if on_onedrive_denied is not None and not named_role and item_id:
                        try:
                            denied = await anyio.to_thread.run_sync(
                                on_onedrive_denied, str(item_id), tool, who["token_name"]
                            )
                        except Exception:
                            logger.exception("could not record a OneDrive access request")
                            denied = None
                        if denied is not None:
                            return access_required_result(denied)  # type: ignore[return-value]
                return payload_error_result(tool, exc.payload)  # type: ignore[return-value]
            except ToolError as exc:
                await _record(tool=tool, decision="error", reason=str(exc), **who, **ids)
                raise
            except BotNotConnectedError as exc:
                await _record(tool=tool, decision="error", reason="bot_not_connected", **who, **ids)
                raise CodedToolError("not_connected", exc.user_message) from None
            except DriveNoAnswerError as exc:
                await _record(tool=tool, decision="error", reason="drive_no_answer", **who, **ids)
                logger.warning("tool %s: Google Drive did not answer", tool)
                # A create is not marked retryable: the file may be there already.
                raise CodedToolError(
                    "upstream_error", str(exc), retryable=not exc.maybe_done
                ) from None
            except NotionApiError as exc:
                await _record(tool=tool, decision="error", reason="notion_error", **who, **ids)
                logger.warning("tool %s: %s", tool, exc)
                if getattr(exc, "code", "") == "validation_error":
                    # On API version 2022-06-28, a database with more than one data source
                    # answers with a validation error.
                    raise CodedToolError(
                        "notion_unsupported",
                        "Notion refused that request. A database with more than one data "
                        "source can't be read yet.",
                    ) from None
                raise CodedToolError(
                    "upstream_error",
                    "Notion request failed. Try again in a moment.",
                    retryable=True,
                ) from None
            except OneDriveApiError as exc:
                await _record(tool=tool, decision="error", reason="onedrive_error", **who, **ids)
                logger.warning("tool %s: %s", tool, exc)
                raise CodedToolError(
                    "upstream_error",
                    "OneDrive request failed. Try again in a moment.",
                    retryable=True,
                ) from None
            except TwitterApiError as exc:
                await _record(tool=tool, decision="error", reason="twitter_error", **who, **ids)
                logger.warning("tool %s: %s", tool, exc)
                raise CodedToolError(
                    "upstream_error",
                    "X request failed. Try again in a moment.",
                    retryable=True,
                ) from None
            except GmailApiError as exc:
                await _record(tool=tool, decision="error", reason="gmail_error", **who, **ids)
                logger.warning("tool %s: %s", tool, exc)
                raise CodedToolError(
                    "upstream_error",
                    "Gmail request failed. Try again in a moment.",
                    retryable=True,
                ) from None
            except CalendarApiError as exc:
                await _record(
                    tool=tool, decision="error", reason="google_calendar_error", **who, **ids
                )
                logger.warning("tool %s: %s", tool, exc)
                raise CodedToolError(
                    "upstream_error",
                    "Google Calendar request failed. Try again in a moment.",
                    retryable=True,
                ) from None
            except OutlookApiError as exc:
                await _record(tool=tool, decision="error", reason="outlook_error", **who, **ids)
                logger.warning("tool %s: %s", tool, exc)
                raise CodedToolError(
                    "upstream_error",
                    "Outlook request failed. Try again in a moment.",
                    retryable=True,
                ) from None
            except Exception as exc:
                await _record(tool=tool, decision="error", reason=type(exc).__name__, **who, **ids)
                if is_connection_ended(exc):
                    # Google refused to renew the Drive connection: only the human
                    # reconnecting fixes it, as the Files page says too. Expected, so
                    # a warning with no traceback (as errors.report_exception does).
                    logger.warning("tool %s: Google ended the Drive connection", tool)
                    raise CodedToolError("not_connected", DRIVE_CONNECTION_ENDED) from None
                logger.exception("tool %s failed", tool)
                if is_drive_unavailable(exc):
                    # Google's token service was down or busy: a later try works.
                    raise CodedToolError(
                        "upstream_error", DRIVE_UNAVAILABLE, retryable=True
                    ) from None
                # Not retryable: an unexpected failure is as likely a bug as a blip, and
                # an agent told to retry would loop on a bug.
                raise CodedToolError(
                    "internal_error",
                    "The request failed on the server. Do not keep retrying: tell your "
                    "human it failed (the server's logs have the cause)." + reference_note(),
                ) from None
            if tool == "request_access" and not ids.get("request_id") and isinstance(result, dict):
                # Lets Activity name the row from the request ("asked for … budget sheet").
                rid = result.get("request_id")
                ids["request_id"] = rid if isinstance(rid, str) else None
            if tool in ("start_upload", "onedrive_start_upload") and isinstance(result, dict):
                # Ties the start, the pieces and the finish of one upload together in the log.
                uid = result.get("upload_id")
                ids["upload_id"] = uid if isinstance(uid, str) else None
                if not ids.get("parent_id") and isinstance(result.get("parent_id"), str):
                    ids["parent_id"] = result["parent_id"]
            if tool in NEW_ITEM_TOOLS and isinstance(result, dict):
                # The new file, so Activity can name what was written.
                fid = result.get("id")
                if isinstance(fid, str) and not ids.get("file_id"):
                    ids["file_id"] = fid
            if tool == "vault_save" and isinstance(result, dict):
                # The new item, so the row says which one was saved.
                saved = result.get("id")
                ids["item_id"] = saved if isinstance(saved, str) else None
            if tool == "notion_create_page" and isinstance(result, dict):
                # The new page, next to the parent it was asked for (parent_page_id).
                pid = result.get("id")
                ids["page_id"] = pid if isinstance(pid, str) else None
            if tool == "twitter_create_post" and isinstance(result, dict):
                # The new post, next to the post it replies to (reply_to).
                new_post = result.get("id")
                ids["post_id"] = new_post if isinstance(new_post, str) else None
            note_result(tool, result)
            await _record(tool=tool, decision="allow", reason="ok", **who, **ids)
            return result

        setattr(wrapper, GUARDED_ATTR, tool)
        return wrapper

    return decorator

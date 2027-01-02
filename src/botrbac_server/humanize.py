"""Plain-language views for the dashboard: timestamps, assistant names, activity records.

Nothing here reads the store or Drive. The dashboard gathers names (from the person's own
lists and requests) and passes them in, so the audit log itself still holds only ids.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from markupsafe import Markup

from .audit import app_tag, caller_agent, caller_country, token_tag
from .events.log import EVENTS
from .mcp_oauth import principal_name
from .store import ALL_ASSISTANTS, utc_now
from .untrusted import quoted

# ---- time ------------------------------------------------------------------------


def parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def readable_utc(moment: datetime) -> str:
    """ "Nov 19, 2026, 23:58 UTC": shown until ui.js switches it to the reader's time zone."""
    return f"{moment:%b} {moment.day}, {moment.year}, {moment:%H:%M} UTC"


def when(value: Any, empty: str = "—", date_only: bool = False) -> Markup:
    """A <time> element for a stored ISO timestamp. ui.js turns it into local or relative
    time (or a local calendar date with `date_only`); without JavaScript the readable UTC
    text stays."""
    moment = parse_ts(value)
    if moment is None:
        return Markup("{}").format(value if isinstance(value, str) and value else empty)
    iso = moment.isoformat(timespec="seconds").replace("+00:00", "Z")
    text = readable_utc(moment)
    if date_only:
        day = f"{moment:%b} {moment.day}, {moment.year}"
        return Markup('<time datetime="{}" data-time="date" title="{}">{}</time>').format(
            iso, text, day
        )
    return Markup('<time datetime="{}" data-time title="{}">{}</time>').format(iso, text, text)


def human_size(size: int | None) -> str:
    if size is None:
        return ""
    value = float(size)
    for unit in ("bytes", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(value)} {unit}" if unit == "bytes" else f"{value:.1f} {unit}"
        value /= 1024
    return ""


# ---- who -------------------------------------------------------------------------


def app_names(grants: Any) -> dict[str, str]:
    """Activity and requests record an OAuth app as `oauth:<slug>`. Map that back to the
    name the person gave it, or else the name they saw when they chose Allow. The key comes
    from the registered name, which a rename does not change.

    Each connection is also there under its own tag (`app:<tag>`), so a request that says
    which one made it names that one. Two that show the same name get when each was
    connected added there."""
    names: dict[str, str] = {}
    grants = list(grants or [])
    shown = [str(getattr(g, "client_name", "") or "").strip() for g in grants]
    for grant, own in zip(grants, shown, strict=True):
        grant_id = str(getattr(grant, "id", "") or "")
        if grant_id and own:
            tag = app_tag(grant_id)
            if [n.casefold() for n in shown].count(own.casefold()) > 1:
                day = parse_ts(getattr(grant, "created_at", None))
                since = f"connected {day:%b} {day.day}, {day.year}, " if day else ""
                own = f"{own} ({since}{tag[:4]})"
            names[f"app:{tag}"] = own
    for grant in grants:
        name = str(getattr(grant, "client_name", "") or "").strip()
        registered = str(getattr(grant, "app_name", "") or "").strip() or name
        if name:
            names.setdefault(principal_name(registered), name)
    return names


def assistant_names(grants: Any, tokens: Iterable[str] = ()) -> dict[str, str]:
    """The same names by tag alone (auth.assistant_tag), API tokens included."""
    named = {token_tag(name): assistant_label(name) for name in tokens}
    for key, name in app_names(grants).items():
        if key.startswith("app:"):
            named[key.removeprefix("app:")] = name
    return named


def only_label(only: Iterable[str] | None, names: Mapping[str, str]) -> str:
    """Who an item on the Allowed list is open to (AllowEntry.only). "" when it is all."""
    if only is None:
        return ""
    known = sorted({names[tag] for tag in only if tag in names})
    if not known:
        return "Only an assistant you disconnected"
    if len(known) > 2:
        return f"Only {known[0]} and {len(known) - 1} more"
    return f"Only {' and '.join(known)}"


def _until_text(end: Any) -> str:
    moment = parse_ts(end)
    return f" until {readable_utc(moment)}" if moment is not None else ""


def who_has(entry: Any, names: Mapping[str, str]) -> str | Markup:
    """Who an item on the Allowed list (AllowEntry) is open to, and until when. "" when all
    assistants have it until the person removes it."""
    if entry is None or entry.only is None:
        return ""
    now = utc_now()
    ends = {tag: end for tag, end in entry.until if end > now and tag not in entry.only}
    everyone = ends.pop(ALL_ASSISTANTS, "")
    longer = [(end, tag) for tag, end in ends.items() if end > everyone]
    parts: list[str | Markup] = [only_label(entry.only, names)] if entry.only else []
    parts += [
        Markup("{} until {}").format(names.get(tag) or "an assistant you disconnected", when(end))
        for end, tag in sorted(longer)
    ]
    if everyone:
        parts.insert(0, Markup("All until {}").format(when(everyone)))
    elif parts and not entry.only:
        parts[0] = Markup("Only {}").format(parts[0])
    if not parts:
        last = max((end for _tag, end in entry.until), default="")
        return Markup("Ended {}").format(when(last)) if last else "Nobody"
    return Markup(", ").join(parts)


def requester_label(req: Any, apps: Mapping[str, str] | None = None) -> str:
    """Who filed an access request: the connection it was filed from when the request says
    which, else (an API token, or a request from before that was kept) by name."""
    tag = getattr(req, "app", None)
    named = assistant_label(getattr(req, "token_name", None), apps)
    if not tag or not apps:
        return named
    return apps.get(f"app:{tag}") or f"{named} (no longer connected)"


def assistant_label(token_name: Any, apps: Mapping[str, str] | None = None) -> str:
    """A person-facing name for the connection that made a call or a request."""
    raw = str(token_name or "").strip()
    if not raw:
        return "An assistant"
    if raw.startswith("guest:"):
        guest = raw.removeprefix("guest:")
        if guest.endswith(" (dashboard)"):
            return guest.removesuffix(" (dashboard)")
        return f"{guest}’s assistant"
    if raw.startswith("oauth:"):
        if apps and raw in apps:
            return apps[raw]
        return raw.removeprefix("oauth:").replace("_", " ").strip() or "An assistant"
    if raw.endswith("-tok"):
        role = raw.removesuffix("-tok").replace("_", " ").replace("-", " ").strip()
        return f"Your assistant ({role} token)" if role else "Your assistant"
    return raw


# ---- activity ----------------------------------------------------------------------

# (what it did, what it tried to do). {item} is the item's name, or a plain stand-in.
_TOOL_TEXT: dict[str, tuple[str, str]] = {
    "read_file": ("read {item}", "read {item}"),
    "download_file": ("downloaded {item}", "download {item}"),
    "get_metadata": ("looked at the details of {item}", "look at {item}"),
    "list_folder": ("opened {item}", "open {item}"),
    "search_files": ("searched your allowed files", "search your files"),
    "create_folder": ("created a folder in {item}", "create a folder in {item}"),
    "create_doc": ("created a document in {item}", "create a document in {item}"),
    "upload_file": ("uploaded a file to {item}", "upload a file to {item}"),
    "start_upload": ("started uploading a file to {item}", "upload a file to {item}"),
    "append_chunk": ("sent part of a file", "send part of a file"),
    "finish_upload": ("uploaded {item}", "finish uploading a file"),
    "cancel_upload": ("cancelled an upload", "cancel an upload"),
    "export_file": ("exported {item}", "export {item}"),
    "save_export": ("saved an export of {item}", "save an export of {item}"),
    "update_file_content": ("edited {item}", "edit {item}"),
    "rename_file": ("renamed {item}", "rename {item}"),
    "trash_file": ("moved {item} to the trash", "move {item} to the trash"),
    "request_access": ("asked for access to {item}", "ask for access to {item}"),
    "check_access_request": ("checked on an access request", "check on an access request"),
    "request_link": ("started a pairing", "start a pairing"),
    "list_links": ("checked its pairings", "check its pairings"),
    "list_allowed": ("checked what it can reach", "check what it can reach"),
    "send_message": ("sent a mailbox message", "send a mailbox message"),
    "reply": ("replied to a mailbox message", "reply to a mailbox message"),
    "list_inbox": ("read its mailbox", "read its mailbox"),
    "check_messages": ("checked for new mailbox messages", "check for new messages"),
    "get_thread": ("read a mailbox conversation", "read a mailbox conversation"),
    "mark_read": ("marked mailbox messages as read", "mark messages as read"),
    "list_attachments": ("listed the files on a mailbox conversation", "list message files"),
    "get_attachment": ("opened a file from a mailbox message", "open a file from a message"),
    # One row per file, beside the tool's own row (tools/mailbox.py audit_attachment).
    "attachments:send": ("attached {item} to a mailbox message", "attach {item} to a message"),
    "files:pass": ("passed {item} to another of your assistants", "pass {item} on"),
    "attachments:read": ("opened {item} from a mailbox message", "open {item} from a message"),
    "list_assistants": ("checked which assistants it can reach", "check its paired assistants"),
    "set_status": ("updated its status for your other assistants", "update its status"),
    "list_tasks": ("checked requests between your assistants", "check requests"),
    "search_messages": ("searched its mailbox", "search its mailbox"),
    "read_board": ("read a shared board", "read a shared board"),
    "write_board": ("wrote a note on a shared board", "write on a shared board"),
    "erase_board": ("erased a note from a shared board", "erase a shared board note"),
    "checkout": ("checked out a file or folder", "check out a file or folder"),
    "checkin": ("checked in a file or folder", "check in a file or folder"),
    "list_checkouts": ("looked at what is checked out", "look at what is checked out"),
    "start_plan": ("started a plan with another assistant", "start a plan"),
    "list_plans": ("checked plans between your assistants", "check plans"),
    "get_plan": ("read a plan", "read a plan"),
    "update_step": ("updated a step of a plan", "update a plan step"),
    "change_plan": ("changed a plan", "change a plan"),
    "find_tasks": ("looked at the shared tasks", "look at the shared tasks"),
    "add_task": ("added a shared task", "add a shared task"),
    "claim_task": ("took a shared task", "take a shared task"),
    "update_task": ("updated a shared task", "update a shared task"),
    "finish_task": ("finished a shared task", "finish a shared task"),
    "release_task": ("put a shared task back", "put a shared task back"),
    "cancel_task": ("cancelled a shared task", "cancel a shared task"),
    "set_alarm": ("set an alarm", "set an alarm"),
    "list_alarms": ("looked at its alarms", "look at its alarms"),
    "delete_alarm": ("deleted an alarm", "delete an alarm"),
    "watch_item": ("started watching an item", "watch an item"),
    "list_watches": ("looked at its watches", "look at its watches"),
    "stop_watch": ("stopped watching an item", "stop watching an item"),
    "create_handoff": ("wrote a handoff", "write a handoff"),
    "list_handoffs": ("looked at its handoffs", "look at its handoffs"),
    "get_handoff": ("read a handoff", "read a handoff"),
    "read_handoff_file": ("read a file of a handoff", "read a file of a handoff"),
    "edit_handoff_file": ("changed a file of a handoff", "change a file of a handoff"),
    "message_handoff": ("wrote in a handoff", "write in a handoff"),
    "return_handoff": ("returned a handoff", "return a handoff"),
    "get_webhook": ("checked its wake-up setting", "check its wake-up setting"),
    "set_webhook": ("changed its wake-up setting", "change its wake-up setting"),
    "clear_webhook": ("removed its wake-up setting", "remove its wake-up setting"),
    "events_poll": ("checked for {item}", "check for {item}"),
    "events_subscribe": ("asked to be told of {item}", "be told of {item}"),
    "events_unsubscribe": ("asked not to be told of {item} any more", "stop being told of {item}"),
    "events_deliver": ("was told of {item}", "be told of {item}"),
    "list_shared_with_me": (
        "looked at what people share with you",
        "look at what people share with you",
    ),
    "search_shared_files": (
        "searched files people share with you",
        "search files people share with you",
    ),
    "list_shared_folder": ("opened {item}", "open {item}"),
    "notion_list_pages": ("listed your allowed Notion pages", "list your Notion pages"),
    "notion_read_page": ("read a Notion page", "read a Notion page"),
    "notion_search": ("searched your allowed Notion pages", "search your Notion pages"),
    "notion_create_page": ("created a Notion page", "create a Notion page"),
    "onedrive_list_folder": ("listed your allowed OneDrive files", "list your OneDrive files"),
    "onedrive_read_file": ("read a OneDrive file", "read a OneDrive file"),
    "onedrive_download_file": ("downloaded a OneDrive file", "download a OneDrive file"),
    "onedrive_search": ("searched your allowed OneDrive files", "search your OneDrive files"),
    "onedrive_create_folder": ("created a OneDrive folder", "create a OneDrive folder"),
    "onedrive_upload_file": ("added a file to OneDrive", "add a file to OneDrive"),
    "onedrive_start_upload": (
        "started adding a file to OneDrive",
        "add a file to OneDrive",
    ),
    "onedrive_update_file": ("changed a OneDrive file", "change a OneDrive file"),
    "onedrive_rename_file": ("renamed a OneDrive item", "rename a OneDrive item"),
    "twitter_list_allowed": ("listed your allowed X accounts", "list your X accounts"),
    "twitter_read_timeline": ("read posts on X", "read posts on X"),
    "twitter_read_post": ("read a post on X", "read a post on X"),
    "twitter_search": ("searched your allowed X accounts", "search your X accounts"),
    "twitter_create_post": ("posted on X for you", "post on X for you"),
    "twitter_like": ("liked a post on X for you", "like a post on X for you"),
    "twitter_repost": ("reposted a post on X for you", "repost a post on X for you"),
    "gmail_list_allowed": ("listed your allowed Gmail labels", "list your Gmail labels"),
    "gmail_search": ("searched your allowed Gmail labels", "search your Gmail"),
    "gmail_read_message": ("read an email", "read an email"),
    "gmail_read_thread": ("read an email conversation", "read an email conversation"),
    "outlook_list_allowed": ("listed your allowed Outlook folders", "list your Outlook folders"),
    "outlook_search": ("searched your allowed Outlook folders", "search your Outlook"),
    "outlook_read_message": ("read an Outlook email", "read an Outlook email"),
    "outlook_read_thread": ("read an Outlook conversation", "read an Outlook conversation"),
    "outlook_create_draft": ("saved an Outlook draft", "save an Outlook draft"),
    "outlook_draft_reply": ("saved an Outlook reply draft", "save an Outlook reply draft"),
    "outlook_calendar_list_allowed": (
        "listed your allowed Outlook calendars",
        "list your Outlook calendars",
    ),
    "outlook_calendar_list_events": (
        "looked at your Outlook calendar",
        "look at your Outlook calendar",
    ),
    "outlook_calendar_read_event": ("read an Outlook event", "read an Outlook event"),
    "outlook_calendar_create_event": (
        "added an event to your Outlook calendar",
        "add an event to your Outlook calendar",
    ),
    "keys_list": ("listed your saved API keys", "list your saved API keys"),
    "keys_list_endpoints": (
        "looked at what one of your saved keys can call",
        "look at what one of your saved keys can call",
    ),
    "keys_call": ("called {item} with one of your saved keys", "call {item} with a saved key"),
    "keys_save_endpoint": (
        "wrote down the endpoint {item} for a saved key",
        "write down the endpoint {item} for a saved key",
    ),
    "keys_save_note": (
        "saved a note about a saved key’s API",
        "save a note about a saved key’s API",
    ),
    "gmail_create_draft": ("saved an email draft", "save an email draft"),
    "gmail_draft_reply": ("saved a reply draft", "save a reply draft"),
    "google_calendar_list_allowed": (
        "listed your allowed Google calendars",
        "list your Google calendars",
    ),
    "google_calendar_list_events": (
        "looked at your allowed Google calendars",
        "look at your Google calendars",
    ),
    "google_calendar_read_event": ("read a calendar event", "read a calendar event"),
    "google_calendar_create_event": (
        "added an event to your Google Calendar",
        "add an event to your Google Calendar",
    ),
    "vault_list": ("looked at the names in your Vault", "look at your Vault"),
    "vault_read": ("read a value from your Vault", "read a value from your Vault"),
    "vault_save": ("saved an item in your Vault", "save an item in your Vault"),
    "create_shared_doc": ("created a doc in {item}", "create a doc in {item}"),
    "create_shared_folder": ("created a folder in {item}", "create a folder in {item}"),
    "upload_shared_file": ("uploaded a file to {item}", "upload a file to {item}"),
    "update_shared_file": ("edited {item}", "edit {item}"),
    "rename_shared_file": ("renamed {item}", "rename {item}"),
    "send_file": ("sent {item}", "send {item}"),
    "ask_person": ("wrote a question for you to check", "write a question for someone"),
    "read_answer": ("checked for an answer to a question", "check for an answer"),
    "read_question": ("looked for questions to answer", "look for questions to answer"),
    "draft_answer": ("drafted an answer for you to check", "draft an answer"),
    "list_drops": ("listed files people sent you", "list files people sent you"),
    "read_drop": ("read a file someone sent you", "read a file someone sent you"),
    "download_drop": ("downloaded a file someone sent you", "download a file someone sent you"),
    "save_drop": ("saved a file someone sent you to Drive", "save a file to Drive"),
    "read_shared_file": ("read {item}", "read {item}"),
    "download_shared_file": ("downloaded {item}", "download {item}"),
}

# The assistant asking "anything new?" on a timer. Hidden unless asked for.
POLLING_TOOLS = frozenset(
    {
        "check_access_request",
        "check_messages",
        "list_inbox",
        "list_links",
        "get_webhook",
        "events_poll",
    }
)
_FOLDER_TOOLS = frozenset(
    {
        "list_folder",
        "create_folder",
        "create_doc",
        "upload_file",
        "start_upload",
        "list_shared_folder",
        "create_shared_doc",
        "create_shared_folder",
        "upload_shared_file",
    }
)
_ID_FIELDS = ("file_id", "folder_id", "parent_id")
# A `names` value meaning "the person's Drive has no such item" (looked up, not found).
MISSING = "\x00missing"


@dataclass(frozen=True)
class Badge:
    tone: str  # ok | bad | pending | "" (neutral)
    label: str
    mark: str


_ALLOWED = Badge("ok", "Allowed", "✓")
_BLOCKED = Badge("bad", "Blocked", "!")
_FAILED = Badge("bad", "Failed", "!")
_DONE = Badge("", "Done", "✓")
_SENT = Badge("ok", "Sent", "✓")
# Asked without a key and got the sign-in address: routine, so no warning colour.
_NO_KEY = Badge("", "Not signed in", "–")
# Calls that never pass the Allowed list get a word for what happened instead of
# "Allowed": mailbox and pairing calls, and list_allowed, which only reports it.
_MAIL_BADGES: dict[str, Badge] = {
    "list_allowed": _DONE,
    "send_message": _SENT,
    "reply": _SENT,
    "send_file": _SENT,
    "files:pass": _SENT,
    "request_link": Badge("pending", "Pairing", "\u25cf"),
    "list_links": _DONE,
    "list_inbox": _DONE,
    "check_messages": _DONE,
    "get_thread": _DONE,
    "mark_read": _DONE,
    "list_assistants": _DONE,
    "set_status": _DONE,
    "list_tasks": _DONE,
    "search_messages": _DONE,
    "read_board": _DONE,
    "write_board": _DONE,
    "erase_board": _DONE,
    "checkin": _DONE,
    "list_checkouts": _DONE,
    "start_plan": _SENT,
    "list_plans": _DONE,
    "get_plan": _DONE,
    "update_step": _DONE,
    "change_plan": _DONE,
    "find_tasks": _DONE,
    "add_task": _DONE,
    "claim_task": _DONE,
    "update_task": _DONE,
    "finish_task": _DONE,
    "release_task": _DONE,
    "cancel_task": _DONE,
    "set_alarm": _DONE,
    "list_alarms": _DONE,
    "delete_alarm": _DONE,
    "watch_item": _DONE,
    "list_watches": _DONE,
    "stop_watch": _DONE,
    "get_webhook": _DONE,
    "set_webhook": _DONE,
    "clear_webhook": _DONE,
    "events_poll": _DONE,
    "events_subscribe": _DONE,
    "events_unsubscribe": _DONE,
    "events_deliver": _SENT,
}


@dataclass(frozen=True)
class ActivityRow:
    ts: str
    who: str
    text: str
    badge: Badge
    group: str  # you | assistant | people | security
    attention: bool
    polling: bool
    detail: str
    # Where the person can change what blocked this call, and what the link says.
    fix_href: str = ""
    fix_label: str = ""


def _item_id(record: Mapping[str, Any]) -> str | None:
    for key in _ID_FIELDS:
        value = record.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def item_id(record: Mapping[str, Any]) -> str | None:
    """The file, folder or page a record is about, if it names one."""
    return _item_id(record)


def _quoted(name: str) -> str:
    return f"“{name}”"


def _item_text(
    record: Mapping[str, Any],
    names: Mapping[str, str],
    request_names: Mapping[str, str],
    tool: str = "",
) -> str:
    filename = record.get("name")
    if tool in ("keys_call", "keys_save_endpoint"):
        # The method and the path template the assistant named: names, never values.
        method, path = record.get("method"), record.get("path")
        if isinstance(method, str) and isinstance(path, str) and method and path:
            return f"{method} {path}"
        return "an API"
    if tool.startswith("events_"):
        event = EVENTS.get(str(record.get("about") or ""))
        host = record.get("host")
        what = f"an event ({event.title})" if event else "an event"
        return f"{what} at {host}" if isinstance(host, str) and host else what
    if tool in ("attachments:send", "attachments:read") and isinstance(filename, str):
        # The file's own (cleaned) name, written on the person's Activity only.
        return _quoted(" ".join(filename.split())[:120]) if filename.strip() else "a file"
    if tool == "send_file" and isinstance(filename, str) and filename.strip():
        # On the sender's own Activity only: what left, and how big it was.
        size = record.get("size")
        shown = f" ({human_size(int(size or 0))})" if str(size or "").isdigit() else ""
        return _quoted(" ".join(filename.split())[:120]) + shown
    item = _item_id(record)
    if item and names.get(item) == MISSING:
        kind = "a folder" if tool in _FOLDER_TOOLS else "a file"
        return f"{kind} that isn\u2019t in your Drive"
    if item and names.get(item):
        return _quoted(names[item])
    rid = record.get("request_id")
    if isinstance(rid, str) and request_names.get(rid):
        return _quoted(request_names[rid])
    if tool == "list_folder" and not item:
        return "the items you allowed"
    if tool == "request_access" and not item:
        return "something in your Drive"
    if tool in _FOLDER_TOOLS:
        return "a folder"
    return "a file" if item or tool else "an item"


# Where a refused Drive file's Activity row sends the person. The Activity page swaps it
# for the request when one is still waiting (pages/requests.py).
FILES_FIX_HREF = "/files"


def _deny_fix(reason: str, guest: bool, named_role: str) -> tuple[str, str]:
    """(href, link text) for a refusal the person can lift on the dashboard, or ("", "")."""
    if guest:
        return "", ""
    if reason == "out_of_scope":
        if named_role:
            return (
                f"/connections#role-card-{named_role}",
                f"Change the files on the list {named_role}",
            )
        return FILES_FIX_HREF, "Choose what is allowed"
    if reason.startswith("keys_") or reason == "access_required":
        return "/files?tab=vault", "Open the Vault"
    if "switched off for this app" in reason:
        return "/connections#assistants", "Turn it on for this assistant"
    if reason == "outside_hours":
        return "/connections#hours", "Change its hours"
    if reason == "events_host_waiting":
        return "/activity?tab=mailbox#wake-asks", "Allow or deny it"
    if (
        reason.startswith("role ")
        or "may not call" in reason
        or " access, and this connection has " in reason
    ):
        return "/connections#assistants", "Change what this assistant can do"
    return "", ""


_EVENT_DENIALS = {
    "events_not_allowed": "it can’t use the tool that reads it",
    "events_needs_app": "only an app you connected by signing in can",
    "events_host_waiting": "you have not allowed that web address",
    "events_access_ended": "its access ended, so nothing more is sent",
}


def _deny_why(reason: str, guest: bool, named_role: str = "") -> str:
    if reason == "out_of_scope" and named_role:
        return f"it isn’t on the file list {named_role}"
    if "not available through a named role" in reason:
        return "that tool can’t be used through a file list"
    if "switched off for this app" in reason:
        return "that part is switched off for this assistant"
    if reason == "outside_hours":
        return "it was outside the hours you set"
    if reason in _EVENT_DENIALS:
        return _EVENT_DENIALS[reason]
    if reason == "limit_reached":
        return "the limit they set was reached"
    if reason == "limit_unavailable":
        return "the limit on it could not be checked"
    if reason in ("out_of_scope",):
        return "it isn’t on your Allowed list"
    if reason == "access_required" or reason.startswith("keys_"):
        return _REFUSALS.get(reason, "it isn’t allowed")
    if reason == "not_shared":
        return "it isn’t on your Sharing list"
    if reason == "not_linked":
        return "they aren’t paired with you"
    if reason == "own_drive":
        return "that is this account’s own Drive (use the normal tools)"
    if reason == "invalid_input":
        return "the request was not valid"
    if (
        reason.startswith("role ")
        or "may not call" in reason
        or " access, and this connection has " in reason
    ):
        return "that connection isn’t allowed to do that"
    if guest:
        return "it isn’t shared"
    return "it isn’t allowed"


# Error codes from the mailbox and shared-with-me tools (MailboxError / SharedAccessError
# payloads). These are refusals by this server, not Google Drive failures.
_REFUSALS = {
    "link_revoked": "that pairing is off",
    "link_pending": "that pairing isn’t on yet",
    "peer_mail_off": "assistants of different people can’t message each other",
    "link_expired": "that invite has expired",
    "waiting_for_human": "you have not let your assistants open that file yet",
    "not_linked": "you aren’t paired with that person",
    "not_paired": "you aren’t paired with that person",
    "invite_not_found": "that invite code wasn’t found",
    "invite_taken": "that invite was already used",
    "already_paired": "you’re already paired with that person",
    "waiting_for_peer": "the other person hasn’t joined yet",
    "rate_limited": "it was sending too much, too fast",
    "message_too_large": "the message was too long",
    "not_shared": "it isn’t shared with you",
    "not_found": "it wasn’t found",
    "webhooks_disabled": "wake-ups are turned off on this server",
    "events_not_delivered": "its web address did not take it, so it is tried again later",
    "not_allowed": "that Notion page isn’t allowed",
    "notion_not_connected": "Notion isn’t connected",
    "notion_reconnect": "Notion needs to be connected again",
    "notion_error": "Notion returned an error",
    "drive_no_answer": "Google Drive didn’t answer",
    "notion_cannot_create": "the Notion connection isn’t allowed to add pages",
    # No longer returned (rows can be added to a database); kept for older Activity rows.
    "notion_parent_unsupported": "pages can’t be added to a Notion database",
    "notion_create_refused": "Notion refused the new page",
    "notion_unavailable": "Notion didn’t answer; a page being added may or may not exist",
    "onedrive_not_allowed": "that OneDrive file isn’t allowed",
    "onedrive_not_connected": "OneDrive isn’t connected",
    "onedrive_reconnect": "OneDrive needs to be connected again",
    "onedrive_error": "OneDrive returned an error",
    "onedrive_unavailable": "Microsoft wasn’t answering",
    "onedrive_read_only": "OneDrive is connected for reading only",
    "onedrive_refused": "Microsoft refused the change",
    "onedrive_changed": "the OneDrive item changed meanwhile",
    "onedrive_full": "OneDrive is full",
    "onedrive_locked": "the OneDrive file was locked",
    "onedrive_unexpected": "Microsoft put the change somewhere unexpected",
    "name_taken": "that name is already taken",
    "twitter_not_allowed": "that X account or list isn’t allowed",
    "twitter_not_connected": "X isn’t connected",
    "twitter_reconnect": "X needs to be connected again",
    "twitter_error": "X returned an error",
    "twitter_rate_limited": "X was limiting calls",
    "twitter_search_unavailable": "X search isn’t available to this app",
    "twitter_cannot_post": "the X connection isn’t allowed to post",
    "twitter_cannot_engage": "the X connection isn’t allowed to like or repost",
    "twitter_action_off": "you haven’t turned that on for assistants on X",
    "twitter_post_refused": "X refused the post",
    "twitter_unavailable": "X didn’t answer; a post being made may or may not exist",
    "gmail_not_allowed": "that email isn’t under a label you allowed",
    "gmail_not_connected": "Gmail isn’t connected",
    "gmail_reconnect": "Gmail needs to be connected again",
    "gmail_drafts_not_granted": "you haven’t allowed Gmail drafts",
    "gmail_error": "Gmail returned an error",
    "gmail_rate_limited": "Gmail was limiting calls",
    "gmail_unavailable": "Google didn’t answer",
    "google_calendar_not_allowed": "that calendar or event isn’t one you allowed",
    "google_calendar_not_connected": "Google Calendar isn’t connected",
    "google_calendar_reconnect": "Google Calendar needs to be connected again",
    "google_calendar_events_not_granted": "you haven’t let assistants add calendar events",
    "google_calendar_not_owner": "events can only be added to a calendar you own",
    "google_calendar_unconfirmed": "Google didn’t confirm it; the event may or may not exist",
    "google_calendar_error": "Google Calendar returned an error",
    "google_calendar_rate_limited": "Google Calendar was limiting calls",
    "google_calendar_unavailable": "Google didn’t answer",
    "outlook_not_allowed": "that email isn’t in a folder you allowed",
    "outlook_not_connected": "Outlook isn’t connected",
    "outlook_reconnect": "Outlook needs to be connected again",
    "outlook_drafts_not_granted": "you haven’t allowed Outlook drafts",
    "outlook_error": "Outlook returned an error",
    "outlook_rate_limited": "Microsoft was limiting calls",
    "outlook_unavailable": "Microsoft didn’t answer",
    "outlook_calendar_not_allowed": "that calendar or event isn’t one you allowed",
    "outlook_calendar_not_owner": "that calendar isn’t one you can add events to",
    "outlook_calendar_unconfirmed": "Outlook didn’t confirm the event, so it may have been added",
    "outlook_calendar_not_connected": "Outlook Calendar isn’t connected",
    "outlook_calendar_reconnect": "Outlook Calendar needs to be connected again",
    "outlook_calendar_events_not_granted": "you haven’t allowed adding events",
    "outlook_calendar_rate_limited": "Microsoft was limiting calls",
    "outlook_calendar_unavailable": "Microsoft didn’t answer",
    "access_required": "it needs your approval first, on the key’s page in the Vault",
    "keys_read_only": "this assistant is read only, and that call changes data",
    "keys_endpoint_blocked": "you blocked that endpoint for the key",
    "keys_daily_limit": "the key reached its limit of calls for the day",
    "keys_too_many_waiting": "too many of the key’s endpoints are already waiting for you",
    "keys_not_found": "no key with that id is available to it",
    "keys_host_failed": "the API’s host could not be reached",
    "keys_unreadable": "the key’s stored value can’t be opened; save a new value for it",
    "keys_notes_full": "the key already has as many notes as it can hold",
    "keys_endpoints_full": "the key already has as many endpoints as it can hold",
    "vault_item_unavailable": "that Vault item is paused, ended or not there",
    "vault_rate_limited": "that Vault item was read too often this hour",
    "vault_item_unreadable": "that Vault item’s stored value couldn’t be read",
}


def _error_why(reason: str) -> str:
    if reason in ("bot_not_connected", "owner_not_signed_in"):
        return "Google Drive isn’t connected"
    if reason in ("invalid_input",) or reason.startswith(("file_id", "folder_id", "parent_id")):
        return "the request was not valid"
    if reason in _REFUSALS:
        return _REFUSALS[reason]
    if re.fullmatch(r"[a-z]+(_[a-z]+)+", reason):
        # Another stable error code from this server: say so instead of blaming Drive.
        return "this server refused it"
    return "Google Drive returned an error"


def _tool_row(
    record: Mapping[str, Any],
    names: Mapping[str, str],
    request_names: Mapping[str, str],
    apps: Mapping[str, str],
) -> ActivityRow:
    tool = str(record.get("tool") or "")
    decision = str(record.get("decision") or "")
    reason = str(record.get("reason") or "")
    guest = record.get("role") == "guest" or str(record.get("token_name") or "").startswith(
        "guest:"
    )
    via_dashboard = record.get("via") == "dashboard"
    who = assistant_label(record.get("token_name"), apps)
    named_role = record.get("agent_role")
    if isinstance(named_role, str) and named_role:
        # The call came in through a named role's address (agent_roles.py).
        who = f"{who} (file list {named_role})"
    done, attempt = _TOOL_TEXT.get(tool, ("used {item}", "use {item}"))
    item = _item_text(record, names, request_names, tool)
    owner = record.get("owner")
    if tool == "send_file":
        # The recipient's log says who sent it, never the name the sender chose for it.
        item = "a file" if guest or not owner else f"{item} to {owner}"
    elif isinstance(owner, str) and owner and not guest:
        # A shared tool on the reader's own log: the item is someone else's.
        item = "a folder" if tool == "list_shared_folder" else "a file"
        item = f"{item} {owner} shares with you"
    elif guest and decision == "allow":
        item = f"{item} from your Sharing list"
    if via_dashboard and guest:
        done = done.replace("its ", "their ")
    if guest and tool == "list_shared_with_me":
        # On the owner's log: the reader listed what this owner shares with them.
        done, attempt = "listed what you share with them", "list what you share with them"
    polling = tool in POLLING_TOOLS and decision == "allow"
    fix_href = fix_label = ""
    missing = names.get(_item_id(record) or "") == MISSING
    if tool == "request_access" and decision == "allow":
        text = f"{who} {done.format(item=item)}."
        badge = Badge("pending", "Asked", "\u25cf")
    elif decision == "allow":
        text = f"{who} {done.format(item=item)}."
        # "Allowed" means a file call passed the Allowed list. Mailbox and pairing calls
        # never touch that list, so they get a word for what happened instead.
        badge = _MAIL_BADGES.get(tool, _ALLOWED)
    elif decision == "deny" and missing:
        text = f"{who} tried to {attempt.format(item=item)}."
        badge = _BLOCKED
    elif decision == "deny":
        role_slug = named_role if isinstance(named_role, str) else ""
        why = _deny_why(reason, guest, role_slug)
        text = f"{who} tried to {attempt.format(item=item)}. Blocked: {why}."
        badge = _BLOCKED
        fix_href, fix_label = _deny_fix(reason, guest, role_slug)
    else:
        text = f"{who} couldn’t {attempt.format(item=item)}: {_error_why(reason)}."
        badge = _FAILED
    item_id = _item_id(record)
    detail = " · ".join(part for part in (tool, f"id {item_id}" if item_id else "", reason) if part)
    return ActivityRow(
        ts=str(record.get("ts") or ""),
        who=who,
        text=text,
        badge=badge,
        group="people" if guest else "assistant",
        attention=decision in ("deny", "error"),
        polling=polling,
        detail=detail,
        fix_href=fix_href,
        fix_label=fix_label,
    )


_ROLE_WORDS = {
    "viewer": "read only",
    "editor": "read and edit",
    "admin": "full access",
}


def _x_actions_changed(on: Any, off: Any) -> str:
    """ ": turned on post, reply; turned off search" from a twitter_actions record."""
    parts = []
    for word, raw in (("turned on", on), ("turned off", off)):
        names = [n for n in str(raw or "").split(",") if n and n != "-"]
        if names:
            parts.append(f"{word} {', '.join(names)}")
    return ": " + "; ".join(parts) if parts else ""


# What a person did in an organization (org_pages.py), on their own Activity.
_ORG_WORDS = {
    "org_create": "you created it",
    "org_invite": "you invited someone",
    "org_cancel_invite": "you cancelled an invite",
    "org_join": "you joined",
    "org_leave": "you left",
    "org_move": "you moved someone",
    "org_edit_member": "you changed someone’s title or admin right",
    "org_remove": "you removed someone",
    "org_hand_over": "you handed over the top place",
    "org_settings": "you changed its settings",
    "org_assign": "you assigned a connection",
    "org_unassign": "you removed a connection",
    "org_export": "you exported activity",
    "org_delete": "you deleted it",
}


_PAUSED = {
    "limit": "what was allowed is used up",
    "time": "its time is over",
    "loop": "the two assistants went round in circles",
}
_ENDED = {
    "unpaired": "you are no longer paired",
    "disconnected": "an assistant or an account it needs was disconnected",
    "time": "nobody sent it",
}


def _files(count: object) -> str:
    return "1 file" if str(count) == "1" else f"{count or 'some'} files"


def _whose(record: Mapping[str, Any], person: str) -> str:
    """The assistant a row is about. Another person chose the name of theirs, so it is quoted
    and never begins the sentence."""
    name = str(record.get("assistant") or "")
    if not person:
        return name or "An assistant"
    return f"{person}’s assistant" + (f" {quoted(name)}" if name else "")


def _shared_list_row(record: Mapping[str, Any], item: str) -> ActivityRow:
    """What happened on a task list shared with another person (handoffs/shared.py `row`)."""
    action, reason = str(record.get("action") or ""), str(record.get("reason") or "")
    person = str(record.get("person") or "someone")
    who = _whose(record, person if record.get("whose") == "them" else "")
    it = f"the task list you share with {person}"
    off, asks = Badge("", "Ended", "–"), Badge("", "Waiting", "–")
    paused = {
        "limit": "what was allowed is used up",
        "loop": "the two sides went round in circles",
        "tasks": "all the tasks for one day were added",
    }.get(reason, "it needs you")
    ended = "The time was over for" if reason == "time" else "Stopped:"
    texts: dict[str, tuple[str, Badge]] = {
        "handoff_list_on": (f"You set up your half of {it}.", _ALLOWED),
        "handoff_list_began": (f"Both halves are on: {it} started.", _ALLOWED),
        "handoff_list_ended": (f"{ended} {it}.", off),
        "handoff_list_task": (f"{who} added a task to {it}.", _DONE),
        "handoff_list_claimed": (f"{who} took a task from {it}.", _DONE),
        "handoff_list_done": (f"{who} finished a task on {it}.", _DONE),
        "handoff_list_read": (f"{who} read {item} for a task on {it}.", _DONE),
        "handoff_list_edit": (f"{who} changed {item} for a task on {it}.", _DONE),
        "handoff_list_refused": (
            f"{who} asked for a file that its task on {it} does not open. It was refused.",
            _BLOCKED,
        ),
        "handoff_list_held": (
            f"Something your assistant wrote for {it} waits for you. It was not sent.",
            asks,
        ),
        "handoff_list_sent": (f"You sent what was waiting for {it}.", _DONE),
        "handoff_list_asked": (
            f"A task on {it} names a file that nobody handed over. It waits for you.",
            asks,
        ),
        "handoff_list_files": (
            f"You added {_files(record.get('count'))} to a task on {it}.",
            _ALLOWED,
        ),
        "handoff_list_no": (f"You said no to a task on {it} that asked for a file.", _DONE),
        "handoff_list_stuck": (
            f"A task on {it} was taken several times and nothing was done. It waits for you.",
            asks,
        ),
        "handoff_list_kept": (f"You let a task on {it} go on.", _ALLOWED),
        "handoff_list_dropped": (f"You ended a task on {it} that got nowhere.", _DONE),
        "handoff_list_full": (f"No room for more open tasks on {it}.", asks),
        "handoff_list_paused": (f"Paused: {it}, because {paused}.", asks),
        "handoff_list_more": (f"You let {it} go on.", _ALLOWED),
    }
    text, badge = texts.get(action, (f"Something changed on {it}.", _DONE))
    refused = record.get("decision") in ("deny", "error")
    return ActivityRow(
        ts=str(record.get("ts") or ""),
        who="Handoffs",
        text=text,
        badge=badge,
        group="security" if refused else "people",
        attention=refused,
        polling=False,
        detail=" · ".join(p for p in (action, reason) if p),
    )


def _handoff_row(record: Mapping[str, Any], item: str) -> ActivityRow:
    """What happened to a handoff (handoffs/service.py `_row`), for the person on one side of
    it. Names, addresses and ids are all the record has: never a title or anything written."""
    action, reason = str(record.get("action") or ""), str(record.get("reason") or "")
    person, sent = str(record.get("person") or ""), record.get("side") != "to"
    assistant = _whose(record, person if sent else "")
    on, isolated = record.get("state") == "on", record.get("state") == "isolated"
    if not person:
        this, it = "A handoff between your assistants", "a handoff between your assistants"
    elif sent:
        this, it = f"Your handoff to {person}", f"your handoff to {person}"
    else:
        this, it = f"The handoff from {person}", f"the handoff from {person}"
    off, asks = Badge("", "Ended", "–"), Badge("", "Waiting", "–")
    texts: dict[str, tuple[str, Badge]] = {
        "handoff_drafted": (f"{this} was drafted. Nothing was sent yet.", asks),
        "handoff_sent": (
            f"Your computer sent {person} a handoff without asking, as you allowed."
            if person and record.get("state") == "rule"
            else f"You sent {person} a handoff"
            + (
                (
                    ", with 1 file that looks like it holds a key or a password."
                    if str(record["count"]) == "1"
                    else f", with {record['count']} files that look like they hold a key "
                    "or a password."
                )
                if record.get("count")
                else "."
            )
            if person
            else "One of your assistants handed work to another.",
            _DONE,
        ),
        "handoff_received": (f"{person or 'Someone'} sent you a handoff.", asks),
        "handoff_link_used": (f"{person or 'Someone'} opened the link to your handoff.", _DONE),
        "handoff_accepted": (
            f"{this} was accepted" + (f" for {assistant}." if "assistant" in record else ".")
            if person
            else f"{assistant} took a handoff from another of your assistants.",
            _ALLOWED,
        ),
        "handoff_where": (
            f"The agent for {it} runs {'in the sandbox' if isolated else 'outside the sandbox'}, "
            "as that computer says.",
            _DONE,
        ),
        "handoff_next": (f"Your handoff went to the next person, {person}.", _DONE),
        "handoff_declined": (f"{this} was declined.", off),
        "handoff_cancelled": (
            f"{this} ended: {_ENDED[reason]}." if reason in _ENDED else f"{this} was stopped.",
            off,
        ),
        "handoff_expired": (f"{this} ended: its time was over.", off),
        "handoff_returned": (f"{this} came back with a result.", _DONE),
        "handoff_closed": (f"{this} is finished: the result was accepted.", _DONE),
        "handoff_again": (f"{this} went back for changes.", _DONE),
        "handoff_read": (f"{assistant} read {item} through {it}.", _DONE),
        "handoff_edit": (f"{assistant} changed {item} through {it}.", _DONE),
        "handoff_question": (f"You sent a question about {it}.", _DONE),
        "handoff_answered": (f"You answered a question about {it}.", _DONE),
        "handoff_held": (
            f"Something your assistant wrote for {it} waits for you. It was not sent.",
            asks,
        ),
        "handoff_held_sent": (f"You sent what was waiting for {it}.", _DONE),
        "handoff_paused": (f"{this} is paused: {_PAUSED.get(reason, 'it needs you')}.", asks),
        "handoff_more_asked": (
            f"{person or 'Someone'} asks for more than you let your assistant accept by itself.",
            asks,
        ),
        "handoff_more": (f"You allowed more time or use for {it}.", _ALLOWED),
        "handoff_files": (
            f"You added {_files(record.get('count'))} to {it}.",
            _ALLOWED,
        ),
        "handoff_free": (
            f"You turned Run freely {'on' if on else 'off'} for {it}.",
            _DONE,
        ),
        "handoff_free_pairing": (
            f"You turned Run freely {'on' if on else 'off'} with {person or 'someone'}.",
            _DONE,
        ),
        "handoff_refused": (
            f"An assistant asked for a file that {it} does not open. It was refused.",
            _BLOCKED,
        ),
        "handoff_file_no": (f"You did not add {item} to {it}.", _DONE),
        "handoff_file_lost": (f"A file that came with {it} could not be delivered.", _FAILED),
    }
    text, badge = texts.get(action, (f"{this} changed.", _DONE))
    refused = record.get("decision") in ("deny", "error")
    handoff_id = str(record.get("handoff_id") or "")
    return ActivityRow(
        ts=str(record.get("ts") or ""),
        who="Handoffs",
        text=text,
        badge=badge,
        group="security" if refused else "people" if person else "assistant",
        attention=refused,
        polling=False,
        detail=" · ".join(
            p for p in (action, f"id {handoff_id}" if handoff_id else "", reason) if p
        ),
    )


def _owner_row(
    record: Mapping[str, Any],
    names: Mapping[str, str],
    request_names: Mapping[str, str],
    apps: Mapping[str, str] | None = None,
) -> ActivityRow:
    action = str(record.get("action") or "")
    decision = str(record.get("decision") or "allow")
    reason = str(record.get("reason") or "")
    item = _item_text(record, names, request_names)
    if action.startswith("handoff_list_"):
        return _shared_list_row(record, item)
    if action.startswith("handoff_"):
        return _handoff_row(record, item)
    client = str(record.get("client") or "an assistant")
    role_words = _ROLE_WORDS.get(str(record.get("role")), "its access")
    notion_name = _quoted(str(record.get("name") or "Untitled"))
    vault_name = str(record.get("name") or "an item")
    # Records from before syncs existed have no `removed`: those only allowed accounts.
    x_synced = record.get("which") == "following" and "removed" in record
    person = str(record.get("person") or "Someone you are paired with")
    # A limit (limits.py): on an assistant, or on what a paired person may use.
    limited = (
        person if record.get("person") else (apps or {}).get(f"app:{record.get('app')}", client)
    )
    limit = str(record.get("limit") or "")
    terminals = str(record.get("terminals") or "0")
    terminals_part = f", {terminals} terminals" if terminals != "0" else ""
    key_endpoint = (
        f"{record.get('method') or ''} {record.get('path') or ''}".strip() or "an endpoint"
    )
    host = str(record.get("host") or "an address")
    texts: dict[str, tuple[str, Badge]] = {
        "login": ("You signed in.", _DONE),
        "sign_out_everywhere": ("You signed out of every browser.", _DONE),
        "download_data": ("You downloaded a copy of your data.", _DONE),
        "own_connector_off": (
            "You said your assistants’ own Google Drive connectors are off.",
            _DONE,
        ),
        "site_notice": (
            "You took down the notice to everyone."
            if record.get("state") == "removed"
            else "You posted a notice to everyone.",
            _DONE,
        ),
        "re_encrypt": (
            f"You moved {record.get('count') or 0} stored records to the current key.",
            _DONE,
        ),
        "logout": ("You signed out.", _DONE),
        "connect": ("You connected Google Drive.", Badge("ok", "Connected", "✓")),
        "disconnect": ("You disconnected Google Drive.", Badge("", "Disconnected", "–")),
        "grant": (
            f"You allowed {item} for "
            f"{'the assistant that asked' if record.get('only') else 'your assistants'}"
            f"{_until_text(record.get('until'))}.",
            _ALLOWED,
        ),
        "revoke": (
            f"You removed {item} from your assistants’ list.",
            Badge("", "Removed", "–"),
        ),
        "share_external": (
            f"You shared {item} with people you are paired with.",
            Badge("ok", "Shared", "✓"),
        ),
        "unshare_external": (
            f"You stopped sharing {item}.",
            Badge("", "Stopped sharing", "–"),
        ),
        "keep_out": (
            f"You removed {item} from an allowed folder. The folder stays allowed.",
            Badge("", "Removed", "–"),
        ),
        "put_back": (
            f"You put {item} back under its allowed folder.",
            _ALLOWED,
        ),
        "share_keep_out": (
            f"You stopped sharing {item}. The folder around it stays shared.",
            Badge("", "Stopped sharing", "–"),
        ),
        "share_put_back": (
            f"You put {item} back under its shared folder.",
            Badge("ok", "Shared", "✓"),
        ),
        "approve_request": (
            f"You approved a request for {item}.",
            Badge("ok", "Approved", "✓"),
        ),
        "deny_request": (f"You denied a request for {item}.", Badge("bad", "Denied", "✕")),
        "peer_request": (
            f"{person} sent you a request. It is on your Requests page.",
            Badge("pending", "Asked", "●"),
        ),
        "peer_request_sent": (f"You sent {person} a request.", _DONE),
        "approve_peer_request": (
            f"You approved a request from {person} for {item}.",
            Badge("ok", "Approved", "✓"),
        ),
        "deny_peer_request": (
            f"You denied a request from {person}.",
            Badge("bad", "Denied", "✕"),
        ),
        "ask_switch": (
            f"You turned {record.get('mode') or 'off'} Ask for {person}.",
            _DONE,
        ),
        "org_change": (
            f"Organization {record.get('name') or ''}".rstrip()
            + f": {_ORG_WORDS.get(str(record.get('mode')), 'you changed something')}.",
            _DONE,
        ),
        "ask_sent": (f"You sent {person} a question.", _SENT),
        "ask_dropped": (f"You did not send a question to {person}.", _DONE),
        "ask_received": (f"{person} asked you a question.", Badge("pending", "Asked", "●")),
        "ask_approved": (
            f"You let the file list {record.get('name') or ''} read a question from {person}.",
            _ALLOWED,
        ),
        "ask_answered": (f"You answered a question from {person}.", _SENT),
        "ask_declined": (
            f"You denied a question from {person}.",
            Badge("bad", "Denied", "✕"),
        ),
        "ask_answered_you": (f"{person} answered your question.", _DONE),
        "ask_declined_you": (
            f"{person} denied your question.",
            Badge("bad", "Denied", "✕"),
        ),
        "oauth_approve": (f"You connected {client}.", Badge("ok", "Connected", "✓")),
        "oauth_deny": (f"You denied a connection to {client}.", Badge("bad", "Denied", "✕")),
        "oauth_revoke": ("You disconnected an assistant.", Badge("", "Disconnected", "–")),
        "revoke_all": (
            f"You disconnected all your assistants ({record.get('apps') or 0} apps"
            f"{terminals_part}).",
            Badge("", "Disconnected", "–"),
        ),
        "oauth_ended": (
            {
                "expired": f"{client}’s connection ended: connections last 30 days. "
                "Connect it again to keep using it.",
                "evicted": f"{client} was disconnected to make room for a newer connection.",
            }.get(reason, f"{client} was disconnected."),
            Badge("", "Disconnected", "–"),
        ),
        "pairing_approve": ("You approved a pairing.", Badge("ok", "Approved", "✓")),
        "pairing_deny": ("You denied a pairing.", Badge("bad", "Denied", "✕")),
        "pairing_revoke": ("You turned off a pairing.", Badge("", "Turned off", "–")),
        "pairing_invite": ("You made a pairing invite.", _DONE),
        "pairing_join": ("You joined a pairing with an invite code.", _DONE),
        "pairing_cancel": ("You cancelled a pairing invite.", _DONE),
        "pairing_dismiss": ("You removed an ended pairing from your list.", _DONE),
        "pairing_purge": ("You deleted the stored messages of a pairing.", _DONE),
        "pairing_passing": (
            "You turned off passing files on a pairing."
            if record.get("mode") == "off"
            else "You turned on passing files on a pairing.",
            _DONE,
        ),
        "webhook_save": ("You saved an assistant’s wake-up.", _DONE),
        "webhook_remove": ("You removed an assistant’s wake-up.", Badge("", "Removed", "–")),
        "webhook_approve": ("You approved an assistant’s new wake-up address.", _DONE),
        "webhook_decline": (
            "You denied an assistant’s new wake-up address.",
            Badge("", "Denied", "–"),
        ),
        "events_host_approve": (f"You let an assistant get events at {host}.", _DONE),
        "events_host_deny": (
            f"You denied an assistant events at {host}.",
            Badge("", "Denied", "–"),
        ),
        "events_end": ("You ended an assistant’s events.", Badge("", "Ended", "–")),
        "webhook_move": ("You gave a wake-up to another assistant.", _DONE),
        "drop_opened": ("You let your assistants open a file someone sent you.", _ALLOWED),
        "drops_trusted": (
            f"You let your assistants open files from {person} without asking.",
            _ALLOWED,
        ),
        "drops_untrusted": (
            f"Your assistants can no longer open files from {person} without asking.",
            _DONE,
        ),
        "drop_deleted": ("You deleted a file someone sent you.", Badge("", "Deleted", "–")),
        "oauth_role": (f"You changed what {client} can do: {role_words}.", _DONE),
        "limit_set": (f"You set a limit for {limited}: {limit}", _DONE),
        "limit_cleared": (f"You removed the limit of {limited}.", Badge("", "Removed", "–")),
        "limit_more": (f"You allowed more to {limited}: {limit}", _ALLOWED),
        "limit_stopped": (f"You stopped {limited} at its limit.", Badge("", "Stopped", "–")),
        "hours_add": (
            f"You set hours for {client}: {record.get('name')}, {record.get('hours')}.",
            _DONE,
        ),
        "hours_remove": (
            f"You removed hours of {client}: {record.get('name')}, {record.get('hours')}.",
            Badge("", "Removed", "–"),
        ),
        "hours_clear": (
            f"You cleared all hours of {client}.",
            Badge("", "Removed", "–"),
        ),
        "oauth_rename": (
            f"You renamed {client} to {str(record.get('label') or client)}.",
            _DONE,
        ),
        "share_all": ("You shared your allowed items with the bot account.", _DONE),
        "notify_requests": (
            "You turned emails about access requests "
            f"{'off' if record.get('state') == 'off' else 'on'}.",
            _DONE,
        ),
        "task_lease": (
            f"You set how long an assistant holds a task to {record.get('minutes')} minutes.",
            _DONE,
        ),
        "task_cancel": ("You cancelled a shared task.", Badge("", "Cancelled", "–")),
        "alarm_paused": ("You paused an assistant’s alarm.", Badge("", "Paused", "–")),
        "alarm_resumed": ("You resumed an assistant’s alarm.", _DONE),
        "alarm_deleted": ("You deleted an assistant’s alarm.", Badge("", "Deleted", "–")),
        "watch_paused": ("You paused an assistant’s watch.", Badge("", "Paused", "–")),
        "watch_resumed": ("You resumed an assistant’s watch.", _DONE),
        "watch_deleted": ("You deleted an assistant’s watch.", Badge("", "Deleted", "–")),
        "role_save": (f"You saved the file list {record.get('name') or 'without a name'}.", _DONE),
        "role_delete": (
            f"You deleted the file list {record.get('name') or 'without a name'}.",
            Badge("", "Deleted", "–"),
        ),
        "notion_connect": ("You connected Notion.", Badge("ok", "Connected", "✓")),
        "notion_disconnect": ("You disconnected Notion.", Badge("", "Disconnected", "–")),
        "notion_allow": (
            f"You allowed the Notion page {notion_name} for your assistants.",
            _ALLOWED,
        ),
        "notion_remove": (
            f"You removed the Notion page {notion_name} from your assistants’ list.",
            Badge("", "Removed", "–"),
        ),
        "onedrive_connect": ("You connected OneDrive.", Badge("ok", "Connected", "✓")),
        "onedrive_disconnect": ("You disconnected OneDrive.", Badge("", "Disconnected", "–")),
        "onedrive_allow": (
            f"You allowed the OneDrive item {notion_name} for your assistants.",
            _ALLOWED,
        ),
        "onedrive_remove": (
            f"You removed the OneDrive item {notion_name} from your assistants’ list.",
            Badge("", "Removed", "–"),
        ),
        "twitter_connect": ("You connected X.", Badge("ok", "Connected", "✓")),
        "twitter_disconnect": ("You disconnected X.", Badge("", "Disconnected", "–")),
        "twitter_allow": (
            f"You allowed the X account or list {notion_name} for your assistants.",
            _ALLOWED,
        ),
        "twitter_remove": (
            f"You removed the X account or list {notion_name} from your assistants’ list.",
            Badge("", "Removed", "–"),
        ),
        "keys_limits": (
            f"You changed what the API key {notion_name} takes: "
            + ("every method" if record.get("limit") == "all" else "read calls")
            + f", at most {record.get('cap') or '?'} calls a day.",
            Badge("", "Changed", "✎"),
        ),
        "keys_lock": (
            f"You locked the API key {notion_name} to the endpoints already found.",
            Badge("", "Changed", "✎"),
        ),
        "keys_unlock": (
            f"You unlocked the API key {notion_name} for new endpoints.",
            Badge("", "Changed", "✎"),
        ),
        "keys_endpoint_approve": (f"You approved {key_endpoint} for a saved key.", _ALLOWED),
        "keys_endpoint_block": (
            f"You blocked {key_endpoint} for a saved key.",
            Badge("", "Blocked", "–"),
        ),
        "keys_endpoint_forget": (
            f"You forgot the blocked endpoint {key_endpoint} of a saved key.",
            Badge("", "Removed", "–"),
        ),
        "keys_note_remove": (
            "You removed an assistant’s note from a saved key.",
            Badge("", "Removed", "–"),
        ),
        "gmail_connect": ("You connected Gmail.", Badge("ok", "Connected", "✓")),
        "gmail_disconnect": ("You disconnected Gmail.", Badge("", "Disconnected", "–")),
        "gmail_allow": (
            f"You allowed the Gmail label {notion_name} for your assistants.",
            _ALLOWED,
        ),
        "gmail_remove": (
            f"You removed the Gmail label {notion_name} from your assistants’ list.",
            Badge("", "Removed", "–"),
        ),
        "google_calendar_connect": (
            "You connected Google Calendar.",
            Badge("ok", "Connected", "✓"),
        ),
        "google_calendar_disconnect": (
            "You disconnected Google Calendar.",
            Badge("", "Disconnected", "–"),
        ),
        "google_calendar_allow": (
            f"You allowed the Google calendar {notion_name} for your assistants.",
            _ALLOWED,
        ),
        "google_calendar_remove": (
            f"You removed the Google calendar {notion_name} from your assistants’ list.",
            Badge("", "Removed", "–"),
        ),
        "outlook_connect": ("You connected Outlook.", Badge("ok", "Connected", "✓")),
        "outlook_disconnect": ("You disconnected Outlook.", Badge("", "Disconnected", "–")),
        "outlook_allow": (
            f"You allowed the Outlook folder {notion_name} for your assistants.",
            _ALLOWED,
        ),
        "outlook_remove": (
            f"You removed the Outlook folder {notion_name} from your assistants’ list.",
            Badge("", "Removed", "–"),
        ),
        "outlook_calendar_connect": (
            "You connected Outlook Calendar.",
            Badge("ok", "Connected", "✓"),
        ),
        "outlook_calendar_disconnect": (
            "You disconnected Outlook Calendar.",
            Badge("", "Disconnected", "–"),
        ),
        "outlook_calendar_allow": (
            f"You allowed the Outlook calendar {notion_name} for your assistants.",
            _ALLOWED,
        ),
        "outlook_calendar_remove": (
            f"You removed the Outlook calendar {notion_name} from your assistants’ list.",
            Badge("", "Removed", "–"),
        ),
        "vault_terminal_read": (
            f"{record.get('computer') or 'An agent on one of your computers'} read "
            f"{vault_name} from your Vault.",
            Badge("", "Read", "✓"),
        ),
        "vault_add": (f"You added {vault_name} to your Vault.", _DONE),
        "vault_replace": (f"You saved a new value for {vault_name} in your Vault.", _DONE),
        "vault_describe": (f"You changed the description of {vault_name} in your Vault.", _DONE),
        "vault_pause": (f"You paused {vault_name} in your Vault.", Badge("", "Paused", "–")),
        "vault_resume": (f"You made {vault_name} in your Vault available again.", _DONE),
        "vault_readers": (
            f"You changed which assistants can read {vault_name} in your Vault.",
            _DONE,
        ),
        "vault_delete": (
            f"You deleted {vault_name} from your Vault.",
            Badge("", "Deleted", "–"),
        ),
        "twitter_import": (
            (
                f"You synced who you follow on X: {record.get('added') or 0} accounts allowed, "
                f"{record.get('removed') or 0} removed."
                if x_synced
                else f"You allowed {record.get('added') or 0} X accounts from "
                + (
                    "everyone you follow"
                    if record.get("which") == "following"
                    else "your followers"
                )
                + " for your assistants."
            ),
            _DONE if x_synced else _ALLOWED,
        ),
        "twitter_remove_accounts": (
            f"You removed all {record.get('removed') or 0} X accounts from your assistants’ list.",
            Badge("", "Removed", "–"),
        ),
        "twitter_actions": (
            "You changed what assistants may do on X"
            + _x_actions_changed(record.get("on"), record.get("off"))
            + ".",
            Badge("", "Changed", "✎"),
        ),
    }
    group = "you"
    if decision == "deny":
        group = "security"
        refused = {
            "login": "A sign-in was refused: that Google account isn’t allowed here.",
            "connect": (
                "Connecting Google Drive was refused: Google returned a different account."
            ),
            "csrf": "A form was refused because it didn’t come from this site.",
            "gmail_connect": (
                "Connecting Gmail was refused"
                + (
                    ": Google returned a different account."
                    if reason == "other_account"
                    # Nothing records "not_offered" any more (GMAIL_ALLOWED_ACCOUNTS was
                    # removed); kept so older Activity entries still read well.
                    else ": Gmail wasn’t offered to this account."
                    if reason == "not_offered"
                    else "."
                )
            ),
            "google_calendar_connect": (
                "Connecting Google Calendar was refused"
                + (": Google returned a different account." if reason == "other_account" else ".")
            ),
            "outlook_connect": "Connecting Outlook was refused.",
            "outlook_calendar_connect": "Connecting Outlook Calendar was refused.",
            "oauth_ended": (
                f"{client} was disconnected: a sign-in token was used twice, which means a "
                "copy of it may have been taken. Connect it again if it was yours."
            ),
            "limit_reached": f"{'An assistant' if limited == 'an assistant' else limited} used up "
            f"{record.get('ran_out')}. Your limit: {limit}",
            "terminal_refresh_reuse": (
                "A terminal’s sign-in token was used twice. If that terminal is yours and "
                "still works, it was a retry; otherwise disconnect it on the Terminal page."
            ),
            "activity_limited": (
                f"An assistant ({record.get('token_name') or 'an app'}) made so many calls "
                "this hour that only the first ones are listed here. If that is unexpected, "
                "disconnect it."
            ),
        }
        text = refused.get(action, f"Refused: {action.replace('_', ' ')}.")
        badge = _BLOCKED
    elif decision == "error":
        failed = {
            "grant": f"Allowing {item} failed: Google Drive returned an error.",
            "revoke": f"Removing {item} only partly worked: Google Drive returned an error.",
            "revoke_all": (
                f"Disconnecting all your assistants only partly worked: "
                f"{record.get('failed') or 'some'} could not be disconnected. Try again."
            ),
        }
        text = failed.get(action, f"Something failed: {action.replace('_', ' ')}.")
        badge = _FAILED
    else:
        text, badge = texts.get(action, (f"You: {action.replace('_', ' ')}.", _DONE))
    item_id = _item_id(record)
    detail = " · ".join(
        part for part in (action, f"id {item_id}" if item_id else "", reason) if part
    )
    return ActivityRow(
        ts=str(record.get("ts") or ""),
        who="You",
        text=text,
        badge=badge,
        group=group,
        attention=decision in ("deny", "error"),
        polling=False,
        detail=detail,
    )


def _caller(record: Mapping[str, Any]) -> str:
    """What a refused caller said about itself (audit.audit_auth_failure), as a clause.
    Its own words, so they are quoted, cut short and never more than a name."""
    agent = caller_agent(str(record.get("agent") or ""))
    country = caller_country(str(record.get("country") or ""))
    parts = []
    # The log keeps 120 characters; a row on the page shows the first 80, so one long
    # name cannot fill it.
    if agent:
        # Anyone can send any name: say so, so a line like "key leaked, revoke at …" reads
        # as the caller's claim, not as a notice from Bot RBAC.
        parts.append(f"it called itself {_quoted(agent[:80])}, unchecked")
    if country:
        parts.append(f"country {country}")
    return f" ({', '.join(parts)})" if parts else ""


def _no_key_row(record: Mapping[str, Any]) -> ActivityRow:
    """A request to the assistants' address that no key opened. With no key at all it is
    what every app (and every crawler and directory) sends first, to learn where to sign
    in: worth a line, not an alarm. A key that was presented and refused is the alarm."""
    reason = str(record.get("reason") or "")
    caller = _caller(record)
    if reason == "missing_token":
        text = (
            f"An app asked to connect without a key{caller}. Every app does this before "
            "it signs in. Nothing was shared."
        )
        badge = _NO_KEY
    elif reason == "invalid_token":
        text = f"An app tried to connect with a wrong or expired key{caller}. It was refused."
        badge = _BLOCKED
    else:  # rows written before the two were told apart
        text = "An app tried to connect with a missing, wrong or expired key."
        badge = _BLOCKED
    return ActivityRow(
        ts=str(record.get("ts") or ""),
        who="Unknown app",
        text=text,
        badge=badge,
        group="security",
        # Only a key that was presented and refused counts toward "Blocked": it may be
        # one of the person's own apps needing to sign in again, or someone guessing. The
        # log keeps one such row an hour, so a burst cannot drown out the other items.
        # Asking with no key is routine, and older rows do not say which they were.
        attention=reason == "invalid_token",
        polling=False,
        detail=reason,
    )


def describe(
    record: Mapping[str, Any],
    names: Mapping[str, str] | None = None,
    request_names: Mapping[str, str] | None = None,
    apps: Mapping[str, str] | None = None,
) -> ActivityRow:
    """One audit record as a sentence a person can read."""
    names = names or {}
    request_names = request_names or {}
    event = record.get("event")
    if event == "tool_call":
        return _tool_row(record, names, request_names, apps or {})
    if event == "owner":
        return _owner_row(record, names, request_names, apps)
    if event == "auth":
        role_text = {
            "unknown_role": "An assistant asked for a file list that does not exist. "
            "The call was refused.",
            "role_mismatch": "An assistant used its connection at an address it was not "
            "approved for. The call was refused.",
        }.get(str(record.get("reason") or ""))
        if role_text is None:
            return _no_key_row(record)
        return ActivityRow(
            ts=str(record.get("ts") or ""),
            who="An assistant",
            text=role_text,
            badge=_BLOCKED,
            group="security",
            # Refused already and nothing for the person to do, so it does not count
            # toward "Blocked" (these come in bursts and drowned out real items).
            attention=False,
            polling=False,
            detail=str(record.get("reason") or ""),
        )
    return ActivityRow(
        ts=str(record.get("ts") or ""),
        who="",
        text="Something happened.",
        badge=_DONE,
        group="you",
        attention=False,
        polling=False,
        detail=str(event or ""),
    )


ACTIVITY_FILTERS: dict[str, str] = {
    "all": "All",
    "attention": "Blocked",
    "assistant": "Assistants",
    "you": "Your changes",
}


def matches(row: ActivityRow, view: str, show_polling: bool) -> bool:
    if row.polling and not show_polling:
        return False
    if view == "attention":
        return row.attention
    if view == "assistant":
        return row.group in ("assistant", "people")
    if view == "you":
        return row.group == "you"
    return True


def group_repeats(rows: list[ActivityRow]) -> list[tuple[ActivityRow, int]]:
    """Fold back-to-back refused connection attempts ("An app tried to connect…" twelve
    times) into one row, with how many there were. The newest one's time is kept. Other
    rows stay one per event."""
    grouped: list[tuple[ActivityRow, int]] = []
    for row in rows:
        if grouped and row.group == "security":
            last, count = grouped[-1]
            if (last.text, last.badge, last.who) == (row.text, row.badge, row.who):
                grouped[-1] = (last, count + 1)
                continue
        grouped.append((row, 1))
    return grouped


def is_onedrive_record(record: Mapping[str, Any]) -> bool:
    """A OneDrive tool call or dashboard action: its ids are not Google Drive ids."""
    name = str(record.get("tool") or record.get("action") or "")
    return name.startswith("onedrive_")


def item_ids(records: Sequence[Mapping[str, Any]]) -> list[str]:
    """Ids from the person's own Drive that a page of records mentions (not other people's
    shared items, which carry `owner`)."""
    seen: list[str] = []
    for record in records:
        if record.get("owner") or is_onedrive_record(record):
            continue
        item = _item_id(record)
        if item and item not in seen:
            seen.append(item)
    return seen

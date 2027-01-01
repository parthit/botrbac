"""Turning templates into pages: the Jinja environment, `render` for signed-in pages,
`render_plain` for public ones, flash messages and the answer to a row action.

Everything a template prints passes `_no_bidi_controls`. The plain-language labels the
templates call (`request_headline`, `status_label`, `tool_label`) are here too, and are
registered on the environment at the bottom of the module.
"""

import json
import os
import re
import secrets
from collections.abc import Mapping
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .bridge.common import Access
from .config import DEFAULT_SOURCE_REPO, clean_source_repo
from .humanize import assistant_label, human_size, requester_label, when
from .observability import current_request_id
from .pages.common import ROLE_LABELS, describe_mime, icon_kind, shared_href
from .security_headers import PICKER_CSP, PICKER_TEMPLATES, direct_drop_csp
from .site_pages import faq_items, nav_pages
from .static_assets import SPECULATION_RULES_URL, TEMPLATES_DIR, asset_url
from .terminal.feature import epoch_iso
from .untrusted import MAX_NAME, safe_label


def source_link(repo: str) -> dict[str, str]:
    """The link to this deployment's code (SOURCE_REPO_URL) and what to call it."""
    repo = clean_source_repo(repo) or DEFAULT_SOURCE_REPO
    on_github = repo.lower().startswith("https://github.com/")
    if on_github:
        words = {
            "repo_name": "GitHub",
            "repo_title": "Bot RBAC on GitHub",
            "repo_view": "View on GitHub",
        }
    else:
        words = {
            "repo_name": "Source code",
            "repo_title": "Bot RBAC source code",
            "repo_view": "View the source code",
        }
    return {"repo_url": repo, **words}


# Characters that reorder the text around them when shown: the bidi embeddings and
# overrides (U+202A to U+202E) and isolates (U+2066 to U+2069). A file named
# "invoice" + U+202E + "gpj.exe" would otherwise read "invoiceexe.jpg" on the page where
# its owner is asked to approve it. Written as escapes so none is in this file.
_BIDI_CONTROLS = re.compile("[\u202a-\u202e\u2066-\u2069]")
# Half of a surrogate pair cannot be sent as UTF-8: one in a stored name would answer
# every page that shows it with an error. It is shown as the replacement character.
_SURROGATES = re.compile("[\ud800-\udfff]")


def _no_bidi_controls(value: Any) -> Any:
    """Every value a template prints, with those characters taken out. Names come from
    files, pages, apps and other people; none of them needs to reorder the page, and
    none may stop it from being sent."""
    if type(value) is str:
        if _BIDI_CONTROLS.search(value):
            value = _BIDI_CONTROLS.sub("", value)
        if _SURROGATES.search(value):
            value = _SURROGATES.sub("\ufffd", value)
    return value


_env = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=select_autoescape(["html"]),
    trim_blocks=True,
    lstrip_blocks=True,
    finalize=_no_bidi_controls,
)


def observability_on() -> bool:
    """Vercel Speed Insights and Web Analytics: on when running on Vercel, unless
    VERCEL_OBSERVABILITY is set to off. Their scripts are served by Vercel itself from
    /_vercel/..., on this site's own origin, so the CSP needs no new host."""
    if not os.environ.get("VERCEL", "").strip():
        return False
    flag = os.environ.get("VERCEL_OBSERVABILITY", "on").strip().lower()
    return flag not in {"0", "off", "false", "no"}


_env.globals["observability_on"] = observability_on
_env.globals["asset_url"] = lambda name: asset_url(name)
_env.globals["request_id"] = current_request_id
_env.globals["site"] = {
    "base_url": "",
    "contact": None,
    "claude_code": False,
    **source_link(DEFAULT_SOURCE_REPO),
}
_env.globals["site_nav"] = nav_pages
_env.globals["site_faq"] = faq_items


# ---- rendering helpers ----------------------------------------------------


def _csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


# A flash waits in the session cookie, and a browser drops a cookie over 4,096 bytes whole:
# the person would be signed out by a long file name. So a quoted name is cut, then the
# message, and older messages go first when the cookie would still be too large. The limit
# is on the session as JSON; base64 and the signature add about a third.
FLASH_NAME_MAX = 80
FLASH_MAX = 600
SESSION_JSON_MAX = 2700
_QUOTED = re.compile(rf"“([^”]{{{FLASH_NAME_MAX + 1},}})”")


def shortened(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def flash(request: Request, kind: str, message: str, field: str = "") -> None:
    """Say `message` at the top of the next page. `field` is the id of the box it is about,
    if there is one: ui.js repeats the message under it and moves there (fieldError)."""
    text = _QUOTED.sub(lambda m: f"“{shortened(m.group(1), FLASH_NAME_MAX)}”", message)
    messages = [
        *request.session.get("flash", []),
        [kind, shortened(text, FLASH_MAX), *([field] if field else [])],
    ][-5:]
    request.session["flash"] = messages

    def too_large() -> bool:
        return len(json.dumps(dict(request.session))) > SESSION_JSON_MAX

    while len(messages) > 1 and too_large():
        messages.pop(0)
    if too_large():
        messages[-1][1] = shortened(messages[-1][1], 160)


def wants_json(request: Request) -> bool:
    """True when ui.js submitted a row action in the background (Accept: application/json)."""
    return "application/json" in request.headers.get("accept", "")


def action_done(
    request: Request,
    kind: str,
    message: str,
    next_url: str,
    *,
    changed: bool | None = None,
    extra: dict[str, Any] | None = None,
    field: str = "",
) -> Response:
    """Finish a dashboard action that changes one row.

    ui.js sends these in the background and updates only the affected row, so it gets
    JSON back. A plain form POST (no JavaScript) still gets a flash and a redirect.
    `changed` says whether the row's state changed. It defaults to success, but a revoke
    can remove the item from the list and still report a Drive error. `extra` adds fields
    to the JSON answer only, such as a new count for a tab label on the page. `field` is
    the id of the box a refusal is about (flash).
    """
    if wants_json(request):
        # ui.js shows this as it is, outside any template: take out what templates take
        # out, so a file name cannot reorder the message.
        return JSONResponse(
            {
                "ok": kind == "ok",
                "kind": kind,
                "message": _no_bidi_controls(message),
                "changed": (kind == "ok") if changed is None else changed,
                **({"field": field} if field else {}),
                **(extra or {}),
            },
            status_code=200 if kind == "ok" else 400,
        )
    flash(request, kind, message, field)
    return RedirectResponse(next_url, status_code=303)


def render(request: Request, template: str, status_code: int = 200, **ctx: Any) -> HTMLResponse:
    owner = request.session.get("owner")
    admin_email = getattr(request.app.state, "owner_email", None)
    # Callers that already loaded the waiting-request count pass it. Otherwise use the
    # count stashed for this request. Rendering itself does not read the store.
    pending_count = ctx.pop("pending_count", None)
    if pending_count is None:
        pending_count = getattr(request.state, "pending_count", 0)
    reconsent = ctx.pop("reconsent", None)
    if reconsent is None:
        reconsent = getattr(request.state, "reconsent", False)
    # A page that asks for one decision (the consent page): no dashboard menu, and messages
    # left over from other pages stay in the session for the next ordinary page.
    focused = bool(ctx.pop("focused", False))
    ctx.setdefault("mailbox_count", getattr(request.state, "mailbox_count", 0))
    ctx.setdefault("own_pair_count", getattr(request.state, "own_pair_count", 0))
    ctx.setdefault("allow_count", getattr(request.state, "allow_count", None))
    ctx.setdefault("needs_assistant", getattr(request.state, "needs_assistant", False))
    ctx.setdefault("notion_tab", getattr(request.state, "notion_tab", False))
    ctx.setdefault("onedrive_tab", getattr(request.state, "onedrive_tab", False))
    ctx.setdefault("twitter_tab", getattr(request.state, "twitter_tab", False))
    ctx.setdefault("gmail_tab", getattr(request.state, "gmail_tab", False))
    ctx.setdefault("google_calendar_tab", getattr(request.state, "google_calendar_tab", False))
    ctx.setdefault("outlook_tab", getattr(request.state, "outlook_tab", False))
    ctx.setdefault("tabs_used", getattr(request.state, "tabs_used", ()))
    ctx.setdefault("twitter_post", getattr(request.app.state, "twitter_post", False))
    ctx.setdefault("twitter_engage", getattr(request.app.state, "twitter_engage", False))
    # Parts with an address inside another page, and their own place in the menu.
    tab = request.query_params.get("tab")
    ctx.setdefault("mailbox_part", getattr(request.app.state, "mailbox_part", False))
    ctx.setdefault("vault_part", getattr(request.app.state, "vault_part", False))
    ctx.setdefault("org_part", getattr(request.app.state, "org_part", False))
    ctx.setdefault("in_org", getattr(request.state, "in_org", False))
    ctx.setdefault("handoffs_part", getattr(request.app.state, "handoffs_part", False))
    ctx.setdefault("tasks_part", getattr(request.app.state, "tasks_part", False))
    ctx.setdefault("in_mailbox", request.url.path == "/activity" and tab == "mailbox")
    ctx.setdefault("in_vault", request.url.path == "/files" and tab == "vault")
    ctx.setdefault("terminal_tab", getattr(request.app.state, "terminal_tab", False))
    ctx.setdefault("notion_create", getattr(request.app.state, "notion_create", False))
    html = _env.get_template(template).render(
        request=request,
        owner=owner,
        is_admin=bool(owner and admin_email and owner == admin_email),
        csrf=_csrf_token(request) if owner else None,
        # A speculative prefetch (the browser guessing the next click) may never be shown,
        # so it leaves waiting messages in the session for the page that is.
        # (kind, message, field), the field empty where the message is about none.
        flashes=[(*note, "")[:3] for note in request.session.pop("flash", [])]
        if owner and not focused and not is_prefetch(request) and not is_peek(request)
        else [],
        focused=focused,
        nav=request.url.path,
        pending_count=pending_count,
        # Whether this page looked the counts up: only then may it set the app icon's number.
        counted=hasattr(request.state, "pending_count"),
        reconsent=reconsent,
        status_code=status_code,
        **ctx,
    )
    response = HTMLResponse(html, status_code=status_code)
    if owner and not focused:
        response.headers["speculation-rules"] = f'"{SPECULATION_RULES_URL}"'
    if template in PICKER_TEMPLATES and ctx.get("picker_ready"):
        response.headers["content-security-policy"] = PICKER_CSP.decode()
    elif template == "shared.html" and ctx.get("drops_store_host"):
        response.headers["content-security-policy"] = direct_drop_csp(ctx["drops_store_host"])
    return response


# A public page that reads the same for every visitor: the CDN in front of the app may
# keep it for five minutes and go on serving that copy while it fetches a new one, so a
# visitor or a crawler does not wait for the function (or its cold start). Browsers still
# ask every time (`max-age=0`). Only ever set on a response built without a session.
PUBLIC_PAGE_CACHE = "public, max-age=0, s-maxage=300, stale-while-revalidate=86400"


def cached_for_everyone[R: Response](response: R) -> R:
    """Mark a response that holds nothing about any one visitor as cacheable by the CDN.

    The caller answers for that: it must have built the response without reading the
    session. Reading it makes the session middleware add `Vary: Cookie` (and perhaps a
    cookie) after this returns, and the CDN then keeps nothing."""
    if response.status_code == 200:
        response.headers["cache-control"] = PUBLIC_PAGE_CACHE
    return response


def is_prefetch(request: Request) -> bool:
    """Whether the browser fetched this page ahead of a click it expects (Sec-Purpose)."""
    return "prefetch" in (request.headers.get("sec-purpose") or "")


def is_peek(request: Request) -> bool:
    """Whether ui.js fetched this page only to see what changed: nobody reads its messages."""
    return request.query_params.get("peek") == "1"


def render_plain(template: str, status_code: int = 200, **ctx: Any) -> HTMLResponse:
    ctx.setdefault("nav", "")
    html = _env.get_template(template).render(
        owner=None,
        csrf=None,
        flashes=[],
        focused=False,
        reconsent=False,
        pending_count=0,
        status_code=status_code,
        **ctx,
    )
    return HTMLResponse(html, status_code=status_code)


# How much of an assistant's description a headline repeats.
HEADLINE_WORDS = 80


def quoted_words(text: Any, limit: int = HEADLINE_WORDS) -> str:
    """Text an assistant wrote, for a sentence of ours: one line, in quotes it cannot close,
    at most `limit` characters."""
    words = safe_label(" ".join(str(text or "").split()), limit)
    return "“" + words.translate(_NO_QUOTES) + "”"


_NO_QUOTES = str.maketrans({c: "'" for c in '“”„‟"«»〝〞＂'})


def request_headline(
    req: Any, owner_meta: dict[str, Any] | None = None, apps: dict[str, str] | None = None
) -> str:
    """Plain-language summary of an access request. Technical fields stay out of this sentence."""
    who = requester_label(req, apps)
    name = None
    if owner_meta and owner_meta.get("name"):
        name = str(owner_meta["name"])
    elif getattr(req, "file_name", None):
        name = str(req.file_name)
    onedrive = getattr(req, "source", "") == "onedrive"
    item = name or ("something in your OneDrive" if onedrive else "something in your Drive")
    if name and onedrive:
        item = f"{name} in your OneDrive"
    elif not name and getattr(req, "description", None):
        # The assistant's own words: say so, quoted and cut short, as the Inbox does, so
        # made-up text is not read as a name the server looked up or as this app speaking.
        # The page shows all of it under "The assistant says it is".
        thing = "a OneDrive item" if onedrive else "a file"
        item = f"{thing} it describes as {quoted_words(req.description)}"
    # OneDrive tools say what they do the way the Drive ones do.
    tool = str(getattr(req, "tool", "") or "").removeprefix("onedrive_")
    if tool == "update_file":
        tool = "update_file_content"
    elif tool == "search":
        tool = "search_files"
    actions = {
        "read_file": f"read {item}",
        "get_metadata": f"see the details of {item}",
        "list_folder": f"list {item}",
        "search_files": "search your OneDrive" if onedrive else "search your Drive",
        "create_folder": f"create a folder in {item}",
        "create_doc": f"create a document in {item}",
        "upload_file": f"upload a file in {item}",
        "start_upload": f"upload a file in {item}",
        "export_file": f"export {item}",
        "save_export": f"save an export of {item}",
        "update_file_content": f"edit {item}",
        "rename_file": f"rename {item}",
        "trash_file": f"move {item} to trash",
        "request_access": f"use {item}",
    }
    action = actions.get(tool, f"use {item}")
    if str(getattr(req, "status", "pending") or "pending") != "pending":
        # Decided requests are history: "Grok asked to read notes.txt."
        return f"{who} asked to {action}."
    if tool == "request_access":
        return f"{who} is asking to {action}."
    return f"{who} wants to {action}."


def status_label(status: str | None) -> str:
    if not status:
        return ""
    labels = {
        "pending": "Waiting for you",
        "approved": "Approved",
        "denied": "Denied",
        "allow": "Allowed",
        "deny": "Denied",
        "error": "Error",
    }
    return labels.get(status, status.replace("_", " "))


def tool_label(tool: str) -> str:
    return {
        "read_file": "Read a file",
        "get_metadata": "See file details",
        "list_folder": "List a folder",
        "search_files": "Search",
        "create_folder": "Create a folder",
        "create_doc": "Create a document",
        "upload_file": "Upload a file",
        "start_upload": "Upload a file",
        "export_file": "Export a file",
        "save_export": "Export a file",
        "update_file_content": "Edit a file",
        "rename_file": "Rename a file",
        "trash_file": "Move to trash",
        "request_access": "Get access to it",
        "onedrive_list_folder": "List a OneDrive folder",
        "onedrive_read_file": "Read a OneDrive file",
        "onedrive_download_file": "Download a OneDrive file",
        "onedrive_search": "Search OneDrive",
        "onedrive_create_folder": "Create a OneDrive folder",
        "onedrive_upload_file": "Upload to OneDrive",
        "onedrive_start_upload": "Upload to OneDrive",
        "onedrive_update_file": "Edit a OneDrive file",
        "onedrive_rename_file": "Rename a OneDrive item",
    }.get(tool, "Use a file")


# The parts of a connection (policy.FEATURE_TOOLS), as the pages call them.
_PART_WORDS = {
    "shared": "Shared with me",
    "x": "X (Twitter)",
    "x_write": "Act on X for you",
    "gmail": "Gmail",
    "gmail_drafts": "Gmail drafts",
    "google_calendar": "Google Calendar",
    "google_calendar_events": "Add calendar events",
    "outlook": "Outlook",
    "outlook_drafts": "Outlook drafts",
    "outlook_calendar": "Outlook Calendar",
    "outlook_calendar_events": "adding Outlook events",
    "keys": "Keys",
    "vault": "Vault",
    "vault_save": "Save to Vault",
}


def access_text(access: Any) -> str:
    """What one assistant may do (bridge.common.Access), in the words of Connections."""
    if access is None:
        return "Not connected any more"
    level = ROLE_LABELS.get(access.level, "Unknown access")
    return f"{level}, only the file list “{access.agent_role}”" if access.agent_role else level


def access_more(access: Any, other: Any) -> str:
    """What `access` may do that `other` may not, as the end of "It may do more: …"."""
    if access is None or other is None:
        return "one of them is not connected any more"
    more = []
    if access.level != other.level and Access(other.level).lacks(Access(access.level)):
        more.append(f"its access is {ROLE_LABELS.get(access.level, 'unknown')}")
    if other.agent_role is not None and access.agent_role != other.agent_role:
        more.append(f"it is not limited to the file list “{other.agent_role}”")
    parts = [_PART_WORDS.get(p, p) for p in sorted(access.parts - other.parts)]
    if parts:
        more.append(f"it can use {', '.join(parts)}")
    return "; ".join(more) or "its access is not the same"


def started_text(by: Any) -> Markup:
    """How this person's side of a pairing began (PairingMixin._started_by). HTML: the time
    is a <time> element, and the assistant's own name is escaped."""
    by = by if isinstance(by, Mapping) else {}
    did = "Joined" if by.get("did") == "joined" else "Started"
    at = Markup(", {}").format(when(by["at"])) if by.get("at") else Markup("")
    how = by.get("how")
    if how == "assistant":
        name = safe_label(by.get("label"), MAX_NAME) or "Assistant"
        return Markup("{} by your assistant “{}”{}, not by you").format(did, name, at)
    if how == "token":
        return Markup("{} by a program with an API token{}, not by you").format(did, at)
    if how == "dashboard":
        return Markup("{} by you on the dashboard{}").format(did, at)
    return Markup("Not recorded")


# The extras by the names their boxes have on an assistant's card.
_EXTRA_NAMES = {
    "mailbox": "Mailbox",
    "attachments_send": "sending attachments",
    "attachments_read": "opening attachments",
    "teamwork": "plans, board and checkouts",
    "shared": "Shared with me",
    "x": "X",
    "x_write": "acting on X",
    "gmail": "Gmail",
    "gmail_drafts": "Gmail drafts",
    "google_calendar": "Google Calendar",
    "google_calendar_events": "adding calendar events",
    "outlook": "Outlook",
    "outlook_drafts": "Outlook drafts",
    "outlook_calendar": "Outlook Calendar",
    "outlook_calendar_events": "adding Outlook events",
    "keys": "Keys",
    "vault": "Vault",
    "vault_save": "saving to Vault",
    "tasks": "Shared tasks",
    "tasks_create": "adding tasks",
    "tasks_claim": "working on tasks without asking",
    "alarms": "alarms and watches",
    "handoffs": "handoffs",
    "handoffs_send": "handing work over",
}
# Ticked, but of no use to an assistant that may only read.
_EXTRAS_THAT_WRITE = frozenset(
    {
        "x_write",
        "gmail_drafts",
        "google_calendar_events",
        "outlook_drafts",
        "outlook_calendar_events",
        "vault_save",
    }
)


def _extra_name(part: str, role: str) -> str:
    name = _EXTRA_NAMES.get(part, part)
    if part in _EXTRAS_THAT_WRITE and role == "viewer":
        return f"{name} (needs Read and edit)"
    return name


_env.filters["extra_name"] = _extra_name
_env.globals["access_text"] = access_text
_env.globals["access_more"] = access_more
_env.globals["started_text"] = started_text
_env.globals["request_headline"] = request_headline
_env.globals["status_label"] = status_label
_env.globals["tool_label"] = tool_label
_env.globals["describe_mime"] = describe_mime
_env.globals["shared_href"] = shared_href
_env.globals["human_size"] = human_size
_env.globals["assistant_label"] = assistant_label
_env.globals["requester_label"] = requester_label
_env.filters["when"] = when


_H2 = re.compile(r'<h2 id="([^"]+)"[^>]*>(.*?)</h2>', re.S)
_TAGS = re.compile(r"<[^>]+>")


def headings(html: str) -> list[tuple[str, Markup]]:
    """The (id, text) of each <h2 id> in a guide's own template body, for its "On this page"
    list. Only our templates go through it, so their text is already escaped HTML."""
    return [(i, Markup(_TAGS.sub("", t).strip())) for i, t in _H2.findall(str(html))]  # noqa: S704


_env.filters["headings"] = headings
_env.filters["epoch"] = epoch_iso
_env.globals["icon_kind"] = icon_kind
_env.globals["role_labels"] = ROLE_LABELS

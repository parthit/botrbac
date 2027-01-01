"""Hours: when each connected assistant may use what it has (hours.py). One list and one
form on Connections: who, what and when. A rule is saved with the assistant's connection."""

import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from ..audit import audit_owner
from ..hours import ALL, ITEM_PREFIX, ONCE, REPEAT_WORDS, HoursError, item, new_window, utc_text
from ..item_vault import VaultItem
from ..policy import HOUR_PARTS
from .kit import FormHandler, Kit

BACK = "/connections#hours"
PART_WORDS = {
    ALL: "Everything",
    "files": "Files",
    "mailbox": "Mailbox",
    "shared": "Files shared with me",
    "x": "X (Twitter)",
    "gmail": "Gmail",
    "google_calendar": "Google Calendar",
    "outlook": "Outlook",
    "outlook_calendar": "Outlook Calendar",
    "keys": "API keys",
    "vault": "Vault",
    "tasks": "Shared tasks",
    "alarms": "Alarms and watches",
    "handoffs": "Handoffs",
}
# What a connection made with a file list's address can have at all.
FILE_LIST_PARTS = (ALL, "files", "mailbox")


@dataclass(frozen=True)
class HoursPages:
    hours_add: FormHandler
    hours_remove: FormHandler


def _still_off(app: Mapping[str, Any], what: str, entry: VaultItem | None) -> tuple[str, str]:
    """(why, where to change it) when the assistant could not use this even while the hours
    are open: hours only narrow, they turn nothing on. ("", "") when nothing is in the way."""
    part = what
    saves = app["features"].get("vault_save")
    if entry is not None:
        part = "keys" if entry.api else "vault"
        if entry.readers is not None and app["id"] not in entry.readers:
            return "Not chosen for this item", f"/files?tab=vault#vault-{entry.id}"
    # An app with only Save to Vault on still reads the items that name it.
    if part == "vault" and saves and (entry is None or entry.readers is not None):
        return "", ""
    if app["features"].get(part, True):
        return "", ""
    return f"{PART_WORDS[part]} is off for it", f"/connections#features-{app['id']}"


def hours_view(
    apps: Iterable[Mapping[str, Any]], vault_items: Iterable[VaultItem], parts: Iterable[str]
) -> dict[str, Any]:
    """The Hours tab: each rule with whether it is open now, and the form's choices.
    `apps` are the assistants' rows (settings.assistant_rows)."""
    now = time.time()
    items = {item(i.id): i for i in vault_items}
    rows = []
    for app in apps:
        for w in app["hours"].windows:
            entry = items.get(w.what)
            gone = w.what.startswith(ITEM_PREFIX) and entry is None
            opens = w.next_open(now)
            off, fix = ("", "") if gone else _still_off(app, w.what, entry)
            rows.append(
                {
                    "app": app,
                    "window": w,
                    "what": entry.name if entry else PART_WORDS.get(w.what, "A deleted item"),
                    "open": w.is_open(now),
                    "opens_at": utc_text(opens) if opens is not None else None,
                    "off": off,
                    "fix": fix,
                    # Without its last hours the thing is usable at any time again.
                    "last": sum(1 for o in app["hours"].windows if o.what == w.what) == 1,
                }
            )
    zones = [r["window"].tz for r in rows]
    return {
        "hours_rows": rows,
        "hours_unreadable": [a for a in apps if a["hours"].unreadable],
        "hours_parts": [(name, PART_WORDS[name]) for name in (ALL, "files", *parts)],
        "hours_items": [(what, i.name) for what, i in items.items()],
        "hours_repeats": REPEAT_WORDS,
        "hours_once": ONCE,
        "hours_tz": zones[-1] if zones else "UTC",
    }


def hours_pages(kit: Kit) -> HoursPages:
    ctx = kit.ctx
    action_done = kit.action_done
    blocking = kit.blocking

    def words_for(what: str) -> str | None:
        """What a rule is about, as the page says it, or None when there is no such thing."""
        if what.startswith(ITEM_PREFIX):
            found = ctx.item_vault and ctx.item_vault.get(what.removeprefix(ITEM_PREFIX))
            return found.name if found else None
        return PART_WORDS[what] if what == ALL or what in HOUR_PARTS else None

    async def hours_add(request: Request, form: dict[str, str]) -> Response:
        email = str(request.session.get("owner") or "")
        grant_id, what = form.get("grant_id") or "", form.get("what") or ""

        def add() -> tuple[str, str, str]:
            apps = ctx.mcp_oauth
            grants = apps.list_grants(email) if apps is not None else []
            grant = next((g for g in grants if g.id == grant_id), None)
            if apps is None or grant is None:
                raise HoursError("That assistant is not connected.")
            about = words_for(what)
            if about is None:
                raise HoursError("Choose what the hours are for.")
            if grant.agent_role and what not in FILE_LIST_PARTS:
                raise HoursError(f"{grant.client_name} is on a file list, so it can’t use that.")
            window = new_window(
                what,
                form.get("start") or "",
                form.get("end") or "",
                form.get("tz") or "",
                form.get("repeat") or "",
                form.get("date") or "",
                now=time.time(),
            )
            if not apps.add_window(grant.id, email, window):
                raise HoursError("That assistant is not connected.")
            return grant.client_name, about, window.words()

        try:
            name, about, when = await blocking(add)
        except HoursError as exc:
            return action_done(request, "error", str(exc), BACK, changed=False, field=exc.field)
        audit_owner("hours_add", grant=grant_id[-5:], client=name, name=about, hours=when)
        return action_done(request, "ok", f"Saved. {name}, {about}: {when}.", BACK)

    async def hours_remove(request: Request, form: dict[str, str]) -> Response:
        """Remove one rule, or (no `window`) every rule of an assistant whose saved hours
        can't be read."""
        email = str(request.session.get("owner") or "")
        grant_id, window_id = form.get("grant_id") or "", form.get("window") or ""

        def remove() -> tuple[str, str, str] | None:
            apps = ctx.mcp_oauth
            grants = apps.list_grants(email) if apps is not None else []
            grant = next((g for g in grants if g.id == grant_id), None)
            if apps is None or grant is None:
                return None
            if not window_id:
                if not grant.hours.unreadable:
                    return None
                return (grant.client_name, "", "") if apps.clear_hours(grant.id, email) else None
            gone = apps.remove_window(grant.id, email, window_id)
            if gone is None:
                return None
            return grant.client_name, words_for(gone.what) or "a deleted item", gone.words()

        removed = await blocking(remove)
        if removed is None:
            return action_done(request, "ok", "Those hours were already gone.", BACK, changed=False)
        name, about, when = removed
        if about:
            audit_owner("hours_remove", grant=grant_id[-5:], client=name, name=about, hours=when)
        else:
            audit_owner("hours_clear", grant=grant_id[-5:], client=name)
        return action_done(request, "ok", f"Removed hours of {name}.", BACK)

    return HoursPages(hours_add=hours_add, hours_remove=hours_remove)

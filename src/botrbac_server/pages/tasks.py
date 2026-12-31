"""Tasks: the work a person's assistants share, their alarms and watches, and who listens for
which events. The person sees all of it here and stops any of it."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from ..audit import app_tag, audit_owner
from ..auth import current_actor
from ..bridge.common import MailboxError
from ..humanize import app_names
from ..leases import LEASE_LEAST, LEASE_MOST
from ..tasks import FINAL
from .kit import FormHandler, Handler, Kit

TASKS, ALARMS, EVENTS = "/tasks", "/tasks?tab=alarms", "/tasks?tab=events"
# Each state in words, with its pill. The list keeps this order.
STATES = {
    "blocked": ("Blocked", "bad"),
    "held": ("Waiting for you", "pending"),
    "working": ("Working", "ok"),
    "open": ("Open", ""),
    "waiting": ("Needs another task first", ""),
    "done": ("Done", "ok"),
    "failed": ("Failed", "bad"),
    "cancelled": ("Cancelled", ""),
}
SERVICES = {
    "drive": "Google Drive",
    "onedrive": "OneDrive",
    "notion": "Notion",
    "gmail": "Gmail",
    "outlook": "Outlook",
}
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


@dataclass(frozen=True)
class TaskPages:
    tasks_page: Handler
    task_cancel: FormHandler
    lease_save: FormHandler
    alarm_act: FormHandler


def rings(alarm: Mapping[str, Any]) -> str:
    """How often an alarm rings, as a person says it."""
    repeat = alarm.get("repeat")
    if not repeat:
        return "Once"
    if "every_minutes" in repeat:
        minutes = repeat["every_minutes"]
        for size, one, many in ((1440, "day", "days"), (60, "hour", "hours")):
            if minutes % size == 0:
                count = minutes // size
                return f"Every {one}" if count == 1 else f"Every {count} {many}"
        return f"Every {minutes} minutes"
    days = repeat["days"]
    on = "Every day" if len(days) == 7 else ", ".join(DAYS[day] for day in days)
    return f"{on} at {repeat['at']}, {alarm['zone']}"


def task_rows(tasks: Iterable[Mapping[str, Any]], names: Mapping[str, str]) -> list[dict[str, Any]]:
    """Tasks as the page lists them: what goes on first, then what is over."""
    order = list(STATES)
    rows = []
    for task in tasks:
        words, css = STATES[task["state"]]
        rows.append(
            {
                **task,
                "words": words,
                "css": css,
                "over": task["state"] in FINAL,
                "last": task["notes"][-1] if task["notes"] else None,
                "file_names": [names.get(one, one) for one in task["files"]],
            }
        )
    rows.sort(key=lambda row: len(order) if row["over"] else order.index(row["state"]))
    return rows


def task_pages(kit: Kit) -> TaskPages:
    ctx = kit.ctx
    blocking = kit.blocking
    action_done = kit.action_done
    render = kit.render

    def item_names(services: Iterable[str]) -> dict[str, str]:
        """What the allowed items of these services are called, by id."""
        names: dict[str, str] = {}
        for service in services:
            owner = ctx if service == "drive" else getattr(ctx, service, None)
            if owner is not None:
                entries = owner.allowlist.entries().values()
                names |= {e.id: e.name for e in entries if e.name}
        return names

    def load(email: str, tab: str) -> dict[str, Any]:
        grants = ctx.mcp_oauth.list_grants(current_actor.get()) if ctx.mcp_oauth else []
        known = app_names(grants)
        called = {g.id: known.get(f"app:{app_tag(g.id)}", g.client_name) for g in grants}
        feature = "alarms" if tab == "alarms" else "tasks"
        page: dict[str, Any] = {
            "on": any(g.features.get(feature) and not g.agent_role for g in grants),
            "assistants": bool(grants),
        }
        if tab == "alarms":
            watches = ctx.monitors.overview(email) if ctx.monitors is not None else []
            alarms = ctx.clocks.overview(email) if ctx.clocks is not None else []
            names = item_names({w["service"] for w in watches})
            page["alarms"] = [
                {**a, "who": called.get(a["grant"], a["assistant"]), "rings": rings(a)}
                for a in alarms
            ]
            page["watches"] = [
                {
                    **w,
                    "who": called.get(w["grant"], w["assistant"]),
                    "service_name": SERVICES.get(w["service"], w["service"]),
                    "item_name": names.get(w["item"]) or w["item"],
                }
                for w in watches
            ]
        elif tab == "events":
            sent = ctx.events.subscriptions(email) if ctx.events is not None else []
            asked = ctx.events.polls(email, called) if ctx.events is not None else {}
            page["listeners"] = [
                {
                    "id": grant,
                    "who": who,
                    "sent": [s for s in sent if s["grant"] == grant],
                    "asked": asked.get(grant, []),
                }
                for grant, who in called.items()
                if grant in asked or any(s["grant"] == grant for s in sent)
            ]
        else:
            tasks = ctx.tasks.overview(email)
            names = item_names({"drive"}) if any(t["files"] for t in tasks) else {}
            rows = task_rows(tasks, names)
            page["open"] = [row for row in rows if not row["over"]]
            page["over"] = [row for row in rows if row["over"]]
            if page["on"]:
                page["lease_minutes"] = ctx.tasks.lease_minutes(email)
        return page

    async def tasks_page(request: Request) -> Response:
        email = str(request.session.get("owner") or "")
        wanted = request.query_params.get("tab")
        tab = wanted if wanted in ("alarms", "events") else "tasks"
        page = await blocking(load, email, tab)
        return render(
            request, "tasks.html", tab=tab, lease_least=LEASE_LEAST, lease_most=LEASE_MOST, **page
        )

    async def task_cancel(request: Request, form: dict[str, str]) -> Response:
        email = str(request.session.get("owner") or "")
        task = form.get("task") or ""
        try:
            title = await blocking(ctx.tasks.person_cancel, email, task)
        except MailboxError as exc:
            gone = exc.code == "not_found"
            said = "That task is no longer there." if gone else exc.message
            return action_done(request, "error", said, TASKS, changed=True)
        audit_owner("task_cancel", task_id=task)
        return action_done(request, "ok", f"Cancelled “{title}”.", TASKS)

    async def lease_save(request: Request, form: dict[str, str]) -> Response:
        """The person chooses how long an assistant keeps a task it does not renew."""
        back = f"{TASKS}#lease"
        email = str(request.session.get("owner") or "")
        typed = (form.get("minutes") or "").strip()
        minutes = int(typed) if typed.isascii() and typed.isdigit() and len(typed) < 6 else 0
        try:
            await blocking(ctx.tasks.set_lease_minutes, email, minutes)
        except MailboxError as exc:
            return action_done(request, "error", exc.message, back, field="lease-minutes")
        audit_owner("task_lease", minutes=str(minutes))
        return action_done(request, "ok", f"Saved. A task is held for {minutes} minutes.", back)

    async def alarm_act(request: Request, form: dict[str, str]) -> Response:
        """Pause, resume or delete one alarm or watch."""
        email = str(request.session.get("owner") or "")
        kind, one, action = form.get("kind"), form.get("id") or "", form.get("action") or ""
        records = {"alarm": ctx.clocks, "watch": ctx.monitors}.get(kind or "")
        if records is None or action not in ("pause", "resume", "delete"):
            return action_done(request, "error", "That action is not available.", ALARMS)
        if action == "delete":
            done = await blocking(records.person_delete, email, one)
        else:
            done = await blocking(records.set_paused, email, one, action == "pause")
        if not done:
            said = f"That {kind} is no longer there."
            return action_done(request, "error", said, ALARMS, changed=True)
        past = {"pause": "paused", "resume": "resumed", "delete": "deleted"}[action]
        audit_owner(f"{kind}_{past}", about=one)
        return action_done(request, "ok", f"{str(kind).capitalize()} {past}.", ALARMS)

    return TaskPages(
        tasks_page=tasks_page, task_cancel=task_cancel, lease_save=lease_save, alarm_act=alarm_act
    )

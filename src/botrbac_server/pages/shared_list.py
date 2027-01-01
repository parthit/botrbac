"""The task list two people share (handoffs/shared.py): each one's half, what is still missing,
every task with who did it and what it opened, and what waits for this person."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from ..auth import current_actor
from ..bridge.common import MailboxError
from ..drive_client import FOLDER_MIME
from ..handoffs.free import NOT_ISOLATED
from ..handoffs.shared import PARTS, TASKS_A_DAY, TASKS_OPEN
from ..inbox import InboxItem
from ..scope import clean_search_text
from .common import OwnerNotConnectedError
from .handoffs import HOURS, LIMITS, number, proof_parts, said
from .kit import FormHandler, Handler, Kit
from .tasks import task_rows

MOST_FOLDERS = 40
WITH = "with:"  # a tick for each assistant: with:<its id>
PAUSED = {
    "limit": "Paused: a limit is used up.",
    "loop": "Paused: they were going round in circles.",
    "tasks": "Paused: all the tasks for one day were added.",
}
STATES = {
    "off": "Both of you have to turn it on.",
    "ended": "Its time is over. Both of you have to turn it on again.",
    "stopped": "Stopped. Both of you have to turn it on again.",
}
# What a button does: what the page says after it, and the fields that come with it.
EVERY_FORM = frozenset({"csrf", "action"})
ACTS = {
    "stop": ("Stopped.", frozenset[str]()),
    "more": ("It goes on.", frozenset[str]()),
    "file_yes": ("Added for this task.", frozenset({"task"})),
    "file_no": ("Not added. The task was cancelled.", frozenset({"task"})),
    # A task that was taken again and again, and nothing came of it.
    "again": ("It can be taken again.", frozenset({"task"})),
    "end": ("Cancelled.", frozenset({"task"})),
    "held_send": ("Sent.", frozenset({"id"})),
    "held_drop": ("Not sent.", frozenset({"id"})),
    "cancel": ("Cancelled.", frozenset({"task"})),
}


@dataclass(frozen=True)
class SharedListPages:
    page: Handler
    save: FormHandler
    act: FormHandler


def list_waits(one: Mapping[str, Any]) -> bool:
    """Whether something on a shared list needs this person (Shared.glance)."""
    return bool(one["paused"] or one["held"] or one["asked"] or one["invited"])


def list_items(lists: Iterable[Mapping[str, Any]]) -> list[InboxItem]:
    """Shared lists in the Inbox: one where something waits, one that the other person began,
    and one that they stopped."""
    out = []
    for one in lists:
        if not list_waits(one):
            if one["stopped_at"]:
                out.append(_stopped(one))
            continue
        reasons = [
            ("A task to decide", one["asked"]),
            ("To check", one["held"]),
            ("Paused", one["paused"]),
        ]
        said_first = next((words for words, there in reasons if there), "New")
        title = f"Shared task list with {one['person']}"
        if one["invited"]:
            title = f"{one['person']} wants to share a task list with you"
        out.append(
            InboxItem(
                # The key the notifications name (handoffs/shared.py `_tell`).
                key=f"list:{one['link_id']}",
                kind="handoff",
                title=title,
                kind_label="Shared task list",
                at=one["at"],
                href=f"/handoffs/list/{one['link_id']}",
                href_label="Review",
                waiting=True,
                version=f"{said_first}:{one['at']}",
                status=said_first,
                status_class="pending",
            )
        )
    return out


def _stopped(one: Mapping[str, Any]) -> InboxItem:
    return InboxItem(
        key=f"list:{one['link_id']}",
        kind="handoff",
        title=f"{one['person']} stopped the shared task list",
        kind_label="Shared task list",
        at=one["stopped_at"],
        href=f"/handoffs/list/{one['link_id']}",
        href_label="Open",
        fresh=True,
        version=f"Stopped:{one['stopped_at']}",
    )


def opened(task: Mapping[str, Any]) -> list[dict[str, str]]:
    """The files a task opened, by name, with how often."""
    rows = []
    for file_id, count in task["opened"].items():
        did = [f"read {count['read']}"] if count["read"] else []
        did += [f"changed {count['edit']}"] if count["edit"] else []
        rows.append({"name": task["file_names"].get(file_id, "A file"), "did": ", ".join(did)})
    return rows


def shared_list_pages(kit: Kit) -> SharedListPages:
    ctx = kit.ctx
    blocking = kit.blocking
    action_done = kit.action_done
    render = kit.render
    assert ctx.handoffs is not None and ctx.handoffs.shared is not None
    service, shared = ctx.handoffs, ctx.handoffs.shared

    def me(request: Request) -> str:
        return str(request.session.get("owner") or "")

    def at(link: str) -> str:
        return f"/handoffs/list/{link}"

    def folders(q: str, chosen: Mapping[str, str]) -> tuple[list[dict[str, str]], str]:
        """The folders to choose from, the chosen one first. And why there is no more: "off"
        while Google Drive is not connected, "lost" when it did not answer."""
        rows = [{"id": one, "name": name} for one, name in chosen.items() if one]
        query = f"trashed=false and mimeType='{FOLDER_MIME}'"
        if q:
            query += f" and name contains '{clean_search_text(q)}'"
        try:
            found = ctx.owner_drive().list_files(
                query, fields="id,name", page_size=MOST_FOLDERS, order_by="modifiedTime desc"
            )["files"]
        except OwnerNotConnectedError:
            return rows, "off"
        except Exception:  # noqa: BLE001 - the form stays usable without its list
            kit.logger.warning("the folders for a shared list could not be read", exc_info=True)
            return rows, "lost"
        hidden = ctx.hidden.ids() if ctx.hidden is not None else set()
        rows += [
            {"id": str(one["id"]), "name": str(one.get("name", ""))}
            for one in found
            if str(one["id"]) not in chosen and str(one["id"]) not in hidden
        ]
        return rows, ""

    def assistants(email: str) -> list[dict[str, Any]]:
        """Whom this person can choose, what choosing one turns on, and what it still cannot
        do on a list."""
        grants = ctx.mcp_oauth.list_grants(current_actor.get()) if ctx.mcp_oauth else []
        names = {"handoffs": "Handoffs", "tasks": "Shared tasks"}
        out = []
        for grant in grants:
            if grant.agent_role or not service.could_receive(email, grant.id, "files"):
                continue
            off = [names[part] for part in PARTS if not service.is_on(grant.id, part)]
            cannot = [
                words
                for part, words in (("tasks_create", "add tasks"), ("tasks_claim", "take tasks"))
                if not service.is_on(grant.id, part)
            ]
            out.append(
                {
                    "id": grant.id,
                    "name": grant.client_name,
                    "turns_on": f"turns on {' and '.join(off)}" if off else "",
                    "cannot": " or ".join(cannot),
                }
            )
        return out

    def as_form(side: Mapping[str, Any]) -> dict[str, str]:
        """This person's half as the form that would have made it."""
        limits = side.get("limits") or {}
        form = {"folder": str(side.get("folder") or ""), "may": str(side.get("may") or "read")}
        form |= {name: str(limits.get(name) or "") for name, _ in LIMITS}
        form["messages"] = form["messages"] or "200"
        form["hours"] = "168"
        form["tasks_open"] = str(side.get("tasks_open") or TASKS_OPEN)
        form["tasks_a_day"] = str(side.get("tasks_a_day") or TASKS_A_DAY)
        return form | {f"{WITH}{one}": "on" for one in side.get("grants") or ()}

    def load(email: str, link: str, typed: Mapping[str, str] | None) -> dict[str, Any]:
        view = shared.overview(email, link)
        you = view["you"]
        form = dict(typed) if typed is not None else as_form(you)
        named = {you["folder"]: you["folder_name"]} if you.get("folder") else {}
        chosen = form.get("folder") or ""
        if chosen and chosen not in named:
            named = {chosen: form.get(f"name:{chosen}") or "The folder you chose"}
        found, missing = folders((form.get("q") or "").strip(), named)
        mine = assistants(email)
        on = view["state"] == "on"
        tasks = task_rows([{**one, "files": []} for one in view["tasks"]], {})
        opens = {one["task_id"]: opened(one) for one in view["tasks"]}
        for one in tasks:
            if one["state"] == "held" and not one["asked_files"] and not one["stuck"]:
                one["words"] = f"Waiting for {view['person']}"
            one["opened_files"] = opens[one["task_id"]]
            one["checked"] = proof_parts({"return": one["proof"]} if one["proof"] else {})
        return {
            "s": view,
            "form": form,
            "folders": found,
            "missing": missing,
            "mine": mine,
            "working": [one for one in mine if one["id"] in (you.get("grants") or ())],
            # A list that does not run has nothing to decide and no open work, only what was done.
            "asked": [one for one in tasks if on and one["asked_files"]],
            "stuck": [one for one in tasks if on and one["stuck"] and not one["asked_files"]],
            "open": [one for one in tasks if on and not one["over"]],
            "over": [one for one in tasks if one["over"]],
        }

    async def shown(
        request: Request, link: str, typed: Mapping[str, str] | None = None, error: str = ""
    ) -> Response:
        try:
            page = await blocking(load, me(request), link, typed)
        except MailboxError:
            return kit.refused(
                request,
                404,
                "That pairing is not here any more.",
                title="Not here",
                actions=[{"href": "/sharing", "label": "Sharing", "primary": True}],
            )
        view = page["s"]
        paused = view["paused"]
        return render(
            request,
            "handoff_list.html",
            400 if error else 200,
            **page,
            path=at(link),
            link_id=link,
            error=error,
            hours=HOURS,
            limits=LIMITS,
            with_=WITH,
            not_isolated=NOT_ISOLATED,
            state=STATES.get(view["state"], ""),
            paused=PAUSED[paused["why"]] if paused else "",
        )

    async def page(request: Request) -> Response:
        return await shown(request, str(request.path_params["link_id"]))

    async def save(request: Request, form: dict[str, str]) -> Response:
        link = str(request.path_params["link_id"])
        if form.get("action") == "find":
            return await shown(request, link, form)
        chosen = [
            name.removeprefix(WITH)
            for name, on in form.items()
            if name.startswith(WITH) and on == "on"
        ]
        try:
            await blocking(
                lambda: shared.save_side(
                    me(request),
                    link,
                    folder=form.get("folder") or "",
                    grants=chosen,
                    may=form.get("may") or "",
                    limits={name: number(form, name) for name, _ in LIMITS},
                    hours=number(form, "hours") or 0,
                    tasks_open=number(form, "tasks_open") or 0,
                    tasks_a_day=number(form, "tasks_a_day") or 0,
                    warned=form.get("warned") == "on",
                )
            )
        except MailboxError as exc:
            return await shown(request, link, form, said(exc))
        return action_done(request, "ok", "Saved.", at(link))

    def do(email: str, link: str, action: str, form: Mapping[str, str]) -> None:
        task, one = form.get("task") or "", form.get("id") or ""
        if action == "stop":
            shared.stop(email, link)
        elif action == "more":
            shared.allow_more(email, link)
        elif action in ("file_yes", "file_no", "again", "end"):
            shared.settle(email, link, task, action in ("file_yes", "again"))
        elif action == "held_send":
            shared.send_held(email, link, one)
        elif action == "held_drop":
            shared.drop_held(email, link, one)
        else:
            shared.cancel_task(email, link, task)

    async def act(request: Request, form: dict[str, str]) -> Response:
        link, action = str(request.path_params["link_id"]), form.get("action") or ""
        if action not in ACTS or set(form) - EVERY_FORM - ACTS[action][1]:
            return action_done(request, "error", "That action is not available.", at(link))
        try:
            await blocking(do, me(request), link, action, form)
        except MailboxError as exc:
            return action_done(request, "error", said(exc), at(link), changed=True)
        return action_done(request, "ok", ACTS[action][0], at(link))

    return SharedListPages(page=page, save=save, act=act)

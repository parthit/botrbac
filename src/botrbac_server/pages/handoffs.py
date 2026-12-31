"""Handoffs: the work a person sends and receives, the page where they approve what leaves, a
free run as it goes, and what both people of a pairing set up for it.

`Handoffs` (handoffs/service.py) decides everything and writes the Activity rows. These pages
show its views and pass on what the person chose. Text from the other side is plain here: the
templates escape it, and it is always set apart as theirs."""

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from markupsafe import Markup, escape
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from botrbac_cli.handoffs import report

from ..auth import current_actor
from ..bridge.common import MailboxError
from ..drive_client import FOLDER_MIME, SHORTCUT_MIME
from ..handoffs.free import ISOLATED, NOT_ISOLATED
from ..humanize import human_size, parse_ts, when
from ..limits import Limit, more_text
from ..scope import clean_search_text
from .common import OwnerNotConnectedError, describe_mime
from .kit import FormHandler, Handler, Kit
from .settings import is_own_pairing
from .signin import INVITE, INVITE_PAGE, INVITED

HOME = "/handoffs"
FINAL = frozenset({"closed", "declined", "expired", "cancelled"})
RUNNING = frozenset({"accepted", "working"})
MOST_FILES = 20
NEEDS_ANY = "needs Any assistant"
BACKUPS = 3
SHOWN_MESSAGES = 100
LIST_FIELDS = "id,name,mimeType"
HOURS = (
    (1, "1 hour"),
    (4, "4 hours"),
    (24, "1 day"),
    (72, "3 days"),
    (168, "7 days"),
    (720, "30 days"),
)
MAY = (("", "Don’t send"), ("read", "Read"), ("edit", "Edit"))
LIMITS = (("reads", "Reads"), ("changes", "Changes"), ("messages", "Messages"))
# What a handoff's page has beside the handoff itself, before there is any of it.
NO_TALK = {"digest": "", "talk": (), "older": 0, "takers": (), "every": False, "no_drive": False,
           "tell_it": ""}  # fmt: skip
PAUSED = {
    "limit": "Paused: a limit is used up.",
    "time": "Paused: the time is over.",
    "loop": "Paused: they were going round in circles.",
}


def _nothing(_form: Mapping[str, str]) -> tuple[Any, ...]:
    return ()


def _one(form: Mapping[str, str]) -> tuple[Any, ...]:
    """Which question or message of the handoff it is about."""
    return (form.get("id") or "",)


def _place(form: Mapping[str, str]) -> tuple[str, bool]:
    """Where this person's side may run, and whether they ticked the note about it. A form
    that says nothing is the stricter one."""
    return form.get("where") or ISOLATED, form.get("warned") == "on"


# What a button does: what the page says after it, the service's method, and the values that
# method takes from the form. Nothing else can be called.
ACTS: dict[str, tuple[str, str, Callable[[Mapping[str, str]], tuple[Any, ...]]]] = {
    "accept": (
        "Accepted.",
        "accept",
        lambda form: (
            number(form, "turn") or 0,
            form.get("grant") or "",
            # No choice on the page: what this person set for the pairing counts.
            form.get("mode") or None,
            *_place(form),
        ),
    ),
    "decline": ("Declined.", "decline", _nothing),
    "stop": ("Stopped.", "stop", _nothing),
    "close": ("Done.", "close", _nothing),
    "again": (
        "Sent back.",
        "send_back",
        lambda form: (form.get("note") or "", number(form, "turn") or 0),
    ),
    "free": ("Saved.", "set_free", lambda form: (True, *_place(form))),
    "ask": ("Saved.", "set_free", lambda _form: (False,)),
    "more": ("It goes on.", "allow_more", _nothing),
    "extend": ("The end was moved.", "extend", lambda form: (number(form, "hours") or 0,)),
    "answer": ("Answer sent.", "answer", lambda form: (*_one(form), form.get("text") or "")),
    # A file the other side asked for. Read or edit is what was asked, and the page said so.
    "file_add": (
        "Added.",
        "add_items",
        lambda form: ([{"id": form.get("id") or "", "may": form.get("may") or ""}],),
    ),
    "file_deny": ("Not added.", "refuse_file", _one),
    "question_send": ("Question sent.", "send_question", _one),
    "question_drop": ("Not sent.", "drop_question", _one),
    "held_send": ("Sent.", "send_held", _one),
    # More than what this person lets an assistant accept by itself.
    "more_yes": ("Allowed.", "send_held", _one),
    "more_no": ("Not allowed.", "drop_held", _one),
    "held_drop": ("Not sent.", "drop_held", _one),
    "result_send": ("Result sent.", "release_result", _nothing),
    "result_drop": ("Not sent. Your assistant goes on with it.", "drop_result", _nothing),
}
# And the fields each of them may come with, beside the ones every form has.
EVERY_FORM = frozenset({"csrf", "action", "next"})
TAKES: dict[str, frozenset[str]] = {
    "accept": frozenset({"turn", "grant", "mode", "where", "warned"}),
    "free": frozenset({"where", "warned"}),
    "again": frozenset({"turn", "note"}),
    "extend": frozenset({"hours"}),
    "answer": frozenset({"id", "text"}),
    "file_add": frozenset({"id", "may"}),
    **{name: frozenset({"id"}) for name, (_, _, values) in ACTS.items() if values is _one},
}


_MOMENT = re.compile(r"(\d{4}-\d\d-\d\dT[\d:.]+(?:Z|\+00:00))")
WAITS_FOR_THEM = "What goes over their numbers waits for their OK."


@dataclass(frozen=True)
class HandoffPages:
    invite_link: Handler
    invite_page: Handler
    invite_open: FormHandler
    index: Handler
    new_page: Handler
    new_save: FormHandler
    show: Handler
    change_page: Handler
    change_save: FormHandler
    files_page: Handler
    files_save: FormHandler
    send: FormHandler
    act: FormHandler
    pairing_page: Handler
    pairing_save: FormHandler


def is_own(view: Mapping[str, Any]) -> bool:
    return bool(view["to"]["email"] == view["from"]["email"])


def waits(view: Mapping[str, Any]) -> bool:
    """Whether it needs something from the person who sees it."""
    sent = view["yours"] == "sent"
    state = view["state"]
    return bool(
        (state == "draft" and view.get("ready") is not False)
        or (state == "offered" and not sent)
        or (state == "returned" and sent)
        or (view.get("paused") and sent and state not in FINAL)
        or view.get("result_waits")
        or view.get("result_draft")
        or view.get("held")
        or view.get("asked_files")
        or any(
            question["state"] == ("held" if question["yours"] else "asked")
            for question in view["questions"]
            if state in RUNNING
        )
    )


def status(view: Mapping[str, Any]) -> tuple[str, str]:
    """Where it stands, in words, and the pill for it."""
    sent, state = view["yours"] == "sent", view["state"]
    if view.get("paused") and state not in FINAL:
        return "Paused", "pending"
    if state == "draft":
        return "Not sent yet", "pending"
    if state == "offered":
        return ("Sent", "") if sent else ("New", "pending")
    if state == "returned":
        return ("Result to check", "pending") if sent else ("Result sent", "ok")
    if state in RUNNING:
        return ("Waiting for you", "pending") if waits(view) else ("In progress", "ok")
    return {
        "closed": ("Done", "ok"),
        "declined": ("Declined", "bad"),
        "expired": ("Ended", ""),
        "cancelled": ("Stopped", ""),
    }[state]


def handoff_row(view: Mapping[str, Any], limits: Mapping[str, Limit | None]) -> dict[str, Any]:
    """One handoff in a list, with what it is called and what waits. `limits`: this person's,
    by subject, for the words on the button that goes on after one ran out."""
    words, css = status(view)
    them = view["to" if view["yours"] == "sent" else "from"]
    row = {
        **view,
        "words": words,
        "css": css,
        "waits": waits(view),
        "own": is_own(view),
        "over": view["state"] in FINAL,
        # Your own assistant goes by its name, anyone else by their address.
        "other": them["name"] if is_own(view) else them["email"],
        "more": "",
    }
    limit = limits.get(f"handoff:{view['id']}")
    if view.get("paused") == "limit" and view["yours"] == "sent" and not row["over"] and limit:
        row["more"] = more_text(limit)
    return row


def left(ends_at: str | None, now: datetime | None = None) -> str:
    """How long until the end: "5 hours left"."""
    end = parse_ts(ends_at)
    if end is None:
        return ""
    minutes = math.ceil((end - (now or datetime.now(UTC))).total_seconds() / 60)
    if minutes <= 0:
        return "Time is over"
    for size, one, many in ((1440, "day", "days"), (60, "hour", "hours"), (1, "minute", "minutes")):
        if minutes >= size:
            count = minutes // size
            return f"{count} {one if count == 1 else many} left"
    return ""


def span(seconds: int) -> str:
    hours = round(seconds / 3600)
    words = dict(HOURS).get(hours)
    return words or (f"{hours // 24} days" if hours % 24 == 0 else f"{hours} hours")


CHECK_CSS = {"matches": "ok", "differs": "bad", "unknown": "pending"}


def proof_parts(proof: Mapping[str, Any], sealed: bool = False) -> list[dict[str, Any]]:
    """What was checked, in the words of the one renderer (botrbac_cli/handoffs/report.py)."""
    out: list[dict[str, Any]] = []
    titles = (("accept", "When it was accepted"), ("return", "What came back"))
    for name, about in titles:
        if proof.get(name) is None:
            continue
        if sealed or "differences" not in proof[name]:  # of a sealed one only the answer comes here
            answer = report.Report.answer_in(proof[name])
            title = report.TITLES[answer].replace("'", "’")
            out.append({"about": about, "answer": title, "css": CHECK_CSS[answer],
                        "parts": [], "elsewhere": report.ELSEWHERE})  # fmt: skip
            continue
        found = report.Report.from_dict(proof[name])
        # The terminal writes a plain apostrophe and pages a curly one.
        parts = [(title.replace("'", "’"), lines) for title, lines in report.parts(found)]
        css = CHECK_CSS[found.answer]
        out.append({"about": about, "answer": parts[0][0], "css": css, "parts": parts})
    return out


def dated(text: str) -> Markup:
    """The service's own words with each moment in them as a time that a page shows."""
    parts = _MOMENT.split(text)
    return Markup("").join(when(one) if n % 2 else escape(one) for n, one in enumerate(parts))


def said(exc: MailboxError) -> str:
    """The service's own words, but for the ones that name a tool."""
    return "That is no longer there." if exc.code == "not_found" else exc.message


def number(form: Mapping[str, str], name: str) -> int | None:
    """A whole number as typed, None when the box is empty, 0 for anything else, which the
    service refuses by its own rule."""
    typed = (form.get(name) or "").strip()
    if not typed:
        return None
    return int(typed) if typed.isascii() and typed.isdigit() and len(typed) < 10 else 0


def chosen_files(form: Mapping[str, str]) -> dict[str, tuple[str, str]]:
    """The files chosen on the form: id -> (read or edit, the name shown beside it)."""
    out = {}
    for name, may in form.items():
        if name.startswith("file:") and may in ("read", "edit"):
            file_id = name.removeprefix("file:")
            out[file_id] = (may, form.get(f"name:{file_id}") or file_id)
    return out


def draft_form(form: Mapping[str, str]) -> dict[str, Any]:
    """What the service takes, from what the page sends."""
    return {
        "to": (form.get("email") or "").strip() or (form.get("to") or "").strip(),
        "title": form.get("title") or "",
        "brief": form.get("brief") or "",
        "items": [{"id": one, "may": may} for one, (may, _) in chosen_files(form).items()],
        "limits": {name: number(form, name) for name, _ in LIMITS},
        "hours": number(form, "hours"),
        "backups": [
            typed
            for n in range(1, BACKUPS + 1)
            if (typed := (form.get(f"backup{n}") or "").strip())
        ],
        "accept_hours": number(form, "accept_hours"),
        # Empty is what is set for this person. Anything unknown is the stricter one.
        "mode": {"": None, "free": "free"}.get(form.get("mode") or "", "ask")
        if "mode" in form
        else "ask",
        "where": _place(form)[0],
        "warned": _place(form)[1],
        "assistant": (form.get("assistant") or "").strip() or None,
    }


def as_form(view: Mapping[str, Any]) -> dict[str, str]:
    """A draft as the form that would have made it."""
    own = is_own(view)
    form = {
        "email": "" if own else str(view["to"]["email"]),
        "to": str(view["to"].get("assistant") or view["to"]["name"]) if own else "",
        "title": str(view["title"]),
        "brief": str(view["brief"]),
        "hours": str(round(view["lasts"] / 3600)),
        "accept_hours": str(round(view["accept_within"] / 3600)),
        "mode": "free" if view["wants_free"] else "ask" if view["chose_mode"] else "",
        "where": view["wants_where"],
        "assistant": str(view["from"].get("assistant") or ""),
    }
    form |= {f"backup{n}": one["email"] for n, one in enumerate(view["backups"], 1)}
    for name, _ in LIMITS:
        value = view["limits"].get(name)
        form[name] = "" if value is None else str(value)
    for item in view["items"]:
        form[f"file:{item['id']}"] = item["may"]
        form[f"name:{item['id']}"] = item["name"]
    return form


def handoff_pages(kit: Kit) -> HandoffPages:
    ctx = kit.ctx
    blocking = kit.blocking
    action_done = kit.action_done
    render = kit.render

    def me(request: Request) -> str:
        return str(request.session.get("owner") or "")

    def at(handoff_id: str) -> str:
        return f"{HOME}/{handoff_id}"

    def gone(request: Request) -> Response:
        return kit.refused(
            request,
            404,
            "That handoff is not here. It may be over, or for someone else.",
            title="Not here",
            actions=[{"href": HOME, "label": "Handoffs", "primary": True}],
        )

    # ---- who and which files a person can choose -------------------------------------------

    def assistants() -> list[Any]:
        grants = ctx.mcp_oauth.list_grants(current_actor.get()) if ctx.mcp_oauth else []
        return [grant for grant in grants if not grant.agent_role]

    def pick(grant: Any) -> dict[str, Any]:
        """An assistant to choose, and what choosing it does."""
        turns_on = "" if ctx.handoffs.is_on(grant.id) else "turns on Handoffs"
        # One that is connected by signing in never runs isolated.
        says = ", ".join(one for one in (turns_on, NEEDS_ANY) if one)
        return {"id": grant.id, "name": grant.client_name, "turns_on": turns_on, "says": says}

    def takers(email: str, view: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Which of this person's assistants can take it, and why another cannot."""
        edits = any(item["may"] == "edit" for item in view["items"])
        out = []
        for grant in assistants():
            if ctx.handoffs.could_receive(email, grant.id, view["kind"]):
                why = "Read only" if edits and grant.role == "viewer" else ""
                out.append({**pick(grant), "why": why})
        # The first one is chosen as the page opens: one that needs nothing turned on.
        return sorted(out, key=lambda one: bool(one["turns_on"]))

    def hears(email: str, grant: str) -> bool:
        """Whether this assistant listens for handoffs, so that it starts by itself."""
        if ctx.events is None:
            return False
        rows = [one for one in ctx.events.subscriptions(email) if one["grant"] == grant]
        rows += ctx.events.polls(email, [grant]).get(grant, [])
        return any(one["event"] == "handoff.offered" and one.get("working", True) for one in rows)

    def files_for(form: Mapping[str, str], q: str) -> tuple[list[dict[str, Any]], str]:
        """What the form lists: the chosen ones first, then what was searched for, or else
        what changed last in Drive. And why there is no more: "off" while Google Drive is not
        connected, "lost" when it did not answer."""
        chosen = chosen_files(form)
        rows = [
            {"id": one, "name": name, "may": may, "kind": ""} for one, (may, name) in chosen.items()
        ]
        query = "trashed=false"
        if q:
            query += f" and name contains '{clean_search_text(q)}'"
        try:
            found = ctx.owner_drive().list_files(
                query, fields=LIST_FIELDS, page_size=40, order_by="modifiedTime desc"
            )["files"]
        except OwnerNotConnectedError:
            return rows, "off"
        except Exception:  # noqa: BLE001 - the form stays usable without its list
            kit.logger.warning("the file list for a handoff could not be read", exc_info=True)
            return rows, "lost"
        hidden = ctx.hidden.ids() if ctx.hidden is not None else set()
        for one in found:
            one_id, mime = str(one["id"]), str(one.get("mimeType", ""))
            if mime in (FOLDER_MIME, SHORTCUT_MIME) or one_id in chosen or one_id in hidden:
                continue
            row = {"id": one_id, "name": str(one.get("name", "")), "may": ""}
            rows.append({**row, "kind": describe_mime(mime)})
        return rows[: MOST_FILES + len(chosen)], ""

    async def form_page(
        request: Request, form: dict[str, str], *, path: str, draft: str = "", error: str = ""
    ) -> Response:
        """The form as it was typed, with the files that were looked for."""
        q = (form.get("q") or "").strip()

        def load() -> dict[str, Any]:
            files, missing = files_for(form, q)
            links = ctx.mailbox.list_links(me(request))["links"] if ctx.mailbox else []
            people = [
                link["peer_email"]
                for link in links
                if link.get("status") == "active" and not is_own_pairing(link)
            ]
            return {
                "files": files,
                "missing": missing,
                "people": people,
                "mine": [
                    pick(g)
                    for g in assistants()
                    if ctx.handoffs.could_receive(me(request), g.id, "files")
                ],
            }

        return render(
            request,
            "handoff_new.html",
            400 if error else 200,
            form=form,
            q=q,
            error=error,
            path=path,
            draft=draft,
            hours=HOURS,
            may=MAY,
            limits=LIMITS,
            warning=NOT_ISOLATED,
            backups=range(1, BACKUPS + 1),
            **await blocking(load),
        )

    # ---- the list --------------------------------------------------------------------------

    async def index(request: Request) -> Response:
        found = await blocking(ctx.handoffs.list_for, me(request))
        rows = [handoff_row(view, {}) for view in found]
        return render(
            request,
            "handoffs.html",
            groups=[
                ("Waiting for you", [r for r in rows if r["waits"]]),
                (
                    "In progress",
                    [r for r in rows if not r["waits"] and not r["over"]],
                ),
                ("Done", [r for r in rows if r["over"]]),
            ],
        )

    # ---- writing one -----------------------------------------------------------------------

    async def new_page(request: Request) -> Response:
        form = {"hours": "24", "accept_hours": "24", "messages": "200"}
        to = request.query_params.get("to") or ""
        return await form_page(request, {**form, "email": to[:254]}, path=f"{HOME}/new")

    async def saved(
        request: Request, form: dict[str, str], path: str, save: Callable[..., Any], *args: Any
    ) -> Response:
        """Look for files with everything typed still there, or save and show what leaves."""
        if form.get("action") == "find":
            return await form_page(request, form, path=path, draft=args[1] if args[1:] else "")
        if (form.get("email") or "").strip() and (form.get("to") or "").strip():
            error = "Choose one: a name, or an email address."
        elif form.get("mode") == "free" and not (form.get("assistant") or "").strip():
            error = "Choose which of your assistants talks with theirs."
        else:
            try:
                view = await blocking(save, *args, draft_form(form))
                return RedirectResponse(at(view["id"]), status_code=303)
            except MailboxError as exc:
                error = said(exc)
        return await form_page(
            request, form, path=path, draft=args[1] if args[1:] else "", error=error
        )

    async def new_save(request: Request, form: dict[str, str]) -> Response:
        return await saved(request, form, f"{HOME}/new", ctx.handoffs.new_draft, me(request))

    async def change_page(request: Request) -> Response:
        one = str(request.path_params["handoff_id"])
        try:
            view, _digest = await blocking(ctx.handoffs.preview, me(request), one)
        except MailboxError:
            return gone(request)
        return await form_page(request, as_form(view), path=f"{at(one)}/change", draft=one)

    async def change_save(request: Request, form: dict[str, str]) -> Response:
        one = str(request.path_params["handoff_id"])
        save = ctx.handoffs.change_draft
        return await saved(request, form, f"{at(one)}/change", save, me(request), one)

    # ---- one of them -----------------------------------------------------------------------

    def load_one(email: str, one: str, every_message: bool) -> dict[str, Any]:
        view = ctx.handoffs.view(email, one)
        page: dict[str, Any] = {**NO_TALK, "every": every_message}
        if view["state"] == "draft":
            view, page["digest"] = ctx.handoffs.preview(email, one)
        else:
            page["talk"] = ctx.handoffs.talk(email, one)
            if not every_message and len(page["talk"]) > SHOWN_MESSAGES:
                page["older"] = len(page["talk"]) - SHOWN_MESSAGES
                page["talk"] = page["talk"][-SHOWN_MESSAGES:]
        if view["state"] == "offered" and view["yours"] == "received":
            page["takers"] = takers(email, view)
            # An assistant works only while its person's Drive is connected.
            page["no_drive"] = view["kind"] == "files" and not ctx.drive_connected()
        if view["state"] == "accepted" and view["kind"] == "files":
            grant = view["to"].get("assistant")  # of this person's own assistant only
            if grant and not hears(email, grant):
                # By its id: a person pastes this as words of their own, and the title is
                # the sender's.
                page["tell_it"] = f"Work on handoff {view['id']} in Bot RBAC."
        limits = ctx.limits_of(email) if view.get("paused") == "limit" and ctx.limits else {}
        return {"h": view, "row": handoff_row(view, limits), **page}

    def shown(request: Request, page: dict[str, Any], links: Any = ()) -> Response:
        view = page["h"]
        row = page.pop("row")
        response = render(
            request,
            "handoff.html",
            status_words=row["words"],
            css=row["css"],
            own=row["own"],
            dated=dated,
            sent=view["yours"] == "sent",
            them=view["to" if view["yours"] == "sent" else "from"],
            other=row["other"],
            more=row["more"],
            over=row["over"],
            running=view["state"] in RUNNING,
            left=left(view["ends_at"]),
            paused=PAUSED.get(str(view.get("paused")), "Paused.") if view.get("paused") else "",
            proof=proof_parts(view.get("proof") or {}, view["sealed"]),
            hours=HOURS,
            span=span,
            human_size=human_size,
            links=links,
            # A free run moves by itself; the rest waits for a person.
            live=0 if view["state"] in (*FINAL, "draft") else 5 if view["free"]["on"] else 15,
            **page,
        )
        if links:
            response.headers["cache-control"] = "no-store"
        return response

    async def show(request: Request) -> Response:
        one = str(request.path_params["handoff_id"])
        every = request.query_params.get("all") == "1"
        try:
            page = await blocking(load_one, me(request), one, every)
        except MailboxError:
            return gone(request)
        return shown(request, page)

    async def send(request: Request, form: dict[str, str]) -> Response:
        """The person sends exactly what the page showed. An invite link is shown here, once."""
        one = str(request.path_params["handoff_id"])
        # Files that look like they hold a secret go only when each was named by hand.
        typed = [value for name, value in form.items() if name.startswith("allow:")]
        try:
            view = await blocking(
                ctx.handoffs.approve, me(request), one, form.get("digest") or "", typed
            )
        except MailboxError as exc:
            if exc.code == "not_found":
                return gone(request)
            if exc.code == "held_secret" and typed:
                text = "Not sent. Type each file name exactly as the page shows it."
                return action_done(request, "error", text, at(one))
            return action_done(request, "error", said(exc), at(one))
        links = view.pop("invite_links", None)
        if not links:
            return action_done(request, "ok", "Sent.", at(one))
        return shown(request, {**NO_TALK, "h": view, "row": handoff_row(view, {})}, links)

    async def act(request: Request, form: dict[str, str]) -> Response:
        one = str(request.path_params["handoff_id"])
        known = ACTS.get(form.get("action") or "")
        # A form with more in it than its button sends is not one of ours: nothing is guessed.
        if known is None or set(form) - EVERY_FORM - TAKES.get(form["action"], frozenset()):
            return action_done(request, "error", "That action is not available.", at(one))
        done, change, values = known
        # The Inbox has two of these buttons, and is where they lead back to.
        back = "/inbox" if form.get("next") == "/inbox" else at(one)
        try:
            view = await blocking(getattr(ctx.handoffs, change), me(request), one, *values(form))
        except MailboxError as exc:
            if exc.code == "not_found" and not form.get("id"):
                return action_done(request, "error", said(exc), HOME, changed=True)
            return action_done(request, "error", said(exc), back, changed=True)
        if form["action"] in ("extend", "more") and view.get("waits_for_them"):
            done = WAITS_FOR_THEM
        return action_done(request, "ok", done, back)

    # ---- one more file for work under way --------------------------------------------------

    async def files(request: Request, form: dict[str, str], error: str = "") -> Response:
        one = str(request.path_params["handoff_id"])
        q = (form.get("q") or "").strip()

        def load() -> dict[str, Any]:
            view = ctx.handoffs.view(me(request), one)
            if view["yours"] != "sent" or view["kind"] != "files" or view["state"] in FINAL:
                raise MailboxError("not_found", "It takes no more files.")
            found, missing = files_for(form, q)
            return {"h": view, "files": found, "missing": missing}

        try:
            page = await blocking(load)
        except MailboxError:
            return gone(request)
        return render(
            request, "handoff_files.html", 400 if error else 200, q=q, may=MAY, error=error, **page
        )

    async def files_page(request: Request) -> Response:
        return await files(request, {})

    async def files_save(request: Request, form: dict[str, str]) -> Response:
        one = str(request.path_params["handoff_id"])
        if form.get("action") == "find":
            return await files(request, form)
        items = [{"id": i, "may": may} for i, (may, _) in chosen_files(form).items()]
        if not items:
            return await files(request, form, "Choose a file.")
        try:
            view = await blocking(ctx.handoffs.add_items, me(request), one, items)
        except MailboxError as exc:
            return await files(request, form, said(exc))
        done = WAITS_FOR_THEM if view.get("waits_for_them") else "Added."
        return action_done(request, "ok", done, at(one))

    # ---- what both people of a pairing set up ----------------------------------------------

    async def pairing_page(request: Request) -> Response:
        link = str(request.path_params["link_id"])

        def load() -> dict[str, Any]:
            return {
                "free": ctx.handoffs.free.pairing(me(request), link),
                "mine": [
                    pick(g)
                    for g in assistants()
                    if ctx.handoffs.could_receive(me(request), g.id, "files")
                ]
                + [
                    {"id": one.id, "name": f"{one.name} (code)"}
                    for one in ctx.handoffs.computers(me(request))
                    if ctx.handoffs.can_receive(me(request), one.id, "code")
                ],
            }

        try:
            page = await blocking(load)
        except MailboxError:
            return kit.refused(
                request,
                404,
                "That pairing is not here any more.",
                title="Not here",
                actions=[{"href": "/sharing", "label": "Sharing", "primary": True}],
            )
        return render(request, "handoff_pairing.html", link_id=link, **page)

    async def pairing_save(request: Request, form: dict[str, str]) -> Response:
        link = str(request.path_params["link_id"])
        back = f"{HOME}/with/{link}"
        on = form.get("free") == "on"
        accept = (form.get("accept") or "").strip() or None
        numbers = {name: number(form, name) for name in ("reads", "changes", "hours", "open")}
        try:
            await blocking(
                ctx.handoffs.free.set_pairing,
                me(request),
                link,
                on,
                accept if on else None,
                numbers,
                form.get("send") == "on",
                form.get("out") == "on",
                *_place(form),
            )
        except MailboxError as exc:
            field = str(exc.details.get("field") or "")
            return action_done(request, "error", said(exc), back, field=field)
        return action_done(request, "ok", "Saved.", back)

    # ---- an invite link --------------------------------------------------------------------

    async def invite_link(request: Request) -> Response:
        """The link itself. The token goes into this browser's session and out of the address,
        so no page, link, log line or history entry after this one holds it."""
        request.session[INVITE] = str(request.path_params["token"])[:100]
        return RedirectResponse(
            INVITE_PAGE,
            status_code=303,
            headers={"cache-control": "no-store", "referrer-policy": "no-referrer"},
        )

    def invited(request: Request, *, signed_in: bool, tried: bool = False) -> Response:
        return render(
            request,
            "handoff_invite.html",
            404 if tried else 200,
            focused=True,
            signed_in=signed_in,
            tried=tried,
            sign_in=f"/login?{urlencode({'next': INVITE_PAGE})}",
        )

    async def invite_page(request: Request) -> Response:
        """The same for every link, also one that was used, is over or never was: nothing is
        looked up before the person asks to open it."""
        return invited(request, signed_in=await kit.signed_in_user(request) is not None)

    async def invite_open(request: Request, _form: dict[str, str]) -> Response:
        token = request.session.get(INVITE)
        one = await blocking(ctx.handoffs.use_invite, me(request), token)
        if one is None:
            return invited(request, signed_in=True, tried=True)
        request.session.pop(INVITE, None)
        request.session[INVITED] = one
        return RedirectResponse(at(one), status_code=303)

    return HandoffPages(
        invite_link=invite_link,
        invite_page=invite_page,
        invite_open=invite_open,
        index=index,
        new_page=new_page,
        new_save=new_save,
        show=show,
        change_page=change_page,
        change_save=change_save,
        files_page=files_page,
        files_save=files_save,
        send=send,
        act=act,
        pairing_page=pairing_page,
        pairing_save=pairing_save,
    )

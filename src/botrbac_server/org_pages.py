"""Dashboard pages for organizations (orgs.py): the tree, the activity feed and its export,
who can see me, invites and settings.

These pages decide nothing. Each one names what it wants and `Orgs.access` allows it or
not; a refusal is the same 404 for whatever is not there or not theirs to see. There is no
MCP tool, and no other route, that reads or changes any of this."""

import csv
import io
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

import anyio
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

from .audit import audit_owner
from .org_activity import (
    EXPORT_ROWS,
    FORMER_DAYS,
    HOLDS,
    PERSON,
    RETENTION_DAYS,
    Filter,
    action_label,
)
from .orgs import NAME_CHARS, Access, OrgError, Orgs, below, chain, node
from .rendering import is_prefetch
from .terminal.feature import epoch_iso

Handler = Callable[[Request], Awaitable[Response]]
FormHandler = Callable[[Request, dict[str, str]], Awaitable[Response]]

PAGE_ROWS = 100
ACTIVE_FOR = 24 * 3600
OUTCOMES = {"allow": "Allowed", "deny": "Denied", "error": "Failed"}
_TONES = {"allow": ("Allowed", "ok"), "deny": ("Denied", "bad"), "error": ("Failed", "bad")}


@dataclass(frozen=True)
class OrgKit:
    owner_only: Callable[[Handler], Handler]
    csrf_protected: Callable[[FormHandler], Handler]
    render: Callable[..., Response]
    flash: Callable[..., None]


async def _run(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    return await anyio.to_thread.run_sync(lambda: fn(*args, **kwargs))


def _me(request: Request) -> str:
    return str(request.session.get("owner") or "")


def _day(value: str | None, *, after: bool = False) -> float | None:
    """The start of a YYYY-MM-DD day (UTC), or of the day after it."""
    try:
        day = datetime.strptime(value or "", "%Y-%m-%d").replace(tzinfo=UTC)
        return (day + timedelta(days=int(after))).timestamp()
    except (ValueError, OverflowError):
        return None


def _cell(value: Any) -> str:
    """A cell starting with = + - @ would run as a formula in a spreadsheet."""
    text = str(value)
    return (
        "'" + text if text[:1] in tuple("=+-@\t\r") or text.lstrip()[:1] in tuple("=+-@") else text
    )


class _View:
    """An organization as one person may see it, in the words the pages use."""

    def __init__(self, orgs: Orgs, found: Access) -> None:
        self.orgs = orgs
        self.org = found.org
        self.me = found.me
        self.is_admin = found.is_admin
        self.is_root = found.is_root
        self.scope = below(found.org, found.me) | {found.me}

    def tabs(self) -> dict[str, Any]:
        return {
            "id": self.org["id"],
            "name": self.org["name"],
            "is_root": self.is_root,
            "is_admin": self.is_admin,
        }

    def _status(self, seen: float | None, now: float) -> tuple[str, str]:
        if seen is None:
            return ("No activity yet", "")
        return ("Active", "ok") if now - seen < ACTIVE_FOR else ("Idle", "")

    def person(self, mid: str, seen: dict[tuple[str, str], float], now: float) -> dict[str, Any]:
        found = node(self.org, mid) or {}
        times = [at for (who, _), at in seen.items() if who == mid]
        last = max(times, default=None)
        left = "left" in found
        return {
            "id": mid,
            "email": found["email"],
            "title": found["title"],
            "admin": found["admin"],
            "you": mid == self.me,
            "left": left,
            "last": epoch_iso(last) if last else "",
            "status": ("Left", "") if left else self._status(last, now),
            "agents": [
                {
                    "id": cid,
                    "name": conn["name"],
                    "kind": "Computer" if conn["kind"] == "terminal" else "Assistant",
                    "last": epoch_iso(at) if (at := seen.get((mid, cid))) else "",
                    "status": ("Disconnected", "")
                    if conn["ended"]
                    else self._status(seen.get((mid, cid)), now),
                }
                for cid, conn in found["conns"].items()
            ],
        }

    def tree(self) -> dict[str, Any]:
        seen, now = self.orgs.activity.last_active(self.org["id"]), self.orgs.clock()
        under: dict[str, list[str]] = {}
        for mid in self.scope - {self.me}:
            under.setdefault(str((node(self.org, mid) or {})["manager"]), []).append(mid)

        def grow(mid: str) -> dict[str, Any]:
            reports = [grow(m) for m in under.get(mid, [])]
            reports.sort(key=lambda p: (p["left"], p["email"]))
            return {**self.person(mid, seen, now), "reports": reports}

        return grow(self.me)

    def above(self, mid: str) -> list[dict[str, str]]:
        return [
            {"email": m["email"], "title": m["title"]}
            for m in (self.org["members"][up] for up in chain(self.org, mid))
        ]

    def choices(self, leave_out: Iterable[str] = ()) -> list[tuple[str, str]]:
        """Members the viewer may put someone under: themselves and those below."""
        members = self.org["members"]
        here = [m for m in self.scope if m in members and m not in set(leave_out)]
        here.sort(key=lambda m: (m != self.me, members[m]["email"]))
        return [(m, members[m]["email"] + (" (you)" if m == self.me else "")) for m in here]

    def titles(self) -> list[str]:
        members = self.org["members"]
        return sorted({members[m]["title"] for m in self.scope if m in members} - {""})

    def invites(self) -> list[dict[str, Any]]:
        if not self.is_admin:
            return []
        return [
            {
                "id": invite_id,
                "to": v["to"],
                "title": v["title"],
                "manager": self.org["members"][v["manager"]]["email"],
                "expires": epoch_iso(v["expires"]),
            }
            for invite_id, v in self.org["invites"].items()
            if v["manager"] in self.scope and v["expires"] > self.orgs.clock()
        ]

    def dropped(self, want: Filter) -> list[dict[str, str]]:
        """Whose oldest activity did not fit, of the people asked for."""
        return [
            {
                "person": (node(self.org, mid) or {})["email"],
                "what": HOLDS[kind],
                "upto": epoch_iso(upto),
            }
            for mid, kind, upto in self.orgs.activity.dropped(self.org["id"], want)
        ]

    # ---- one row of the feed ---------------------------------------------------------------

    def _whom(self, about: str) -> str:
        """Who a row of a person's own action was about, if the viewer may know them."""
        if about.startswith("mem_"):
            found = node(self.org, about) if about in self.scope else None
            return found["email"] if found else "Someone"
        if about.startswith("inv_"):
            invite = self.org["invites"].get(about)
            if invite is not None and invite["manager"] in self.scope:
                return str(invite["to"])
            joined = [m for m in self.scope if (node(self.org, m) or {}).get("invite") == about]
            return self._whom(joined[0]) if joined else "Someone"
        return about

    def row(self, row: dict[str, Any]) -> dict[str, Any]:
        found = node(self.org, row["mid"]) or {}
        conn = found["conns"].get(row["with"] if "with" in row else row["c"])
        named = conn["name"] if conn else "A connection"
        agent = "" if row["c"] == PERSON else named
        if row.get("by"):
            agent = f"{row['by']} on {named}"
        if "with" in row:
            what = named
        elif "m" in row:
            what = self._whom(row["m"])
        else:
            what = row["name"] or " ".join(x for x in (row.get("k"), row.get("i")) if x)
        return {
            "at": epoch_iso(row["ts"]),
            "person": found["email"],
            "member": row["mid"],
            "agent": agent,
            "conn": "" if row["c"] == PERSON else row["c"],
            "action": action_label(row["a"]),
            "what": what,
            "outcome": _TONES.get(row["d"], ("Failed", "bad")),
        }


def org_routes(orgs: Orgs, kit: OrgKit) -> list[Route]:
    def missing(request: Request) -> Response:
        return kit.render(
            request,
            "error.html",
            404,
            title="Not found",
            message="There is nothing here, or it is not yours to see.",
            actions=[{"label": "Organizations", "href": "/orgs", "primary": True}],
        )

    def looked(handler: Handler) -> Handler:
        """For GET pages: any refusal is the same missing page."""

        async def wrapped(request: Request) -> Response:
            try:
                return await handler(request)
            except OrgError:
                return missing(request)

        return kit.owner_only(wrapped)

    def changed(work: Callable[[Request, dict[str, str]], Awaitable[tuple[str, str]]]) -> Handler:
        """For forms: `work` answers (where to go, what to say)."""

        async def wrapped(request: Request, form: dict[str, str]) -> Response:
            org_id = str(request.path_params.get("org") or "")
            back = f"/orgs/{quote(org_id)}" if org_id else "/orgs"
            if form.get("back") in ("you", "settings"):
                back += f"/{form['back']}"
            try:
                target, said = await work(request, form)
            except OrgError as exc:
                if exc.code == "not_found":
                    return missing(request)
                kit.flash(request, "error", exc.message)
                return RedirectResponse(back, status_code=303)
            kit.flash(request, "ok", said)
            return RedirectResponse(target, status_code=303)

        return kit.csrf_protected(wrapped)

    def early() -> Response:
        """A browser guessing the next click: nobody is looking, so nothing is shown and no
        look is written down."""
        return PlainTextResponse("", 503, headers={"cache-control": "no-store"})

    def note(what: str, org: Any) -> None:
        """The person's own Activity."""
        found = orgs.read(org)
        audit_owner("org_change", mode=what, name=found["name"] if found else None)

    async def view(request: Request, target: str | None = None) -> tuple[_View, Access]:
        found = await _run(orgs.access, _me(request), request.path_params["org"], target)
        return _View(orgs, found), found

    # ---- finding, making and joining one ------------------------------------------------------

    async def home(request: Request) -> Response:
        mine, invites = await _run(orgs.mine, _me(request))
        past = await _run(orgs.left, _me(request))
        return kit.render(
            request,
            "orgs.html",
            past=[{"id": org["id"], "name": org["name"]} for org, _ in past],
            orgs=[
                {
                    "id": a.org["id"],
                    "name": a.org["name"],
                    "title": a.org["members"][a.me]["title"],
                    "people": len(a.scope) - 1,
                }
                for a in mine
            ],
            invites=invites,
            limit=NAME_CHARS,
        )

    async def create(request: Request, form: dict[str, str]) -> tuple[str, str]:
        org_id = await _run(orgs.create, _me(request), form.get("name"), form.get("title"))
        await _run(note, "org_create", org_id)
        return f"/orgs/{org_id}", "Created. Now invite people."

    async def invite_page(request: Request) -> Response:
        invite = await _run(orgs.invite, _me(request), request.path_params["invite"])
        return kit.render(
            request,
            "org_invite.html",
            invite={**invite, "expires": epoch_iso(invite["expires"])},
        )

    async def answer(request: Request, form: dict[str, str]) -> Response:
        me, invite_id, org_id = _me(request), request.path_params["invite"], ""
        joined = request.path_params["action"] == "accept"
        if not joined and request.path_params["action"] != "decline":
            return missing(request)
        try:
            if joined:
                org_id = await _run(orgs.accept, me, invite_id, form.get("terms"))
            else:
                await _run(orgs.decline, me, invite_id)
        except OrgError as exc:
            if exc.code == "not_found":
                return missing(request)
            kit.flash(request, "error", exc.message)
            return RedirectResponse(f"/orgs/invite/{quote(invite_id)}", status_code=303)
        if not joined:
            kit.flash(request, "ok", "You did not join.")
            return RedirectResponse("/orgs", status_code=303)
        await _run(note, "org_join", org_id)
        kit.flash(request, "ok", "You joined. Nothing is assigned yet: choose what to assign.")
        return RedirectResponse(f"/orgs/{org_id}/you", status_code=303)

    async def send_invite(request: Request, form: dict[str, str]) -> tuple[str, str]:
        org_id = request.path_params["org"]
        await _run(
            orgs.send_invite,
            _me(request),
            org_id,
            form.get("email"),
            form.get("manager"),
            form.get("title"),
            form.get("admin") == "1",
        )
        await _run(note, "org_invite", org_id)
        return (
            f"/orgs/{org_id}#invites",
            "Invited. It is in their Inbox; you can also send the link.",
        )

    async def cancel_invite(request: Request, form: dict[str, str]) -> tuple[str, str]:
        org_id = request.path_params["org"]
        await _run(orgs.cancel_invite, _me(request), org_id, request.path_params["invite"])
        await _run(note, "org_cancel_invite", org_id)
        return f"/orgs/{org_id}", "Invite cancelled."

    # ---- the tree ------------------------------------------------------------------------------

    async def people(request: Request) -> Response:
        if is_prefetch(request):
            return early()
        seen, _ = await view(request)
        # When each was last active is on this page, so it counts as a look.
        await _run(orgs.activity.note_view, seen.org, seen.me, seen.scope, "view", own=False)
        return kit.render(
            request,
            "org.html",
            org=seen.tabs(),
            tree=await _run(seen.tree),
            above=seen.above(seen.me),
            invites=seen.invites(),
            managers=seen.choices(),
            titles=seen.titles(),
            limit=NAME_CHARS,
        )

    async def person_page(request: Request) -> Response:
        if is_prefetch(request):
            return early()
        seen, found = await view(request, request.path_params["member"])
        await _run(orgs.activity.note_view, found.org, found.me, {found.target}, "view")
        times = await _run(orgs.activity.last_active, found.org["id"])
        mid = found.target
        member = found.org["members"].get(mid)
        return kit.render(
            request,
            "org_person.html",
            org=seen.tabs(),
            person=seen.person(mid, times, orgs.clock()),
            above=seen.above(mid),
            may_change=seen.is_admin and member is not None and mid != seen.me,
            manager=member["manager"] if member else "",
            managers=seen.choices(below(found.org, mid) | {mid}),
            titles=seen.titles(),
            limit=NAME_CHARS,
        )

    async def change_person(request: Request, form: dict[str, str]) -> tuple[str, str]:
        me, org_id = _me(request), request.path_params["org"]
        mid, action = request.path_params["member"], request.path_params["action"]
        page = f"/orgs/{org_id}/people/{quote(mid)}"
        if action == "move":
            await _run(orgs.move, me, org_id, mid, form.get("manager") or "")
            done = (page, "Moved, with everyone under them.")
        elif action == "edit":
            await _run(
                orgs.describe_member, me, org_id, mid, form.get("title"), form.get("admin") == "1"
            )
            done = (page, "Saved.")
        elif action == "remove":
            who = await _run(orgs.remove, me, org_id, mid)
            done = (f"/orgs/{org_id}", f"Removed {who}. Their reports moved up.")
        elif action == "hand-over":
            await _run(orgs.hand_over, me, org_id, mid)
            done = (f"/orgs/{org_id}", "Handed over. You now report to them.")
        else:
            raise OrgError("not_found", "")
        name = {"edit": "org_edit_member", "hand-over": "org_hand_over"}.get(action)
        await _run(note, name or f"org_{action}", org_id)
        return done

    # ---- the feed ------------------------------------------------------------------------------

    def wanted(request: Request) -> tuple[_View, Filter]:
        """What was asked for, once it is allowed: a person or an agent out of sight is
        not there. Shared by the page and the export."""
        q = request.query_params
        org_id, person, agent = request.path_params["org"], q.get("person"), q.get("agent") or ""
        found = orgs.access(_me(request), org_id, person or None)
        people = frozenset({found.target}) if person else found.scope
        if agent:
            people = frozenset(
                m for m in people if agent in (node(found.org, m) or {"conns": {}})["conns"]
            )
            if not people:
                raise OrgError("not_found", "")
        outcome = q.get("outcome") or ""
        try:
            before = float(q.get("before") or "inf")
        except ValueError:
            before = float("inf")
        return _View(orgs, found), Filter(
            people,
            agent=agent,
            action=(q.get("action") or "")[:80],
            outcome=outcome if outcome in OUTCOMES else "",
            start=_day(q.get("from")) or 0.0,
            end=_day(q.get("to"), after=True) or float("inf"),
            before=before if before == before else float("inf"),
        )

    async def feed(request: Request) -> Response:
        if is_prefetch(request):
            return early()

        def load() -> dict[str, Any]:
            seen, want = wanted(request)
            org = seen.org
            orgs.activity.note_view(org, seen.me, want.people, "view")
            rows, older = orgs.activity.page(org, want, PAGE_ROWS)
            q = request.query_params
            names = ("person", "agent", "action", "outcome", "from", "to")
            kept = [(k, q[k]) for k in names if q.get(k)]
            listed = {q["person"]} if q.get("person") else seen.scope
            nodes = {m: node(org, m) or {} for m in seen.scope}
            return {
                "org": seen.tabs(),
                "rows": [seen.row(r) for r in rows],
                "dropped": seen.dropped(want),
                "people": sorted(
                    (n["email"] + (" (left)" if "left" in n else ""), m) for m, n in nodes.items()
                ),
                "agents": sorted(
                    (f"{c['name']} ({nodes[m]['email']})", cid)
                    for m in listed
                    for cid, c in nodes[m]["conns"].items()
                ),
                "actions": [(a, action_label(a)) for a in orgs.activity.actions(org, want)],
                "outcomes": OUTCOMES,
                "q": q,
                "filtered": bool(kept),
                "older": urlencode([*kept, ("before", repr(older))]) if older else "",
                "export": urlencode(kept),
                "names": bool(org["names"]),
            }

        return kit.render(request, "org_activity.html", **await _run(load))

    async def export(request: Request) -> Response:
        def build() -> str:
            seen, want = wanted(request)
            orgs.activity.note_view(seen.org, seen.me, want.people, "export")
            out = io.StringIO()
            writer = csv.writer(out)
            writer.writerow(["time", "person", "agent", "action", "resource", "outcome"])
            for n, raw in enumerate(orgs.activity.find(seen.org, want)):
                if n >= EXPORT_ROWS or "stopped" in raw:
                    writer.writerow(["There is more: choose fewer people or days."])
                    break
                r = seen.row(raw)
                cells = (r["at"], r["person"], r["agent"], r["action"], r["what"], r["outcome"][0])
                writer.writerow([_cell(c) for c in cells])
            for d in seen.dropped(want):
                said = f"Too many to keep: {d['what']} up to {d['upto']} are not all here."
                writer.writerow([said, _cell(d["person"])])
            return out.getvalue()

        text = await _run(build)
        await _run(note, "org_export", request.path_params["org"])
        return PlainTextResponse(
            text,
            media_type="text/csv",
            headers={
                "content-disposition": 'attachment; filename="organization-activity.csv"',
                "cache-control": "no-store",
            },
        )

    # ---- my own place ----------------------------------------------------------------------------

    def looked_at(org: dict[str, Any], mids: list[str]) -> list[dict[str, Any]]:
        return [
            {
                "at": epoch_iso(v["received"]),
                "by": (node(org, v["by"]) or {}).get("email", "Someone who left"),
                "what": "Exported" if v["what"] == "export" else "Viewed",
                "count": v["count"],
            }
            for v in orgs.activity.looks(org["id"], mids)
        ]

    async def after_leaving(request: Request) -> Response:
        org, mids = await _run(orgs.past, _me(request), request.path_params["org"])
        newest = org["former"][mids[0]]
        return kit.render(
            request,
            "org_left.html",
            org={"id": org["id"], "name": org["name"]},
            above=[
                {"email": org["members"][m]["email"], "title": org["members"][m]["title"]}
                for m in chain(org, mids[0])
            ],
            until=epoch_iso(newest["left"] + FORMER_DAYS * 24 * 3600),
            views=await _run(looked_at, org, mids),
        )

    async def you(request: Request) -> Response:
        try:
            seen, found = await view(request)
        except OrgError:
            return await after_leaving(request)

        def load() -> dict[str, Any]:
            mine = found.org["members"][found.me]
            held = orgs.connections_of(mine["email"])
            return {
                "connections": [{**c, "on": orgs._live(mine, c["id"])} for c in held],
                "views": looked_at(
                    found.org,
                    [
                        found.me,
                        *(m for m, f in found.org["former"].items() if f["email"] == mine["email"]),
                    ],
                ),
            }

        return kit.render(
            request,
            "org_you.html",
            org=seen.tabs(),
            above=seen.above(seen.me),
            names=bool(found.org["names"]),
            keep_days=RETENTION_DAYS,
            after_days=FORMER_DAYS,
            me=found.me,
            **await _run(load),
        )

    async def change_you(request: Request, form: dict[str, str]) -> tuple[str, str]:
        me, org_id = _me(request), request.path_params["org"]
        action = request.path_params["action"]
        page = f"/orgs/{org_id}/you"
        if action == "assign":
            name = await _run(orgs.assign, me, org_id, form.get("connection"))
            done = (page, f"Assigned {name}. What it does from now on is visible.")
        elif action == "unassign":
            name = await _run(orgs.unassign, me, org_id, form.get("connection"))
            done = (page, f"Removed {name}. Nothing new it does is visible.")
        elif action == "leave":
            await _run(orgs.leave, me, org_id)
            await _run(note, "org_leave", org_id)
            return "/orgs", "You left. Nothing new is visible."
        else:
            raise OrgError("not_found", "")
        await _run(note, f"org_{action}", org_id)
        return done

    # ---- the top of the tree -----------------------------------------------------------------

    async def settings(request: Request) -> Response:
        seen, found = await view(request)
        if not seen.is_root:
            return missing(request)
        return kit.render(
            request,
            "org_settings.html",
            org=seen.tabs(),
            title=found.org["members"][found.me]["title"],
            names=bool(found.org["names"]),
            people=seen.choices([seen.me]),
            limit=NAME_CHARS,
        )

    async def save_settings(request: Request, form: dict[str, str]) -> tuple[str, str]:
        org_id = request.path_params["org"]
        names = form.get("names") == "1"
        await _run(orgs.settings, _me(request), org_id, form.get("name"), form.get("title"), names)
        await _run(note, "org_settings", org_id)
        return f"/orgs/{org_id}/settings", "Saved."

    async def hand_over(request: Request, form: dict[str, str]) -> tuple[str, str]:
        org_id = request.path_params["org"]
        await _run(orgs.hand_over, _me(request), org_id, form.get("member") or "")
        await _run(note, "org_hand_over", org_id)
        return f"/orgs/{org_id}", "Handed over. You now report to them."

    async def delete(request: Request, form: dict[str, str]) -> tuple[str, str]:
        await _run(orgs.delete, _me(request), request.path_params["org"])
        audit_owner("org_change", mode="org_delete")
        return "/orgs", "Deleted, with all of its activity."

    return [
        Route("/orgs", looked(home), methods=["GET"]),
        Route("/orgs/create", changed(create), methods=["POST"]),
        Route("/orgs/invite/{invite}", looked(invite_page), methods=["GET"]),
        Route("/orgs/invite/{invite}/{action}", kit.csrf_protected(answer), methods=["POST"]),
        Route("/orgs/{org}", looked(people), methods=["GET"]),
        Route("/orgs/{org}/invite", changed(send_invite), methods=["POST"]),
        Route("/orgs/{org}/invites/{invite}/cancel", changed(cancel_invite), methods=["POST"]),
        Route("/orgs/{org}/people/{member}", looked(person_page), methods=["GET"]),
        Route("/orgs/{org}/people/{member}/{action}", changed(change_person), methods=["POST"]),
        Route("/orgs/{org}/activity", looked(feed), methods=["GET"]),
        Route("/orgs/{org}/activity/export", looked(export), methods=["GET"]),
        Route("/orgs/{org}/you", looked(you), methods=["GET"]),
        Route("/orgs/{org}/you/{action}", changed(change_you), methods=["POST"]),
        Route("/orgs/{org}/settings", looked(settings), methods=["GET"]),
        Route("/orgs/{org}/settings", changed(save_settings), methods=["POST"]),
        Route("/orgs/{org}/hand-over", changed(hand_over), methods=["POST"]),
        Route("/orgs/{org}/delete", changed(delete), methods=["POST"]),
    ]

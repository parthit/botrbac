"""The Inbox page: everything waiting for this person in one list (see inbox.py)."""

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..audit import app_tag
from ..auth import current_actor
from ..humanize import app_names, human_size
from ..inbox import (
    InboxItem,
    ReadMarks,
    ask_items,
    drop_items,
    event_items,
    gather,
    handoff_items,
    limit_items,
    mail_items,
    nudge_items,
    offline_items,
    org_items,
    pairing_items,
    peer_items,
    request_items,
    wake_items,
)
from .handoffs import handoff_row
from .kit import FormHandler, Handler, Kit
from .settings import group_conversations
from .shared_list import list_items

# Files paired people sent, as many as the Inbox lists.
DROPS_LISTED = 50


@dataclass(frozen=True)
class InboxPages:
    inbox_page: Handler
    inbox_mark: FormHandler


def _target(show: str, key: str = "") -> str:
    params = {k: v for k, v in (("show", show), ("item", key)) if v}
    return "/inbox" + (f"?{urlencode(params)}" if params else "")


def inbox_pages(kit: Kit) -> InboxPages:
    ctx = kit.ctx
    peer_requests = kit.peer_requests
    blocking = kit.blocking
    render = kit.render
    flash = kit.flash

    def collect(email: str) -> list[InboxItem]:
        apps: dict[str, str] = {}
        grants = ctx.mcp_oauth.list_grants(current_actor.get()) if ctx.mcp_oauth else []
        if ctx.mcp_oauth is not None:
            apps = app_names(grants)
        groups: list[list[InboxItem]] = [request_items(ctx.requests.recent(100), apps)]
        if peer_requests is not None:
            groups.append(peer_items(*peer_requests.inbox(email)))
        if ctx.asks is not None:
            groups.append(ask_items(ctx.asks.views(email)))
        if ctx.orgs is not None:
            groups.append(org_items(ctx.orgs.mine(email)[1], ctx.orgs.notes(email)))
        mine = ctx.limits_of(email)
        if ctx.handoffs is not None:
            rows = [handoff_row(view, mine) for view in ctx.handoffs_of(email)]
            groups.append(handoff_items(rows))
            groups.append(list_items(ctx.shared_lists_of(email)))
        if ctx.limits is not None:
            names = {f"app:{g.id}": apps.get(f"app:{app_tag(g.id)}", g.client_name) for g in grants}
            names |= {n: n.partition(":")[2] for n in mine if n.startswith("peer:")}
            groups.append(limit_items(mine, names))
        if ctx.mailbox is not None:
            groups.append(pairing_items(ctx.mailbox.list_links(email)["links"]))
            groups.append(
                wake_items(ctx.mailbox.webhook_asks(email), ctx.mailbox.webhook_notes(email))
            )
            groups.append(mail_items(group_conversations(ctx.mailbox.owner_messages(email))))
            plans = [
                plan for pair in ctx.mailbox.pair_details(email).values() for plan in pair["plans"]
            ]
            # The mailbox's own clock: the one its requests and plans were stamped with.
            now = float(ctx.mailbox.clock())
            groups.append(nudge_items(ctx.mailbox.owner_tasks(email).values(), plans, now))
        if ctx.events is not None:
            groups.append(event_items(ctx.events.host_asks(email), ctx.events.host_notes(email)))
        called = {g.id: g.client_name for g in grants}
        groups.append(
            offline_items(
                ctx.mailbox.wake_failures(email, list(called)) if ctx.mailbox is not None else [],
                ctx.events.subscriptions(email) if ctx.events is not None else [],
                called,
            )
        )
        if ctx.drops is not None:
            groups.append(drop_items(ctx.drops.received(DROPS_LISTED), human_size))
        return gather(*groups)

    def push_off(email: str) -> bool:
        """Notifications are offered on this server and no browser of theirs has them on."""
        if ctx.pusher is None:
            return False
        try:
            return not ctx.pusher.subscriptions(email).all()
        except Exception:  # noqa: BLE001 - only a hint on the page
            return False

    def load(email: str, open_key: str, peek: bool) -> tuple[list[InboxItem], InboxItem | None]:
        items = collect(email)
        marks = ReadMarks(ctx.store)
        loaded = marks.load()
        ReadMarks.apply(items, loaded)
        chosen = next((item for item in items if item.key == open_key), None)
        # Opening an item reads it. One that waits for a decision stays unread until then.
        # A page that only looks for news (`peek`, ui.js) reads nothing.
        if chosen is not None and chosen.unread and not chosen.waiting and not peek:
            marks.mark_read(items, chosen.key, loaded)
        return items, chosen

    async def inbox_page(request: Request) -> Response:
        email = str(request.session.get("owner") or "")
        show = "all" if request.query_params.get("show") == "all" else ""
        open_key = request.query_params.get("item") or ""
        peek = request.query_params.get("peek") == "1"
        items, chosen = await blocking(load, email, open_key, peek)
        push_hint = await blocking(push_off, email)
        unread = [item for item in items if item.unread]
        # The open item stays in the Unread list after reading it, so the list doesn't jump.
        rows = items if show else [i for i in items if i.unread or i is chosen]
        return render(
            request,
            "inbox.html",
            rows=rows,
            chosen=chosen,
            missing=bool(open_key) and chosen is None,
            show=show,
            unread_count=len(unread),
            push_hint=push_hint,
            any_unread=any(not item.waiting for item in unread),
            here=_target(show, chosen.key if chosen else ""),
            link=lambda key: _target(show, key),
        )

    async def inbox_mark(request: Request, form: dict[str, str]) -> Response:
        email = str(request.session.get("owner") or "")
        action = form.get("action") or ""
        key = form.get("item") or ""
        show = "all" if form.get("show") == "all" else ""

        def act() -> Any:
            items = collect(email)
            marks = ReadMarks(ctx.store)
            if action == "all":
                return marks.mark_all_read(items)
            if action == "unread":
                marks.mark_unread(items, key)
            elif action == "read":
                marks.mark_read(items, key)
            return None

        if action not in ("all", "read", "unread"):
            return RedirectResponse(_target(show), status_code=303)
        waiting = await blocking(act)
        if action == "all":
            flash(
                request,
                "ok",
                f"Marked read. {waiting} still waiting for your decision."
                if waiting
                else "Marked read.",
            )
            return RedirectResponse(_target(show), status_code=303)
        # After "Mark unread" go back to the list, so the item isn't read again at once.
        return RedirectResponse(_target(show, "" if action == "unread" else key), status_code=303)

    return InboxPages(inbox_page=inbox_page, inbox_mark=inbox_mark)

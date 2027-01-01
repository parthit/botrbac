"""Web dashboard: sign-in, connections, Drive browser, allowlist, access requests, activity.

Google is asked twice. Step 1 (`/auth/login`) signs the person in with `openid` and
`email` only, and sets a signed, httponly, SameSite=Lax session cookie. Step 2
(`/connect`) is a separate, explicit choice that asks for the wider scopes of one
connection (Google Drive today, see `connections.py`) and stores that refresh token.
Pages that need Drive send a signed-in person without a connection to `/connect`.
Each person sees only their own data.
`OWNER_EMAIL` is the admin and the only account that can open `/admin`. MCP bearer tokens
are never consulted here, and the MCP endpoint never reads this cookie (it is a separate
ASGI app behind BearerAuthMiddleware). Every POST requires the per-session CSRF token, and
a cross-origin `Origin` is refused.

This module holds the session, CSRF and error wrappers and `build_dashboard`, which owns
the route table. The handlers are in `pages/`, one module per group of routes; each gets
the helpers it needs as a `Kit` (pages/kit.py). The pieces around them are their own
modules: `dashboard_context.py` (the context), `rendering.py` (templates),
`security_headers.py`, `static_assets.py` and `public_site.py` (legal pages, robots.txt,
the sitemap).
"""

import hmac
import logging
import os
from collections.abc import Awaitable, Callable, Coroutine
from functools import partial
from typing import Any
from urllib.parse import urlencode

import anyio
import anyio.to_thread
from itsdangerous import URLSafeTimedSerializer
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from botrbac_cli import __version__

from .ask_pages import AskKit, ask_routes
from .audit import audit_owner
from .auth import current_actor
from .dashboard_context import DashboardContext, is_drive_failure
from .drive_client import is_connection_ended
from .errors import report_exception
from .metrics import ADMIN_METRICS_PATH
from .oauth import refresh_access_token
from .observability import current_request_id
from .ops import store_check
from .org_pages import OrgKit, org_routes
from .pages.account import DELETE_PATH, DELETED_PATH, account_pages
from .pages.admin import admin_pages
from .pages.common import (
    DROP_FORM_OVERHEAD,
    DROP_PIECE_LIMIT,
    DROP_UPLOAD_LIMIT,
    SESSION_MAX_AGE,
    OwnerNotConnectedError,
    _end_of_day,
    session_cookie_name,
    warm,
)
from .pages.connections import connection_pages
from .pages.consent import consent_pages
from .pages.drops import drop_pages
from .pages.files import file_pages
from .pages.gmail import gmail_pages
from .pages.google_calendar import calendar_pages
from .pages.handoffs import handoff_pages
from .pages.hours import hours_pages
from .pages.inbox import inbox_pages
from .pages.keys import keys_pages
from .pages.kit import Handler, Kit
from .pages.limits import limits_pages
from .pages.metrics import metrics_pages
from .pages.outlook import outlook_pages
from .pages.push import push_pages
from .pages.requests import request_pages
from .pages.settings import settings_pages
from .pages.shared_list import shared_list_pages
from .pages.sharing import sharing_pages
from .pages.signin import signin_pages
from .pages.tasks import task_pages
from .pages.twitter import twitter_pages
from .pages.vault import vault_pages
from .peer_request_pages import Kit as PeerRequestKit
from .peer_request_pages import page_routes as peer_request_routes
from .peer_requests import PeerRequestService
from .public_site import (
    legal_routes,
)
from .ratelimit import AccountLimiter
from .rendering import (
    _env,
    _no_bidi_controls,
    action_done,
    flash,
    render,
    render_plain,
    source_link,
    wants_json,
)
from .scope import InvalidInputError
from .security_headers import (
    SecurityHeadersMiddleware,
)
from .setup_check import setup_steps
from .static_assets import (
    confirm_script,
)
from .store.page_reads import page_reads
from .terminal.feature import Kit as TerminalKit

logger = logging.getLogger(__name__)

# Requests a minute one account may make to what costs the most: a search or a batch is
# many Google Drive calls, and /picker/session hands the page an access token.
PICKER_LIMIT = 30
SEARCH_LIMIT = 40
BATCH_LIMIT = 30
DATA_LIMIT = 6
# Exports of an organization's activity: each may read every row its people have.
ORG_EXPORT_LIMIT = 10
# The pieces of a held file, sent or fetched one after another, are counted on their own.
PIECES_LIMIT = 900

STATE_SALT = "sdm-oauth-state"
BROWSE_PAGE_SIZE = 200

# Searches per person per minute on "Shared with me". Each one reads every sharer's Drive.
SHARED_SEARCH_LIMIT = 20
# Folder lookups one Files page may make to work out search-result paths and
# folder-inherited access. Past this, the remaining rows say to open their folder.
SEARCH_LOOKUPS = 40


async def blocking[T](fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    return await anyio.to_thread.run_sync(partial(fn, *args, **kwargs))


def safe_next(value: str | None) -> str:
    """A same-site path, else "/". Browsers drop tabs and newlines from a URL, so
    "/\t/evil.example" in a link would become "//evil.example"; refuse those too."""
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    if any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in value):
        return "/"
    return value


def origin_of(url: str) -> str:
    scheme, _, rest = url.partition("://")
    return f"{scheme}://{rest.split('/', 1)[0]}"


def build_dashboard(ctx: DashboardContext) -> Starlette:
    settings = ctx.settings
    # Public facts about this site for the page head and footer: its address (share
    # previews) and who to contact, when the deployment sets one.
    _env.globals["site"] = {
        "base_url": (settings.app_base_url or "").rstrip("/"),
        "contact": settings.contact_email,
        # Claude Code signs in through a loopback callback (claude mcp add --callback-port
        # 8787), which this server accepts only with OAUTH_LOOPBACK_CALLBACK on. The pages
        # show the Claude Code recipe only then.
        "claude_code": settings.oauth_loopback_callback,
        **source_link(settings.source_repo_url),
    }
    missing = settings.dashboard_missing()
    if missing or ctx.oauth is None:
        on_vercel = bool(os.environ.get("VERCEL", "").strip())

        async def not_configured(request: Request) -> Response:
            return render_plain(
                "setup.html",
                status_code=503,
                steps=setup_steps(settings, on_vercel),
                on_vercel=on_vercel,
            )

        return Starlette(
            routes=[
                *legal_routes(),
                Route("/{path:path}", not_configured, methods=["GET", "POST"]),
            ],
            middleware=[Middleware(SecurityHeadersMiddleware)],
        )

    assert settings.session_secret is not None and settings.app_base_url is not None
    oauth = ctx.oauth
    serializer = URLSafeTimedSerializer(settings.session_secret.get_secret_value(), STATE_SALT)
    app_origin = origin_of(settings.app_base_url)
    # Requests between paired people, for people only (peer_requests.py). Off wherever
    # Sharing is off.
    peer_requests = (
        PeerRequestService(
            ctx.directory,
            ctx.mailbox,
            on_create=(
                (lambda person, req: ctx.pusher.notify(person, f"peer:{req.id}"))
                if ctx.pusher is not None
                else None
            ),
        )
        if ctx.directory is not None and ctx.mailbox is not None and ctx.ext_allowlist is not None
        else None
    )

    async def remember_pending(
        request: Request,
        alongside: Callable[[Request], Awaitable[None]] | None = None,
        count: Callable[[], Coroutine[Any, Any, None]] | None = None,
    ) -> None:
        """The nav badges for this page, off the event loop. The three lookups are
        independent store reads, so they run side by side rather than one after another.
        `alongside` is a page's own store reads that need nothing else (the Files tabs'
        count): they run beside the badges instead of after them. So does `count`, the
        rate limiter's own (owner_only)."""
        actor = current_actor.get()
        request.state.pending_count = 0
        request.state.reconsent = False
        request.state.mailbox_count = 0
        request.state.own_pair_count = 0
        request.state.in_org = False

        waiting: list[int] = []

        async def add(count: Callable[..., int], *args: Any) -> None:
            try:
                waiting.append(await blocking(count, *args))
            except Exception:
                logger.exception("pending request count failed")

        async def pending() -> None:
            async with anyio.create_task_group() as counts:
                counts.start_soon(add, ctx.waiting_here, actor)
                if peer_requests is not None and actor:
                    counts.start_soon(add, peer_requests.pending_count, actor)
                if ctx.asks is not None and actor:
                    counts.start_soon(add, ctx.asks.waiting_count, actor)
                if ctx.terminal is not None and actor:
                    counts.start_soon(add, ctx.terminal.requests.waiting_count, actor)
                counts.start_soon(organizations)
            request.state.pending_count = sum(waiting)

        async def organizations() -> None:
            if ctx.orgs is None or not actor:
                return
            try:
                request.state.in_org, invites = await blocking(ctx.orgs.menu, actor)
                waiting.append(invites)
            except Exception:
                logger.exception("organization check failed")

        async def reconsent() -> None:
            try:
                request.state.reconsent = await blocking(ctx.reconsent_needed)
            except Exception:
                logger.exception("reconsent check failed")

        async def mailbox() -> None:
            # Nav badges: pairings waiting on this person's approval. Pairings with other
            # people are on Sharing; pairings of two of their own assistants on Mailbox.
            if ctx.mailbox is None or not actor:
                return
            try:
                people, own = await blocking(ctx.mailbox.needs_approval_counts, actor)
                request.state.mailbox_count = people
                request.state.own_pair_count = own
            except Exception:
                logger.exception("mailbox approval count failed")

        async def extra() -> None:
            if alongside is None:
                return
            try:
                await alongside(request)
            except Exception:
                # The page reads it again itself, so a failure here only costs time.
                logger.exception("page counts failed")

        async with anyio.create_task_group() as tg:
            tg.start_soon(pending)
            tg.start_soon(reconsent)
            tg.start_soon(mailbox)
            tg.start_soon(extra)
            if count is not None:
                tg.start_soon(count)

    def session_user(request: Request) -> str | None:
        """Signed-in email (step 1). A Drive connection (step 2) is not required here."""
        owner = request.session.get("owner")
        if not isinstance(owner, str) or not owner or ctx.directory is None:
            return None
        if not settings.sign_in_allowed(owner):
            return None
        # The session record and the user index, read together.
        if not ctx.directory.signed_in(request.session.get("sid"), owner):
            return None
        return owner

    async def signed_in_user(request: Request) -> str | None:
        """`session_user` off the event loop: it reads the session record and the user
        index from the store, and one slow store call must not stall every other
        request this instance is serving."""
        return await blocking(session_user, request)

    def connect_redirect(request: Request) -> RedirectResponse:
        target = request.url.path
        if request.url.query:
            target += "?" + request.url.query
        if request.method != "GET":
            target = "/"
        return RedirectResponse(f"/connect?{urlencode({'next': target})}", status_code=303)

    def refused(
        request: Request,
        status: int,
        message: str,
        *,
        title: str | None = None,
        actions: list[dict[str, Any]] | None = None,
    ) -> Response:
        """An error for a dashboard request: JSON for a background row action (ui.js
        shows the message next to the row), otherwise the styled error page. `actions`
        replaces the page's default buttons (href, label, primary)."""
        if wants_json(request):
            return JSONResponse(
                {
                    "ok": False,
                    "kind": "error",
                    # Shown by ui.js outside any template (see rendering.action_done).
                    "message": _no_bidi_controls(message),
                    "changed": False,
                    "request_id": current_request_id(),
                },
                status_code=status,
            )
        return render(request, "error.html", status, message=message, title=title, actions=actions)

    def came_from(request: Request) -> str:
        """The dashboard page a form was sent from (its Referer, when it is this site),
        else "/". For a "Sign in" link that brings the person back there."""
        referer = request.headers.get("referer") or ""
        if not app_origin or origin_of(referer) != app_origin:
            return "/"
        rest = referer[len(app_origin) :]
        return safe_next(rest) if rest.startswith("/") else "/"

    def safely(handler: Handler) -> Handler:
        """For pages that handle sign-in themselves: a store or network failure becomes
        the styled error page (with the security headers) instead of a bare 500."""

        async def wrapped(request: Request) -> Response:
            try:
                return await handler(request)
            except Exception as exc:
                report_exception(exc, where="dashboard")
                if is_connection_ended(exc):
                    return refused(
                        request,
                        502,
                        "Google ended your Google Drive connection. Reconnect Google Drive "
                        "on Connections, under Services, then try again.",
                        title="Reconnect Google Drive",
                    )
                return refused(request, 500, "Something went wrong on our side. Try again.")

        return wrapped

    def warming(*reads: Callable[[], Any]) -> Callable[[Request], Awaitable[None]]:
        """An `alongside` for `owner_only`: store reads a page is about to make, started
        together beside the nav badges (pages/common.py `warm`). The page then finds
        them already read instead of waiting for each in turn."""

        async def run(request: Request) -> None:
            await blocking(warm, *reads)

        return run

    def my_grants() -> Any:
        return ctx.mcp_oauth.list_grants(current_actor.get()) if ctx.mcp_oauth else []

    def my_roles() -> Any:
        return ctx.agent_roles.all() if ctx.agent_roles is not None else []

    limiter = AccountLimiter(ctx.store)

    def limits_for(request: Request) -> dict[str, int]:
        """How often this account may ask for this, by the counter's name."""
        path = request.url.path
        if "/piece/" in path:
            return {"dash-pieces": PIECES_LIMIT}
        limits = {"dash": settings.dashboard_rate_limit}
        if path == "/picker/session":
            limits["dash-picker"] = PICKER_LIMIT
        elif path == "/files" and request.query_params.get("q"):
            limits["dash-search"] = SEARCH_LIMIT
        elif path == "/files/batch":
            limits["dash-batch"] = BATCH_LIMIT
        elif path == "/settings/data.json":
            limits["dash-data"] = DATA_LIMIT
        elif path.startswith("/orgs/") and path.endswith("/activity/export"):
            limits["dash-org-export"] = ORG_EXPORT_LIMIT
        return limits

    def slow_down(request: Request) -> Response:
        answer = refused(
            request,
            429,
            "That was a lot of requests in one minute, so this one was not done. Wait a "
            "minute, then try again.",
            title="Too fast",
            actions=[{"href": came_from(request), "label": "Go back", "primary": True}],
        )
        answer.headers["retry-after"] = str(limiter.window)
        return answer

    def owner_only(
        handler: Handler, *, alongside: Callable[[Request], Awaitable[None]] | None = None
    ) -> Handler:
        """Signed-in people only. `alongside`: store reads the page needs that can run
        with the nav badges (remember_pending)."""

        async def wrapped(request: Request) -> Response:
            email = await signed_in_user(request)
            if not email:
                if request.method != "GET":
                    # The session cookie may still name them, so the page would show the
                    # dashboard menu and no way back in: give the sign-in link here.
                    login_href = f"/login?{urlencode({'next': came_from(request)})}"
                    return refused(
                        request,
                        403,
                        "You are signed out. Sign in again, then repeat that step.",
                        title="Signed out",
                        actions=[{"href": login_href, "label": "Sign in", "primary": True}],
                    )
                target = request.url.path
                if request.url.query:
                    target += "?" + request.url.query
                return RedirectResponse(f"/login?{urlencode({'next': target})}", status_code=303)
            limits = limits_for(request)
            if limiter.over(limits, email):
                return slow_down(request)

            within = True

            async def count() -> None:
                nonlocal within
                within = await blocking(limiter.allow, limits, email)

            async def answer() -> Response:
                # Counted beside the page's first store reads, so it adds no wait.
                await remember_pending(request, alongside, count)
                return await handler(request) if within else slow_down(request)

            reset = current_actor.set(email)
            try:
                if request.method != "GET":
                    return await answer()
                # A page asks the store for the same things in several places; while it
                # is built, each is read once (store/page_reads.py).
                with page_reads():
                    return await answer()
            except OwnerNotConnectedError:
                if wants_json(request):
                    return refused(
                        request,
                        409,
                        "Google Drive is not connected. Connect it on Connections, under "
                        "Services, then try again.",
                    )
                return connect_redirect(request)
            except InvalidInputError as exc:
                if request.method == "GET" and request.url.path == "/files":
                    files = {"href": "/files", "label": "Open Files", "primary": True}
                    return refused(
                        request, 400, str(exc), title="Folder not found", actions=[files]
                    )
                return refused(request, 400, str(exc))
            except Exception as exc:
                report_exception(exc, where="dashboard")
                if is_connection_ended(exc):
                    return refused(
                        request,
                        502,
                        "Google ended your Google Drive connection, so nothing changed. "
                        "Reconnect Google Drive on Connections, under Services, then try again.",
                        title="Reconnect Google Drive",
                    )
                if is_drive_failure(exc):
                    return refused(request, 502, "A Google Drive request failed. Try again.")
                # Not Google: the store, or a bug here. Saying "Drive" would send the
                # person (and whoever reads the report) to the wrong place.
                return refused(request, 500, "Something went wrong on our side. Try again.")
            finally:
                current_actor.reset(reset)

        return wrapped

    async def check_csrf(request: Request) -> dict[str, str] | str:
        """The form's fields, or why it was refused: "origin" (sent from another site
        address) or "token" (the page's form token is missing or out of date)."""
        origin = request.headers.get("origin")
        if origin is not None and origin != app_origin:
            return "origin"
        form = await request.form()
        sent = form.get("csrf")
        expected = request.session.get("csrf")
        if (
            not isinstance(sent, str)
            or not isinstance(expected, str)
            or not expected
            # Bytes: compare_digest raises TypeError on non-ASCII text.
            or not hmac.compare_digest(sent.encode(), expected.encode())
        ):
            return "token"
        return {k: v for k, v in form.items() if isinstance(v, str)}

    def csrf_protected(
        handler: Callable[[Request, dict[str, str]], Awaitable[Response]],
    ) -> Handler:
        async def wrapped(request: Request) -> Response:
            form = await check_csrf(request)
            if isinstance(form, str):
                audit_owner("csrf", "deny", path=request.url.path, reason=form)
                if form == "origin":
                    return refused(
                        request,
                        403,
                        "This form was sent from a different web address than this site’s "
                        f"({app_origin}), so it was refused. Open the dashboard at that "
                        "address and try again.",
                        title="Wrong web address",
                        actions=[{"href": "/", "label": "Open the dashboard", "primary": True}],
                    )
                return refused(
                    request,
                    403,
                    "This page is out of date, so nothing was changed. "
                    "Go back, reload it and try again.",
                    title="Please try again",
                )
            return await handler(request, form)

        return owner_only(wrapped)

    def fresh_access_token(*args: Any, **kwargs: Any) -> str:
        # Looked up here on each call, like the three limits below: tests replace
        # these names on this module and expect the pages to see the new value.
        return refresh_access_token(*args, **kwargs)

    kit = Kit(
        ctx=ctx,
        settings=settings,
        oauth=oauth,
        serializer=serializer,
        peer_requests=peer_requests,
        logger=logger,
        signed_in_user=signed_in_user,
        remember_pending=remember_pending,
        connect_redirect=connect_redirect,
        refused=refused,
        render=render,
        render_plain=render_plain,
        flash=flash,
        action_done=action_done,
        wants_json=wants_json,
        blocking=blocking,
        safe_next=safe_next,
        browse_page_size=lambda: BROWSE_PAGE_SIZE,
        search_lookups=lambda: SEARCH_LOOKUPS,
        shared_search_limit=lambda: SHARED_SEARCH_LIMIT,
        refresh_access_token=fresh_access_token,
    )

    async def picked(request: Request, ids: str, next_url: str, request_id: str) -> Response:
        # The Files pages are built after the sign-in pages, which own the OAuth callback.
        return await files.picked(request, ids, next_url, request_id)

    signin = signin_pages(kit, picked)
    x_pages = twitter_pages(kit)
    mail_pages = gmail_pages(kit)
    cal_pages = calendar_pages(kit)
    outlook = {key: outlook_pages(kit, key) for key in ("outlook", "outlook_calendar")}
    key_pages = keys_pages(kit)
    kept = vault_pages(kit)
    conn = connection_pages(
        kit,
        start_oauth=signin.start_oauth,
        login_rate_limited=signin.login_rate_limited,
        twitter=x_pages,
        gmail=mail_pages,
        google_calendar=cal_pages,
        outlook=outlook,
    )
    files = file_pages(kit)
    share = sharing_pages(kit, still_covered=files.still_covered)
    drops = drop_pages(kit)
    reqs = request_pages(kit)
    inbox = inbox_pages(kit)
    push = push_pages(kit)
    admin = admin_pages(kit)
    consent = consent_pages(kit)
    account = account_pages(kit)
    times = hours_pages(kit)
    amounts = limits_pages(kit)
    work = task_pages(kit)
    hand = handoff_pages(kit) if ctx.handoffs is not None else None
    lists = shared_list_pages(kit) if ctx.handoffs is not None and ctx.handoffs.shared else None
    prefs = settings_pages(
        kit,
        drive_row_connected=conn.drive_row_connected,
        browse=files.browse,
        access=files.access,
        notion_files=conn.notion_files,
        onedrive_files=conn.onedrive_files,
        twitter_files=x_pages.twitter_files,
        gmail_files=mail_pages.gmail_files,
        google_calendar_files=cal_pages.files,
        outlook_files={key: pages.files for key, pages in outlook.items()},
        vault_files=kept.vault_files,
        sharing=share.sharing,
        shared_overview=drops.shared_overview,
        activity=reqs.activity,
    )

    storage_ok = store_check(lambda: ctx.store.get("meta:ready"))

    async def status_page(request: Request) -> Response:
        """Public: whether this copy works, and the admin's notice. Says nothing about
        who uses it or how it is set up."""
        ok = await blocking(storage_ok)
        notice = await blocking(ctx.notice.current) if ok and ctx.notice is not None else None
        # Built without the session, so it also works while the store does not.
        return render_plain(
            "status.html",
            status_code=200 if ok else 503,
            storage_ok=ok,
            notice=notice,
            version=__version__,
            nav="/status",
        )

    async def not_found(request: Request) -> Response:
        return render(request, "error.html", 404, message="Page not found.")

    signed_in_not_found = owner_only(not_found)

    async def unknown_page(request: Request) -> Response:
        """An address that is not a page. Signed out, say so instead of sending a mistyped
        link to the sign-in screen as if the page existed."""
        if await signed_in_user(request):
            return await signed_in_not_found(request)
        return render_plain(
            "error.html", 404, message="This page doesn’t exist.", title="Page not found"
        )

    def my_vault() -> Any:
        return ctx.item_vault.items() if ctx.item_vault is not None else None

    connections_reads = warming(
        ctx.allowlist.entries, my_roles, ctx.connection_rows, my_grants, my_vault
    )
    routes = [
        Route("/confirm.js", confirm_script, methods=["GET"]),
        Route("/login", safely(signin.login), methods=["GET"]),
        Route("/auth/login", safely(signin.auth_login), methods=["GET"]),
        Route("/auth/callback", safely(signin.auth_callback), methods=["GET"]),
        Route("/connect", owner_only(conn.connect_page), methods=["GET"]),
        Route("/connect/{key}", csrf_protected(conn.connect_start), methods=["POST"]),
        Route("/connect/{key}/disconnect", csrf_protected(conn.connect_remove), methods=["POST"]),
        Route("/connect/notion/callback", owner_only(conn.notion_callback), methods=["GET"]),
        Route("/notion/allow", csrf_protected(conn.notion_allow), methods=["POST"]),
        Route("/notion/remove", csrf_protected(conn.notion_remove), methods=["POST"]),
        Route("/connect/onedrive/callback", owner_only(conn.onedrive_callback), methods=["GET"]),
        Route("/onedrive/allow", csrf_protected(conn.onedrive_allow), methods=["POST"]),
        Route("/onedrive/remove", csrf_protected(conn.onedrive_remove), methods=["POST"]),
        Route("/connect/twitter/callback", owner_only(x_pages.twitter_callback), methods=["GET"]),
        Route("/twitter/allow", csrf_protected(x_pages.twitter_allow), methods=["POST"]),
        Route("/twitter/remove", csrf_protected(x_pages.twitter_remove), methods=["POST"]),
        Route("/twitter/actions", csrf_protected(x_pages.twitter_actions), methods=["POST"]),
        Route("/twitter/import", csrf_protected(x_pages.twitter_import), methods=["POST"]),
        Route(
            "/twitter/remove-accounts",
            csrf_protected(x_pages.twitter_remove_accounts),
            methods=["POST"],
        ),
        *(
            route
            for key, pages in outlook.items()
            for route in (
                Route(f"/connect/{key}/callback", owner_only(pages.callback), methods=["GET"]),
                Route(f"/{key}/allow", csrf_protected(pages.allow), methods=["POST"]),
                Route(f"/{key}/remove", csrf_protected(pages.remove), methods=["POST"]),
            )
        ),
        Route("/connect/gmail/callback", owner_only(mail_pages.gmail_callback), methods=["GET"]),
        Route("/gmail/allow", csrf_protected(mail_pages.gmail_allow), methods=["POST"]),
        Route("/gmail/remove", csrf_protected(mail_pages.gmail_remove), methods=["POST"]),
        Route("/connect/google_calendar/callback", owner_only(cal_pages.callback), methods=["GET"]),
        Route("/google-calendar/allow", csrf_protected(cal_pages.allow), methods=["POST"]),
        Route("/google-calendar/remove", csrf_protected(cal_pages.remove), methods=["POST"]),
        Route("/keys", owner_only(key_pages.keys_home), methods=["GET"]),
        Route("/keys/{key_id}", owner_only(key_pages.key_page), methods=["GET"]),
        Route("/keys/{key_id}/limits", csrf_protected(key_pages.key_limits), methods=["POST"]),
        Route("/keys/{key_id}/lock", csrf_protected(key_pages.key_lock), methods=["POST"]),
        Route("/keys/{key_id}/endpoint", csrf_protected(key_pages.key_endpoint), methods=["POST"]),
        Route("/keys/{key_id}/note", csrf_protected(key_pages.key_note_remove), methods=["POST"]),
        Route("/vault/add", csrf_protected(kept.vault_add), methods=["POST"]),
        Route("/vault/{item_id}/replace", csrf_protected(kept.vault_replace), methods=["POST"]),
        Route("/vault/{item_id}/{action}", csrf_protected(kept.vault_act), methods=["POST"]),
        Route("/logout", csrf_protected(signin.logout), methods=["POST"]),
        Route("/", safely(files.home), methods=["GET"]),
        Route(
            "/overview",
            owner_only(
                files.overview,
                alongside=warming(
                    ctx.allowlist.entries,
                    ctx.connection_rows,
                    my_grants,
                    lambda: ctx.first_reads.recent() if ctx.first_reads else None,
                    files.own_connector_noted,
                    my_vault,
                    lambda: ctx.notice.current() if ctx.notice is not None else None,
                ),
            ),
            methods=["GET"],
        ),
        Route(
            "/files", owner_only(prefs.files_page, alongside=prefs.files_counts), methods=["GET"]
        ),
        Route("/browse", prefs.moved("/files"), methods=["GET"]),
        Route("/picker/session", owner_only(files.picker_session), methods=["GET"]),
        Route("/picker/redirect", csrf_protected(signin.pick_start), methods=["POST"]),
        Route("/grant", csrf_protected(files.grant), methods=["POST"]),
        Route("/revoke", csrf_protected(files.revoke), methods=["POST"]),
        Route("/files/batch", csrf_protected(files.files_batch), methods=["POST"]),
        Route("/access", prefs.moved("/files", tab="allowed"), methods=["GET"]),
        Route("/sharing", owner_only(prefs.sharing_hub), methods=["GET"]),
        Route(
            "/settings",
            owner_only(prefs.settings_page, alongside=connections_reads),
            methods=["GET"],
        ),
        Route(
            "/connections",
            owner_only(prefs.settings_page, alongside=connections_reads),
            methods=["GET"],
        ),
        Route(DELETE_PATH, owner_only(account.delete_page), methods=["GET"]),
        Route(DELETE_PATH, csrf_protected(account.delete_account), methods=["POST"]),
        Route(DELETED_PATH, safely(account.deleted_page), methods=["GET"]),
        Route("/settings/data.json", owner_only(account.download_data), methods=["GET"]),
        Route(
            "/settings/sign-out-everywhere",
            csrf_protected(account.sign_out_everywhere),
            methods=["POST"],
        ),
        Route("/setup/own-connector", csrf_protected(files.own_connector_off), methods=["POST"]),
        Route("/status", safely(status_page), methods=["GET"]),
        Route("/sharing/add", csrf_protected(share.share_add), methods=["POST"]),
        Route("/sharing/remove", csrf_protected(share.share_remove), methods=["POST"]),
        Route("/sharing/audience", csrf_protected(share.share_audience), methods=["POST"]),
        Route("/first-reads/clear", csrf_protected(share.first_reads_clear), methods=["POST"]),
        Route("/oauth/grants/role", csrf_protected(prefs.oauth_grant_role), methods=["POST"]),
        Route(
            "/oauth/grants/features", csrf_protected(prefs.oauth_grant_features), methods=["POST"]
        ),
        Route("/hours/add", csrf_protected(times.hours_add), methods=["POST"]),
        Route("/hours/remove", csrf_protected(times.hours_remove), methods=["POST"]),
        Route("/limits/set", csrf_protected(amounts.limits_set), methods=["POST"]),
        Route("/limits/clear", csrf_protected(amounts.limits_clear), methods=["POST"]),
        Route("/limits/more", csrf_protected(amounts.limits_more), methods=["POST"]),
        Route("/limits/stop", csrf_protected(amounts.limits_stop), methods=["POST"]),
        Route(
            "/settings/notifications",
            csrf_protected(prefs.notifications_save),
            methods=["POST"],
        ),
        *(
            [
                # Before sign-in it says only that somebody has a task for you.
                Route("/handoff/i", safely(hand.invite_page), methods=["GET"]),
                Route("/handoff/i", csrf_protected(hand.invite_open), methods=["POST"]),
                Route("/handoff/i/{token}", safely(hand.invite_link), methods=["GET"]),
                Route("/handoffs", owner_only(hand.index), methods=["GET"]),
                Route("/handoffs/new", owner_only(hand.new_page), methods=["GET"]),
                Route("/handoffs/new", csrf_protected(hand.new_save), methods=["POST"]),
                Route("/handoffs/with/{link_id}", owner_only(hand.pairing_page), methods=["GET"]),
                Route(
                    "/handoffs/with/{link_id}",
                    csrf_protected(hand.pairing_save),
                    methods=["POST"],
                ),
                *(
                    (
                        Route("/handoffs/list/{link_id}", owner_only(lists.page), methods=["GET"]),
                        Route(
                            "/handoffs/list/{link_id}",
                            csrf_protected(lists.save),
                            methods=["POST"],
                        ),
                        Route(
                            "/handoffs/list/{link_id}/act",
                            csrf_protected(lists.act),
                            methods=["POST"],
                        ),
                    )
                    if lists is not None
                    else ()
                ),
                Route("/handoffs/{handoff_id}", owner_only(hand.show), methods=["GET"]),
                Route("/handoffs/{handoff_id}/send", csrf_protected(hand.send), methods=["POST"]),
                Route("/handoffs/{handoff_id}/act", csrf_protected(hand.act), methods=["POST"]),
                Route(
                    "/handoffs/{handoff_id}/change", owner_only(hand.change_page), methods=["GET"]
                ),
                Route(
                    "/handoffs/{handoff_id}/change",
                    csrf_protected(hand.change_save),
                    methods=["POST"],
                ),
                Route("/handoffs/{handoff_id}/files", owner_only(hand.files_page), methods=["GET"]),
                Route(
                    "/handoffs/{handoff_id}/files",
                    csrf_protected(hand.files_save),
                    methods=["POST"],
                ),
            ]
            if hand is not None
            else []
        ),
        *(
            [
                Route(
                    "/tasks",
                    owner_only(work.tasks_page, alongside=warming(my_grants)),
                    methods=["GET"],
                ),
                Route("/tasks/cancel", csrf_protected(work.task_cancel), methods=["POST"]),
                Route("/tasks/alarms", csrf_protected(work.alarm_act), methods=["POST"]),
                Route("/tasks/lease", csrf_protected(work.lease_save), methods=["POST"]),
            ]
            if ctx.tasks is not None
            else []
        ),
        Route("/roles/save", csrf_protected(prefs.role_save), methods=["POST"]),
        Route("/roles/delete", csrf_protected(prefs.role_delete), methods=["POST"]),
        Route("/oauth/grants/rename", csrf_protected(prefs.oauth_grant_rename), methods=["POST"]),
        Route("/shared", prefs.moved("/sharing", tab="with-me"), methods=["GET"]),
        Route("/shared/search", owner_only(drops.shared_search), methods=["GET"]),
        Route("/shared/browse", owner_only(drops.shared_browse), methods=["GET"]),
        Route("/shared/open", owner_only(drops.shared_open), methods=["GET"]),
        Route("/shared/download", owner_only(drops.shared_download), methods=["GET"]),
        Route(
            "/shared/send",
            drops.body_limited(
                csrf_protected(drops.drop_send), DROP_UPLOAD_LIMIT + DROP_FORM_OVERHEAD
            ),
            methods=["POST"],
        ),
        Route("/shared/send/start", csrf_protected(drops.drop_begin), methods=["POST"]),
        Route(
            "/shared/send/{upload_id}/piece/{n}",
            drops.body_limited(
                csrf_protected(drops.drop_piece_put), DROP_PIECE_LIMIT + DROP_FORM_OVERHEAD
            ),
            methods=["POST"],
        ),
        Route(
            "/shared/send/{upload_id}/finish", csrf_protected(drops.drop_finish), methods=["POST"]
        ),
        Route("/drops/allow", csrf_protected(drops.drop_allow), methods=["POST"]),
        Route("/drops/{drop_id}/download", owner_only(drops.drop_download), methods=["GET"]),
        Route("/drops/{drop_id}/piece/{n}", owner_only(drops.drop_piece_get), methods=["GET"]),
        Route("/drops/{drop_id}/piece/{n}/url", owner_only(drops.drop_piece_link), methods=["GET"]),
        Route("/drops/{drop_id}/{action}", csrf_protected(drops.drop_act), methods=["POST"]),
        Route(
            "/inbox",
            owner_only(
                inbox.inbox_page,
                alongside=warming(my_grants, lambda: ctx.requests.recent(100)),
            ),
            methods=["GET"],
        ),
        Route("/inbox/mark", csrf_protected(inbox.inbox_mark), methods=["POST"]),
        Route("/push/subscribe", csrf_protected(push.push_subscribe), methods=["POST"]),
        Route("/push/unsubscribe", csrf_protected(push.push_unsubscribe), methods=["POST"]),
        Route("/requests", owner_only(reqs.requests_page), methods=["GET"]),
        Route("/requests/deny", csrf_protected(reqs.requests_deny), methods=["POST"]),
        Route("/requests/{rid}", owner_only(reqs.request_detail), methods=["GET"]),
        Route("/requests/{rid}/approve", csrf_protected(reqs.request_approve), methods=["POST"]),
        Route("/requests/{rid}/deny", csrf_protected(reqs.request_deny), methods=["POST"]),
        Route(
            "/activity",
            owner_only(
                prefs.activity_hub,
                alongside=warming(
                    ctx.activity.recent,
                    my_grants,
                    ctx.allowlist.entries,
                    lambda: ctx.ext_allowlist.entries() if ctx.ext_allowlist else None,
                    lambda: ctx.requests.recent(300),
                ),
            ),
            methods=["GET"],
        ),
        Route("/bridge", prefs.moved("/sharing", tab="people"), methods=["GET"]),
        Route("/bridge/webhook", csrf_protected(prefs.bridge_webhook), methods=["POST"]),
        Route("/events/action", csrf_protected(prefs.events_action), methods=["POST"]),
        Route("/bridge/invite", csrf_protected(prefs.bridge_invite), methods=["POST"]),
        Route("/checkouts/release", csrf_protected(prefs.checkout_release), methods=["POST"]),
        Route("/bridge/join", csrf_protected(prefs.bridge_join), methods=["POST"]),
        Route("/bridge/{link_id}/{action}", csrf_protected(prefs.bridge_decide), methods=["POST"]),
        Route("/admin", safely(admin.admin_page), methods=["GET"]),
        Route(ADMIN_METRICS_PATH, safely(metrics_pages(kit).admin_metrics), methods=["GET"]),
        Route("/admin/sign-records", csrf_protected(admin.admin_sign_records), methods=["POST"]),
        Route("/admin/notice", csrf_protected(admin.admin_notice), methods=["POST"]),
        Route("/admin/re-encrypt", csrf_protected(admin.admin_re_encrypt), methods=["POST"]),
        Route("/admin/reset-account", csrf_protected(admin.admin_reset_account), methods=["POST"]),
        Route(
            "/admin/revoke-legacy-drive",
            csrf_protected(admin.admin_revoke_legacy),
            methods=["POST"],
        ),
        Route("/oauth/authorize", safely(consent.oauth_authorize), methods=["GET"]),
        Route("/oauth/authorize", csrf_protected(consent.oauth_decide), methods=["POST"]),
        Route("/oauth/continue", owner_only(consent.oauth_continue), methods=["GET"]),
        Route("/oauth/grants/revoke", csrf_protected(prefs.revoke_oauth_grant), methods=["POST"]),
        Route("/oauth/grants/revoke-all", csrf_protected(prefs.revoke_all), methods=["POST"]),
        Route("/oauth/wag/trust", csrf_protected(prefs.wag_trust), methods=["POST"]),
        *legal_routes(),
        *(
            ask_routes(
                ctx.asks,
                AskKit(owner_only, csrf_protected, render, flash, ctx.allowlist.entries),
            )
            if ctx.asks is not None
            else []
        ),
        *(
            org_routes(ctx.orgs, OrgKit(owner_only, csrf_protected, render, flash))
            if ctx.orgs is not None
            else []
        ),
        *(
            peer_request_routes(
                peer_requests,
                PeerRequestKit(
                    owner_only, csrf_protected, render, flash, ctx.ext_grants, _end_of_day
                ),
            )
            if peer_requests is not None
            else []
        ),
        *(
            ctx.terminal.page_routes(TerminalKit(owner_only, csrf_protected, render, flash))
            if ctx.terminal
            else []
        ),
        Route("/{path:path}", unknown_page, methods=["GET"]),
    ]
    app = Starlette(
        routes=routes,
        middleware=[
            Middleware(SecurityHeadersMiddleware, hsts=settings.secure_cookies),
            Middleware(
                SessionMiddleware,
                secret_key=settings.session_secret.get_secret_value(),
                session_cookie=session_cookie_name(settings.secure_cookies),
                max_age=SESSION_MAX_AGE,
                same_site="lax",
                https_only=settings.secure_cookies,
            ),
        ],
    )
    app.state.owner_email = settings.owner_email
    app.state.terminal_tab = ctx.terminal is not None
    app.state.mailbox_part = ctx.mailbox is not None
    app.state.org_part = ctx.orgs is not None
    app.state.handoffs_part = ctx.handoffs is not None
    app.state.tasks_part = ctx.tasks is not None
    app.state.vault_part = ctx.item_vault is not None
    app.state.notion_create = ctx.notion_create
    # How long things are kept, as this server is set up: /privacy states them.
    app.state.drop_hours = settings.drop_hold_hours
    app.state.terminal_days = settings.terminal_activity_days
    app.state.terminal_rows = settings.terminal_activity_max_rows
    app.state.twitter_post = ctx.twitter_post
    app.state.twitter_engage = ctx.twitter_engage
    # Mount("/") serves this app, so request.app is this app, not the outer one.
    app.state.dashboard = ctx
    return app

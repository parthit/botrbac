"""Requests and Activity pages: the access requests assistants made, approving or
denying one, and the activity log.
"""

import re
import time
from collections import Counter
from dataclasses import dataclass, replace
from functools import partial
from typing import Any
from urllib.parse import quote, urlencode

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..access import (
    APPROVED,
    OWNER_INDEX,
    PENDING,
    SOURCE_ONEDRIVE,
    validate_request_id,
)
from ..audit import app_tag, audit_owner
from ..auth import current_actor
from ..drive_client import FOLDER_MIME, DriveNotFoundError, is_connection_ended
from ..errors import report_exception
from ..grants import GrantError, GrantService
from ..humanize import (
    ACTIVITY_FILTERS,
    FILES_FIX_HREF,
    app_names,
    describe,
    group_repeats,
    item_id,
    item_ids,
    matches,
    requester_label,
)
from ..onedrive.client import OneDriveApiError, normalize_item_id
from ..policy import PayloadToolError
from ..scope import InvalidInputError, validate_drive_id
from ..store import ALL_ASSISTANTS, EXTERNAL_ALLOWLIST_KEY, NEVER_ENDS, Allowlist
from .common import (
    ACTIVITY_LOOKUPS,
    ACTIVITY_PAGE,
    APPROVE_FOR,
    ROLE_LABELS,
    OwnerNotConnectedError,
    approval_end,
    approved_text,
    describe_mime,
)
from .kit import FormHandler, Handler, Kit

# A connection tag on an Activity row (audit.app_tag).
_APP_TAG = re.compile(r"[0-9a-f]{12}")
# Requests denied in one go: as many as Inbox and Requests list.
DENY_LIMIT = 100
# Seconds spent asking whether a denied item is open some other way.
OPEN_CHECK_SECONDS = 5.0


@dataclass(frozen=True)
class RequestPages:
    """What dashboard.py needs from this module: the handlers it routes to, and
    the helpers other page modules call."""

    requests_page: Handler
    request_detail: Handler
    request_approve: FormHandler
    request_deny: FormHandler
    requests_deny: FormHandler
    activity: Handler


def request_pages(kit: Kit) -> RequestPages:
    ctx = kit.ctx
    settings = kit.settings
    peer_requests = kit.peer_requests
    logger = kit.logger
    render = kit.render
    flash = kit.flash
    blocking = kit.blocking

    def my_app_names() -> dict[str, str]:
        if ctx.mcp_oauth is None:
            return {}
        return app_names(ctx.mcp_oauth.list_grants(current_actor.get()))

    def reaches() -> list[tuple[str, str]]:
        """Each assistant an approval reaches at once, with its access level. One limited to
        a file list is left out: it gets an item only when the owner adds it there."""
        if ctx.mcp_oauth is None:
            return []
        return [
            (grant.client_name, ROLE_LABELS.get(grant.role, grant.role))
            for grant in ctx.mcp_oauth.list_grants(current_actor.get())
            if not grant.agent_role
        ]

    def asker_listed(req: Any) -> bool:
        """Whether the assistant that asked is limited to a file list, so that it gets an
        item only once the owner adds it there too."""
        if ctx.mcp_oauth is None or not req.app:
            return False
        grants = ctx.mcp_oauth.list_grants(current_actor.get())
        return any(grant.agent_role and app_tag(grant.id) == req.app for grant in grants)

    def who_gets_it(req: Any, everyone: bool) -> str:
        if everyone or req.asker is None:
            return "all your assistants"
        return requester_label(req, my_app_names())

    async def requests_page(request: Request) -> Response:
        reqs = await blocking(ctx.requests.recent, 100)
        pending = [r for r in reqs if r.status == PENDING]
        decided = [r for r in reqs if r.status != PENDING]
        apps = await blocking(my_app_names)
        peer_pending, peer_decided = [], []
        if peer_requests is not None:
            peer_pending, peer_decided = await blocking(
                peer_requests.inbox, str(current_actor.get() or "")
            )
        return render(
            request,
            "requests.html",
            pending=pending,
            decided=decided,
            apps=apps,
            peer_on=peer_requests is not None,
            peer_pending=peer_pending,
            peer_decided=peer_decided,
        )

    def request_elsewhere(rid: str, email: str | None) -> bool:
        """Whether this request id belongs to another signed-in person. Ids are 192 random
        bits, so this only ever matches a link someone was sent. It says nothing about whose
        request it is."""
        if ctx.directory is None:
            return False
        try:
            validate_request_id(rid)
        except InvalidInputError:
            return False
        owner = ctx.store.get(f"{OWNER_INDEX}{rid}")
        return bool(owner) and owner != email

    async def missing_request(request: Request, rid: str) -> Response:
        email = current_actor.get()
        if await blocking(request_elsewhere, rid, email):
            return render(
                request,
                "error.html",
                403,
                title="This request is for a different account",
                message=(
                    f"This request isn\u2019t for {email}. Sign in with the Google account "
                    "that owns this assistant to approve or deny it."
                ),
                actions=[
                    {
                        "label": "Switch account",
                        "logout_next": f"/requests/{rid}",
                        "primary": True,
                    },
                    {"label": "All requests", "href": "/requests"},
                ],
            )
        return render(
            request,
            "error.html",
            404,
            title="Request not found",
            message=(
                "This request doesn\u2019t exist or has expired. Requests expire after 7 days."
            ),
            actions=[
                {"label": "All requests", "href": "/requests", "primary": True},
                {"label": "Back to Overview", "href": "/"},
            ],
        )

    def paired_sharer(file_id: str) -> str | None:
        """A paired person whose Sharing list covers this id (a request filed before
        read_file pointed assistants at read_shared_file). Uses the same guard as a guest
        read, so a file inside a shared folder counts, not only the exact shared id."""
        me = current_actor.get()
        if ctx.sharer_of is not None:
            return ctx.sharer_of(me, file_id) if me else None
        if ctx.mailbox is None or ctx.ext_allowlist is None or ctx.directory is None:
            return None
        for peer in ctx.mailbox.active_peers(me):
            store = ctx.directory.store_for(peer)
            entry = Allowlist(store, EXTERNAL_ALLOWLIST_KEY).get(file_id)
            if entry is not None and entry.readable_by(me):
                return peer
        return None

    def onedrive_options(req: Any) -> tuple[list[dict[str, str]], bool, bool]:
        """(options, connected, error) for a pending OneDrive request with an item id."""
        if ctx.onedrive is None or ctx.onedrive_record() is None:
            return [], False, False
        try:
            return ctx.onedrive.approval_options(req.file_id), True, False
        except (PayloadToolError, OneDriveApiError):
            return [], True, True

    async def onedrive_detail(request: Request, req: Any) -> Response:
        options: list[dict[str, str]] = []
        connected = ctx.onedrive is not None and await blocking(ctx.onedrive_record) is not None
        error = False
        if req.file_id and req.status == PENDING:
            options, connected, error = await blocking(onedrive_options, req)
        # Shown only. A page view never writes the request: a save after the OneDrive call
        # above could put back "pending" over an approval made meanwhile in another tab.
        meta = {"name": options[0]["name"]} if options else None
        return render(
            request,
            "request.html",
            req=req,
            options=options,
            owner_meta=meta,
            onedrive_connected=connected,
            onedrive_error=error,
            open_through=await blocking(already_open, req) if options else None,
            approve_for=APPROVE_FOR,
            reaches=await blocking(reaches) if options else [],
            asker_listed=await blocking(asker_listed, req) if options else False,
            apps=await blocking(my_app_names),
            describe_mime=describe_mime,
        )

    def approve_onedrive(
        req: Any, target: str, everyone: bool, end: str | None = None, how_long: str = ""
    ) -> str:
        """Allow `target` for a OneDrive request. Returns the message to show."""
        if ctx.onedrive is None:
            raise GrantError("OneDrive is not set up on this server.")
        if req.status != PENDING:
            raise GrantError(f"This request was already {req.status}.")
        clean = normalize_item_id(target)
        if clean is None:
            raise GrantError("Pick the requested item or its folder.")
        if req.file_id:
            # Only the item the assistant named, or its folder, may answer its request.
            options = ctx.onedrive.approval_options(req.file_id)
            if clean not in {o["id"] for o in options}:
                raise GrantError("Pick the requested item or its folder.")
            # Filed without asking OneDrive, so the request has no name yet; decide() saves it.
            req.file_name = options[0]["name"]
        # Already allowed, or inside an allowed folder: approve with it as it is. allow()
        # would rewrite an existing entry, or add a second one under its folder.
        only = GrantService.only_for(req, everyone)
        who = who_gets_it(req, everyone)
        covered = ctx.onedrive.covered_item(clean, only, end or NEVER_ENDS)
        if covered is not None:
            granted_id, granted_name = covered["id"], covered["name"]
            done = f"Approved: “{granted_name}” is already allowed for {who}."
        else:
            entry = ctx.onedrive.allow(clean, only, end)
            if entry is None:
                raise GrantError(
                    "That item can’t be allowed. It may have been deleted, be the top of your "
                    "OneDrive, or be a shortcut to someone else’s file."
                )
            granted_id, granted_name = entry.id, entry.name
            done = f"Approved: allowed “{granted_name}” in your OneDrive for {who}{how_long}."
        ctx.requests.decide(req, APPROVED, granted_id=granted_id, granted_name=granted_name)
        if only is None:
            # Open to one assistant, a no to another still stands.
            ctx.requests.clear_denials(granted_id, SOURCE_ONEDRIVE)
        audit_owner("approve_request", request_id=req.id, file_id=granted_id, connection="onedrive")
        return done

    def denied_inside(grants: Any, options: Any, req: Any) -> dict[str, list[str]]:
        """What each folder on offer would open that was denied before. Nothing is shown
        when Drive does not answer."""
        found: dict[str, list[str]] = {}
        for option in options:
            if option.mime_type != FOLDER_MIME:
                continue
            try:
                names = grants.denied_inside(option.id, req.file_id)
            except Exception as exc:
                report_exception(exc, where="request folder")
                continue
            if names:
                found[option.id] = names
        return found

    def already_open(req: Any) -> str | None:
        """The allowed item that already opens what this request names, if any. Only the
        wording depends on it, so a service that does not answer counts as none."""
        try:
            if req.is_onedrive:
                if ctx.onedrive is None or not req.file_id:
                    return None
                covered = ctx.onedrive.covered_item(req.file_id, GrantService.only_for(req))
                return str(covered["name"]) if covered else None
            root = ctx.visible_root_folder_id()
            extra = {root: "the folder set on the server"} if root else None
            return ctx.grants().already_open(req, extra)
        except Exception as exc:
            report_exception(exc, where="request already open")
            return None

    async def request_detail(request: Request) -> Response:
        rid = request.path_params["rid"]
        req = await blocking(ctx.requests.get, rid)
        if req is None:
            return await missing_request(request, rid)
        if req.is_onedrive:
            return await onedrive_detail(request, req)
        options = []
        owner_meta = None
        drive_error = False
        drive_ended = False
        shared_by = None
        kept_out = None
        inside: dict[str, list[str]] = {}
        if req.file_id and req.status == PENDING:
            grants = ctx.grants()
            try:
                options = await blocking(grants.approval_options, req)
                owner_meta = await blocking(grants.owner_meta, req.file_id)
                kept_out = await blocking(grants.kept_out_item, req)
                inside = await blocking(denied_inside, grants, options, req)
            except (InvalidInputError, OwnerNotConnectedError):
                raise
            except Exception as exc:
                report_exception(exc, where="request")
                options = []
                owner_meta = None
                drive_error = True
                # Reloading never helps then: only connecting again does.
                drive_ended = is_connection_ended(exc)
            if owner_meta is None and not drive_error:
                shared_by = await blocking(paired_sharer, req.file_id)
        return render(
            request,
            "request.html",
            req=req,
            options=options,
            owner_meta=owner_meta,
            drive_error=drive_error,
            drive_ended=drive_ended,
            shared_by=shared_by,
            kept_out=kept_out,
            denied_inside=inside,
            open_through=await blocking(already_open, req) if options else None,
            approve_for=APPROVE_FOR,
            reaches=await blocking(reaches) if options else [],
            asker_listed=await blocking(asker_listed, req) if options else False,
            apps=await blocking(my_app_names),
            picker_ready=settings.picker_configured,
            describe_mime=describe_mime,
        )

    def after_decision(form: dict[str, str], req: Any, ok: bool = True) -> Response:
        """Back to the list (Requests or Inbox) when the decision was made there and went
        through. Anything that went wrong lands on the request's own page, which says what
        to do."""
        if ok and form.get("next") in ("/requests", "/inbox"):
            return RedirectResponse(str(form["next"]), status_code=303)
        return RedirectResponse(f"/requests/{quote(req.id)}", status_code=303)

    async def request_approve(request: Request, form: dict[str, str]) -> Response:
        rid = request.path_params["rid"]
        req = await blocking(ctx.requests.get, rid)
        if req is None:
            return await missing_request(request, rid)
        target = form.get("target_id") or req.file_id
        # Only the assistant that asked, unless the page's other choice was made.
        who_gets = form.get("who") or "asker"
        if who_gets not in ("asker", "all"):
            flash(request, "error", "Choose who gets it.")
            return after_decision(form, req, ok=False)
        everyone = who_gets == "all"
        if form.get("for") and form["for"] not in APPROVE_FOR:
            flash(request, "error", "Choose how long.")
            return after_decision(form, req, ok=False)
        end, how_long = approval_end(form)
        if req.is_onedrive:
            if not target:
                flash(request, "error", "Pick an item to allow first.")
                return RedirectResponse(
                    f"/files?tab=onedrive&request={quote(req.id)}", status_code=303
                )
            try:
                done = await blocking(approve_onedrive, req, target, everyone, end, how_long)
                flash(request, "ok", done)
            except GrantError as exc:
                flash(request, "error", str(exc))
            except (PayloadToolError, OneDriveApiError):
                flash(request, "error", "OneDrive didn’t answer. Try again in a minute.")
            return RedirectResponse(f"/requests/{quote(req.id)}", status_code=303)
        if not target:
            flash(request, "error", "Pick an item to share first.")
            return RedirectResponse(f"/files?request={quote(req.id)}", status_code=303)
        try:
            grants = ctx.grants()
            approve = partial(grants.approve, everyone=everyone, expires_at=end)
            entry = await blocking(approve, req, validate_drive_id(target))
            who = await blocking(who_gets_it, req, everyone)
            tags = grants.only_for(req, everyone) or (ALL_ASSISTANTS,)
            if end and any(entry.end_for(tag) != end for tag in tags):
                how_long = ""  # they already had it for longer, and keep that
            said = approved_text(entry.name, who, how_long)
            still_out = await blocking(grants.kept_out_item, req)
            if still_out is not None:
                said += (
                    f" \u201c{still_out.name or 'The requested item'}\u201d is still kept out "
                    "of it. Choose Allow on that item in Files to open it."
                )
            flash(request, "ok", said)
        except GrantError as exc:
            flash(request, "error", str(exc))
            return after_decision(form, req, ok=False)
        return after_decision(form, req)

    async def request_deny(request: Request, form: dict[str, str]) -> Response:
        rid = request.path_params["rid"]
        req = await blocking(ctx.requests.get, rid)
        if req is None:
            return await missing_request(request, rid)
        try:
            await blocking(ctx.grants().deny, req)
            through = await blocking(already_open, req)
            if through:
                flash(
                    request,
                    "error",
                    f"Request denied, but the assistant can still open this: “{through}” is on "
                    "your Allowed list. To close it, choose Remove on the item in Files.",
                )
            else:
                flash(request, "ok", "Request denied.")
        except GrantError as exc:
            flash(request, "error", str(exc))
            return after_decision(form, req, ok=False)
        return after_decision(form, req)

    async def requests_deny(request: Request, form: dict[str, str]) -> Response:
        """Deny the ticked requests (Inbox and Requests), each the way its own Deny does.
        One that was decided meanwhile, or is gone, is skipped and keeps its decision."""
        back = "/requests" if form.get("next") == "/requests" else "/inbox"
        ids = list(dict.fromkeys(str(v) for v in (await request.form()).getlist("request") if v))
        if not ids:
            flash(request, "error", "Tick at least one request first.")
            return RedirectResponse(back, status_code=303)
        if len(ids) > DENY_LIMIT:
            flash(request, "error", f"Choose at most {DENY_LIMIT} requests at a time.")
            return RedirectResponse(back, status_code=303)

        def run() -> tuple[int, list[str], bool]:
            grants = ctx.grants()
            denied = []
            for rid in ids:
                # Read just before it is decided, so an approval made meanwhile stands.
                req = ctx.requests.get(rid)
                if req is None:
                    continue
                try:
                    grants.deny(req)
                except GrantError:
                    continue
                denied.append(req)
            still_open: list[str] = []
            until = time.monotonic() + OPEN_CHECK_SECONDS
            for req in denied:
                if not req.file_id:
                    continue
                if time.monotonic() > until:
                    return len(denied), still_open, False
                through = already_open(req)
                if through and through not in still_open:
                    still_open.append(through)
            return len(denied), still_open, True

        done, still_open, checked = await blocking(run)
        skipped = len(ids) - done
        said = f"{done} {'request' if done == 1 else 'requests'} denied."
        if skipped:
            said += f" {skipped} already decided or expired."
        if still_open:
            names = ", ".join(f"“{name}”" for name in still_open[:3])
            if len(still_open) > 3:
                names += f" and {len(still_open) - 3} more"
            said += (
                f" Assistants can still open some of these: {names} on your Allowed list. "
                "To close them, choose Remove in Files."
            )
        elif not checked:
            said += " Items already on your Allowed list stay open: see Files, Allowed."
        flash(request, "error" if still_open or not done else "ok", said)
        return RedirectResponse(back, status_code=303)

    def activity_names(records: list[dict[str, Any]]) -> dict[str, Any]:
        """Names for the ids on this page, from what this person already has: their two
        lists, their requests, and (for a few ids) their own Drive. The log keeps ids only."""
        names: dict[str, str] = {}
        # Each list in one read: its entries, and the items kept out of its folders.
        for listed in (ctx.allowlist, ctx.ext_allowlist):
            if listed is None:
                continue
            entries, kept_ids = listed.read()
            for entry in entries.values():
                if entry.name:
                    names.setdefault(entry.id, entry.name)
            if kept_ids:
                for kept in listed.kept_out.entries().values():
                    if kept.name:
                        names.setdefault(kept.id, kept.name)
        if ctx.onedrive is not None:
            for entry in ctx.onedrive.allowlist.entries().values():
                if entry.name:
                    names.setdefault(entry.id, entry.name)
        request_names: dict[str, str] = {}
        # A Drive file an assistant was refused and is still asking for: its Activity row
        # links to that request rather than to Files.
        waiting: dict[str, str] = {}
        for req in ctx.requests.recent(300):
            if req.status == PENDING and req.file_id and not req.is_onedrive:
                waiting.setdefault(req.file_id, req.id)
            if req.file_id and req.file_name:
                names.setdefault(req.file_id, req.file_name)
            if req.granted_id and req.granted_name:
                names.setdefault(req.granted_id, req.granted_name)
            label = req.granted_name or req.file_name or req.description
            if label:
                request_names[req.id] = str(label)
        unknown = [i for i in item_ids(records) if i not in names][:ACTIVITY_LOOKUPS]
        if unknown and ctx.drive_connected():
            try:
                drive = ctx.owner_drive()
                for item in unknown:
                    try:
                        meta = drive.get_file(item, fields="id,name")
                    except DriveNotFoundError:
                        # Under drive.file Google also answers 404 for real files this
                        # app never opened, so a 404 proves nothing: not called missing.
                        continue
                    if meta.get("name"):
                        names[item] = str(meta["name"])
            except Exception:
                logger.warning("activity name lookup failed", exc_info=True)
        return {
            "names": names,
            "request_names": request_names,
            "apps": my_app_names(),
            "waiting": waiting,
        }

    async def activity(request: Request) -> Response:
        view = request.query_params.get("view") or "all"
        if view not in ACTIVITY_FILTERS:
            view = "all"
        show_checks = request.query_params.get("checks") == "1"
        try:
            limit = int(request.query_params.get("show") or ACTIVITY_PAGE)
        except ValueError:
            limit = ACTIVITY_PAGE
        limit = max(ACTIVITY_PAGE, min(limit, 500))
        records = await blocking(ctx.activity.recent)
        # One connected app's rows only (?app= is the tag Activity rows carry). The choices
        # come from the rows themselves, so an app that was disconnected can still be shown;
        # connected ones are named, others called what they were (their token name).
        grants = (
            await blocking(ctx.mcp_oauth.list_grants, current_actor.get())
            if ctx.mcp_oauth is not None
            else []
        )
        # The id's last characters only tell apart two apps with the same name.
        seen = Counter(g.client_name for g in grants)
        named = {
            app_tag(g.id): (
                f"{g.client_name} (…{g.id[-5:]})" if seen[g.client_name] > 1 else g.client_name
            )
            for g in grants
        }
        app_choices: dict[str, str] = {}
        for r in records:
            tag = r.get("app")
            if isinstance(tag, str) and _APP_TAG.fullmatch(tag) and tag not in app_choices:
                old = str(r.get("token_name") or "").removeprefix("oauth:") or "An app"
                app_choices[tag] = named.get(tag) or f"{old} (disconnected)"
        app = request.query_params.get("app") or ""
        if app not in app_choices:
            app = ""
        if app:
            records = [r for r in records if r.get("app") == app]
        rows = [describe(r) for r in records]
        shown_ids = [i for i, row in enumerate(rows) if matches(row, view, show_checks)]
        page = shown_ids[:limit]
        lookup = await blocking(activity_names, [records[i] for i in page])
        page_rows = []
        for i in page:
            row = describe(records[i], lookup["names"], lookup["request_names"], lookup["apps"])
            rid = lookup["waiting"].get(item_id(records[i]) or "")
            if rid and row.fix_href == FILES_FIX_HREF:
                row = replace(
                    row, fix_href=f"/requests/{rid}", fix_label="Approve or deny its request"
                )
            page_rows.append(row)
        counts = {k: sum(1 for r in rows if matches(r, k, show_checks)) for k in ACTIVITY_FILTERS}

        def href(**changes: Any) -> str:
            params = {"view": view, "app": app, "checks": "1" if show_checks else "", "show": ""}
            params.update({k: str(v) for k, v in changes.items()})
            pairs = [(k, v) for k, v in params.items() if v and not (k == "view" and v == "all")]
            return "/activity" + (f"?{urlencode(pairs)}" if pairs else "")

        return render(
            request,
            "activity.html",
            rows=group_repeats(page_rows),
            total=len(records),
            more_href=href(show=limit + ACTIVITY_PAGE) if len(shown_ids) > limit else None,
            view=view,
            filters=[(k, label, href(view=k), counts[k]) for k, label in ACTIVITY_FILTERS.items()],
            show_checks=show_checks,
            hidden_checks=sum(1 for r in rows if r.polling),
            checks_href=href(checks="" if show_checks else "1"),
            app=app,
            apps=[(tag, name, href(app=tag)) for tag, name in app_choices.items()],
            all_apps_href=href(app=""),
        )

    return RequestPages(
        requests_page=requests_page,
        request_detail=request_detail,
        request_approve=request_approve,
        request_deny=request_deny,
        requests_deny=requests_deny,
        activity=activity,
    )

"""Files pages: the overview at /, the Drive browser and search, the Allowed list,
the Google Picker session, and allow/remove for one item or a batch.
"""

from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from concurrent.futures import wait as wait_for
from dataclasses import dataclass
from functools import cache, partial
from typing import Any
from urllib.parse import quote, urlencode

from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from ..access import PENDING
from ..agent_roles import AgentRoleError
from ..audit import audit_owner
from ..auth import current_actor
from ..drive_client import (
    FOLDER_MIME,
    SHORTCUT_MIME,
    DriveNotFoundError,
    is_connection_ended,
)
from ..errors import report_exception
from ..grants import OWNER_FIELDS, GrantError, GrantService, NotCoveredError
from ..humanize import only_label
from ..humanize import who_has as who_has_it
from ..oauth import OAuthError
from ..scope import InvalidInputError, clean_search_text, parents_clause, validate_drive_id
from ..store import NEVER_ENDS
from .common import (
    ALLOWED_KINDS,
    AUDIENCE_ACTIONS,
    AUDIENCE_LIMIT,
    BATCH_ACTIONS,
    BATCH_LIMIT,
    COVER_CHECK_LIMIT,
    LIST_FIELDS,
    MAX_BREADCRUMBS,
    NAMED_KINDS,
    REQUEST_OVER,
    SEARCH_PAGE,
    OwnerNotConnectedError,
    _drive_pool,
    _dupes,
    approved_text,
    beside,
    browse_pager,
    describe_mime,
    fetch_metas,
    fetch_parents,
    icon_kind,
    lookup_folders,
    normalize_page_token,
)
from .consent import unfinished_connection
from .kit import FormHandler, Handler, Kit


@dataclass(frozen=True)
class FilePages:
    """What dashboard.py needs from this module: the handlers it routes to, and
    the helpers other page modules call."""

    home: Handler
    overview: Handler
    browse: Handler
    access: Handler
    picker_session: Handler
    grant: FormHandler
    revoke: FormHandler
    files_batch: FormHandler
    own_connector_off: FormHandler
    own_connector_noted: Callable[[], bool]
    picked: Callable[[Request, str, str, str], Awaitable[Response]]
    still_covered: Callable[..., Awaitable[str | None]]


# Set once the person says their assistants' own Drive connectors are off (Overview, step 4).
OWN_CONNECTOR_KEY = "setup:own_connector"

# Items taken from one visit to Google's full-page picker.
PICK_LIMIT = 100


def file_pages(kit: Kit) -> FilePages:
    ctx = kit.ctx
    settings = kit.settings
    peer_requests = kit.peer_requests
    logger = kit.logger
    signed_in_user = kit.signed_in_user
    render = kit.render
    render_plain = kit.render_plain
    flash = kit.flash
    action_done = kit.action_done
    wants_json = kit.wants_json
    blocking = kit.blocking
    safe_next = kit.safe_next
    refresh_access_token = kit.refresh_access_token

    async def home(request: Request) -> Response:
        # Logged-out visitors get the public page linked from the Google consent screen.
        # Signed-in people go to /overview, so "/" in Web Analytics counts only the
        # public page and its bounce rate is not mixed with returning users.
        email = await signed_in_user(request)
        if not email:
            return render_plain("home.html")
        target = "/overview"
        if request.url.query:
            target += "?" + request.url.query
        return RedirectResponse(target, status_code=303)

    async def overview(request: Request) -> Response:
        def gather() -> dict[str, Any]:
            entries = ctx.allowlist.entries()
            bot = ctx.bot_status()
            return {
                "bot": bot,
                "owner_connected": ctx.owner_connected(),
                # Step 2 done for this person. Browse, Allow and Sharing need it, even
                # when the deployment's own bot token (bot.connected) is set.
                "drive_connected": ctx.drive_connected(),
                "connections": ctx.connection_rows(),
                "allow_count": ctx.allowed_total(len(entries)),
                "drive_allow_count": len(entries),
                "grants": (ctx.mcp_oauth.list_grants(current_actor.get()) if ctx.mcp_oauth else []),
                "missing_wakeups": (
                    ctx.mailbox.missing_wakeups(str(current_actor.get() or ""))
                    if ctx.mailbox is not None
                    else []
                ),
                **people_summary(str(current_actor.get() or "")),
                "first_reads": ctx.first_reads.recent() if ctx.first_reads else [],
                "own_connector_off": own_connector_noted(),
                "vault_count": (
                    len(ctx.item_vault.items()) if ctx.item_vault is not None else None
                ),
                "notice": ctx.notice.current() if ctx.notice is not None else None,
            }

        data = await blocking(gather)
        return render(
            request,
            "overview.html",
            missing=settings.missing_settings(),
            store_kind=getattr(ctx.store, "kind", "custom"),
            unfinished=unfinished_connection(request),
            root_folder_id=ctx.visible_root_folder_id(),
            mcp_url=f"{settings.app_base_url}/mcp",
            picker_ready=settings.picker_configured,
            env_token_set=bool(
                settings.env_bot_refresh_token and current_actor.get() == settings.owner_email
            ),
            **data,
        )

    def own_connector_noted() -> bool:
        return ctx.actor_store().get(OWN_CONNECTOR_KEY) is not None

    async def own_connector_off(request: Request, form: dict[str, str]) -> Response:
        """The person says their assistants' own Drive connectors are off. Bot RBAC cannot
        see them, so this only ticks the last setup step on Overview."""
        await blocking(ctx.actor_store().set, OWN_CONNECTOR_KEY, "1")
        audit_owner("own_connector_off")
        flash(request, "ok", "Setup is done. Check on an assistant any time under Activity.")
        return RedirectResponse("/overview", status_code=303)

    def people_summary(email: str) -> dict[str, Any]:
        """Mailbox and Shared with me counts for Overview. Store reads only, no Drive call."""
        mailbox = None
        if ctx.mailbox is not None and email:
            try:
                mailbox = ctx.mailbox.summary(email)
            except Exception:
                logger.exception("mailbox summary failed")
        shared = None
        if ctx.shared_with_me is not None and email:
            try:
                people = ctx.shared_with_me.overview(email)
                shared = {
                    "people": len(people),
                    "item_count": sum(p.item_count for p in people),
                }
            except Exception:
                logger.exception("shared with me summary failed")
        return {"mailbox_summary": mailbox, "shared_summary": shared}

    def browse_data(
        folder: str,
        q: str | None,
        page_token: str | None,
        picking: bool = False,
        only: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        drive, token = ctx.owner_drive_and_token()
        # Folders this person's Files pages looked up a moment ago (names and parents).
        memo = ctx.folder_memo(token)

        def folder_meta(fid: str) -> dict[str, Any] | None:
            """One folder above the page being shown, from the memo when it is fresh."""
            meta = memo.get(fid)
            if meta is None:
                try:
                    meta = drive.get_file(fid, fields=OWNER_FIELDS)
                except DriveNotFoundError:
                    return None
                memo.put(fid, meta)
            return meta

        at_top = not q and folder == "root"
        # The list needs nothing else this page looks up, so it is sent first and the
        # rest (My Drive's id, the breadcrumb's folders, the store) happens beside it.
        if q:
            term = clean_search_text(q)
            listing = _drive_pool.submit(
                drive.list_files,
                f"trashed=false and name contains '{term}'",
                fields=LIST_FIELDS,
                page_size=SEARCH_PAGE,
            )
        else:
            if at_top:
                # Google opens a file to this app only once it is picked (drive.file), and
                # picked files can sit anywhere in the Drive, not just in My Drive's top
                # level. So the top of Files lists everything the app can open: the
                # picked items and the files it created, each with Allow and Share.
                # That "everything" is bounded by the OAuth scope, which is always
                # drive.file: a wider token is refused at connect and on every refresh.
                query = "trashed=false"
            else:
                query = f"{parents_clause([validate_drive_id(folder, 'folder')])} and trashed=false"
            listing = _drive_pool.submit(
                drive.list_files,
                query,
                fields=LIST_FIELDS,
                page_size=kit.browse_page_size(),
                page_token=page_token,
                # Folders first, then by name, across every page (not just within one).
                order_by="folder,name",
            )
        crumbs: list[dict[str, str]] = []
        # The nearest allowed folder at or above the one being browsed, and its id so
        # the breadcrumb can offer to remove that folder's own entry.
        covered_by: str | None = None
        covered_id: str | None = None
        # The nearest folder on the Sharing list above the one being browsed. Everything
        # inside it is readable by paired people's assistants, as the guest guard allows.
        shared_by: str | None = None
        shared_id: str | None = None
        # A folder at or above this one that is kept out of an allowed (or shared) folder:
        # then no folder further up reaches what is listed here.
        own_cut = False
        share_cut = False
        next_token: str | None = None
        more_matches = False
        current: dict[str, Any] | None = None
        folder_id = "root"
        try:
            # drive.file cannot files.get("root") until the app has opened My Drive.
            # The alias still works in a parents query, which is enough to list files
            # this app created or the user picked.
            root_id = ctx.owner_root_id(drive, token)
            # One read per list. An id on a list and kept out gives no access (the
            # guard's rule), so it is not shown as allowed either.
            listed, kept = ctx.allowlist.read()
            # Except when its entry names the assistants that have it all the same.
            entries = {fid: e for fid, e in listed.items() if fid not in kept or e.only is not None}
            # Every end passed: nobody has it any more.
            entries = {fid: e for fid, e in entries.items() if e.in_use()}
            # Open to everyone this page is about: all assistants, or while an item is
            # picked for a request, the one that asked. The rest shows who has it.
            for_all = {fid: e for fid, e in entries.items() if e.covers(only, NEVER_ENDS)}
            if picking:
                entries = for_all = {fid: e for fid, e in entries.items() if e.covers(only)}
            share_kept: frozenset[str] = frozenset()
            shared: set[str] = set()
            if ctx.ext_allowlist is not None:
                ext_listed, share_kept = ctx.ext_allowlist.read()
                shared = set(ext_listed) - share_kept
            if not q:
                if folder == "root":
                    folder_id = root_id or "root"
                else:
                    folder_id = validate_drive_id(folder, "folder")
                if folder_id == "root" or folder_id == root_id:
                    # My Drive itself: its name and place are known, so no lookup.
                    current = {
                        "id": folder_id,
                        "name": "My Drive",
                        "mimeType": FOLDER_MIME,
                        "parents": [],
                    }
                else:
                    try:
                        current = drive.get_file(folder_id, fields=OWNER_FIELDS)
                    except DriveNotFoundError:
                        raise InvalidInputError(
                            "That folder isn’t in your Google Drive, or was moved. "
                            "Open Files and choose it from there."
                        ) from None
                    if current.get("mimeType") != FOLDER_MIME:
                        raise InvalidInputError("that is not a folder")
                    memo.put(folder_id, current)
                node: dict[str, Any] | None = current
                seen: set[str] = set()
                # Why the folders between the top of Files and the walk's last crumb
                # are not shown, if some are: the "…" crumb says so.
                gap: str | None = None
                # The nearest folder open to some assistants, if none is open to all.
                partly: tuple[str, str] | None = None
                walked = False
                while node is not None:
                    if len(crumbs) >= MAX_BREADCRUMBS:
                        gap = "More folders above"
                        break
                    nid = str(node["id"])
                    if nid in seen:
                        gap = "More folders above"
                        break
                    seen.add(nid)
                    name = (
                        "My Drive" if nid == root_id or nid == "root" else str(node.get("name", ""))
                    )
                    crumbs.insert(0, {"id": "root" if nid == root_id else nid, "name": name})
                    if covered_by is None and not walked:
                        if nid in kept:
                            # Nothing above it reaches this folder.
                            walked = True
                            if nid in entries and partly is None:
                                partly = (nid, name)
                            own_cut = partly is None
                        elif nid in for_all:
                            covered_by, covered_id = name, nid
                        elif nid in entries and partly is None:
                            partly = (nid, name)
                    if shared_by is None and not share_cut:
                        if nid in share_kept:
                            share_cut = True
                        elif nid in shared:
                            shared_by, shared_id = name, nid
                    parents = node.get("parents") or []
                    if nid == root_id or nid == "root" or not parents:
                        break
                    above = str(parents[0])
                    # My Drive is known by its id: its crumb needs no lookup.
                    node = {"id": above} if above == root_id else folder_meta(above)
                    if node is None:
                        # Google opens only picked items to this app (drive.file), so
                        # the folder above a picked one usually can't be read.
                        gap = "Folders Bot RBAC can’t open"
                if covered_by is None and partly is not None:
                    covered_id, covered_by = partly
                if crumbs and crumbs[0]["id"] != "root":
                    # The walk stopped short of My Drive. The breadcrumb still starts at
                    # the top of Files, so there is always a way back. It is not called
                    # My Drive, since the folder may be in a shared drive or shared with
                    # this person. A folder with no parent at all gets no "…".
                    top = {"id": "root", "name": "All files"}
                    crumbs[:0] = [top, {"id": "", "name": "…", "gap": gap}] if gap else [top]
        except BaseException:
            # Let the list finish before leaving, so nothing is still talking to Drive
            # for this request once its answer has gone out.
            wait_for([listing])
            raise
        resp = listing.result()
        items = resp.get("files", [])
        if q:
            more_matches = bool(resp.get("nextPageToken"))
        else:
            # Drive's parents filter can echo a file that merely mentions the folder.
            # The alias "root" is not the id Drive returns on a file, so it cannot be
            # used for that check.
            if not at_top and folder_id != "root":
                items = [i for i in items if folder_id in (i.get("parents") or [])]
            next_token = resp.get("nextPageToken")
        items.sort(key=lambda i: (i.get("mimeType") != FOLDER_MIME, str(i.get("name", "")).lower()))

        # Folder metadata looked up while working out search results and shortcut
        # targets. Many results share folders, so each folder is fetched once.
        metas: dict[str, dict[str, Any] | None] = {}
        if current is not None:
            metas[str(current["id"])] = current

        lookups = [0]

        class _OutOfLookups(Exception):
            pass

        def meta_of(fid: str) -> dict[str, Any] | None:
            if fid not in metas:
                meta = memo.get(fid)
                if meta is None:
                    if lookups[0] >= kit.search_lookups():
                        raise _OutOfLookups
                    lookups[0] += 1
                    try:
                        meta = drive.get_file(fid, fields=OWNER_FIELDS)
                    except DriveNotFoundError:
                        meta = None
                    else:
                        memo.put(fid, meta)
                metas[fid] = meta
            return metas[fid]

        def is_top(fid: str) -> bool:
            return fid == root_id or fid == "root"

        def preload_folders(shown: list[dict[str, Any]]) -> None:
            """Look up the folders the rows need, a level at a time: every row's folder
            together, then those folders' own folders, and so on up to My Drive. Each
            level is one Drive round trip (none when the memo still has it) instead of
            one lookup per folder, one after another. Stays inside the page's lookup
            budget; whatever is left out, meta_of asks for (or reports as unsure)."""
            frontier: list[str] = []
            for item in shown:
                if item.get("mimeType") == SHORTCUT_MIME:
                    # The row shows the target's state, wherever the shortcut is listed.
                    frontier.append(str((item.get("shortcutDetails") or {}).get("targetId") or ""))
                if q or at_top:
                    frontier.extend(str(p) for p in (item.get("parents") or [])[:1])
            for _ in range(MAX_BREADCRUMBS + 1):
                want = [
                    fid
                    for fid in dict.fromkeys(frontier)
                    if fid and fid not in metas and not is_top(fid)
                ]
                if not want:
                    return
                ask: list[str] = []
                for fid in want:
                    kept = memo.get(fid)
                    if kept is not None:
                        metas[fid] = kept
                    else:
                        ask.append(fid)
                ask = ask[: max(0, kit.search_lookups() - lookups[0])]
                if ask:
                    lookups[0] += len(ask)
                    for fid, meta in fetch_metas(drive, ask, OWNER_FIELDS).items():
                        if isinstance(meta, Exception):
                            # Not kept: meta_of asks again, and a second failure is the
                            # page's Drive error.
                            continue
                        metas[fid] = meta
                        if meta is not None:
                            memo.put(fid, meta)
                frontier = []
                for fid in want:
                    meta = metas.get(fid)
                    if isinstance(meta, dict):
                        frontier.extend(str(p) for p in (meta.get("parents") or [])[:1])

        def lineage(item: dict[str, Any]) -> list[tuple[str, str]] | None:
            """(id, name) of the folders above `item`, nearest first, up to My Drive.
            Follows the first parent, as the breadcrumbs do. None when the page's lookup
            budget ran out before reaching the top, so the answer would be a guess."""
            out: list[tuple[str, str]] = []
            seen_ids = {str(item.get("id", ""))}
            parents = item.get("parents") or []
            try:
                while parents and len(out) < MAX_BREADCRUMBS:
                    pid = str(parents[0])
                    if pid in seen_ids or pid == root_id or pid == "root":
                        break
                    seen_ids.add(pid)
                    node_meta = meta_of(pid)
                    if node_meta is None:
                        break
                    out.append((pid, str(node_meta.get("name", ""))))
                    parents = node_meta.get("parents") or []
            except _OutOfLookups:
                return None
            return out

        def nearest(
            chain: list[tuple[str, str]], ids: Any, cut: Any, fallback: tuple[str, str] | None
        ) -> tuple[str, str] | None:
            """The nearest folder above that is on the list, as the scope guard decides
            it: a kept-out folder met first ends the walk, with nothing found."""
            for fid, name in chain:
                if fid in cut:
                    return None
                if fid in ids:
                    return fid, name
            return fallback

        def allowed_above(
            chain: list[tuple[str, str]], fallback: tuple[str, str] | None
        ) -> tuple[str, str] | None:
            """A folder open to all of them first, else one that is open to some."""
            wide = nearest(chain, for_all, kept, None)
            return wide or nearest(chain, entries, kept - set(entries), fallback)

        @cache
        def names_by_tag() -> dict[str, str]:
            return ctx.assistant_names()

        def who_has(fid: str, above: str | None) -> str:
            """ "" when all assistants have the item, by its own entry or its folder's."""
            if fid in for_all or (above in for_all and fid not in kept):
                return ""
            entry = entries.get(fid) or (entries.get(above or "") if fid not in kept else None)
            return who_has_it(entry, names_by_tag()) if entry is not None else ""

        # In a folder view every row sits under the same folders, so the folder-level
        # answer applies. Search results come from anywhere, so each works out its own.
        folder_cover = (covered_id, covered_by) if covered_by and covered_id else None
        folder_share = (shared_id, shared_by) if shared_by and shared_id else None
        # Removed from Bot RBAC: left out of My Drive's list and search, the two places a
        # picked item shows up on its own. Inside a folder everything is still listed.
        hidden = ctx.hidden.ids() if ctx.hidden is not None and (q or folder == "root") else set()
        hidden_count = sum(1 for item in items if str(item["id"]) in hidden)
        preload_folders([item for item in items if str(item["id"]) not in hidden])
        rows = []
        for item in items:
            iid = str(item["id"])
            if iid in hidden:
                continue
            mime = str(item.get("mimeType", ""))
            is_shortcut = mime == SHORTCUT_MIME
            path: str | None = None
            unsure = False
            if q or at_top:
                # Search results, and the top of Files (every picked item, wherever it
                # sits in the Drive), come from anywhere: each row works out its own
                # folders, so an item inside an allowed folder shows as allowed here too.
                chain = lineage(item)
                if chain is None:
                    # Too many folders to look up on one page: don't guess the status.
                    unsure, cover, share, parent_id = True, None, None, None
                else:
                    cover = allowed_above(chain, folder_cover)
                    share = nearest(chain, shared, share_kept, folder_share)
                    if q:
                        path = " / ".join(["My Drive", *(name for _, name in reversed(chain))])
                        parent_id = chain[0][0] if chain else "root"
                    else:
                        parent_id = None
            else:
                cover, share = folder_cover, folder_share
                parent_id = None
            # A shortcut is not on the lists itself: Allow stores its target. So the row
            # shows the target's state, and Remove / Stop sharing act on the target.
            acts_on = iid
            target: dict[str, Any] | None = None
            if is_shortcut:
                target_id = str((item.get("shortcutDetails") or {}).get("targetId") or "")
                try:
                    target_meta = meta_of(target_id) if target_id else None
                except _OutOfLookups:
                    target_meta, unsure = None, True
                tchain = lineage(target_meta) if target_meta is not None else None
                if target_meta is not None and tchain is None:
                    unsure = True
                if unsure and target_id:
                    # Out of lookups: still act on the target (Allow stores the target),
                    # but don't guess its folder state from the shortcut's own folder.
                    acts_on, cover, share = target_id, None, None
                if target_meta is not None and tchain is not None:
                    # The row's state is the target's, and that is known.
                    acts_on, unsure = target_id, False
                    cover = allowed_above(tchain, None)
                    share = nearest(tchain, shared, share_kept, None)
                    item_parents = [str(p) for p in item.get("parents") or []]
                    target_parents = [str(p) for p in target_meta.get("parents") or []]
                    target = {
                        "id": target_id,
                        "name": str(target_meta.get("name", "")),
                        "folder": tchain[0][1] if tchain else "My Drive",
                        "elsewhere": not set(item_parents) & set(target_parents),
                    }
            rows.append(
                {
                    "id": iid,
                    "acts_on": acts_on,
                    "name": str(item.get("name", "")),
                    "is_folder": mime == FOLDER_MIME,
                    "is_shortcut": is_shortcut,
                    "target": target,
                    "kind": describe_mime(mime),
                    "icon": icon_kind(mime),
                    "modified": item.get("modifiedTime"),
                    "link": item.get("webViewLink"),
                    "path": path,
                    "parent_id": parent_id,
                    "unsure": unsure,
                    "granted": acts_on in entries,
                    # Kept out of the folder that would include it: not covered, and the
                    # row says which folder. With no such folder the record changes nothing.
                    "kept_from": cover[1] if cover and acts_on in kept else None,
                    "covered_by": cover[1] if cover and acts_on not in kept else None,
                    "only": who_has(acts_on, cover[0] if cover else None),
                    "ext_shared": acts_on in shared,
                    "share_kept_from": share[1] if share and acts_on in share_kept else None,
                    "shared_by": share[1] if share and acts_on not in share_kept else None,
                }
            )
        return {
            "rows": rows,
            # Same-named rows ("Untitled document" three times) show when each changed.
            "dupes": _dupes(rows),
            "crumbs": crumbs,
            "covered_by": covered_by,
            "covered_id": covered_id,
            "covered_only": who_has("", covered_id),
            "shared_by": shared_by,
            "own_cut": own_cut,
            "share_cut": share_cut,
            "current": current,
            "current_granted": current is not None and str(current["id"]) in entries,
            "is_root": current is not None
            and (
                str(current["id"]) == root_id or (root_id is None and str(current["id"]) == "root")
            ),
            "next_token": next_token,
            "more_matches": more_matches,
            "hidden_count": hidden_count,
            "drive_error": False,
        }

    async def browse(request: Request) -> Response:
        folder = request.query_params.get("folder") or "root"
        q = (request.query_params.get("q") or "").strip()[:200] or None
        page_token = normalize_page_token(request.query_params.get("page"))
        prev = [
            token
            for token in (
                normalize_page_token(item) for item in request.query_params.getlist("prev")
            )
            if token
        ]
        request_id = request.query_params.get("request") or None
        picking = None
        if request_id:
            picking = await blocking(ctx.requests.get, request_id)
            if picking is None or picking.status != PENDING:
                picking = None
        # Choosing the one item to share for a paired person's described request.
        peer_picking = None
        peer_id = request.query_params.get("peer_request") or None
        if peer_id and peer_requests is not None:
            peer_picking = await blocking(
                peer_requests.get, str(current_actor.get() or ""), peer_id
            )
            if peer_picking is None or peer_picking.status != PENDING or peer_picking.text is None:
                peer_picking = None
        if peer_picking is not None:
            picking = None
        email = str(current_actor.get() or "")
        # Whether to offer Share: a pairing read that needs nothing from Drive, so it runs
        # while Drive lists the folder instead of after.
        mailbox = ctx.mailbox if ctx.ext_allowlist is not None else None
        pairing = beside(lambda: bool(mailbox.active_peers(email))) if mailbox else None
        try:
            return await browse_page(
                request, folder, q, page_token, prev, picking, peer_picking, pairing
            )
        finally:
            if pairing is not None:
                # Never left running past the request (a Drive error, a redirect).
                await blocking(wait_for, [pairing])

    async def browse_page(
        request: Request,
        folder: str,
        q: str | None,
        page_token: str | None,
        prev: list[str],
        picking: Any,
        peer_picking: Any,
        pairing: "Future[bool] | None",
    ) -> Response:
        try:
            only = GrantService.only_for(picking) if picking else None
            data = await blocking(browse_data, folder, q, page_token, bool(picking), only)
        except (InvalidInputError, OwnerNotConnectedError):
            raise
        except Exception as exc:
            # A Drive failure keeps the page, so the picker stays usable: it is the only way
            # to approve a file.
            report_exception(exc, where="browse")
            if page_token:
                # Most often a page link that went stale (Back, or a bookmark). Show the
                # folder's first page instead of an error.
                first = {"folder": folder}
                if q:
                    first["q"] = q
                if picking:
                    first["request"] = picking.id
                if peer_picking:
                    first["peer_request"] = peer_picking.id
                return RedirectResponse(f"/files?{urlencode(first)}", status_code=303)
            data = {
                "rows": [],
                "crumbs": [{"id": "root", "name": "My Drive"}],
                "covered_by": None,
                "covered_id": None,
                "shared_by": None,
                "own_cut": False,
                "share_cut": False,
                "current": {"id": "root", "name": "My Drive", "mimeType": FOLDER_MIME},
                "current_granted": False,
                "is_root": True,
                "next_token": None,
                "drive_error": True,
                "drive_ended": is_connection_ended(exc),
            }
        here = request.url.path + ("?" + request.url.query if request.url.query else "")
        pager = browse_pager(
            folder,
            q=q,
            request_id=picking.id if picking else None,
            page=page_token,
            prev=prev,
            next_token=data.get("next_token"),
        )
        if peer_picking:
            keep_peer = "&" + urlencode({"peer_request": peer_picking.id})
            pager = {k: (v + keep_peer if v else v) for k, v in pager.items()}
        has_pairing = bool(pairing is not None and await blocking(pairing.result))
        return render(
            request,
            "browse.html",
            has_pairing=has_pairing,
            unfinished=unfinished_connection(request),
            q=q,
            folder=folder,
            picking=picking,
            peer_picking=peer_picking,
            here=here,
            picker_ready=settings.picker_configured,
            **pager,
            **data,
        )

    async def picker_session(request: Request) -> Response:
        if not settings.picker_configured:
            return JSONResponse({"error": "picker_not_configured"}, status_code=404)
        # The answer holds a Google access token and only this site's own page script
        # asks for it. A browser says where a request came from; one another site made
        # it send is refused before Google is asked for anything. (Browsers that send no
        # such header are served.)
        if request.headers.get("sec-fetch-site", "same-origin").strip().lower() not in (
            "same-origin",
            "none",
        ):
            audit_owner("csrf", "deny", path=request.url.path)
            return JSONResponse({"error": "cross_site_request"}, status_code=403)
        record = await blocking(ctx.vault.owner)
        if not record or not record.get("t"):
            return JSONResponse({"error": "sign_in_required"}, status_code=401)
        assert settings.google_oauth_client_id is not None
        assert settings.google_oauth_client_secret is not None
        try:
            token = await blocking(
                refresh_access_token,
                settings.google_oauth_client_id.get_secret_value(),
                settings.google_oauth_client_secret.get_secret_value(),
                record["t"],
            )
        except OAuthError as exc:
            logger.warning("picker token not issued: %s", exc)
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(
            {
                "access_token": token,
                "api_key": settings.google_picker_api_key,
                "app_id": settings.google_cloud_project_number,
            }
        )

    async def grant(request: Request, form: dict[str, str]) -> Response:
        file_id = validate_drive_id(form.get("file_id"))
        next_url = safe_next(form.get("next"))
        if form.get("put_back"):
            return await put_back(request, file_id, next_url)
        try:
            entry = await blocking(ctx.grants().grant, file_id)
        except GrantError as exc:
            return action_done(request, "error", str(exc), next_url)
        await unhide(file_id, entry.id)
        what = f"\u201c{entry.name}\u201d"
        if entry.id != file_id:
            what += ", the shortcut\u2019s target,"
        said = f"Allowed {what} for your assistants."
        if entry.mime_type == FOLDER_MIME:
            try:
                denied = await blocking(ctx.grants().denied_inside, entry.id)
            except Exception as exc:
                report_exception(exc, where="denied inside")
                denied = []
            if denied:
                said += (
                    f" This includes {', '.join(denied)}, which you denied before. "
                    "To keep an item out, open the folder and choose Remove on it."
                )
        return action_done(
            request,
            "ok",
            said,
            next_url,
            extra=await allow_count_extra(request),
        )

    def root_cover() -> dict[str, str] | None:
        """The folder set on the server, which includes what is in it like a listed one."""
        root = ctx.visible_root_folder_id()
        return {root: "the folder set on the server"} if root else None

    async def put_back(request: Request, file_id: str, next_url: str) -> Response:
        """Stop keeping an item out of its allowed folder. Adds nothing to the list."""
        grants = ctx.grants()
        kept = await blocking(ctx.allowlist.kept_out.get, file_id)
        if kept is None or not await blocking(grants.put_back, file_id):
            return action_done(request, "error", "That item is not being kept out.", next_url)
        name = kept.name or "it"
        cover = await still_covered(grants, file_id, root_cover())
        if cover:
            message = (
                f"Put “{name}” back. Your assistants can use it again because “{cover}” is allowed."
            )
        elif cover is None:
            message = (
                f"“{name}” is no longer kept out. No allowed folder includes it now, "
                "so your assistants still can’t use it until you allow it."
            )
        else:
            message = (
                f"“{name}” is no longer kept out. If a folder above it is allowed, "
                "your assistants can use it again."
            )
        return action_done(request, "ok", message, next_url)

    async def keep_out(request: Request, file_id: str, next_url: str) -> Response | None:
        """Remove on an item with no entry of its own: keep it out of the allowed folder
        that includes it. None when no folder does, so the caller answers."""
        try:
            kept, cover = await blocking(ctx.grants().keep_out, file_id, root_cover())
        except NotCoveredError:
            return None
        except GrantError as exc:
            return action_done(request, "error", str(exc), next_url)
        inside = " Everything inside it is kept out too." if kept.mime_type == FOLDER_MIME else ""
        return action_done(
            request,
            "ok",
            f"Removed “{kept.name or 'it'}”. Your assistants can no longer use it. "
            f"“{cover}” stays allowed.{inside}",
            next_url,
        )

    async def revoke(request: Request, form: dict[str, str]) -> Response:
        file_id = validate_drive_id(form.get("file_id"))
        next_url = safe_next(form.get("next"))
        grants = ctx.grants()
        entry = await blocking(ctx.allowlist.get, file_id)
        if entry is None and form.get("keep_out"):
            # Only where the page asked for it: a second Remove from a stale page must
            # not turn into keeping the item out of a folder.
            done = await keep_out(request, file_id, next_url)
            if done is not None:
                return done
        try:
            await blocking(grants.revoke, file_id)
        except GrantError as exc:
            gone = await blocking(lambda: ctx.allowlist.get(file_id) is None)
            return action_done(
                request,
                "error",
                str(exc),
                next_url,
                changed=gone,
                extra=await allow_count_extra(request) if gone else None,
            )
        cover = await still_covered(grants, file_id, root_cover())
        name = (entry.name if entry else "") or "it"
        if cover is None:
            message = f"Removed “{name}”. Your assistants can no longer use it."
        elif cover:
            message = (
                f"Removed “{name}”, but your assistants can still use it "
                f"because “{cover}” is allowed. Choose Remove on it again to keep it out "
                f"of “{cover}”."
            )
        else:
            message = (
                f"Removed “{name}”. If a folder above it is allowed, "
                "your assistants can still use it through that folder."
            )
        return action_done(request, "ok", message, next_url, extra=await allow_count_extra(request))

    async def unhide(*file_ids: str) -> None:
        """Picking or allowing an item again brings it back onto Files."""
        if ctx.hidden is not None:
            for fid in set(file_ids):
                await blocking(ctx.hidden.unhide, fid)

    def given_to(only: tuple[str, ...] | None) -> str:
        if only is None:
            return "your assistants"
        return only_label(only, ctx.assistant_names()).removeprefix("Only ")

    async def picked(request: Request, picked_ids: str, next_url: str, request_id: str) -> Response:
        """Allow what came back from Google's full-page picker (pages/signin.py), the same
        way ui.js does after the in-page picker: each item through GrantService.grant,
        then the request it was picked for, if any. `current_actor` is already set."""
        try:
            ids = list(
                dict.fromkeys(
                    validate_drive_id(part.strip())
                    for part in picked_ids.split(",")
                    if part.strip()
                )
            )
        except InvalidInputError:
            flash(request, "error", "Google returned something that is not a Drive item.")
            return RedirectResponse(next_url, status_code=303)
        if not ids:
            flash(
                request,
                "error",
                "Nothing came back from Google’s file picker, so nothing changed. "
                "Use the in-page picker instead.",
            )
            return RedirectResponse(next_url, status_code=303)
        skipped = len(ids) - PICK_LIMIT
        req = await blocking(ctx.requests.get, request_id) if request_id else None
        if request_id and (req is None or req.status != PENDING):
            flash(request, "error", REQUEST_OVER)
            # Its own page says what was decided.
            back_to = f"/requests/{quote(req.id)}" if req is not None else next_url
            return RedirectResponse(back_to, status_code=303)
        only = GrantService.only_for(req) if req is not None else None
        who = await blocking(given_to, only)
        names: list[str] = []
        granted: list[str] = []
        folders: list[str] = []
        errors: list[str] = []
        # Every picked item in one Drive round trip, then each through grant() in turn.
        grants = ctx.grants()
        await blocking(grants.preload, ids[:PICK_LIMIT])
        for file_id in ids[:PICK_LIMIT]:
            try:
                entry = await blocking(partial(grants.grant, only=only), file_id)
            except GrantError as exc:
                errors.append(str(exc))
                continue
            await unhide(file_id, entry.id)
            granted.append(file_id)
            names.append(entry.name or entry.id)
            if entry.mime_type == FOLDER_MIME:
                folders.append(entry.id)
        on_files = next_url.partition("?")[0] == "/files" and "request=" not in next_url
        if len(ids) == 1 and folders and on_files and not request_id:
            # Google opens a picked folder but not the files already in it, so show the folder:
            # its page says so and offers to pick them. ui.js does the same.
            next_url = f"/files?folder={quote(folders[0])}#folder"
        if len(names) == 1:
            flash(request, "ok", f"Allowed \u201c{names[0]}\u201d for {who}.")
        elif names:
            flash(request, "ok", f"Allowed {len(names)} items for {who}.")
        if errors:
            flash(request, "error", errors[0])
        if skipped > 0:
            flash(request, "error", f"Only the first {PICK_LIMIT} items were added. Pick the rest.")
        if req is not None and granted:
            try:
                # The first item that was actually allowed, as ui.js approves docs[0].
                entry = await blocking(ctx.grants().approve, req, granted[0])
                flash(request, "ok", approved_text(entry.name, who))
            except GrantError as exc:
                flash(request, "error", str(exc))
            return RedirectResponse(f"/requests/{quote(req.id)}", status_code=303)
        return RedirectResponse(next_url, status_code=303)

    def plural(n: int, one: str = "item", many: str = "items") -> str:
        return f"{n} {one if n == 1 else many}"

    async def set_audience(
        request: Request, audience: str, ids: list[str], slugs: list[str], next_url: str
    ) -> Response:
        """Who can use the ticked allowed items: every assistant, chosen roles, or no role.
        Only assistants connected through a role are affected; the allowlist is unchanged."""
        roles = ctx.agent_roles
        if roles is None:
            return action_done(
                request, "error", "File lists are not set up on this server.", next_url
            )

        def run() -> tuple[int, list[str]]:
            n = roles.set_audience(ids, audience, ctx.allowlist.entries(), slugs)
            return n, [r.name for r in roles.all() if r.slug in slugs]

        try:
            n, names = await blocking(run)
        except AgentRoleError as exc:
            return action_done(request, "error", str(exc), next_url)
        # The scope guard caches each role's part of the list.
        ctx.on_allowlist_change()
        audit_owner("audience_set", audience=audience, count=str(n), roles=",".join(slugs) or "-")
        if audience == "everyone":
            done = f"{plural(n)} {'is' if n == 1 else 'are'} now on all file lists."
        elif audience == "roles":
            who = names[0] if len(names) == 1 else f"{len(names)} file lists"
            done = (
                f"{plural(n)} {'is' if n == 1 else 'are'} now only on {who}. "
                "Assistants without a file list can still use everything."
            )
        else:
            them = "it" if n == 1 else "them"
            done = (
                f"No file list holds {plural(n)} now. Assistants without a file list can "
                f"still use {them}."
            )
        return action_done(request, "ok", done, next_url)

    async def files_batch(request: Request, form: dict[str, str]) -> Response:
        """One action on several ticked items: the action bar on Files and Sharing.

        Each item goes through the same GrantService call as its own row button, so the
        allowlist checks, audit records and cache invalidation are unchanged. An item the
        action does not apply to (Remove on an item that is not allowed) is skipped.
        """
        action = form.get("action") or ""
        next_url = safe_next(form.get("next") or "/files")
        if action not in BATCH_ACTIONS:
            return action_done(request, "error", "Choose what to do with the items.", next_url)
        raw = (await request.form()).getlist("file_id")
        try:
            ids = list(dict.fromkeys(validate_drive_id(str(v)) for v in raw))
        except InvalidInputError:
            # Only a hand-made request carries one: the page renders real ids. Refuse the
            # whole batch rather than act on part of it.
            return action_done(
                request, "error", "One of the ticked items is not a Drive item.", next_url
            )
        if not ids:
            return action_done(request, "error", "Tick at least one item first.", next_url)
        limit = AUDIENCE_LIMIT if action in AUDIENCE_ACTIONS else BATCH_LIMIT
        if len(ids) > limit:
            return action_done(
                request, "error", f"Choose at most {limit} items at a time.", next_url
            )
        if action in AUDIENCE_ACTIONS:
            slugs = [str(v) for v in (await request.form()).getlist("role")]
            return await set_audience(request, AUDIENCE_ACTIONS[action], ids, slugs, next_url)
        if action in ("share", "unshare") and ctx.ext_allowlist is None:
            return action_done(request, "error", "Sharing is not set up on this server.", next_url)
        # Items picked for a request (ui.js) are for the assistant that asked.
        only: tuple[str, ...] | None = None
        if action == "allow" and form.get("request"):
            req = await blocking(ctx.requests.get, str(form["request"]))
            if req is None or req.status != PENDING:
                return action_done(request, "error", REQUEST_OVER, next_url)
            only = GrantService.only_for(req)
        who = await blocking(given_to, only)
        own = ctx.grants()
        ext = ctx.ext_grants() if ctx.ext_allowlist is not None else None
        # Files sends this; the Allowed and Sharing lists do not. With it, Remove (or Stop
        # sharing) on an item that has no entry of its own keeps it out of its folder.
        keep_out = bool(form.get("keep_out"))
        own_extra = root_cover()

        def back_in(grants: GrantService, fid: str, extra: dict[str, str] | None) -> str | None:
            """Allow (or Share) on an item kept out of a folder: stop keeping it out. The
            name it goes by when a folder on the list then includes it again, else None
            and it gets an entry of its own like any other item."""
            kept = grants.allowlist.kept_out.get(fid)
            # For one assistant only it gets an entry of its own, and stays kept out for the rest.
            if kept is None or only is not None or not grants.put_back(fid):
                return None
            return (kept.name or fid) if grants.covering_entry(fid, extra, only) else None

        def run() -> tuple[int, list[str], list[str], list[str]]:
            done = 0
            errors: list[str] = []
            names: list[str] = []
            # Ids actually taken off a list, for the folder check below. Skipped items
            # (Remove on something that was not allowed) must not be reported on.
            changed: list[str] = []
            hidden = ctx.hidden

            def unhide(*fids: str) -> None:
                if hidden is not None:
                    for one in set(fids):
                        hidden.unhide(one)

            # Allow and Share look each item up in Drive: all of them in one round trip.
            if action == "allow":
                own.preload(ids)
            elif action == "share" and ext is not None:
                ext.preload(ids)
            for fid in ids:
                try:
                    if action == "allow":
                        back = back_in(own, fid, own_extra)
                        if back is not None:
                            names.append(back)
                        else:
                            entry = own.grant(fid, only=only)
                            names.append(entry.name)
                            unhide(fid, entry.id)
                    elif action == "share":
                        assert ext is not None
                        back = back_in(ext, fid, None)
                        if back is not None:
                            names.append(back)
                        else:
                            entry = ext.grant(fid)
                            names.append(entry.name)
                            unhide(fid, entry.id)
                    elif action == "remove":
                        listed_own = ctx.allowlist.get(fid)
                        if listed_own is not None:
                            names.append(listed_own.name)
                            own.revoke(fid)
                            changed.append(fid)
                        elif keep_out:
                            try:
                                kept, _cover = own.keep_out(fid, own_extra)
                            except NotCoveredError:
                                continue
                            names.append(kept.name)
                        else:
                            continue
                    elif action == "unshare":
                        assert ext is not None and ctx.ext_allowlist is not None
                        listed_shared = ctx.ext_allowlist.get(fid)
                        if listed_shared is not None:
                            names.append(listed_shared.name)
                            ext.revoke(fid)
                            changed.append(fid)
                        elif keep_out:
                            try:
                                kept, _cover = ext.keep_out(fid)
                            except NotCoveredError:
                                continue
                            names.append(kept.name)
                        else:
                            continue
                    else:  # forget: off both lists, then off this list
                        mine = ctx.allowlist.get(fid)
                        theirs = ctx.ext_allowlist.get(fid) if ctx.ext_allowlist else None
                        listed = mine or theirs
                        if listed is not None and listed.name:
                            names.append(listed.name)
                        if mine is not None:
                            own.revoke(fid)
                        shared = ctx.ext_allowlist
                        if ext is not None and shared is not None and shared.get(fid) is not None:
                            ext.revoke(fid)
                        if hidden is not None:
                            hidden.hide(fid)
                    done += 1
                except GrantError as exc:
                    errors.append(str(exc))
            return done, errors, names, changed

        done, errors, names, changed = await blocking(run)
        # Same check as one row's Remove, bounded: an allowed folder above an item
        # still includes it, so the message must not say the item is unreachable.
        extra = own_extra if action == "remove" else None
        # still: the folder that still covers each removed item. unknown: removed items
        # whose folders were not checked, because Drive did not answer ("") or the batch
        # was past COVER_CHECK_LIMIT. Then the message must not say they are unreachable.
        still: list[str] = []
        unknown = 0
        checker = own if action == "remove" else ext if action == "unshare" else None
        if checker is not None:
            unknown = max(0, len(changed) - COVER_CHECK_LIMIT)
            for fid in changed[:COVER_CHECK_LIMIT]:
                cover = await still_covered(checker, fid, extra)
                if cover:
                    still.append(cover)
                elif cover == "":
                    unknown += 1
        what = f"\u201c{names[0]}\u201d" if done == 1 and names else plural(done)
        message = {
            "allow": f"Allowed {what} for {who}.",
            "remove": f"Removed {what}. Your assistants can no longer use "
            f"{'it' if done == 1 else 'them'}.",
            "share": f"Shared {what} with the assistants of people you are paired with.",
            "unshare": f"Stopped sharing {what}. Paired people\u2019s assistants can no longer "
            f"read {'it' if done == 1 else 'them'}.",
            "forget": f"Forgot {what}. No assistant can open "
            f"{'it' if done == 1 else 'them'}. Google still lists Bot RBAC as able to open "
            f"{'it' if done == 1 else 'them'} until you remove the app in your Google Account.",
        }[action]
        if unknown and not still:
            # Same wording as one row's Remove when Drive could not be asked.
            them = "it" if done == 1 else "them"
            if action == "remove":
                message = (
                    f"Removed {what}. If a folder above {them} is allowed, your assistants "
                    f"can still use {them} through that folder."
                )
            else:
                message = (
                    f"Stopped sharing {what}. If a folder above {them} is on your Sharing "
                    f"list, paired people\u2019s assistants can still read {them} through it."
                )
        if still:
            folders = ", ".join(f"\u201c{c}\u201d" for c in dict.fromkeys(still))
            stays = "stays" if len(set(still)) == 1 else "stay"
            if action == "remove":
                message = (
                    f"Removed {what}, but your assistants can still use "
                    f"{len(still)} of them through {folders}, "
                    f"which {stays} allowed."
                    if done > 1
                    else f"Removed {what}, but your assistants can still use it because "
                    f"{folders} is allowed."
                )
            else:
                message += f" Still readable through {folders}, which {stays} shared."
        if errors:
            first = errors[0]
            failed = plural(len(errors))
            if done:
                message += f" {failed} could not be changed: {first}"
            else:
                return action_done(
                    request, "error", f"{failed} could not be changed: {first}", next_url
                )
        if done == 0:
            return action_done(
                request, "error", "None of the ticked items needed that change.", next_url
            )
        return action_done(request, "ok", message, next_url)

    async def allow_count_extra(request: Request) -> dict[str, int] | None:
        """The new number for the Allowed tab, so ui.js can update it without a reload."""
        if not wants_json(request):
            return None
        return {"allow_count": await blocking(ctx.allowed_total)}

    async def still_covered(
        grants: GrantService, file_id: str, extra: dict[str, str] | None = None
    ) -> str | None:
        """Name of an allowed folder that still includes `file_id`.

        None means no folder on the list includes it. An empty string means Drive could
        not be asked; only the wording depends on this, so the completed removal is not
        turned into an error, and the message does not claim the item is unreachable.
        """
        try:
            if await blocking(grants.allowlist.kept_out.get, file_id) is not None:
                return None
            found = await blocking(grants.covering_entry, file_id, extra)
        except Exception as exc:
            report_exception(exc, where="covering_entry")
            return ""
        return found[1] if found else None

    async def access(request: Request) -> Response:
        def by_name(entries: dict[str, Any]) -> list[Any]:
            return sorted(entries.values(), key=lambda e: e.name.lower())

        def gather() -> dict[str, Any]:
            # Reads the Drive check below does not need run beside it: the roles, and
            # the other sources' lists (so every allowed item is on one tab).
            side: dict[str, Any] = {}
            if ctx.agent_roles is not None:
                roles = ctx.agent_roles
                side["roles"] = beside(roles.all)
                side["shared"] = beside(lambda: set(roles.shared()))
            if ctx.onedrive is not None:
                onedrive = ctx.onedrive
                side["onedrive_allowed"] = beside(lambda: by_name(onedrive.allowlist.entries()))
            if ctx.notion is not None:
                notion = ctx.notion
                side["notion_allowed"] = beside(lambda: by_name(notion.allowlist.entries()))
            try:
                entries = ctx.allowlist.entries()
                data: dict[str, Any] = {
                    "entries": entries,
                    "bot": ctx.bot_status(),
                    "drive_connected": ctx.drive_connected(),
                }
                rows = sorted(entries.values(), key=lambda e: e.granted_at, reverse=True)
                data["rows"] = rows
                side["names"] = beside(ctx.assistant_names)
                data["status"] = entry_status(rows, entries, data["drive_connected"])
                # One that an entry opens to some assistants is shown with that entry.
                kept_out = ctx.allowlist.kept_out.entries()
                data["kept_out"] = by_name({i: k for i, k in kept_out.items() if i not in entries})
            finally:
                wait_for(side.values())
            data["roles"] = side["roles"].result() if "roles" in side else []
            data["shared"] = side["shared"].result() if "shared" in side else set()
            data["names"] = side["names"].result()
            for key in ("onedrive_allowed", "notion_allowed"):
                data[key] = side[key].result() if key in side else None
            return data

        def entry_status(
            rows: list[Any], entries: dict[str, Any], drive_connected: bool
        ) -> tuple[dict[str, str], set[str]]:
            # covered: an entry inside another allowed folder. Removing it alone changes
            # nothing, so the list says so. needs_pick: Google opens a file to this app
            # only once it is picked (drive.file); an entry from an older connection
            # stays on the list but can't be opened until it is picked again.
            # One pass for both, with each level of folder lookups run in parallel.
            # Bounded, since each check walks up the folder tree.
            if not drive_connected or not rows:
                return {}, set()
            try:
                drive, token = ctx.owner_drive_and_token()
            except Exception:  # noqa: BLE001 - the list shows without its notes
                return {}, set()
            memo = ctx.folder_memo(token)
            ids = [entry.id for entry in rows[:COVER_CHECK_LIMIT]]
            failed = [0]
            asked = [0]

            def fetch(batch: list[str]) -> dict[str, dict[str, Any] | None | Exception]:
                asked[0] += 1
                if asked[0] == 1:
                    # The entries themselves, always from Drive and all in one round
                    # trip: this is also how one that Drive no longer opens is found.
                    found = fetch_parents(drive, batch)
                else:
                    # The folders above them, which Files may have looked up already.
                    found = lookup_folders(drive, memo, batch)
                failed[0] += sum(isinstance(v, Exception) for v in found.values())
                return found

            try:
                # The list this page just read, not read again.
                covers, not_found = ctx.grants().entry_status(ids, fetch, entries)
            except Exception:
                logger.exception("allowed list status check failed")
                return {}, set()
            if failed[0]:
                # Those items get no note rather than a guess. Logged so a burst of rate
                # limits or Drive errors shows up instead of quietly hiding the notes.
                logger.warning("allowed list status check: %d Drive lookups failed", failed[0])
            if len(rows) < 2:
                # One entry can't be inside another. The walk above still ran, because
                # it also finds the entries Drive no longer opens (needs_pick).
                covers = {}
            return {fid: c[1] for fid, c in covers.items() if c[0] != fid}, not_found

        data = await blocking(gather)
        rows = data["rows"]
        covered, needs_pick = data["status"]
        # Finding items in a long list: by name, type and who can use them. The bar's
        # Select all then ticks what is shown, so one action covers everything that matches.
        params = request.query_params
        q = " ".join((params.get("q") or "").split())[:200]
        kind = params.get("kind") if params.get("kind") in ALLOWED_KINDS else ""
        who = params.get("who") or ""
        shared, own_roles = data["shared"], {r.slug: set(r.items) for r in data["roles"]}
        if who not in ("everyone", "none") and who not in own_roles:
            who = ""
        total = len(rows)

        def shown(entry: Any) -> bool:
            if q and q.lower() not in (entry.name or entry.id).lower():
                return False
            # "other" is every type the named kinds do not cover, an empty one included
            # (its own value in ALLOWED_KINDS is "", which must not count as named).
            if kind == "other" and entry.mime_type in NAMED_KINDS:
                return False
            if kind and kind != "other" and entry.mime_type != ALLOWED_KINDS[kind]:
                return False
            if who == "everyone":
                return entry.id in shared
            if who == "none":
                return entry.id not in shared and not any(
                    entry.id in items for items in own_roles.values()
                )
            return not who or entry.id in own_roles[who]

        filtered = bool(q or kind or who)
        if filtered:
            rows = [entry for entry in rows if shown(entry)]
        here = "/files?" + urlencode(
            {"tab": "allowed", **{k: v for k, v in (("q", q), ("kind", kind), ("who", who)) if v}}
        )
        # Who can use each item, shown once there is a role to tell apart from "everyone".
        in_roles: dict[str, list[str]] = {}
        for role in data["roles"]:
            for item in role.items:
                in_roles.setdefault(item, []).append(role.name)
        return render(
            request,
            "access.html",
            covered=covered,
            only_label=lambda entry: who_has_it(entry, data["names"]),
            only_note=any(
                who_has_it(entry, data["names"]).startswith("Only")
                for entry in (*data["rows"], *(data["onedrive_allowed"] or []))
            ),
            kept_out=data["kept_out"],
            needs_pick=needs_pick,
            picker_ready=settings.picker_configured,
            rows=rows,
            total=total,
            filtered=filtered,
            q=q,
            kind=kind,
            who=who,
            here=here,
            roles=data["roles"],
            for_everyone=data["shared"],
            in_roles=in_roles,
            root_folder_id=ctx.visible_root_folder_id(),
            describe_mime=describe_mime,
            bot=data["bot"],
            drive_connected=data["drive_connected"],
            onedrive_allowed=data["onedrive_allowed"],
            notion_allowed=data["notion_allowed"],
        )

    return FilePages(
        home=home,
        overview=overview,
        browse=browse,
        access=access,
        picker_session=picker_session,
        grant=grant,
        revoke=revoke,
        files_batch=files_batch,
        own_connector_off=own_connector_off,
        own_connector_noted=own_connector_noted,
        picked=picked,
        still_covered=still_covered,
    )

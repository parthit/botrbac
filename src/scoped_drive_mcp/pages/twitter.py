"""X (Twitter) pages: connecting (X's OAuth 2.0 with PKCE), disconnecting, and
Files → From X, where the person allows the accounts and lists assistants may read, and
chooses what assistants may do on X (twitter.ACTIONS).

/connect/twitter and /connect/twitter/disconnect are routed through pages/connections.py
like every other service; it calls `start` and `disconnect` here.
"""

import hmac
import secrets
from dataclasses import dataclass
from typing import Any

from itsdangerous import BadSignature
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..audit import audit_owner
from ..auth import current_actor
from ..policy import PayloadToolError
from ..twitter import ACTION_BY_KEY
from ..twitter_alerts import ALERT_KINDS
from ..twitter_client import (
    WRITE_SCOPE,
    TwitterApiError,
    TwitterOAuthError,
    can_post,
    normalize_scopes,
    normalize_tweet_id,
    pkce_pair,
    scopes_acceptable,
)
from ..twitter_client import (
    requested_scopes as scopes_for,
)
from ..twitter_drafts import DRAFT_PENDING
from ..twitter_feeds import DEFAULT_TEMPLATE, FeedSource
from ..twitter_links import check_link, check_post_links
from ..twitter_sample import (
    SAMPLE_ACCOUNT,
    sample_alerts,
    sample_checkup,
    sample_drafts,
    sample_feeds,
    sample_link_checks,
)
from .common import STATE_MAX_AGE
from .kit import FormHandler, Handler, Kit

BACK = "/files?tab=twitter"


@dataclass(frozen=True)
class TwitterPages:
    start: Handler
    disconnect: Handler
    twitter_callback: Handler
    twitter_files: Handler
    twitter_allow: FormHandler
    twitter_remove: FormHandler
    twitter_actions: FormHandler
    x_drafts: Handler
    x_draft_create: FormHandler
    x_draft_approve: FormHandler
    x_draft_edit: FormHandler
    x_draft_discard: FormHandler
    x_alerts: Handler
    x_alerts_refresh: FormHandler
    x_alerts_read: FormHandler
    x_checkup: Handler
    x_feeds: Handler
    x_feed_add: FormHandler
    x_feed_delete: FormHandler
    x_feed_toggle: FormHandler
    x_feeds_run: FormHandler
    x_links: Handler
    x_links_check: FormHandler


def twitter_pages(kit: Kit) -> TwitterPages:
    ctx = kit.ctx
    serializer = kit.serializer
    refused = kit.refused
    render = kit.render
    flash = kit.flash
    action_done = kit.action_done
    blocking = kit.blocking

    def requested_scopes() -> tuple[str, ...]:
        return scopes_for(ctx.twitter_post, ctx.twitter_engage)

    async def start(request: Request) -> Response:
        """Send the signed-in person to X's consent screen. The state is signed, expires,
        is tied to this browser (nonce) and names the account it is for. The PKCE
        verifier stays in this browser's session; only its hash goes to X."""
        nonce = secrets.token_urlsafe(24)
        verifier, challenge = pkce_pair()
        request.session["twitter_nonce"] = nonce
        request.session["twitter_verifier"] = verifier
        state = serializer.dumps(
            {"flow": "twitter", "nonce": nonce, "who": current_actor.get() or ""}
        )
        url = ctx.twitter.oauth.authorization_url(state, challenge, requested_scopes())
        return RedirectResponse(url, status_code=303)

    async def twitter_callback(request: Request) -> Response:
        if ctx.twitter is None:
            return render(request, "error.html", 404, message="Unknown connection.")
        params = request.query_params
        nonce = request.session.pop("twitter_nonce", None)
        verifier = request.session.pop("twitter_verifier", None)
        request.session.pop("oauth_next", None)
        retry_actions = [
            {"label": "Back to Connections", "href": "/connections#services", "primary": True},
        ]
        if params.get("error"):
            cancelled = params.get("error") == "access_denied"
            return render(
                request,
                "error.html",
                400,
                title="You didn’t connect X" if cancelled else "X isn’t connected",
                message=(
                    "You cancelled on X’s screen, so nothing changed."
                    if cancelled
                    else "X didn’t finish connecting. Nothing changed."
                ),
                actions=retry_actions,
            )
        try:
            data = serializer.loads(params.get("state", ""), max_age=STATE_MAX_AGE)
        except BadSignature:
            data = None
        email = current_actor.get() or ""
        if (
            not isinstance(data, dict)
            or data.get("flow") != "twitter"
            or not nonce
            or not verifier
            or not hmac.compare_digest(str(nonce), str(data.get("nonce", "")))
            or str(data.get("who") or "") != email
        ):
            audit_owner("twitter_connect", "deny", reason="bad_state")
            return render(
                request,
                "error.html",
                400,
                title="X connection expired",
                message="That X connection didn’t start here, or took too long. Try again.",
                actions=retry_actions,
            )
        code = params.get("code")
        if not code:
            return render(request, "error.html", 400, message="X did not return a code.")
        try:
            tokens = await blocking(ctx.twitter.oauth.exchange_code, code, str(verifier))
        except TwitterOAuthError as exc:
            return render(
                request,
                "error.html",
                502,
                title="X isn’t connected",
                message=f"Connecting X failed: {exc}.",
                actions=retry_actions,
            )
        granted = normalize_scopes(tokens.scopes)
        if not scopes_acceptable(granted, requested_scopes()):
            # Not stored, and ended at X: it is either missing what reading needs, or
            # carries more than this deployment asked for.
            await blocking(ctx.twitter.oauth.revoke, tokens.access_token)
            if tokens.refresh_token:
                await blocking(ctx.twitter.oauth.revoke, tokens.refresh_token, "refresh_token")
            audit_owner("twitter_connect", "deny", reason="scopes")
            return render(
                request,
                "error.html",
                400,
                title="X isn’t connected",
                message=(
                    "X gave Bot RBAC different access than it asks for, so the connection "
                    "was not kept. Try again, and approve everything X’s screen lists."
                ),
                actions=retry_actions,
            )
        try:
            account = await blocking(ctx.twitter.account_for, tokens.access_token)
        except (TwitterApiError, PayloadToolError):
            return render(
                request,
                "error.html",
                502,
                title="X isn’t connected",
                message=(
                    "X didn’t say which account this is. Try again in a minute. If it keeps "
                    "happening, this deployment’s X app may not have API access."
                ),
                actions=retry_actions,
            )
        previous = await blocking(ctx.twitter_record)
        if previous is None or previous.get("user_id") != account.user_id:
            # The list is kept only when the same X account reconnects.
            await blocking(ctx.twitter.clear)
        # The choices of what assistants may do on X first, every one as a field, so the
        # connection can say they were written down: deleting them later turns X off.
        await blocking(ctx.twitter.actions.write_down)
        await blocking(
            lambda: ctx.vault.set_twitter(
                tokens.access_token,
                tokens.refresh_token,
                email,
                tokens.expires_at,
                account.user_id,
                account.username,
                " ".join(sorted(granted)),
                actions_saved=True,
            )
        )
        audit_owner("twitter_connect", connection="twitter")
        if WRITE_SCOPE in granted:
            done = (
                "X is connected. Now allow the accounts and lists your assistants may read, "
                "and choose what they may do on X."
            )
        else:
            done = "X is connected. Now allow the accounts and lists your assistants may read."
        flash(request, "ok", done)
        return RedirectResponse(BACK, status_code=303)

    async def disconnect(request: Request) -> Response:
        record = await blocking(ctx.twitter_record)
        await blocking(ctx.vault.clear_twitter)
        # The list belongs to that X account; a later connection starts empty.
        await blocking(ctx.twitter.clear)
        confirmed = True
        if record and ctx.twitter.oauth is not None:
            for key, hint in (("t", "access_token"), ("r", "refresh_token")):
                if record.get(key):
                    ok = await blocking(ctx.twitter.oauth.revoke, record[key], hint)
                    confirmed = ok and confirmed
        audit_owner("twitter_disconnect", connection="twitter")
        if confirmed:
            flash(request, "ok", "X is disconnected. Assistants can no longer reach it.")
        else:
            flash(
                request,
                "error",
                "X is disconnected here, but X didn’t confirm it ended the connection. On "
                "X, open Settings → Security and account access → Apps and sessions → "
                "Connected apps, and remove Bot RBAC to be sure.",
            )
        return RedirectResponse("/connections#services", status_code=303)

    async def twitter_files(request: Request) -> Response:
        """Files → From X: what assistants may read, and the account's own lists."""

        def gather() -> dict[str, Any]:
            record = ctx.twitter_record()
            allowed = sorted(ctx.twitter.allowlist.entries().values(), key=lambda e: e.name.lower())
            out: dict[str, Any] = {
                "twitter_connected": record is not None,
                "twitter_can_post": ctx.twitter_post and can_post(record),
                "account": (record or {}).get("username") or "",
                "allowed": allowed,
                "actions": ctx.twitter.action_states(record) if record else [],
                "own_lists": [],
                "twitter_error": None,
            }
            if record is None:
                return out
            try:
                out["own_lists"] = ctx.twitter.owned_lists()
            except PayloadToolError as exc:
                out["twitter_error"] = str(exc.payload.get("message") or "X refused.")
            except TwitterApiError:
                out["twitter_error"] = "X didn’t list your lists. Reload the page in a minute."
            return out

        data = await blocking(gather)
        return render(request, "twitter.html", next=BACK, **data)

    async def twitter_allow(request: Request, form: dict[str, str]) -> Response:
        if ctx.twitter is None:
            return refused(request, 404, "X is not set up on this server.")
        raw = (form.get("source") or "").strip()
        try:
            entry = await blocking(ctx.twitter.allow, raw)
        except PayloadToolError as exc:
            return action_done(request, "error", str(exc.payload.get("message")), BACK)
        except TwitterApiError:
            return action_done(request, "error", "X didn’t answer. Try again.", BACK)
        if entry is None:
            return action_done(
                request,
                "error",
                "X doesn’t show Bot RBAC that account or list. Type an @handle, an x.com "
                "account link, or a list link (x.com/i/lists/…).",
                BACK,
                changed=False,
            )
        audit_owner("twitter_allow", source=entry.id, name=entry.name)
        return action_done(request, "ok", f"Allowed “{entry.name}” for your assistants.", BACK)

    async def twitter_remove(request: Request, form: dict[str, str]) -> Response:
        if ctx.twitter is None:
            return refused(request, 404, "X is not set up on this server.")
        entry = await blocking(ctx.twitter.remove, form.get("source", ""))
        if entry is None:
            return action_done(request, "ok", "That was not allowed.", BACK, changed=False)
        audit_owner("twitter_remove", source=entry.id, name=entry.name)
        return action_done(
            request, "ok", f"Removed “{entry.name}”. Assistants can no longer read it.", BACK
        )

    async def twitter_actions(request: Request, form: dict[str, str]) -> Response:
        """What assistants may do on X: one checkbox per action this server offers."""
        if ctx.twitter is None:
            return refused(request, 404, "X is not set up on this server.")
        if await blocking(ctx.twitter_record) is None:
            return action_done(request, "error", "Connect X first.", BACK, changed=False)
        requested = {key: form.get(f"action_{key}") == "on" for key in ACTION_BY_KEY}
        changed = await blocking(ctx.twitter.set_actions, requested)
        if not changed:
            return action_done(request, "ok", "Nothing changed.", BACK, changed=False)
        on = [k for k, v in changed.items() if v]
        off = [k for k, v in changed.items() if not v]
        audit_owner("twitter_actions", on=",".join(on) or "-", off=",".join(off) or "-")
        return action_done(request, "ok", "Saved what your assistants may do on X.", BACK)

    def _is_demo(request: Request, connected: bool) -> bool:
        q = request.query_params.get("demo")
        if q == "1":
            return True
        if q == "0":
            return False
        return bool(ctx.twitter_demo_mode and not connected)

    def _x_nav_counts(connected: bool, demo: bool) -> dict[str, int]:
        if demo:
            p, _ = sample_drafts()
            a = sample_alerts()
            return {"pending_drafts": len(p), "unread_alerts": sum(1 for x in a if not x.read)}
        if not connected or ctx.twitter is None:
            return {"pending_drafts": 0, "unread_alerts": 0}
        return {
            "pending_drafts": ctx.twitter.drafts.pending_count(),
            "unread_alerts": ctx.twitter.alerts.unread_count(),
        }

    # ---- Feature 1: Draft-then-approve queue ---------------------------------------

    async def x_drafts(request: Request) -> Response:
        if ctx.twitter is None:
            return render(request, "error.html", 404, message="X is not set up on this server.")

        def gather() -> dict[str, Any]:
            record = ctx.twitter_record()
            connected = record is not None
            demo = _is_demo(request, connected)
            counts = _x_nav_counts(connected, demo)
            if demo:
                pending, history = sample_drafts()
                return {
                    "demo": True,
                    "twitter_connected": True,
                    "twitter_can_post": True,
                    "account": SAMPLE_ACCOUNT,
                    "pending": pending,
                    "history": history,
                    **counts,
                }
            if not connected:
                return {
                    "demo": False,
                    "twitter_connected": False,
                    "twitter_can_post": False,
                    "account": "",
                    "pending": [],
                    "history": [],
                    **counts,
                }
            all_drafts = ctx.twitter.drafts.list(status="all")
            pending = [d for d in all_drafts if d.status == DRAFT_PENDING]
            history = [d for d in all_drafts if d.status != DRAFT_PENDING][:30]
            return {
                "demo": False,
                "twitter_connected": True,
                "twitter_can_post": ctx.twitter_post and can_post(record),
                "account": (record or {}).get("username") or "",
                "pending": pending,
                "history": history,
                **counts,
            }

        data = await blocking(gather)
        return render(request, "x_drafts.html", active_x_tab="drafts", **data)

    async def x_draft_create(request: Request, form: dict[str, str]) -> Response:
        if ctx.twitter is None:
            return refused(request, 404, "X is not set up on this server.")
        if await blocking(ctx.twitter_record) is None:
            return action_done(request, "error", "Connect X first.", "/x", changed=False)
        text = (form.get("text") or "").strip()
        reply_raw = (form.get("reply_to") or "").strip()
        reply_id: str | None = None
        if reply_raw:
            reply_id = normalize_tweet_id(reply_raw)
            if reply_id is None:
                return action_done(
                    request,
                    "error",
                    "Reply target must be an X post ID or x.com post link.",
                    "/x",
                    changed=False,
                )
        try:
            draft = await blocking(
                lambda: ctx.twitter.drafts.create(
                    text,
                    reply_to=reply_id,
                    created_by="You (dashboard)",
                    source="dashboard",
                )
            )
        except ValueError as exc:
            return action_done(request, "error", str(exc), "/x", changed=False)
        audit_owner("twitter_draft_create", draft_id=draft.id)
        return action_done(request, "ok", "Draft added to your approval queue.", "/x")

    async def x_draft_approve(request: Request, form: dict[str, str]) -> Response:
        if ctx.twitter is None:
            return refused(request, 404, "X is not set up on this server.")
        draft_id = request.path_params["draft_id"]
        try:
            posted = await blocking(ctx.twitter.publish_draft, draft_id)
        except PayloadToolError as exc:
            return action_done(
                request, "error", str(exc.payload.get("message") or "Could not publish."), "/x"
            )
        except TwitterApiError:
            return action_done(request, "error", "X didn’t answer. Try again.", "/x")
        audit_owner("twitter_draft_approve", draft_id=draft_id, post_id=str(posted.get("id") or ""))
        return action_done(request, "ok", "Approved and published to X.", "/x")

    async def x_draft_edit(request: Request, form: dict[str, str]) -> Response:
        if ctx.twitter is None:
            return refused(request, 404, "X is not set up on this server.")
        draft_id = request.path_params["draft_id"]
        text = (form.get("text") or "").strip()
        try:
            updated = await blocking(ctx.twitter.drafts.edit, draft_id, text)
        except ValueError as exc:
            return action_done(request, "error", str(exc), "/x", changed=False)
        if updated is None:
            return action_done(request, "error", "Draft not found or already settled.", "/x")
        audit_owner("twitter_draft_edit", draft_id=draft_id)
        return action_done(request, "ok", "Draft updated.", "/x")

    async def x_draft_discard(request: Request, form: dict[str, str]) -> Response:
        if ctx.twitter is None:
            return refused(request, 404, "X is not set up on this server.")
        draft_id = request.path_params["draft_id"]
        discarded = await blocking(ctx.twitter.drafts.discard, draft_id)
        if discarded is None:
            return action_done(request, "ok", "Draft already settled.", "/x", changed=False)
        audit_owner("twitter_draft_discard", draft_id=draft_id)
        return action_done(request, "ok", "Draft discarded.", "/x")

    # ---- Feature 2: Live alerts ----------------------------------------------------

    async def x_alerts(request: Request) -> Response:
        if ctx.twitter is None:
            return render(request, "error.html", 404, message="X is not set up on this server.")
        kind_filter = (request.query_params.get("kind") or "").strip().lower()
        if kind_filter not in ALERT_KINDS:
            kind_filter = ""

        def gather() -> dict[str, Any]:
            record = ctx.twitter_record()
            connected = record is not None
            demo = _is_demo(request, connected)
            counts = _x_nav_counts(connected, demo)
            if demo:
                items = sample_alerts()
                if kind_filter:
                    items = [a for a in items if a.kind == kind_filter]
                return {
                    "demo": True,
                    "twitter_connected": True,
                    "account": SAMPLE_ACCOUNT,
                    "alerts": items,
                    "kind_filter": kind_filter,
                    "last_polled_at": items[0].created_at if items else None,
                    **counts,
                }
            if not connected:
                return {
                    "demo": False,
                    "twitter_connected": False,
                    "account": "",
                    "alerts": [],
                    "kind_filter": kind_filter,
                    "last_polled_at": None,
                    **counts,
                }
            items = ctx.twitter.alerts.list(kind=kind_filter or None, limit=100)
            state = ctx.twitter.alerts.state()
            return {
                "demo": False,
                "twitter_connected": True,
                "account": (record or {}).get("username") or "",
                "alerts": items,
                "kind_filter": kind_filter,
                "last_polled_at": state.get("last_polled_at"),
                **counts,
            }

        data = await blocking(gather)
        return render(request, "x_alerts.html", active_x_tab="alerts", **data)

    async def x_alerts_refresh(request: Request, form: dict[str, str]) -> Response:
        if ctx.twitter is None:
            return refused(request, 404, "X is not set up on this server.")
        try:
            res = await blocking(ctx.twitter.poll_alerts)
        except PayloadToolError as exc:
            return action_done(
                request,
                "error",
                str(exc.payload.get("message") or "Could not refresh alerts."),
                "/x/alerts",
            )
        except TwitterApiError:
            return action_done(request, "error", "X didn’t answer. Try again.", "/x/alerts")
        new_n = int(res.get("new_count") or 0)
        notes = res.get("notes") or []
        msg = f"Checked X: {new_n} new alert{'s' if new_n != 1 else ''}."
        if notes:
            msg += " " + " ".join(str(n) for n in notes[:2])
        return action_done(request, "ok", msg, "/x/alerts")

    async def x_alerts_read(request: Request, form: dict[str, str]) -> Response:
        if ctx.twitter is None:
            return refused(request, 404, "X is not set up on this server.")
        marked = await blocking(ctx.twitter.alerts.mark_all_read)
        return action_done(
            request,
            "ok",
            f"Marked {marked} alert{'s' if marked != 1 else ''} as read.",
            "/x/alerts",
            changed=marked > 0,
        )

    # ---- Feature 3: Account checkup score ------------------------------------------

    async def x_checkup(request: Request) -> Response:
        if ctx.twitter is None:
            return render(request, "error.html", 404, message="X is not set up on this server.")

        def gather() -> dict[str, Any]:
            record = ctx.twitter_record()
            connected = record is not None
            demo = _is_demo(request, connected)
            counts = _x_nav_counts(connected, demo)
            if demo:
                return {
                    "demo": True,
                    "twitter_connected": True,
                    "account": SAMPLE_ACCOUNT,
                    "checkup": sample_checkup(),
                    "checkup_error": None,
                    **counts,
                }
            if not connected:
                return {
                    "demo": False,
                    "twitter_connected": False,
                    "account": "",
                    "checkup": None,
                    "checkup_error": None,
                    **counts,
                }
            try:
                report = ctx.twitter.account_checkup()
                return {
                    "demo": False,
                    "twitter_connected": True,
                    "account": (record or {}).get("username") or "",
                    "checkup": report,
                    "checkup_error": None,
                    **counts,
                }
            except PayloadToolError as exc:
                return {
                    "demo": False,
                    "twitter_connected": True,
                    "account": (record or {}).get("username") or "",
                    "checkup": None,
                    "checkup_error": str(exc.payload.get("message") or "Could not run checkup."),
                    **counts,
                }
            except TwitterApiError:
                return {
                    "demo": False,
                    "twitter_connected": True,
                    "account": (record or {}).get("username") or "",
                    "checkup": None,
                    "checkup_error": "X didn’t answer. Reload the page in a minute.",
                    **counts,
                }

        data = await blocking(gather)
        return render(request, "x_checkup.html", active_x_tab="checkup", **data)

    # ---- Feature 4: Feed auto-poster -----------------------------------------------

    async def x_feeds(request: Request) -> Response:
        if ctx.twitter is None:
            return render(request, "error.html", 404, message="X is not set up on this server.")

        def gather() -> dict[str, Any]:
            record = ctx.twitter_record()
            connected = record is not None
            demo = _is_demo(request, connected)
            counts = _x_nav_counts(connected, demo)
            if demo:
                return {
                    "demo": True,
                    "twitter_connected": True,
                    "twitter_can_post": True,
                    "account": SAMPLE_ACCOUNT,
                    "feeds": sample_feeds(),
                    "default_template": DEFAULT_TEMPLATE,
                    **counts,
                }
            if not connected:
                return {
                    "demo": False,
                    "twitter_connected": False,
                    "twitter_can_post": False,
                    "account": "",
                    "feeds": [],
                    "default_template": DEFAULT_TEMPLATE,
                    **counts,
                }
            return {
                "demo": False,
                "twitter_connected": True,
                "twitter_can_post": ctx.twitter_post and can_post(record),
                "account": (record or {}).get("username") or "",
                "feeds": ctx.twitter.feeds.list(),
                "default_template": DEFAULT_TEMPLATE,
                **counts,
            }

        data = await blocking(gather)
        return render(request, "x_feeds.html", active_x_tab="feeds", **data)

    async def x_feed_add(request: Request, form: dict[str, str]) -> Response:
        if ctx.twitter is None:
            return refused(request, 404, "X is not set up on this server.")
        if await blocking(ctx.twitter_record) is None:
            return action_done(request, "error", "Connect X first.", "/x/feeds", changed=False)
        kind = (form.get("kind") or "rss").strip()
        target = (form.get("target") or "").strip()
        name = (form.get("name") or "").strip()
        template = (form.get("template") or DEFAULT_TEMPLATE).strip()
        auto_approve = form.get("auto_approve") == "on"
        try:
            src = await blocking(
                lambda: ctx.twitter.feeds.add(
                    kind=kind,
                    target=target,
                    name=name,
                    template=template,
                    auto_approve=auto_approve,
                )
            )
        except ValueError as exc:
            return action_done(request, "error", str(exc), "/x/feeds", changed=False)
        audit_owner("twitter_feed_add", name=src.name, kind=src.kind)
        return action_done(request, "ok", f"Added feed source “{src.name}”.", "/x/feeds")

    async def x_feed_delete(request: Request, form: dict[str, str]) -> Response:
        if ctx.twitter is None:
            return refused(request, 404, "X is not set up on this server.")
        feed_id = request.path_params["feed_id"]
        removed = await blocking(ctx.twitter.feeds.delete, feed_id)
        if removed is None:
            return action_done(request, "ok", "Feed source not found.", "/x/feeds", changed=False)
        audit_owner("twitter_feed_delete", name=removed.name)
        return action_done(request, "ok", f"Removed feed source “{removed.name}”.", "/x/feeds")

    async def x_feed_toggle(request: Request, form: dict[str, str]) -> Response:
        if ctx.twitter is None:
            return refused(request, 404, "X is not set up on this server.")
        feed_id = request.path_params["feed_id"]
        field = (form.get("field") or "enabled").strip()
        src = await blocking(ctx.twitter.feeds.get, feed_id)
        if src is None:
            return action_done(
                request, "error", "Feed source not found.", "/x/feeds", changed=False
            )
        data = src.to_dict()
        if field == "auto_approve":
            data["auto_approve"] = not src.auto_approve
            msg = (
                f"Enabled auto-approve for “{src.name}”."
                if data["auto_approve"]
                else f"Turned off auto-approve for “{src.name}” (items will queue as drafts)."
            )
        else:
            data["enabled"] = not src.enabled
            msg = f"{'Enabled' if data['enabled'] else 'Paused'} “{src.name}”."
        await blocking(ctx.twitter.feeds.update, FeedSource(**data))
        audit_owner("twitter_feed_toggle", feed_id=feed_id, field=field)
        return action_done(request, "ok", msg, "/x/feeds")

    async def x_feeds_run(request: Request, form: dict[str, str]) -> Response:
        if ctx.twitter is None:
            return refused(request, 404, "X is not set up on this server.")
        res = await blocking(ctx.twitter.poll_feeds)
        drafted = int(res.get("drafted") or 0)
        published = int(res.get("published") or 0)
        errs = res.get("errors") or []
        parts = [f"Queued {drafted} draft{'s' if drafted != 1 else ''}"]
        if published:
            parts.append(f"auto-published {published}")
        msg = ", ".join(parts) + "."
        if errs:
            msg += " Errors: " + "; ".join(str(e) for e in errs[:2])
        return action_done(request, "ok", msg, "/x/feeds")

    # ---- Feature 5: Link/phishing safety check -------------------------------------

    async def x_links(request: Request) -> Response:
        if ctx.twitter is None:
            return render(request, "error.html", 404, message="X is not set up on this server.")

        def gather() -> dict[str, Any]:
            record = ctx.twitter_record()
            connected = record is not None
            demo = _is_demo(request, connected)
            counts = _x_nav_counts(connected, demo)
            return {
                "demo": demo,
                "twitter_connected": True if demo else connected,
                "account": SAMPLE_ACCOUNT if demo else ((record or {}).get("username") or ""),
                "results": sample_link_checks() if demo else [],
                "query_text": "",
                "safe_browsing_enabled": bool(ctx.twitter.safe_browsing_key),
                **counts,
            }

        data = await blocking(gather)
        return render(request, "x_links.html", active_x_tab="links", **data)

    async def x_links_check(request: Request, form: dict[str, str]) -> Response:
        if ctx.twitter is None:
            return refused(request, 404, "X is not set up on this server.")
        target = (form.get("target") or "").strip()

        def run() -> dict[str, Any]:
            record = ctx.twitter_record()
            connected = record is not None
            counts = _x_nav_counts(connected, False)
            results: list[dict[str, Any]] = []
            error_msg: str | None = None
            if not target:
                error_msg = "Paste a URL, post text, or an X post link to check."
            elif target.startswith(("http://", "https://")) and " " not in target:
                # Check if it's an x.com post link to read when connected, else check URL directly.
                post_id = normalize_tweet_id(target)
                if post_id and connected:
                    try:
                        out = ctx.twitter.check_links(post=target)
                        results = out.get("results") or []
                        if not results:
                            error_msg = str(out.get("note") or "No links found in that post.")
                    except PayloadToolError:
                        results = [
                            check_link(target, safe_browsing_key=ctx.twitter.safe_browsing_key)
                        ]
                else:
                    results = [check_link(target, safe_browsing_key=ctx.twitter.safe_browsing_key)]
            else:
                out = check_post_links(target, safe_browsing_key=ctx.twitter.safe_browsing_key)
                results = out.get("results") or []
                if not results:
                    error_msg = "No http(s) links found in that text."
            return {
                "demo": False,
                "twitter_connected": connected,
                "account": (record or {}).get("username") or "",
                "results": results,
                "query_text": target,
                "check_error": error_msg,
                "safe_browsing_enabled": bool(ctx.twitter.safe_browsing_key),
                **counts,
            }

        data = await blocking(run)
        return render(request, "x_links.html", active_x_tab="links", **data)

    return TwitterPages(
        start=start,
        disconnect=disconnect,
        twitter_callback=twitter_callback,
        twitter_files=twitter_files,
        twitter_allow=twitter_allow,
        twitter_remove=twitter_remove,
        twitter_actions=twitter_actions,
        x_drafts=x_drafts,
        x_draft_create=x_draft_create,
        x_draft_approve=x_draft_approve,
        x_draft_edit=x_draft_edit,
        x_draft_discard=x_draft_discard,
        x_alerts=x_alerts,
        x_alerts_refresh=x_alerts_refresh,
        x_alerts_read=x_alerts_read,
        x_checkup=x_checkup,
        x_feeds=x_feeds,
        x_feed_add=x_feed_add,
        x_feed_delete=x_feed_delete,
        x_feed_toggle=x_feed_toggle,
        x_feeds_run=x_feeds_run,
        x_links=x_links,
        x_links_check=x_links_check,
    )

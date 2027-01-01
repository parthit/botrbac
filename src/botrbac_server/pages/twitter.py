"""X (Twitter) pages: connecting (X's OAuth 2.0 with PKCE), disconnecting, and
Files, X, where the person allows the accounts and lists assistants may read (one
at a time, synced with who they follow, or everyone who follows them at once), and chooses what
assistants may do on X (twitter.ACTIONS).

/connect/twitter and /connect/twitter/disconnect are routed through pages/connections.py
like every other service; it calls `start` and `disconnect` here.
"""

import hmac
import secrets
from concurrent.futures import wait
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from itsdangerous import BadSignature
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..audit import audit_owner
from ..auth import current_actor
from ..policy import PayloadToolError
from ..twitter.client import (
    FOLLOWERS,
    FOLLOWING,
    WRITE_SCOPE,
    TwitterApiError,
    TwitterOAuthError,
    can_post,
    normalize_scopes,
    pkce_pair,
    scopes_acceptable,
)
from ..twitter.client import (
    requested_scopes as scopes_for,
)
from ..twitter.service import ACTION_BY_KEY, MAX_FOLLOWS_IMPORT
from .common import STATE_MAX_AGE, beside, for_owner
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
    twitter_import: FormHandler
    twitter_remove_accounts: FormHandler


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
        # Nothing below touches the stored connection until a new one is accepted, so a
        # reconnect that is cancelled or fails leaves the old one working.
        previous = await blocking(ctx.twitter_record)

        def failed(status: int, message: str, title: str = "X isn’t connected") -> Response:
            if previous is not None:
                title = "X wasn’t reconnected"
                message += " The X connection you already had is kept, with everything you allowed."
            return render(
                request, "error.html", status, title=title, message=message, actions=retry_actions
            )

        if params.get("error"):
            if params.get("error") == "access_denied":
                return failed(
                    400, "You cancelled on X’s screen, so nothing changed.", "You didn’t connect X"
                )
            return failed(400, "X didn’t finish connecting. Nothing changed.")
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
            return failed(
                400,
                "That X connection didn’t start here, or took too long. Try again.",
                "X connection expired",
            )
        code = params.get("code")
        if not code:
            return failed(400, "X did not return a code.")
        try:
            tokens = await blocking(ctx.twitter.oauth.exchange_code, code, str(verifier))
        except TwitterOAuthError as exc:
            return failed(502, f"Connecting X failed: {exc}.")
        granted = normalize_scopes(tokens.scopes)
        if not scopes_acceptable(granted, requested_scopes()):
            # Not stored, and ended at X: it is either missing what reading needs, or
            # carries more than this deployment asked for.
            await blocking(ctx.twitter.oauth.revoke, tokens.access_token)
            if tokens.refresh_token:
                await blocking(ctx.twitter.oauth.revoke, tokens.refresh_token, "refresh_token")
            audit_owner("twitter_connect", "deny", reason="scopes")
            return failed(
                400,
                "X gave Bot RBAC different access than it asks for, so the new connection "
                "was not kept. Try again, and approve everything X’s screen lists.",
            )
        try:
            account = await blocking(ctx.twitter.account_for, tokens.access_token)
        except (TwitterApiError, PayloadToolError):
            return failed(
                502,
                "X didn’t say which account this is. Try again in a minute. If it keeps "
                "happening, this deployment’s X app may not have API access.",
            )
        # Read again: it may have been disconnected while X answered.
        current = await blocking(ctx.twitter_record)
        same = current is not None and current.get("user_id") == account.user_id
        if not same:
            # The list is kept only when the same X account reconnects.
            await blocking(ctx.twitter.clear)
        # The choices of what assistants may do on X first, every one as a field, so the
        # connection can say they were written down: deleting them later turns X off.
        await blocking(
            ctx.twitter.actions.write_down, bool(same and current and current.get("acts"))
        )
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
        if same:
            done = (
                "X is reconnected. What you allowed and what assistants may do are as you "
                "left them; tick anything new below to turn it on."
            )
        elif current is not None:
            done = (
                f"X is now connected as @{account.username}, a different account, so your "
                "allowed list was cleared and what assistants may do was set back to reading. "
                "Allow the accounts and lists they may read."
            )
        elif WRITE_SCOPE in granted:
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
                "X, open Settings, Security and account access, Apps and sessions, "
                "Connected apps, and remove Bot RBAC to be sure.",
            )
        return RedirectResponse("/connections#services", status_code=303)

    async def twitter_files(request: Request) -> Response:
        """Files, X: what assistants may read, and the account's own lists. `q`
        narrows what is allowed, from the stored list alone: a search never calls X."""
        query = (request.query_params.get("q") or "").strip()[:200]

        def gather() -> dict[str, Any]:
            # The allowlist is read while the connection is read and X answers; the
            # connection is read once for the page.
            listed = beside(ctx.twitter.allowlist.entries)
            try:
                record = ctx.twitter_record()
                out: dict[str, Any] = {
                    "twitter_connected": record is not None,
                    "twitter_can_post": ctx.twitter_post and can_post(record),
                    "account": (record or {}).get("username") or "",
                    "actions": ctx.twitter.action_states(record) if record else [],
                    "can_read_follows": ctx.twitter.can_read_follows(record),
                    "own_lists": [],
                    "twitter_error": None,
                    "missing": ctx.twitter.missing(record) if record else [],
                    # X refuses the stored connection, so only connecting again helps.
                    "ended": False,
                }
                if record is not None and not query:
                    try:
                        out["own_lists"] = ctx.twitter.owned_lists(
                            record=record, allowed_ids=lambda: set(listed.result())
                        )
                    except PayloadToolError as exc:
                        out["twitter_error"] = for_owner(exc, "X refused.")
                        out["ended"] = exc.payload.get("error") == "twitter_reconnect"
                    except TwitterApiError:
                        out["twitter_error"] = (
                            "X didn’t list your lists. Reload the page in a minute."
                        )
            finally:
                wait([listed])
            out["allowed"] = sorted(listed.result().values(), key=lambda e: e.name.lower())
            out["shown"] = [e for e in out["allowed"] if query.casefold() in e.name.casefold()]
            return out

        data = await blocking(gather)
        return render(request, "twitter.html", next=BACK, query=query, **data)

    async def twitter_allow(request: Request, form: dict[str, str]) -> Response:
        if ctx.twitter is None:
            return refused(request, 404, "X is not set up on this server.")
        raw = (form.get("source") or "").strip()
        try:
            entry = await blocking(ctx.twitter.allow, raw)
        except PayloadToolError as exc:
            return action_done(request, "error", for_owner(exc, "X refused."), BACK)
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
        # Removing from search results goes back to the same search.
        query = (form.get("q") or "").strip()[:200]
        back = f"{BACK}&{urlencode({'q': query})}" if query else BACK
        if entry is None:
            return action_done(request, "ok", "That was not allowed.", back, changed=False)
        audit_owner("twitter_remove", source=entry.id, name=entry.name)
        return action_done(
            request, "ok", f"Removed “{entry.name}”. Assistants can no longer read it.", back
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

    async def twitter_import(request: Request, form: dict[str, str]) -> Response:
        """Sync the allowed accounts with who the person follows, or allow their followers."""
        if ctx.twitter is None:
            return refused(request, 404, "X is not set up on this server.")
        which = form.get("which", "")
        if which not in (FOLLOWING, FOLLOWERS):
            return action_done(request, "error", "Choose who to allow.", BACK, changed=False)
        try:
            done = await blocking(ctx.twitter.allow_follows, which)
        except PayloadToolError as exc:
            return action_done(request, "error", for_owner(exc, "X refused."), BACK, changed=False)
        except TwitterApiError:
            return action_done(request, "error", "X didn’t answer. Try again.", BACK)
        changed = bool(done.added or done.removed or done.kept)
        if changed:
            audit_owner(
                "twitter_import", which=which, added=str(done.added), removed=str(done.removed)
            )
        if which == FOLLOWING:
            message = f"Synced who you follow: {done.added} added, {done.removed} removed."
            if done.more:
                message += (
                    f" You follow more than {MAX_FOLLOWS_IMPORT:,} accounts, so only the first "
                    f"{MAX_FOLLOWS_IMPORT:,} were read and none were removed."
                )
            elif not done.whole:
                message += " X didn’t give a complete list, so none were removed."
        elif not done.added and not done.already:
            message = "X listed nobody in your followers."
        elif not done.added:
            message = (
                f"The first {MAX_FOLLOWS_IMPORT:,} of your followers were already allowed. "
                "The rest weren’t read."
                if done.more
                else "All your followers were already allowed."
            )
        else:
            accounts = "account" if done.added == 1 else "accounts"
            message = f"Allowed {done.added} {accounts} from your followers."
            if done.more:
                message += f" Only the first {MAX_FOLLOWS_IMPORT:,} were read."
        return action_done(request, "ok", message, BACK, changed=changed)

    async def twitter_remove_accounts(request: Request, form: dict[str, str]) -> Response:
        """Take every allowed account off the list at once. Lists stay."""
        if ctx.twitter is None:
            return refused(request, 404, "X is not set up on this server.")
        removed = await blocking(ctx.twitter.remove_accounts)
        if not removed:
            return action_done(request, "ok", "No accounts were allowed.", BACK, changed=False)
        audit_owner("twitter_remove_accounts", removed=str(removed))
        accounts = "account" if removed == 1 else "accounts"
        return action_done(
            request,
            "ok",
            f"Removed {removed} {accounts}. Assistants can no longer read them.",
            BACK,
        )

    return TwitterPages(
        start=start,
        disconnect=disconnect,
        twitter_callback=twitter_callback,
        twitter_files=twitter_files,
        twitter_allow=twitter_allow,
        twitter_remove=twitter_remove,
        twitter_actions=twitter_actions,
        twitter_import=twitter_import,
        twitter_remove_accounts=twitter_remove_accounts,
    )

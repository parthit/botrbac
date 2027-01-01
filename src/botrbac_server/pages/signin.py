"""Sign-in pages: /login, the Google OAuth round trip (step 1, and the callback that
also finishes step 2, connecting Google Drive, and Google's full-page file picker),
and /logout.
"""

import hmac
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from itsdangerous import BadSignature
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..audit import audit_owner
from ..auth import current_actor
from ..connections import Connection, get_connection
from ..oauth import SIGN_IN_SCOPES, OAuthError
from ..ratelimit import allow, ip_identity
from ..store import (
    ACCOUNT_BOUND,
    ACCOUNT_NO_ID,
    ACCOUNT_NO_SIGNING,
    ACCOUNT_SAME,
    usable_email,
)
from .common import _LOGIN_HINT, SESSION_MAX_AGE, STATE_MAX_AGE, OwnerNotConnectedError
from .kit import FormHandler, Handler, Kit


@dataclass(frozen=True)
class SigninPages:
    """What dashboard.py needs from this module: the handlers it routes to, and
    the helpers other page modules call."""

    login: Handler
    auth_login: Handler
    auth_callback: Handler
    logout: FormHandler
    pick_start: FormHandler
    start_oauth: Callable[..., RedirectResponse]
    login_rate_limited: Callable[[Request], Awaitable[Response | None]]


# What the picker returns to the callback, handled by the Files pages:
# (request, picked_file_ids, next_url, request_id).
PickedHandler = Callable[[Request, str, str, str], Awaitable[Response]]
_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{22,64}")
# Session flag: Google's full-page picker failed in this browser (see fullpage_failed).
# The token of an invite link to a handoff, from the click on it until it is opened
# (pages/handoffs.py). It is of use only to the address it was made for.
INVITE = "handoff_invite"
INVITE_PAGE = "/handoff/i"
INVITED = "handoff_invited"  # the handoff that a link opened in this browser
FULLPAGE_FAILED = "pick_fullpage_failed"


def signin_pages(kit: Kit, picked: PickedHandler) -> SigninPages:
    ctx = kit.ctx
    settings = kit.settings
    oauth = kit.oauth
    serializer = kit.serializer
    signed_in_user = kit.signed_in_user
    render = kit.render
    flash = kit.flash
    blocking = kit.blocking
    safe_next = kit.safe_next

    # ---- sign-in -------------------------------------------------------

    def start_oauth(
        request: Request,
        flow: str,
        login_hint: str | None,
        connection: Connection | None = None,
    ) -> RedirectResponse:
        """Step 1 (`flow="signin"`) or step 2 (`flow="connect"` with a connection)."""
        nonce = secrets.token_urlsafe(24)
        request.session["oauth_nonce"] = nonce
        payload: dict[str, str] = {"flow": flow, "nonce": nonce}
        if connection is None:
            url_scopes = SIGN_IN_SCOPES
            offline = False
        else:
            payload["connection"] = connection.key
            url_scopes = SIGN_IN_SCOPES + connection.scopes
            offline = True
        state = serializer.dumps(payload)
        url = oauth.authorization_url(state, login_hint, scopes=url_scopes, offline=offline)
        return RedirectResponse(url, status_code=303)

    async def login_rate_limited(request: Request) -> Response | None:
        allowed = await blocking(
            allow,
            ctx.store,
            "login",
            ip_identity(request.scope),
            settings.login_rate_limit,
            settings.login_rate_window_seconds,
        )
        if allowed:
            return None
        page = render(
            request,
            "error.html",
            429,
            message=(
                "Too many sign-in attempts from this network. Wait a few minutes and try again."
            ),
        )
        page.headers["retry-after"] = str(settings.login_rate_window_seconds)
        return page

    async def login(request: Request) -> Response:
        if await signed_in_user(request):
            return RedirectResponse(safe_next(request.query_params.get("next")), status_code=303)
        # A cookie whose session has ended on the server still names its account. Forget
        # it, so this page (and its header) does not show that address to whoever is at
        # the browser now.
        for stale in ("owner", "sid", "csrf"):
            request.session.pop(stale, None)
        next_url = safe_next(request.query_params.get("next"))
        purpose = hint = None
        if next_url.startswith("/requests/"):
            purpose = "review an access request"
            hint = "Use the Google account that owns the assistant that asked."
        elif next_url.startswith("/oauth/authorize"):
            purpose = "connect an assistant"
            hint = "Use the Google account whose files the assistant should work with."
        return render(
            request,
            "login.html",
            next=next_url,
            for_terminal=next_url.startswith(("/device", "/terminal")),
            purpose=purpose,
            purpose_hint=hint,
            signed_out={"1": "here", "all": "all"}.get(
                request.query_params.get("signed_out") or ""
            ),
        )

    def supplied_login_hint(request: Request) -> str | None:
        """A hint only when this visitor typed one. Never the server's owner address."""
        raw = request.query_params.get("login_hint")
        if not isinstance(raw, str):
            return None
        raw = raw.strip().lower()
        if not raw or len(raw) > 254 or not _LOGIN_HINT.fullmatch(raw):
            return None
        return raw

    async def auth_login(request: Request) -> Response:
        limited = await login_rate_limited(request)
        if limited is not None:
            return limited
        request.session["oauth_next"] = safe_next(request.query_params.get("next"))
        return start_oauth(request, "signin", supplied_login_hint(request))

    async def auth_callback(request: Request) -> Response:
        params = request.query_params
        if params.get("error"):
            return await oauth_cancelled(request, params)
        try:
            data = serializer.loads(params.get("state", ""), max_age=STATE_MAX_AGE)
        except BadSignature:
            return sign_in_stale(request)
        nonce = request.session.pop("oauth_nonce", None)
        if (
            not isinstance(data, dict)
            or not nonce
            or not hmac.compare_digest(str(nonce), str(data.get("nonce", "")))
        ):
            return sign_in_stale(request)
        flow = data.get("flow")
        if flow not in ("signin", "connect", "pick"):
            return sign_in_stale(request)
        code = params.get("code")
        if not code:
            return sign_in_stale(request)
        if flow == "pick":
            return await finish_pick(request, data, code, params.get("picked_file_ids") or "")

        try:
            tokens = await blocking(oauth.exchange_code, code)
            info = await blocking(oauth.userinfo, tokens.access_token)
        except OAuthError as exc:
            return render(
                request,
                "error.html",
                502,
                title="Sign-in didn’t finish",
                message=(
                    f"Sign-in failed: {exc}. You are not signed in and nothing changed. Try "
                    "again. If it keeps happening on a copy you run yourself, check that "
                    "GOOGLE_OAUTH_CLIENT_SECRET matches the OAuth client in Google Cloud."
                ),
                actions=[
                    {"label": "Try again", "href": "/login", "primary": True},
                    {"label": "Back to home", "href": "/"},
                ],
            )

        email = str(info.get("email", "")).strip().lower()
        verified = info.get("email_verified") in (True, "true")
        # An address that cannot name a tenant (one with ':' or control characters) is
        # refused here, so it gets a clear answer instead of failing inside the store.
        if not verified or not usable_email(email) or not settings.sign_in_allowed(email):
            await blocking(oauth.revoke, tokens.refresh_token or tokens.access_token)
            audit_owner("login", "deny", reason="wrong_account")
            return account_refused(request, email, verified)
        changed = await account_changed(request, tokens, email, info.get("sub"))
        if changed is not None:
            return changed
        if flow == "connect":
            return await finish_connect(request, data, tokens, email)
        return await finish_sign_in(request, email)

    def sign_in_stale(request: Request) -> Response:
        """The round trip to Google came back unusable: it took too long, was opened in
        another browser, was a reused link, or Google returned no code. The wording
        covers all of them without blaming the person. Starting again is the only fix."""
        return render(
            request,
            "error.html",
            400,
            title="That sign-in didn’t go through",
            message=(
                "Google sent you back without a sign-in this site can use. That happens "
                "when sign-in takes more than a few minutes, finishes in a different "
                "browser from the one it started in, or Google doesn’t complete it. You "
                "are not signed in and nothing changed. Start again."
            ),
            actions=[
                {"label": "Sign in again", "href": "/login", "primary": True},
                {"label": "Back to home", "href": "/"},
            ],
        )

    def account_refused(request: Request, email: str, verified: bool) -> Response:
        """Say which Google account was refused and what to do about it. The address is
        the one Google just returned to this browser, so showing it reveals nothing."""
        who = email if usable_email(email) else "This Google account"
        if not verified or not usable_email(email):
            why = "Google has not verified its email address, so it can’t be used here."
        else:
            why = (
                "It isn’t on this site’s list of people who may sign in. Sign in with a "
                "different Google account, or ask whoever runs this site to add this "
                "address."
            )
        return render(
            request,
            "error.html",
            403,
            title="This account can’t sign in here",
            message=f"{who} is not allowed to use this dashboard. {why}",
            actions=[
                {"label": "Use a different account", "href": "/login", "primary": True},
                {"label": "Back to home", "href": "/"},
            ],
        )

    async def account_changed(
        request: Request, tokens: Any, email: str, sub: object
    ) -> Response | None:
        """An address belongs to the Google account that first signed in with it (its
        `sub`, which never changes). None when this sign-in is that account, or the
        first one; otherwise the refusal."""
        if ctx.directory is None:
            return None
        outcome = await blocking(ctx.directory.bind_account_id, email, sub)
        if outcome in (ACCOUNT_BOUND, ACCOUNT_SAME):
            return None
        # The token belongs to the account that was just refused, not to the one this
        # address is bound to, so ending it touches nothing that is stored here.
        revoked = await blocking(oauth.revoke, tokens.refresh_token or tokens.access_token)
        if not revoked:
            # Refused either way. Said here so whoever runs the site knows Google may
            # still hold a grant for the account that was turned away.
            kit.logger.warning(
                "refused sign-in (account_%s): Google did not confirm the token was revoked",
                outcome,
            )
        audit_owner("login", "deny", reason=f"account_{outcome}")
        if outcome == ACCOUNT_NO_ID:
            message = "Google did not say which account this is, so you were not signed in."
        elif outcome == ACCOUNT_NO_SIGNING:
            kit.logger.error("sign-in refused: the store cannot verify records (ENCRYPTION_KEY)")
            message = (
                "This site is not set up to check Google accounts, so you were not signed "
                "in. Ask whoever runs this site."
            )
        else:
            message = (
                "This address is now a different Google account from the one that first "
                "signed in here, so you were not signed in. Ask whoever runs this site."
            )
        return render(request, "error.html", 403, message=message)

    async def oauth_cancelled(request: Request, params: Any) -> Response:
        """Google's answer without a code, handled as the person who is signed in: the
        callback runs outside owner_only, and what it notes belongs in their Activity."""
        signed_in = await signed_in_user(request)
        reset = current_actor.set(signed_in) if signed_in else None
        try:
            return _oauth_cancelled(request, params, signed_in)
        finally:
            if reset is not None:
                current_actor.reset(reset)

    def _oauth_cancelled(request: Request, params: Any, signed_in: str | None) -> Response:
        """Google sent the person back without a code (they chose Cancel, or Google
        refused). Say which step it was and offer to try that step again."""
        flow = None
        connection = None
        try:
            data = serializer.loads(params.get("state", ""), max_age=STATE_MAX_AGE)
        except BadSignature:
            data = None
        if isinstance(data, dict):
            flow = data.get("flow")
            connection = get_connection(str(data.get("connection") or ""))
        request.session.pop("oauth_nonce", None)
        if flow == "pick" and isinstance(data, dict) and signed_in:
            # Back to the page the picker was opened from; nothing was picked or changed.
            if params.get("error") == "access_denied":
                flash(
                    request,
                    "error",
                    "You left Google’s file picker without choosing anything, so nothing changed.",
                )
            else:
                # Google refused the full-page picker itself. Say so, and let ui.js offer
                # the in-page picker next time instead of sending the person back here.
                fullpage_failed(request, "google_error")
                flash(
                    request,
                    "error",
                    "Google wouldn’t open its file picker as a full page, so nothing changed. "
                    "Use the in-page picker instead.",
                )
            return RedirectResponse(pick_return(data), status_code=303)
        next_url = safe_next(request.session.get("oauth_next"))
        cancelled = params.get("error") == "access_denied"
        if flow == "connect" and signed_in:
            name = connection.name if connection else "Google Drive"
            retry = "/connect" + (f"?{urlencode({'next': next_url})}" if next_url != "/" else "")
            return render(
                request,
                "error.html",
                400,
                title=f"You didn’t connect {name}" if cancelled else f"{name} isn’t connected",
                message=(
                    f"You cancelled on Google’s screen, so nothing changed. Your assistant "
                    f"can’t reach {name} until you connect it."
                    if cancelled
                    else f"Google didn’t finish connecting {name}. Nothing changed."
                ),
                actions=[
                    {"label": "Try again", "href": retry, "primary": True},
                    {"label": "Back to Overview", "href": "/"},
                ],
            )
        retry = "/login" + (f"?{urlencode({'next': next_url})}" if next_url != "/" else "")
        return render(
            request,
            "error.html",
            400,
            title="Sign-in cancelled" if cancelled else "Sign-in didn’t finish",
            message=(
                "You cancelled on Google’s screen, so you are not signed in."
                if cancelled
                else "Google didn’t finish signing you in. Nothing was changed."
            ),
            actions=[
                {"label": "Try again", "href": retry, "primary": True},
                {"label": "Back to home", "href": "/"},
            ],
        )

    # ---- Google's file picker as a full page ---------------------------

    def pick_request_id(value: Any) -> str:
        return value if isinstance(value, str) and _REQUEST_ID.fullmatch(value) else ""

    def pick_return(data: dict[str, Any]) -> str:
        return safe_next(str(data.get("next") or "/files"))

    def fullpage_failed(request: Request, reason: str) -> None:
        """Remember, for this browser session, that Google's full-page picker did not
        work, so _safari_note.html tells ui.js to offer the in-page picker instead of
        sending the person round the same loop again."""
        request.session[FULLPAGE_FAILED] = True
        audit_owner("pick", "deny", reason=reason)

    async def pick_start(request: Request, form: dict[str, str]) -> Response:
        """Send the signed-in person to Google's picker on Google's own site. The in-page
        picker cannot load where the browser blocks Google's cookies inside a frame
        (Safari, and every browser on iPhone and iPad); a full page is not affected."""
        if not await blocking(ctx.drive_connected):
            return RedirectResponse("/connect", status_code=303)
        nonce = secrets.token_urlsafe(24)
        request.session["oauth_nonce"] = nonce
        state = serializer.dumps(
            {
                "flow": "pick",
                "nonce": nonce,
                "next": safe_next(form.get("next") or "/files"),
                "request": pick_request_id(form.get("request")),
            }
        )
        return RedirectResponse(
            oauth.picker_url(state, current_actor.get() or None), status_code=303
        )

    async def finish_pick(
        request: Request, data: dict[str, Any], code: str, picked_ids: str
    ) -> Response:
        """Back from Google's picker. Nothing from Google is stored: the connection this
        person already has opens what they picked. The code is exchanged only to learn
        which Google account did the picking, so a pick made with another account gets a
        clear answer."""
        signed_in = await signed_in_user(request)
        if not signed_in:
            return render(request, "error.html", 400, message="Sign in first, then pick.")
        next_url = pick_return(data)
        # The callback runs outside owner_only, so name the actor here (see finish_connect).
        reset = current_actor.set(signed_in)
        try:
            try:
                tokens = await blocking(oauth.exchange_code, code)
            except OAuthError as exc:
                audit_owner("pick", "deny", reason="exchange_failed")
                flash(request, "error", f"Google didn’t finish the pick ({exc}). Nothing changed.")
                return RedirectResponse(next_url, status_code=303)
            account = await blocking(oauth.drive_account, tokens.access_token)
            if account and account.strip().lower() != signed_in.strip().lower():
                audit_owner("pick", "deny", reason="different_account")
                flash(
                    request,
                    "error",
                    f"You picked with a different Google account. Nothing was added. Pick "
                    f"again with {signed_in}, the account you are signed in with here.",
                )
                return RedirectResponse(next_url, status_code=303)
            if not picked_ids.strip():
                # A code but no picked_file_ids: Google showed its consent screen and
                # skipped the picker (it ignored trigger_onepick).
                fullpage_failed(request, "no_picker")
            else:
                request.session.pop(FULLPAGE_FAILED, None)
                # Unknown account: the grant check below still refuses anything the
                # stored connection can't open. Recorded so it can be told apart.
                audit_owner("pick", account=None if account else "unknown")
            try:
                return await picked(
                    request, picked_ids, next_url, pick_request_id(data.get("request"))
                )
            except OwnerNotConnectedError:
                # Drive was disconnected while the person was on Google's page.
                return RedirectResponse(
                    f"/connect?{urlencode({'next': next_url})}", status_code=303
                )
        finally:
            current_actor.reset(reset)

    async def finish_sign_in(request: Request, email: str) -> Response:
        """Step 1 done. Nothing from Google is stored except that this address signed in."""
        if ctx.directory is not None:
            reset = current_actor.set(email)
            try:
                await blocking(ctx.directory.remember_user, email)
            finally:
                current_actor.reset(reset)
        next_url = safe_next(request.session.get("oauth_next"))
        old_sid = request.session.get("sid")
        invite = request.session.get(INVITE)
        request.session.clear()
        if invite:
            request.session[INVITE] = invite
        request.session["owner"] = email
        if ctx.directory is not None:
            # End the session this browser had before, so a copy of the old cookie
            # stops working (and a different account's session does not linger).
            await blocking(ctx.directory.close_session, old_sid)
            request.session["sid"] = await blocking(
                ctx.directory.open_session, email, SESSION_MAX_AGE
            )
        request.session["csrf"] = secrets.token_urlsafe(32)
        # As the person signing in, so the row lands in their own Activity. With no
        # actor it would be written to the admin's list, by anyone with a Google account.
        reset = current_actor.set(email)
        try:
            audit_owner("login")
            connected = await blocking(ctx.drive_connected)
        finally:
            current_actor.reset(reset)
        # A handoff is read in the sender's Drive, so taking one needs none of their own.
        if not connected and not (invite and next_url == INVITE_PAGE):
            # Step 2 is its own page and its own click, never chained silently.
            return RedirectResponse(f"/connect?{urlencode({'next': next_url})}", status_code=303)
        return RedirectResponse(next_url, status_code=303)

    async def refuse_token(tokens: Any, email: str) -> None:
        # Google's revoke ends this app's whole grant for that Google account, which
        # would also kill a token already stored for it (a reconnect that was
        # declined, or another person's account). Only revoke when none is stored.
        if ctx.directory is not None:
            stored = await blocking(ctx.directory.has_owner_refresh, email)
        else:
            stored = True
        if not stored:
            await blocking(oauth.revoke, tokens.refresh_token or tokens.access_token)

    async def finish_connect(
        request: Request, data: dict[str, Any], tokens: Any, email: str
    ) -> Response:
        """Step 2 done. Store the refresh token for the signed-in person."""
        signed_in = await signed_in_user(request)
        connection = get_connection(str(data.get("connection") or ""))
        if not signed_in or connection is None:
            await refuse_token(tokens, email)
            return render(request, "error.html", 400, message="Sign in first, then connect.")
        if email != signed_in:
            # The Drive an assistant uses must belong to the person who signed in.
            await refuse_token(tokens, email)
            reset = current_actor.set(signed_in)
            try:
                audit_owner("connect", "deny", reason="different_account")
            finally:
                current_actor.reset(reset)
            next_url = safe_next(request.session.get("oauth_next"))
            retry = "/connect" + (f"?{urlencode({'next': next_url})}" if next_url != "/" else "")
            return render(
                request,
                "error.html",
                403,
                title="That was a different Google account",
                message=(
                    f"You are signed in as {signed_in}, but Google returned a different "
                    f"account. Connect {connection.name} with {signed_in}."
                ),
                actions=[
                    {"label": "Try again", "href": retry, "primary": True},
                    {"label": "Back to Overview", "href": "/"},
                ],
            )
        # Everything below reads or changes this person's own stored state. The callback
        # runs outside owner_only, so set the actor here: unset, the store falls back to
        # the admin's keys, and a refused connection would wipe the admin's Drive token.
        reset = current_actor.set(email)
        try:
            return await complete_connect(request, tokens, email, connection)
        finally:
            current_actor.reset(reset)

    async def complete_connect(
        request: Request, tokens: Any, email: str, connection: Connection
    ) -> Response:
        """The rest of step 2, with `current_actor` already set to `email`."""
        if connection.scopes_too_wide(tokens.scopes):
            # Wider than this app asks for. Never stored. Revoking it ends this app's grant
            # for that account, which is the point: Google should not keep it either.
            await blocking(oauth.revoke, tokens.refresh_token or tokens.access_token)
            await blocking(ctx.disconnect_drive)
            ctx.forget_drive(email)
            audit_owner("connect", "deny", reason="scope_too_wide")
            return render(
                request,
                "error.html",
                400,
                title="Google gave more access than Bot RBAC asks for",
                message=(
                    "Bot RBAC only uses access to the files you pick, so that connection "
                    "was refused and revoked. Remove Bot RBAC at "
                    "myaccount.google.com/permissions, then choose Connect again."
                ),
            )
        if connection.required_scope not in tokens.scopes:
            await refuse_token(tokens, email)
            return render(
                request,
                "error.html",
                400,
                message=(
                    f"{connection.name} access was not granted. Choose Connect again and "
                    f"allow access to the files you pick."
                ),
            )
        if not tokens.refresh_token:
            return render(
                request,
                "error.html",
                400,
                message="Google did not return a refresh token. Remove the app at "
                "myaccount.google.com/permissions and try again.",
            )

        scope_stamp = " ".join(sorted(tokens.scopes))
        await blocking(ctx.vault.set_owner, tokens.refresh_token, email, scope_stamp)
        if ctx.directory is not None:
            await blocking(ctx.directory.remember_user, email)
        ctx.forget_drive(email)
        audit_owner("connect", connection=connection.key)
        next_url = safe_next(request.session.pop("oauth_next", None))
        # Only when Files is where this leads: a request or an approval page says its own.
        then = " Next, pick a file or folder for your assistants." if next_url == "/files" else ""
        flash(request, "ok", f"{connection.name} is connected.{then}")
        return RedirectResponse(next_url, status_code=303)

    async def logout(request: Request, form: dict[str, str]) -> Response:
        audit_owner("logout")
        if ctx.directory is not None:
            await blocking(ctx.directory.close_session, request.session.get("sid"))
        request.session.clear()
        # "Switch account" on a request page and "Use a different account" on the consent
        # page sign out, then signs in with ?next back.
        pairs = [("signed_out", "1")]
        next_url = safe_next(form.get("next"))
        if next_url != "/":
            pairs.append(("next", next_url))
        return RedirectResponse(f"/login?{urlencode(pairs)}", status_code=303)

    return SigninPages(
        login=login,
        auth_login=auth_login,
        auth_callback=auth_callback,
        logout=logout,
        pick_start=pick_start,
        start_oauth=start_oauth,
        login_rate_limited=login_rate_limited,
    )

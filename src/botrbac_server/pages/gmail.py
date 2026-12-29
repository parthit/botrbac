"""Gmail pages: connecting (Google's OAuth with Gmail's own client), disconnecting, and
Files, Gmail, where the person allows the labels assistants may read.

/connect/gmail and /connect/gmail/disconnect are routed through pages/connections.py
like every other service; it calls `start` and `disconnect` here. Once the Gmail OAuth client
is configured, everyone who signs in is offered Gmail; without it, Gmail is refused before
Google is asked.

Connect Gmail asks to read mail only. "Let assistants write drafts" runs the same flow and
also asks for Google's compose scope (`drafts` in the signed state); "Stop drafts" runs it
again without, which leaves a token that can only read.
"""

import hmac
import secrets
from concurrent.futures import wait
from dataclasses import dataclass
from typing import Any

from itsdangerous import BadSignature
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..audit import audit_owner
from ..auth import current_actor
from ..gmail.client import (
    GmailApiError,
    GmailOAuthError,
    can_draft,
    normalize_scopes,
    scopes_acceptable,
)
from ..policy import PayloadToolError
from .common import STATE_MAX_AGE, beside, for_owner
from .kit import FormHandler, Handler, Kit

BACK = "/files?tab=gmail"
SERVICES = "/connections#services"


@dataclass(frozen=True)
class GmailPages:
    start: Handler
    disconnect: Handler
    gmail_callback: Handler
    gmail_files: Handler
    gmail_allow: FormHandler
    gmail_remove: FormHandler


def gmail_pages(kit: Kit) -> GmailPages:
    ctx = kit.ctx
    serializer = kit.serializer
    refused = kit.refused
    render = kit.render
    flash = kit.flash
    action_done = kit.action_done
    blocking = kit.blocking

    retry_actions = [{"label": "Back to Connections", "href": SERVICES, "primary": True}]

    async def start(request: Request, drafts: bool = False) -> Response:
        """Send the signed-in person to Google's consent screen for Gmail, to read mail
        and, with `drafts`, to create drafts too. The state is signed, expires, is tied to
        this browser (nonce) and names the account it is for."""
        if not ctx.gmail_offered():
            return render(request, "error.html", 404, message="Unknown connection.")
        email = current_actor.get() or ""
        nonce = secrets.token_urlsafe(24)
        request.session["gmail_nonce"] = nonce
        state = serializer.dumps(
            {"flow": "gmail", "nonce": nonce, "who": email, "drafts": bool(drafts)}
        )
        url = ctx.gmail.oauth.authorization_url(state, email, drafts=bool(drafts))
        return RedirectResponse(url, status_code=303)

    async def end_tokens(access: str, refresh: str | None) -> None:
        # Revoking either ends the whole grant at Google; both, to be sure.
        await blocking(ctx.gmail.oauth.revoke, access)
        if refresh:
            await blocking(ctx.gmail.oauth.revoke, refresh)

    async def gmail_callback(request: Request) -> Response:
        if ctx.gmail is None:
            return render(request, "error.html", 404, message="Unknown connection.")
        params = request.query_params
        nonce = request.session.pop("gmail_nonce", None)
        request.session.pop("oauth_next", None)
        if params.get("error"):
            error = params.get("error")
            if error == "access_denied":
                title, message = (
                    "You didn’t connect Gmail",
                    (
                        "You cancelled on Google’s screen, so nothing changed. If Google said "
                        "your organization blocks this app, your Google Workspace admin has "
                        "turned off apps Google hasn’t verified; only they can allow it."
                    ),
                )
            elif error == "admin_policy_enforced":
                title, message = (
                    "Your organization blocks this",
                    (
                        "Your Google Workspace admin doesn’t allow apps Google hasn’t verified to "
                        "read mail. Nothing changed. Only your admin can allow it."
                    ),
                )
            else:
                title, message = (
                    "Gmail isn’t connected",
                    ("Google didn’t finish connecting. Nothing changed."),
                )
            audit_owner("gmail_connect", "deny", reason=str(error)[:40])
            return render(
                request, "error.html", 400, title=title, message=message, actions=retry_actions
            )
        try:
            data = serializer.loads(params.get("state", ""), max_age=STATE_MAX_AGE)
        except BadSignature:
            data = None
        email = current_actor.get() or ""
        if (
            not isinstance(data, dict)
            or data.get("flow") != "gmail"
            or not nonce
            or not hmac.compare_digest(str(nonce), str(data.get("nonce", "")))
            or str(data.get("who") or "") != email
        ):
            audit_owner("gmail_connect", "deny", reason="bad_state")
            return render(
                request,
                "error.html",
                400,
                title="Gmail connection expired",
                message="That Gmail connection didn’t start here, or took too long. Try again.",
                actions=retry_actions,
            )
        code = params.get("code")
        if not code:
            return render(request, "error.html", 400, message="Google did not return a code.")
        try:
            tokens = await blocking(ctx.gmail.oauth.exchange_code, code)
        except GmailOAuthError as exc:
            return render(
                request,
                "error.html",
                502,
                title="Gmail isn’t connected",
                message=f"Connecting Gmail failed: {exc}.",
                actions=retry_actions,
            )
        granted = normalize_scopes(tokens.scopes)
        if not scopes_acceptable(granted):
            # Missing gmail.readonly (unticked on Google's screen), or carrying more than
            # Bot RBAC asks for: not stored, and ended at Google.
            await end_tokens(tokens.access_token, tokens.refresh_token)
            audit_owner("gmail_connect", "deny", reason="scopes")
            return render(
                request,
                "error.html",
                400,
                title="Gmail isn’t connected",
                message=(
                    "Google gave Bot RBAC different access than it asks for, so the "
                    "connection was not kept. Try again, and tick “Read your email” on "
                    "Google’s screen."
                ),
                actions=retry_actions,
            )
        try:
            address = await blocking(ctx.gmail.address_for, tokens.access_token)
        except (GmailApiError, PayloadToolError):
            await end_tokens(tokens.access_token, tokens.refresh_token)
            return render(
                request,
                "error.html",
                502,
                title="Gmail isn’t connected",
                message=(
                    "Gmail didn’t say which mailbox this is. Try again in a minute. If it "
                    "keeps happening, the Gmail API may be off in this deployment’s Google "
                    "Cloud project."
                ),
                actions=retry_actions,
            )
        if address.lower() != email.lower():
            # Only the signed-in person's own mailbox: never someone else's.
            await end_tokens(tokens.access_token, tokens.refresh_token)
            audit_owner("gmail_connect", "deny", reason="other_account")
            return render(
                request,
                "error.html",
                400,
                title="That’s a different Google account",
                message=(
                    f"You chose {address} on Google’s screen, but you’re signed in here as "
                    f"{email}. Bot RBAC connects only your own mailbox. Try again and choose "
                    f"{email}."
                ),
                actions=retry_actions,
            )
        if not tokens.refresh_token:
            await end_tokens(tokens.access_token, None)
            return render(
                request,
                "error.html",
                502,
                title="Gmail isn’t connected",
                message="Google didn’t give a lasting connection. Try again.",
                actions=retry_actions,
            )
        await blocking(
            lambda: ctx.vault.set_gmail(
                tokens.access_token,
                tokens.refresh_token,
                email,
                tokens.expires_at,
                " ".join(sorted(granted)),
            )
        )
        drafts = can_draft(granted)
        audit_owner("gmail_connect", connection="gmail", drafts="on" if drafts else "off")
        if data.get("drafts") and not drafts:
            flash(
                request,
                "error",
                "Gmail is connected, to read only: Google didn’t give Bot RBAC permission to "
                "write drafts. To allow drafts, choose Let assistants write drafts again and "
                "tick “Manage drafts and send emails” on Google’s screen.",
            )
        elif drafts:
            flash(
                request,
                "ok",
                "Gmail is connected, and assistants may write drafts for you to send. Turn "
                "Gmail drafts on for each assistant that should, under Connections.",
            )
        else:
            flash(
                request,
                "ok",
                "Gmail is connected. Now allow the labels your assistants may read, and turn "
                "Gmail on for each assistant under Connections.",
            )
        return RedirectResponse(BACK, status_code=303)

    async def disconnect(request: Request) -> Response:
        record = await blocking(ctx.gmail_record)
        await blocking(ctx.vault.clear_gmail)
        await blocking(ctx.gmail.clear)
        confirmed = True
        if record and ctx.gmail.oauth is not None:
            for key in ("r", "t"):
                if record.get(key):
                    ok = await blocking(ctx.gmail.oauth.revoke, record[key])
                    confirmed = ok and confirmed
                    if ok:
                        # One revoke ends the whole grant.
                        break
        audit_owner("gmail_disconnect", connection="gmail")
        if confirmed:
            flash(request, "ok", "Gmail is disconnected. Assistants can no longer reach it.")
        else:
            flash(
                request,
                "error",
                "Gmail is disconnected here, but Google didn’t confirm it ended the "
                "connection. Open myaccount.google.com/connections and remove Bot RBAC to "
                "be sure.",
            )
        return RedirectResponse(SERVICES, status_code=303)

    async def gmail_files(request: Request) -> Response:
        """Files, Gmail: the allowed labels, the Inbox and the labels the person made."""

        def gather() -> dict[str, Any]:
            listed = beside(ctx.gmail.allowlist.entries)
            try:
                record = ctx.gmail_record()
                out: dict[str, Any] = {
                    "gmail_offered": ctx.gmail_offered(),
                    "gmail_connected": record is not None,
                    "gmail_drafts": record is not None
                    and can_draft(normalize_scopes(record.get("scp"))),
                    "mailbox": (record or {}).get("email") or "",
                    "own_labels": [],
                    "gmail_error": None,
                    "ended": False,
                }
                if record is not None:
                    try:
                        out["own_labels"] = ctx.gmail.own_labels(
                            allowed_ids=lambda: set(listed.result())
                        )
                    except PayloadToolError as exc:
                        out["gmail_error"] = for_owner(exc, "Gmail refused.")
                        out["ended"] = exc.payload.get("error") == "gmail_reconnect"
                    except GmailApiError:
                        out["gmail_error"] = (
                            "Gmail didn’t list your labels. Reload the page in a minute."
                        )
            finally:
                wait([listed])
            out["allowed"] = sorted(listed.result().values(), key=lambda e: e.name.lower())
            return out

        data = await blocking(gather)
        return render(request, "gmail.html", next=BACK, **data)

    async def gmail_allow(request: Request, form: dict[str, str]) -> Response:
        if ctx.gmail is None:
            return refused(request, 404, "Gmail is not set up on this server.")
        if await blocking(ctx.gmail_record) is None:
            return action_done(request, "error", "Connect Gmail first.", BACK, changed=False)
        try:
            entry = await blocking(ctx.gmail.allow, form.get("label") or "")
        except PayloadToolError as exc:
            return action_done(request, "error", for_owner(exc, "Gmail refused."), BACK)
        except GmailApiError:
            return action_done(request, "error", "Gmail didn’t answer. Try again.", BACK)
        if entry is None:
            return action_done(
                request,
                "error",
                "That isn’t your Inbox or a label you made in Gmail. Gmail’s other labels "
                "(Sent, Starred and the rest) can’t be allowed.",
                BACK,
                changed=False,
            )
        audit_owner("gmail_allow", source=entry.id, name=entry.name)
        return action_done(request, "ok", f"Allowed “{entry.name}” for your assistants.", BACK)

    async def gmail_remove(request: Request, form: dict[str, str]) -> Response:
        if ctx.gmail is None:
            return refused(request, 404, "Gmail is not set up on this server.")
        entry = await blocking(ctx.gmail.remove, form.get("label", ""))
        if entry is None:
            return action_done(request, "ok", "That was not allowed.", BACK, changed=False)
        audit_owner("gmail_remove", source=entry.id, name=entry.name)
        return action_done(
            request, "ok", f"Removed “{entry.name}”. Assistants can no longer read it.", BACK
        )

    return GmailPages(
        start=start,
        disconnect=disconnect,
        gmail_callback=gmail_callback,
        gmail_files=gmail_files,
        gmail_allow=gmail_allow,
        gmail_remove=gmail_remove,
    )

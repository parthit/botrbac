"""Link pages: connecting (Link's OAuth 2.0 with PKCE), disconnecting, and /link, where the
person sets what purchases may cost, approves and cancels them, and pauses them all.

/connect/link and /connect/link/disconnect are routed through pages/connections.py like
every other service; it calls `start` and `disconnect` here. Approving happens in Link:
"Approve" here only opens Link's page, which an assistant is never given.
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
from ..link.client import LinkOAuthError, pkce_pair, scopes_acceptable
from ..link.service import (
    CURRENCIES,
    ISSUED,
    MOST_COUNT,
    LinkSettings,
    LinkSettingsError,
    settings_from_form,
)
from .common import STATE_MAX_AGE
from .kit import FormHandler, Handler, Kit

BACK = "/link"
SERVICES = "/connections#services"
STATE_WORDS = {
    "asking": "Not sent yet",
    "created": "Not sent yet",
    "pending_approval": "Waiting for you",
    "requires_action": "Link needs you",
    "approved": "Approved",
    "denied": "Denied",
    "expired": "Expired",
    "canceled": "Cancelled",
    "failed": "Failed",
    "refused": "Refused",
    "submitted": "Card issued",
    "succeeded": "Paid",
}


@dataclass(frozen=True)
class LinkPages:
    start: Handler
    disconnect: Handler
    link_callback: Handler
    link_page: Handler
    link_limits: FormHandler
    link_pause: FormHandler
    link_approve: FormHandler
    link_cancel: FormHandler


def link_pages(kit: Kit) -> LinkPages:
    ctx = kit.ctx
    serializer = kit.serializer
    refused = kit.refused
    render = kit.render
    flash = kit.flash
    action_done = kit.action_done
    blocking = kit.blocking
    retry_actions = [{"label": "Back to Connections", "href": SERVICES, "primary": True}]

    def problem(request: Request, status: int, message: str, title: str = "") -> Response:
        return render(
            request,
            "error.html",
            status,
            title=title or "Link isn’t connected",
            message=message,
            actions=retry_actions,
        )

    async def start(request: Request) -> Response:
        """Send the signed-in person to Link's consent screen. The state is signed, expires,
        is tied to this browser (nonce) and names the account it is for. The PKCE verifier
        stays in this browser's session; only its hash goes to Link."""
        if await blocking(ctx.link_record) is not None:
            flash(request, "error", "Link is already connected. Disconnect it first.")
            return RedirectResponse(SERVICES, status_code=303)
        nonce = secrets.token_urlsafe(24)
        verifier, challenge = pkce_pair()
        request.session["link_nonce"] = nonce
        request.session["link_verifier"] = verifier
        state = serializer.dumps({"flow": "link", "nonce": nonce, "who": current_actor.get() or ""})
        url = ctx.link.oauth.authorization_url(state, challenge)
        return RedirectResponse(url, status_code=303)

    async def link_callback(request: Request) -> Response:
        if ctx.link is None:
            return render(request, "error.html", 404, message="Unknown connection.")
        params = request.query_params
        nonce = request.session.pop("link_nonce", None)
        verifier = request.session.pop("link_verifier", None)
        request.session.pop("oauth_next", None)
        if params.get("error"):
            return problem(request, 400, "Link didn’t finish connecting. Nothing changed.")
        try:
            data = serializer.loads(params.get("state", ""), max_age=STATE_MAX_AGE)
        except BadSignature:
            data = None
        email = current_actor.get() or ""
        if (
            not isinstance(data, dict)
            or data.get("flow") != "link"
            or not nonce
            or not verifier
            or not email
            or not hmac.compare_digest(str(nonce), str(data.get("nonce", "")))
            or str(data.get("who") or "") != email
        ):
            audit_owner("link_connect", "deny", reason="bad_state")
            return problem(
                request,
                400,
                "That Link connection didn’t start here, or took too long. Try again.",
                "Link connection expired",
            )
        code = params.get("code")
        if not code:
            return problem(request, 400, "Link did not return a code.")
        if await blocking(ctx.link_record) is not None:
            return problem(
                request, 409, "Link was connected meanwhile.", "Link is already connected"
            )
        try:
            tokens = await blocking(ctx.link.oauth.exchange_code, code, verifier)
        except LinkOAuthError as exc:
            return problem(request, 502, f"Connecting Link failed: {exc}.")
        if tokens.extra or not scopes_acceptable(tokens.scopes):
            # Less than Bot RBAC needs, or more than it may hold: ended, never stored.
            await blocking(ctx.link.oauth.revoke, tokens.refresh_token)
            audit_owner("link_connect", "deny", reason="scopes")
            return problem(
                request,
                400,
                "Link gave Bot RBAC different access than it asks for, so the connection was "
                "not kept. Try again, and approve what Link’s screen lists.",
            )

        def keep() -> None:
            # The limits first: without them a connection counts as paused. Limits (and a
            # pause) from an earlier connection stay as the person left them.
            ctx.link.first_settings()
            ctx.vault.set_link(
                tokens.access_token,
                tokens.refresh_token,
                email,
                tokens.expires_at,
                secrets.token_hex(12),
            )

        await blocking(keep)
        audit_owner("link_connect", connection="link")
        flash(request, "ok", "Link is connected. Check the limits.")
        return RedirectResponse(BACK, status_code=303)

    async def disconnect(request: Request) -> Response:
        ended = await blocking(ctx.link.disconnect)
        audit_owner("link_disconnect", connection="link")
        if ended == "unconfirmed":
            flash(
                request,
                "error",
                "Link is disconnected here, but it didn’t confirm that everything ended. Sign "
                "in at app.link.com, cancel open purchases and remove Bot RBAC to be sure.",
            )
        else:
            flash(request, "ok", "Link is disconnected. Assistants can no longer use it.")
        return RedirectResponse(SERVICES, status_code=303)

    async def link_page(request: Request) -> Response:
        if ctx.link is None:
            return render(request, "error.html", 404, message="Page not found.")

        def gather() -> dict[str, Any]:
            connected = ctx.link_record() is not None
            if connected:
                ctx.link.refresh_open()
            return {
                "connected": connected,
                "limits": ctx.link.settings(),
                "purchases": ctx.link.rows(),
            }

        data = await blocking(gather)
        return render(
            request,
            "link.html",
            live=ctx.link.live,
            currencies=[code.upper() for code in CURRENCIES],
            most_count=MOST_COUNT,
            state_words=STATE_WORDS,
            **data,
        )

    async def link_limits(request: Request, form: dict[str, str]) -> Response:
        if ctx.link is None:
            return refused(request, 404, "Link is not set up on this server.")

        def save() -> tuple[LinkSettings, str]:
            # Limits that were lost read as paused, and stay so until the person resumes.
            limits = settings_from_form(form, ctx.link.settings().paused)
            ctx.link.save_settings(limits)
            return limits, ctx.link.held_by()

        try:
            limits, other = await blocking(save)
        except LinkSettingsError as exc:
            return action_done(request, "error", str(exc), BACK, changed=False)
        audit_owner(
            "link_limits",
            each=limits.amount_text(limits.most_each),
            day=limits.amount_text(limits.most_day),
            count=str(limits.count_day),
            currency=limits.currency.upper(),
            shops=str(len(limits.shops)),
        )
        if other:
            new, old = limits.currency.upper(), other.upper()
            text = f"Saved. Buying in {new} starts 24 hours after the last {old} purchase."
            return action_done(request, "ok", text, BACK)
        return action_done(request, "ok", "Saved.", BACK)

    async def link_pause(request: Request, form: dict[str, str]) -> Response:
        if ctx.link is None:
            return refused(request, 404, "Link is not set up on this server.")
        # Anything but a plain "resume" pauses.
        paused = form.get("to") != "resume"
        if not await blocking(ctx.link.pause, paused):
            return action_done(request, "error", "Save your limits first.", BACK, changed=False)
        audit_owner("link_pause" if paused else "link_resume")
        if not paused:
            return action_done(request, "ok", "Purchases are on again.", BACK)
        out = await blocking(ctx.link.cards_out)
        if out:
            cards = "1 card" if out == 1 else f"{out} cards"
            return action_done(
                request,
                "error",
                f"Paused. {cards} already given can still pay. See below.",
                BACK,
            )
        return action_done(request, "ok", "Paused. No assistant can buy anything.", BACK)

    async def link_approve(request: Request, form: dict[str, str]) -> Response:
        """Open Link's own page for one purchase. The approval is given there."""
        if ctx.link is None:
            return refused(request, 404, "Link is not set up on this server.")
        page = await blocking(ctx.link.page_for, form.get("purchase") or "")
        if page is None:
            return action_done(
                request, "error", "That purchase is no longer waiting.", BACK, changed=False
            )
        return RedirectResponse(page, status_code=303)

    async def link_cancel(request: Request, form: dict[str, str]) -> Response:
        if ctx.link is None:
            return refused(request, 404, "Link is not set up on this server.")
        purchase = await blocking(ctx.link.find, form.get("purchase") or "")
        if purchase is None or purchase.over:
            return action_done(request, "ok", "That purchase is over.", BACK, changed=False)
        confirmed = await blocking(ctx.link.stop, purchase)
        audit_owner("link_cancel", name=purchase.shop, amount=purchase.total)
        now = None if confirmed else await blocking(ctx.link.find, purchase.id)
        if now is not None and now.state == ISSUED:
            return action_done(
                request,
                "error",
                f"Stopped here, but Link can’t take the card back. It can still pay {now.total}.",
                BACK,
            )
        if not confirmed:
            return action_done(
                request,
                "error",
                "Stopped here, but Link didn’t confirm. Cancel it at app.link.com too.",
                BACK,
            )
        return action_done(request, "ok", f"Cancelled {purchase.shop}, {purchase.total}.", BACK)

    return LinkPages(
        start=start,
        disconnect=disconnect,
        link_callback=link_callback,
        link_page=link_page,
        link_limits=link_limits,
        link_pause=link_pause,
        link_approve=link_approve,
        link_cancel=link_cancel,
    )

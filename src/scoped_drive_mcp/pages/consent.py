"""MCP OAuth consent pages: /oauth/authorize (the screen and the decision) and
/oauth/continue.
"""

import hmac
import html
import logging
import secrets
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from ..audit import audit_owner
from ..auth import current_actor
from ..mcp_oauth import (
    APP_ROLES,
    DEFAULT_APP_ROLE,
    SCOPE,
    UNKNOWN_CLIENT,
    AuthorizeError,
    QueryMapping,
)
from ..policy import FEATURES, chosen_features, feature_default, switches_off
from .kit import FormHandler, Handler, Kit

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ConsentPages:
    """What dashboard.py needs from this module: the handlers it routes to, and
    the helpers other page modules call."""

    oauth_authorize: Handler
    oauth_decide: FormHandler
    oauth_continue: Handler


def consent_pages(kit: Kit) -> ConsentPages:
    ctx = kit.ctx
    signed_in_user = kit.signed_in_user
    remember_pending = kit.remember_pending
    connect_redirect = kit.connect_redirect
    render = kit.render
    blocking = kit.blocking

    # ---- MCP OAuth consent (Grok Bot / other remote clients) ------------

    def _oauth_error(request: Request, exc: AuthorizeError, *, from_form: bool = False) -> Response:
        if exc.redirect_uri and ctx.mcp_oauth is not None:
            try:
                target = ctx.mcp_oauth.error_redirect(exc)
            except AuthorizeError:
                target = None
            if target is not None:
                # A form POST's redirect chain is checked against form-action. Stay on
                # this origin and let the next page navigate to the client.
                if from_form:
                    return _parked_redirect(request, target)
                return RedirectResponse(target, status_code=303)
        status = 403 if exc.error == "access_denied" else 400
        if exc.description == UNKNOWN_CLIENT:
            return render(
                request,
                "error.html",
                status,
                title="This assistant needs to be added again",
                message=exc.description,
                actions=[
                    {"href": "/docs/connect", "label": "How to add an assistant", "primary": True},
                    {"href": "/", "label": "Back to home"},
                ],
            )
        return render(request, "error.html", status, message=exc.description)

    def _parked_redirect(request: Request, url: str) -> Response:
        assert ctx.mcp_oauth is not None
        try:
            ticket = ctx.mcp_oauth.park_completion(url, str(request.session.get("owner") or ""))
        except AuthorizeError as exc:
            return render(request, "error.html", 400, message=exc.description)
        return RedirectResponse("/oauth/continue?" + urlencode({"ticket": ticket}), status_code=303)

    def _completion_page(url: str) -> HTMLResponse:
        safe = html.escape(url, quote=True)
        body = (
            "<!doctype html><html><head><meta charset=utf-8>"
            f'<meta http-equiv="refresh" content="0;url={safe}">'
            "<title>Returning to the app</title></head><body>"
            "<p>Returning to the assistant.</p>"
            f'<p><a href="{safe}">Continue</a></p>'
            "</body></html>"
        )
        return HTMLResponse(body)

    async def oauth_authorize(request: Request) -> Response:
        if ctx.mcp_oauth is None:
            return render(request, "error.html", 404, message="OAuth is not configured.")
        try:
            pending = ctx.mcp_oauth.parse_authorize(request.query_params)
        except AuthorizeError as exc:
            return _oauth_error(request, exc)
        signed_in = await signed_in_user(request)
        owner = request.session.get("owner")
        if isinstance(owner, str) and owner and not kit.settings.sign_in_allowed(owner):
            return render(
                request,
                "error.html",
                403,
                message="This Google account is not allowed to connect assistants.",
            )
        if not signed_in:
            # Also a browser whose session ran out: signing in again brings it back here
            # with what the app asked for.
            target = request.url.path
            if request.url.query:
                target += "?" + request.url.query
            return RedirectResponse(f"/login?{urlencode({'next': target})}", status_code=303)
        reset = current_actor.set(signed_in)
        try:
            if not await blocking(ctx.drive_connected):
                # An assistant can only be allowed once there is something to reach.
                return connect_redirect(request)
            # The form carries this id back, so Allow only ever approves the request this
            # page describes. A second authorize request in another tab replaces it.
            # Signing in through a named role's address: say so, and refuse a role this
            # person does not have instead of approving a connection that reaches nothing.
            role_slug = ctx.mcp_oauth.bound_role(pending.resource)
            agent_role = None
            if role_slug:
                if ctx.agent_roles is not None:
                    agent_role = await blocking(ctx.agent_roles.get, role_slug)
                if agent_role is None:
                    return render(
                        request,
                        "error.html",
                        404,
                        message=f"You have no file list named “{role_slug}”. Make it in "
                        "Connections, under File lists, then connect again.",
                    )
            # Every extra starts unticked unless it only reads what someone already shares
            # with this person: least access by default. Messaging the person's other
            # assistants is a deliberate choice (it can carry what one assistant read to
            # another), so it starts off and can be ticked here or later in Connections.
            # Shared with me starts ticked only when someone paired already shares with them.
            mailbox_default = shared_default = False
            if agent_role is None and ctx.shared_with_me is not None:
                try:
                    shared_default = bool(await blocking(ctx.shared_with_me.overview, signed_in))
                except Exception:
                    # Only the box's starting state depends on this: leave it unticked.
                    logger.exception("shared with me lookup failed on the consent page")
                    shared_default = False
            # X starts unticked like Gmail, Keys and the Vault, also when it is connected:
            # each app gets it only by choice. This is a new connection's starting point;
            # what an existing one was given is stored on its grant and stays.
            x_on = ctx.twitter is not None and agent_role is None
            x_write_on = x_on and (ctx.twitter_post or ctx.twitter_engage)
            # Gmail always starts unticked: reading mail is a deliberate choice per app.
            gmail_on = agent_role is None and await blocking(ctx.gmail_offered)
            keys_on = agent_role is None and ctx.keys is not None
            # The Vault always starts unticked too: stored secrets are chosen per app.
            vault_on = agent_role is None and ctx.item_vault is not None
            consent_id = secrets.token_urlsafe(16)
            request.session["mcp_auth"] = {**pending.to_dict(), "consent_id": consent_id}
            await remember_pending(request)
            return_host = urlsplit(pending.redirect_uri).hostname or pending.redirect_uri
            here = request.url.path + ("?" + request.url.query if request.url.query else "")
            return render(
                request,
                "consent.html",
                focused=True,
                client_name=pending.client_name,
                # Named by where the approval goes, which the allow list vouches for, not
                # by the name the app chose for itself.
                platform=ctx.mcp_oauth.platform(pending.redirect_uri),
                scope=SCOPE,
                requested_scope=pending.requested_scope,
                return_host=return_host,
                consent_id=consent_id,
                switch_next=here,
                agent_role=agent_role,
                # Nothing allowed yet: the page says so, or the person goes back to the
                # assistant and finds it can open nothing.
                list_empty=agent_role is None and await blocking(ctx.nothing_allowed),
                role_shared=(
                    len(await blocking(ctx.agent_roles.shared))
                    if agent_role is not None and ctx.agent_roles is not None
                    else 0
                ),
                role_mailbox=bool(
                    agent_role is not None and agent_role.mailbox and ctx.mailbox is not None
                ),
                mailbox_on=ctx.mailbox is not None and agent_role is None,
                shared_on=ctx.shared_with_me is not None and agent_role is None,
                mailbox_default=mailbox_default,
                shared_default=shared_default,
                x_on=x_on,
                x_write_on=x_write_on,
                gmail_on=gmail_on,
                keys_on=keys_on,
                vault_on=vault_on,
                features_shown=",".join(
                    name
                    for name, shown in (
                        ("mailbox", ctx.mailbox is not None and agent_role is None),
                        ("shared", ctx.shared_with_me is not None and agent_role is None),
                        ("x", x_on),
                        ("x_write", x_write_on),
                        ("gmail", gmail_on),
                        ("gmail_drafts", gmail_on),
                        ("keys", keys_on),
                        ("vault", vault_on),
                        ("vault_save", vault_on),
                    )
                    if shown
                ),
            )
        finally:
            current_actor.reset(reset)

    async def oauth_decide(request: Request, form: dict[str, str]) -> Response:
        if ctx.mcp_oauth is None:
            return render(request, "error.html", 404, message="OAuth is not configured.")
        decision = form.get("decision")
        if decision not in ("allow", "deny"):
            return render(request, "error.html", 400, message="Choose Allow or Deny.")
        raw = request.session.get("mcp_auth")
        if not isinstance(raw, dict):
            return render(
                request,
                "error.html",
                400,
                message="This approval expired. Start the connection again from the assistant.",
            )
        expected = str(raw.get("consent_id") or "")
        if not expected or not hmac.compare_digest(
            expected.encode(), str(form.get("consent_id") or "").encode()
        ):
            # The newer request stays pending: its own page can still be answered.
            return render(
                request,
                "error.html",
                400,
                message=(
                    "A newer connection request replaced this page, so nothing was approved. "
                    "Use the newest page, or start the connection again from the assistant."
                ),
            )
        try:
            pending = ctx.mcp_oauth.parse_authorize(QueryMapping(raw))
        except AuthorizeError as exc:
            request.session.pop("mcp_auth", None)
            return _oauth_error(request, exc, from_form=True)
        request.session.pop("mcp_auth", None)
        try:
            if decision == "deny":
                audit_owner("oauth_deny", client=pending.client_name)
                target = ctx.mcp_oauth.deny(pending)
            else:
                role = form.get("role") or DEFAULT_APP_ROLE
                if role not in APP_ROLES:
                    raise AuthorizeError("invalid_request", "Choose what this assistant may do.")
                # An unticked box is absent from the form: that part is off for this app.
                # Only a page that showed the boxes says so (features_shown); a page loaded
                # before they existed leaves every part on, as it promised.
                features = chosen_features(form, {n: feature_default(n) for n in FEATURES})
                audit_owner(
                    "oauth_approve",
                    client=pending.client_name,
                    role=role,
                    off=switches_off(features),
                )
                target = ctx.mcp_oauth.approve(
                    str(request.session.get("owner")), pending, role, features
                )
        except AuthorizeError as exc:
            return _oauth_error(request, exc, from_form=True)
        return _parked_redirect(request, target)

    async def oauth_continue(request: Request) -> Response:
        if ctx.mcp_oauth is None:
            return render(request, "error.html", 404, message="OAuth is not configured.")
        url = ctx.mcp_oauth.take_completion(
            request.query_params.get("ticket") or "", str(request.session.get("owner") or "")
        )
        if url is None:
            return render(
                request,
                "error.html",
                400,
                message="This return link expired. Start the connection again from the assistant.",
            )
        return _completion_page(url)

    return ConsentPages(
        oauth_authorize=oauth_authorize,
        oauth_decide=oauth_decide,
        oauth_continue=oauth_continue,
    )

"""Outlook pages: connecting (Microsoft's OAuth with Outlook's own app registration),
disconnecting, and Files → Outlook and Files → Outlook Calendar, where the person allows the
mail folders and calendars assistants may use.

`outlook_pages(kit, key)` makes the pages of one of the two connections. /connect/<key> and
/connect/<key>/disconnect are routed through pages/connections.py like every other service;
it calls `start` and `disconnect` here.

Connect asks to read only. "Let assistants write drafts" (or "add events") runs the same flow
and asks for the wider permission (`write` in the signed state); "Stop" runs it again without,
and the stored connection can then only read.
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
from ..onedrive.client import OneDriveOAuthError
from ..outlook.account import OutlookConnection
from ..outlook.client import OutlookApiError
from ..policy import PayloadToolError
from .common import STATE_MAX_AGE, beside, for_owner
from .kit import FormHandler, Handler, Kit

SERVICES = "/connections#services"


@dataclass(frozen=True)
class OutlookPages:
    start: Any
    disconnect: Handler
    callback: Handler
    files: Handler
    allow: FormHandler
    remove: FormHandler


@dataclass(frozen=True)
class Words:
    """What differs between the two in what the pages say."""

    thing: str
    things: str
    writes: str
    write_switch: str
    refused: str


WORDS = {
    "outlook": Words(
        "folder",
        "folders",
        "write drafts for you to send",
        "Outlook drafts",
        "That isn’t your Inbox or a folder you made. Outlook’s other folders (Sent Items, "
        "Archive and the rest) can’t be allowed.",
    ),
    "outlook_calendar": Words(
        "calendar",
        "calendars",
        "add events",
        "Add Outlook events",
        "That isn’t one of your calendars. Reload the page and try again.",
    ),
}


def outlook_pages(kit: Kit, key: str) -> OutlookPages:
    ctx = kit.ctx
    serializer = kit.serializer
    render = kit.render
    flash = kit.flash
    action_done = kit.action_done
    blocking = kit.blocking
    words = WORDS[key]
    name = {"outlook": "Outlook", "outlook_calendar": "Outlook Calendar"}[key]
    back = f"/files?tab={key}"
    nonce_key = f"{key}_nonce"
    retry_actions = [{"label": "Back to Connections", "href": SERVICES, "primary": True}]

    def service() -> OutlookConnection | None:
        found: OutlookConnection | None = getattr(ctx, key)
        return found

    def failed(request: Request, status: int, title: str, message: str) -> Response:
        return render(
            request, "error.html", status, title=title, message=message, actions=retry_actions
        )

    async def start(request: Request, write: bool = False) -> Response:
        """Send the signed-in person to Microsoft's consent screen. The state is signed,
        expires, is tied to this browser (nonce) and names the account it is for."""
        outlook = service()
        if outlook is None or outlook.oauth is None:
            return render(request, "error.html", 404, message="Unknown connection.")
        nonce = secrets.token_urlsafe(24)
        request.session[nonce_key] = nonce
        who = current_actor.get() or ""
        state = serializer.dumps({"flow": key, "nonce": nonce, "who": who, "write": bool(write)})
        scopes = outlook.kind.write_scopes if write else outlook.kind.read_scopes
        return RedirectResponse(outlook.oauth.authorization_url(state, scopes), status_code=303)

    def from_microsoft(request: Request, error: str) -> Response:
        """Microsoft came back with an error instead of a code."""
        # error_description is Microsoft's text; only its AADSTS code is looked at.
        said = request.query_params.get("error_description") or ""
        audit_owner(f"{key}_connect", "deny", reason=error[:40])
        if error in ("consent_required", "admin_consent_required") or any(
            code in said for code in ("AADSTS65001", "AADSTS90094", "AADSTS90095")
        ):
            return failed(
                request,
                400,
                "Your organization has to approve Bot RBAC",
                "Your school or work account doesn’t let you connect apps like Bot RBAC "
                "yourself. Ask your IT administrator to approve Bot RBAC for your organization, "
                "then try again. Nothing changed.",
            )
        if error == "access_denied":
            return failed(
                request,
                400,
                f"You didn’t connect {name}",
                "You cancelled on Microsoft’s screen, so nothing changed.",
            )
        return failed(
            request,
            400,
            f"{name} isn’t connected",
            "Microsoft didn’t finish connecting. Nothing changed.",
        )

    async def callback(request: Request) -> Response:
        outlook = service()
        if outlook is None or outlook.oauth is None:
            return render(request, "error.html", 404, message="Unknown connection.")
        params = request.query_params
        nonce = request.session.pop(nonce_key, None)
        request.session.pop("oauth_next", None)
        if params.get("error"):
            return from_microsoft(request, str(params.get("error")))
        try:
            data = serializer.loads(params.get("state", ""), max_age=STATE_MAX_AGE)
        except BadSignature:
            data = None
        email = current_actor.get() or ""
        if (
            not isinstance(data, dict)
            or data.get("flow") != key
            or not nonce
            or not hmac.compare_digest(str(nonce), str(data.get("nonce", "")))
            or str(data.get("who") or "") != email
        ):
            audit_owner(f"{key}_connect", "deny", reason="bad_state")
            return failed(
                request,
                400,
                f"{name} connection expired",
                f"That {name} connection didn’t start here, or took too long. Try again.",
            )
        code = params.get("code")
        if not code:
            return render(request, "error.html", 400, message="Microsoft did not return a code.")
        write = data.get("write") is True
        kind = outlook.kind
        try:
            tokens = await blocking(
                outlook.oauth.exchange_code, code, kind.write_scopes if write else kind.read_scopes
            )
        except OneDriveOAuthError as exc:
            return failed(
                request, 502, f"{name} isn’t connected", f"Connecting {name} failed: {exc}."
            )
        if not outlook.acceptable(tokens.scopes):
            # Not stored. Microsoft has no revoke for this kind of app; the token ends within
            # the hour and is never used.
            audit_owner(f"{key}_connect", "deny", reason="scopes")
            return failed(
                request,
                400,
                f"{name} isn’t connected",
                "Microsoft gave Bot RBAC different access than it asks for, so the connection "
                "was not kept. Try again, and keep every permission ticked.",
            )
        try:
            account = await blocking(outlook.account_for, tokens.access_token)
        except PayloadToolError as exc:
            return failed(request, 502, f"{name} isn’t connected", for_owner(exc, "Try again."))
        except OutlookApiError as exc:
            blocked = exc.status in (401, 403)
            return failed(
                request,
                502,
                f"{name} isn’t connected",
                "Microsoft refused Bot RBAC access to this account. A school or work account may "
                "block it; ask its IT administrator."
                if blocked
                else "Microsoft didn’t answer. Try again in a minute.",
            )
        if not tokens.refresh_token:
            return failed(
                request,
                502,
                f"{name} isn’t connected",
                "Microsoft didn’t give a lasting connection. Try again.",
            )
        previous = await blocking(ctx.vault.outlook, key)
        if previous is None or previous.get("account_id") != account.id:
            # The list is kept only when the same Microsoft account reconnects.
            await blocking(outlook.clear)
        scopes = outlook.kept_scopes(tokens.scopes, write)
        await blocking(
            lambda: ctx.vault.set_outlook(
                key,
                tokens.access_token,
                tokens.refresh_token,
                email,
                tokens.expires_at,
                account.id,
                account.address,
                scopes,
            )
        )
        writes = kind.write_scope in scopes.split()
        audit_owner(f"{key}_connect", connection=key, write="on" if writes else "off")
        if write and not writes:
            flash(
                request,
                "error",
                f"{name} is connected, to read only: Microsoft didn’t give Bot RBAC the wider "
                f"permission, so assistants can’t {words.writes}.",
            )
        elif writes:
            flash(
                request,
                "ok",
                f"{name} is connected, and assistants may {words.writes}. Turn "
                f"{words.write_switch} on for each assistant that should, under Connections.",
            )
        else:
            flash(
                request,
                "ok",
                f"{name} is connected. Now allow the {words.things} your assistants may read, "
                f"and turn {name} on for each assistant under Connections.",
            )
        return RedirectResponse(back, status_code=303)

    async def disconnect(request: Request) -> Response:
        outlook = service()
        await blocking(ctx.vault.clear_outlook, key)
        if outlook is not None:
            await blocking(outlook.clear)
        audit_owner(f"{key}_disconnect", connection=key)
        flash(
            request,
            "ok",
            f"{name} is disconnected. Assistants can no longer reach it. To remove Bot RBAC’s "
            "permission at Microsoft too, open account.live.com/consent/Manage (personal "
            "account) or myapps.microsoft.com (work or school account). That ends both Outlook "
            "and Outlook Calendar.",
        )
        return RedirectResponse(SERVICES, status_code=303)

    async def files(request: Request) -> Response:
        """The allowed folders or calendars, and those that can be allowed."""
        outlook = service()
        if outlook is None:
            return render(request, "error.html", 404, message="Unknown connection.")

        def gather() -> dict[str, Any]:
            listed = beside(outlook.allowlist.entries)
            try:
                record = ctx.outlook_record(key)
                out: dict[str, Any] = {
                    "connected": record is not None,
                    "writes": record is not None and outlook.can_write(record),
                    "account": (record or {}).get("account") or "",
                    "choices": [],
                    "service_error": None,
                    "ended": False,
                }
                if record is not None:
                    try:
                        out["choices"] = outlook.choices(allowed_ids=lambda: set(listed.result()))
                    except PayloadToolError as exc:
                        out["service_error"] = for_owner(exc, "Microsoft refused.")
                        out["ended"] = exc.payload.get("error") == f"{key}_reconnect"
                    except OutlookApiError:
                        out["service_error"] = (
                            f"Outlook didn’t list your {words.things}. Reload the page in a minute."
                        )
            finally:
                wait([listed])
            out["allowed"] = sorted(listed.result().values(), key=lambda e: e.name.lower())
            return out

        data = await blocking(gather)
        return render(request, "outlook.html", next=back, key=key, name=name, words=words, **data)

    async def allow(request: Request, form: dict[str, str]) -> Response:
        outlook = service()
        if outlook is None:
            return kit.refused(request, 404, "Outlook is not set up on this server.")
        if await blocking(ctx.outlook_record, key) is None:
            return action_done(request, "error", f"Connect {name} first.", back, changed=False)
        try:
            entry = await blocking(outlook.allow, form.get("item") or "")
        except PayloadToolError as exc:
            return action_done(request, "error", for_owner(exc, "Microsoft refused."), back)
        except OutlookApiError:
            return action_done(request, "error", "Outlook didn’t answer. Try again.", back)
        if entry is None:
            return action_done(request, "error", words.refused, back, changed=False)
        audit_owner(f"{key}_allow", source=entry.id, name=entry.name)
        return action_done(request, "ok", f"Allowed “{entry.name}” for your assistants.", back)

    async def remove(request: Request, form: dict[str, str]) -> Response:
        outlook = service()
        if outlook is None:
            return kit.refused(request, 404, "Outlook is not set up on this server.")
        entry = await blocking(outlook.remove, form.get("item") or "")
        if entry is None:
            return action_done(request, "ok", "That was not allowed.", back, changed=False)
        audit_owner(f"{key}_remove", source=entry.id, name=entry.name)
        return action_done(
            request, "ok", f"Removed “{entry.name}”. Assistants can no longer read it.", back
        )

    return OutlookPages(start, disconnect, callback, files, allow, remove)

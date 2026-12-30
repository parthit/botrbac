"""Google Calendar pages: connecting (Google's OAuth with an OAuth client of its own),
disconnecting, and Files, Google Calendar, where the person allows calendars.

/connect/google_calendar and its /disconnect are routed through pages/connections.py like
every other service; it calls `start` and `disconnect` here.

Connect Google Calendar asks to read only. "Let assistants add events" runs the same flow and
also asks for Google's scope for events in calendars the person owns (`events` in the signed
state); "Stop adding events" runs it again without, which leaves a token that can only read.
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
from ..gmail.client import GmailOAuthError, normalize_scopes
from ..google_calendar.client import CalendarApiError, can_add_events, scopes_acceptable
from ..policy import PayloadToolError
from .common import STATE_MAX_AGE, beside, for_owner
from .kit import FormHandler, Handler, Kit

BACK = "/files?tab=google_calendar"
SERVICES = "/connections#services"


@dataclass(frozen=True)
class CalendarPages:
    start: Handler
    disconnect: Handler
    callback: Handler
    files: Handler
    allow: FormHandler
    remove: FormHandler


def calendar_pages(kit: Kit) -> CalendarPages:
    ctx = kit.ctx
    serializer = kit.serializer
    refused = kit.refused
    render = kit.render
    flash = kit.flash
    action_done = kit.action_done
    blocking = kit.blocking

    retry_actions = [{"label": "Back to Connections", "href": SERVICES, "primary": True}]

    async def start(request: Request, events: bool = False) -> Response:
        """Send the signed-in person to Google's consent screen, to read events
        and, with `events`, to add them too. The state is signed, expires, is tied to
        this browser (nonce) and names the account it is for."""
        if ctx.google_calendar is None:
            return render(request, "error.html", 404, message="Unknown connection.")
        email = current_actor.get() or ""
        nonce = secrets.token_urlsafe(24)
        request.session["google_calendar_nonce"] = nonce
        state = serializer.dumps(
            {"flow": "google_calendar", "nonce": nonce, "who": email, "events": bool(events)}
        )
        url = ctx.google_calendar.oauth.authorization_url(state, email, events=bool(events))
        return RedirectResponse(url, status_code=303)

    async def end_tokens(access: str, refresh: str | None) -> None:
        # Revoking either ends the whole grant at Google; both, to be sure.
        await blocking(ctx.google_calendar.oauth.revoke, access)
        if refresh:
            await blocking(ctx.google_calendar.oauth.revoke, refresh)

    async def callback(request: Request) -> Response:
        if ctx.google_calendar is None:
            return render(request, "error.html", 404, message="Unknown connection.")
        params = request.query_params
        nonce = request.session.pop("google_calendar_nonce", None)
        request.session.pop("oauth_next", None)
        if params.get("error"):
            error = params.get("error")
            if error == "access_denied":
                title, message = (
                    "You didn’t connect Google Calendar",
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
                        "read calendars. Nothing changed. Only your admin can allow it."
                    ),
                )
            else:
                title, message = (
                    "Google Calendar isn’t connected",
                    ("Google didn’t finish connecting. Nothing changed."),
                )
            audit_owner("google_calendar_connect", "deny", reason=str(error)[:40])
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
            or data.get("flow") != "google_calendar"
            or not nonce
            or not hmac.compare_digest(str(nonce), str(data.get("nonce", "")))
            or str(data.get("who") or "") != email
        ):
            audit_owner("google_calendar_connect", "deny", reason="bad_state")
            return render(
                request,
                "error.html",
                400,
                title="Google Calendar connection expired",
                message=(
                    "That Google Calendar connection didn’t start here, or took too long. Try "
                    "again."
                ),
                actions=retry_actions,
            )
        code = params.get("code")
        if not code:
            return render(request, "error.html", 400, message="Google did not return a code.")
        try:
            tokens = await blocking(ctx.google_calendar.oauth.exchange_code, code)
        except GmailOAuthError as exc:
            return render(
                request,
                "error.html",
                502,
                title="Google Calendar isn’t connected",
                message=f"Connecting Google Calendar failed: {exc}.",
                actions=retry_actions,
            )
        granted = normalize_scopes(tokens.scopes)
        if not scopes_acceptable(granted):
            # Missing one of the two reading scopes (unticked on Google's screen), or carrying
            # more than Bot RBAC asks for: not stored, and ended at Google.
            await end_tokens(tokens.access_token, tokens.refresh_token)
            audit_owner("google_calendar_connect", "deny", reason="scopes")
            return render(
                request,
                "error.html",
                400,
                title="Google Calendar isn’t connected",
                message=(
                    "Google gave Bot RBAC different access than it asks for, so the "
                    "connection was not kept. Try again, and tick every box on Google’s "
                    "screen."
                ),
                actions=retry_actions,
            )
        try:
            address = await blocking(ctx.google_calendar.address_for, tokens.access_token)
        except (CalendarApiError, PayloadToolError):
            await end_tokens(tokens.access_token, tokens.refresh_token)
            return render(
                request,
                "error.html",
                502,
                title="Google Calendar isn’t connected",
                message=("Google didn’t say whose calendars these are. Try again in a minute."),
                actions=retry_actions,
            )
        if address.lower() != email.lower():
            # Only the signed-in person's own calendars: never someone else's.
            await end_tokens(tokens.access_token, tokens.refresh_token)
            audit_owner("google_calendar_connect", "deny", reason="other_account")
            return render(
                request,
                "error.html",
                400,
                title="That’s a different Google account",
                message=(
                    f"You chose {address} on Google’s screen, but you’re signed in here as "
                    f"{email}. Bot RBAC connects only your own calendars. Try again and choose "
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
                title="Google Calendar isn’t connected",
                message="Google didn’t give a lasting connection. Try again.",
                actions=retry_actions,
            )
        await blocking(
            lambda: ctx.vault.set_google_calendar(
                tokens.access_token,
                tokens.refresh_token,
                email,
                tokens.expires_at,
                " ".join(sorted(granted)),
            )
        )
        events = can_add_events(granted)
        audit_owner(
            "google_calendar_connect",
            connection="google_calendar",
            events="on" if events else "off",
        )
        if data.get("events") and not events:
            flash(
                request,
                "error",
                "Google Calendar is connected, to read only: Google didn’t give Bot RBAC "
                "permission to add events. To allow it, choose Let assistants add events again "
                "and tick every box on Google’s screen.",
            )
        elif events:
            flash(
                request,
                "ok",
                "Google Calendar is connected, and assistants may add events. Turn Add calendar "
                "events on for each assistant that should, under Connections.",
            )
        else:
            flash(
                request,
                "ok",
                "Google Calendar is connected. Now allow the calendars your assistants may read, "
                "and turn Google Calendar on for each assistant under Connections.",
            )
        return RedirectResponse(BACK, status_code=303)

    async def disconnect(request: Request) -> Response:
        record = await blocking(ctx.google_calendar_record)
        await blocking(ctx.vault.clear_google_calendar)
        await blocking(ctx.google_calendar.clear)
        confirmed = True
        if record and ctx.google_calendar.oauth is not None:
            for key in ("r", "t"):
                if record.get(key):
                    ok = await blocking(ctx.google_calendar.oauth.revoke, record[key])
                    confirmed = ok and confirmed
                    if ok:
                        # One revoke ends the whole grant.
                        break
        audit_owner("google_calendar_disconnect", connection="google_calendar")
        if confirmed:
            flash(
                request,
                "ok",
                "Google Calendar is disconnected. Assistants can no longer reach it.",
            )
        else:
            flash(
                request,
                "error",
                "Google Calendar is disconnected here, but Google didn’t confirm it ended the "
                "connection. Open myaccount.google.com/connections and remove Bot RBAC to "
                "be sure.",
            )
        return RedirectResponse(SERVICES, status_code=303)

    async def files(request: Request) -> Response:
        """Files, Google Calendar: the allowed calendars, and all the person has."""

        def gather() -> dict[str, Any]:
            listed = beside(ctx.google_calendar.allowlist.entries)
            try:
                record = ctx.google_calendar_record()
                out: dict[str, Any] = {
                    "calendar_connected": record is not None,
                    "calendar_events": record is not None
                    and can_add_events(normalize_scopes(record.get("scp"))),
                    "account": (record or {}).get("email") or "",
                    "own_calendars": [],
                    "calendar_error": None,
                    "ended": False,
                }
                if record is not None:
                    try:
                        out["own_calendars"] = ctx.google_calendar.own_calendars()
                    except PayloadToolError as exc:
                        out["calendar_error"] = for_owner(exc, "Google refused.")
                        out["ended"] = exc.payload.get("error") == "google_calendar_reconnect"
                    except CalendarApiError:
                        out["calendar_error"] = (
                            "Google didn’t list your calendars. Reload the page in a minute. If it "
                            "keeps happening, the Google Calendar API may be off in this "
                            "deployment’s Google Cloud project."
                        )
            finally:
                wait([listed])
            allowed = listed.result()
            out["allowed"] = sorted(allowed.values(), key=lambda e: e.name.lower())
            for row in out["own_calendars"]:
                row["allowed"] = row["id"] in allowed
            return out

        data = await blocking(gather)
        return render(request, "google_calendar.html", next=BACK, **data)

    async def allow(request: Request, form: dict[str, str]) -> Response:
        if ctx.google_calendar is None:
            return refused(request, 404, "Google Calendar is not set up on this server.")
        if await blocking(ctx.google_calendar_record) is None:
            return action_done(
                request, "error", "Connect Google Calendar first.", BACK, changed=False
            )
        try:
            entry = await blocking(ctx.google_calendar.allow, form.get("calendar") or "")
        except PayloadToolError as exc:
            return action_done(request, "error", for_owner(exc, "Google Calendar refused."), BACK)
        except CalendarApiError:
            return action_done(request, "error", "Google Calendar didn’t answer. Try again.", BACK)
        if entry is None:
            return action_done(
                request,
                "error",
                "That isn’t one of the calendars in your Google Calendar.",
                BACK,
                changed=False,
            )
        audit_owner("google_calendar_allow", source=entry.id, name=entry.name)
        return action_done(request, "ok", f"Allowed “{entry.name}” for your assistants.", BACK)

    async def remove(request: Request, form: dict[str, str]) -> Response:
        if ctx.google_calendar is None:
            return refused(request, 404, "Google Calendar is not set up on this server.")
        entry = await blocking(ctx.google_calendar.remove, form.get("calendar", ""))
        if entry is None:
            return action_done(request, "ok", "That was not allowed.", BACK, changed=False)
        audit_owner("google_calendar_remove", source=entry.id, name=entry.name)
        return action_done(
            request, "ok", f"Removed “{entry.name}”. Assistants can no longer read it.", BACK
        )

    return CalendarPages(
        start=start,
        disconnect=disconnect,
        callback=callback,
        files=files,
        allow=allow,
        remove=remove,
    )

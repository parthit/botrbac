"""Settings → Notifications: turning browser push on and off (see webpush.py)."""

import json
from dataclasses import dataclass

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ..audit import audit_owner
from ..webpush import MAX_ENDPOINT, PushError, Subscription
from .kit import FormHandler, Kit

# A browser's PushSubscription.toJSON(): an address and two short keys.
MAX_SUBSCRIPTION_JSON = MAX_ENDPOINT + 512


@dataclass(frozen=True)
class PushPages:
    push_subscribe: FormHandler
    push_unsubscribe: FormHandler


def push_pages(kit: Kit) -> PushPages:
    ctx = kit.ctx
    blocking = kit.blocking

    def refused(message: str, status: int = 400) -> Response:
        return JSONResponse({"error": message}, status_code=status)

    async def push_subscribe(request: Request, form: dict[str, str]) -> Response:
        if ctx.pusher is None:
            return refused("Notifications are not set up on this server.", 404)
        email = str(request.session.get("owner") or "")
        raw = form.get("subscription") or ""
        if len(raw) > MAX_SUBSCRIPTION_JSON:
            return refused("Not a push subscription.")
        try:
            sub = Subscription.parse(json.loads(raw))
        except (PushError, ValueError) as exc:
            message = str(exc) if isinstance(exc, PushError) else "Not a push subscription."
            return refused(message)
        try:
            await blocking(ctx.pusher.subscriptions(email).add, sub)
        except PushError as exc:
            return refused(str(exc), 409)
        audit_owner("push_subscribe", "allow", browser=sub.id)
        return JSONResponse({"ok": True, "id": sub.id})

    async def push_unsubscribe(request: Request, form: dict[str, str]) -> Response:
        if ctx.pusher is None:
            return refused("Notifications are not set up on this server.", 404)
        email = str(request.session.get("owner") or "")
        endpoint = form.get("endpoint") or ""
        if not endpoint or len(endpoint) > MAX_ENDPOINT:
            return refused("Not a push address.")
        await blocking(ctx.pusher.subscriptions(email).remove, endpoint)
        audit_owner("push_unsubscribe", "allow")
        return JSONResponse({"ok": True})

    return PushPages(push_subscribe=push_subscribe, push_unsubscribe=push_unsubscribe)

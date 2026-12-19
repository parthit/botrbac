"""Keys pages: where a person saves an API key and the base URL it is for, sets what it
may be used for, decides the endpoints an assistant asked for, and reads what assistants
found and wrote down. Offered only when the deployment turned Keys on (KEYS_ENABLED).

A key's value is typed here once and never shown again, on any page.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from ..apikeys import shape
from ..apikeys.service import ACTIVE, ALL, BLOCKED, PENDING, READ
from ..audit import audit_owner
from .kit import FormHandler, Handler, Kit

BACK = "/keys"
OFF = "Keys aren’t turned on for this server."


def _iso(epoch: int) -> str:
    """A stored time (seconds) as the text the `when` filter reads; "" for none."""
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="seconds") if epoch else ""


@dataclass(frozen=True)
class KeysPages:
    keys_page: Handler
    key_page: Handler
    keys_add: FormHandler
    key_limits: FormHandler
    key_lock: FormHandler
    key_endpoint: FormHandler
    key_note_remove: FormHandler
    key_remove: FormHandler


def keys_pages(kit: Kit) -> KeysPages:
    ctx = kit.ctx
    refused = kit.refused
    render = kit.render
    action_done = kit.action_done
    blocking = kit.blocking

    def key_url(key_id: str) -> str:
        return f"{BACK}/{key_id}"

    async def keys_page(request: Request) -> Response:
        """Every saved key with what it may be used for, and the form that adds one."""
        if ctx.keys is None:
            return render(request, "error.html", 404, message=OFF)

        def gather() -> list[dict[str, Any]]:
            now = ctx.keys.clock()
            rows = []
            for key in ctx.keys.saved():
                endpoints = ctx.keys.endpoints(key.id)
                rows.append(
                    {
                        "key": key,
                        "closed": key.closed(now),
                        "calls_today": ctx.keys.calls_today(key.id),
                        "found": sum(1 for e in endpoints if e.status == ACTIVE),
                        "waiting": sum(1 for e in endpoints if e.status == PENDING),
                    }
                )
            return rows

        return render(
            request,
            "keys.html",
            rows=await blocking(gather),
            auth_choices=shape.AUTH_CHOICES,
            default_cap=ctx.keys.default_daily_cap,
        )

    async def key_page(request: Request) -> Response:
        """One key: its limits, what is waiting for a decision, what assistants found."""
        if ctx.keys is None:
            return render(request, "error.html", 404, message=OFF)
        key_id = request.path_params["key_id"]

        def gather() -> dict[str, Any] | None:
            key = ctx.keys.get(key_id)
            if key is None:
                return None
            endpoints = ctx.keys.endpoints(key.id)
            return {
                "key": key,
                "closed": key.closed(ctx.keys.clock()),
                "learn_until": key.learn_until,
                "calls_today": ctx.keys.calls_today(key.id),
                # Not "waiting": every page's header already has that (the Inbox count).
                "asked": [e for e in endpoints if e.status == PENDING],
                "found": [e for e in endpoints if e.status == ACTIVE],
                "blocked": [e for e in endpoints if e.status == BLOCKED],
                "notes": ctx.keys.notes(key.id),
            }

        data = await blocking(gather)
        if data is None:
            return render(request, "error.html", 404, message="That key isn’t saved here.")
        return render(request, "key.html", READ=READ, ALL=ALL, iso=_iso, **data)

    async def keys_add(request: Request, form: dict[str, str]) -> Response:
        if ctx.keys is None:
            return refused(request, 404, OFF)
        try:
            key = await blocking(
                ctx.keys.add,
                form.get("name", ""),
                form.get("base_url", ""),
                form.get("secret", ""),
                form.get("auth", shape.BEARER),
            )
        except shape.ShapeError as exc:
            return action_done(request, "error", str(exc), BACK, changed=False)
        audit_owner("keys_add", key_id=key.id, name=key.name, host=key.host)
        return action_done(
            request,
            "ok",
            f"Saved “{key.name}”. It takes read calls to {key.base_url} only, until you "
            "change that here. Turn Keys on for an assistant under Connections to let it "
            "use your keys.",
            key_url(key.id),
        )

    async def key_limits(request: Request, form: dict[str, str]) -> Response:
        if ctx.keys is None:
            return refused(request, 404, OFF)
        key_id = request.path_params["key_id"]
        try:
            key = await blocking(
                ctx.keys.set_limits, key_id, form.get("limit", ""), form.get("daily_cap", "")
            )
        except shape.ShapeError as exc:
            return action_done(request, "error", str(exc), key_url(key_id), changed=False)
        if key is None:
            return action_done(request, "error", "That key isn’t saved here.", BACK, changed=False)
        audit_owner(
            "keys_limits", key_id=key.id, name=key.name, limit=key.limit, cap=str(key.daily_cap)
        )
        return action_done(request, "ok", "Saved this key’s limits.", key_url(key.id))

    async def key_lock(request: Request, form: dict[str, str]) -> Response:
        if ctx.keys is None:
            return refused(request, 404, OFF)
        locked = form.get("locked") == "on"
        key = await blocking(ctx.keys.set_locked, request.path_params["key_id"], locked)
        if key is None:
            return action_done(request, "error", "That key isn’t saved here.", BACK, changed=False)
        audit_owner("keys_lock" if locked else "keys_unlock", key_id=key.id, name=key.name)
        message = (
            "Locked. Only the endpoints listed here pass; anything new asks you first."
            if locked
            else "Unlocked for 7 days. New endpoints inside the key’s limits pass and are "
            "listed here."
        )
        return action_done(request, "ok", message, key_url(key.id))

    async def key_endpoint(request: Request, form: dict[str, str]) -> Response:
        """Approve, block or forget one endpoint."""
        if ctx.keys is None:
            return refused(request, 404, OFF)
        key_id = request.path_params["key_id"]
        action = form.get("action", "")
        endpoint = await blocking(ctx.keys.decide, key_id, form.get("endpoint", ""), action)
        if endpoint is None:
            return action_done(
                request, "error", "That endpoint isn’t listed any more.", key_url(key_id),
                changed=False,
            )  # fmt: skip
        audit_owner(
            f"keys_endpoint_{action}", key_id=key_id, method=endpoint.method, path=endpoint.path
        )
        said = {
            "approve": "Approved {e}. Assistants can call it now.",
            "block": "Blocked {e}. Assistants are refused it from now on.",
            "forget": "Forgot {e}.",
        }[action].format(e=f"{endpoint.method} {endpoint.path}")
        return action_done(request, "ok", said, key_url(key_id))

    async def key_note_remove(request: Request, form: dict[str, str]) -> Response:
        if ctx.keys is None:
            return refused(request, 404, OFF)
        key_id = request.path_params["key_id"]
        gone = await blocking(ctx.keys.remove_note, key_id, form.get("note", ""))
        if not gone:
            return action_done(
                request, "ok", "That note was already gone.", key_url(key_id), changed=False
            )
        audit_owner("keys_note_remove", key_id=key_id)
        return action_done(request, "ok", "Removed the note.", key_url(key_id))

    async def key_remove(request: Request, form: dict[str, str]) -> Response:
        if ctx.keys is None:
            return refused(request, 404, OFF)
        key = await blocking(ctx.keys.remove, request.path_params["key_id"])
        if key is None:
            return action_done(request, "ok", "That key was already removed.", BACK, changed=False)
        audit_owner("keys_remove", key_id=key.id, name=key.name, host=key.host)
        return action_done(
            request,
            "ok",
            f"Removed “{key.name}”. Bot RBAC no longer holds it. If you don’t need it "
            f"anywhere else, also delete it at {key.host}.",
            BACK,
        )

    return KeysPages(
        keys_page=keys_page,
        key_page=key_page,
        keys_add=keys_add,
        key_limits=key_limits,
        key_lock=key_lock,
        key_endpoint=key_endpoint,
        key_note_remove=key_note_remove,
        key_remove=key_remove,
    )

"""Keys pages: one page for each API key kept in the Vault as an item that assistants use
and never read. On it the person sets what the key may be used for, decides the endpoints
an assistant asked for, and reads what assistants found and wrote down. Offered only when
the deployment turned Keys on (KEYS_ENABLED).

The key itself is added, replaced, paused and deleted on the Vault page (pages/vault.py),
like every other item there.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..apikeys import shape
from ..apikeys.service import ACTIVE, ALL, BLOCKED, PENDING, READ
from ..audit import audit_owner
from .kit import FormHandler, Handler, Kit

BACK = "/files?tab=vault"
OFF = "Keys aren’t turned on for this server."


def _iso(epoch: int) -> str:
    """A stored time (seconds) as the text the `when` filter reads; "" for none."""
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="seconds") if epoch else ""


def key_users(ctx: Any, email: str, readers: tuple[str, ...] | list[str] | None) -> dict[str, Any]:
    """Which connected assistants can use a key now (`using`: Keys is on for them), and
    which could once the person ticks Keys for them under Connections (`could`). Both
    leave out an assistant the key is not for (`readers`) and one on a file list's
    address, which has no Keys switch. Each is {"id", "name"}."""
    grants = ctx.mcp_oauth.list_grants(email) if ctx.mcp_oauth is not None else []
    apps = [g for g in grants if not g.agent_role and (readers is None or g.id in readers)]
    return {
        "using": [{"id": g.id, "name": g.client_name} for g in apps if g.features.get("keys")],
        "could": [{"id": g.id, "name": g.client_name} for g in apps if not g.features.get("keys")],
        "chosen": readers is not None,
    }


@dataclass(frozen=True)
class KeysPages:
    keys_home: Handler
    key_page: Handler
    key_limits: FormHandler
    key_lock: FormHandler
    key_endpoint: FormHandler
    key_note_remove: FormHandler


def keys_pages(kit: Kit) -> KeysPages:
    ctx = kit.ctx
    refused = kit.refused
    render = kit.render
    action_done = kit.action_done
    blocking = kit.blocking

    def key_url(key_id: str) -> str:
        return f"/keys/{key_id}"

    async def keys_home(request: Request) -> Response:
        """Keys has no list of its own: the keys are items in the Vault."""
        if ctx.keys is None:
            return render(request, "error.html", 404, message=OFF)
        return RedirectResponse(BACK, status_code=303)

    async def key_page(request: Request) -> Response:
        """One key: its limits, what is waiting for a decision, what assistants found."""
        if ctx.keys is None:
            return render(request, "error.html", 404, message=OFF)
        key_id = request.path_params["key_id"]

        email = str(request.session.get("owner") or "")

        def gather() -> dict[str, Any] | None:
            key = ctx.keys.get(key_id)
            if key is None:
                return None
            endpoints = ctx.keys.endpoints_of(key)
            return {
                "key": key,
                "users": key_users(ctx, email, key.readers),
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
            return render(request, "error.html", 404, message="That key isn’t in your Vault.")
        return render(request, "key.html", READ=READ, ALL=ALL, iso=_iso, **data)

    async def key_limits(request: Request, form: dict[str, str]) -> Response:
        if ctx.keys is None:
            return refused(request, 404, OFF)
        key_id = request.path_params["key_id"]
        try:
            key = await blocking(
                ctx.keys.set_limits, key_id, form.get("limit", ""), form.get("daily_cap", "")
            )
        except shape.ShapeError as exc:
            return action_done(
                request, "error", str(exc), key_url(key_id), changed=False, field=exc.field
            )
        if key is None:
            return action_done(
                request, "error", "That key isn’t in your Vault.", BACK, changed=False
            )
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
            return action_done(
                request, "error", "That key isn’t in your Vault.", BACK, changed=False
            )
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

    return KeysPages(
        keys_home=keys_home,
        key_page=key_page,
        key_limits=key_limits,
        key_lock=key_lock,
        key_endpoint=key_endpoint,
        key_note_remove=key_note_remove,
    )

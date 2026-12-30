"""What a person can do with their own account: see and end their sign-ins, take a copy of
what is stored, and delete it all. Settings links to these.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..account_data import account_data
from ..account_erase import HELD_FILES, erase_account
from ..audit import audit_owner
from ..auth import current_actor
from .common import SESSION_MAX_AGE
from .kit import FormHandler, Handler, Kit

DELETE_PATH = "/settings/delete"
DELETED_PATH = "/account-deleted"
# What the deletion could not do, carried to the signed-out page after it.
_OUTCOME = "account_deleted"
SERVICE_NAMES = {
    "drive": "Google Drive",
    "notion": "Notion",
    "onedrive": "OneDrive",
    "twitter": "X",
    "gmail": "Gmail",
    "google_calendar": "Google Calendar",
    "outlook": "Outlook",
    "outlook_calendar": "Outlook Calendar",
}


@dataclass(frozen=True)
class AccountPages:
    delete_page: Handler
    delete_account: FormHandler
    deleted_page: Handler
    download_data: Handler
    sign_out_everywhere: FormHandler


def browser_rows(kit: Kit, request: Request, email: str) -> list[dict[str, Any]]:
    """The browsers signed in to this account, for Settings. A sign-in lasts a fixed time,
    so when it ends also says when it began."""
    if kit.ctx.directory is None:
        return []
    return [
        {
            "current": current,
            "since": datetime.fromtimestamp(until - SESSION_MAX_AGE, UTC).isoformat(
                timespec="seconds"
            ),
        }
        for until, current in kit.ctx.directory.open_sessions(email, request.session.get("sid"))
    ]


def account_pages(kit: Kit) -> AccountPages:
    ctx = kit.ctx
    settings = kit.settings
    render = kit.render
    blocking = kit.blocking

    def _me() -> str:
        return str(current_actor.get() or "")

    def _counts(email: str) -> dict[str, int]:
        """How much there is of what matters most to someone about to delete it."""
        return {
            "assistants": len(ctx.mcp_oauth.list_grants(email)) if ctx.mcp_oauth else 0,
            "computers": len(ctx.terminal.terminals.for_person(email)) if ctx.terminal else 0,
            "allowed": ctx.allowed_total(),
            "vault": len(ctx.item_vault.items()) if ctx.item_vault is not None else 0,
        }

    async def _form(request: Request, status: int = 200, problem: str | None = None) -> Response:
        email = _me()
        return render(
            request,
            "account_delete.html",
            status,
            counts=await blocking(_counts, email),
            problem=problem,
            is_owner=email == settings.owner_email,
            services=[
                row["connection"].name
                for row in await blocking(ctx.connection_rows)
                if row["connected"]
            ],
            onedrive_on=ctx.onedrive is not None,
        )

    async def delete_page(request: Request) -> Response:
        return await _form(request)

    async def delete_account(request: Request, form: dict[str, str]) -> Response:
        email = _me()
        # Typed, not ticked: nothing here can be undone.
        if (form.get("email") or "").strip().lower() != email:
            return await _form(
                request,
                400,
                "That is not the address you are signed in with, so nothing was deleted.",
            )
        # Nothing about it is written to Activity: that would be a new record of the
        # account that was just deleted. The server's log says it happened, with no address.
        ended, erased = await blocking(erase_account, ctx, email)
        kit.logger.info(
            "an account was deleted by its owner: records=%d complete=%s failed=%s",
            erased.removed,
            erased.complete,
            ",".join([*ended.failed, *erased.failed]) or "-",
        )
        request.session.clear()
        request.session[_OUTCOME] = {
            "complete": erased.complete,
            "owner": email == settings.owner_email,
            "held": HELD_FILES in erased.failed,
            "unconfirmed": [SERVICE_NAMES.get(name, name) for name in ended.unconfirmed],
        }
        return RedirectResponse(DELETED_PATH, status_code=303)

    async def deleted_page(request: Request) -> Response:
        outcome = request.session.get(_OUTCOME)
        if not isinstance(outcome, dict):
            return RedirectResponse("/", status_code=303)
        return render(request, "account_deleted.html", outcome=outcome)

    async def download_data(request: Request) -> Response:
        data = await blocking(account_data, ctx, _me())
        audit_owner("download_data")
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        return Response(
            json.dumps(data, indent=2, ensure_ascii=False, default=str),
            media_type="application/json",
            headers={
                "content-disposition": f'attachment; filename="bot-rbac-data-{day}.json"',
            },
        )

    async def sign_out_everywhere(request: Request, form: dict[str, str]) -> Response:
        """Every browser signed in to this account, this one included."""
        assert ctx.directory is not None
        audit_owner("sign_out_everywhere")
        await blocking(ctx.directory.end_sessions, _me())
        request.session.clear()
        return RedirectResponse("/login?signed_out=all", status_code=303)

    return AccountPages(
        delete_page=delete_page,
        delete_account=delete_account,
        deleted_page=deleted_page,
        download_data=download_data,
        sign_out_everywhere=sign_out_everywhere,
    )

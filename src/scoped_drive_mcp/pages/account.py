"""Deleting an account: Settings › Delete account, and the disconnect steps it shares with
the admin's Reset (pages/admin.py).
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..audit import audit_owner
from ..auth import current_actor
from ..oauth import OAuthClient
from .kit import FormHandler, Handler, Kit

if TYPE_CHECKING:
    from ..dashboard_context import DashboardContext

# Services that are asked to end the permission. Microsoft has no such call.
REVOCABLE = ("drive", "notion", "twitter", "gmail")


def run_step(
    name: str,
    done: dict[str, str],
    failed: list[str],
    work: Callable[[], Any],
    logger: logging.Logger,
) -> None:
    """One part of the clean-up. A failure is noted and the rest still runs."""
    try:
        done[name] = str(work())
    except Exception:
        logger.exception("account reset: the %s step failed", name)
        failed.append(name)


def disconnect_everything(
    ctx: "DashboardContext",
    oauth: OAuthClient,
    email: str,
    done: dict[str, str],
    failed: list[str],
    logger: logging.Logger,
) -> None:
    """End every assistant, terminal and service `email` connected. What each step did
    goes in `done`, and the name of one that raised in `failed`."""

    def end_apps() -> int:
        if ctx.mcp_oauth is None:
            return 0
        ended, not_ended = ctx.mcp_oauth.revoke_all(email)
        if not_ended:
            raise RuntimeError("some connections were not ended")
        return ended

    def end_terminals() -> int:
        if ctx.terminal is None:
            return 0
        terminals = ctx.terminal.terminals
        return sum(1 for t in terminals.for_person(email) if terminals.revoke(email, t.id))

    def end_drive() -> str:
        # Removed here first, whatever Google then says: the next account to sign
        # in with this address must not find the earlier account's Drive sign-in.
        token = ctx.disconnect_drive()
        ctx.forget_drive(email)
        if not token:
            return "none"
        return "revoked" if oauth.revoke(token) else "unconfirmed"

    def end_notion() -> str:
        if ctx.notion is None:
            return "off"
        record = ctx.notion_record()
        ctx.vault.clear_notion()
        ctx.notion.clear()
        if not record:
            return "none"
        confirmed = True
        for key in ("t", "r"):
            if record.get(key):
                confirmed = ctx.notion.oauth.revoke(record[key]) and confirmed
        return "revoked" if confirmed else "unconfirmed"

    def end_onedrive() -> str:
        if ctx.onedrive is None:
            return "off"
        had = ctx.onedrive_record() is not None
        ctx.vault.clear_onedrive()
        ctx.onedrive.clear()
        # Microsoft offers no revoke call; the tokens are deleted here.
        return "cleared" if had else "none"

    def end_twitter() -> str:
        if ctx.twitter is None:
            return "off"
        record = ctx.twitter_record()
        ctx.vault.clear_twitter()
        # The list belongs to that X account, like the token.
        ctx.twitter.clear()
        if not record:
            return "none"
        if ctx.twitter.oauth is None:
            return "cleared"
        confirmed = True
        for key, hint in (("t", "access_token"), ("r", "refresh_token")):
            if record.get(key):
                confirmed = ctx.twitter.oauth.revoke(record[key], hint) and confirmed
        return "revoked" if confirmed else "unconfirmed"

    def end_gmail() -> str:
        if ctx.gmail is None:
            return "off"
        record = ctx.gmail_record()
        ctx.vault.clear_gmail()
        # The list belongs to that mailbox, like the token.
        ctx.gmail.clear()
        if not record:
            return "none"
        if ctx.gmail.oauth is None:
            return "cleared"
        # One revoke ends the whole grant at Google.
        token = record.get("r") or record.get("t") or ""
        return "revoked" if ctx.gmail.oauth.revoke(token) else "unconfirmed"

    # As the person whose account it is: their vault, lists and Drive client.
    as_them = current_actor.set(email)
    try:
        for name, work in (
            ("apps", end_apps),
            ("terminals", end_terminals),
            ("drive", end_drive),
            ("notion", end_notion),
            ("onedrive", end_onedrive),
            ("twitter", end_twitter),
            ("gmail", end_gmail),
        ):
            run_step(name, done, failed, work, logger)
    finally:
        current_actor.reset(as_them)


@dataclass(frozen=True)
class AccountPages:
    """What dashboard.py needs from this module: the handlers it routes to."""

    delete_page: Handler
    delete_account: FormHandler


def account_pages(kit: Kit) -> AccountPages:
    ctx = kit.ctx
    settings = kit.settings
    oauth = kit.oauth
    logger = kit.logger
    render = kit.render
    flash = kit.flash
    blocking = kit.blocking

    async def delete_page(request: Request) -> Response:
        email = str(request.session.get("owner") or "")
        if ctx.directory is None or email == settings.owner_email:
            # Settings says why the person running the server has no such button.
            return RedirectResponse("/settings", status_code=303)
        return render(
            request,
            "delete_account.html",
            hold_hours=settings.drop_hold_hours,
            vault_on=ctx.item_vault is not None,
            onedrive_on=ctx.onedrive is not None,
        )

    async def delete_account(request: Request, form: dict[str, str]) -> Response:
        """Disconnect everything, delete everything stored for this person, sign them out.

        If any step fails, nothing that lets them sign in is removed: they stay signed in
        and can press the button again. Every step is safe to repeat."""
        email = str(request.session.get("owner") or "")
        if ctx.directory is None or email == settings.owner_email:
            flash(request, "error", "The account that runs this server can’t be deleted here.")
            return RedirectResponse("/settings", status_code=303)
        if (form.get("confirm") or "").strip().lower() != email:
            flash(request, "error", f"Type {email} to confirm. Nothing was deleted.")
            return RedirectResponse("/settings/delete-account", status_code=303)

        def end_drops() -> int:
            # Before the list goes: it is what says where each held file is (Vercel Blob).
            if ctx.drops is None:
                return 0
            held = ctx.drops.received(None)
            for row in held:
                ctx.drops.dismiss(row["id"])
            return len(held)

        def end_pairings() -> int:
            return ctx.mailbox.erase_person(email) if ctx.mailbox is not None else 0

        def run() -> tuple[dict[str, str], list[str]]:
            done: dict[str, str] = {}
            failed: list[str] = []
            disconnect_everything(ctx, oauth, email, done, failed, logger)
            run_step("files", done, failed, end_drops, logger)
            run_step("pairings", done, failed, end_pairings, logger)
            if not failed:
                run_step("records", done, failed, lambda: ctx.directory.erase(email), logger)
            return done, failed

        done, failed = await blocking(run)
        # On the operator's Activity: this person's own is gone. No address is written.
        as_admin = current_actor.set(settings.owner_email)
        try:
            audit_owner(
                "account_deleted",
                "deny" if failed else "allow",
                failed=",".join(failed) or "-",
                **done,
            )
        finally:
            current_actor.reset(as_admin)
        unconfirmed = any(done.get(name) == "unconfirmed" for name in REVOCABLE)
        if failed:
            # The next try finds that service already disconnected here: remember to say it.
            if unconfirmed:
                request.session["delete_unconfirmed"] = "1"
            flash(
                request,
                "error",
                "Your account was not fully deleted: part of it could not be removed just now "
                f"({', '.join(failed)}). Try again. What was already disconnected stays off.",
            )
            return RedirectResponse("/settings/delete-account", status_code=303)
        unconfirmed = unconfirmed or bool(request.session.get("delete_unconfirmed"))
        request.session.clear()
        after = {"deleted": "1"}
        if unconfirmed:
            after["unconfirmed"] = "1"
        return RedirectResponse(f"/login?{urlencode(after)}", status_code=303)

    return AccountPages(delete_page=delete_page, delete_account=delete_account)

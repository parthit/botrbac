"""Admin pages: /admin and its two maintenance actions, for OWNER_EMAIL only."""

from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..audit import audit_owner
from ..auth import current_actor
from ..humanize import parse_ts
from ..store import SignedStore, sign_existing_records
from .kit import FormHandler, Handler, Kit
from .metrics import metrics_of, operations_summary


@dataclass(frozen=True)
class AdminPages:
    """What dashboard.py needs from this module: the handlers it routes to, and
    the helpers other page modules call."""

    admin_page: Handler
    admin_sign_records: FormHandler
    admin_revoke_legacy: FormHandler
    admin_reset_account: FormHandler


def admin_pages(kit: Kit) -> AdminPages:
    ctx = kit.ctx
    settings = kit.settings
    oauth = kit.oauth
    logger = kit.logger
    signed_in_user = kit.signed_in_user
    remember_pending = kit.remember_pending
    render = kit.render
    flash = kit.flash
    blocking = kit.blocking

    async def admin_page(request: Request) -> Response:
        email = await signed_in_user(request)
        if not email:
            # Signed out: sign in first, as on every other dashboard page. Who is the admin
            # is only decided after that, so this tells a stranger nothing.
            return RedirectResponse("/login?next=%2Fadmin", status_code=303)
        if email != settings.owner_email:
            # Signed in as someone else: the page is not there for them at all.
            return render(request, "error.html", 404, message="Page not found.")
        reset = current_actor.set(email)
        try:
            await remember_pending(request)
            people = await blocking(_directory_rows)
            ops = await blocking(operations_summary, metrics_of(request))
        finally:
            current_actor.reset(reset)
        signing = None
        if isinstance(ctx.store, SignedStore):
            signing = {"required": ctx.store.require}
        legacy = sum(1 for person in people if person["legacy"])
        return render(request, "admin.html", people=people, signing=signing, legacy=legacy, ops=ops)

    async def admin_revoke_legacy(request: Request, form: dict[str, str]) -> Response:
        """Revoke and delete every stored full-Drive (or unstamped) token, for everyone.

        Those tokens are already never used. This removes them from the store and asks
        Google to end them, so a copy of the store cannot be used to reach anyone's Drive.
        Each person reconnects with per-file access when they next visit."""
        if await signed_in_user(request) != settings.owner_email or ctx.directory is None:
            return render(request, "error.html", 404, message="Page not found.")

        def run() -> tuple[int, int]:
            assert ctx.directory is not None
            done = failed = 0
            for person in ctx.directory.known_users():
                vault = ctx.directory.vault_for(person)
                record = vault.legacy_owner()
                if not record:
                    continue
                try:
                    ok = oauth.revoke(record["t"])
                except Exception:
                    logger.exception("revoking an old Drive connection failed")
                    ok = False
                if not ok:
                    # Kept so the next run can try again. It is never used meanwhile.
                    failed += 1
                    continue
                current = vault.legacy_owner()
                if current and current.get("t") == record["t"]:
                    vault.clear_owner()
                ctx.forget_drive(person)
                done += 1
            return done, failed

        done, failed = await blocking(run)
        audit_owner("revoke_legacy_drive", count=str(done), failed=str(failed))
        if failed:
            flash(
                request,
                "error",
                f"Revoked {done}. Google didn’t confirm {failed}; those are kept (and still "
                "unused). Run this again.",
            )
        else:
            flash(
                request,
                "ok",
                f"Revoked {done} old full-Drive connection{'' if done == 1 else 's'}."
                if done
                else "No old full-Drive connections are stored.",
            )
        return RedirectResponse("/admin", status_code=303)

    async def admin_sign_records(request: Request, form: dict[str, str]) -> Response:
        """Sign the allowlist, app and pairing records saved before records were signed."""
        if await signed_in_user(request) != settings.owner_email or ctx.directory is None:
            return render(request, "error.html", 404, message="Page not found.")
        if isinstance(ctx.store, SignedStore) and ctx.store.require:
            # Signing is for records from before. Once unsigned ones are ignored, signing
            # whatever is in the store would bring back one that was planted since.
            flash(
                request,
                "error",
                "REQUIRE_SIGNED_RECORDS is on, so nothing was signed. Unsigned records are "
                "ignored now.",
            )
            return RedirectResponse("/admin", status_code=303)

        def run() -> tuple[int, int]:
            people = ctx.directory.known_users()
            everyone = list(dict.fromkeys([*people, settings.owner_email or ""]))
            # First the two records whose older form says less than it should: an
            # approval that does not name who joined, and an app with no written role.
            if ctx.mailbox is not None:
                known = [e for e in everyone if e]
                ctx.mailbox.seal_ended_pairings(known)
                ctx.mailbox.bind_legacy_approvals(known)
            unpinned = 0
            if ctx.mcp_oauth is not None:
                _pinned, unpinned = ctx.mcp_oauth.pin_legacy_roles()
            signed, failed = sign_existing_records(ctx.store, people, settings.owner_email)
            return signed, failed + unpinned

        signed, failed = await blocking(run)
        audit_owner("sign_records", count=str(signed), failed=str(failed))
        if failed:
            flash(
                request,
                "error",
                f"Signed {signed}, but {failed} could not be signed because they changed "
                "at that moment or the store refused. Run this again, and keep "
                "REQUIRE_SIGNED_RECORDS=0 until it reports none left.",
            )
        else:
            flash(
                request,
                "ok",
                f"Signed {signed} stored record{'' if signed == 1 else 's'}. Every record "
                "this server knows of is now signed."
                if signed
                else "Every record this server knows of was already signed.",
            )
        return RedirectResponse("/admin", status_code=303)

    async def admin_reset_account(request: Request, form: dict[str, str]) -> Response:
        """Forget which Google account one address is bound to, so the next sign-in with
        that address binds again. For an address that really did move to a new Google
        account; whoever signs in with it next gets everything stored for it."""
        if await signed_in_user(request) != settings.owner_email or ctx.directory is None:
            return render(request, "error.html", 404, message="Page not found.")
        email = (form.get("email") or "").strip().lower()
        if form.get("confirm") != "yes":
            flash(request, "error", "Tick the box to confirm, then try again. Nothing changed.")
            return RedirectResponse("/admin", status_code=303)

        def step(name: str, done: dict[str, str], failed: list[str], work: Any) -> None:
            """One part of the clean-up. A failure is noted and the rest still runs."""
            try:
                done[name] = str(work())
            except Exception:
                logger.exception("account reset: the %s step failed", name)
                failed.append(name)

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

        def run() -> tuple[bool, dict[str, str], list[str]] | None:
            assert ctx.directory is not None
            if email not in ctx.directory.known_users():
                return None
            done: dict[str, str] = {}
            failed: list[str] = []
            # As the person whose account it is: their vault, lists and Drive client.
            as_them = current_actor.set(email)
            try:
                step("sessions", done, failed, lambda: ctx.directory.end_sessions(email))
                step("apps", done, failed, end_apps)
                step("terminals", done, failed, end_terminals)
                step("drive", done, failed, end_drive)
                step("notion", done, failed, end_notion)
                step("onedrive", done, failed, end_onedrive)
                step("twitter", done, failed, end_twitter)
                step("gmail", done, failed, end_gmail)
            finally:
                current_actor.reset(as_them)
            # Last, and whatever happened above: the address is free to be tied again.
            had = ctx.directory.reset_account_id(email)
            # Until that moment the earlier account could still sign in. A session it
            # opened while the steps above ran is ended here.
            try:
                late = ctx.directory.end_sessions(email)
                if "sessions" in done:
                    done["sessions"] = str(int(done["sessions"]) + late)
            except Exception:
                logger.exception("account reset: the sessions step failed")
                if "sessions" not in failed:
                    failed.insert(0, "sessions")
            return had, done, failed

        outcome = await blocking(run)
        if outcome is None:
            flash(request, "error", "No one with that address has signed in here.")
            return RedirectResponse("/admin", status_code=303)
        had, done, failed = outcome
        # The address is not written: the log carries no addresses.
        audit_owner(
            "reset_account_id",
            changed="1" if had else "0",
            failed=",".join(failed) or "-",
            **done,
        )
        unconfirmed = [
            name
            for name in ("drive", "notion", "twitter", "gmail")
            if done.get(name) == "unconfirmed"
        ]
        summary = (
            f"{email} is no longer tied to a Google account. Its signed-in sessions were "
            "ended (one from before this update lasts until it expires, 8 hours at most) and "
            "its assistants, terminals and connected services were disconnected. The next "
            "Google account to sign in with that address starts with what is still stored "
            "for it (allowed files, sharing, pairings)."
        )
        if failed or unconfirmed:
            problems = []
            if failed:
                problems.append("these steps failed and need a look: " + ", ".join(failed))
            if unconfirmed:
                problems.append(
                    ", ".join(unconfirmed)
                    + (" were" if len(unconfirmed) > 1 else " was")
                    + " removed here, but the service did not confirm it ended the permission"
                )
            flash(request, "error", summary + " But " + "; ".join(problems) + ".")
        else:
            flash(request, "ok", summary)
        return RedirectResponse("/admin", status_code=303)

    def _directory_rows() -> list[dict[str, Any]]:
        if ctx.directory is None:
            return []
        rows: list[dict[str, Any]] = []
        for person in ctx.directory.known_users():
            grants = ctx.mcp_oauth.list_grants(person) if ctx.mcp_oauth else []
            # The sign-in index is newer than some accounts, so its date can be later
            # than an app the person connected. Show the earliest date we know of.
            known = [ctx.directory.created_at(person), *(g.created_at for g in grants)]
            moments = [(parse_ts(v), v) for v in known if v]
            earliest = min((m for m in moments if m[0] is not None), default=None)
            rows.append(
                {
                    "email": person,
                    "created_at": earliest[1] if earliest else None,
                    "grants": grants,
                    "legacy": ctx.directory.vault_for(person).legacy_owner() is not None,
                    "bound": ctx.directory.account_id_bound(person),
                }
            )
        return rows

    return AdminPages(
        admin_page=admin_page,
        admin_sign_records=admin_sign_records,
        admin_revoke_legacy=admin_revoke_legacy,
        admin_reset_account=admin_reset_account,
    )

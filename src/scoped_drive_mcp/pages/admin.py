"""Admin pages: /admin and its maintenance actions, for OWNER_EMAIL only."""

from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..account_erase import HELD_FILES, Ended, end_connections, erase_account
from ..audit import audit_owner
from ..auth import current_actor
from ..humanize import parse_ts
from ..site_notice import NOTICE_MAX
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
    admin_notice: FormHandler
    admin_re_encrypt: FormHandler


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
        rotation = None
        if ctx.key_rotation is not None:
            rotation = {
                "clean": await blocking(ctx.key_rotation.clean),
                "hold_hours": settings.drop_hold_hours,
            }
        return render(
            request,
            "admin.html",
            people=people,
            signing=signing,
            legacy=legacy,
            ops=ops,
            rotation=rotation,
            notice=await blocking(ctx.notice.current) if ctx.notice is not None else None,
            notice_max=NOTICE_MAX,
        )

    async def admin_notice(request: Request, form: dict[str, str]) -> Response:
        """Put up, change or take down the notice everyone sees."""
        if await signed_in_user(request) != settings.owner_email or ctx.notice is None:
            return render(request, "error.html", 404, message="Page not found.")
        text = "" if form.get("clear") == "yes" else form.get("text") or ""
        notice = await blocking(ctx.notice.post, text)
        audit_owner("site_notice", state="posted" if notice else "removed")
        flash(
            request,
            "ok",
            "The notice is up on Overview and the status page."
            if notice
            else "There is no notice now.",
        )
        return RedirectResponse("/admin#notice", status_code=303)

    async def admin_re_encrypt(request: Request, form: dict[str, str]) -> Response:
        """Move what is stored to the current ENCRYPTION_KEY (key_rotation.py)."""
        rotation = ctx.key_rotation
        if await signed_in_user(request) != settings.owner_email or rotation is None:
            return render(request, "error.html", 404, message="Page not found.")
        result = await blocking(rotation.run)
        if result.finished and result.changed and not result.failed:
            # A second pass is what shows that nothing is left.
            again = await blocking(rotation.run)
            result.failed, result.finished = again.failed, again.finished
        clean = await blocking(rotation.clean)
        audit_owner("re_encrypt", count=str(result.changed), failed=str(result.failed))
        if clean:
            flash(request, "ok", "Finished. Everything stored now uses the current key.")
        else:
            flash(
                request,
                "error" if result.failed else "ok",
                f"Moved {result.changed} record{'' if result.changed == 1 else 's'} to the "
                "current key, and there may be more. Run it again.",
            )
        return RedirectResponse("/admin#key-change", status_code=303)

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
        """Delete everything stored for one address and forget which Google account it is
        bound to, so the next sign-in with it binds again and starts empty. With `keep`
        the records stay for the next account: only for one person who moved to a new
        Google account."""
        if await signed_in_user(request) != settings.owner_email or ctx.directory is None:
            return render(request, "error.html", 404, message="Page not found.")
        email = (form.get("email") or "").strip().lower()
        if form.get("confirm") != "yes":
            flash(request, "error", "Tick the box to confirm, then try again. Nothing changed.")
            return RedirectResponse("/admin", status_code=303)

        # The same person who moved to a new Google account may take over what is stored.
        # Anyone else must find nothing, so that is what happens unless it is asked for.
        keep = form.get("keep") == "yes"
        if email == settings.owner_email and not keep:
            flash(
                request,
                "error",
                "That is your own address. Delete your own data in Settings, under Your data; "
                "or tick “Keep” to tie your address to a new Google account.",
            )
            return RedirectResponse("/admin", status_code=303)

        def run() -> tuple[bool, Ended, list[str], bool] | None:
            assert ctx.directory is not None
            if email not in ctx.directory.known_users():
                return None
            had = ctx.directory.account_id_bound(email)
            if not keep:
                ended, erased = erase_account(ctx, email)
                return had, ended, erased.failed, erased.complete
            ended = end_connections(ctx, email)
            # Last, and whatever happened above: the address is free to be tied again.
            had = ctx.directory.reset_account_id(email)
            # Until that moment the earlier account could still sign in. A session it
            # opened while the steps above ran is ended here.
            try:
                late = ctx.directory.end_sessions(email)
                if "sessions" in ended.done:
                    ended.done["sessions"] = str(int(ended.done["sessions"]) + late)
            except Exception:
                logger.exception("account reset: the sessions step failed")
                if "sessions" not in ended.failed:
                    ended.failed.insert(0, "sessions")
            return had, ended, [], True

        outcome = await blocking(run)
        if outcome is None:
            flash(request, "error", "No one with that address has signed in here.")
            return RedirectResponse("/admin", status_code=303)
        had, ended, not_erased, complete = outcome
        # The address is not written: the log carries no addresses.
        audit_owner(
            "reset_account_id",
            changed="1" if had else "0",
            failed=",".join(dict.fromkeys([*ended.failed, *not_erased])) or "-",
            erased="kept" if keep else ("yes" if complete else "partly"),
            **ended.done,
        )
        closed = (
            "Its signed-in sessions were ended, and its assistants, terminals and connected "
            "services were disconnected."
        )
        if keep:
            summary = (
                f"{email} is no longer tied to a Google account. {closed} (A session from "
                "before this update lasts until it expires, 8 hours at most.) The next Google "
                "account to sign in with that address gets what is still stored for it, "
                "including its Vault and saved API keys."
            )
        elif complete:
            summary = (
                f"Everything stored for {email} was deleted, and the address is no longer tied "
                f"to a Google account. {closed} If someone signs in with it again, they start "
                "with nothing. Files in Google Drive were not touched."
            )
        else:
            summary = (
                f"Not everything stored for {email} could be deleted, so the address stays "
                f"tied to its Google account and nobody else can sign in to it. {closed} Reset "
                "it again to finish."
            )
        problems = []
        if ended.failed:
            problems.append("these steps failed and need a look: " + ", ".join(ended.failed))
        if HELD_FILES in not_erased:
            problems.append("some held files are left; they are encrypted and expire by themselves")
        if ended.unconfirmed:
            problems.append(
                ", ".join(ended.unconfirmed)
                + (" were" if len(ended.unconfirmed) > 1 else " was")
                + " removed here, but the service did not confirm it ended the permission"
            )
        if problems or not complete:
            more = " But " + "; ".join(problems) + "." if problems else ""
            flash(request, "error", summary + more)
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
        admin_notice=admin_notice,
        admin_re_encrypt=admin_re_encrypt,
    )

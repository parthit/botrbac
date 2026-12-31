"""Settings pages: connected assistants and their roles, pairing with people (the
bridge), the wake webhook, and the /files and /sharing hubs that pick a tab's page.
"""

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..agent_roles import (
    ATTACHMENT_GROUPS,
    ATTACHMENT_MAX_MB_CHOICES,
    DEFAULT_ATTACHMENT_MAX_MB,
    AgentRole,
    AgentRoleError,
    slugify,
)
from ..audit import app_tag, audit_owner
from ..auth import current_actor
from ..bridge import MailboxError
from ..bridge.attachments import GROUP_LABELS
from ..leases import LEASE_LEAST, LEASE_MOST
from ..mcp_oauth import APP_ROLES, DEFAULT_APP_ROLE
from ..policy import TEAMWORK_TICKED, chosen_features, switches_off
from ..wag import WagError
from .account import browser_rows
from .common import ROLE_LABELS, SESSION_MAX_AGE, WAKE_HOME, beside, describe_mime
from .hours import hours_view
from .kit import FormHandler, Handler, Kit
from .limits import limits_view

# Invites made from the dashboard that nobody has joined yet. Each press of "Invite someone"
# makes a new code, so this keeps a person from collecting a page of dead ones. The hourly
# limit on starting or joining a pairing (bridge.common) applies as well.
MAX_OPEN_INVITES = 3
# The longest code the "Have a code?" field accepts. Codes are 10 characters (`_create` in
# bridge/pairing.py); the margin is for spaces or a dash someone typed between halves.
INVITE_CODE_MAX = 16

logger = logging.getLogger(__name__)

# How much of a conversation's first message its collapsed heading shows.
PREVIEW_CHARS = 120


def _sent_at(message: dict[str, Any]) -> float:
    """When a message was sent, to the microsecond. The inbox index keeps whole seconds
    only, so messages sent in the same second need this to stay in order."""
    try:
        at = datetime.fromisoformat(str(message.get("created_at") or ""))
    except ValueError:
        return 0.0
    # Stored times are UTC; never let a naive one be read as the server's local time.
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).timestamp()


def group_conversations(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group the Mailbox's messages into conversations: one per thread on one pairing.
    Conversations come newest activity first; the messages inside one read oldest first,
    like a chat."""
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for m in sorted(messages, key=_sent_at, reverse=True):
        key = (str(m.get("link_id") or ""), str(m.get("thread_id") or m["msg_id"]))
        group = groups.get(key)
        if group is None:
            # The first one seen is the newest, so it sets the conversation's state.
            group = groups[key] = {
                "id": f"{key[0]}-{key[1]}",
                "messages": [],
                "people": [],
                "last_at": m.get("created_at"),
                "unread": 0,
                "link_status": m.get("link_status"),
            }
        group["messages"].append(m)
        if not m.get("read_at"):
            group["unread"] += 1
    out = list(groups.values())
    for group in out:
        group["messages"].reverse()
        for m in group["messages"]:
            for name in (m["from"], m["to"]):
                if name not in group["people"]:
                    group["people"].append(name)
        first = " ".join(str(group["messages"][0]["body"]).split())
        cut = len(first) > PREVIEW_CHARS
        group["preview"] = first[:PREVIEW_CHARS].rstrip() + ("…" if cut else "")
    return out


@dataclass(frozen=True)
class SettingsPages:
    """What dashboard.py needs from this module: the handlers it routes to, and
    the helpers other page modules call."""

    files_page: Handler
    # Store reads /files makes beside the nav badges (owner_only's `alongside`).
    files_counts: Callable[[Request], Awaitable[None]]
    sharing_hub: Handler
    activity_hub: Handler
    settings_page: Handler
    moved: Callable[..., Handler]
    bridge_webhook: FormHandler
    events_action: FormHandler
    bridge_decide: FormHandler
    bridge_invite: FormHandler
    checkout_release: FormHandler
    bridge_join: FormHandler
    oauth_grant_role: FormHandler
    oauth_grant_features: FormHandler
    notifications_save: FormHandler
    lease_save: FormHandler
    role_save: FormHandler
    role_delete: FormHandler
    oauth_grant_rename: FormHandler
    revoke_oauth_grant: FormHandler
    revoke_all: FormHandler
    wag_trust: FormHandler


def is_own_pairing(link: dict[str, Any]) -> bool:
    """A pairing of two of one person's own assistants, or an invite only one of them may
    join (made through a role). Mailbox lists these; Sharing lists the rest."""
    return bool(link.get("same_account")) or not link.get("peer_can_join", True)


def settings_pages(
    kit: Kit,
    *,
    drive_row_connected: Callable[[list[dict[str, Any]]], bool],
    browse: Handler,
    access: Handler,
    notion_files: Handler,
    onedrive_files: Handler,
    twitter_files: Handler,
    gmail_files: Handler,
    google_calendar_files: Handler,
    outlook_files: Mapping[str, Handler],
    vault_files: Handler,
    sharing: Handler,
    shared_overview: Handler,
    activity: Handler,
) -> SettingsPages:
    ctx = kit.ctx
    settings = kit.settings
    refused = kit.refused
    render = kit.render
    flash = kit.flash
    action_done = kit.action_done
    blocking = kit.blocking
    safe_next = kit.safe_next

    def assistant_rows(email: str, links: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Connected assistants with their wake-up, for Settings. Two connections can share
        a name (two "Cursor"s), so each row also says which of your assistants it is
        paired with, when it was added and last used, and a short id that never changes."""
        box = ctx.mailbox
        grants = ctx.mcp_oauth.list_grants(email) if ctx.mcp_oauth else []
        if links is None:
            links = box.list_links(email)["links"] if box is not None else []
        # Who each assistant talks to: your own assistants it is paired with (a grant
        # can be in several pairings). Other people's assistants never reach yours.
        names = {g.id: f"{g.client_name} …{g.id[-5:]}" for g in grants}
        mates: dict[str, list[dict[str, Any]]] = {}
        for link in links:
            status = link["status"]
            if not link.get("same_account"):
                continue
            if status not in ("active", "pending_approval"):
                continue
            (grant_a, grant_b), (label_a, label_b) = link["grant_ids"], link["assistants"]
            for me, other, label in ((grant_a, grant_b, label_b), (grant_b, grant_a, label_a)):
                mates.setdefault(str(me), []).append(
                    {
                        "name": names.get(str(other), label),
                        "pending": status == "pending_approval",
                    }
                )
        entries = ctx.allowlist.entries()
        role_items: dict[str, int] = {}
        if ctx.agent_roles is not None:
            # What a role reaches: its own items and the ones marked for every assistant.
            shared = ctx.agent_roles.shared(listed=True)
            role_items = {
                r.slug: sum(1 for i in dict.fromkeys([*r.items, *shared]) if i in entries)
                for r in ctx.agent_roles.all()
            }

        def reach(slug: str | None) -> int:
            return role_items.get(slug, 0) if slug else len(entries)

        wake_on = box is not None and bool(box.get_webhook(email, "").get("available"))
        # One row per (pairing, assistant): an assistant in two pairings has two senders.
        missing_rows = box.missing_wakeups(email) if wake_on else []
        rows = []

        def teamwork(g: Any) -> bool:
            """Ticked, or never asked and in use: what this app is shown."""
            if not g.features.get("teamwork") or g.agent_role:
                return False
            ticked = bool(g.features.get(TEAMWORK_TICKED))
            return ticked or ctx.teamwork is not None and ctx.teamwork.used_by(email, g.id)

        subscriptions = ctx.events.subscriptions(email) if ctx.events is not None else []
        for g in grants:
            rows.append(
                {
                    "id": g.id,
                    "short_id": g.id[-5:],
                    "name": g.client_name,
                    "app_name": g.app_name or g.client_name,
                    "renamed": g.renamed,
                    "agent_role": g.agent_role,
                    "created_at": g.created_at,
                    "last_used": g.last_used,
                    "hours": g.hours,
                    "limits_saved": g.limits_saved,
                    "ends_at": g.ends_at,
                    "paired_with": ", ".join(m["name"] for m in mates.get(g.id, [])) or None,
                    "mates": mates.get(g.id, []),
                    "hook": box.get_webhook(email, g.id) if wake_on else None,
                    "events": [s for s in subscriptions if s["grant"] == g.id],
                    "role": g.role,
                    "legacy_full": g.legacy_full,
                    "features": {**g.features, "teamwork": teamwork(g)},
                    # A trusted WAG issuer: its agents connect without Allow, with this
                    # aud_tenant in each grant.
                    "wag_issuer": g.wag_issuer,
                    "wag_tenant": g.wag_tenant,
                    "wag_agents": list(g.wag_agents),
                    # How many allowed items it reaches: the whole Allowed list, or only
                    # its named role's part of it.
                    "reach": reach(g.agent_role),
                }
            )
        return {
            "assistants": rows,
            "wake_on": wake_on,
            # Left from when mail from other people existed. It is never woken now; the
            # page only offers to move it to an assistant or remove it.
            "account_hook": box.get_webhook(email, "") if wake_on else None,
            "missing_wakeups": missing_rows,
        }

    def limits_for(email: str, assistants: list[dict[str, Any]]) -> dict[str, Any]:
        """The limits this person set, for Connections."""
        box = ctx.mailbox
        people = box.active_peers(email) if box is not None else []
        limited = box.people_limited(email) if people and box is not None else set()
        mine = ctx.limits_of(email)
        marked = [f"app:{a['id']}" for a in assistants if a["limits_saved"]]
        marked += [f"peer:{p}" for p in people if p in limited]
        return limits_view(ctx.limits, email, mine, assistants, people, marked)

    async def bridge_page(request: Request) -> Response:
        if ctx.mailbox is None:
            return refused(request, 404, "Pairing is not set up on this server.")
        email = str(request.session.get("owner") or "")
        data = await blocking(ctx.mailbox.list_links, email)
        # Pairings of two of this person's own assistants are on Mailbox, next
        # to their messages. This page is for pairings with other people.
        data["links"] = [link for link in data["links"] if not is_own_pairing(link)]
        # Approving a pairing lets that person's assistant read the Sharing list, so each
        # card that asks for approval says what that list holds right now.
        ext = ctx.ext_allowlist
        data["sharing_on"] = ext is not None
        data["shared_items"] = []
        data["visible_to"] = {}
        entries = await blocking(ext.entries) if ext is not None else {}
        if ext is not None:
            ordered = sorted(entries.values(), key=lambda e: e.granted_at, reverse=True)
            # A new person is never named on an item yet: approving shows them only what
            # is shared with everyone paired.
            data["shared_items"] = [e for e in ordered if e.for_everyone and not e.expired()]
            # Each person you share with: exactly what their assistant can read now.
            for link in data["links"]:
                peer = link.get("peer_email")
                if peer and not link.get("same_account"):
                    data["visible_to"][peer] = [e for e in ordered if e.readable_by(peer)]
        # The first share, as three steps, until the person has a pairing and shares
        # something: then it steps aside.
        paired = any(link.get("status") == "active" for link in data["links"])
        shared = any(not e.expired() for e in entries.values())
        data["first_share"] = (
            None
            if (paired and shared) or ext is None
            else {
                "paired": paired,
                "shared": shared,
            }
        )
        data["drops_on"] = ctx.drops is not None
        data["drops_off"] = await blocking(ctx.drops.off_list) if ctx.drops is not None else set()
        data["drops_trusted"] = (
            await blocking(ctx.drops.trusted_list)
            if ctx.drops is not None and any(x.get("status") == "active" for x in data["links"])
            else set()
        )
        data["ask"] = await blocking(ctx.asks.switches, email) if ctx.asks is not None else {}
        return render(request, "bridge.html", tab="people", invite_code_max=INVITE_CODE_MAX, **data)

    async def settings_page(request: Request) -> Response:
        email = str(request.session.get("owner") or "")
        on_settings = not request.url.path.startswith("/connections")

        def gather() -> dict[str, Any]:
            entries = ctx.allowlist.entries()
            roles = ctx.agent_roles.all() if ctx.agent_roles is not None else []
            assistants = assistant_rows(email)
            vault_items = ctx.item_vault.items() if ctx.item_vault is not None else []
            return {
                "rows": ctx.connection_rows(),
                "unoffered": ctx.unoffered_connections(),
                **assistants,
                **limits_for(email, assistants["assistants"]),
                **hours_view(
                    assistants["assistants"],
                    vault_items,
                    (
                        name
                        for name, shown in (
                            ("mailbox", ctx.mailbox is not None),
                            ("shared", ctx.shared_with_me is not None),
                            ("x", ctx.twitter is not None),
                            ("gmail", ctx.gmail_offered()),
                            ("google_calendar", ctx.google_calendar is not None),
                            ("outlook", ctx.outlook is not None),
                            ("outlook_calendar", ctx.outlook_calendar is not None),
                            ("keys", ctx.keys is not None),
                            ("vault", ctx.item_vault is not None),
                            ("tasks", ctx.tasks is not None),
                            ("alarms", ctx.clocks is not None),
                        )
                        if shown
                    ),
                ),
                "tasks_feature": ctx.tasks is not None,
                "alarms_feature": ctx.clocks is not None,
                "lease_minutes": (
                    ctx.tasks.lease_minutes(email)
                    if ctx.tasks is not None
                    and not on_settings
                    and any(a["features"].get("tasks") for a in assistants["assistants"])
                    else None
                ),
                "lease_least": LEASE_LEAST,
                "lease_most": LEASE_MOST,
                "roles_on": ctx.agent_roles is not None,
                "wag_on": ctx.mcp_oauth is not None and ctx.mcp_oauth.wag_on,
                "wag_hosts": ctx.mcp_oauth.wag_keys.hosts
                if ctx.mcp_oauth is not None and ctx.mcp_oauth.wag_keys is not None
                else (),
                "mailbox_feature": ctx.mailbox is not None,
                "shared_feature": ctx.shared_with_me is not None,
                "x_feature": ctx.twitter is not None,
                "x_write_feature": ctx.twitter is not None
                and (ctx.twitter_post or ctx.twitter_engage),
                "gmail_feature": ctx.gmail_offered(),
                "google_calendar_feature": ctx.google_calendar is not None,
                "outlook_feature": ctx.outlook is not None,
                "keys_feature": ctx.keys is not None,
                "vault_feature": ctx.item_vault is not None,
                "vault_used": bool(vault_items),
                "features_shown": ",".join(
                    name
                    for name, shown in (
                        ("mailbox", ctx.mailbox is not None),
                        ("shared", ctx.shared_with_me is not None),
                        ("x", ctx.twitter is not None),
                        (
                            "x_write",
                            ctx.twitter is not None and (ctx.twitter_post or ctx.twitter_engage),
                        ),
                        ("gmail", ctx.gmail_offered()),
                        ("gmail_drafts", ctx.gmail_offered()),
                        ("google_calendar", ctx.google_calendar is not None),
                        ("google_calendar_events", ctx.google_calendar is not None),
                        ("outlook", ctx.outlook is not None),
                        ("outlook_drafts", ctx.outlook is not None),
                        ("outlook_calendar", ctx.outlook is not None),
                        ("outlook_calendar_events", ctx.outlook is not None),
                        ("keys", ctx.keys is not None),
                        ("vault", ctx.item_vault is not None),
                        ("vault_save", ctx.item_vault is not None),
                        ("attachments_send", ctx.mailbox is not None),
                        ("attachments_read", ctx.mailbox is not None),
                        ("teamwork", ctx.mailbox is not None),
                        ("tasks", ctx.tasks is not None),
                        ("tasks_create", ctx.tasks is not None),
                        ("tasks_claim", ctx.tasks is not None),
                        ("alarms", ctx.clocks is not None),
                    )
                    if shown
                ),
                "attachment_groups": ATTACHMENT_GROUPS,
                "attachment_group_labels": GROUP_LABELS,
                "attachment_max_mb_choices": ATTACHMENT_MAX_MB_CHOICES,
                # Each role with the items it still reaches: one taken off the allowlist
                # stays on the record but no longer counts.
                "roles": [{"role": r, "live": [i for i in r.items if i in entries]} for r in roles],
                # Marked for every assistant on Files, Allowed: each role reaches these too.
                "shared_count": (
                    sum(1 for i in ctx.agent_roles.shared(listed=True) if i in entries)
                    if ctx.agent_roles is not None
                    else 0
                ),
                "allowed_items": sorted(entries.values(), key=lambda e: e.name.lower()),
                "push_on": ctx.pusher is not None,
                "push_key": ctx.pusher.public_key if ctx.pusher is not None else "",
                "push_ids": (
                    ",".join(s.id for s in ctx.pusher.subscriptions(email).all())
                    if ctx.pusher is not None
                    else ""
                ),
                "browsers": browser_rows(kit, request, email) if on_settings else [],
                "session_hours": SESSION_MAX_AGE // 3600,
                "notify_on": ctx.notifier is not None,
                "notify_requests": ctx.notifier is not None and ctx.notifier.enabled(),
            }

        data = await blocking(gather)
        page = "settings.html" if on_settings else "connections.html"
        return render(
            request,
            page,
            mcp_url=f"{settings.app_base_url}/mcp",
            role_url_base=f"{settings.app_base_url}/mcp/role/",
            describe_mime=describe_mime,
            drive_connected=drive_row_connected(data["rows"]),
            next=request.url.path,
            missing=settings.missing_settings(),
            store_kind=getattr(ctx.store, "kind", "custom"),
            root_folder_id=ctx.visible_root_folder_id(),
            picker_ready=settings.picker_configured,
            env_token_set=bool(
                settings.env_bot_refresh_token and current_actor.get() == settings.owner_email
            ),
            **data,
        )

    async def files_counts(request: Request) -> None:
        """The Allowed tab's count, which optional tabs are in use and whether an assistant
        is connected (if none is, Files says that comes next), for the route to read beside
        the nav badges."""
        email = str(request.session.get("owner") or "")

        def read() -> tuple[int, frozenset[str], bool]:
            used = beside(ctx.sources_in_use)
            oauth = ctx.mcp_oauth
            apps = beside(lambda: bool(oauth.list_grants(email))) if oauth else None
            return ctx.allowed_total(), used.result(), bool(apps and not apps.result())

        (
            request.state.allow_count,
            request.state.tabs_used,
            request.state.needs_assistant,
        ) = await blocking(read)

    async def files_page(request: Request) -> Response:
        if getattr(request.state, "allow_count", None) is None:
            # Not read beside the nav badges (or that read failed): read it now.
            await files_counts(request)
        request.state.notion_tab = ctx.notion is not None
        request.state.onedrive_tab = ctx.onedrive is not None
        request.state.twitter_tab = ctx.twitter is not None
        request.state.gmail_tab = ctx.gmail_offered()
        request.state.google_calendar_tab = ctx.google_calendar is not None
        request.state.outlook_tab = ctx.outlook is not None
        if request.query_params.get("tab") == "notion" and ctx.notion is not None:
            # Notion does not need Google Drive, so this tab works without it.
            return await notion_files(request)
        if request.query_params.get("tab") == "onedrive" and ctx.onedrive is not None:
            return await onedrive_files(request)
        if request.query_params.get("tab") == "twitter" and ctx.twitter is not None:
            return await twitter_files(request)
        if request.query_params.get("tab") == "gmail" and ctx.gmail_offered():
            return await gmail_files(request)
        if request.query_params.get("tab") == "google_calendar" and ctx.google_calendar is not None:
            return await google_calendar_files(request)
        if (tab := request.query_params.get("tab")) in outlook_files and ctx.outlook is not None:
            return await outlook_files[str(tab)](request)
        if request.query_params.get("tab") == "vault" and ctx.item_vault is not None:
            # The Vault holds what the person typed in: it works without Google Drive.
            return await vault_files(request)
        if request.query_params.get("tab") == "allowed":
            return await access(request)
        return await browse(request)

    async def sharing_hub(request: Request) -> Response:
        tab = request.query_params.get("tab") or "people"
        if tab == "by-me":
            return await sharing(request)
        if tab == "with-me":
            return await shared_overview(request)
        if tab == "mailbox":
            # The Mailbox moved to Activity: it is a record of what assistants did.
            return RedirectResponse("/activity?tab=mailbox", status_code=308)
        return await bridge_page(request)

    async def activity_hub(request: Request) -> Response:
        if request.query_params.get("tab") == "mailbox" and ctx.mailbox is not None:
            return await mailbox_page(request)
        return await activity(request)

    async def mailbox_page(request: Request) -> Response:
        """What your own assistants sent each other. Read-only: nothing is marked read."""
        if ctx.mailbox is None:
            return refused(request, 404, "The Mailbox is not set up on this server.")
        email = str(request.session.get("owner") or "")
        messages = await blocking(ctx.mailbox.owner_messages, email)
        links = await blocking(ctx.mailbox.list_links, email)
        missing = await blocking(ctx.mailbox.missing_wakeups, email)
        details = await blocking(ctx.mailbox.pair_details, email)
        tasks = await blocking(ctx.mailbox.owner_tasks, email)
        holds = await blocking(ctx.mailbox.owner_holds, email)
        wake_asks = await blocking(ctx.mailbox.webhook_asks, email)
        conversations = group_conversations(messages)
        for convo in conversations:
            first = convo["messages"][0]
            convo["task"] = tasks.get((str(first.get("link_id")), str(first.get("thread_id"))))
        return render(
            request,
            "mailbox.html",
            tab="mailbox",
            pairs=[link for link in links["links"] if is_own_pairing(link)],
            missing_wakeups=missing,
            messages=messages,
            conversations=conversations,
            details=details,
            holds=holds,
            wake_asks=wake_asks,
            event_asks=await blocking(ctx.events.host_asks, email) if ctx.events else [],
        )

    def moved(path: str, **extra: str) -> Handler:
        """An old address. Keep its query string so bookmarks and links still land."""

        async def go(request: Request) -> Response:
            params = [(k, v) for k, v in request.query_params.multi_items() if k not in extra]
            params = [*extra.items(), *params]
            target = path + (f"?{urlencode(params)}" if params else "")
            return RedirectResponse(target, status_code=308)

        return go

    def _bridge_act(
        request: Request,
        link_id: str,
        action: str,
        purge: bool = False,
        expect_peer: str | None = None,
        form_mode: str = "",
        form_key: str = "",
        accept: dict[str, str] | None = None,
    ) -> str:
        email = str(request.session.get("owner") or "")
        if action == "cancel":
            ctx.mailbox.cancel_invite(email, link_id)
            return "Invite cancelled. That code no longer works."
        if action == "dismiss":
            ctx.mailbox.dismiss(email, link_id)
            return "Removed from your list."
        if action == "autonomy":
            mode = "act" if form_mode == "act" else "ask"
            ctx.mailbox.set_autonomy(email, link_id, mode, accept)
            if mode == "act":
                sides = ctx.mailbox.pair_details(email).get(link_id, {}).get("sides", [])
                held = [side for side in sides if not side["act_covered"]]
                if len(held) == 2:
                    return (
                        "Saved, but each still asks you before acting on what the other sends, "
                        "because each may do something the other may not."
                    )
                if held:
                    return (
                        f"Saved. {held[0]['name']} now acts without asking you first. "
                        f"{held[0]['other']} still asks you before acting on what "
                        f"{held[0]['name']} sends, because it may do more than {held[0]['name']}."
                    )
                return (
                    "These two assistants now act on each other’s requests without asking "
                    "you first. Every message is still listed here."
                )
            return "These two assistants now show you each request and wait."
        if action == "trust":
            on = form_mode == "on"
            ctx.mailbox.set_trust(email, link_id, form_key, on, (accept or {}).get("me"))
            if on:
                return (
                    "Done. What that assistant asks the other is now treated as asked by "
                    "you, without the untrusted mark."
                )
            return "Done. Its messages are marked as coming from an assistant again."
        if action == "passing":
            on = form_mode == "on"
            ctx.mailbox.set_passing(email, link_id, on)
            if on:
                return "These two assistants can pass each other files to read from now on."
            return "They can’t pass each other files now, or open the ones already passed."
        if action == "erase-note":
            gone = ctx.mailbox.owner_erase_note(email, link_id, form_key)
            return "Note erased." if gone else "That note was already gone."
        if action == "cancel-plan":
            gone = ctx.mailbox.owner_cancel_plan(email, link_id, form_key)
            return "Plan cancelled." if gone else "That plan was already over."
        if action == "purge":
            count = ctx.mailbox.delete_messages(email, link_id)["purged_messages"]
            return f"Deleted {count} stored message{'' if count == 1 else 's'} for both of you."
        if action == "revoke":
            peer = next(
                (
                    link["peer_email"]
                    for link in ctx.mailbox.list_links(email)["links"]
                    if link["link_id"] == link_id
                ),
                None,
            )
            same = next(
                (
                    link.get("same_account", False)
                    for link in ctx.mailbox.list_links(email)["links"]
                    if link["link_id"] == link_id
                ),
                False,
            )
            ctx.mailbox.revoke(email, link_id, purge)
            if not same:
                message = (
                    "Pairing turned off. Neither of you can read the other’s Sharing list "
                    "through it any more."
                )
                if peer and ctx.mailbox.is_linked(email, peer):
                    message += f" You still have another active pairing with {peer}."
                return message
            message = "Pairing turned off. Your two assistants can no longer message each other."
            if purge:
                return message + " Stored messages were deleted."
            return message + " Messages already delivered stay readable until they expire."
        same = next(
            (
                link.get("same_account", False)
                for link in ctx.mailbox.list_links(email)["links"]
                if link["link_id"] == link_id
            ),
            False,
        )
        # Approving another person is approving that account. The form names the account
        # the page showed, and the approval is refused if someone else is joined by now.
        if action == "approve" and not same and not expect_peer:
            raise MailboxError(
                "peer_changed",
                "Reload the page and check who is asking before you approve.",
            )
        result = ctx.mailbox.decide(
            email, link_id, action, expect_peer if action == "approve" else None
        )
        if same and result["status"] == "active":
            return "Approved. Your two assistants can message each other now."
        if action == "deny" or result["status"] == "revoked":
            return "Pairing denied. Nothing is shared through it."
        if result["status"] == "active":
            return "You approved. You can now share documents with each other."
        return "You approved. Nothing is shared until the other person approves."

    async def bridge_decide(request: Request, form: dict[str, str]) -> Response:
        if ctx.mailbox is None:
            return refused(request, 404, "The Mailbox is not set up on this server.")
        link_id = request.path_params["link_id"]
        action = request.path_params["action"]
        if action not in (
            "approve",
            "deny",
            "revoke",
            "cancel",
            "dismiss",
            "purge",
            "autonomy",
            "erase-note",
            "cancel-plan",
            "passing",
            "trust",
        ):
            return render(request, "error.html", 404, message="That page is not available.")
        back = safe_next(form.get("next") or "/sharing?tab=people")
        purge = form.get("purge") == "on"
        # Boxes ticked on a form that showed both assistants' access (mailbox.html).
        fields = {"a": "accept_a", "b": "accept_b", "me": "accept"}
        accept = {key: form[name] for key, name in fields.items() if form.get(name)}
        mode = (form.get("mode") or "ask") if action in ("autonomy", "trust") else None
        if action == "passing":
            # A tick box: one that is not ticked is not sent.
            mode = "on" if form.get("passing") == "on" else "off"
        try:
            message = await blocking(
                _bridge_act,
                request,
                link_id,
                action,
                purge,
                form.get("peer") or None,
                mode or "",
                form.get("key") or "",
                accept,
            )
        except MailboxError as exc:
            return action_done(request, "error", exc.message, back)
        # Pairings decide who can read the Sharing list, so every change is on record.
        audit_owner(
            f"pairing_{action.replace('-', '_')}",
            link=link_id,
            purge="1" if purge else None,
            mode=mode,
            side=(form.get("key") or None) if action == "trust" else None,
            accepted=",".join(sorted(accept)) or None,
        )
        return action_done(request, "ok", message, back)

    async def checkout_release(request: Request, form: dict[str, str]) -> Response:
        """The person releases what one of their assistants checked out."""
        if ctx.mailbox is None:
            return refused(request, 404, "The Mailbox is not set up on this server.")
        email = str(request.session.get("owner") or "")
        file_id = form.get("file_id") or ""
        try:
            gone = await blocking(ctx.mailbox.owner_release, email, file_id)
        except MailboxError as exc:
            flash(request, "error", exc.message)
        else:
            audit_owner("checkout_release", file_id=file_id)
            flash(
                request,
                "ok",
                "Released. Your other assistants can write there again."
                if gone
                else "That was already released.",
            )
        return RedirectResponse(safe_next(form.get("next") or "/activity?tab=mailbox"), 303)

    def _open_invites(email: str) -> int:
        """Invites made here that someone could still join. Codes the person's assistants
        made are not counted (see `Mailbox.dashboard_invites_waiting`)."""
        assert ctx.mailbox is not None
        return ctx.mailbox.dashboard_invites_waiting(email)

    async def bridge_invite(request: Request, form: dict[str, str]) -> Response:
        """Start a pairing from the dashboard. This is `Mailbox.request_link`, the function
        behind the assistants' request_link tool, called as the signed-in person with no
        assistant named: the same hourly limit, the same code and expiry, and the pairing
        stays off until both people approve it on this page."""
        if ctx.mailbox is None:
            return refused(request, 404, "The Mailbox is not set up on this server.")
        email = str(request.session.get("owner") or "")
        back = RedirectResponse("/sharing?tab=people", status_code=303)
        try:
            # Each press makes a new code, so the codes already waiting are capped here.
            # The cap is soft: it is checked and then the invite is made, so two presses
            # at the same moment can both pass. The hourly limit inside request_link is
            # the hard one.
            if await blocking(_open_invites, email) >= MAX_OPEN_INVITES:
                flash(
                    request,
                    "error",
                    f"You already have {MAX_OPEN_INVITES} invites waiting. Use one of the "
                    "codes below, or cancel one first.",
                )
                return back
            link = await blocking(ctx.mailbox.request_link, email, None, True)
        except MailboxError as exc:
            audit_owner("pairing_invite", "deny", reason=exc.code)
            flash(request, "error", exc.message)
            return back
        audit_owner("pairing_invite", link=link["link_id"])
        flash(
            request,
            "ok",
            f"Invite code {link['invite_code']}. Give it to the other person. It works for "
            "7 days, and nothing is shared until you both approve.",
        )
        return back

    async def bridge_join(request: Request, form: dict[str, str]) -> Response:
        """Join a pairing with a code, from the dashboard: `Mailbox.request_link` again,
        with the code. Joining approves nothing. The person still approves on this page,
        after seeing the other account."""
        if ctx.mailbox is None:
            return refused(request, 404, "The Mailbox is not set up on this server.")
        email = str(request.session.get("owner") or "")
        back = RedirectResponse("/sharing?tab=people", status_code=303)
        code = (form.get("invite_code") or "").strip()
        if not code or len(code) > INVITE_CODE_MAX:
            flash(request, "error", "Enter the invite code you were given.", "invite-code")
            return back
        try:
            link = await blocking(ctx.mailbox.request_link, email, code)
        except MailboxError as exc:
            audit_owner("pairing_join", "deny", reason=exc.code)
            flash(request, "error", exc.message, "invite-code")
            return back
        audit_owner("pairing_join", link=link["link_id"])
        if link.get("created_by_you"):
            flash(
                request,
                "ok",
                "That is your own invite. Give the code to the other person. To pair two "
                "of your own assistants, join from the second assistant instead.",
            )
        elif link["status"] == "active":
            flash(request, "ok", f"You are already paired with {link['peer_email']}.")
        else:
            flash(
                request,
                "ok",
                f"Joined. Check that {link['peer_email']} is the account you expect, then "
                "approve below. Nothing is shared until you both approve.",
            )
        return back

    async def bridge_webhook(request: Request, form: dict[str, str]) -> Response:
        if ctx.mailbox is None:
            return refused(request, 404, "The Mailbox is not set up on this server.")
        email = str(request.session.get("owner") or "")
        back = safe_next(form.get("next") or WAKE_HOME)
        # "account" (or "" from older pages) is the account-wide slot, left from when mail
        # from other people existed; otherwise one of this person's connected apps.
        raw_app = (form.get("app") or "").strip()
        app = "" if raw_app == "account" else raw_app
        from_app = (form.get("from_app") or "").strip()
        from_app = "" if from_app == "account" else from_app
        action = form.get("action")
        grants = await blocking(ctx.mcp_oauth.list_grants, email) if ctx.mcp_oauth else []
        ids = {g.id for g in grants}
        if (app and app not in ids) or (from_app and from_app not in ids):
            return action_done(request, "error", "That assistant is not connected.", back)
        if action not in (None, "", "save", "approve", "decline", "remove", "test", "move"):
            return action_done(request, "error", "That action is not available.", back)
        if action in (None, "", "save") and not app:
            # The account slot never fires: mail only goes between your own assistants,
            # each to its own wake-up. Make the person say which assistant it starts.
            return action_done(
                request, "error", "Choose which assistant this wake-up starts.", back
            )
        # A failed test wake still changes what the page shows (the last wake), so the
        # settings page refreshes those sections even when the test reports an error.
        changed: bool | None = None
        try:
            if action in ("approve", "decline"):
                yes = action == "approve"
                ask = form.get("ask") or ""
                await blocking(ctx.mailbox.decide_webhook, email, app, ask, yes)
                kind, message = (
                    "ok",
                    "Approved. New mail now starts that assistant at the new address."
                    if yes
                    else "Denied. Its wake-up stays as it was.",
                )
            elif action == "remove":
                await blocking(ctx.mailbox.clear_webhook, email, app)
                kind, message = "ok", "Wake-up removed. Mail still waits for check_messages."
            elif action == "test":
                result = await blocking(ctx.mailbox.test_webhook, email, app)
                changed = True
                if result.get("ok"):
                    kind, message = (
                        "ok",
                        f"Test wake sent (HTTP {result.get('http')}). The assistant should "
                        "start in a few seconds and find no new mail.",
                    )
                else:
                    code = f" (HTTP {result['http']})" if result.get("http") else ""
                    kind, message = (
                        "error",
                        f"Test wake failed{code}: {result.get('error')}. Check the URL and "
                        "key in the assistant that gave them to you, then save them again.",
                    )
            elif action == "move":
                await blocking(ctx.mailbox.move_webhook, email, app, from_app)
                kind, message = "ok", "Wake-up moved to that assistant. Its key moved with it."
            else:
                enabled = form.get("enabled", "true") != "false"
                await blocking(
                    ctx.mailbox.set_webhook,
                    email,
                    form.get("url") or "",
                    sender_key=form.get("sender_key") or None,
                    auth_scheme=form.get("auth_scheme") or "bearer",
                    enabled=enabled,
                    app=app,
                )
                kind, message = "ok", "Wake-up saved. Use Send test wake to check it works."
        except MailboxError as exc:
            kind, message, changed = "error", exc.message, False
        else:
            if action != "test":
                # Never the URL or key: which app's wake-up changed, and how.
                audit_owner(
                    f"webhook_{action or 'save'}",
                    app=app_tag(app) if app else None,
                    from_app=app_tag(from_app) if from_app else None,
                )
        return action_done(request, kind, message, back, changed=changed)

    async def events_action(request: Request, form: dict[str, str]) -> Response:
        """The person allows or denies a host for an assistant's events, or ends them."""
        if ctx.events is None:
            return refused(request, 404, "Events are turned off on this server.")
        email = str(request.session.get("owner") or "")
        back = safe_next(form.get("next") or "/connections#assistants")
        action = form.get("action")
        if action in ("approve", "deny"):
            yes = action == "approve"
            grant, ask = form.get("grant") or "", form.get("ask") or ""
            done = await blocking(ctx.events.decide_host, email, grant, ask, yes)
            said = "Approved. The assistant can ask again now." if yes else "Denied."
        elif action == "end":
            done = await blocking(ctx.events.end, email, form.get("id") or "")
            said = "Ended. Nothing more is sent there."
        else:
            return action_done(request, "error", "That action is not available.", back)
        if not done:
            return action_done(request, "error", "That is no longer there.", back, changed=True)
        return action_done(request, "ok", said, back)

    async def oauth_grant_role(request: Request, form: dict[str, str]) -> Response:
        """The owner changes what one of their connected apps may do."""
        email = str(request.session.get("owner") or "")
        grant_id = form.get("grant_id") or ""
        role = form.get("role") or ""
        back = "/connections#assistants"
        if ctx.mcp_oauth is None or role not in APP_ROLES:
            return action_done(request, "error", "Choose what this assistant may do.", back)
        if not await blocking(ctx.mcp_oauth.set_role, grant_id, email, role):
            return action_done(request, "error", "That assistant is not connected.", back)
        names = {g.id: g.client_name for g in await blocking(ctx.mcp_oauth.list_grants, email)}
        audit_owner(
            "oauth_role", grant=grant_id[-5:], role=role, client=names.get(grant_id, "an assistant")
        )
        # The card's one Save also carries the app's switches (Mailbox, Shared with me and
        # the rest) when it shows them, so the owner never has to save twice.
        # features_of gives every switch on for a grant it can't find, so this never fails
        # on a lookup; set_features refuses one that was revoked since set_role ran.
        if form.get("features_shown") is not None and not await save_features(
            email, grant_id, form, names
        ):
            return action_done(request, "error", "That assistant is not connected.", back)
        return action_done(
            request, "ok", f"Saved. Its next call runs as {ROLE_LABELS[role]}.", back
        )

    async def save_features(
        email: str, grant_id: str, form: dict[str, str], names: dict[str, str]
    ) -> bool:
        """Apply the switches a form showed; one it didn't show keeps its saved value, so
        it isn't switched off unseen. Records a line in Activity only when one changed."""
        assert ctx.mcp_oauth is not None
        current = await blocking(ctx.mcp_oauth.features_of, grant_id)
        features = chosen_features(form, current)
        never_asked = current["teamwork"] and not current[TEAMWORK_TICKED]
        if never_asked and not features["teamwork"]:
            # The box was shown unticked unless the app uses it: left alone, it says nothing,
            # and another change on the card must not turn the tools off.
            used = ctx.teamwork is not None and await blocking(
                ctx.teamwork.used_by, email, grant_id
            )
            features["teamwork"] = not used
        if features == current:
            return True
        if not await blocking(ctx.mcp_oauth.set_features, grant_id, email, features):
            return False
        audit_owner(
            "oauth_features",
            grant=grant_id[-5:],
            client=names.get(grant_id, "an assistant"),
            off=switches_off(features),
        )
        return True

    async def oauth_grant_features(request: Request, form: dict[str, str]) -> Response:
        """The owner changes one assistant's access level and extras (its card in Connections)."""
        email = str(request.session.get("owner") or "")
        grant_id = form.get("grant_id") or ""
        back = "/connections#assistants"
        if ctx.mcp_oauth is None:
            return action_done(request, "error", "That assistant is not connected.", back)
        before = {g.id: g for g in await blocking(ctx.mcp_oauth.list_grants, email)}
        names = {g.id: g.client_name for g in before.values()}
        if grant_id not in names:
            return action_done(request, "error", "That assistant is not connected.", back)
        # The assistant card saves on each change and sends the access level along with the
        # extras. The level goes through the same check and set_role as /oauth/grants/role,
        # and only a real change goes in the audit log.
        role = form.get("role")
        role_changed = False
        if role is not None:
            if role not in APP_ROLES:
                return action_done(request, "error", "Choose what this assistant may do.", back)
            if not await blocking(ctx.mcp_oauth.set_role, grant_id, email, role):
                return action_done(request, "error", "That assistant is not connected.", back)
            if before[grant_id].role != role:
                role_changed = True
                audit_owner("oauth_role", grant=grant_id[-5:], role=role, client=names[grant_id])
        if not await save_features(email, grant_id, form, names):
            return action_done(request, "error", "That assistant is not connected.", back)
        name = names[grant_id]
        if role is not None and role_changed:
            saved = f"Saved. {name} is now {ROLE_LABELS[role]} from its next call."
            return action_done(request, "ok", saved, back)
        return action_done(request, "ok", f"Saved. {name}'s next call uses these settings.", back)

    async def notifications_save(request: Request, form: dict[str, str]) -> Response:
        """The person turns emails about new access requests on or off for themselves."""
        back = "/settings#notifications"
        if ctx.notifier is None:
            return action_done(request, "error", "Email is not set up on this server.", back)
        on = form.get("requests") == "on"
        await blocking(ctx.notifier.set_enabled, on)
        audit_owner("notify_requests", state="on" if on else "off")
        message = (
            "Saved. You get an email when an assistant asks for access."
            if on
            else "Saved. No more emails about access requests."
        )
        return action_done(request, "ok", message, back)

    async def lease_save(request: Request, form: dict[str, str]) -> Response:
        """The person chooses how long an assistant keeps a task it does not renew."""
        back = "/connections#lease"
        if ctx.tasks is None:
            return action_done(request, "error", "Tasks are not set up on this server.", back)
        email = str(request.session.get("owner") or "")
        typed = (form.get("minutes") or "").strip()
        minutes = int(typed) if typed.isascii() and typed.isdigit() and len(typed) < 6 else 0
        try:
            await blocking(ctx.tasks.set_lease_minutes, email, minutes)
        except MailboxError as exc:
            return action_done(request, "error", exc.message, back)
        audit_owner("task_lease", minutes=str(minutes))
        return action_done(request, "ok", f"Saved. A task is held for {minutes} minutes.", back)

    async def role_save(request: Request, form: dict[str, str]) -> Response:
        """The owner creates a named role, or replaces the one with the same name."""
        back = "/connections#roles"
        if ctx.agent_roles is None:
            return action_done(request, "error", "File lists are not set up on this server.", back)
        submitted = await request.form()
        items = [str(v) for v in submitted.getlist("item")]
        attachment_types = [str(v) for v in submitted.getlist("attachment_type")]

        def save() -> AgentRole:
            # The New role form must not replace a role: two names can share an address
            # ("Research Reader" and "research_reader"), and the older one may be in use.
            taken = form.get("new") and ctx.agent_roles.get(slugify(form.get("name") or ""))
            if taken:
                raise AgentRoleError(
                    f"You already have the file list {taken.name}, and this name would get the "
                    "same address. Change that list instead, or pick another name.",
                    "name",
                )
            # Only a form that showed the box changes the mailbox switch: an unticked box
            # is absent, so without the marker a page that never offered it (loaded before
            # the switch existed, or the mailbox is not set up) would turn it off unseen.
            current = ctx.agent_roles.get(form.get("slug") or "")
            if ctx.mailbox is not None and form.get("mailbox_shown"):
                mailbox = form.get("mailbox") == "on"
            else:
                mailbox = current is not None and current.mailbox
            # The same for the attachment boxes: only a form that showed them sets them.
            attachments: dict[str, object] | None = None
            if ctx.mailbox is not None and form.get("attachments_shown"):
                try:
                    max_mb = int(form.get("attachment_max_mb") or DEFAULT_ATTACHMENT_MAX_MB)
                except ValueError:
                    max_mb = 0
                attachments = {
                    "send": form.get("attachments_send") == "on",
                    "read": form.get("attachments_read") == "on",
                    "types": attachment_types,
                    "max_mb": max_mb,
                }
            return ctx.agent_roles.save(
                form.get("name") or "",
                form.get("level") or "",
                items,
                ctx.allowlist.entries(),
                slug=form.get("slug") or "",
                mailbox=mailbox,
                attachments=attachments,
            )

        try:
            role = await blocking(save)
        except AgentRoleError as exc:
            box = f"role-{exc.field}-{form.get('slug') or 'new'}" if exc.field else ""
            return action_done(request, "error", str(exc), back, field=box)
        # The scope guard caches each role's part of the list.
        ctx.on_allowlist_change()
        audit_owner(
            "role_save",
            name=role.name,
            level=role.level,
            count=str(len(role.items)),
            mailbox="on" if role.mailbox else "off",
            attachments=",".join(sorted(role.attachment_permissions())) or "off",
        )
        if form.get("new"):
            # A new role does nothing until an assistant connects to its address, so the
            # page lands on its card, where the address and the steps are.
            return action_done(
                request,
                "ok",
                f"Created the file list {role.name}. Next, add its address to an assistant: "
                "the steps are on its card.",
                f"/connections#role-card-{role.slug}",
            )
        return action_done(
            request, "ok", f"Saved the file list {role.name}. Its next call uses these files.", back
        )

    async def role_delete(request: Request, form: dict[str, str]) -> Response:
        back = "/connections#roles"
        slug = form.get("slug") or ""
        role = None if ctx.agent_roles is None else await blocking(ctx.agent_roles.get, slug)
        if role is None:
            return action_done(request, "error", "That file list was not found.", back)
        # Connections made through the role end with it, and they end first: a later role
        # with the same name must not hand them its files and level without anyone
        # approving that. If one cannot be ended the role stays, so nothing is left bound
        # to a name that is free again.
        ended = 0
        if ctx.mcp_oauth is not None:
            email = str(request.session.get("owner") or "")
            try:
                # revoke_all, not list_grants: an approval whose app has not exchanged its
                # code yet is not listed, and must end too.
                ended, failed = await blocking(ctx.mcp_oauth.revoke_all, email, agent_role=slug)
                if failed:
                    raise RuntimeError("a connection could not be ended")
            except Exception:
                logger.warning("could not end a role's connections", exc_info=True)
                return action_done(
                    request,
                    "error",
                    "The file list was not deleted: an assistant connected through it could not "
                    "be disconnected. Try again.",
                    back,
                )
        if not await blocking(ctx.agent_roles.delete, slug):
            return action_done(request, "error", "That file list was not found.", back)
        ctx.on_allowlist_change()
        audit_owner("role_delete", name=role.name)
        if ended:
            audit_owner("role_delete_disconnected", name=role.name, count=str(ended))
        done = "Deleted the file list. Assistants using its address are refused."
        if ended:
            done = (
                f"Deleted the file list and disconnected the {ended} assistant"
                f"{'' if ended == 1 else 's'} that used it."
            )
        return action_done(request, "ok", done, back)

    async def oauth_grant_rename(request: Request, form: dict[str, str]) -> Response:
        """The owner gives one of their connected apps a name of their own ("Grok Bot"
        instead of the "Cursor" it registered as). Empty goes back to the app's name."""
        email = str(request.session.get("owner") or "")
        grant_id = form.get("grant_id") or ""
        back = f"/connections#app-{grant_id}" if grant_id else "/connections#assistants"
        if ctx.mcp_oauth is None:
            return action_done(request, "error", "That assistant is not connected.", back)
        before = {g.id: g.client_name for g in await blocking(ctx.mcp_oauth.list_grants, email)}
        shown = await blocking(ctx.mcp_oauth.set_label, grant_id, email, form.get("name"))
        if shown is None:
            return action_done(request, "error", "That assistant is not connected.", back)
        if ctx.mailbox is not None:
            try:
                await blocking(ctx.mailbox.relabel_assistant, email, grant_id, shown)
            except Exception:  # noqa: BLE001 - the new name is saved either way
                kit.logger.warning("could not rename an assistant on its pairings", exc_info=True)
        old = before.get(grant_id, "an assistant")
        if shown != old:
            audit_owner("oauth_rename", grant=grant_id[-5:], client=old, label=shown)
        return action_done(request, "ok", f"Saved. It is now called {shown}.", back)

    async def revoke_oauth_grant(request: Request, form: dict[str, str]) -> Response:
        grant_id = form.get("grant_id") or ""
        if ctx.mcp_oauth is None or not await blocking(
            ctx.mcp_oauth.revoke, grant_id, email=str(request.session.get("owner") or "")
        ):
            return action_done(
                request, "error", "That connection was not found.", "/connections#assistants"
            )
        audit_owner("oauth_revoke", app=app_tag(grant_id))
        return action_done(
            request,
            "ok",
            "Disconnected the assistant. It can no longer open anything here.",
            "/connections#assistants",
        )

    async def wag_trust(request: Request, form: dict[str, str]) -> Response:
        """The owner trusts a platform's agent issuer (Workload Authorization Grants): its
        agents then connect with their own identity, as the chosen role, with no Allow."""
        email = str(request.session.get("owner") or "")
        back = "/connections#agent-identity"
        if ctx.mcp_oauth is None or not ctx.mcp_oauth.wag_on:
            return action_done(request, "error", "Agent identity is turned off here.", back)
        role = form.get("role") or DEFAULT_APP_ROLE
        agent_role = (form.get("agent_role") or "").strip() or None
        if agent_role is not None and (
            ctx.agent_roles is None or await blocking(ctx.agent_roles.get, agent_role) is None
        ):
            return action_done(request, "error", "That file list was not found.", back)
        try:
            grant = await blocking(
                ctx.mcp_oauth.trust_issuer,
                email,
                form.get("issuer") or "",
                role,
                None,
                [form.get("agents") or ""],
                agent_role,
            )
        except WagError as exc:
            return action_done(request, "error", exc.description, back)
        audit_owner(
            "wag_trust",
            app=app_tag(grant.id),
            client=grant.client_name,
            role=role,
            agents=str(len(grant.wag_agents)) if grant.wag_agents else "all",
        )
        return action_done(
            request,
            "ok",
            f"Trusted. Now set aud_tenant to {grant.wag_tenant} on the platform’s credential.",
            f"/connections#app-{grant.id}",
        )

    def _revoke_everything(email: str) -> tuple[int, int, int]:
        """Every connected app and terminal of `email`, and approvals not yet used.
        Ending an app also ends its pairings with your other assistants and deletes its
        wake-up (mcp_oauth.on_revoke). Pairings with other people, and what is on Files
        and Sharing, are left as they are: those are people, not assistants.
        Returns (apps, terminals, failed)."""
        apps = terminals = failed = 0
        if ctx.mcp_oauth is not None:
            apps, failed = ctx.mcp_oauth.revoke_all(email)
        feature = getattr(ctx, "terminal", None)
        if feature is not None:
            for terminal in feature.terminals.for_person(email):
                try:
                    if feature.terminals.revoke(email, terminal.id):
                        terminals += 1
                except Exception:
                    failed += 1
                    logger.warning("could not disconnect one terminal")
        return apps, terminals, failed

    async def revoke_all(request: Request, form: dict[str, str]) -> Response:
        """The emergency stop: disconnect every assistant at once."""
        email = str(request.session.get("owner") or "")
        apps, terminals, failed = await blocking(_revoke_everything, email)
        audit_owner(
            "revoke_all",
            "error" if failed else "allow",
            apps=str(apps),
            terminals=str(terminals),
            failed=str(failed) if failed else None,
        )
        parts = [f"{apps} assistant{'' if apps == 1 else 's'}"]
        if terminals:
            parts.append(f"{terminals} terminal{'' if terminals == 1 else 's'}")
        if failed:
            return action_done(
                request,
                "error",
                f"Disconnected {' and '.join(parts)}, but {failed} could not be disconnected "
                "right now. Try again in a moment.",
                "/connections#assistants",
            )
        return action_done(
            request,
            "ok",
            f"Disconnected {' and '.join(parts)}. They can no longer open anything "
            "here; each one has to sign in and be allowed again.",
            "/connections#assistants",
        )

    return SettingsPages(
        files_page=files_page,
        files_counts=files_counts,
        sharing_hub=sharing_hub,
        activity_hub=activity_hub,
        settings_page=settings_page,
        moved=moved,
        bridge_webhook=bridge_webhook,
        events_action=events_action,
        bridge_decide=bridge_decide,
        bridge_invite=bridge_invite,
        checkout_release=checkout_release,
        bridge_join=bridge_join,
        oauth_grant_role=oauth_grant_role,
        oauth_grant_features=oauth_grant_features,
        notifications_save=notifications_save,
        lease_save=lease_save,
        role_save=role_save,
        role_delete=role_delete,
        oauth_grant_rename=oauth_grant_rename,
        revoke_oauth_grant=revoke_oauth_grant,
        revoke_all=revoke_all,
        wag_trust=wag_trust,
    )

"""What "Download my data" (Settings) hands over: one person's own records, as JSON.

Every field is named here. Nothing is copied out of a stored record as it is, so a record
that gains a secret does not gain one in this file. Left out on purpose: sign-in tokens,
Vault values, API key values, wake-up addresses (their path can be a secret) and the
contents of files. tests/test_account_pages.py seeds such values and looks for them.
"""

from collections.abc import Callable, Iterable
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .limits import text as limit_text
from .org_activity import Filter
from .orgs import chain, node
from .store import utc_now

if TYPE_CHECKING:
    from .dashboard_context import DashboardContext

FORMAT = 1
MESSAGES_MAX = 2000
NOT_INCLUDED = (
    "Sign-in tokens, Vault values and API key values are left out, and so are the contents "
    "of files: those are in your Google Drive, OneDrive and Notion. Items in the Vault are "
    "listed by name."
)


def _pick(row: Any, *fields: str) -> dict[str, Any]:
    source = asdict(row) if is_dataclass(row) and not isinstance(row, type) else dict(row)
    return {name: source[name] for name in fields if source.get(name) not in (None, "", [], ())}


def _picked(rows: Iterable[Any], *fields: str) -> list[dict[str, Any]]:
    return [_pick(row, *fields) for row in rows]


def _day(seconds: float) -> str | None:
    if not seconds:
        return None
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds")


_ITEM = ("id", "name", "mime_type", "granted_at", "audience", "expires_at", "access")


def account_data(ctx: "DashboardContext", email: str) -> dict[str, Any]:
    """Everything below reads as `email` (`current_actor` is set by the page)."""
    out: dict[str, Any] = {
        "format": FORMAT,
        "made_at": utc_now(),
        "account": email,
        "not_included": NOT_INCLUDED,
        "could_not_be_read": [],
    }

    def part(name: str, read: Callable[[], Any]) -> None:
        try:
            out[name] = read()
        except Exception:  # noqa: BLE001 - one part must not cost the person the rest
            out["could_not_be_read"].append(name)

    def allowed() -> dict[str, Any]:
        lists = {"google_drive": _picked(ctx.allowlist.entries().values(), *_ITEM)}
        for name in (
            "notion",
            "onedrive",
            "twitter",
            "gmail",
            "google_calendar",
            "outlook",
            "outlook_calendar",
        ):
            service = getattr(ctx, name)
            if service is not None:
                lists["x" if name == "twitter" else name] = _picked(
                    service.allowlist.entries().values(), *_ITEM
                )
        return lists

    def services() -> list[dict[str, Any]]:
        return [
            {
                "name": row["connection"].name,
                "connected": bool(row["connected"]),
                "account": row.get("detail"),
            }
            for row in ctx.connection_rows()
        ]

    def assistants() -> list[dict[str, Any]]:
        grants = ctx.mcp_oauth.list_grants(email) if ctx.mcp_oauth is not None else []
        rows = []
        subscriptions = ctx.events.subscriptions(email) if ctx.events is not None else []
        for g in grants:
            hook = ctx.mailbox.get_webhook(email, g.id) if ctx.mailbox is not None else {}
            url = hook.get("url")
            rows.append(
                {
                    "id": g.id,
                    "name": g.client_name,
                    "access_level": g.role,
                    "file_list": g.agent_role,
                    "hours": [w.words() for w in g.hours.windows],
                    "features": sorted(g.features) if g.features else [],
                    "connected_at": g.created_at,
                    "last_used": g.last_used,
                    "wake_up_host": urlsplit(url).hostname if url else None,
                    "event_subscriptions": [
                        {"event": s["event"], "host": s["host"], "until": s["until"]}
                        for s in subscriptions
                        if s["grant"] == g.id
                    ],
                }
            )
        return rows

    def limits() -> list[dict[str, Any]]:
        assert ctx.limits is not None
        every = ctx.limits.read_all(email)
        used = ctx.limits.used(email, every)
        return [
            {
                "on": name,
                "limit": limit_text(limit) if limit is not None else None,
                "used": used.get(name, {}),
                "started_at": _day(limit.started_at) if limit is not None else None,
            }
            for name, limit in every.items()
        ]

    def pairings() -> list[dict[str, Any]]:
        assert ctx.mailbox is not None
        return _picked(
            ctx.mailbox.list_links(email)["links"],
            "link_id",
            "status",
            "same_account",
            "peer_email",
            "assistants",
            "created_at",
        )

    def keys() -> list[dict[str, Any]]:
        assert ctx.keys is not None
        return [
            {
                **_pick(key, "id", "name", "description", "limit", "daily_cap", "locked", "state"),
                "base_url": key.base_url,
                "endpoints": [
                    _pick(e, "method", "path", "status", "source", "description", "calls")
                    for e in ctx.keys.endpoints(key.id)
                ],
            }
            for key in ctx.keys.saved()
        ]

    def terminals() -> list[dict[str, Any]]:
        assert ctx.terminal is not None
        keys = ctx.terminal.sealing_keys
        return [
            {
                **_pick(t, "id", "name", "hostname", "os", "version"),
                "tool_role": t.role_id,
                "connected_at": _day(t.created_at),
                "last_seen": _day(t.last_seen),
                "sealing_key": (keys.read(t.id) or {}).get("seal_key"),
            }
            for t in ctx.terminal.terminals.for_person(email)
        ]

    def organizations() -> list[dict[str, Any]]:
        places = [(a.org, a.me) for a in ctx.orgs.mine(email)[0]]
        places += [(org, mid) for org, mids in ctx.orgs.left(email) for mid in mids]
        # Someone who left and came back has more than one place in it.
        for org, _ in list(places):
            places += [(org, m) for m, f in org["former"].items() if f["email"] == email]
        out, seen = [], set()
        for org, mid in places:
            if (org["id"], mid) in seen:
                continue
            seen.add((org["id"], mid))
            me = node(org, mid) or {}
            log = ctx.orgs.activity
            out.append(
                {
                    "name": org["name"],
                    "left_at": _day(me["left"]) if "left" in me else None,
                    "title": me["title"],
                    "joined_at": _day(me["joined"]),
                    "who_can_see_you": [org["members"][m]["email"] for m in chain(org, mid)],
                    "assigned": [c["name"] for c in me["conns"].values() if not c["ended"]],
                    "looked_at_by": [
                        {
                            "who": (node(org, v["by"]) or {}).get("email"),
                            "what": v["what"],
                            "at": _day(v["received"]),
                        }
                        for v in log.views(org["id"], mid, limit=2000)
                    ],
                    "activity": [
                        {
                            "at": _day(r["ts"]),
                            "connection": me["conns"].get(r["c"], {}).get("name"),
                            "action": r["a"],
                            "outcome": r["d"],
                            "item": r["name"] or r.get("k"),
                        }
                        for r in log.find(org, Filter(frozenset({mid})))
                        if "stopped" not in r
                    ],
                }
            )
        return out

    part("first_signed_in", lambda: ctx.directory.created_at(email) if ctx.directory else None)
    part("services", services)
    part("allowed", allowed)
    if ctx.ext_allowlist is not None:
        shared = ctx.ext_allowlist
        part("shared_with_people", lambda: _picked(shared.entries().values(), *_ITEM))
    part("assistants", assistants)
    if ctx.limits is not None:
        part("limits", limits)
    if ctx.agent_roles is not None:
        part(
            "file_lists",
            lambda: _picked(
                ctx.agent_roles.all(), "slug", "name", "level", "items", "mailbox", "created_at"
            ),
        )
    if ctx.mailbox is not None:
        box = ctx.mailbox
        part("pairings", pairings)
        part(
            "messages_between_assistants",
            lambda: _picked(
                box.owner_messages(email, limit=MESSAGES_MAX),
                "msg_id",
                "thread_id",
                "from",
                "to",
                "subject",
                "body",
                "created_at",
                "read_at",
            ),
        )
    if ctx.asks is not None:
        part(
            "questions_with_people",
            lambda: _picked(
                ctx.asks.views(email),
                *("id", "person", "asked_you", "status", "at", "question", "answer"),
            ),
        )
    if ctx.orgs is not None:
        part("organizations", organizations)
    if ctx.item_vault is not None:
        part(
            "vault_items",
            lambda: _picked(
                ctx.item_vault.items(),
                "id",
                "name",
                "description",
                "kind",
                "filename",
                "size",
                "created_at",
                "updated_at",
                "expires_at",
                "reads",
                "last_read_at",
                "last_read_by",
            ),
        )
    if ctx.tasks is not None:
        part("tasks", lambda: ctx.tasks.overview(email))
        part("minutes_a_task_is_held", lambda: ctx.tasks.lease_minutes(email))
    if ctx.handoffs is not None:
        part("handoffs", lambda: ctx.handoffs.export(email))
    if ctx.clocks is not None:
        part("alarms", lambda: ctx.clocks.overview(email))
    if ctx.monitors is not None:
        part("watches", lambda: ctx.monitors.overview(email))
    if ctx.keys is not None:
        part("api_keys", keys)
    if ctx.drops is not None:
        part(
            "files_sent_to_you",
            lambda: _picked(
                ctx.drops.received(limit=None), "id", "name", "size", "from", "at", "expires_at"
            ),
        )
    if ctx.terminal is not None:
        part("computers", terminals)
        part(
            "tool_roles",
            lambda: _picked(ctx.terminal.roles.all(email), "id", "name", "description"),
        )
        part(
            "blocked_calls_asked_about",
            lambda: _picked(
                ctx.terminal.requests.all(email),
                *("id", "terminal", "agent", "tool", "programs", "created_at"),
                *("answer", "answered_at", "answered_in", "role_name", "added"),
            ),
        )
    part(
        "access_requests",
        lambda: _picked(
            ctx.requests.recent(1000),
            "id",
            "status",
            "tool",
            "token_name",
            "file_id",
            "file_name",
            "description",
            "reason",
            "created_at",
            "decided_at",
        ),
    )
    if ctx.notifier is not None:
        part("email_about_requests", lambda: bool(ctx.notifier.enabled()))
    if ctx.pusher is not None:
        part("browsers_with_notifications", lambda: len(ctx.pusher.subscriptions(email).all()))
    part("activity", lambda: list(ctx.activity.recent()))
    return out

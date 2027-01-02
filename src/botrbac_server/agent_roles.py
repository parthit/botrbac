"""Named roles: a named part of the owner's allowed files, with its own ceiling.

A connected app already has a level (read only, read and edit, full) and reaches
everything on its owner's allowlist. A named role is narrower. The owner defines it on
the dashboard: a name, a level, and which allowlisted items it covers. An agent uses it
by connecting to `/mcp/role/<slug>` instead of `/mcp`.

A role only ever narrows the connection it is used through:

- the level is the lower of the connection's level and the role's;
- the files are the allowlist entries the role lists, so an item taken off the allowlist
  is gone from every role, and a role can never reach what the allowlist does not hold;
- only the tools for this person's own Drive files are offered (policy.AGENT_ROLE_TOOLS).
  Access requests and other people's shared files are not part of a role.
- the mailbox is off unless the owner turns it on for the role (`mailbox`). Then a
  connected app using the role may pair with, and exchange short text with, this person's
  other assistants, and with nobody else (policy.AGENT_ROLE_MAIL_TOOLS; the mailbox
  narrows itself for such a caller, see `Assistant.scoped` in bridge/common.py). Messages
  are the one way anything crosses between two roles: their text, and the files one
  assistant passes the other to read (bridge/passing.py).

The owner can also mark allowlisted items for every assistant (`AgentRoles.shared`, set on
Files, Allowed). Every role reaches those too, at its own level, so common files are not
added to each role by hand. That list is kept beside the roles, signed like them, and one
that is missing or cannot be read adds nothing.

A role that does not exist, or whose record cannot be read, refuses the call: a missing
record is never treated as "no narrowing".

An app that signs in through a role's address gets a connection for that role only
(mcp_oauth.py records the role on the grant). Its tokens are refused on plain `/mcp` and
on every other role, and an app connected to plain `/mcp` is refused on a role's
address. So the role holds against someone who has copied the token, not only against an
agent configured with the address. Pre-shared `API_TOKENS` are not connections and
cannot be bound: on a role's address they are narrowed, and they still work on `/mcp`.
"""

import json
import logging
import re
from collections.abc import Collection, Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace

import anyio.to_thread
from starlette.types import ASGIApp, Receive, Scope, Send

from .audit import audit_auth_failure
from .auth import ROLE_PATH_PARAM, Principal, current_principal
from .auth import ROLE_SLUG as SLUG
from .config import Role
from .jsontext import json_object
from .store import AGENT_ROLES_KEY, KeyValueStore, utc_now

logger = logging.getLogger(__name__)

__all__ = ["ROLE_PATH_PARAM", "SLUG"]
_ITEM_ID = re.compile(r"^[A-Za-z0-9_-]{1,200}\Z")
MAX_NAME = 40
MAX_ROLES = 20
MAX_ROLE_ITEMS = 200
# The items every role reaches: one more field in the roles hash, so it is signed like a
# role. The name cannot be a slug, so it is never read as one.
EVERYONE_FIELD = "*everyone"
MAX_SHARED_ITEMS = 1000
AUDIENCES = ("everyone", "roles", "none")
# Files on mailbox messages (bridge/attachments.py): the kinds a role may open, and the
# sizes its owner can choose as its largest, in MB.
ATTACHMENT_GROUPS = ("text", "documents", "images", "markup")
DEFAULT_ATTACHMENT_GROUPS = ("text", "documents", "images")
ATTACHMENT_MAX_MB_CHOICES = (1, 5, 10)
DEFAULT_ATTACHMENT_MAX_MB = 10

# Lowest first. A role's level is a ceiling: the call runs at the lower of the two.
_LEVELS: tuple[Role, ...] = (Role.VIEWER, Role.EDITOR, Role.ADMIN)


def narrowed(level: Role, ceiling: Role | str) -> Role:
    """The lower of a connection's level and a role's. An unknown ceiling is read only."""
    try:
        cap = Role(ceiling)
    except ValueError:
        cap = Role.VIEWER
    return _LEVELS[min(_LEVELS.index(Role(level)), _LEVELS.index(cap))]


def slugify(name: str) -> str:
    """`Research Reader` -> `research-reader`. Empty when nothing usable is left."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")[:32].strip("-")
    return slug if SLUG.fullmatch(slug) else ""


class AgentRoleError(Exception):
    """A role could not be saved. The message is written for the owner; `field` names the box
    it is about ("name" or "items"), if it is about one."""

    def __init__(self, message: str, field: str = "") -> None:
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class AgentRole:
    slug: str
    name: str
    level: str
    items: tuple[str, ...]
    created_at: str = field(default_factory=utc_now)
    # Whether an app connected through this role may message the owner's other assistants.
    mailbox: bool = False
    # Files on those messages, each off until the owner turns it on (and only with
    # `mailbox`): attaching them, opening them, which kinds it may open, and how large.
    attachments_send: bool = False
    attachments_read: bool = False
    attachment_types: tuple[str, ...] = DEFAULT_ATTACHMENT_GROUPS
    attachment_max_mb: int = DEFAULT_ATTACHMENT_MAX_MB

    def attachment_permissions(self) -> frozenset[str]:
        """policy.ATTACHMENT_PERMISSIONS this role holds: none without its mailbox."""
        if not self.mailbox:
            return frozenset()
        return frozenset(
            name
            for name, on in (
                ("attachments:send", self.attachments_send),
                ("attachments:read", self.attachments_read),
            )
            if on
        )

    def to_json(self) -> str:
        return json.dumps(
            {
                "slug": self.slug,
                "name": self.name,
                "level": self.level,
                "items": list(self.items),
                "created_at": self.created_at,
                "mailbox": self.mailbox,
                "attachments_send": self.attachments_send,
                "attachments_read": self.attachments_read,
                "attachment_types": list(self.attachment_types),
                "attachment_max_mb": self.attachment_max_mb,
            },
            separators=(",", ":"),
        )

    @classmethod
    def from_json(cls, raw: str) -> "AgentRole":
        data = json_object(raw)
        slug = str(data["slug"])
        if SLUG.fullmatch(slug) is None:
            raise ValueError("bad role slug")
        level = str(data.get("level", ""))
        items = data.get("items") or []
        if not isinstance(items, list):
            raise ValueError("bad role items")
        return cls(
            slug=slug,
            name=str(data.get("name") or slug)[:MAX_NAME],
            # Anything unreadable is the lowest level, never the highest.
            level=level if level in {r.value for r in _LEVELS} else Role.VIEWER.value,
            items=tuple(str(i) for i in items if _ITEM_ID.fullmatch(str(i)))[:MAX_ROLE_ITEMS],
            created_at=str(data.get("created_at", "")),
            # Only a plain true turns it on: anything unreadable is off.
            mailbox=data.get("mailbox") is True,
            attachments_send=data.get("attachments_send") is True,
            attachments_read=data.get("attachments_read") is True,
            attachment_types=_attachment_types(data.get("attachment_types")),
            attachment_max_mb=_attachment_max_mb(data.get("attachment_max_mb")),
        )


def _attachment_types(value: object) -> tuple[str, ...]:
    """Known kinds only. A record from before attachments has none saved: the default."""
    if value is None:
        return DEFAULT_ATTACHMENT_GROUPS
    if not isinstance(value, list):
        return ()
    return tuple(g for g in ATTACHMENT_GROUPS if g in value)


def _attachment_max_mb(value: object) -> int:
    """One of the choices; anything else is the smallest, never the largest."""
    if value is None:
        return DEFAULT_ATTACHMENT_MAX_MB
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value in ATTACHMENT_MAX_MB_CHOICES
    ):
        return value
    return min(ATTACHMENT_MAX_MB_CHOICES)


class AgentRoles:
    """One person's named roles: a hash of AgentRole records, keyed by slug."""

    def __init__(self, store: KeyValueStore, key: str = AGENT_ROLES_KEY):
        self.store = store
        self.key = key

    def all(self) -> list[AgentRole]:
        roles: list[AgentRole] = []
        for slug, raw in self.store.hgetall(self.key).items():
            if slug == EVERYONE_FIELD:
                continue
            try:
                role = AgentRole.from_json(raw)
            except (ValueError, KeyError, TypeError):
                continue
            # A record filed under another slug is not that role.
            if role.slug == slug:
                roles.append(role)
        return sorted(roles, key=lambda r: r.name.lower())

    def get(self, slug: str) -> AgentRole | None:
        if SLUG.fullmatch(slug or "") is None:
            return None
        raw = self.store.hget(self.key, slug)
        if not raw:
            return None
        try:
            role = AgentRole.from_json(raw)
        except (ValueError, KeyError, TypeError):
            return None
        return role if role.slug == slug else None

    def save(
        self,
        name: str,
        level: str,
        items: Iterable[str],
        allowlisted: Collection[str],
        slug: str = "",
        mailbox: bool = False,
        attachments: dict[str, object] | None = None,
    ) -> AgentRole:
        """Create the role, or replace the one with the same slug. `allowlisted` is the
        owner's allowlist right now: a role can only list items that are on it.

        With `slug`, that existing role is changed and `name` is only what it is called:
        the slug is the role's address and what its connections are bound to, so a rename
        never moves it."""
        name = " ".join(name.split())[:MAX_NAME]
        if slug:
            if self.get(slug) is None:
                raise AgentRoleError("That file list no longer exists.")
            if not slugify(name):
                raise AgentRoleError("Give the file list a name with letters or numbers.", "name")
            clash = next(
                (
                    r
                    for r in self.all()
                    if r.slug != slug and slugify(name) in (r.slug, slugify(r.name))
                ),
                None,
            )
            if clash is not None:
                raise AgentRoleError(f"You already have a file list called {clash.name}.", "name")
        else:
            slug = slugify(name)
        if not slug:
            raise AgentRoleError("Give the file list a name with letters or numbers.", "name")
        if level not in {r.value for r in _LEVELS}:
            raise AgentRoleError("Choose what this file list may do.")
        chosen = tuple(dict.fromkeys(i for i in items if i in allowlisted))
        if not chosen:
            raise AgentRoleError(
                "Choose at least one allowed file or folder for this list.", "items"
            )
        if len(chosen) > MAX_ROLE_ITEMS:
            raise AgentRoleError(f"A file list can hold at most {MAX_ROLE_ITEMS} items.")
        existing = self.get(slug)
        saved = sum(1 for field in self.store.hgetall(self.key) if field != EVERYONE_FIELD)
        if existing is None and saved >= MAX_ROLES:
            raise AgentRoleError(f"You can have at most {MAX_ROLES} file lists. Delete one first.")
        role = AgentRole(slug=slug, name=name, level=level, items=chosen, mailbox=bool(mailbox))
        if attachments is not None:
            role = _with_attachments(role, attachments)
        elif existing is not None:
            # A form that did not show the attachment boxes leaves them as they were.
            role = replace(
                role,
                attachments_send=existing.attachments_send,
                attachments_read=existing.attachments_read,
                attachment_types=existing.attachment_types,
                attachment_max_mb=existing.attachment_max_mb,
            )
        if existing is not None:
            role = replace(role, created_at=existing.created_at)
        self.store.hset(self.key, slug, role.to_json())
        return role

    def shared(self, *, listed: bool = False) -> tuple[str, ...]:
        """The items every role reaches. Anything missing or unreadable is nothing.
        `listed`: take them from the read `all()` makes, for a page that shows both."""
        raw = (
            self.store.hgetall(self.key).get(EVERYONE_FIELD)
            if listed
            else self.store.hget(self.key, EVERYONE_FIELD)
        )
        if not raw:
            return ()
        try:
            data = json.loads(raw)
        except ValueError:
            return ()
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return ()
        found = dict.fromkeys(str(i) for i in items if _ITEM_ID.fullmatch(str(i)))
        return tuple(found)[:MAX_SHARED_ITEMS]

    def effective(self, slug: str) -> AgentRole | None:
        """The role as a call runs under it: its own items plus the ones for every
        assistant. Both are still only allowlist entries (the scope guard cuts them down)."""
        role = self.get(slug)
        if role is None:
            return None
        return replace(role, items=tuple(dict.fromkeys([*role.items, *self.shared()])))

    def set_audience(
        self,
        item_ids: Iterable[str],
        audience: str,
        allowlisted: Collection[str],
        slugs: Iterable[str] = (),
    ) -> int:
        """Say who can use these allowlisted items. Returns how many items it covered.

        - "everyone": every role reaches them. What each role lists is left alone.
        - "roles": exactly the roles in `slugs` list them, and they are not for everyone.
        - "none": no role lists them and they are not for everyone, so only an assistant
          connected without a role reaches them.

        Everything is checked before anything is written. The writes are not locked
        against each other: only the owner makes them, from the dashboard, and two saves
        at the same moment can lose one of them but never widen an item past what one of
        the two asked for."""
        ids = tuple(dict.fromkeys(i for i in item_ids if i in allowlisted))
        if not ids:
            raise AgentRoleError("Tick at least one allowed item first.")
        if audience not in AUDIENCES:
            raise AgentRoleError("Choose who can use the items.")
        roles = self.all()
        shared = self.shared()
        if audience == "everyone":
            together = tuple(dict.fromkeys([*shared, *ids]))
            if len(together) > MAX_SHARED_ITEMS:
                raise AgentRoleError(
                    f"At most {MAX_SHARED_ITEMS} items can be on all file lists. "
                    "Allow a folder instead of the files inside it."
                )
            self._save_shared(together)
            return len(ids)
        chosen = set(slugs) if audience == "roles" else set()
        if audience == "roles" and (not chosen or not chosen <= {r.slug for r in roles}):
            raise AgentRoleError("Choose at least one of your file lists.")
        changed: list[AgentRole] = []
        for role in roles:
            if role.slug in chosen:
                items = tuple(dict.fromkeys([*role.items, *ids]))
                if len(items) > MAX_ROLE_ITEMS:
                    raise AgentRoleError(
                        f"The file list {role.name} would hold more than {MAX_ROLE_ITEMS} items. "
                        "Allow a folder instead of the files inside it."
                    )
            else:
                items = tuple(i for i in role.items if i not in ids)
            if items != role.items:
                changed.append(replace(role, items=items))
        # Taken away first, so a failure part way never leaves an item wider than asked.
        if any(i in ids for i in shared):
            self._save_shared(tuple(i for i in shared if i not in ids))
        for role in sorted(changed, key=lambda r: r.slug in chosen):
            self.store.hset(self.key, role.slug, role.to_json())
        return len(ids)

    def _save_shared(self, items: tuple[str, ...]) -> None:
        if items:
            payload = json.dumps({"items": list(items)}, separators=(",", ":"))
            self.store.hset(self.key, EVERYONE_FIELD, payload)
        else:
            self.store.hdel(self.key, EVERYONE_FIELD)

    def made_at(self, slug: str) -> str | None:
        """When this file list was made: one made later under its name is another list."""
        role = self.get(slug)
        return None if role is None else role.created_at

    def delete(self, slug: str) -> bool:
        if self.get(slug) is None:
            return False
        self.store.hdel(self.key, slug)
        return True


def _with_attachments(role: AgentRole, chosen: dict[str, object]) -> AgentRole:
    """The role with the attachment choices of the owner's form."""
    types = chosen.get("types")
    picked = tuple(g for g in ATTACHMENT_GROUPS if isinstance(types, list | tuple) and g in types)
    size = chosen.get("max_mb")
    if not isinstance(size, int) or size not in ATTACHMENT_MAX_MB_CHOICES:
        raise AgentRoleError("Choose the largest file this list may open.")
    return replace(
        role,
        attachments_send=chosen.get("send") is True,
        attachments_read=chosen.get("read") is True,
        attachment_types=picked,
        attachment_max_mb=size,
    )


# The named role this call runs under, or None for a call to plain `/mcp`.
current_agent_role: ContextVar[AgentRole | None] = ContextVar("current_agent_role", default=None)


class AgentRoleMiddleware:
    """Runs inside the bearer middleware. For `/mcp/role/<slug>` it loads that role from
    the caller's own account and narrows the call to it, or refuses the request."""

    def __init__(self, app: ASGIApp, roles: AgentRoles):
        self.app = app
        self.roles = roles

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        slug = (scope.get("path_params") or {}).get(ROLE_PATH_PARAM)
        principal = current_principal.get()
        bound = None if principal is None else principal.bound_role
        # A connection works only at the address it was approved for: a role's on that
        # role, a plain one on `/mcp`. API tokens (no grant) are not connections.
        connection = principal is not None and principal.grant_id is not None
        if bound != slug and (connection or bound is not None):
            audit_auth_failure("role_mismatch", str(scope.get("path", ""))[:200])
            await _refused(
                send,
                "role_mismatch",
                "This connection was approved for another address. Sign in again from this one.",
            )
            return
        if slug is None:
            await self.app(scope, receive, send)
            return
        role: AgentRole | None = None
        if principal is not None:
            try:
                # The store read uses the caller's account (current_actor is copied in).
                role = await anyio.to_thread.run_sync(self.roles.effective, str(slug))
            except Exception:
                logger.warning("could not read a named role; refusing the call", exc_info=True)
        if principal is None or role is None:
            audit_auth_failure("unknown_role", str(scope.get("path", ""))[:200])
            await _refused(
                send,
                "unknown_role",
                "This account has no file list with that name. File lists are made in Connections.",
            )
            return
        reset_principal = current_principal.set(under_role(principal, role))
        reset_role = current_agent_role.set(role)
        try:
            await self.app(scope, receive, send)
        finally:
            current_agent_role.reset(reset_role)
            current_principal.reset(reset_principal)


def under_role(principal: Principal, role: AgentRole) -> Principal:
    """The caller as it is at that role's address: never more than either allows."""
    app = principal.grant_id is not None
    return replace(
        principal,
        role=narrowed(principal.role, role.level),
        agent_role=role.slug,
        role_mailbox=role.mailbox and app,
        role_attachments=role.attachment_permissions() if app else frozenset(),
    )


async def _refused(send: Send, error: str, message: str) -> None:
    # 403, not 404: an MCP client reads 404 on its endpoint as an expired session.
    body = json.dumps({"error": error, "message": message}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 403,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})

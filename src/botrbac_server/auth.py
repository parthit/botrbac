"""Bearer-token authentication as a pure ASGI middleware.

`/mcp` accepts two kinds of bearer, checked in this order:

1. A pre-shared `API_TOKENS` entry (constant-time hash compare). These are never
   looked up as OAuth tokens.
2. An opaque OAuth access token issued by this server's authorization server.

Anything else is 401. The `WWW-Authenticate` header points at the protected-resource
metadata (RFC 9728) so an OAuth client can discover the authorization server.
The dashboard session cookie is not read here.
"""

import hashlib
import hmac
import json
import os
import re
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

import anyio
import anyio.to_thread
from starlette.types import ASGIApp, Receive, Scope, Send

from .audit import app_tag, audit_auth_failure, token_tag
from .config import Role, TokenEntry
from .hours import ANY_TIME, Hours

if TYPE_CHECKING:
    from .limits import Held  # limits.py imports this module

# `/mcp/role/<slug>` (agent_roles.py): the route parameter and what a slug looks like.
ROLE_PATH_PARAM = "agent_role"
ROLE_SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?\Z")


@dataclass(frozen=True)
class Principal:
    token_name: str
    role: Role
    # The dashboard user this caller acts for. API tokens leave this empty; the
    # middleware fills in the admin. OAuth grants set the user who approved them.
    email: str | None = None
    # OAuth only: which approval (one per connected app) made this call, and the app's
    # name. Lets one person's Grok and Claude be told apart in the mailbox.
    grant_id: str | None = None
    client_name: str | None = None
    # Set when the call came in through a named role's address (agent_roles.py). `role`
    # above is then already the lower of the connection's and the named role's.
    agent_role: str | None = None
    # OAuth only: the named role this connection was approved for, when it signed in
    # through a role's address. It is then refused everywhere but that address.
    bound_role: str | None = None
    # Set with `agent_role`: the owner let that named role message their other assistants,
    # and this call is a connected app (a mailbox address is an app, so API tokens have none).
    role_mailbox: bool = False
    # Set with `agent_role`: which attachment permissions (policy.ATTACHMENT_PERMISSIONS)
    # the owner turned on for that named role. Empty for every role until they do.
    role_attachments: frozenset[str] = frozenset()
    # OAuth only: tools of the parts the owner switched off for this app (policy.FEATURES).
    tools_off: frozenset[str] = frozenset()
    # OAuth only: when the owner lets this app use what it has (hours.py).
    hours: Hours = ANY_TIME
    # OAuth only: how much its owner lets this app do, when they set that (limits.py).
    limits: "Held | None" = None
    # OAuth only: this person has had a handoff, so its tools are listed (tool_listing.py).
    handoffs: bool = False
    # WAG only (wag.py): which agent of a trusted issuer made this call, as the issuer
    # names it. For the activity log; never used to decide what the call may do.
    workload: str | None = None
    # OAuth only: the organization the owner assigned this connection to (orgs.py), whose
    # managers see that a call was made. Never used to decide what the call may do.
    org: str | None = None


current_principal: ContextVar[Principal | None] = ContextVar("current_principal", default=None)
# Which tenant's allowlist, vault and Drive client the current call uses. Every way in
# sets it: the bearer check below (an API token acts as OWNER_EMAIL) and `owner_only` on
# the dashboard. In a running app, a store read or Drive call with nobody set raises
# NoActorError: code that forgot to say whose data it wants gets nobody's, not the admin's.
current_actor: ContextVar[str | None] = ContextVar("current_actor", default=None)


def assistant_tag(principal: Principal) -> str:
    """One assistant, as requests, Activity and the Allowed list name it: its connection, or
    for an API token its name. An app that is connected again is another connection."""
    if principal.grant_id:
        return app_tag(principal.grant_id)
    return token_tag(principal.token_name)


def caller_tag() -> str | None:
    """The assistant making this call. None on the dashboard, and where nobody is calling."""
    principal = current_principal.get()
    return assistant_tag(principal) if principal is not None else None


class NoActorError(RuntimeError):
    """Per-person data was asked for and `current_actor` does not say whose."""

    def __init__(self) -> None:
        super().__init__("no account is set for this call (current_actor is unset)")


# Tests look into a built app from outside any request, as its admin, and set this
# (tests/conftest.py). Inside a request a missing actor raises even then.
unset_actor_outside_requests = False


def require_actor() -> str:
    """The account this call is for. Raises NoActorError when nobody said."""
    actor = current_actor.get()
    if actor:
        return actor
    from .observability import current_request_id

    if unset_actor_outside_requests and not current_request_id():
        return ""
    raise NoActorError


# While another person's assistant (or that person on the dashboard) reads the actor's
# Sharing list: that reader's email. It decides which shared items they may see.
current_guest: ContextVar[str | None] = ContextVar("current_guest", default=None)
# Between owner and reader in a cache key. An address may contain "|" (usable_email
# allows it), so this is not unambiguous by itself: two (owner, reader) pairs could run
# together only if an owner address had "|" after its "@", and no verified domain has one.
GUEST_PARTITION_SEP = "|"


def guest_partition(actor: str | None, guest: str | None) -> str:
    """The guest guard's cache key: one per (owner, reader)."""
    return f"{actor or ''}{GUEST_PARTITION_SEP}{guest or ''}"


OAuthResolver = Callable[[str], Principal | None]


def hash_token(token: str) -> str:
    # "surrogatepass": a string JSON let through but UTF-8 cannot hold (a lone surrogate)
    # hashes to something no token has, instead of raising.
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()


def verify_token(token: str, entries: Iterable[TokenEntry]) -> Principal | None:
    """Compare against every configured hash (no early exit) with a timing-safe check."""
    digest = hash_token(token)
    match: TokenEntry | None = None
    for entry in entries:
        if hmac.compare_digest(digest, entry.sha256) and match is None:
            match = entry
    if match is None:
        return None
    return Principal(token_name=match.name, role=match.role)


def extract_token(authorization: str | None) -> str | None:
    """Accept `Bearer <token>`. A bare token (no scheme, no spaces) is also accepted,
    because some MCP clients put the configured value into the header verbatim."""
    if not authorization:
        return None
    value = authorization.strip()
    if value.lower() == "bearer":
        return None
    scheme, _, rest = value.partition(" ")
    if rest:
        if scheme.lower() != "bearer":
            return None
        token = rest.strip()
    else:
        token = value
    if not token or " " in token:
        return None
    return token


class BearerAuthMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        tokens: Iterable[TokenEntry],
        exempt_paths: Iterable[str] = ("/health",),
        oauth_resolve: OAuthResolver | None = None,
        resource_metadata: str | None = None,
        owner_email: str | None = None,
    ):
        self.app = app
        self.tokens = tuple(tokens)
        self.exempt_paths = frozenset(exempt_paths)
        self.oauth_resolve = oauth_resolve
        self.resource_metadata = resource_metadata
        self.owner_email = owner_email

    def _metadata_for(self, scope: Scope) -> str | None:
        """A role's address points at that role's metadata, so the app asks for a
        connection to the role and not to the whole endpoint."""
        slug = (scope.get("path_params") or {}).get(ROLE_PATH_PARAM)
        if not self.resource_metadata or not isinstance(slug, str):
            return self.resource_metadata
        known = ROLE_SLUG.fullmatch(slug) is not None
        return role_metadata_url(self.resource_metadata, slug if known else None)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") in self.exempt_paths:
            await self.app(scope, receive, send)
            return

        header = _header(scope, b"authorization")

        token = extract_token(header)
        principal = verify_token(token, self.tokens) if token else None
        if principal is None and token and self.oauth_resolve is not None:
            # The resolver reads the store over the network; keep the event loop free.
            principal = await anyio.to_thread.run_sync(self.oauth_resolve, token)
        if principal is None:
            reason = "missing_token" if header is None else "invalid_token"
            # The refusal's Activity row is a store round trip too: off the loop, so a
            # run of bad tokens cannot hold up the requests of people who are signed in.
            # Shielded, so the row is kept when the caller has already gone away.
            # Who the caller says it is goes with it, so "who was this?" has an answer.
            agent = _header(scope, b"user-agent")
            country = _header(scope, b"x-vercel-ip-country") if os.environ.get("VERCEL") else None
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(
                    partial(
                        audit_auth_failure,
                        reason,
                        scope.get("path", ""),
                        agent=agent,
                        country=country,
                    )
                )
            await _unauthorized(send, reason, self._metadata_for(scope))
            return
        # Pre-shared API tokens are the admin's legacy bearer. OAuth already set email.
        if principal.email is None and self.owner_email:
            principal = Principal(
                token_name=principal.token_name, role=principal.role, email=self.owner_email
            )

        reset = current_principal.set(principal)
        reset_actor = current_actor.set(principal.email)
        try:
            await self.app(scope, receive, send)
        finally:
            current_actor.reset(reset_actor)
            current_principal.reset(reset)


def _header(scope: Scope, name: bytes) -> str | None:
    """The first header called `name` (lower case), or None when the caller sent none."""
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return bytes(value).decode("latin-1")
    return None


def role_metadata_url(resource_metadata: str, slug: str | None) -> str:
    """A named role's address is its own protected resource, with its own metadata."""
    return f"{resource_metadata}/role/{slug}" if slug else resource_metadata


def www_authenticate(reason: str, resource_metadata: str | None) -> bytes:
    """RFC 9728 discovery header. `resource_metadata` is the protected-resource URL.

    A missing token carries only that parameter. A presented but rejected token also
    carries `error="invalid_token"` (RFC 6750). Pre-shared API tokens never reach here.
    """
    params: list[str] = []
    if resource_metadata:
        params.append(f'resource_metadata="{resource_metadata}"')
    if reason != "missing_token":
        params.append('error="invalid_token"')
    if not params:
        return b'Bearer realm="scoped-drive-mcp"'
    return ("Bearer " + ", ".join(params)).encode("ascii")


async def _unauthorized(send: Send, reason: str, resource_metadata: str | None = None) -> None:
    body = json.dumps({"error": "unauthorized", "reason": reason}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"www-authenticate", www_authenticate(reason, resource_metadata)),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})

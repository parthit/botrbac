"""OAuth 2.1 authorization server for the MCP endpoint.

Grok Bot, Muse, and other remote MCP clients authenticate only with OAuth (PKCE S256,
RFC 8414 / RFC 7591 / RFC 9728, MCP authorization 2025-06-18). This module is
the authorization server and the protected-resource metadata. It does not replace
pre-shared `API_TOKENS` bearers; those are checked first in `BearerAuthMiddleware`
and never looked up here.

Only hashes of authorization codes, access tokens and refresh tokens are stored.
Redirect URIs are an exact allow list (no open redirects). Issued access tokens
work on `/mcp` only, only on the Drive of the person who approved, and with the role
that person chose on the consent page (read only unless they picked more; see
`DEFAULT_APP_ROLE`). Only a connection approved before apps had roles keeps admin.

Agents can also connect with a Workload Authorization Grant (wag.py) instead of a person
clicking Allow: the owner trusts a platform's issuer once (`trust_issuer`), which is stored
as a grant of its own, and each agent then trades a signed, short-lived grant for a
five-minute access token (`_exchange_wag`). No refresh token is issued for those.
"""

import base64
import hashlib
import hmac
import html
import json
import logging
import re
import secrets
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import batched
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import anyio.to_thread
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from .audit import app_tag, audit_owner
from .auth import (
    ROLE_PATH_PARAM,
    ROLE_SLUG,
    Principal,
    current_actor,
    hash_token,
    role_metadata_url,
)
from .config import Role
from .hours import ALL as ALL_HOURS
from .hours import Hours, Window
from .jsontext import json_object
from .limits import Held, Limits, Subject
from .oauth_keys import (
    _LIST_BATCH,
    _LISTED_ALL,
    _SIDE_KEYS,
    _USES_EVENTS,
    _at_key,
    _bounce_key,
    _chosen_key,
    _code_key,
    _code_used_key,
    _ended_all_key,
    _features_from,
    _features_json,
    _features_key,
    _hours_key,
    _label_key,
    _of_key,
    _org_key,
    _pinned_key,
    _retired_key,
    _revoked_key,
    _role_key,
    _rt_key,
    _seen_key,
    _side_reads,
    _SideValues,
    _wag_tenant_key,
)
from .oauth_records import (
    APP_ROLES,
    DEFAULT_APP_ROLE,
    AuthorizeError,
    AuthorizeRequest,
    GrantView,
    OAuthClientRecord,
    OAuthGrant,
    RegistrationError,
    TokenError,
)
from .policy import FEATURES, HOUR_PARTS, ROLE_TOOLS, VAULT_ALL, switches_off, tools_off
from .ratelimit import allow, ip_identity
from .store import KeyValueStore, purpose_fernet, read_many, utc_now
from .store.change import change_key
from .store.keys import HANDOFFS_USED_KEY
from .wag import ACCESS_TTL as WAG_ACCESS_TTL
from .wag import JWT_BEARER, WAG_PROFILE, IssuerKeys, WagError, check_issuer
from .wag import unverified_claims as wag_unverified_claims
from .wag import verify as wag_verify

logger = logging.getLogger(__name__)

SCOPE = "drive"
# Shown to a person, whose assistant opened this page with a sign-in we don't know.
UNKNOWN_CLIENT = (
    "Bot RBAC doesn’t know the sign-in this assistant is using, so it can’t connect. "
    "The sign-in was set up on another server, or cleared here. Nothing was allowed or changed. "
    "In the assistant, remove the Bot RBAC connector and add it again, then sign in."
)
CODE_TTL = 300
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
MAX_ACCESS_TOKENS = 20
# How often a refresh reads the grant again when something else changed it at that moment.
ROTATE_TRIES = 5
MAX_REDIRECTS = 16
# Registering stores nothing. The client id is the registration itself (its name, redirect
# addresses and time), signed with a key derived from SESSION_SECRET, so anyone may register
# as often as they like without filling the store or pushing anyone else's client out.
CLIENT_ID_PREFIX = "c1."
MAX_CLIENT_ID = 2048
# Connections nobody can use any more that one run of the daily sweep clears.
PRUNE_BATCH = 50
# As many as one approval clears: the person who pressed Allow waits for it. More than the
# one it adds, so they run out even where the daily sweep is not set up.
PRUNE_PER_APPROVAL = 2
# Connections one account may hold, counting approvals still waiting for their code. Every
# page that lists connections reads all of them, for everyone, so one account must not be
# able to add without end. Past this, approving a new one disconnects that account's
# least recently used.
MAX_GRANTS_PER_ACCOUNT = 25
# The largest body /oauth/register and /oauth/token read. Real ones are a few hundred bytes.
MAX_BODY = 64 * 1024
# Clients registered before ids were signed are still read from here.
CLIENTS_KEY = "oauth:clients"
GRANTS_KEY = "oauth:grants"
# A trusted WAG issuer is a grant whose client is this.
WAG_CLIENT_ID = "wag"
# The `aud_tenant` a trusted issuer's grants must carry: random, and not the grant id,
# which stays out of logs and other services (audit.app_tag).
WAG_TENANT_PREFIX = "brt_"
_WAG_TENANT = re.compile(r"^brt_[A-Za-z0-9_-]{16,64}\Z")
# Agent ids an owner may list on one trusted issuer, and how long each may be.
MAX_WAG_AGENTS = 50
MAX_WAG_AGENT = 300

# Exact strings. Subdomains, extra paths, queries and trailing-slash variants are rejected.
ALLOWED_REDIRECT_URIS = frozenset(
    {
        "cursor://anysphere.cursor-mcp/oauth/callback",
        "https://www.cursor.com/agents/mcp/oauth/callback",
        "https://www.cursor.com/bot/mcp/oauth/callback",
        "https://cursor.com/agents/mcp/oauth/callback",
        "https://cursor.com/bot/mcp/oauth/callback",
        "https://grok.com/connectors-oauth-exchange-code/",
        # Meta Muse chat. muse.ai is the current host; agent.meta.ai is the older
        # one Muse still sends. The platform callback is used when Muse tests the
        # credential. A registration that includes any other URL is still rejected.
        "https://muse.ai/api/hatch/oauth/callback",
        "https://agent.meta.ai/api/hatch/oauth/callback",
        "https://platform.muse.ai/oauth/credential-test/callback",
        # Claude (claude.ai, Claude Desktop, Claude mobile). Custom connectors are
        # brokered by Anthropic and always send one of these callbacks.
        "https://claude.ai/api/mcp/auth_callback",
        "https://claude.com/api/mcp/auth_callback",
        # ChatGPT apps/connectors, which OpenAI dots also use. ChatGPT sends this stable
        # callback because the metadata below advertises RFC 9207 `iss` support.
        "https://chatgpt.com/connector_platform_oauth_redirect",
    }
)

# A program on the approver's own computer listening on port 8787. No supported
# assistant uses these, and any local program can listen there, so they are accepted only
# when OAUTH_LOOPBACK_CALLBACK is on.
LOOPBACK_REDIRECT_URIS = frozenset(
    {
        "http://localhost:8787/callback",
        "http://127.0.0.1:8787/callback",
    }
)

# Who a redirect URI belongs to. The consent page names the app by this, because the
# name an app registers with is whatever it chose to type.
REDIRECT_PLATFORMS: Mapping[str, str] = {
    "cursor://anysphere.cursor-mcp/oauth/callback": "Cursor",
    "https://www.cursor.com/agents/mcp/oauth/callback": "Cursor",
    "https://www.cursor.com/bot/mcp/oauth/callback": "Cursor",
    "https://cursor.com/agents/mcp/oauth/callback": "Cursor",
    "https://cursor.com/bot/mcp/oauth/callback": "Cursor",
    "https://grok.com/connectors-oauth-exchange-code/": "Grok",
    "https://muse.ai/api/hatch/oauth/callback": "Muse",
    "https://agent.meta.ai/api/hatch/oauth/callback": "Muse",
    "https://platform.muse.ai/oauth/credential-test/callback": "Muse",
    "https://claude.ai/api/mcp/auth_callback": "Claude",
    "https://claude.com/api/mcp/auth_callback": "Claude",
    "https://chatgpt.com/connector_platform_oauth_redirect": "ChatGPT",
    "http://localhost:8787/callback": "a program on this computer",
    "http://127.0.0.1:8787/callback": "a program on this computer",
}


@dataclass(frozen=True)
class RedirectPlatform:
    """Who receives the approval: the consent page's headline."""

    label: str
    host: str
    # The code goes to a program on the approver's own computer, not to a known service.
    local: bool = False
    # This server's own /oauth/done page (OAUTH_TEST_CALLBACK).
    test: bool = False


_VERIFIER = re.compile(r"^[A-Za-z0-9._~-]{43,128}\Z")
_CHALLENGE = re.compile(r"^[A-Za-z0-9._~-]{43,128}\Z")
_GRANT_ID = re.compile(r"^[A-Za-z0-9_-]{8,128}\Z")

PRM_PATHS = (
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
    # Some clients append the well-known suffix to the resource path.
    "/mcp/.well-known/oauth-protected-resource",
)
AS_PATHS = (
    "/.well-known/oauth-authorization-server",
    # Canonical issuer has no path. This alias covers clients that append /mcp.
    "/.well-known/oauth-authorization-server/mcp",
)

_NO_STORE = {"cache-control": "no-store", "x-content-type-options": "nosniff"}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _redirect_tag(uri: str) -> str:
    """A short, stable name for one allowed redirect address inside a client id."""
    return hashlib.sha256(uri.encode()).hexdigest()[:10]


def done_redirect(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/oauth/done"


def resource_identifier(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/mcp"


def protected_resource_metadata_url(base_url: str) -> str:
    """Path-scoped metadata for the `/mcp` resource (RFC 9728)."""
    return f"{base_url.rstrip('/')}/.well-known/oauth-protected-resource/mcp"


def redirect_allowlist(
    base_url: str, test_callback: bool = False, loopback_callback: bool = False
) -> frozenset[str]:
    """Where an authorization code may be sent. This server's own `/oauth/done` page is
    not one of them unless OAUTH_TEST_CALLBACK is on: a code sent there lands in front of
    the person who clicked Allow, and anyone who registered the app could ask them for it.
    The loopback callbacks are not either unless OAUTH_LOOPBACK_CALLBACK is on: whatever
    program listens on that port gets the access."""
    allowed = ALLOWED_REDIRECT_URIS
    if loopback_callback:
        allowed = allowed | LOOPBACK_REDIRECT_URIS
    if test_callback:
        allowed = allowed | {done_redirect(base_url)}
    return allowed


def _timestamp(value: str) -> float | None:
    """Seconds since the epoch for a stored `utc_now()` value, or None if unreadable."""
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


def pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _same(left: str, right: str) -> bool:
    # Bytes, not str: compare_digest raises TypeError on non-ASCII text.
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


# Marks a parked redirect URL that is encrypted (see park_completion).
_SEALED = "enc1."

# set_if_absent takes a lifetime. Ten years stands in for "does not expire".
_FOR_GOOD = 10 * 365 * 24 * 3600


def _expired(saved: dict[str, Any]) -> bool:
    """A token record past the time it carries. Records from before that have none.
    Checked for access tokens. A refresh token is held to `refresh_until` on its grant,
    which is signed, so the time on its own record is only there for the reader."""
    exp = saved.get("exp")
    return isinstance(exp, (int, float)) and time.time() >= exp


def _safe_state(value: str) -> bool:
    if not 1 <= len(value) <= 1024:
        return False
    return all(ch.isprintable() and ch not in "\r\n" for ch in value)


def _safe_scope(value: str) -> bool:
    if len(value) > 200:
        return False
    return all(ch.isprintable() and ch not in "\r\n" for ch in value)


def _clean_name(value: object) -> str:
    if not isinstance(value, str):
        return "MCP client"
    cleaned = "".join(ch for ch in value.strip() if ch.isprintable())
    cleaned = cleaned[:100].strip()
    return cleaned or "MCP client"


def _with_query(uri: str, params: Mapping[str, str]) -> str:
    parts = urlsplit(uri)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.update(params)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def _listed(params: Any, key: str) -> list[str] | None:
    if hasattr(params, "getlist"):
        values = params.getlist(key)
    elif isinstance(params, Mapping) and key in params and params[key] is not None:
        values = [params[key]]
    else:
        values = []
    if any(not isinstance(value, str) for value in values):
        return None
    return list(values)


def _only(params: Any, key: str) -> str | None:
    values = _listed(params, key)
    if values is None or len(values) != 1:
        return None
    return values[0]


MAX_LABEL = 60


def clean_label(value: object) -> str | None:
    """The owner's name for a connection, or None to go back to the app's own name."""
    if not isinstance(value, str):
        return None
    cleaned = " ".join("".join(ch for ch in value if ch.isprintable()).split())
    return cleaned[:MAX_LABEL].strip() or None


def _principal_name(client_name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", client_name).strip("_.-")[:40]
    if not slug:
        slug = "client"
    return f"oauth:{slug}"[:64]


# The activity log and access requests name an OAuth app by this; the dashboard maps it back.
principal_name = _principal_name


def _shown(grant: OAuthGrant) -> bool:
    """Whether a grant is a connection yet. One with no tokens is an approval whose code
    was never redeemed. A trusted issuer is one from the start: its agents may not have
    come yet."""
    return bool(grant.refresh_hash or grant.access_hashes or grant.wag_issuer)


def _outdated(slug: str | None) -> AuthorizeError:
    what = "You disconnected your assistants"
    if slug:
        what = f"The file list “{slug}” was deleted, or you disconnected your assistants,"
    return AuthorizeError(
        "access_denied",
        f"{what} after this page opened, so nothing was allowed. Start the connection again "
        "from the assistant.",
    )


class McpOAuth:
    def __init__(
        self,
        store: KeyValueStore,
        base_url: str,
        owner_email: str | None,
        signed_in: Callable[[str], bool] | None = None,
        *,
        rate_limit: tuple[int, int] | None = None,
        test_callback: bool = False,
        loopback_callback: bool = False,
        strict: bool = False,
        encryption_key: str | None = None,
        client_key: bytes | None = None,
        wag_keys: IssuerKeys | None = None,
        limits: Limits | None = None,
    ):
        # Signs client ids. Without one (direct use in tests) each instance makes its own,
        # so ids only work on the instance that issued them.
        if client_key is None:
            logger.warning("no OAuth client key given; client ids last only this process")
            client_key = secrets.token_bytes(32)
        self._client_key = client_key
        # Encrypts the one value kept here that is a usable secret as it stands: the
        # redirect URL parked between Allow and the redirect, which carries the code.
        self._fernet = None
        if encryption_key:
            # Its own key, derived from ENCRYPTION_KEY (which the Drive sign-in vault
            # uses), so nothing else that encrypts or decrypts can open this.
            self._fernet = purpose_fernet(encryption_key, "oauth redirect")
        else:
            logger.warning(
                "ENCRYPTION_KEY is not set: a sign-in code waiting for its redirect is "
                "readable in the store for up to two minutes"
            )
        self.test_callback = test_callback
        self.loopback_callback = loopback_callback
        # REQUIRE_SIGNED_RECORDS is on: a record that is missing is never read as
        # permission, because someone who can write to the store can also delete from it.
        self.strict = strict
        # (requests, window seconds) per address for the two unauthenticated endpoints.
        self.rate_limit = rate_limit
        self.store = store
        self.base_url = base_url.rstrip("/")
        self.owner_email = owner_email
        # A person may approve, finish, exchange and refresh only after they have
        # signed in and connected Google Drive (a stored owner refresh token, step 2).
        # Signing in alone, or a forged session with no token, still fails.
        # `signed_in` is optional so a caller can keep the old owner-only check.
        self.signed_in = signed_in
        self.resource = resource_identifier(self.base_url)
        # How much each app may still do (limits.py), when its owner set that.
        self.limits = limits or Limits(store, owner_email)
        self.limits.marks["app"] = self._mark_limited
        # Called with (email, grant_id) after any grant is removed, whatever the reason.
        self.on_revoke: Callable[[str, str], object] | None = None
        # When the acting person's file list of this name was made, or None without one.
        self.file_list_made: Callable[[str], str | None] | None = None
        # Workload Authorization Grants are accepted only with keys to check them by, and
        # only from issuers on hosts that `wag_keys.hosts` names. None turns WAG off.
        self.wag_keys = wag_keys if wag_keys is not None and wag_keys.hosts else None

    @property
    def wag_on(self) -> bool:
        return self.wag_keys is not None

    def _may_act(self, email: str | None) -> bool:
        if not email:
            return False
        if self.signed_in is not None:
            return self.signed_in(email)
        return bool(self.owner_email and email == self.owner_email)

    def redirect_allowed(self, uri: str) -> bool:
        if not uri or any(ch in uri for ch in ("\r", "\n", "\t", " ", "\\")):
            return False
        return uri in redirect_allowlist(self.base_url, self.test_callback, self.loopback_callback)

    def platform(self, uri: str) -> RedirectPlatform:
        """Who an allowed redirect URI sends the approval to, for the consent page."""
        parts = urlsplit(uri)
        host = parts.hostname or uri
        if uri == done_redirect(self.base_url):
            return RedirectPlatform("this server’s test page", host, test=True)
        if uri in LOOPBACK_REDIRECT_URIS:
            return RedirectPlatform(REDIRECT_PLATFORMS[uri], parts.netloc, local=True)
        if parts.scheme == "cursor":
            host = "the Cursor app"
        return RedirectPlatform(REDIRECT_PLATFORMS.get(uri, host), host)

    def completion_url_ok(self, url: str) -> bool:
        """True when `url` is an allowlisted redirect plus an optional query string."""
        if not url or any(ch in url for ch in ("\r", "\n", "\t", " ", "\\", "#", '"', "<", ">")):
            return False
        base, _, _query = url.partition("?")
        return self.redirect_allowed(base)

    def park_completion(self, url: str, email: str) -> str:
        """Store a one-time same-origin handoff. The authorization code stays server-side."""
        if not self._may_act(email) or not self.completion_url_ok(url):
            raise AuthorizeError("invalid_request", "That redirect URL is not allowed.")
        ticket = secrets.token_urlsafe(32)
        payload = json.dumps({"url": url, "email": email}, separators=(",", ":"))
        if self._fernet is not None:
            # Someone who can read the store must not be able to read the code out of it.
            payload = _SEALED + self._fernet.encrypt(payload.encode()).decode()
        self.store.set(_bounce_key(hash_token(ticket)), payload, ex=120)
        return ticket

    def take_completion(self, ticket: str, email: str | None) -> str | None:
        if not self._may_act(email):
            return None
        if not ticket or len(ticket) > 200:
            return None
        raw = self._consume(_bounce_key(hash_token(ticket)))
        if not raw:
            return None
        if raw.startswith(_SEALED):
            if self._fernet is None:
                logger.warning("parked redirect is encrypted but ENCRYPTION_KEY is not set")
                return None
            from cryptography.fernet import InvalidToken

            try:
                raw = self._fernet.decrypt(raw[len(_SEALED) :].encode()).decode()
            except (InvalidToken, ValueError):
                logger.warning("parked redirect could not be decrypted; Allow has to be redone")
                return None
        elif self._fernet is not None:
            # With a key every parked URL is encrypted. This one is from just before a
            # deploy, or was planted. Either way the person clicks Allow again.
            logger.warning("unencrypted parked redirect refused; Allow has to be redone")
            return None
        try:
            saved = json_object(raw)
        except ValueError:
            return None
        url = saved.get("url")
        if (
            not isinstance(url, str)
            or saved.get("email") != email
            or not self.completion_url_ok(url)
        ):
            return None
        return url

    # ---- metadata --------------------------------------------------------

    def role_resource(self, slug: str | None) -> str:
        """The resource a connection is for: the MCP endpoint, or one role's address."""
        return f"{self.resource}/role/{slug}" if slug else self.resource

    def bound_role(self, resource: str | None) -> str | None:
        """Which named role a `resource` asks for: "" for the MCP endpoint itself, the
        slug for a role's address, None for anything else (which is refused)."""
        if resource == self.resource:
            return ""
        prefix = f"{self.resource}/role/"
        slug = resource[len(prefix) :] if resource and resource.startswith(prefix) else ""
        return slug if ROLE_SLUG.fullmatch(slug) else None

    def protected_resource_metadata(self, role: str | None = None) -> dict[str, Any]:
        return {
            "resource": self.role_resource(role),
            "authorization_servers": [self.base_url],
            "bearer_methods_supported": ["header"],
            "scopes_supported": [SCOPE],
        }

    def authorization_server_metadata(self) -> dict[str, Any]:
        grant_types = ["authorization_code", "refresh_token"]
        extra: dict[str, Any] = {}
        if self.wag_on:
            grant_types.append(JWT_BEARER)
            extra["authorization_grant_profiles_supported"] = [WAG_PROFILE]
        return {
            "issuer": self.base_url,
            "authorization_endpoint": f"{self.base_url}/oauth/authorize",
            "token_endpoint": f"{self.base_url}/oauth/token",
            "registration_endpoint": f"{self.base_url}/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": grant_types,
            **extra,
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": [SCOPE],
            "response_modes_supported": ["query"],
            # Every authorization response (success or error) carries `iss`.
            "authorization_response_iss_parameter_supported": True,
        }

    def routes(self) -> list[Route]:
        return [
            *[Route(path, self._prm, methods=["GET"]) for path in PRM_PATHS],
            # Each named role's address is its own resource (RFC 9728 path-scoped).
            *[
                Route(role_metadata_url(path, f"{{{ROLE_PATH_PARAM}}}"), self._prm, methods=["GET"])
                for path in PRM_PATHS[1:2]
            ],
            Route(
                f"/mcp/role/{{{ROLE_PATH_PARAM}}}/.well-known/oauth-protected-resource",
                self._prm,
                methods=["GET"],
            ),
            *[Route(path, self._asm, methods=["GET"]) for path in AS_PATHS],
            Route("/oauth/register", self._register, methods=["POST"]),
            Route("/oauth/token", self._token, methods=["POST"]),
            *([Route("/oauth/done", self._done, methods=["GET"])] if self.test_callback else []),
        ]

    async def _prm(self, request: Request) -> JSONResponse:
        # Any well-formed role name gets metadata: whose role it is, and whether it
        # exists, is only known after sign-in.
        role = request.path_params.get(ROLE_PATH_PARAM)
        if role is not None and ROLE_SLUG.fullmatch(role) is None:
            return _oauth_error("not_found", "No such resource.", 404)
        return JSONResponse(
            self.protected_resource_metadata(role),
            headers={
                "cache-control": "public, max-age=300",
                "access-control-allow-origin": "*",
                "x-content-type-options": "nosniff",
            },
        )

    async def _asm(self, _: Request) -> JSONResponse:
        return JSONResponse(
            self.authorization_server_metadata(),
            headers={
                "cache-control": "public, max-age=300",
                "access-control-allow-origin": "*",
                "x-content-type-options": "nosniff",
            },
        )

    async def _limited(self, request: Request, name: str) -> JSONResponse | None:
        # A page on another site can make a visitor's browser post here (a plain form
        # needs no permission). It could never read the answer, and no real client is a
        # page on another site, so such a request is refused before it is counted:
        # otherwise that page could use up its visitor's allowance and lock their own
        # apps out of this endpoint.
        if _from_another_site(request, self.base_url):
            return _oauth_error("invalid_request", "Requests from other sites are refused.", 403)
        length = request.headers.get("content-length", "")
        if length.isdigit() and int(length) > MAX_BODY:
            return _oauth_error("invalid_request", "The request is too large.", 413)
        if self.rate_limit is None:
            return None
        limit, window = self.rate_limit
        ident = ip_identity(request.scope)
        if await anyio.to_thread.run_sync(allow, self.store, name, ident, limit, window):
            return None
        response = _oauth_error("slow_down", "Too many requests. Try again shortly.", 429)
        response.headers["retry-after"] = str(window)
        return response

    async def _register(self, request: Request) -> JSONResponse:
        limited = await self._limited(request, "oauth-register")
        if limited is not None:
            return limited
        try:
            payload = await _json_object(request)
            body = await anyio.to_thread.run_sync(self.register, payload)
        except RegistrationError as exc:
            return _oauth_error(exc.error, exc.description, exc.status)
        except Exception:
            logger.exception("oauth registration failed")
            return _oauth_error("server_error", "registration failed", 500)
        return JSONResponse(body, status_code=201, headers=_NO_STORE)

    async def _token(self, request: Request) -> JSONResponse:
        limited = await self._limited(request, "oauth-token")
        if limited is not None:
            return limited
        try:
            form = await _token_form(request)
            body = await anyio.to_thread.run_sync(self.exchange, form)
        except TokenError as exc:
            return _oauth_error(exc.error, exc.description, exc.status)
        except Exception:
            logger.exception("oauth token request failed")
            return _oauth_error("server_error", "token request failed", 500)
        return JSONResponse(body, headers=_NO_STORE)

    async def _done(self, request: Request) -> HTMLResponse:
        # Test deployments only (OAUTH_TEST_CALLBACK). The code is never shown.
        error = html.escape(request.query_params.get("error", ""))
        page = (
            "<!doctype html><meta charset=utf-8><title>OAuth</title>"
            f"<p>error: {error}</p><p>Test callback. Do not give this page’s address to anyone.</p>"
        )
        return HTMLResponse(page, headers=_NO_STORE)

    # ---- clients ---------------------------------------------------------

    def register(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        method = payload.get("token_endpoint_auth_method", "none")
        if method != "none":
            raise RegistrationError(
                "invalid_client_metadata",
                "Only public clients (token_endpoint_auth_method=none) are supported.",
            )
        response_types = payload.get("response_types", ["code"])
        if response_types != ["code"]:
            raise RegistrationError("invalid_client_metadata", "response_types must be ['code'].")
        grant_types = payload.get("grant_types", ["authorization_code", "refresh_token"])
        if not isinstance(grant_types, list) or not grant_types:
            raise RegistrationError("invalid_client_metadata", "grant_types is invalid.")
        allowed_grants = {"authorization_code", "refresh_token"}
        if any(not isinstance(item, str) or item not in allowed_grants for item in grant_types):
            raise RegistrationError("invalid_client_metadata", "unsupported grant_types.")
        if "authorization_code" not in grant_types:
            raise RegistrationError("invalid_client_metadata", "authorization_code is required.")
        uris = payload.get("redirect_uris")
        if not isinstance(uris, list) or not uris or len(uris) > MAX_REDIRECTS:
            raise RegistrationError(
                "invalid_redirect_uri", f"redirect_uris must list 1 to {MAX_REDIRECTS} URLs."
            )
        cleaned: list[str] = []
        for uri in uris:
            if not isinstance(uri, str) or not self.redirect_allowed(uri):
                raise RegistrationError("invalid_redirect_uri", "A redirect URL is not allowed.")
            if uri not in cleaned:
                cleaned.append(uri)
        name = _clean_name(payload.get("client_name"))
        created = utc_now()
        record = OAuthClientRecord(
            client_id=self._sign_client(name, cleaned, created),
            client_name=name,
            redirect_uris=cleaned,
            created_at=created,
        )
        return {
            "client_id": record.client_id,
            "client_name": record.client_name,
            "redirect_uris": record.redirect_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": SCOPE,
        }

    def _known_redirects(self) -> dict[str, str]:
        """Every redirect address a client id may name, by its short tag. Whether one is
        allowed right now is checked again at authorize (`redirect_allowed`)."""
        known = ALLOWED_REDIRECT_URIS | LOOPBACK_REDIRECT_URIS | {done_redirect(self.base_url)}
        return {_redirect_tag(uri): uri for uri in known}

    def _client_mac(self, body: str) -> str:
        mac = hmac.new(self._client_key, f"{CLIENT_ID_PREFIX}{body}".encode(), hashlib.sha256)
        return _b64(mac.digest()[:24])

    def _sign_client(self, name: str, uris: list[str], created: str) -> str:
        data = {"n": name, "r": [_redirect_tag(uri) for uri in uris], "t": created}
        body = _b64(json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode())
        return f"{CLIENT_ID_PREFIX}{body}.{self._client_mac(body)}"

    def _signed_client(self, client_id: str) -> OAuthClientRecord | None:
        body, _, mac = client_id[len(CLIENT_ID_PREFIX) :].partition(".")
        if not body or not mac or not _same(mac, self._client_mac(body)):
            return None
        try:
            data = json_object(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
            tags = data["r"]
            if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
                return None
            known = self._known_redirects()
            return OAuthClientRecord(
                client_id=client_id,
                client_name=_clean_name(data.get("n")),
                redirect_uris=[known[t] for t in tags if t in known],
                created_at=str(data.get("t") or ""),
            )
        except (ValueError, KeyError, TypeError):
            return None

    def client(self, client_id: str | None) -> OAuthClientRecord | None:
        if not client_id or len(client_id) > MAX_CLIENT_ID:
            return None
        if client_id.startswith(CLIENT_ID_PREFIX):
            return self._signed_client(client_id)
        # A client registered before ids were signed.
        if len(client_id) > 200:
            return None
        raw = self.store.hget(CLIENTS_KEY, client_id)
        if not raw:
            return None
        try:
            record = OAuthClientRecord.from_json(raw)
        except (ValueError, KeyError, TypeError):
            return None
        if not _same(record.client_id, client_id):
            return None
        return record

    def prune(self, *, limit: int | None = None, now: float | None = None) -> int:
        """Remove approvals whose code was never exchanged: the code ended after CODE_TTL,
        so the grant can never get a token. Removed with `revoke`, which also stops an
        exchange somehow still in flight from putting it back. At most `limit` per call
        (PRUNE_BATCH when not given). Returns how many."""
        limit = PRUNE_BATCH if limit is None else limit
        current = time.time() if now is None else now
        removed = 0
        try:
            for grant_id, raw in self.store.hgetall(GRANTS_KEY).items():
                if removed >= limit:
                    break
                try:
                    grant = OAuthGrant.from_json(raw)
                except (ValueError, KeyError, TypeError):
                    continue
                if grant.wag_issuer:
                    # A trusted issuer stays until the owner removes it.
                    continue
                if grant.access_hashes or grant.refresh_hash or not grant.code_hash:
                    # A connection whose refresh token ended, and with it (an hour later
                    # at most) its last access token: nothing can use it again.
                    ended = grant.refresh_until + ACCESS_TTL + 60
                    if 0 < grant.refresh_until and ended < current and self.revoke(grant_id):
                        removed += 1
                    continue
                created = _timestamp(grant.created_at)
                # A minute past the code's own end, so a slow exchange is never cut short.
                if created is not None and current - created < CODE_TTL + 60:
                    continue
                if self.revoke(grant_id):
                    removed += 1
        except Exception:
            # Clean-up must never stop an approval.
            logger.warning("OAuth clean-up failed", exc_info=True)
        return removed

    def _make_room(self, email: str) -> None:
        """Keep `email` under MAX_GRANTS_PER_ACCOUNT before one more is added: approvals
        never redeemed go first, then the connection used longest ago. Only ever this
        account's own."""
        mine: list[OAuthGrant] = []
        for raw in self.store.hgetall(GRANTS_KEY).values():
            try:
                grant = OAuthGrant.from_json(raw)
            except (ValueError, KeyError, TypeError):
                continue
            if grant.email == email:
                mine.append(grant)
        excess = len(mine) - (MAX_GRANTS_PER_ACCOUNT - 1)
        if excess <= 0:
            return
        # When a connection was last used is in its side key. The record says only when
        # tokens were last issued, and a trusted issuer's record never says that.
        seen = read_many(self.store, [(_seen_key(g.id), None) for g in mine])
        used = {
            g.id: max(at or "", g.last_used or g.created_at)
            for g, at in zip(mine, seen, strict=True)
        }
        mine.sort(
            key=lambda g: (
                # A trusted issuer keeps no tokens on its record but is in use, not an
                # approval nobody came back for.
                bool(g.access_hashes or g.refresh_hash or g.wag_issuer),
                used[g.id],
            )
        )
        for grant in mine[:excess]:
            self.revoke(grant.id, email, reason="evicted")

    # ---- authorize -------------------------------------------------------

    def parse_authorize(self, params: Any) -> AuthorizeRequest:
        client_id = _only(params, "client_id")
        redirect_uri = _only(params, "redirect_uri")
        record = self.client(client_id)
        redirect_ok = bool(
            record
            and redirect_uri
            and self.redirect_allowed(redirect_uri)
            and redirect_uri in record.redirect_uris
        )
        if not redirect_ok or record is None or redirect_uri is None:
            if record is None:
                description = UNKNOWN_CLIENT
            elif not redirect_uri or not self.redirect_allowed(redirect_uri):
                description = "That redirect URL is not allowed."
            else:
                description = "That redirect URL is not registered for this client."
            raise AuthorizeError("invalid_request", description)

        state = _only(params, "state")
        if state is None or not _safe_state(state):
            raise AuthorizeError(
                "invalid_request", "Missing or invalid state.", redirect_uri=redirect_uri
            )
        if _only(params, "response_type") != "code":
            raise AuthorizeError(
                "unsupported_response_type",
                "Only response_type=code is supported.",
                redirect_uri=redirect_uri,
                state=state,
            )
        if _only(params, "code_challenge_method") != "S256":
            raise AuthorizeError(
                "invalid_request",
                "code_challenge_method must be S256.",
                redirect_uri=redirect_uri,
                state=state,
            )
        challenge = _only(params, "code_challenge")
        if challenge is None or _CHALLENGE.fullmatch(challenge) is None:
            raise AuthorizeError(
                "invalid_request",
                "code_challenge is missing or not S256.",
                redirect_uri=redirect_uri,
                state=state,
            )
        resource = _only(params, "resource")
        if resource is None or self.bound_role(resource) is None:
            raise AuthorizeError(
                "invalid_target",
                "resource must be the MCP endpoint.",
                redirect_uri=redirect_uri,
                state=state,
            )
        scopes = _listed(params, "scope")
        if scopes is None or len(scopes) > 1:
            raise AuthorizeError(
                "invalid_request", "Invalid scope.", redirect_uri=redirect_uri, state=state
            )
        requested = scopes[0] if scopes else ""
        if not _safe_scope(requested):
            raise AuthorizeError(
                "invalid_request", "Invalid scope.", redirect_uri=redirect_uri, state=state
            )
        return AuthorizeRequest(
            client_id=record.client_id,
            client_name=record.client_name,
            redirect_uri=redirect_uri,
            state=state,
            code_challenge=challenge,
            resource=resource,
            requested_scope=requested,
        )

    def error_redirect(self, exc: AuthorizeError) -> str:
        if not exc.redirect_uri or not self.redirect_allowed(exc.redirect_uri):
            raise AuthorizeError(exc.error, exc.description)
        params = {
            "error": exc.error,
            "error_description": exc.description,
            "iss": self.base_url,
        }
        if exc.state and _safe_state(exc.state):
            params["state"] = exc.state
        return _with_query(exc.redirect_uri, params)

    def before_allow(self, email: str, slug: str | None) -> str:
        """What an approval rests on besides the request: the last Disconnect all, and the
        file list it is for. Empty when that list does not exist. The consent page keeps
        this, and a new connection is ended again if it changed by the time it was saved."""
        made = ""
        if slug and self.file_list_made is not None:
            found = self.file_list_made(slug)
            if found is None:
                return ""
            made = found
        return json.dumps([self.store.get(_ended_all_key(email)) or "", slug or "", made])

    def approve(
        self,
        email: str,
        pending: AuthorizeRequest,
        role: str = DEFAULT_APP_ROLE,
        features: dict[str, bool] | None = None,
        seen: str | None = None,
    ) -> str:
        """`seen`: before_allow as it was when the person was shown the request."""
        if not self._may_act(email):
            raise AuthorizeError("access_denied", "This account cannot approve connections.")
        slug = self.bound_role(pending.resource) or None
        before = self.before_allow(email, slug)
        if not before or (seen is not None and seen != before):
            raise _outdated(slug)
        if role not in APP_ROLES:
            raise AuthorizeError("invalid_request", "Choose what this app may do.")
        # Re-check the client and redirect before sending the browser anywhere.
        self.parse_authorize(QueryMapping(pending.to_dict()))
        grant = OAuthGrant(
            id=secrets.token_urlsafe(16),
            client_id=pending.client_id,
            client_name=pending.client_name,
            email=email,
            created_at=utc_now(),
            roles=True,
            # Signing in through a role's address binds the connection to that role.
            agent_role=slug,
            features_saved=True,
        )
        code = secrets.token_urlsafe(32)
        digest = hash_token(code)
        payload = json.dumps(
            {
                "grant_id": grant.id,
                "client_id": pending.client_id,
                "redirect_uri": pending.redirect_uri,
                "code_challenge": pending.code_challenge,
                "resource": pending.resource,
            },
            separators=(",", ":"),
        )
        grant.code_hash = digest
        self._make_room(email)
        # The role first, so the grant is never visible without it. The same for the parts
        # the owner switched off: a grant is never usable before they apply.
        self.store.set(_role_key(grant.id), role)
        # Always written (the defaults when the page sent none): the grant says it was,
        # so deleting the record later cannot switch a part back on.
        self.store.set(_features_key(grant.id), _features_json(features or {}))
        self._save_grant(grant)
        self.store.set(_code_key(digest), payload, ex=CODE_TTL)
        if self.before_allow(email, slug) != before:
            # Disconnect all, or the deletion of this file list, ran meanwhile and may have
            # looked before the grant was there.
            self.revoke(grant.id)
            raise _outdated(slug)
        # Approvals whose app never came back for its code are cleared here.
        self.prune(limit=PRUNE_PER_APPROVAL)
        return _with_query(
            pending.redirect_uri,
            {"code": code, "state": pending.state, "iss": self.base_url},
        )

    def deny(self, pending: AuthorizeRequest) -> str:
        self.parse_authorize(QueryMapping(pending.to_dict()))
        return _with_query(
            pending.redirect_uri,
            {
                "error": "access_denied",
                "error_description": "The user denied access.",
                "state": pending.state,
                "iss": self.base_url,
            },
        )

    # ---- trusted WAG issuers ----------------------------------------------

    def trust_issuer(
        self,
        email: str,
        issuer: str,
        role: str = DEFAULT_APP_ROLE,
        features: dict[str, bool] | None = None,
        agents: list[str] | None = None,
        agent_role: str | None = None,
    ) -> OAuthGrant:
        """The owner trusts a platform's issuer: its agents may then connect with a
        Workload Authorization Grant, as `role`, without anyone clicking Allow. Stored as a
        grant, so the role, switches, name, mailbox and Disconnect work as for any app.
        It gets an `aud_tenant` the platform must put in each agent's grant: that keeps
        one issuer's agents to the account that trusted it."""
        if self.wag_keys is None:
            raise WagError("Agent identity (WAG) is turned off on this server.")
        if not self._may_act(email):
            raise WagError("Connect Google Drive first.")
        if role not in APP_ROLES:
            raise WagError("Choose what these agents may do.")
        if agent_role is not None and ROLE_SLUG.fullmatch(agent_role) is None:
            raise WagError("That file list was not found.")
        before = self.before_allow(email, agent_role)
        if not before:
            raise WagError("That file list was not found.")
        checked = check_issuer(issuer, self.wag_keys.hosts)
        host = urlsplit(checked).hostname or checked
        grant = OAuthGrant(
            id=secrets.token_urlsafe(16),
            client_id=WAG_CLIENT_ID,
            client_name="Claude agents" if host == "identity.anthropic.com" else f"Agents ({host})",
            email=email,
            created_at=utc_now(),
            roles=True,
            agent_role=agent_role,
            features_saved=True,
            wag_issuer=checked,
            wag_tenant=WAG_TENANT_PREFIX + secrets.token_urlsafe(18),
            wag_agents=clean_agents(agents or []),
        )
        self._make_room(email)
        # As in `approve`: the role and switches before the grant, so it is never usable
        # without them. The tenant's index last but one: it names a grant checked on use.
        self.store.set(_role_key(grant.id), role)
        # Agents that connect unattended start with the least access: every extra off
        # (the mailbox, Shared with me, X, Gmail, files on messages), as the consent page
        # starts them, until the owner switches one on in Connections.
        chosen = {name: False for name in FEATURES}
        chosen.update(features or {})
        self.store.set(_features_key(grant.id), _features_json(chosen))
        assert grant.wag_tenant is not None
        self.store.set(_wag_tenant_key(grant.wag_tenant), grant.id)
        self._save_grant(grant)
        if self.before_allow(email, agent_role) != before:
            self.revoke(grant.id)  # as in `approve`
            raise WagError("Something changed meanwhile, so nothing was trusted. Try again.")
        return grant

    def _exchange_wag(self, form: Mapping[str, str]) -> dict[str, Any]:
        """An agent trades a Workload Authorization Grant for a short access token.
        Checked in this order: the registration it names (aud_tenant) trusts its `iss`,
        the signature and claims under that issuer's own keys, the resource and scope, the
        agent, and that the grant was not used before. The issuer's keys are fetched only
        after its `iss` matched a registration."""
        assert self.wag_keys is not None  # exchange() routes here only when WAG is on
        assertion = form.get("assertion") or ""
        try:
            claims = wag_unverified_claims(assertion)
        except WagError as exc:
            raise TokenError(exc.error, exc.description) from None
        tenant = claims.get("aud_tenant")
        if not isinstance(tenant, str) or _WAG_TENANT.fullmatch(tenant) is None:
            raise TokenError(
                "invalid_grant",
                "The grant has no aud_tenant, or not one from Bot RBAC. An administrator must "
                "set it to the aud_tenant Bot RBAC shows for this issuer.",
            )
        grant = self._grant(self.store.get(_wag_tenant_key(tenant)) or "")
        issuer = claims.get("iss")
        if (
            grant is None
            or not grant.wag_issuer
            or grant.wag_tenant is None
            or not _same(grant.wag_tenant, tenant)
            or not isinstance(issuer, str)
            or not _same(grant.wag_issuer, issuer)
            or not self._may_act(grant.email)
        ):
            # One answer for all of these, so a caller learns nothing about accounts.
            raise TokenError(
                "invalid_grant",
                "This issuer is not trusted for that account. The account owner must add it "
                "in Bot RBAC under Connections.",
            )
        try:
            checked = wag_verify(
                assertion,
                grant.wag_issuer,
                self.wag_keys,
                (self.base_url, f"{self.base_url}/oauth/token"),
            )
        except WagError as exc:
            raise TokenError(exc.error, exc.description) from None
        # Only now, for a grant the issuer signed: the answer names the address.
        resource = self.role_resource(grant.agent_role)
        if form.get("resource") != resource:
            raise TokenError("invalid_target", f"resource must be {resource}")
        if any(item != SCOPE for item in (form.get("scope") or "").split()):
            raise TokenError("invalid_scope", f"Only the {SCOPE} scope is offered.")
        sub = str(checked["sub"])
        agent_id = checked.get("agent_id")
        if grant.wag_agents and not (
            sub in grant.wag_agents or (isinstance(agent_id, str) and agent_id in grant.wag_agents)
        ):
            raise TokenError(
                "invalid_grant",
                "This agent is not allowed. The account owner can allow it in Bot RBAC.",
            )
        # Each grant is spent once: a copy presented again is refused (within the issuer,
        # since `jti` means something only there).
        seen = hashlib.sha256(f"{issuer}\x00{checked['jti']}".encode()).hexdigest()
        left = max(int(float(checked["exp"]) - time.time()) + 60, 60)
        if not self.store.set_if_absent(f"oauth:wagjti:{seen}", "1", ex=left):
            raise TokenError("invalid_grant", "This grant was already used.")
        workload = agent_id if isinstance(agent_id, str) and agent_id else sub
        return self._issue_wag_token(grant, workload[:MAX_WAG_AGENT])

    def _issue_wag_token(self, grant: OAuthGrant, workload: str) -> dict[str, Any]:
        """A short access token and nothing else: no refresh token, as WAG requires. Not
        listed on the grant (many agents share it, and rewriting it per token would race),
        so it is checked by its own expiry and by the grant still being there
        (`resolve_access`); disconnecting removes the grant and with it every token."""
        now = int(time.time())
        access = secrets.token_urlsafe(32)
        payload = json.dumps(
            {
                "grant_id": grant.id,
                "client_id": grant.client_id,
                "email": grant.email,
                "workload": workload,
                "exp": now + WAG_ACCESS_TTL,
            },
            separators=(",", ":"),
        )
        self.store.set(_at_key(hash_token(access)), payload, ex=WAG_ACCESS_TTL)
        if self.store.get(_revoked_key(grant.id)) or self._grant(grant.id) is None:
            self.store.delete(_at_key(hash_token(access)))
            raise TokenError("invalid_grant", "this connection was removed")
        return {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": WAG_ACCESS_TTL,
            "scope": SCOPE,
        }

    # ---- tokens ----------------------------------------------------------

    def exchange(self, form: Mapping[str, str]) -> dict[str, Any]:
        grant_type = form.get("grant_type")
        if grant_type == "authorization_code":
            return self._exchange_code(form)
        if grant_type == "refresh_token":
            return self._refresh(form)
        if grant_type == JWT_BEARER and self.wag_on:
            return self._exchange_wag(form)
        raise TokenError("unsupported_grant_type", "unsupported grant_type")

    def _exchange_code(self, form: Mapping[str, str]) -> dict[str, Any]:
        client = self._require_client(form.get("client_id"))
        code = form.get("code") or ""
        if not code:
            raise TokenError("invalid_request", "code is required")
        code_digest = hash_token(code)
        raw = self._consume(_code_key(code_digest))
        if not raw:
            # A code presented twice may have been stolen: end whatever the first use got.
            used = self.store.get(_code_used_key(code_digest))
            if used:
                self.revoke(used, reason="code_reuse")
            raise TokenError("invalid_grant", "code is invalid or expired")
        try:
            saved = json_object(raw)
        except ValueError:
            raise TokenError("invalid_grant", "code is invalid or expired") from None
        grant = self._grant(str(saved.get("grant_id", "")))
        if grant is None:
            raise TokenError("invalid_grant", "code is invalid or expired")
        try:
            if not self._may_act(grant.email):
                raise TokenError("invalid_grant", "code is invalid or expired")
            if not _same(str(saved.get("client_id", "")), client.client_id):
                raise TokenError("invalid_grant", "code was issued to a different client")
            if not _same(str(saved.get("redirect_uri", "")), form.get("redirect_uri") or ""):
                raise TokenError("invalid_grant", "redirect_uri does not match")
            # The address that was approved, which for a role is the role's own.
            resource = self.role_resource(grant.agent_role)
            if str(saved.get("resource", "")) != resource or form.get("resource") != resource:
                raise TokenError("invalid_target", "resource must be the MCP endpoint")
            verifier = form.get("code_verifier") or ""
            challenge = str(saved.get("code_challenge", ""))
            if not _pkce_ok(verifier, challenge):
                raise TokenError("invalid_grant", "PKCE verification failed")
        except TokenError:
            # The code is spent, so this grant can never get tokens. Do not leave it listed.
            self.revoke(grant.id, reason="bad_code_exchange")
            raise
        grant.code_hash = None
        self.store.set(_code_used_key(code_digest), grant.id, ex=CODE_TTL)
        return self._issue_tokens(grant)

    def _refresh(self, form: Mapping[str, str]) -> dict[str, Any]:
        # The grant (signed, stored) names its client, and a public client has no secret,
        # so matching that id is the whole check. The id is not decoded again, so an app
        # already connected keeps refreshing after SESSION_SECRET changes.
        client_id = form.get("client_id") or ""
        if not client_id or len(client_id) > MAX_CLIENT_ID:
            raise TokenError("invalid_client", "unknown client", 401)
        token = form.get("refresh_token") or ""
        if not token:
            raise TokenError("invalid_request", "refresh_token is required")
        if self.bound_role(form.get("resource")) is None:
            raise TokenError("invalid_target", "resource must be the MCP endpoint")
        digest = hash_token(token)
        # Only read here. The token is spent by the swap in _rotate and by nothing before
        # it, so a store that fails on the way leaves a token the app can send again.
        raw = self.store.get(_rt_key(digest))
        if raw is None:
            retired = self.store.get(_retired_key(digest))
            if retired:
                # A refresh token used twice: one of the two copies was stolen.
                self.revoke(retired, reason="refresh_reuse")
            raise TokenError("invalid_grant", "refresh token is not valid")
        try:
            saved = json_object(raw)
            grant_id = str(saved.get("grant_id", ""))
        except (ValueError, AttributeError):
            raise TokenError("invalid_grant", "refresh token is not valid") from None
        return self._rotate(grant_id, digest, client_id, form.get("resource"))

    def _rotate(
        self, grant_id: str, digest: str, client_id: str, resource: str | None
    ) -> dict[str, Any]:
        """New tokens for the connection whose current refresh token is `digest`.

        One step decides it: the grant changes from naming `digest` to naming the new
        token, only if nothing changed it meanwhile. Until then nothing is spent, and the
        new tokens are worth nothing because the grant does not name them. After it the
        old token counts as used, so seeing it again ends the connection. Of two requests
        with one token, a single swap succeeds; the other finds that out here and ends
        the connection too."""
        for _ in range(ROTATE_TRIES):
            before = self.store.hget(GRANTS_KEY, grant_id) if grant_id else None
            grant = self._parse_grant(grant_id, before)
            if grant is None or before is None:
                raise TokenError("invalid_grant", "refresh token is not valid")
            if grant.refresh_hash is not None and not _same(grant.refresh_hash, digest):
                used = self.store.get(_retired_key(digest)) == grant.id
                self.revoke(grant.id, reason="refresh_reuse" if used else "refresh_mismatch")
                raise TokenError("invalid_grant", "refresh token is not valid")
            remaining = grant.refresh_until - int(time.time())
            if remaining <= 0:
                self.revoke(grant.id, reason="expired")
                raise TokenError("invalid_grant", "refresh token is expired")
            if (
                grant.refresh_hash is None
                or not self._may_act(grant.email)
                or not _same(grant.client_id, client_id)
                # A connection refreshes only for the address it was approved for.
                or resource != self.role_resource(grant.agent_role)
            ):
                # The token may be current and only the request wrong (another client's id,
                # or Drive is disconnected right now): it stays good for a right one.
                raise TokenError("invalid_grant", "refresh token is not valid")
            # Before the swap, so a token that was spent is always known to have been.
            self.store.set(_retired_key(digest), grant.id, ex=remaining)
            tokens, dropped = self._new_tokens(grant, remaining)
            if self._swap_grant(grant, before):
                self._after_rotation(grant, [_rt_key(digest), *map(_at_key, dropped)])
                return tokens
            # Changed meanwhile: a role marked on it, a disconnect, or the same token
            # used by another request. The next round reads which.
            self._tidy([_at_key(grant.access_hashes[-1]), _rt_key(str(grant.refresh_hash))])
        # Nothing was spent, so the app may send the same token again.
        raise TokenError("temporarily_unavailable", "try again in a moment", 503)

    def _swap_grant(self, grant: OAuthGrant, before: str) -> bool:
        """Save a grant with its new refresh token, only over the text it was read as. A
        store call whose answer was lost may still have worked, and the store's client may
        have sent it twice, so "no" and an error are both checked against the grant."""
        swap = getattr(self.store, "hreplace", None) or self.store.hswap  # type: ignore[attr-defined]
        failed: Exception | None = None
        try:
            if swap(GRANTS_KEY, grant.id, before, grant.to_json()):
                return True
        except Exception as exc:  # noqa: BLE001 - raised below, unless the write did land
            failed = exc
        now = self._grant(grant.id)
        if now is not None and now.refresh_hash == grant.refresh_hash:
            return True
        if failed is not None:
            raise failed
        return False

    def _after_rotation(self, grant: OAuthGrant, spent: list[str]) -> None:
        """What is left once a refresh went through. The app must get its answer, so a
        store that fails now is only logged: these records are worth nothing already."""
        self._tidy(spent)
        try:
            revoked = self.store.get(_revoked_key(grant.id))
        except Exception:  # noqa: BLE001 - whoever revokes removes the grant either way
            logger.warning("could not check a refreshed connection", exc_info=True)
            return
        if revoked:
            self.revoke(grant.id)
            raise TokenError("invalid_grant", "this connection was removed")

    def _tidy(self, keys: list[str]) -> None:
        """Delete token records that no grant names, so nothing accepts them."""
        try:
            for key in keys:
                self.store.delete(key)
        except Exception:  # noqa: BLE001 - they end by themselves
            logger.warning("could not delete a used token's record", exc_info=True)

    def _issue_tokens(self, grant: OAuthGrant) -> dict[str, Any]:
        """The first tokens of a connection, for the code from its approval."""
        now = int(time.time())
        if grant.refresh_until <= 0:
            grant.refresh_until = now + REFRESH_TTL
        remaining = grant.refresh_until - now
        if remaining <= 0:
            self.revoke(grant.id, reason="expired")
            raise TokenError("invalid_grant", "refresh token is expired")
        tokens, _ = self._new_tokens(grant, remaining)
        self._save_grant(grant)
        if self.store.get(_revoked_key(grant.id)):
            # Revoked while these tokens were being written: that save just put the
            # grant back. Remove it and the new tokens again.
            self.revoke(grant.id)
            raise TokenError("invalid_grant", "this connection was removed")
        return tokens

    def _new_tokens(self, grant: OAuthGrant, remaining: int) -> tuple[dict[str, Any], list[str]]:
        """Write the records of a new pair of tokens and name them on `grant`, which the
        caller saves: they work only once that is done. Also returns the hashes of the
        access tokens that made room."""
        now = int(time.time())
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        access_digest = hash_token(access)
        refresh_digest = hash_token(refresh)
        access_ttl = min(ACCESS_TTL, remaining)
        claims = {"grant_id": grant.id, "client_id": grant.client_id, "email": grant.email}
        # The record says when it ends, as well as the store dropping it then: a signed
        # record put back in the store without an expiry is still over at that time.
        payload = json.dumps({**claims, "exp": now + access_ttl}, separators=(",", ":"))
        self.store.set(_at_key(access_digest), payload, ex=access_ttl)
        payload = json.dumps({**claims, "exp": now + remaining}, separators=(",", ":"))
        self.store.set(_rt_key(refresh_digest), payload, ex=remaining)
        listed = [*grant.access_hashes, access_digest]
        grant.access_hashes = listed[-MAX_ACCESS_TOKENS:]
        grant.refresh_hash = refresh_digest
        grant.last_used = utc_now()
        return {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": access_ttl,
            "refresh_token": refresh,
            "scope": SCOPE,
        }, listed[:-MAX_ACCESS_TOKENS]

    def _require_client(self, client_id: str | None) -> OAuthClientRecord:
        record = self.client(client_id)
        if record is None:
            raise TokenError("invalid_client", "unknown client", 401)
        return record

    # ---- access tokens and grants ---------------------------------------

    def resolve_access(self, token: str) -> Principal | None:
        """Map an OAuth access token to a principal with the role its owner chose for the
        app (`role_of`: read only unless they picked more, admin only for an app approved
        before apps had roles). Not used for API_TOKENS."""
        if not token:
            return None
        digest = hash_token(token)
        raw = self.store.get(_at_key(digest))
        if not raw:
            return None
        try:
            saved = json_object(raw)
            grant_id = str(saved.get("grant_id", ""))
        except (ValueError, TypeError, AttributeError):
            return None
        if not grant_id:
            return None
        # Every call pays for this, so the grant and its side keys are one round trip.
        # Nothing read here is used unless the grant below is the one the token names.
        email = str(saved.get("email", ""))
        grant_raw, role, chosen, seen, label, features, hours, limit, listed, used, org = read_many(
            self.store,
            [
                (GRANTS_KEY, grant_id),
                (_role_key(grant_id), None),
                (_chosen_key(grant_id), None),
                (_seen_key(grant_id), None),
                (_label_key(grant_id), None),
                (_features_key(grant_id), None),
                (_hours_key(grant_id), None),
                (self.limits.key(email), f"app:{grant_id}"),
                (_of_key(email), grant_id),
                (self.limits.key(email, HANDOFFS_USED_KEY), None),
                (_org_key(grant_id), None),
            ],
        )
        grant = self._parse_grant(grant_id, grant_raw)
        if (
            grant is None
            or not self._may_act(grant.email)
            # A trusted issuer's tokens are not listed on it (_issue_wag_token).
            or (digest not in grant.access_hashes and not grant.wag_issuer)
            or not _same(str(saved.get("client_id", "")), grant.client_id)
            or _expired(saved)
        ):
            return None
        if email != grant.email:  # a token from before tokens named their account
            limit = self.store.hget(self.limits.key(grant.email), f"app:{grant.id}")
        # Last-use is a side key. Rewriting the grant here races _issue_tokens and can
        # drop a refresh hash or access hash that was saved in between.
        self._note_use(grant.id, seen)
        if listed is None:
            # Whatever is used is shown, also one approved by a server from before
            # connections were listed by account.
            self._list_grant(grant)
        limits = self.limits.held(
            Subject(grant.email, "app", grant.id, marked=grant.limits_saved), limit
        )
        workload = str(saved["workload"])[:MAX_WAG_AGENT] if saved.get("workload") else None
        found = self._principal(grant, role, chosen, label, features, hours, limits, workload)
        # Only for listing its tools. What a handoff opens is read from its own record.
        return replace(found, handoffs=used is not None, org=org)

    def list_grants(self, email: str | None) -> list[GrantView]:
        """`email`'s connections, newest first, for showing them. Several dashboard pages
        do, so it reads that account's own list and not everyone's connections."""
        views: list[GrantView] = []
        for ids in batched(self._listed(email) if email else [], _LIST_BATCH):
            reads = [read for one in ids for read in ((GRANTS_KEY, one), *_side_reads(one))]
            rows = batched(read_many(self.store, reads), 1 + len(_SideValues._fields))
            for grant_id, (raw, *side) in zip(ids, rows, strict=True):
                grant = self._parse_grant(grant_id, raw)
                if grant is not None and grant.email == email and _shown(grant):
                    views.append(self._view(grant, _SideValues(*side)))
        views.sort(key=lambda item: item.created_at, reverse=True)
        return views

    def grants_by_account(self) -> dict[str, list[GrantView]]:
        """Everyone's connections, newest first, for the admin's list of people. Reads
        them all once."""
        found: dict[str, list[GrantView]] = {}
        for grants in batched(filter(_shown, self._every_grant()), _LIST_BATCH):
            reads = [read for grant in grants for read in _side_reads(grant.id)]
            rows = batched(read_many(self.store, reads), len(_SideValues._fields))
            for grant, side in zip(grants, rows, strict=True):
                view = self._view(grant, _SideValues(*side))
                found.setdefault(grant.email, []).append(view)
        for views in found.values():
            views.sort(key=lambda item: item.created_at, reverse=True)
        return found

    def _every_grant(self) -> Iterator[OAuthGrant]:
        for raw in self.store.hgetall(GRANTS_KEY).values():
            try:
                yield OAuthGrant.from_json(raw)
            except (ValueError, KeyError, TypeError):
                continue

    def _listed(self, email: str) -> list[str]:
        """The ids in `email`'s own list. Only for showing connections: whatever ends,
        erases or counts them reads every grant, so an id missing here cannot keep one
        alive. An id whose grant is gone is skipped by whoever reads the grant."""
        listed = self.store.hgetall(_of_key(email))
        if _LISTED_ALL not in listed:
            # The first time, also for an account from before these lists. An approval at
            # this moment adds itself (_save_grant).
            mine = {grant.id: "1" for grant in self._every_grant() if grant.email == email}
            for field in (*mine, _LISTED_ALL):
                self.store.hset(_of_key(email), field, "1")
            listed = {**listed, **mine}
        return [name for name in listed if name not in (_LISTED_ALL, _USES_EVENTS)]

    def note_events(self, email: str) -> None:
        """An app of theirs asked for events at a web address: pages look for them from now on."""
        self.store.hset(_of_key(email), _USES_EVENTS, "1")

    def uses_events(self, email: str) -> bool:
        return _USES_EVENTS in self.store.hgetall(_of_key(email))

    def relist_grants(self) -> int:
        """Put back any connection missing from its account's list, for the daily sweep.
        Returns how many were missing."""
        missing = 0
        for grants in batched(self._every_grant(), _LIST_BATCH):
            listed = read_many(self.store, [(_of_key(g.email), g.id) for g in grants])
            for grant, there in zip(grants, listed, strict=True):
                if there is None:
                    self.store.hset(_of_key(grant.email), grant.id, "1")
                    missing += 1
        return missing

    def _view(self, grant: OAuthGrant, side: _SideValues) -> GrantView:
        label = clean_label(side.label)
        seen, role, chosen = side.seen, side.role, side.chosen
        if chosen is not None:
            legacy_full = False
        elif side.pinned is not None:
            legacy_full = role == Role.ADMIN.value
        else:
            legacy_full = not grant.roles and role is None
        return GrantView(
            id=grant.id,
            client_name=label or grant.client_name,
            created_at=grant.created_at,
            last_used=seen if seen and (grant.last_used or "") < seen else grant.last_used,
            role=self._role_from(grant, role, chosen is not None),
            legacy_full=legacy_full,
            app_name=grant.client_name,
            renamed=label is not None,
            agent_role=grant.agent_role,
            features=_features_from(side.features, grant.features_saved),
            hours=Hours.from_json(side.hours, grant.hours_saved),
            limits_saved=grant.limits_saved,
            ends_at=grant.refresh_until,
            wag_issuer=grant.wag_issuer,
            wag_tenant=grant.wag_tenant,
            wag_agents=tuple(grant.wag_agents),
        )

    def revoke_all(self, email: str, *, agent_role: str | None = None) -> tuple[int, int]:
        """End every connection of `email`, including approvals whose code has not been
        exchanged yet (list_grants does not show those). Returns (ended, failed): one
        failure does not stop the rest. With `agent_role`, only the connections bound to
        that named role: deleting a role must also end an approval its app has not yet
        exchanged, or a later role with the same name would hand it its files.

        A full scan of the grants hash, like `_make_room` and `prune`: an account's own
        list (`_listed`) could be missing one. It runs only when a person presses
        Disconnect all. A second pass catches a connection approved while the first one
        ran (an approval in another tab). One still being saved then, or on a consent page
        opened before, sees the mark left here and is refused (before_allow)."""
        if agent_role is None:
            self.store.set(_ended_all_key(email), secrets.token_urlsafe(12), ex=REFRESH_TTL)
        ended = failed = 0
        for _ in range(2):
            found = 0
            for grant_id, raw in self.store.hgetall(GRANTS_KEY).items():
                try:
                    grant = OAuthGrant.from_json(raw)
                except (ValueError, KeyError, TypeError):
                    continue
                if grant.email != email:
                    continue
                if agent_role is not None and grant.agent_role != agent_role:
                    continue
                found += 1
                try:
                    if self.revoke(grant_id, email):
                        ended += 1
                except Exception:
                    failed += 1
                    logger.warning("could not disconnect one assistant")
            if found == 0 or failed:
                break
        return ended, failed

    def revoke(self, grant_id: str, email: str | None = None, *, reason: str = "") -> bool:
        """End a connection. `reason` says why when the server ended it on its own
        (a reused token, expiry, too many connections): that is written to the
        person's Activity, since otherwise the app would just disappear. A person's own
        Disconnect (no reason) is audited where they clicked it."""
        if _GRANT_ID.fullmatch(grant_id) is None:
            return False
        grant = self._grant(grant_id)
        if grant is None:
            return False
        if email is not None and grant.email != email:
            return False
        # Marker for a token request that loaded the grant before this ran (see _issue_tokens).
        self.store.set(_revoked_key(grant.id), "1", ex=ACCESS_TTL)
        for digest in grant.access_hashes:
            self.store.delete(_at_key(digest))
        if grant.refresh_hash:
            self.store.delete(_rt_key(grant.refresh_hash))
        if grant.code_hash:
            self.store.delete(_code_key(grant.code_hash))
        for side_key in _SIDE_KEYS.values():
            self.store.delete(side_key(grant.id))
        if grant.wag_tenant:
            self.store.delete(_wag_tenant_key(grant.wag_tenant))
        self.store.hdel(GRANTS_KEY, grant.id)
        self.store.hdel(_of_key(grant.email), grant.id)
        if grant.limits_saved:
            self.limits.forget(Subject(grant.email, "app", grant.id))
        if reason:
            self._audit_ended(grant, reason)
        if self.on_revoke is not None:
            try:
                self.on_revoke(grant.email, grant.id)
            except Exception:  # noqa: BLE001 - the grant is gone either way
                logger.exception("clean-up after an ended connection failed")
        return True

    @staticmethod
    def _audit_ended(grant: "OAuthGrant", reason: str) -> None:
        theft = reason in ("refresh_reuse", "code_reuse", "refresh_mismatch")
        token = current_actor.set(grant.email)
        try:
            audit_owner(
                "oauth_ended",
                "deny" if theft else "allow",
                reason=reason,
                app=app_tag(grant.id),
                client=grant.client_name,
            )
        except Exception:  # noqa: BLE001 - the connection is ended either way
            logger.warning("could not audit an ended connection")
        finally:
            current_actor.reset(token)

    def role_of(self, grant: "OAuthGrant") -> str:
        """The role this app's calls run with. A side key, like last-use, so changing it
        never races a token refresh rewriting the grant record. Only a grant approved
        before roles existed falls back to admin; any other missing or unknown value is
        read only, so a lost key never widens what an app can do."""
        stored = self.store.get(_role_key(grant.id))
        if stored in APP_ROLES:
            return str(stored)
        if grant.roles or self.strict:
            return Role.VIEWER.value
        return self._role_from(grant, stored, self.store.get(_chosen_key(grant.id)) is not None)

    def _role_from(self, grant: "OAuthGrant", stored: str | None, chosen: bool) -> str:
        """`role_of`, from the role record and whether the owner has chosen a role."""
        if stored in APP_ROLES:
            return str(stored)
        if grant.roles or self.strict or chosen:
            return Role.VIEWER.value
        return Role.ADMIN.value

    def pin_legacy_roles(self) -> tuple[int, int]:
        """Write down the role of every app from before apps had roles, and mark its
        grant as having one (the same for its switches, policy.FEATURES). Afterwards a
        role record that goes missing means read only for these apps too, as it already
        does for newer ones. Returns (changed, could not be changed): a grant a token
        refresh rewrote at that moment is left for the next run. Run before
        REQUIRE_SIGNED_RECORDS is turned on (the admin page does)."""
        changed = failed = 0
        for grant_id in list(self.store.hgetall(GRANTS_KEY)):
            grant = self._grant(grant_id)
            if grant is None:
                continue
            if not grant.features_saved:
                # The same for the parts the owner can switch off: written down as they
                # stand, so a switches record that goes missing turns them all off.
                current = self.store.get(_features_key(grant.id))
                self.store.set_if_absent(
                    _features_key(grant.id),
                    _features_json(_features_from(current)),
                    ex=_FOR_GOOD,
                )
                if not self._mark(grant, "features_saved"):
                    failed += 1
                    continue
                grant = self._grant(grant_id) or grant
                if grant.roles:
                    changed += 1
                    continue
            if grant.roles:
                continue
            if self.store.get(_role_key(grant.id)) not in APP_ROLES:
                # Only if there is still none: a role the owner picks at this moment wins.
                self.store.set_if_absent(_role_key(grant.id), self.role_of(grant), ex=_FOR_GOOD)
                # Written down here, not chosen by the owner: Settings still says so.
                self.store.set(_pinned_key(grant.id), "1")
            if self._mark_roles(grant):
                changed += 1
            else:
                failed += 1
        return changed, failed

    def _mark_roles(self, grant: "OAuthGrant") -> bool:
        return self._mark(grant, "roles")

    def _mark(self, grant: "OAuthGrant", flag: str) -> bool:
        """Set a flag (`roles`, `features_saved`, `hours_saved`, `limits_saved`) on the
        stored grant, only if nothing else changed it meanwhile (a token refresh rewrites the
        same record). False when it lost that race."""
        replace = getattr(self.store, "hreplace", None)
        if replace is None:
            return False
        try:
            # The stored text, not this object written out again: an older record may
            # be spelled differently and would never compare equal.
            before = self.store.hget(GRANTS_KEY, grant.id)
            if not before:
                return False
            after = json.dumps({**json_object(before), flag: True}, separators=(",", ":"))
            if not replace(GRANTS_KEY, grant.id, before, after):
                return False
            setattr(grant, flag, True)
            return True
        except Exception:
            logger.warning("could not mark a grant (%s)", flag, exc_info=True)
            return False

    def set_role(self, grant_id: str, email: str, role: str) -> bool:
        """The owner changes what one of their apps may do. Applies on its next call."""
        if role not in APP_ROLES or _GRANT_ID.fullmatch(grant_id) is None:
            return False
        grant = self._grant(grant_id)
        if grant is None or grant.email != email:
            return False
        # The owner has now chosen. A side key (not the grant record, which a token refresh
        # rewrites) marks that, so a lost role key fails closed to read from here on.
        self.store.set(_chosen_key(grant.id), "1")
        self.store.set(_role_key(grant.id), role)
        if not grant.roles:
            # Best effort: also say so on the grant itself, which is signed, so deleting
            # the two side keys cannot bring full access back.
            self._mark_roles(grant)
        return True

    def features_of(self, grant_id: str) -> dict[str, bool]:
        """Which switchable parts (policy.FEATURES) this app may use. A part with no saved
        choice is on, as it was before the switches existed. An unreadable record, or a
        missing one for an app whose switches were written down, turns every part off,
        so a damaged or deleted key never widens what an app can do."""
        grant = self._grant(grant_id) if _GRANT_ID.fullmatch(grant_id) else None
        if grant is not None:
            return self._features(grant)
        return _features_from(self.store.get(_features_key(grant_id)), True)

    def _features(self, grant: OAuthGrant) -> dict[str, bool]:
        """`features_of` for a grant just read."""
        return _features_from(self.store.get(_features_key(grant.id)), grant.features_saved)

    def may_read_vault(self, grant_id: str) -> tuple[bool, Hours] | None:
        """Read anew, just before a Vault value leaves: whether this app has the whole Vault
        on, and its hours. None: it may not read there at all any more."""
        if not self.may_still(grant_id, "vault_read"):
            return None
        grant = self._grant(grant_id)
        if grant is None:
            return None
        return VAULT_ALL not in tools_off(self._features(grant)), self._hours(grant)

    def standing(self, grant_id: str) -> tuple[str, frozenset[str], str | None] | None:
        """(owner, tools switched off, bound named role) of a connected app that can still
        act, or None once it was disconnected, its owner can no longer sign in, or it is
        outside the hours they set for it. For a
        call made without its token: a download link opened in a browser."""
        grant = self._grant(grant_id) if _GRANT_ID.fullmatch(grant_id or "") else None
        if grant is None or not self._may_act(grant.email):
            return None
        hours = self._hours(grant)
        if hours.closed(ALL_HOURS) or hours.closed("mailbox"):
            # The links are to files on messages, which are closed at this time.
            return None
        return grant.email, tools_off(self._features(grant)), grant.agent_role

    def connection(self, grant_id: str) -> tuple[str, Role, dict[str, bool], str | None] | None:
        """(owner, access level, parts switched on, bound named role) of a connected app that
        can still act, or None. What the mailbox compares two assistants by."""
        grant = self._grant(grant_id) if _GRANT_ID.fullmatch(grant_id or "") else None
        if grant is None or not self._may_act(grant.email):
            return None
        return grant.email, Role(self.role_of(grant)), self._features(grant), grant.agent_role

    def principal_now(self, grant_id: str) -> Principal | None:
        """Who a connected app is at this moment, for work the server does for it between its
        calls (monitors.py). None once it was disconnected or its owner can no longer sign in,
        and for one on a file list."""
        found = self.caller_now(grant_id)
        return found if found is not None and found.bound_role is None else None

    def caller_now(self, grant_id: str) -> Principal | None:
        """The caller a connected app is, read anew and without its token: for telling it
        something it did not ask for just now (events/webhooks.py). None once it was
        disconnected or its owner can no longer sign in. One bound to a named role still has to
        be narrowed to it (agent_roles.under_role). It carries no limit: being told something
        is not a call."""
        if _GRANT_ID.fullmatch(grant_id or "") is None:
            return None
        grant_raw, role, chosen, label, features, hours = read_many(
            self.store,
            [
                (GRANTS_KEY, grant_id),
                (_role_key(grant_id), None),
                (_chosen_key(grant_id), None),
                (_label_key(grant_id), None),
                (_features_key(grant_id), None),
                (_hours_key(grant_id), None),
            ],
        )
        grant = self._parse_grant(grant_id, grant_raw)
        if grant is None or not self._may_act(grant.email):
            return None
        return self._principal(grant, role, chosen, label, features, hours)

    def _principal(
        self,
        grant: OAuthGrant,
        role: str | None,
        chosen: str | None,
        label: str | None,
        features: str | None,
        hours: str | None,
        limits: Held | None = None,
        workload: str | None = None,
    ) -> Principal:
        """What a grant and its side keys, just read, allow."""
        return Principal(
            # From the registered name, which never changes, so the activity log keeps
            # matching this app after the owner renames it.
            token_name=_principal_name(grant.client_name),
            role=Role(self._role_from(grant, role, chosen is not None)),
            email=grant.email,
            grant_id=grant.id,
            client_name=clean_label(label) or grant.client_name,
            bound_role=grant.agent_role,
            tools_off=tools_off(_features_from(features, grant.features_saved)),
            hours=Hours.from_json(hours, grant.hours_saved),
            limits=limits,
            # Which agent of a trusted issuer this is, for the activity log only.
            workload=workload,
        )

    def may_still(self, grant_id: str, tool: str) -> bool:
        """Whether a connected app, not one on a file list, may use `tool` at this moment,
        read anew: its connection, level, switches and hours."""
        grant = self._grant(grant_id) if _GRANT_ID.fullmatch(grant_id or "") else None
        if grant is None or not self._may_act(grant.email) or grant.agent_role is not None:
            return False
        parts = [ALL_HOURS, *(name for name, tools in HOUR_PARTS.items() if tool in tools)]
        hours = self._hours(grant)
        return (
            tool in ROLE_TOOLS[Role(self.role_of(grant))]
            and tool not in tools_off(self._features(grant))
            and not any(hours.closed(part) for part in parts)
        )

    def set_features(self, grant_id: str, email: str, features: dict[str, bool]) -> bool:
        """The owner switches parts of one of their apps on or off. Applies on its next call."""
        if _GRANT_ID.fullmatch(grant_id) is None:
            return False
        grant = self._grant(grant_id)
        if grant is None or grant.email != email:
            return False
        self.store.set(_features_key(grant.id), _features_json(features))
        if not grant.features_saved:
            # Best effort, as for roles: an app from before the switches is marked now.
            self._mark(grant, "features_saved")
        return True

    def switch_part(self, grant_id: str, email: str, part: str, on: bool) -> bool:
        """Turn one part of the owner's app on or off because of something they chose on
        another page, and leave the rest as it is. False: it is not their app."""
        grant = self._own_grant(grant_id, email)
        if grant is None:
            return False
        features = {**self._features(grant), part: on}
        if not self.set_features(grant_id, email, features):
            return False
        audit_owner(
            "oauth_features",
            grant=grant_id[-5:],
            client=grant.client_name,
            off=switches_off(features),
        )
        return True

    def _hours(self, grant: "OAuthGrant") -> Hours:
        return Hours.from_json(self.store.get(_hours_key(grant.id)), grant.hours_saved)

    def _own_grant(self, grant_id: str, email: str) -> "OAuthGrant | None":
        grant = self._grant(grant_id) if _GRANT_ID.fullmatch(grant_id) else None
        return grant if grant is not None and grant.email == email else None

    def add_window(self, grant_id: str, email: str, window: Window) -> bool:
        """The owner sets hours for one of their apps. Applies on its next call. Raises
        HoursError."""
        grant = self._own_grant(grant_id, email)
        if grant is None:
            return False
        self._change_hours(grant, lambda hours: hours.adding(window))
        return True

    def remove_window(self, grant_id: str, email: str, window_id: str) -> Window | None:
        """The owner removes hours. Returns the ones removed, or None if not there."""
        grant = self._own_grant(grant_id, email)
        if grant is None:
            return None
        gone = next((w for w in self._hours(grant).windows if w.id == window_id), None)
        if gone is not None:
            self._change_hours(grant, lambda hours: hours.without(window_id))
        return gone

    def clear_hours(self, grant_id: str, email: str) -> bool:
        """The owner lets one of their apps be used at any time again."""
        grant = self._own_grant(grant_id, email)
        if grant is None:
            return False
        self._change_hours(grant, lambda _: Hours())
        return True

    def _change_hours(self, grant: "OAuthGrant", edit: Callable[[Hours], Hours]) -> None:
        change_key(
            self.store,
            _hours_key(grant.id),
            lambda raw: edit(Hours.from_json(raw, grant.hours_saved)).to_json(),
        )
        # Best effort, as for the switches: the grant is signed and says hours exist, so
        # deleting the record cannot open what it closed. A token refresh can win the race
        # for the grant, so it is tried again.
        for _ in range(3):
            if grant.hours_saved or self._mark(grant, "hours_saved"):
                break

    def _mark_limited(self, subject: Subject) -> bool:
        """Before a limit is saved for one of a person's apps: the grant, which is signed,
        says so, and a limit that goes missing then refuses instead of allowing."""
        grant = self._own_grant(subject.id, subject.email)
        # A token refresh can win the race for the grant, so it is tried again.
        return grant is not None and (
            grant.limits_saved or any(self._mark(grant, "limits_saved") for _ in range(3))
        )

    def _label(self, grant_id: str) -> str | None:
        return clean_label(self.store.get(_label_key(grant_id)))

    def set_label(self, grant_id: str, email: str, label: str | None) -> str | None:
        """The owner names one of their connections. An empty name goes back to the name
        the app registered with. Returns the name now shown, or None if not theirs."""
        if _GRANT_ID.fullmatch(grant_id) is None:
            return None
        grant = self._grant(grant_id)
        if grant is None or grant.email != email:
            return None
        cleaned = clean_label(label)
        if cleaned is None or cleaned == grant.client_name:
            self.store.delete(_label_key(grant.id))
            return grant.client_name
        self.store.set(_label_key(grant.id), cleaned)
        return cleaned

    def set_org(self, email: str, grant_id: str, pointer: str | None) -> bool:
        """Which organization this connection's activity is recorded for (orgs.py). It
        changes nothing about what the connection may do."""
        if self._own_grant(grant_id, email) is None:
            return False
        if pointer is None:
            self.store.delete(_org_key(grant_id))
        else:
            self.store.set(_org_key(grant_id), pointer)
        return True

    def _note_use(self, grant_id: str, current: str | None) -> None:
        """Write down the last use, at most once a minute. `current` is what is stored."""
        now = utc_now()
        if current is not None and current[:16] == now[:16]:
            return
        self.store.set(_seen_key(grant_id), now, ex=REFRESH_TTL)

    def _grant(self, grant_id: str) -> OAuthGrant | None:
        if not grant_id:
            return None
        return self._parse_grant(grant_id, self.store.hget(GRANTS_KEY, grant_id))

    @staticmethod
    def _parse_grant(grant_id: str, raw: str | None) -> OAuthGrant | None:
        """The stored grant, only if it is readable and is the one that was asked for."""
        if not raw:
            return None
        try:
            grant = OAuthGrant.from_json(raw)
        except (ValueError, KeyError, TypeError):
            return None
        if not _same(grant.id, grant_id):
            return None
        return grant

    def _save_grant(self, grant: OAuthGrant) -> None:
        # In the account's list first, so it is there without being shown only if that
        # failed, and then until its next use or the daily sweep.
        self._list_grant(grant)
        self.store.hset(GRANTS_KEY, grant.id, grant.to_json())

    def _list_grant(self, grant: OAuthGrant) -> None:
        """Put a connection in its account's list. The list only decides what is shown
        (`_listed`), so a store that fails here does not fail the request."""
        try:
            self.store.hset(_of_key(grant.email), grant.id, "1")
        except Exception:  # noqa: BLE001 - see above
            logger.warning("could not list a connection for its account", exc_info=True)

    def _consume(self, key: str) -> str | None:
        return self.store.getdel(key)


def clean_agents(values: list[str]) -> list[str]:
    """Agent ids an owner typed (one per line or comma): trimmed, printable, no repeats."""
    out: list[str] = []
    for value in values:
        for item in value.replace(",", "\n").splitlines():
            agent = item.strip()
            if not agent:
                continue
            if len(agent) > MAX_WAG_AGENT or not agent.isprintable() or " " in agent:
                raise WagError("An agent id is not valid. Paste the id exactly, one per line.")
            if agent not in out:
                out.append(agent)
    if len(out) > MAX_WAG_AGENTS:
        raise WagError(f"List at most {MAX_WAG_AGENTS} agents.")
    return out


class QueryMapping:
    def __init__(self, data: Mapping[str, str]):
        self._data = data

    def getlist(self, key: str) -> list[str]:
        value = self._data.get(key)
        if value is None or value == "":
            return []
        return [value]


def _oauth_error(error: str, description: str, status: int) -> JSONResponse:
    return JSONResponse(
        {"error": error, "error_description": description},
        status_code=status,
        headers=_NO_STORE,
    )


def _from_another_site(request: Request, base_url: str) -> bool:
    """Whether a browser says a page on another website made this request. Browsers send
    `Origin` with every cross-site POST. Desktop apps that send some other kind of origin
    (`vscode-file://`, `null`) are not websites and are left alone. A `null` or missing
    origin is refused when the browser marks the request `Sec-Fetch-Site: cross-site`: a
    sandboxed frame on any site sends `Origin: null` too. An app's own origin
    (`vscode-file://`) is not checked against that header, which an embedded browser sends
    for every request to this server."""
    origin = request.headers.get("origin", "").strip().rstrip("/").lower()
    if origin in ("", "null"):
        return request.headers.get("sec-fetch-site", "").strip().lower() == "cross-site"
    if not origin.startswith(("http://", "https://")):
        return False
    own = {base_url.rstrip("/").lower(), str(request.base_url).rstrip("/").lower()}
    return origin not in own


class _TooLarge(Exception):
    pass


async def _body(request: Request) -> bytes:
    """The request body, read no further than MAX_BODY."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY:
            raise _TooLarge
        chunks.append(chunk)
    return b"".join(chunks)


async def _json_object(request: Request) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "")
    if "application/json" not in content_type.lower():
        raise RegistrationError("invalid_client_metadata", "Content-Type must be application/json.")
    try:
        payload = json.loads(await _body(request))
    except _TooLarge:
        raise RegistrationError("invalid_client_metadata", "The request is too large.") from None
    except Exception:
        raise RegistrationError("invalid_client_metadata", "body must be JSON") from None
    if not isinstance(payload, dict):
        raise RegistrationError("invalid_client_metadata", "body must be a JSON object")
    return payload


async def _token_form(request: Request) -> dict[str, str]:
    content_type = request.headers.get("content-type", "").lower()
    try:
        body = await _body(request)
    except _TooLarge:
        raise TokenError("invalid_request", "The request is too large.") from None
    if "application/json" in content_type:
        try:
            payload = json.loads(body)
        except Exception:
            raise TokenError("invalid_request", "body must be JSON") from None
        if not isinstance(payload, dict):
            raise TokenError("invalid_request", "body must be an object")
        return {str(k): v for k, v in payload.items() if isinstance(v, str)}
    if "multipart/" in content_type:
        # Never parsed: a file part would be written to disk whatever its size.
        raise TokenError("invalid_request", "Send the form as application/x-www-form-urlencoded.")
    try:
        pairs = parse_qsl(body.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError:
        raise TokenError("invalid_request", "body must be a form") from None
    return dict(pairs)


def _pkce_ok(verifier: str, challenge: str) -> bool:
    if _VERIFIER.fullmatch(verifier) is None or _CHALLENGE.fullmatch(challenge) is None:
        return False
    return _same(pkce_s256(verifier), challenge)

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
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, NamedTuple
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
from .policy import FEATURES, feature_default, tools_off
from .ratelimit import allow, ip_identity
from .store import KeyValueStore, purpose_fernet, read_many, utc_now
from .wag import ACCESS_TTL as WAG_ACCESS_TTL
from .wag import JWT_BEARER, WAG_PROFILE, IssuerKeys, WagError, check_issuer
from .wag import unverified_claims as wag_unverified_claims
from .wag import verify as wag_verify

logger = logging.getLogger(__name__)

SCOPE = "drive"
CODE_TTL = 300
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
MAX_ACCESS_TOKENS = 20
MAX_REDIRECTS = 16
# Registering stores nothing. The client id is the registration itself (its name, redirect
# addresses and time), signed with a key derived from SESSION_SECRET, so anyone may register
# as often as they like without filling the store or pushing anyone else's client out.
CLIENT_ID_PREFIX = "c1."
MAX_CLIENT_ID = 2048
# Approvals whose code was never exchanged that one approval may clean up.
PRUNE_BATCH = 50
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
_WAG_TENANT = re.compile(r"^brt_[A-Za-z0-9_-]{16,64}$")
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


_VERIFIER = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_CHALLENGE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_GRANT_ID = re.compile(r"^[A-Za-z0-9_-]{8,128}$")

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


class RegistrationError(Exception):
    def __init__(self, error: str, description: str, status: int = 400):
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status


class TokenError(Exception):
    def __init__(self, error: str, description: str, status: int = 400):
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status


class AuthorizeError(Exception):
    """`redirect_uri` is set only when it is already known to be an allowed, registered URI."""

    def __init__(
        self,
        error: str,
        description: str,
        redirect_uri: str | None = None,
        state: str | None = None,
    ):
        super().__init__(description)
        self.error = error
        self.description = description
        self.redirect_uri = redirect_uri
        self.state = state


@dataclass
class OAuthClientRecord:
    client_id: str
    client_name: str
    redirect_uris: list[str]
    created_at: str

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> "OAuthClientRecord":
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("client record is corrupt")
        uris = data.get("redirect_uris")
        if not isinstance(uris, list) or not all(isinstance(u, str) for u in uris):
            raise ValueError("client record is corrupt")
        return cls(
            client_id=str(data["client_id"]),
            client_name=str(data.get("client_name") or "MCP client"),
            redirect_uris=list(uris),
            created_at=str(data.get("created_at") or ""),
        )


@dataclass
class OAuthGrant:
    id: str
    client_id: str
    client_name: str
    email: str
    created_at: str
    last_used: str | None = None
    access_hashes: list[str] = field(default_factory=list)
    refresh_hash: str | None = None
    code_hash: str | None = None
    refresh_until: int = 0
    # Set on every approval since apps have roles. A grant without it predates roles and
    # keeps full access; a grant with it whose role key is missing fails closed to read.
    roles: bool = False
    # The named role (agent_roles.py) this connection was approved for, when the app
    # signed in through `/mcp/role/<slug>`. None is a connection to plain `/mcp`.
    agent_role: str | None = None
    # Set once the app's switches (policy.FEATURES) are written down, which every approval
    # since does. The grant is signed, so from then on a switches record that goes
    # missing turns every part off instead of back on.
    features_saved: bool = False
    # Set when this is a trusted WAG issuer (trust_issuer), not an app that signed in,
    # with the `aud_tenant` the platform puts in each agent's grant.
    wag_issuer: str | None = None
    wag_tenant: str | None = None
    # The agents (`sub` or `agent_id`) of that issuer allowed to connect. Empty is all.
    wag_agents: list[str] = field(default_factory=list)

    def to_json(self) -> str:
        data = asdict(self)
        if self.wag_issuer is None:
            # An app's record stays exactly as it was before WAG existed.
            del data["wag_issuer"], data["wag_tenant"], data["wag_agents"]
        return json.dumps(data, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> "OAuthGrant":
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("grant record is corrupt")
        hashes = data.get("access_hashes") or []
        if not isinstance(hashes, list):
            raise ValueError("grant record is corrupt")
        return cls(
            id=str(data["id"]),
            client_id=str(data["client_id"]),
            client_name=str(data.get("client_name") or "MCP client"),
            email=str(data.get("email") or ""),
            created_at=str(data.get("created_at") or ""),
            last_used=data.get("last_used"),
            access_hashes=[str(h) for h in hashes],
            refresh_hash=data.get("refresh_hash"),
            code_hash=data.get("code_hash"),
            refresh_until=int(data.get("refresh_until") or 0),
            roles=bool(data.get("roles", False)),
            agent_role=str(data["agent_role"]) if data.get("agent_role") else None,
            features_saved=bool(data.get("features_saved", False)),
            wag_issuer=str(data["wag_issuer"]) if data.get("wag_issuer") else None,
            wag_tenant=str(data["wag_tenant"]) if data.get("wag_tenant") else None,
            wag_agents=[str(a) for a in data.get("wag_agents") or [] if isinstance(a, str)],
        )


@dataclass(frozen=True)
class GrantView:
    id: str
    client_name: str
    created_at: str
    last_used: str | None
    role: str = Role.ADMIN.value
    # Full only because it was connected before apps had roles; the owner never chose it.
    legacy_full: bool = False
    # The name the app registered with. `client_name` above is what to show: the owner's
    # own name for the connection when they gave it one, otherwise this.
    app_name: str = ""
    renamed: bool = False
    # The named role this connection is limited to, if it signed in through one.
    agent_role: str | None = None
    # policy.FEATURES the owner left on for this app.
    features: dict[str, bool] = field(default_factory=dict)
    # When the connection ends (seconds since 1970): REFRESH_TTL after approval, however
    # often it is used. 0 when not known yet. The app must be approved again after it.
    ends_at: int = 0
    # A trusted WAG issuer: its URL, its aud_tenant, and the agents limited to (empty is
    # every agent).
    wag_issuer: str | None = None
    wag_tenant: str | None = None
    wag_agents: tuple[str, ...] = ()


# What a connected app may do, chosen by the owner on the consent page and changeable
# later. A connection approved before roles existed has no stored role: it stays admin.
APP_ROLES: tuple[str, ...] = (Role.VIEWER.value, Role.EDITOR.value, Role.ADMIN.value)
DEFAULT_APP_ROLE = Role.VIEWER.value


@dataclass(frozen=True)
class AuthorizeRequest:
    client_id: str
    client_name: str
    redirect_uri: str
    state: str
    code_challenge: str
    resource: str
    requested_scope: str

    def to_dict(self) -> dict[str, str]:
        return {
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "state": self.state,
            "code_challenge": self.code_challenge,
            "code_challenge_method": "S256",
            "response_type": "code",
            "resource": self.resource,
            "scope": self.requested_scope,
        }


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


def _at_key(digest: str) -> str:
    return f"oauth:at:{digest}"


def _rt_key(digest: str) -> str:
    return f"oauth:rt:{digest}"


def _code_key(digest: str) -> str:
    return f"oauth:code:{digest}"


def _retired_key(digest: str) -> str:
    return f"oauth:rtused:{digest}"


def _role_key(grant_id: str) -> str:
    return f"oauth:role:{grant_id}"


def _chosen_key(grant_id: str) -> str:
    """Set once the owner picked a role for an app from before roles existed."""
    return f"oauth:rolechosen:{grant_id}"


def _pinned_key(grant_id: str) -> str:
    """Set when the role of an app from before roles existed was written down for it."""
    return f"oauth:rolepinned:{grant_id}"


def _features_key(grant_id: str) -> str:
    """Parts of the connection the owner switched on or off for this app (policy.FEATURES).
    Missing means everything stays on, as for every app connected before the switches."""
    return f"oauth:features:{grant_id}"


def _features_json(features: dict[str, bool]) -> str:
    return json.dumps(
        {name: bool(features.get(name, feature_default(name))) for name in FEATURES},
        sort_keys=True,
    )


def _features_from(raw: str | None, saved_before: bool = False) -> dict[str, bool]:
    """The saved switches as `features_of` reads them: a missing part has its default
    (policy.FEATURE_DEFAULTS: on, except acting on X), unreadable is all off. A missing
    record has the defaults only for an app whose switches were never written down
    (`saved_before` False, from before the switches existed); for any other it was
    deleted, and every part is off."""
    if raw is None:
        if saved_before:
            return {name: False for name in FEATURES}
        return {name: feature_default(name) for name in FEATURES}
    try:
        saved = json.loads(raw)
    except (TypeError, ValueError):
        saved = None
    if not isinstance(saved, dict):
        return {name: False for name in FEATURES}
    return {
        name: saved[name] is True if name in saved else feature_default(name) for name in FEATURES
    }


def _label_key(grant_id: str) -> str:
    """The owner's own name for a connection. A side key, like the role, so a token refresh
    rewriting the grant record never loses it."""
    return f"oauth:label:{grant_id}"


def _seen_key(grant_id: str) -> str:
    return f"oauth:seen:{grant_id}"


class _SideValues(NamedTuple):
    """What `McpOAuth.list_grants` reads beside each grant. The fields are read by name,
    and `_side_reads` builds its keys from the same names, so the two cannot drift."""

    label: str | None
    seen: str | None
    role: str | None
    chosen: str | None
    pinned: str | None
    features: str | None


_SIDE_KEYS: dict[str, Callable[[str], str]] = {
    "label": _label_key,
    "seen": _seen_key,
    "role": _role_key,
    "chosen": _chosen_key,
    "pinned": _pinned_key,
    "features": _features_key,
}
if tuple(_SIDE_KEYS) != _SideValues._fields:  # checked once, at import
    raise RuntimeError("_SIDE_KEYS must name exactly the fields of _SideValues")


def _side_reads(grant_id: str) -> list[tuple[str, str | None]]:
    """The store reads for one grant's side keys, in `_SideValues` field order."""
    return [(_SIDE_KEYS[name](grant_id), None) for name in _SideValues._fields]


# How many grants `list_grants` reads per round trip.
_LIST_BATCH = 25


def _bounce_key(digest: str) -> str:
    return f"oauth:bounce:{digest}"


def _code_used_key(digest: str) -> str:
    return f"oauth:codeused:{digest}"


def _revoked_key(grant_id: str) -> str:
    return f"oauth:revoked:{grant_id}"


def _wag_tenant_key(tenant: str) -> str:
    """Which trusted issuer (grant id) an `aud_tenant` belongs to."""
    return f"oauth:wagtenant:{hashlib.sha256(tenant.encode()).hexdigest()}"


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
        self.metadata_url = protected_resource_metadata_url(self.base_url)
        # Called with (email, grant_id) after any grant is removed, whatever the reason.
        self.on_revoke: Callable[[str, str], object] | None = None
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
            return RedirectPlatform("this server's test page", host, test=True)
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
            saved = json.loads(raw)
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
            f"<p>error: {error}</p><p>Test callback. Do not give this page's address to anyone.</p>"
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
            data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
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

    def prune(self, *, now: float | None = None) -> int:
        """Remove approvals whose code was never exchanged: the code ended after CODE_TTL,
        so the grant can never get a token. Removed with `revoke`, which also stops an
        exchange somehow still in flight from putting it back. At most PRUNE_BATCH per
        call, so clean-up never turns one request into a long one. Returns how many."""
        current = time.time() if now is None else now
        removed = 0
        try:
            for grant_id, raw in self.store.hgetall(GRANTS_KEY).items():
                if removed >= PRUNE_BATCH:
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
        mine.sort(
            key=lambda g: (
                # A trusted issuer keeps no tokens on its record but is in use, not an
                # approval nobody came back for.
                bool(g.access_hashes or g.refresh_hash or g.wag_issuer),
                str(g.last_used or g.created_at),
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
                description = "Unknown client."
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

    def approve(
        self,
        email: str,
        pending: AuthorizeRequest,
        role: str = DEFAULT_APP_ROLE,
        features: dict[str, bool] | None = None,
    ) -> str:
        if not self._may_act(email):
            raise AuthorizeError("access_denied", "This account cannot approve connections.")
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
            agent_role=self.bound_role(pending.resource) or None,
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
        # Approvals whose app never came back for its code are cleared here.
        self.prune()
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
            raise WagError("That role was not found.")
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
        self.store.set(_features_key(grant.id), _features_json(features or {}))
        assert grant.wag_tenant is not None
        self.store.set(_wag_tenant_key(grant.wag_tenant), grant.id)
        self._save_grant(grant)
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
            saved = json.loads(raw)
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
        raw = self._consume(_rt_key(digest))
        if raw is None:
            retired = self.store.get(_retired_key(digest))
            if retired:
                # A refresh token used twice: one of the two copies was stolen.
                self.revoke(retired, reason="refresh_reuse")
            raise TokenError("invalid_grant", "refresh token is not valid")
        try:
            saved = json.loads(raw)
        except ValueError:
            raise TokenError("invalid_grant", "refresh token is not valid") from None
        grant = self._grant(str(saved.get("grant_id", "")))
        if (
            grant is None
            or not self._may_act(grant.email)
            or not _same(grant.client_id, client_id)
            or grant.refresh_hash is None
            or not _same(grant.refresh_hash, digest)
            # A connection refreshes only for the address it was approved for.
            or form.get("resource") != self.role_resource(grant.agent_role)
        ):
            if grant is not None and grant.refresh_hash is not None:
                if not _same(grant.refresh_hash, digest):
                    self.revoke(grant.id, reason="refresh_mismatch")
                else:
                    # The token itself is current; the request was wrong (another client's
                    # id, or Drive is disconnected right now). Put it back so the grant is
                    # not left listed with a refresh token nobody can use.
                    left = grant.refresh_until - int(time.time())
                    if left > 0:
                        self.store.set(_rt_key(digest), raw, ex=left)
            raise TokenError("invalid_grant", "refresh token is not valid")
        remaining = grant.refresh_until - int(time.time())
        if remaining <= 0:
            self.revoke(grant.id, reason="expired")
            raise TokenError("invalid_grant", "refresh token is expired")
        self.store.set(_retired_key(digest), grant.id, ex=remaining)
        grant.refresh_hash = None
        return self._issue_tokens(grant, remaining=remaining)

    def _issue_tokens(self, grant: OAuthGrant, remaining: int | None = None) -> dict[str, Any]:
        now = int(time.time())
        if grant.refresh_until <= 0:
            grant.refresh_until = now + REFRESH_TTL
        if remaining is None:
            remaining = grant.refresh_until - now
        if remaining <= 0:
            self.revoke(grant.id, reason="expired")
            raise TokenError("invalid_grant", "refresh token is expired")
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
        grant.access_hashes.append(access_digest)
        while len(grant.access_hashes) > MAX_ACCESS_TOKENS:
            self.store.delete(_at_key(grant.access_hashes.pop(0)))
        grant.refresh_hash = refresh_digest
        grant.last_used = utc_now()
        self._save_grant(grant)
        if self.store.get(_revoked_key(grant.id)):
            # Revoked while these tokens were being written: that save just put the
            # grant back. Remove it and the new tokens again.
            self.revoke(grant.id)
            raise TokenError("invalid_grant", "this connection was removed")
        return {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": access_ttl,
            "refresh_token": refresh,
            "scope": SCOPE,
        }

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
            saved = json.loads(raw)
            grant_id = str(saved.get("grant_id", ""))
        except (ValueError, TypeError, AttributeError):
            return None
        if not grant_id:
            return None
        # Every call pays for this, so the grant and its side keys are one round trip.
        # Nothing read here is used unless the grant below is the one the token names.
        grant_raw, role, chosen, seen, label, features = read_many(
            self.store,
            [
                (GRANTS_KEY, grant_id),
                (_role_key(grant_id), None),
                (_chosen_key(grant_id), None),
                (_seen_key(grant_id), None),
                (_label_key(grant_id), None),
                (_features_key(grant_id), None),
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
        # Last-use is a side key. Rewriting the grant here races _issue_tokens and can
        # drop a refresh hash or access hash that was saved in between.
        self._note_use(grant.id, seen)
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
            # Which agent of a trusted issuer this is, for the activity log only.
            workload=str(saved["workload"])[:MAX_WAG_AGENT] if saved.get("workload") else None,
        )

    def list_grants(self, email: str | None) -> list[GrantView]:
        if not email:
            return []
        grants: list[OAuthGrant] = []
        for raw in self.store.hgetall(GRANTS_KEY).values():
            try:
                grant = OAuthGrant.from_json(raw)
            except (ValueError, KeyError, TypeError):
                continue
            # A grant with no tokens is an approval whose code was never redeemed. A
            # trusted issuer is listed from the start: its agents may not have come yet.
            if grant.email == email and (
                grant.refresh_hash or grant.access_hashes or grant.wag_issuer
            ):
                grants.append(grant)
        views: list[GrantView] = []
        # Each grant's side keys, a batch of grants per round trip. Several dashboard
        # pages list the connections, and one read per key was six round trips per app.
        for start in range(0, len(grants), _LIST_BATCH):
            chunk = grants[start : start + _LIST_BATCH]
            values = read_many(self.store, [r for grant in chunk for r in _side_reads(grant.id)])
            width = len(_SideValues._fields)
            for index, grant in enumerate(chunk):
                side = _SideValues(*values[index * width : (index + 1) * width])
                label = clean_label(side.label)
                seen, role, chosen = side.seen, side.role, side.chosen
                if chosen is not None:
                    legacy_full = False
                elif side.pinned is not None:
                    legacy_full = role == Role.ADMIN.value
                else:
                    legacy_full = not grant.roles and role is None
                views.append(
                    GrantView(
                        id=grant.id,
                        client_name=label or grant.client_name,
                        created_at=grant.created_at,
                        last_used=seen
                        if seen and (grant.last_used or "") < seen
                        else grant.last_used,
                        role=self._role_from(grant, role, chosen is not None),
                        legacy_full=legacy_full,
                        app_name=grant.client_name,
                        renamed=label is not None,
                        agent_role=grant.agent_role,
                        features=_features_from(side.features, grant.features_saved),
                        ends_at=grant.refresh_until,
                        wag_issuer=grant.wag_issuer,
                        wag_tenant=grant.wag_tenant,
                        wag_agents=tuple(grant.wag_agents),
                    )
                )
        views.sort(key=lambda item: item.created_at, reverse=True)
        return views

    def revoke_all(self, email: str) -> tuple[int, int]:
        """End every connection of `email`, including approvals whose code has not been
        exchanged yet (list_grants does not show those). Returns (ended, failed): one
        failure does not stop the rest.

        A full scan of the grants hash, like `_make_room` and `prune`: grants are not
        indexed by account. It runs only when a person presses Disconnect all. A second
        pass catches a connection approved while the first one ran (an approval in
        another tab); one approved after both passes is a new choice the person made."""
        ended = failed = 0
        for _ in range(2):
            found = 0
            for grant_id, raw in self.store.hgetall(GRANTS_KEY).items():
                try:
                    if OAuthGrant.from_json(raw).email != email:
                        continue
                except (ValueError, KeyError, TypeError):
                    continue
                found += 1
                try:
                    if self.revoke(grant_id, email):
                        ended += 1
                except Exception:
                    failed += 1
                    logging.getLogger(__name__).warning("revoke_all: one connection failed")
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
        self.store.delete(_seen_key(grant.id))
        self.store.delete(_role_key(grant.id))
        self.store.delete(_chosen_key(grant.id))
        self.store.delete(_label_key(grant.id))
        self.store.delete(_features_key(grant.id))
        if grant.wag_tenant:
            self.store.delete(_wag_tenant_key(grant.wag_tenant))
        self.store.hdel(GRANTS_KEY, grant.id)
        if reason:
            self._audit_ended(grant, reason)
        if self.on_revoke is not None:
            try:
                self.on_revoke(grant.email, grant.id)
            except Exception:  # noqa: BLE001 - the grant is gone either way
                logging.getLogger(__name__).exception("oauth_on_revoke_failed")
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
            logging.getLogger(__name__).warning("could not audit an ended connection")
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

    def _legacy_full(self, grant: "OAuthGrant") -> bool:
        """Full access only because the app was connected before roles existed, and the
        owner has not chosen since. True both before and after that role is written down."""
        if self.store.get(_chosen_key(grant.id)) is not None:
            return False
        if self.store.get(_pinned_key(grant.id)) is not None:
            return self.store.get(_role_key(grant.id)) == Role.ADMIN.value
        return not grant.roles and self.store.get(_role_key(grant.id)) is None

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
        """Set a flag (`roles`, `features_saved`) on the stored grant, only if nothing
        else changed it meanwhile (a token refresh rewrites the same record). False when
        it lost that race."""
        replace = getattr(self.store, "hreplace", None)
        if replace is None:
            return False
        try:
            # The stored text, not this object written out again: an older record may
            # be spelled differently and would never compare equal.
            before = self.store.hget(GRANTS_KEY, grant.id)
            if not before:
                return False
            after = json.dumps({**json.loads(before), flag: True}, separators=(",", ":"))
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
        saved_before = grant.features_saved if grant is not None else True
        return _features_from(self.store.get(_features_key(grant_id)), saved_before)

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

    def display_name(self, grant: "OAuthGrant") -> str:
        """What to call this connection: the owner's name for it, else the app's own."""
        return self._label(grant.id) or grant.client_name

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

    def _note_use(self, grant_id: str, current: str | None) -> None:
        """Write down the last use, at most once a minute. `current` is what is stored."""
        now = utc_now()
        if current is not None and current[:16] == now[:16]:
            return
        self.store.set(_seen_key(grant_id), now, ex=REFRESH_TTL)

    def _displayed_last_used(self, grant: OAuthGrant) -> str | None:
        seen = self.store.get(_seen_key(grant.id))
        if seen and (grant.last_used or "") < seen:
            return seen
        return grant.last_used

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
        self.store.hset(GRANTS_KEY, grant.id, grant.to_json())

    def _consume(self, key: str) -> str | None:
        consume = getattr(self.store, "getdel", None)
        if consume is None:
            value = self.store.get(key)
            if value is not None:
                self.store.delete(key)
            return value
        return consume(key)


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

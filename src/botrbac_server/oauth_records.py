"""What the OAuth server stores and raises: a registered client, a connected app (its
grant), the view of one the dashboard shows, a parsed authorize request, and the three
errors its endpoints answer with. No behaviour: `mcp_oauth.py` reads and writes these."""

import json
from dataclasses import asdict, dataclass, field

from .config import Role
from .hours import ANY_TIME, Hours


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
    # Set once hours (hours.py) were saved for this app, for the same reason: from then on
    # an hours record that goes missing closes everything instead of opening it.
    hours_saved: bool = False
    # Set once a limit (limits.py) was set for this app, for the same reason.
    limits_saved: bool = False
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
        if not self.hours_saved:
            del data["hours_saved"]
        if not self.limits_saved:
            del data["limits_saved"]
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
            hours_saved=bool(data.get("hours_saved", False)),
            limits_saved=bool(data.get("limits_saved", False)),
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
    # When it may use what it has. Hours() is any time.
    hours: Hours = ANY_TIME
    # A limit was set for it once (limits.py), so its record has to be there.
    limits_saved: bool = False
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

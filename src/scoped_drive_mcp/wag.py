"""Workload Authorization Grant (WAG): verify an agent's signed grant at /oauth/token.

A platform that runs agents (Claude Managed Agents today) signs a short-lived JWT for one
agent and the agent presents it at the token endpoint with
`grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer` (RFC 7523,
draft-carleton-workload-authz-grant). Nobody clicks Allow. Instead the owner trusts the
platform's issuer once, on the dashboard (mcp_oauth.McpOAuth.trust_issuer), and the grant
names that registration in `aud_tenant`.

This module only checks the JWT: its type, algorithm, signature under the registered
issuer's own keys, audience and times. Which registration it matches, which agents may use
it, replay and the token that comes back are in mcp_oauth.py.

The issuer's keys are fetched from `<issuer>/.well-known/openid-configuration` and its
`jwks_uri`, only for an issuer someone registered, only from hosts on
`WAG_ISSUER_HOSTS`, only over HTTPS to a public address (the same checks as wake-ups).
"""

from __future__ import annotations

import hashlib
import json
import logging
import socket
import ssl
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.client import HTTPSConnection
from typing import Any

import jwt

from .store import KeyValueStore
from .wake import Lookup, approve_url, inspect_url

logger = logging.getLogger(__name__)

JWT_BEARER = "urn:ietf:params:oauth:grant-type:jwt-bearer"
WAG_PROFILE = "urn:ietf:params:oauth:grant-profile:wag"
WAG_TYP = "oauth-wag+jwt"
# Asymmetric only: `none` and HMAC are never accepted (anyone holding an HMAC "key" from
# a public JWK set could sign). Anthropic signs with ES256 today.
ALGORITHMS = frozenset({"ES256", "ES384", "RS256", "PS256"})
# Hosts whose issuers an owner may trust, unless WAG_ISSUER_HOSTS says otherwise.
DEFAULT_ISSUER_HOSTS = ("identity.anthropic.com",)
# Clock difference allowed between the issuer and this server.
SKEW = 30
# A grant is meant to be spent at once: Anthropic's live 45 seconds. Refused past this.
MAX_LIFETIME = 600
# The access token a grant buys. No refresh token: the platform signs a new grant.
ACCESS_TTL = 300
# The largest grant read, and the largest metadata or key set fetched.
MAX_ASSERTION = 16 * 1024
MAX_DOCUMENT = 64 * 1024
# How long fetched keys are kept, and how often an unknown `kid` may fetch them again.
KEYS_TTL = 600
REFETCH_EVERY = 60
# While another request fetches a cold cache, how long to wait for its keys.
WAIT_FOR_FETCH = 3.0
WAIT_STEP = 0.25
TIMEOUT = 5.0

Fetcher = Callable[[str], Mapping[str, Any]]


class WagError(Exception):
    """A grant was refused. `description` is safe to send back to whoever presented it."""

    def __init__(self, description: str, error: str = "invalid_grant"):
        super().__init__(description)
        self.error = error
        self.description = description


def issuer_hosts(raw: str | None) -> tuple[str, ...]:
    """WAG_ISSUER_HOSTS as a tuple of lower-case host names. Empty turns WAG off."""
    if raw is None:
        return DEFAULT_ISSUER_HOSTS
    return tuple(h.strip().lower() for h in raw.split(",") if h.strip())


def check_issuer(raw: str, hosts: tuple[str, ...]) -> str:
    """An issuer URL an owner typed, if it may be trusted: `https`, no query, fragment,
    user or port, on an allowed host. Compared later by exact string, so only the
    surrounding spaces are removed."""
    issuer = (raw or "").strip()
    if not issuer or len(issuer) > 300 or any(ch.isspace() for ch in issuer):
        raise WagError("Enter the issuer URL exactly as the platform shows it.")
    try:
        inspect_url(issuer, hosts)
    except ValueError as exc:
        if str(exc) == "webhook_host_not_allowed":
            allowed = ", ".join(hosts) or "none"
            raise WagError(
                f"That issuer’s host is not allowed here (allowed: {allowed})."
            ) from None
        raise WagError("The issuer must be an https:// URL with no query or port.") from None
    return issuer


def unverified_claims(assertion: str) -> dict[str, Any]:
    """The claims, read without checking anything, to find the registration. Nothing read
    here is trusted until `verify` has checked the signature under that registration."""
    if not assertion or len(assertion) > MAX_ASSERTION:
        raise WagError("assertion is missing or too large", "invalid_request")
    try:
        claims: dict[str, Any] = jwt.decode(assertion, options={"verify_signature": False})
    except jwt.PyJWTError:
        raise WagError("The assertion is not a JWT. The platform must fix it.") from None
    return claims


def _audience_ok(aud: object, accepted: tuple[str, ...]) -> bool:
    """`aud` is exactly one accepted value: as a string or as the only item of a list."""
    if isinstance(aud, list):
        if len(aud) != 1:
            return False
        aud = aud[0]
    return isinstance(aud, str) and aud in accepted


def verify(
    assertion: str,
    issuer: str,
    keys: Callable[[str, bool], list[dict[str, Any]]],
    audiences: tuple[str, ...],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """The checked claims of a grant from `issuer`, or WagError.

    `keys(issuer, refresh)` gives that issuer's JWK set; it is asked once more, with
    refresh=True, when no key has the grant's `kid` (the issuer rotated its keys). Keys
    are never taken from the grant itself (`jwk`, `jku`, `x5u` are ignored)."""
    try:
        header = jwt.get_unverified_header(assertion)
    except jwt.PyJWTError:
        raise WagError("The assertion is not a JWT. The platform must fix it.") from None
    typ = str(header.get("typ") or "").lower()
    if typ not in (WAG_TYP, f"application/{WAG_TYP}"):
        raise WagError(f"The assertion’s typ must be {WAG_TYP}. The platform must fix it.")
    alg = header.get("alg")
    if alg not in ALGORITHMS:
        raise WagError("The assertion is not signed with an accepted algorithm.")
    kid = header.get("kid")
    if not isinstance(kid, str) or not kid:
        raise WagError("The assertion names no signing key (kid).")
    jwk = _find_key(keys(issuer, False), kid) or _find_key(keys(issuer, True), kid)
    if jwk is None:
        raise WagError(
            "The issuer has no key with the assertion’s kid. If it just rotated its keys, "
            "try again in a minute."
        )
    if jwk.get("alg") not in (None, alg) or jwk.get("use") not in (None, "sig"):
        raise WagError("The assertion’s algorithm does not match the issuer’s key.")
    try:
        key = jwt.PyJWK(jwk, algorithm=str(alg))
    except jwt.PyJWTError:
        raise WagError("The issuer’s key could not be read.") from None
    current = time.time() if now is None else now
    try:
        claims = jwt.decode(
            assertion,
            key=key,
            algorithms=[str(alg)],
            # Checked by hand below: PyJWT accepts any one item of a longer list.
            options={
                "verify_aud": False,
                "verify_iat": False,
                "require": ["iss", "sub", "aud", "exp", "iat", "jti"],
            },
            leeway=SKEW,
        )
    except jwt.ExpiredSignatureError:
        raise WagError("The assertion has expired.") from None
    except jwt.ImmatureSignatureError:
        raise WagError("The assertion is not valid yet.") from None
    except jwt.InvalidSignatureError:
        raise WagError("The assertion’s signature is not valid.") from None
    except jwt.PyJWTError as exc:
        raise WagError(f"The assertion was refused: {exc}.") from None
    if claims.get("iss") != issuer:
        raise WagError("This issuer is not trusted here.")
    if not _audience_ok(claims.get("aud"), audiences):
        raise WagError("The assertion is for another server (aud).")
    sub, jti = claims.get("sub"), claims.get("jti")
    if not isinstance(sub, str) or not sub or not isinstance(jti, str) or not jti:
        raise WagError("The assertion’s sub or jti is missing.")
    exp, iat = claims.get("exp"), claims.get("iat")
    if not isinstance(exp, (int, float)) or not isinstance(iat, (int, float)):
        raise WagError("The assertion’s times are not numbers.")
    if iat > current + SKEW:
        raise WagError("The assertion was signed in the future.")
    if exp - iat > MAX_LIFETIME or exp - current > MAX_LIFETIME:
        raise WagError("The assertion lives too long. Grants must be short-lived.")
    return claims


def _find_key(keys: list[dict[str, Any]], kid: str) -> dict[str, Any] | None:
    for item in keys:
        if isinstance(item, dict) and item.get("kid") == kid:
            return item
    return None


def _cache_key(issuer: str) -> str:
    return f"oauth:wagjwks:{hashlib.sha256(issuer.encode()).hexdigest()}"


def _refetch_key(issuer: str) -> str:
    return f"oauth:wagjwksfetch:{hashlib.sha256(issuer.encode()).hexdigest()}"


def _failed_key(issuer: str) -> str:
    """Set for the rest of the gate's minute when a fetch failed: nobody waits for it."""
    return f"oauth:wagjwksfailed:{hashlib.sha256(issuer.encode()).hexdigest()}"


@dataclass
class IssuerKeys:
    """Each registered issuer's signing keys, kept in the store for KEYS_TTL seconds so
    serverless instances share them. `fetch` is replaced in tests."""

    store: KeyValueStore
    hosts: tuple[str, ...] = DEFAULT_ISSUER_HOSTS
    fetch: Fetcher | None = None
    lookup: Lookup | None = None
    sleep: Callable[[float], None] = time.sleep

    def __call__(self, issuer: str, refresh: bool = False) -> list[dict[str, Any]]:
        if not refresh:
            cached = self._cached(issuer)
            if cached is not None:
                return cached
        # Every fetch, first or not, claims the gate: keys just loaded are not fetched again
        # for an unknown kid, and a fetch that failed is not retried by every request.
        if not self.store.set_if_absent(_refetch_key(issuer), "1", ex=REFETCH_EVERY):
            if refresh:
                return []
            # Another request is fetching them right now, or a fetch just failed: wait a
            # moment for its keys rather than refuse at once.
            if self.store.get(_failed_key(issuer)) is None:
                waited = self._wait_for_cache(issuer)
                if waited is not None:
                    return waited
            raise WagError("The issuer’s keys could not be fetched. Try again in a minute.")
        try:
            keys = self._load(issuer)
        except Exception as exc:
            # Requests that find the gate taken are refused at once, not after a wait.
            self.store.set(_failed_key(issuer), "1", ex=REFETCH_EVERY)
            if isinstance(exc, WagError):
                raise
            logger.warning("could not fetch a WAG issuer's keys", exc_info=True)
            raise WagError("The issuer’s keys could not be fetched. Try again.") from None
        self.store.delete(_failed_key(issuer))
        self.store.set(_cache_key(issuer), json.dumps(keys), ex=KEYS_TTL)
        return keys

    def _cached(self, issuer: str) -> list[dict[str, Any]] | None:
        raw = self.store.get(_cache_key(issuer))
        try:
            keys = json.loads(raw) if raw else None
        except ValueError:
            return None
        return keys if isinstance(keys, list) else None

    def _wait_for_cache(self, issuer: str) -> list[dict[str, Any]] | None:
        for _ in range(int(WAIT_FOR_FETCH / WAIT_STEP)):
            self.sleep(WAIT_STEP)
            keys = self._cached(issuer)
            if keys is not None:
                return keys
        return None

    def _get(self, url: str) -> Mapping[str, Any]:
        if self.fetch is not None:
            return self.fetch(url)
        return fetch_json(url, self.hosts, self.lookup)

    def _load(self, issuer: str) -> list[dict[str, Any]]:
        meta = self._get(f"{issuer.rstrip('/')}/.well-known/openid-configuration")
        if meta.get("issuer") != issuer:
            # RFC 8414 §3.3: a document for another issuer is never used.
            raise WagError("The issuer’s metadata names a different issuer.")
        jwks_uri = meta.get("jwks_uri")
        if not isinstance(jwks_uri, str):
            raise WagError("The issuer’s metadata has no jwks_uri.")
        keys = self._get(jwks_uri).get("keys")
        if not isinstance(keys, list):
            raise WagError("The issuer’s key set has no keys.")
        # Public keys only: a set that carries private or symmetric material is refused.
        public = [
            k
            for k in keys
            if isinstance(k, dict) and k.get("kty") in ("EC", "RSA", "OKP") and "d" not in k
        ]
        return public


def fetch_json(url: str, hosts: tuple[str, ...], lookup: Lookup | None = None) -> dict[str, Any]:
    """GET a small JSON document from an allowed host, at a public address, over HTTPS on
    port 443, with no query string. Redirects are not followed."""
    try:
        host, path, address = approve_url(url, hosts, lookup)
    except ValueError:
        raise WagError("The issuer’s key address is not allowed.") from None
    status, body = _get(host, path, address)
    if status != 200:
        raise WagError(f"The issuer answered HTTP {status} for its keys.")
    try:
        data = json.loads(body)
    except ValueError:
        raise WagError("The issuer’s keys are not JSON.") from None
    if not isinstance(data, dict):
        raise WagError("The issuer’s keys are not JSON.")
    return data


def _get(host: str, path: str, address: str) -> tuple[int, bytes]:  # pragma: no cover - network
    class Pinned(HTTPSConnection):
        def connect(self) -> None:
            raw = socket.create_connection((address, 443), self.timeout)
            context = ssl.create_default_context()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            self.sock = context.wrap_socket(raw, server_hostname=self.host)

    conn = Pinned(host, timeout=TIMEOUT)
    try:
        conn.request("GET", path, headers={"accept": "application/json"})
        response = conn.getresponse()
        body = response.read(MAX_DOCUMENT + 1)
        if len(body) > MAX_DOCUMENT:
            raise WagError("The issuer’s keys are too large.")
        return response.status, body
    finally:
        conn.close()

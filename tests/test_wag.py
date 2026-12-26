"""Workload Authorization Grants (no network): an owner trusts an issuer on Connections,
and that issuer's agents trade signed, short-lived grants for five-minute access tokens."""

import json
import secrets
import time
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from jwt.algorithms import ECAlgorithm

from scoped_drive_mcp import wag
from scoped_drive_mcp.mcp_oauth import GRANTS_KEY, OAuthGrant, clean_agents
from scoped_drive_mcp.oauth_keys import _features_key, _seen_key
from scoped_drive_mcp.store import MemoryStore
from tests.conftest import BASE_URL, OWNER_EMAIL, make_settings
from tests.dash import MCP_HEADERS, client, csrf, login
from tests.test_mcp_oauth import INIT, LIST, _app

ISSUER = "https://identity.anthropic.com/issuers/iss_testissuer000000000"
JWKS_URI = f"{ISSUER}/jwks"
RESOURCE = f"{BASE_URL}/mcp"
AGENT = "agent_011TestAgent"
SUB = f"wimse://identity.anthropic.com/issuers/iss_testissuer000000000/agent/{AGENT}"


def _key(kid: str) -> tuple[ec.EllipticCurvePrivateKey, dict[str, Any]]:
    private = ec.generate_private_key(ec.SECP256R1())
    jwk = json.loads(ECAlgorithm.to_jwk(private.public_key()))
    jwk.update({"kid": kid, "alg": "ES256", "use": "sig"})
    return private, jwk


class Issuer:
    """The platform: its metadata, its key set, and grants signed for one agent."""

    def __init__(self) -> None:
        self.private, jwk = _key("key-1")
        self.keys = [jwk]
        self.fetched: list[str] = []

    def fetch(self, url: str, _hosts: tuple[str, ...], _lookup: Any = None) -> dict[str, Any]:
        self.fetched.append(url)
        if url == f"{ISSUER}/.well-known/openid-configuration":
            return {"issuer": ISSUER, "jwks_uri": JWKS_URI}
        if url == JWKS_URI:
            return {"keys": self.keys}
        raise AssertionError(f"unexpected fetch {url}")

    def grant(
        self,
        tenant: str | None,
        *,
        key: Any = None,
        header: dict[str, Any] | None = None,
        alg: str = "ES256",
        **claims: Any,
    ) -> str:
        now = int(time.time())
        body: dict[str, Any] = {
            "iss": ISSUER,
            "sub": SUB,
            "aud": [BASE_URL],
            "iat": now,
            "nbf": now - 15,
            "exp": now + 45,
            "jti": secrets.token_urlsafe(12),
            "agent_id": AGENT,
            "nickname": "Ticket triage",
            "platform": "managed_agents",
        }
        if tenant is not None:
            body["aud_tenant"] = tenant
        body.update(claims)
        body = {k: v for k, v in body.items() if v is not None}
        headers = {"typ": "oauth-wag+jwt", "kid": "key-1", **(header or {})}
        return jwt.encode(body, key or self.private, algorithm=alg, headers=headers)


@pytest.fixture
def issuer(monkeypatch) -> Issuer:
    platform = Issuer()
    monkeypatch.setattr(wag, "fetch_json", platform.fetch)
    return platform


@pytest.fixture
def app(world, memstore, oauth, issuer):
    return _app(world, memstore, oauth)


@pytest.fixture
def owner(app):
    c = client(app)
    assert login(c).status_code == 303
    return c


def trust(c, **form: str) -> dict[str, Any]:
    data = {"csrf": csrf(c, "/connections"), "issuer": ISSUER, "role": "viewer", **form}
    r = c.post("/oauth/wag/trust", data=data, headers={"accept": "application/json"})
    return {"status": r.status_code, **r.json()}


def grants_of(c) -> list[OAuthGrant]:
    store = c.app.state.dashboard.store
    return [OAuthGrant.from_json(raw) for raw in store.hgetall(GRANTS_KEY).values()]


def issuer_grant(c) -> OAuthGrant:
    (grant,) = [g for g in grants_of(c) if g.wag_issuer]
    return grant


def tenant_of(c) -> str:
    tenant = issuer_grant(c).wag_tenant
    assert tenant is not None and tenant.startswith("brt_")
    return tenant


def token(c, assertion: str, **extra: str):
    data = {
        "grant_type": wag.JWT_BEARER,
        "assertion": assertion,
        "resource": RESOURCE,
        **extra,
    }
    return c.post("/oauth/token", data=data)


def bearer(value: str) -> dict[str, str]:
    return {**MCP_HEADERS, "Authorization": f"Bearer {value}"}


def tools(c, access: str) -> set[str]:
    assert c.post("/mcp", json=INIT, headers=bearer(access)).status_code == 200
    listed = c.post("/mcp", json=LIST, headers=bearer(access))
    assert listed.status_code == 200, listed.text
    return {item["name"] for item in listed.json()["result"]["tools"]}


# ---- discovery -------------------------------------------------------------


def test_metadata_advertises_the_jwt_bearer_grant_and_the_wag_profile(app) -> None:
    document = client(app).get("/.well-known/oauth-authorization-server").json()
    assert wag.JWT_BEARER in document["grant_types_supported"]
    assert document["authorization_grant_profiles_supported"] == [wag.WAG_PROFILE]


def test_with_no_issuer_hosts_wag_is_off(world, memstore, oauth, issuer) -> None:
    c = client(_app(world, memstore, oauth, wag_issuer_hosts=""))
    document = c.get("/.well-known/oauth-authorization-server").json()
    assert document["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert "authorization_grant_profiles_supported" not in document
    refused = token(c, issuer.grant("x" * 22))
    assert refused.json()["error"] == "unsupported_grant_type"
    assert login(c).status_code == 303
    assert "Trust an issuer" not in c.get("/connections").text


# ---- the whole flow ----------------------------------------------------------


def test_a_trusted_issuers_agent_gets_a_short_token_with_the_chosen_role(
    owner, memstore, issuer, capsys
) -> None:
    assert trust(owner)["status"] == 200
    tenant = tenant_of(owner)
    page = owner.get("/connections").text
    assert ISSUER in page and tenant in page and "Every agent of this issuer" in page

    r = token(owner, issuer.grant(tenant), scope="drive")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == wag.ACCESS_TTL
    assert "refresh_token" not in body
    names = tools(owner, body["access_token"])
    # Read only, as chosen: nothing that changes a file.
    assert "list_allowed" in names and "upload_file" not in names

    # Each call names the agent, so many agents on one connection can be told apart.
    owner.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "list_allowed", "arguments": {}},
        },
        headers=bearer(body["access_token"]),
    )
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]
    calls = [x for x in lines if x.get("event") == "tool_call" and x.get("tool") == "list_allowed"]
    assert calls and calls[-1].get("agent") == AGENT, calls


def test_a_grant_is_spent_once(owner, memstore, issuer) -> None:
    trust(owner)
    assertion = issuer.grant(tenant_of(owner))
    assert token(owner, assertion).status_code == 200
    again = token(owner, assertion)
    assert again.status_code == 400
    assert again.json()["error"] == "invalid_grant"
    assert "already used" in again.json()["error_description"]


def test_disconnecting_ends_tokens_already_issued(owner, memstore, issuer) -> None:
    trust(owner)
    tenant = tenant_of(owner)
    access = token(owner, issuer.grant(tenant)).json()["access_token"]
    assert owner.post("/mcp", json=INIT, headers=bearer(access)).status_code == 200
    data = {"csrf": csrf(owner, "/connections"), "grant_id": issuer_grant(owner).id}
    assert owner.post("/oauth/grants/revoke", data=data).status_code == 303
    assert owner.post("/mcp", json=INIT, headers=bearer(access)).status_code == 401
    assert token(owner, issuer.grant(tenant)).json()["error"] == "invalid_grant"


def test_only_the_listed_agents_get_in(owner, issuer) -> None:
    other_sub = "wimse://identity.anthropic.com/issuers/iss_testissuer000000000/agent/agent_b"
    assert trust(owner, agents=f"{AGENT}\n{other_sub}")["status"] == 200
    tenant = tenant_of(owner)
    # Listed by agent_id.
    assert token(owner, issuer.grant(tenant)).status_code == 200
    # Listed by sub.
    assert token(owner, issuer.grant(tenant, sub=other_sub, agent_id=None)).status_code == 200
    stranger = issuer.grant(tenant, sub="wimse://x/agent/agent_stranger", agent_id="agent_x")
    refused = token(owner, stranger)
    assert refused.json()["error"] == "invalid_grant"
    assert "not allowed" in refused.json()["error_description"]


# ---- what is refused ---------------------------------------------------------


def _now() -> int:
    return int(time.time())


# Callables, so the times are taken when the test runs, not when tests are collected.
@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda: {"header": {"typ": "JWT"}}, id="wrong-typ"),
        pytest.param(lambda: {"header": {"kid": "nope"}}, id="unknown-kid"),
        pytest.param(lambda: {"aud": [f"{BASE_URL}/elsewhere"]}, id="wrong-aud"),
        pytest.param(lambda: {"aud": [BASE_URL, "https://other.example"]}, id="two-audiences"),
        pytest.param(lambda: {"exp": _now() - 120}, id="expired"),
        pytest.param(lambda: {"nbf": _now() + 120, "exp": _now() + 180}, id="not-yet"),
        pytest.param(lambda: {"exp": _now() + 3600}, id="lives-too-long"),
        pytest.param(lambda: {"iat": _now() + 300, "exp": _now() + 330}, id="signed-in-future"),
        pytest.param(lambda: {"jti": None}, id="no-jti"),
        pytest.param(
            lambda: {"iss": "https://identity.anthropic.com/issuers/iss_other"}, id="other-iss"
        ),
    ],
)
def test_bad_grants_are_refused(owner, memstore, issuer, change) -> None:
    trust(owner)
    r = token(owner, issuer.grant(tenant_of(owner), **change()))
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "invalid_grant"


def test_a_grant_signed_by_another_key_is_refused(owner, memstore, issuer) -> None:
    trust(owner)
    forged_key, _ = _key("key-1")
    r = token(owner, issuer.grant(tenant_of(owner), key=forged_key))
    assert r.json()["error"] == "invalid_grant"
    assert "signature" in r.json()["error_description"]


def test_hmac_and_none_are_never_accepted(owner, memstore, issuer) -> None:
    trust(owner)
    tenant = tenant_of(owner)
    hmac_grant = issuer.grant(tenant, key="a-shared-secret-of-enough-length!", alg="HS256")
    assert token(owner, hmac_grant).json()["error"] == "invalid_grant"
    header = {"typ": "oauth-wag+jwt", "alg": "none", "kid": "key-1"}
    claims = jwt.decode(issuer.grant(tenant), options={"verify_signature": False})
    unsigned = jwt.encode(claims, None, algorithm="none", headers=header)
    assert token(owner, unsigned).json()["error"] == "invalid_grant"


def test_resource_and_scope_are_checked(owner, memstore, issuer) -> None:
    trust(owner)
    tenant = tenant_of(owner)
    wrong = token(owner, issuer.grant(tenant), resource=f"{BASE_URL}/elsewhere")
    assert wrong.json()["error"] == "invalid_target"
    scoped = token(owner, issuer.grant(tenant), scope="drive admin")
    assert scoped.json()["error"] == "invalid_scope"


def test_without_aud_tenant_or_with_anothers_the_grant_is_refused_before_any_fetch(
    owner, memstore, issuer
) -> None:
    trust(owner)
    missing = token(owner, issuer.grant(None))
    assert "aud_tenant" in missing.json()["error_description"]
    unknown = token(owner, issuer.grant("brt_" + secrets.token_urlsafe(18)))
    assert unknown.json()["error"] == "invalid_grant"
    # The issuer's keys are fetched only once a grant matched a registration.
    assert issuer.fetched == []


def test_an_app_connection_cannot_be_used_as_an_aud_tenant(owner, memstore, issuer) -> None:
    from tests.test_mcp_oauth import connect

    connect(owner)
    (app_grant,) = grants_of(owner)
    r = token(owner, issuer.grant(app_grant.id))
    assert r.json()["error"] == "invalid_grant"
    assert issuer.fetched == []


def test_keys_are_cached_and_refetched_once_for_a_new_kid(owner, memstore, issuer) -> None:
    trust(owner)
    tenant = tenant_of(owner)
    assert token(owner, issuer.grant(tenant)).status_code == 200
    assert token(owner, issuer.grant(tenant)).status_code == 200
    assert len(issuer.fetched) == 2  # metadata and keys, once
    # The issuer rotates. Right after a fetch, an unknown kid does not fetch again.
    issuer.private, jwk = _key("key-2")
    issuer.keys.append(jwk)
    assert token(owner, issuer.grant(tenant, header={"kid": "key-2"})).status_code == 400
    assert len(issuer.fetched) == 2
    # A minute later (the gate's time), the new kid fetches the keys once more.
    owner.app.state.dashboard.store.delete(wag._refetch_key(ISSUER))
    assert token(owner, issuer.grant(tenant, header={"kid": "key-2"})).status_code == 200
    assert len(issuer.fetched) == 4
    assert token(owner, issuer.grant(tenant, header={"kid": "key-3"})).status_code == 400
    assert len(issuer.fetched) == 4


def test_a_failed_fetch_is_not_retried_by_every_request(issuer) -> None:
    calls: list[str] = []

    def down(url: str) -> dict[str, Any]:
        calls.append(url)
        raise RuntimeError("issuer down")

    def no_wait(_seconds: float) -> None:
        raise AssertionError("a request must not wait for a fetch that failed")

    keys = wag.IssuerKeys(MemoryStore(), fetch=down, sleep=no_wait)
    with pytest.raises(wag.WagError, match="could not be fetched. Try again."):
        keys(ISSUER)
    with pytest.raises(wag.WagError, match="in a minute"):
        keys(ISSUER)
    assert len(calls) == 1


def test_metadata_for_another_issuer_is_never_used(owner, memstore, issuer, monkeypatch) -> None:
    trust(owner)

    def lying(url: str, _hosts: tuple[str, ...], _lookup: Any = None) -> dict[str, Any]:
        if url.endswith("openid-configuration"):
            return {"issuer": "https://identity.anthropic.com/issuers/other", "jwks_uri": JWKS_URI}
        return {"keys": issuer.keys}

    monkeypatch.setattr(wag, "fetch_json", lying)
    r = token(owner, issuer.grant(tenant_of(owner)))
    assert r.json()["error"] == "invalid_grant"
    assert "different issuer" in r.json()["error_description"]


# ---- trusting an issuer --------------------------------------------------------


@pytest.mark.parametrize(
    ("issuer_url", "message"),
    [
        ("https://evil.example/issuers/x", "not allowed"),
        ("http://identity.anthropic.com/issuers/x", "https://"),
        ("https://identity.anthropic.com:8443/issuers/x", "https://"),
        ("https://identity.anthropic.com/issuers/x?y=1", "https://"),
        ("", "issuer URL"),
    ],
)
def test_only_https_issuers_on_allowed_hosts_can_be_trusted(
    owner, memstore, issuer_url, message
) -> None:
    result = trust(owner, issuer=issuer_url)
    assert result["status"] == 400
    assert message in result["message"]
    assert not grants_of(owner)


def test_a_role_that_does_not_exist_is_refused(owner, memstore) -> None:
    assert trust(owner, agent_role="nope")["status"] == 400
    assert not grants_of(owner)


def test_a_trusted_issuer_is_never_cleaned_up_as_an_unused_approval(owner, memstore) -> None:
    from scoped_drive_mcp.mcp_oauth import CODE_TTL

    trust(owner)
    oauth = owner.app.state.dashboard.mcp_oauth
    assert oauth.prune(now=time.time() + CODE_TTL * 100) == 0
    assert tenant_of(owner)


def test_clean_agents() -> None:
    assert clean_agents([" a ,b\n\na", "c"]) == ["a", "b", "c"]
    with pytest.raises(wag.WagError):
        clean_agents(["has space"])
    with pytest.raises(wag.WagError):
        clean_agents(["\n".join(f"agent_{i}" for i in range(60))])


def test_issuer_hosts_setting() -> None:
    assert wag.issuer_hosts(None) == wag.DEFAULT_ISSUER_HOSTS
    assert wag.issuer_hosts(" A.example , ,b.example") == ("a.example", "b.example")
    assert make_settings().wag_issuer_hosts == "identity.anthropic.com"


def test_fetch_json_refuses_private_addresses_and_other_hosts() -> None:
    hosts = ("identity.anthropic.com",)
    with pytest.raises(wag.WagError):
        wag.fetch_json(f"{ISSUER}/jwks", hosts, lambda _host: ["10.0.0.1"])
    with pytest.raises(wag.WagError):
        wag.fetch_json("https://evil.example/jwks", hosts, lambda _host: ["8.8.8.8"])


def test_key_sets_with_private_or_symmetric_keys_are_filtered(issuer) -> None:
    store = MemoryStore()
    issuer.keys.append({"kty": "oct", "kid": "sym", "k": "c2VjcmV0"})
    issuer.keys.append({**issuer.keys[0], "kid": "priv", "d": "secret"})
    keys = wag.IssuerKeys(store, fetch=lambda url: issuer.fetch(url, ()))(ISSUER)
    assert [k["kid"] for k in keys] == ["key-1"]


def test_a_trusted_issuer_is_not_the_first_to_go_when_connections_are_full(owner) -> None:
    from scoped_drive_mcp.mcp_oauth import MAX_GRANTS_PER_ACCOUNT

    trust(owner)
    kept = issuer_grant(owner).id
    oauth = owner.app.state.dashboard.mcp_oauth
    for index in range(MAX_GRANTS_PER_ACCOUNT - 1):
        oauth._save_grant(
            OAuthGrant(
                id=f"unredeemed{index:04d}",
                client_id="c",
                client_name="App",
                email=OWNER_EMAIL,
                # Newer than the issuer: only the in-use rule keeps the issuer.
                created_at="2999-01-01T00:00:00+00:00",
                code_hash="x",
            )
        )
    oauth._make_room(OWNER_EMAIL)
    ids = {g.id for g in grants_of(owner)}
    assert kept in ids
    assert len(ids) == MAX_GRANTS_PER_ACCOUNT - 1


def test_the_issuer_used_most_recently_outlives_connections_used_before_it(owner) -> None:
    from scoped_drive_mcp.mcp_oauth import MAX_GRANTS_PER_ACCOUNT

    trust(owner)
    kept = issuer_grant(owner)
    oauth = owner.app.state.dashboard.mcp_oauth
    for index in range(MAX_GRANTS_PER_ACCOUNT - 1):
        oauth._save_grant(
            OAuthGrant(
                id=f"connected{index:08d}",
                client_id="c",
                client_name="App",
                email=OWNER_EMAIL,
                # Approved after the issuer was trusted, but last used before it.
                created_at=f"2097-01-01T00:00:{index:02d}+00:00",
                last_used=f"2097-01-02T00:00:{index:02d}+00:00",
                refresh_hash=f"r{index}",
            )
        )
    oauth.store.set(_seen_key(kept.id), "2098-01-01T00:00:00+00:00")
    oauth._make_room(OWNER_EMAIL)
    ids = {g.id for g in grants_of(owner)}
    assert kept.id in ids and len(ids) == MAX_GRANTS_PER_ACCOUNT - 1
    assert "connected00000000" not in ids  # the one used longest ago went instead


# ---- wag.py on its own -----------------------------------------------------------


def _verify(issuer: Issuer, assertion: str, keys: list[dict[str, Any]] | None = None):
    return wag.verify(assertion, ISSUER, lambda _iss, _refresh: keys or issuer.keys, (BASE_URL,))


@pytest.mark.parametrize("assertion", ["", "x" * (wag.MAX_ASSERTION + 1), "not.a.jwt"])
def test_unreadable_assertions_are_refused(assertion: str) -> None:
    with pytest.raises(wag.WagError):
        wag.unverified_claims(assertion)


def test_verify_refuses_what_the_header_or_key_does_not_allow(issuer) -> None:
    with pytest.raises(wag.WagError, match="not a JWT"):
        _verify(issuer, "garbage")
    no_kid = jwt.encode(
        {"iss": ISSUER}, issuer.private, algorithm="ES256", headers={"typ": wag.WAG_TYP}
    )
    with pytest.raises(wag.WagError, match="kid"):
        _verify(issuer, no_kid)
    grant = issuer.grant("brt_" + "a" * 20)
    with pytest.raises(wag.WagError, match="does not match"):
        _verify(issuer, grant, [{**issuer.keys[0], "alg": "ES384"}])
    with pytest.raises(wag.WagError, match="could not be read"):
        _verify(
            issuer, grant, [{"kty": "EC", "kid": "key-1", "crv": "P-256", "x": "AA", "y": "AA"}]
        )
    with pytest.raises(wag.WagError, match="sub or jti"):
        _verify(issuer, issuer.grant("brt_" + "a" * 20, sub=""))
    # The media-type spelling of typ is the same type (RFC 7515 4.1.9).
    spelled = issuer.grant("brt_" + "a" * 20, header={"typ": f"application/{wag.WAG_TYP}"})
    assert _verify(issuer, spelled)["sub"] == SUB


class _Platform:
    def __init__(self, meta: Any, jwks: Any) -> None:
        self.meta, self.jwks = meta, jwks

    def __call__(self, url: str) -> dict[str, Any]:
        if isinstance(self.meta, Exception):
            raise self.meta
        return self.meta if url.endswith("openid-configuration") else self.jwks


@pytest.mark.parametrize(
    ("meta", "jwks", "message"),
    [
        ({"issuer": ISSUER}, {}, "no jwks_uri"),
        ({"issuer": ISSUER, "jwks_uri": JWKS_URI}, {"keys": "nope"}, "no keys"),
        (RuntimeError("boom"), {}, "could not be fetched"),
    ],
)
def test_bad_issuer_documents_are_refused(meta, jwks, message) -> None:
    keys = wag.IssuerKeys(MemoryStore(), fetch=_Platform(meta, jwks))
    with pytest.raises(wag.WagError, match=message):
        keys(ISSUER)


def test_a_damaged_key_cache_is_fetched_again(issuer) -> None:
    store = MemoryStore()
    store.set(wag._cache_key(ISSUER), "{not json", ex=60)
    keys = wag.IssuerKeys(store, fetch=lambda url: issuer.fetch(url, ()))(ISSUER)
    assert [k["kid"] for k in keys] == ["key-1"]


@pytest.mark.parametrize(
    ("answer", "message"),
    [((500, b"{}"), "HTTP 500"), ((200, b"<html>"), "not JSON"), ((200, b"[1]"), "not JSON")],
)
def test_fetch_json_needs_a_json_object(monkeypatch, answer, message) -> None:
    monkeypatch.setattr(wag, "_get", lambda _host, _path, _address: answer)
    with pytest.raises(wag.WagError, match=message):
        wag.fetch_json(JWKS_URI, ("identity.anthropic.com",), lambda _host: ["8.8.8.8"])


def test_fetch_json_returns_the_document(monkeypatch) -> None:
    monkeypatch.setattr(wag, "_get", lambda _host, _path, _address: (200, b'{"keys": []}'))
    assert wag.fetch_json(JWKS_URI, ("identity.anthropic.com",), lambda _h: ["8.8.8.8"]) == {
        "keys": []
    }


def test_a_request_waits_for_keys_another_request_is_fetching(issuer) -> None:
    store = MemoryStore()
    # Another instance holds the gate and is fetching; its keys land while this one waits.
    store.set_if_absent(wag._refetch_key(ISSUER), "1", ex=60)

    def other_instance_finishes(_seconds: float) -> None:
        store.set(wag._cache_key(ISSUER), json.dumps(issuer.keys), ex=600)

    keys = wag.IssuerKeys(
        store, fetch=lambda url: issuer.fetch(url, ()), sleep=other_instance_finishes
    )
    assert [k["kid"] for k in keys(ISSUER)] == ["key-1"]
    assert issuer.fetched == []


def test_a_request_gives_up_waiting_when_the_other_fetch_never_lands(issuer) -> None:
    store = MemoryStore()
    store.set_if_absent(wag._refetch_key(ISSUER), "1", ex=60)
    waits: list[float] = []
    keys = wag.IssuerKeys(store, fetch=lambda url: issuer.fetch(url, ()), sleep=waits.append)
    with pytest.raises(wag.WagError, match="in a minute"):
        keys(ISSUER)
    assert sum(waits) == pytest.approx(wag.WAIT_FOR_FETCH)
    assert issuer.fetched == []


def test_a_trusted_issuer_starts_with_every_extra_off(owner, issuer) -> None:
    """Red team 2026-12-17: a trusted issuer's agents connect unattended, yet started with
    the mailbox, Shared with me and X on. They now start with the least access, as the
    consent page starts an app."""
    assert trust(owner)["status"] == 200
    stored = owner.app.state.dashboard.store.get(_features_key(issuer_grant(owner).id))
    assert not any(json.loads(stored).values())
    names = tools(owner, token(owner, issuer.grant(tenant_of(owner))).json()["access_token"])
    assert not {"send_message", "list_inbox", "list_assistants", "list_shared_with_me"} & names

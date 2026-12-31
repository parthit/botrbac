"""The OAuth server's refusals: what an app, an attacker or a damaged store gets back.

tests/test_mcp_oauth.py walks the working flows through the whole application. These tests hold
the server (`McpOAuth`) directly, or its two public endpoints in a bare Starlette app, and ask
only what an outsider can observe: the error an endpoint answers with, whether a token works
afterwards, whether a connection is still listed. The store is tampered with where the code
promises to fail closed on a record that is missing, unreadable or planted.
"""

import json
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.fernet import Fernet
from starlette.applications import Starlette
from starlette.testclient import TestClient

from botrbac_server import mcp_oauth
from botrbac_server.mcp_oauth import (
    CLIENTS_KEY,
    GRANTS_KEY,
    MAX_ACCESS_TOKENS,
    MAX_BODY,
    MAX_REDIRECTS,
    UNKNOWN_CLIENT,
    AuthorizeError,
    AuthorizeRequest,
    McpOAuth,
    QueryMapping,
    RegistrationError,
    TokenError,
    pkce_s256,
)
from botrbac_server.store import MemoryStore
from botrbac_server.store.wrappers import ActorStore

BASE = "https://drive-test.example.com"
MCP = f"{BASE}/mcp"
OWNER = "owner@example.com"
OTHER = "someone-else@example.com"
GROK = "https://grok.com/connectors-oauth-exchange-code/"
CLAUDE = "https://claude.ai/api/mcp/auth_callback"
LOOPBACK = "http://127.0.0.1:8787/callback"
VERIFIER = "v" * 64
KEY = b"k" * 32


def server(store: Any = None, **options: Any) -> McpOAuth:
    options.setdefault("client_key", KEY)
    options.setdefault("encryption_key", Fernet.generate_key().decode())
    return McpOAuth(store if store is not None else MemoryStore(), BASE, OWNER, **options)


def registered(o: McpOAuth, *uris: str, name: str = "Grok Bot") -> str:
    return str(
        o.register({"client_name": name, "redirect_uris": list(uris or (GROK,))})["client_id"]
    )


def query(cid: str, /, **changes: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "client_id": cid,
        "redirect_uri": GROK,
        "state": "state-1",
        "response_type": "code",
        "code_challenge_method": "S256",
        "code_challenge": pkce_s256(VERIFIER),
        "resource": MCP,
    }
    params.update(changes)
    return {k: v for k, v in params.items() if v is not None}


def pending(o: McpOAuth, cid: str, /, **changes: Any) -> AuthorizeRequest:
    return o.parse_authorize(QueryMapping(query(cid, **changes)))


def code_of(url: str) -> str:
    return parse_qs(urlparse(url).query)["code"][0]


def code_form(cid: str, code: str, /, **changes: Any) -> dict[str, str]:
    form = {
        "grant_type": "authorization_code",
        "client_id": cid,
        "code": code,
        "redirect_uri": GROK,
        "resource": MCP,
        "code_verifier": VERIFIER,
    }
    form.update(changes)
    return {k: v for k, v in form.items() if v is not None}


def refresh_form(cid: str, token: str, /, **changes: Any) -> dict[str, str]:
    form = {
        "grant_type": "refresh_token",
        "client_id": cid,
        "refresh_token": token,
        "resource": MCP,
    }
    form.update(changes)
    return {k: v for k, v in form.items() if v is not None}


def approved(o: McpOAuth, role: str = "editor", **changes: Any) -> tuple[str, str]:
    """(client id, code) for an approval that has not been exchanged yet."""
    client_id = registered(o)
    return client_id, code_of(o.approve(OWNER, pending(o, client_id, **changes), role))


def connected(o: McpOAuth, role: str = "editor", **changes: Any) -> tuple[str, dict[str, Any]]:
    client_id, code = approved(o, role, **changes)
    resource = changes.get("resource", MCP)
    return client_id, o.exchange(code_form(client_id, code, resource=resource))


def grant_id_of(o: McpOAuth) -> str:
    (grant_id,) = o.store.hgetall(GRANTS_KEY)
    return grant_id


def edit_grant(o: McpOAuth, grant_id: str, **changes: Any) -> None:
    data = json.loads(o.store.hget(GRANTS_KEY, grant_id) or "{}")
    for key, value in changes.items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    o.store.hset(GRANTS_KEY, grant_id, json.dumps(data))


def token_error(o: McpOAuth, form: dict[str, str]) -> tuple[str, int]:
    with pytest.raises(TokenError) as raised:
        o.exchange(form)
    return raised.value.error, raised.value.status


def works(o: McpOAuth, tokens: dict[str, Any]) -> bool:
    return o.resolve_access(tokens["access_token"]) is not None


# ---- registration ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        ({"token_endpoint_auth_method": "client_secret_basic"}, "invalid_client_metadata"),
        ({"token_endpoint_auth_method": None}, "invalid_client_metadata"),
        ({"response_types": ["token"]}, "invalid_client_metadata"),
        ({"response_types": ["code", "token"]}, "invalid_client_metadata"),
        ({"response_types": "code"}, "invalid_client_metadata"),
        ({"grant_types": "authorization_code"}, "invalid_client_metadata"),
        ({"grant_types": []}, "invalid_client_metadata"),
        ({"grant_types": ["authorization_code", "implicit"]}, "invalid_client_metadata"),
        ({"grant_types": ["authorization_code", "client_credentials"]}, "invalid_client_metadata"),
        ({"grant_types": ["authorization_code", 7]}, "invalid_client_metadata"),
        ({"grant_types": ["refresh_token"]}, "invalid_client_metadata"),
        ({"redirect_uris": None}, "invalid_redirect_uri"),
        ({"redirect_uris": GROK}, "invalid_redirect_uri"),
        ({"redirect_uris": []}, "invalid_redirect_uri"),
        ({"redirect_uris": [GROK] * (MAX_REDIRECTS + 1)}, "invalid_redirect_uri"),
        ({"redirect_uris": [GROK, 5]}, "invalid_redirect_uri"),
        ({"redirect_uris": [GROK, "https://evil.example/callback"]}, "invalid_redirect_uri"),
        ({"redirect_uris": [GROK + "?next=https://evil.example"]}, "invalid_redirect_uri"),
        ({"redirect_uris": [GROK.rstrip("/")]}, "invalid_redirect_uri"),
        (
            {"redirect_uris": [GROK.replace("grok.com", "grok.com.evil.example")]},
            "invalid_redirect_uri",
        ),
        ({"redirect_uris": [GROK.replace("https://", "https://x@")]}, "invalid_redirect_uri"),
        ({"redirect_uris": [GROK.upper()]}, "invalid_redirect_uri"),
        ({"redirect_uris": [GROK + " "]}, "invalid_redirect_uri"),
        ({"redirect_uris": [GROK + "\n"]}, "invalid_redirect_uri"),
        ({"redirect_uris": [GROK.replace("/", "\\")]}, "invalid_redirect_uri"),
        ({"redirect_uris": [""]}, "invalid_redirect_uri"),
        ({"redirect_uris": [LOOPBACK]}, "invalid_redirect_uri"),  # off unless switched on
        ({"redirect_uris": [f"{BASE}/oauth/done"]}, "invalid_redirect_uri"),  # test page: same
    ],
)
def test_a_registration_outside_what_the_server_does_is_refused(
    payload: dict[str, Any], error: str
) -> None:
    body = {"client_name": "App", "redirect_uris": [GROK], **payload}
    with pytest.raises(RegistrationError) as raised:
        server().register(body)
    assert (raised.value.error, raised.value.status) == (error, 400)


def test_registration_answers_only_with_what_it_will_honour() -> None:
    o = server()
    body = o.register(
        {
            "client_name": "  My\x00 App\x1b[31m \n",
            "redirect_uris": [GROK, CLAUDE, GROK],
            "grant_types": ["authorization_code"],
            "scope": "everything admin",
            "client_secret": "ignored",
        }
    )
    assert body["client_name"] == "My App[31m"
    assert body["redirect_uris"] == [GROK, CLAUDE]  # each once, in order
    assert body["token_endpoint_auth_method"] == "none" and "client_secret" not in body
    assert body["scope"] == "drive"
    record = o.client(body["client_id"])
    assert record is not None and record.redirect_uris == [GROK, CLAUDE]


@pytest.mark.parametrize("name", [None, 7, ["x"], "", "   ", "\x00\x07"])
def test_a_client_without_a_usable_name_gets_a_plain_one(name: object) -> None:
    assert server().register({"client_name": name, "redirect_uris": [GROK]})["client_name"] == (
        "MCP client"
    )


def test_a_long_client_name_is_cut() -> None:
    assert (
        len(server().register({"client_name": "n" * 5000, "redirect_uris": [GROK]})["client_name"])
        == 100
    )


def test_loopback_and_the_test_page_are_redirects_only_when_switched_on() -> None:
    local = server(loopback_callback=True)
    assert local.register({"redirect_uris": [LOOPBACK]})["redirect_uris"] == [LOOPBACK]
    assert local.platform(LOOPBACK).local is True
    test = server(test_callback=True)
    done = f"{BASE}/oauth/done"
    assert test.register({"redirect_uris": [done]})["redirect_uris"] == [done]
    assert test.platform(done).test is True
    with pytest.raises(RegistrationError):
        test.register({"redirect_uris": [LOOPBACK]})
    plain = server()
    assert (plain.platform(GROK).label, plain.platform(GROK).host) == ("Grok", "grok.com")
    assert plain.platform("cursor://anysphere.cursor-mcp/oauth/callback").host == "the Cursor app"
    assert plain.platform("https://unknown.example/cb").label == "unknown.example"


def test_a_client_registered_for_loopback_stops_working_when_loopback_is_switched_off() -> None:
    """The id is signed and outlives the setting; the redirect is checked again at authorize."""
    client_id = registered(server(loopback_callback=True), LOOPBACK)
    with pytest.raises(AuthorizeError, match="not allowed") as raised:
        pending(server(), client_id, redirect_uri=LOOPBACK)
    assert raised.value.redirect_uri is None  # so the browser is never sent there


# ---- client ids ------------------------------------------------------------------------


def test_a_client_id_is_good_only_as_issued_and_only_under_the_same_key() -> None:
    o = server()
    client_id = registered(o)
    assert o.client(client_id) is not None
    body, _, mac = client_id[3:].partition(".")
    flipped = ("A" if mac[0] != "A" else "B") + mac[1:]
    for forged in (
        f"c1.{body}.{flipped}",
        f"c1.{body}.",
        f"c1.{body}",
        f"c1..{mac}",
        f"c1.{body[:-2]}.{mac}",
        f"c1.{body}.{mac}extra",
        "c1.",
        client_id + "x" * 3000,
        client_id.replace("c1.", "c2."),
        "",
        None,
    ):
        assert o.client(forged) is None, forged
    assert server(client_key=b"another-key-of-32-bytes-or-more!").client(client_id) is None
    with pytest.raises(AuthorizeError, match="add it again"):
        pending(server(client_key=b"z" * 32), client_id)


def sign(o: McpOAuth, data: object) -> str:
    """A client id over `data` with the server's own key: what someone holding the key, or a
    future version of this code, could issue."""
    body = mcp_oauth._b64(json.dumps(data).encode())
    return f"c1.{body}.{o._client_mac(body)}"


@pytest.mark.parametrize(
    "data",
    [
        {"n": "App", "r": "grok", "t": "now"},  # redirects not a list
        {"n": "App", "r": [1, 2], "t": "now"},
        {"n": "App", "t": "now"},
        ["not", "an", "object"],
        "text",
    ],
)
def test_a_correctly_signed_client_id_with_the_wrong_contents_is_not_a_client(data: object) -> None:
    o = server()
    assert o.client(sign(o, data)) is None


def test_a_signed_client_names_only_redirects_the_server_still_knows() -> None:
    o = server()
    client_id = sign(o, {"n": "App", "r": [mcp_oauth._redirect_tag(GROK), "0123456789"], "t": ""})
    record = o.client(client_id)
    assert record is not None and record.redirect_uris == [GROK]
    with pytest.raises(AuthorizeError, match="not registered for this client"):
        pending(o, client_id, redirect_uri=CLAUDE)


@pytest.mark.parametrize(
    "stored",
    [
        "{not json",
        "[]",
        json.dumps({"client_id": "legacy-1", "redirect_uris": GROK}),
        json.dumps({"client_id": "legacy-1", "redirect_uris": [GROK, 5]}),
        json.dumps({"redirect_uris": [GROK]}),  # no id
        json.dumps(
            {"client_id": "another-id", "redirect_uris": [GROK]}
        ),  # filed under the wrong id
    ],
)
def test_a_damaged_record_of_an_older_client_is_an_unknown_client(stored: str) -> None:
    o = server()
    o.store.hset(CLIENTS_KEY, "legacy-1", stored)
    assert o.client("legacy-1") is None
    assert token_error(o, code_form("legacy-1", "any-code")) == ("invalid_client", 401)


def test_an_older_client_record_is_read_and_a_very_long_unsigned_id_is_not_looked_up() -> None:
    o = server()
    o.store.hset(
        CLIENTS_KEY, "legacy-1", json.dumps({"client_id": "legacy-1", "redirect_uris": [GROK]})
    )
    record = o.client("legacy-1")
    assert record is not None and record.client_name == "MCP client"
    long_id = "x" * 300
    o.store.hset(CLIENTS_KEY, long_id, json.dumps({"client_id": long_id, "redirect_uris": [GROK]}))
    assert o.client(long_id) is None


# ---- authorize -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "error", "said"),
    [
        ({"client_id": None}, "invalid_request", UNKNOWN_CLIENT),
        ({"client_id": "nobody"}, "invalid_request", UNKNOWN_CLIENT),
        ({"redirect_uri": None}, "invalid_request", "That redirect URL is not allowed."),
        ({"redirect_uri": "https://evil.example/cb"}, "invalid_request", "not allowed"),
        ({"redirect_uri": GROK + "#frag"}, "invalid_request", "not allowed"),
        ({"redirect_uri": CLAUDE}, "invalid_request", "not registered for this client"),
    ],
)
def test_a_request_whose_client_or_redirect_is_wrong_is_never_redirected(
    changes: dict[str, Any], error: str, said: str
) -> None:
    o = server()
    with pytest.raises(AuthorizeError) as raised:
        pending(o, registered(o), **changes)
    assert raised.value.error == error and said in raised.value.description
    assert raised.value.redirect_uri is None
    with pytest.raises(AuthorizeError):  # and cannot be turned into a redirect afterwards
        o.error_redirect(raised.value)


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"state": None}, "invalid_request"),
        ({"state": "s" * 1025}, "invalid_request"),
        ({"state": "a\r\nSet-Cookie: x=1"}, "invalid_request"),
        ({"state": "bell\x07"}, "invalid_request"),
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"response_type": None}, "unsupported_response_type"),
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"code_challenge_method": None}, "invalid_request"),
        ({"code_challenge": None}, "invalid_request"),
        ({"code_challenge": "short"}, "invalid_request"),
        ({"code_challenge": "a" * 129}, "invalid_request"),
        ({"code_challenge": "a" * 42 + "="}, "invalid_request"),
        ({"resource": None}, "invalid_target"),
        ({"resource": BASE}, "invalid_target"),
        ({"resource": MCP + "/"}, "invalid_target"),
        ({"resource": "https://evil.example/mcp"}, "invalid_target"),
        ({"resource": MCP + "/role/"}, "invalid_target"),
        ({"resource": MCP + "/role/Not_A_Slug"}, "invalid_target"),
        ({"resource": MCP + "/role/a/../../admin"}, "invalid_target"),
        ({"scope": "s" * 201}, "invalid_request"),
        ({"scope": "drive\nadmin"}, "invalid_request"),
    ],
)
def test_other_mistakes_go_back_to_the_app_as_an_error_never_a_code(
    changes: dict[str, Any], error: str
) -> None:
    o = server()
    with pytest.raises(AuthorizeError) as raised:
        pending(o, registered(o), **changes)
    assert raised.value.error == error and raised.value.redirect_uri == GROK
    back = urlparse(o.error_redirect(raised.value))
    params = parse_qs(back.query)
    assert f"{back.scheme}://{back.netloc}{back.path}" == GROK
    assert params["error"] == [error] and params["iss"] == [BASE] and "code" not in params
    # The state comes back only once it has been checked.
    assert params.get("state", ["state-1"]) == ["state-1"]
    assert o.store.hgetall(GRANTS_KEY) == {}


class Twice:
    """Query parameters in which some names appear twice, as a crafted URL can send them."""

    def __init__(self, single: dict[str, Any], doubled: dict[str, list[Any]]) -> None:
        self.single, self.doubled = single, doubled

    def getlist(self, key: str) -> list[Any]:
        if key in self.doubled:
            return self.doubled[key]
        return [self.single[key]] if key in self.single else []


@pytest.mark.parametrize(
    ("name", "values", "error"),
    [
        ("client_id", None, "invalid_request"),
        ("redirect_uri", [GROK, "https://evil.example/cb"], "invalid_request"),
        ("state", ["a", "b"], "invalid_request"),
        ("response_type", ["code", "token"], "unsupported_response_type"),
        ("code_challenge", None, "invalid_request"),
        ("resource", [MCP, "https://evil.example/mcp"], "invalid_target"),
        ("scope", ["drive", "admin"], "invalid_request"),
    ],
)
def test_a_parameter_sent_twice_is_refused_rather_than_one_of_them_picked(
    name: str, values: list[Any] | None, error: str
) -> None:
    o = server()
    params = query(registered(o))
    doubled = values if values is not None else [params[name], params[name]]
    with pytest.raises(AuthorizeError) as raised:
        o.parse_authorize(Twice(params, {name: doubled}))
    assert raised.value.error == error


def test_parameters_given_as_a_plain_mapping_are_held_to_the_same_rules() -> None:
    o = server()
    params = query(registered(o), scope="drive")
    assert o.parse_authorize(params).requested_scope == "drive"
    with pytest.raises(AuthorizeError, match="Missing or invalid state"):
        o.parse_authorize({**params, "state": ["a"]})
    with pytest.raises(AuthorizeError, match="add it again"):
        o.parse_authorize({**params, "client_id": None})


def test_only_someone_who_may_act_can_approve_and_only_with_a_known_role() -> None:
    o = server()
    request = pending(o, registered(o))
    for email in (OTHER, "", OWNER.upper()):
        with pytest.raises(AuthorizeError) as raised:
            o.approve(email, request)
        assert raised.value.error == "access_denied"
    for role in ("owner", "ADMIN", "", "viewer "):
        with pytest.raises(AuthorizeError) as raised:
            o.approve(OWNER, request, role)
        assert raised.value.error == "invalid_request"
    assert o.store.hgetall(GRANTS_KEY) == {}  # nothing was half-made


def test_who_may_act_is_asked_of_the_sign_in_check_each_time() -> None:
    signed_in = {OTHER}
    o = server(signed_in=lambda email: email in signed_in)
    client_id = registered(o)
    with pytest.raises(AuthorizeError):  # the configured owner means nothing by itself
        o.approve(OWNER, pending(o, client_id))
    tokens = o.exchange(code_form(client_id, code_of(o.approve(OTHER, pending(o, client_id)))))
    principal = o.resolve_access(tokens["access_token"])
    assert principal is not None and principal.email == OTHER
    signed_in.clear()  # Drive disconnected, or signed out everywhere
    assert o.resolve_access(tokens["access_token"]) is None
    assert token_error(o, refresh_form(client_id, tokens["refresh_token"])) == (
        "invalid_grant",
        400,
    )
    signed_in.add(OTHER)  # and back: the connection was not thrown away meanwhile
    assert works(o, o.exchange(refresh_form(client_id, tokens["refresh_token"])))


def test_a_pending_request_is_checked_again_when_it_is_approved_or_denied() -> None:
    """The consent page shows a parsed request; what comes back from it is parsed again."""
    o = server()
    request = pending(o, registered(o))
    forged = AuthorizeRequest(**{**request.__dict__, "redirect_uri": "https://evil.example/cb"})
    for act in (lambda: o.approve(OWNER, forged), lambda: o.deny(forged)):
        with pytest.raises(AuthorizeError):
            act()
    denied = parse_qs(urlparse(o.deny(request)).query)
    assert denied["error"] == ["access_denied"] and denied["state"] == ["state-1"]
    assert denied["iss"] == [BASE] and "code" not in denied
    assert o.store.hgetall(GRANTS_KEY) == {}


def test_an_approval_answers_with_code_state_and_issuer_and_nothing_else() -> None:
    o = server()
    url = o.approve(OWNER, pending(o, registered(o), state="S&x=1 é"))
    assert url.startswith(GROK + "?")
    params = parse_qs(urlparse(url).query)
    assert set(params) == {"code", "state", "iss"}
    assert params["state"] == ["S&x=1 é"] and params["iss"] == [BASE]
    assert o.list_grants(OWNER) == []  # not a connection until the code is exchanged


# ---- exchanging the code ---------------------------------------------------------------


def test_a_grant_type_the_server_does_not_have_is_named_as_such() -> None:
    o = server()
    for grant_type in ("password", "client_credentials", "", "AUTHORIZATION_CODE"):
        assert token_error(o, {"grant_type": grant_type}) == ("unsupported_grant_type", 400)
    assert token_error(o, {}) == ("unsupported_grant_type", 400)


def test_a_code_needs_a_known_client_and_a_code() -> None:
    o = server()
    client_id, code = approved(o)
    assert token_error(o, code_form("unknown", code)) == ("invalid_client", 401)
    assert token_error(o, code_form(client_id, code, client_id=None)) == ("invalid_client", 401)
    assert token_error(o, code_form(client_id, code, code=None)) == ("invalid_request", 400)
    assert token_error(o, code_form(client_id, "not-the-code")) == ("invalid_grant", 400)
    # None of that spent the real code.
    assert works(o, o.exchange(code_form(client_id, code)))


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"redirect_uri": CLAUDE}, "invalid_grant"),
        ({"redirect_uri": None}, "invalid_grant"),
        ({"redirect_uri": GROK + "?x=1"}, "invalid_grant"),
        ({"resource": None}, "invalid_target"),
        ({"resource": MCP + "/role/research"}, "invalid_target"),
        ({"resource": "https://evil.example/mcp"}, "invalid_target"),
        ({"code_verifier": None}, "invalid_grant"),
        ({"code_verifier": "w" * 64}, "invalid_grant"),
        ({"code_verifier": VERIFIER[:42]}, "invalid_grant"),
        ({"code_verifier": VERIFIER + "v" * 100}, "invalid_grant"),
        ({"code_verifier": pkce_s256(VERIFIER)}, "invalid_grant"),  # the challenge itself
        ({"code_verifier": "é" * 64}, "invalid_grant"),
    ],
)
def test_one_wrong_exchange_spends_the_code_and_leaves_no_connection(
    changes: dict[str, Any], error: str
) -> None:
    o = server()
    client_id, code = approved(o)
    assert token_error(o, code_form(client_id, code, **changes)) == (error, 400)
    # Whoever had the code and guessed wrong does not get a second guess, and neither does
    # anyone else: the approval is gone, not left waiting.
    assert token_error(o, code_form(client_id, code)) == ("invalid_grant", 400)
    assert o.store.hgetall(GRANTS_KEY) == {} and o.list_grants(OWNER) == []


def test_a_code_cannot_be_redeemed_by_another_client() -> None:
    o = server()
    client_id, code = approved(o)
    thief = registered(o, name="Another app")
    assert token_error(o, code_form(thief, code)) == ("invalid_grant", 400)
    assert token_error(o, code_form(client_id, code)) == ("invalid_grant", 400)
    assert o.list_grants(OWNER) == []


def test_a_code_presented_twice_ends_what_the_first_use_got() -> None:
    o = server()
    ended: list[tuple[str, str]] = []
    o.on_revoke = lambda email, grant_id: ended.append((email, grant_id))
    client_id, code = approved(o)
    tokens = o.exchange(code_form(client_id, code))
    grant_id = grant_id_of(o)
    assert works(o, tokens)
    assert token_error(o, code_form(client_id, code)) == ("invalid_grant", 400)
    assert not works(o, tokens)
    assert token_error(o, refresh_form(client_id, tokens["refresh_token"])) == (
        "invalid_grant",
        400,
    )
    assert o.list_grants(OWNER) == [] and ended == [(OWNER, grant_id)]


def test_a_code_is_no_good_once_its_approver_may_no_longer_act() -> None:
    allowed = [True]
    o = server(signed_in=lambda email: allowed[0])
    client_id = registered(o)
    code = code_of(o.approve(OWNER, pending(o, client_id)))
    allowed[0] = False
    assert token_error(o, code_form(client_id, code)) == ("invalid_grant", 400)
    allowed[0] = True
    assert token_error(o, code_form(client_id, code)) == ("invalid_grant", 400)
    assert o.list_grants(OWNER) == []


@pytest.mark.parametrize(
    "planted", ["{not json", json.dumps({"grant_id": "no-such-grant-id"}), "{}"]
)
def test_a_code_record_that_names_no_grant_issues_nothing(planted: str) -> None:
    o = server()
    client_id = registered(o)
    o.store.set(f"oauth:code:{mcp_oauth.hash_token('planted-code')}", planted)
    assert token_error(o, code_form(client_id, "planted-code")) == ("invalid_grant", 400)
    assert o.store.hgetall(GRANTS_KEY) == {}


def test_a_connection_removed_while_its_tokens_were_being_written_stays_removed() -> None:
    """Disconnect and a token request can cross. The marker Disconnect leaves decides."""
    o = server()
    client_id, code = approved(o)
    o.store.set(f"oauth:revoked:{grant_id_of(o)}", "1")
    assert token_error(o, code_form(client_id, code)) == ("invalid_grant", 400)
    assert o.store.hgetall(GRANTS_KEY) == {}
    assert [k for k in o.store._values if k.startswith(("oauth:at:", "oauth:rt:"))] == []


def test_signing_in_through_a_roles_address_binds_the_connection_to_it() -> None:
    o = server()
    resource = MCP + "/role/research"
    assert o.bound_role(resource) == "research" and o.bound_role(MCP) == ""
    assert o.protected_resource_metadata("research")["resource"] == resource
    client_id, code = approved(o, resource=resource)
    # Approved for the role's address: the plain endpoint cannot redeem it.
    assert token_error(o, code_form(client_id, code)) == ("invalid_target", 400)
    client_id, tokens = connected(o, resource=resource)
    principal = o.resolve_access(tokens["access_token"])
    assert principal is not None and principal.bound_role == "research"
    assert o.list_grants(OWNER)[0].agent_role == "research"
    # It refreshes only for that address; asking for the plain one changes nothing.
    wrong = refresh_form(client_id, tokens["refresh_token"])
    assert token_error(o, wrong) == ("invalid_grant", 400)
    again = o.exchange(refresh_form(client_id, tokens["refresh_token"], resource=resource))
    rebound = o.resolve_access(again["access_token"])
    assert rebound is not None and rebound.bound_role == "research"


# ---- refreshing ------------------------------------------------------------------------


def test_refresh_rotates_and_a_token_used_twice_ends_the_connection() -> None:
    o = server()
    client_id, first = connected(o)
    second = o.exchange(refresh_form(client_id, first["refresh_token"]))
    assert second["refresh_token"] != first["refresh_token"]
    assert works(o, first) and works(o, second)  # an access token lasts its hour
    # The old refresh token again: one of the two holders stole it. Everything ends.
    assert token_error(o, refresh_form(client_id, first["refresh_token"])) == ("invalid_grant", 400)
    assert not works(o, first) and not works(o, second)
    assert token_error(o, refresh_form(client_id, second["refresh_token"])) == (
        "invalid_grant",
        400,
    )
    assert o.list_grants(OWNER) == []


@pytest.mark.parametrize(
    ("changes", "error", "status"),
    [
        ({"client_id": None}, "invalid_client", 401),
        ({"client_id": "c" * 3000}, "invalid_client", 401),
        ({"refresh_token": None}, "invalid_request", 400),
        ({"refresh_token": "not-a-token"}, "invalid_grant", 400),
        ({"resource": None}, "invalid_target", 400),
        ({"resource": "https://evil.example/mcp"}, "invalid_target", 400),
        ({"resource": MCP + "/role/research"}, "invalid_grant", 400),
        ({"client_id": "another-client"}, "invalid_grant", 400),
    ],
)
def test_a_wrong_refresh_request_is_refused_without_costing_the_app_its_connection(
    changes: dict[str, Any], error: str, status: int
) -> None:
    o = server()
    client_id, tokens = connected(o)
    assert token_error(o, refresh_form(client_id, tokens["refresh_token"], **changes)) == (
        error,
        status,
    )
    assert works(o, tokens)
    assert works(o, o.exchange(refresh_form(client_id, tokens["refresh_token"])))


def test_a_connection_ends_when_it_was_approved_for_however_often_it_refreshes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    o = server()
    client_id, tokens = connected(o)
    ends_at = o.list_grants(OWNER)[0].ends_at
    assert 0 < ends_at - time.time() <= mcp_oauth.REFRESH_TTL
    now = [time.time()]
    monkeypatch.setattr(mcp_oauth.time, "time", lambda: now[0])
    now[0] = ends_at - 100  # near the end: a refresh does not push the end out
    tokens = o.exchange(refresh_form(client_id, tokens["refresh_token"]))
    assert tokens["expires_in"] <= 100  # nor does an access token outlive it
    assert o.list_grants(OWNER)[0].ends_at == ends_at
    assert works(o, tokens)
    now[0] = ends_at + 1
    assert not works(o, tokens)
    assert token_error(o, refresh_form(client_id, tokens["refresh_token"])) == (
        "invalid_grant",
        400,
    )
    assert o.list_grants(OWNER) == [] and o.store.hgetall(GRANTS_KEY) == {}


def test_a_refresh_token_past_the_grants_end_is_not_put_back_after_a_wrong_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    o = server()
    client_id, tokens = connected(o)
    grant_id = grant_id_of(o)
    edit_grant(o, grant_id, refresh_until=int(time.time()) - 5)
    wrong = refresh_form("another-client", tokens["refresh_token"])
    assert token_error(o, wrong) == ("invalid_grant", 400)
    assert [k for k in o.store._values if k.startswith("oauth:rt:")] == []


def test_a_grant_with_no_time_left_gets_no_tokens() -> None:
    o = server()
    client_id, code = approved(o)
    edit_grant(o, grant_id_of(o), refresh_until=int(time.time()) - 1)
    assert token_error(o, code_form(client_id, code)) == ("invalid_grant", 400)
    assert o.store.hgetall(GRANTS_KEY) == {}


@pytest.mark.parametrize(
    "planted", ["{not json", "{}", json.dumps({"grant_id": "no-such-grant-id"})]
)
def test_a_refresh_record_that_names_no_grant_issues_nothing(planted: str) -> None:
    o = server()
    client_id, tokens = connected(o)
    o.store.set(f"oauth:rt:{mcp_oauth.hash_token('planted')}", planted)
    assert token_error(o, refresh_form(client_id, "planted")) == ("invalid_grant", 400)
    assert works(o, tokens)  # the real connection is not touched


def test_a_refresh_record_planted_for_someone_elses_grant_ends_that_grant() -> None:
    """A token the grant does not know, in a record that points at it: the store was written
    to. The connection is ended rather than handed over."""
    o = server()
    client_id, tokens = connected(o)
    grant_id = grant_id_of(o)
    o.store.set(f"oauth:rt:{mcp_oauth.hash_token('planted')}", json.dumps({"grant_id": grant_id}))
    assert token_error(o, refresh_form(client_id, "planted")) == ("invalid_grant", 400)
    assert not works(o, tokens) and o.list_grants(OWNER) == []


def test_only_the_newest_access_tokens_of_a_connection_stay_good() -> None:
    o = server()
    client_id, tokens = connected(o)
    issued = [tokens]
    for _ in range(MAX_ACCESS_TOKENS + 2):
        issued.append(o.exchange(refresh_form(client_id, issued[-1]["refresh_token"])))
    assert [works(o, t) for t in issued[:3]] == [False, False, False]
    assert all(works(o, t) for t in issued[3:])
    assert len(issued[3:]) == MAX_ACCESS_TOKENS


# ---- what an access token is worth -----------------------------------------------------


def test_text_that_is_not_an_issued_token_is_nobody() -> None:
    o = server()
    _, tokens = connected(o)
    for token in ("", "x", tokens["refresh_token"], tokens["access_token"] + "x", "é" * 40):
        assert o.resolve_access(token) is None


@pytest.mark.parametrize(
    "record",
    [
        "{not json",
        "[]",
        '"text"',
        "{}",
        json.dumps({"grant_id": ""}),
        json.dumps({"grant_id": "GRANT", "client_id": "another-client"}),
        json.dumps({"grant_id": "GRANT", "client_id": "CLIENT", "exp": 1}),
        json.dumps({"grant_id": "no-such-grant-id", "client_id": "CLIENT"}),
    ],
)
def test_an_access_record_that_does_not_add_up_is_nobody(record: str) -> None:
    o = server()
    client_id, tokens = connected(o)
    record = record.replace("GRANT", grant_id_of(o)).replace("CLIENT", client_id)
    o.store.set(f"oauth:at:{mcp_oauth.hash_token(tokens['access_token'])}", record)
    assert o.resolve_access(tokens["access_token"]) is None


def test_an_access_record_put_back_for_a_token_the_grant_never_issued_is_nobody() -> None:
    o = server()
    client_id, tokens = connected(o)
    claims = {"grant_id": grant_id_of(o), "client_id": client_id, "email": OWNER}
    o.store.set(f"oauth:at:{mcp_oauth.hash_token('planted')}", json.dumps(claims))
    assert o.resolve_access("planted") is None and works(o, tokens)


@pytest.mark.parametrize(
    "damage",
    [
        {"access_hashes": "not-a-list"},
        {"id": "another-grant-id"},
        {"client_id": None},
        {"refresh_until": "soon"},
    ],
)
def test_a_damaged_grant_record_is_no_connection(damage: dict[str, Any]) -> None:
    o = server()
    client_id, tokens = connected(o)
    grant_id = grant_id_of(o)
    edit_grant(o, grant_id, **damage)
    assert o.resolve_access(tokens["access_token"]) is None
    assert token_error(o, refresh_form(client_id, tokens["refresh_token"])) == (
        "invalid_grant",
        400,
    )
    assert o.revoke(grant_id) is False and o.set_role(grant_id, OWNER, "admin") is False
    o.store.hset(GRANTS_KEY, grant_id, "{not json")
    assert o.resolve_access(tokens["access_token"]) is None and o.list_grants(OWNER) == []
    assert o.revoke_all(OWNER) == (0, 0) and o.prune() == 0  # and clean-up steps over it


def role_of_token(o: McpOAuth, tokens: dict[str, Any]) -> str:
    principal = o.resolve_access(tokens["access_token"])
    assert principal is not None
    return principal.role.value


def test_a_role_record_that_is_missing_or_unknown_means_read_only() -> None:
    o = server()
    _, tokens = connected(o, "admin")
    grant_id = grant_id_of(o)
    assert role_of_token(o, tokens) == "admin"
    for stored in ("owner", "", "ADMIN"):
        o.store.set(f"oauth:role:{grant_id}", stored)
        assert role_of_token(o, tokens) == "viewer"
        assert o.list_grants(OWNER)[0].role == "viewer"
    o.store.delete(f"oauth:role:{grant_id}")
    assert role_of_token(o, tokens) == "viewer"
    assert o.list_grants(OWNER)[0].legacy_full is False


def test_only_an_app_from_before_roles_keeps_full_access_and_only_until_the_owner_chooses() -> None:
    o = server()
    _, tokens = connected(o, "viewer")
    grant_id = grant_id_of(o)
    edit_grant(o, grant_id, roles=None)  # as approved before apps had roles
    o.store.delete(f"oauth:role:{grant_id}")
    assert role_of_token(o, tokens) == "admin"
    view = o.list_grants(OWNER)[0]
    assert (view.role, view.legacy_full) == ("admin", True)
    # With REQUIRE_SIGNED_RECORDS a missing record is never permission.
    o.strict = True
    assert role_of_token(o, tokens) == "viewer"
    o.strict = False
    assert o.set_role(grant_id, OWNER, "editor") is True
    assert role_of_token(o, tokens) == "editor"
    o.store.delete(f"oauth:role:{grant_id}")  # the choice is remembered apart from the role
    assert role_of_token(o, tokens) == "viewer"
    view = o.list_grants(OWNER)[0]
    assert (view.role, view.legacy_full) == ("viewer", False)


def tools_off(o: McpOAuth, tokens: dict[str, Any]) -> frozenset[str]:
    principal = o.resolve_access(tokens["access_token"])
    assert principal is not None
    return principal.tools_off


def test_switches_that_are_missing_or_unreadable_turn_every_part_off() -> None:
    o = server()
    _, tokens = connected(o)
    grant_id = grant_id_of(o)
    by_default = tools_off(o, tokens)
    assert "twitter_create_post" in by_default  # acting on X is off unless chosen
    assert o.set_features(grant_id, OWNER, {"mailbox": False, "x_write": True}) is True
    chosen = tools_off(o, tokens)
    assert "twitter_create_post" not in chosen and chosen - by_default  # mailbox tools went off
    assert o.features_of(grant_id) == {
        "mailbox": False,
        "shared": True,
        "x": True,
        "x_write": True,
        "gmail": False,
        "gmail_drafts": False,
        "google_calendar": False,
        "google_calendar_events": False,
        "outlook": False,
        "outlook_drafts": False,
        "outlook_calendar": False,
        "outlook_calendar_events": False,
        "keys": False,
        "vault": False,
        "vault_save": False,
        "attachments_send": False,
        "attachments_read": False,
        "teamwork": True,
        "teamwork_ticked": False,
        "tasks": False,
        "tasks_create": False,
        "tasks_claim": False,
        "alarms": False,
        "handoffs": False,
        "handoffs_send": False,
    }
    everything = None
    for record in ("{not json", "[]", None):
        if record is None:
            o.store.delete(f"oauth:features:{grant_id}")
        else:
            o.store.set(f"oauth:features:{grant_id}", record)
        off = tools_off(o, tokens)
        assert off > chosen and off > by_default
        assert everything in (None, off)
        everything = off
        assert not any(o.features_of(grant_id).values())
        assert not any(o.list_grants(OWNER)[0].features.values())
    # A part the record does not mention has its default; a value that is not `true` is off.
    o.store.set(f"oauth:features:{grant_id}", json.dumps({"mailbox": "yes", "shared": 1}))
    assert o.features_of(grant_id) == {
        "mailbox": False,
        "shared": False,
        "x": True,
        "x_write": False,
        "gmail": False,
        "gmail_drafts": False,
        "google_calendar": False,
        "google_calendar_events": False,
        "outlook": False,
        "outlook_drafts": False,
        "outlook_calendar": False,
        "outlook_calendar_events": False,
        "keys": False,
        "vault": False,
        "vault_save": False,
        "attachments_send": False,
        "attachments_read": False,
        "teamwork": True,
        "teamwork_ticked": False,
        "tasks": False,
        "tasks_create": False,
        "tasks_claim": False,
        "alarms": False,
        "handoffs": False,
        "handoffs_send": False,
    }
    assert not any(o.features_of("no-such-grant-id").values())
    assert not any(o.features_of("../etc").values())


def test_an_app_from_before_the_switches_has_them_all_as_they_were() -> None:
    o = server()
    _, tokens = connected(o)
    grant_id = grant_id_of(o)
    edit_grant(o, grant_id, features_saved=None)
    o.store.delete(f"oauth:features:{grant_id}")
    assert o.features_of(grant_id) == {
        "mailbox": True,
        "shared": True,
        "x": True,
        "x_write": False,
        "gmail": False,
        "gmail_drafts": False,
        "google_calendar": False,
        "google_calendar_events": False,
        "outlook": False,
        "outlook_drafts": False,
        "outlook_calendar": False,
        "outlook_calendar_events": False,
        "keys": False,
        "vault": False,
        "vault_save": False,
        "attachments_send": False,
        "attachments_read": False,
        "teamwork": True,
        "teamwork_ticked": False,
        "tasks": False,
        "tasks_create": False,
        "tasks_claim": False,
        "alarms": False,
        "handoffs": False,
        "handoffs_send": False,
    }


# ---- the owner's side: only their own connections --------------------------------------


@pytest.mark.parametrize(
    "grant_id", ["", "short", "no-such-grant-id", "../../etc/passwd", "a b c d e f g", "é" * 12]
)
def test_ids_that_are_not_a_connection_change_nothing(grant_id: str) -> None:
    o = server()
    _, tokens = connected(o)
    assert o.revoke(grant_id) is False
    assert o.set_role(grant_id, OWNER, "admin") is False
    assert o.set_features(grant_id, OWNER, {}) is False
    assert o.set_label(grant_id, OWNER, "Mine") is None
    assert works(o, tokens) and len(o.list_grants(OWNER)) == 1


def test_another_account_cannot_change_rename_or_end_a_connection() -> None:
    o = server()
    _, tokens = connected(o, "viewer")
    grant_id = grant_id_of(o)
    assert o.set_role(grant_id, OTHER, "admin") is False
    assert o.set_features(grant_id, OTHER, {"x_write": True}) is False
    assert o.set_label(grant_id, OTHER, "Hijacked") is None
    assert o.revoke(grant_id, OTHER) is False
    assert o.revoke_all(OTHER) == (0, 0)
    assert o.list_grants(OTHER) == [] and o.list_grants("") == [] and o.list_grants(None) == []
    view = o.list_grants(OWNER)[0]
    assert (view.role, view.client_name, view.features["x_write"]) == ("viewer", "Grok Bot", False)
    assert role_of_token(o, tokens) == "viewer"
    assert o.set_role(grant_id, OWNER, "owner") is False  # nor the owner to a role there is not


def test_the_owners_name_for_a_connection_is_shown_and_the_apps_own_name_still_identifies_it() -> (
    None
):
    o = server()
    _, tokens = connected(o)
    grant_id = grant_id_of(o)
    assert o.set_label(grant_id, OWNER, "  Work\x00  laptop \n") == "Work laptop"
    principal = o.resolve_access(tokens["access_token"])
    assert principal is not None
    assert (principal.client_name, principal.token_name) == ("Work laptop", "oauth:Grok_Bot")
    view = o.list_grants(OWNER)[0]
    assert (view.client_name, view.app_name, view.renamed) == ("Work laptop", "Grok Bot", True)
    assert o.set_label(grant_id, OWNER, "x" * 500) == "x" * mcp_oauth.MAX_LABEL
    for back in ("", "   ", None, "Grok Bot"):
        o.set_label(grant_id, OWNER, "Temporary")
        assert o.set_label(grant_id, OWNER, back) == "Grok Bot"
        assert o.list_grants(OWNER)[0].renamed is False
    # A label that is not text in the store is ignored, not shown.
    assert mcp_oauth.clean_label(5) is None
    assert mcp_oauth.principal_name("!!!") == "oauth:client"
    assert len(mcp_oauth.principal_name("n" * 500)) <= 64


def test_disconnect_all_ends_approvals_still_waiting_and_only_this_accounts() -> None:
    o = server(signed_in=lambda email: True)
    client_id = registered(o)
    mine = o.exchange(code_form(client_id, code_of(o.approve(OWNER, pending(o, client_id)))))
    waiting = code_of(o.approve(OWNER, pending(o, client_id)))  # approved, not exchanged
    theirs = o.exchange(code_form(client_id, code_of(o.approve(OTHER, pending(o, client_id)))))
    told: list[str] = []
    o.on_revoke = lambda email, grant_id: told.append(email)
    assert o.revoke_all(OWNER) == (2, 0)
    assert not works(o, mine) and works(o, theirs)
    assert token_error(o, code_form(client_id, waiting)) == ("invalid_grant", 400)
    assert told == [OWNER, OWNER] and len(o.list_grants(OTHER)) == 1


def test_one_connection_that_cannot_be_ended_does_not_stop_the_rest() -> None:
    class Sticky(MemoryStore):
        stuck = ""

        def hdel(self, key: str, field: str) -> None:
            if field == self.stuck:
                raise RuntimeError("store unavailable")
            super().hdel(key, field)

    store = Sticky()
    o = server(store)
    connected(o)
    connected(o)
    first, second = o.store.hgetall(GRANTS_KEY)
    store.stuck = first
    assert o.revoke_all(OWNER) == (1, 1)
    assert list(o.store.hgetall(GRANTS_KEY)) == [first]


def test_a_listener_that_fails_does_not_keep_a_connection_alive() -> None:
    o = server()
    _, tokens = connected(o)

    def broken(email: str, grant_id: str) -> None:
        raise RuntimeError("listener is down")

    o.on_revoke = broken
    assert o.revoke(grant_id_of(o), OWNER) is True
    assert not works(o, tokens) and o.list_grants(OWNER) == []


def test_last_use_is_the_later_of_issue_and_the_last_call() -> None:
    o = server()
    _, tokens = connected(o)
    grant_id = grant_id_of(o)
    issued = o.list_grants(OWNER)[0].last_used
    o.store.set(f"oauth:seen:{grant_id}", "2999-01-01T00:00:00+00:00")
    assert o.list_grants(OWNER)[0].last_used == "2999-01-01T00:00:00+00:00"
    o.store.set(f"oauth:seen:{grant_id}", "1999-01-01T00:00:00+00:00")
    assert o.list_grants(OWNER)[0].last_used == issued
    assert works(o, tokens)  # a call now writes the current minute over the stale one
    assert (o.store.get(f"oauth:seen:{grant_id}") or "") >= (issued or "")[:16]


def test_clean_up_that_fails_never_stops_an_approval() -> None:
    class Flaky(MemoryStore):
        broken = False

        def hgetall(self, key: str) -> dict[str, str]:
            if self.broken and key == GRANTS_KEY and self.calls_left <= 0:
                raise RuntimeError("store unavailable")
            self.calls_left -= 1
            return super().hgetall(key)

        calls_left = 0

    store = Flaky()
    o = server(store)
    client_id = registered(o)
    store.broken, store.calls_left = True, 1  # _make_room reads once; prune's read fails
    code = code_of(o.approve(OWNER, pending(o, client_id)))
    store.broken = False
    assert works(o, o.exchange(code_form(client_id, code)))


def test_clean_up_removes_what_can_never_be_used_again_and_nothing_else() -> None:
    o = server()
    client_id, tokens = connected(o)
    live = grant_id_of(o)
    abandoned_code = code_of(o.approve(OWNER, pending(o, client_id)))
    abandoned = next(g for g in o.store.hgetall(GRANTS_KEY) if g != live)
    assert o.prune() == 0  # the code can still be exchanged
    assert o.prune(now=time.time() + mcp_oauth.CODE_TTL + 61) == 1
    assert abandoned not in o.store.hgetall(GRANTS_KEY) and works(o, tokens)
    assert token_error(o, code_form(client_id, abandoned_code)) == ("invalid_grant", 400)
    # An approval with an unreadable date is treated as old, not kept for ever.
    o.approve(OWNER, pending(o, client_id))
    undated = next(g for g in o.store.hgetall(GRANTS_KEY) if g != live)
    for bad in ("not a date", "2026-01-01T00:00:00"):  # the second has no time zone
        edit_grant(o, undated, created_at=bad)
        assert mcp_oauth._timestamp(bad) is None
    assert o.prune() == 1
    # A connection is cleared only after its refresh token and last access token have ended.
    ends_at = o.list_grants(OWNER)[0].ends_at
    assert o.prune(now=ends_at + mcp_oauth.ACCESS_TTL) == 0
    assert o.prune(now=ends_at + mcp_oauth.ACCESS_TTL + 61) == 1
    assert o.store.hgetall(GRANTS_KEY) == {}


def test_clean_up_takes_a_bounded_number_per_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_oauth, "PRUNE_BATCH", 3)
    monkeypatch.setattr(mcp_oauth, "MAX_GRANTS_PER_ACCOUNT", 100)
    o = server()
    client_id = registered(o)
    for _ in range(8):
        o.approve(OWNER, pending(o, client_id))
    later = time.time() + mcp_oauth.CODE_TTL + 61
    assert [o.prune(now=later) for _ in range(4)] == [3, 3, 2, 0]


def test_an_approval_waits_for_only_a_little_clean_up() -> None:
    """Whoever clicks Allow waits for it, so the rest is left for the next approval and the
    daily sweep. More go than are added, so they cannot pile up either way."""
    o = server(signed_in=lambda email: True)
    client_id = registered(o)
    for _ in range(5):
        o.approve(OTHER, pending(o, client_id))
    for grant_id in o.store.hgetall(GRANTS_KEY):
        edit_grant(o, grant_id, created_at="2026-01-01T00:00:00+00:00")
    left = []
    for _ in range(3):
        o.approve(OWNER, pending(o, client_id))
        left.append(sum(OTHER in raw for raw in o.store.hgetall(GRANTS_KEY).values()))
    assert left == [3, 1, 0]
    assert o.prune() == 0


# ---- writing down the role of apps from before roles -----------------------------------


def legacy(o: McpOAuth) -> tuple[str, dict[str, Any]]:
    _, tokens = connected(o, "viewer")
    grant_id = grant_id_of(o)
    edit_grant(o, grant_id, roles=None, features_saved=None)
    o.store.delete(f"oauth:role:{grant_id}")
    o.store.delete(f"oauth:features:{grant_id}")
    return grant_id, tokens


def test_pinning_writes_down_full_access_so_a_lost_record_no_longer_grants_it() -> None:
    o = server(ActorStore(MemoryStore(), None))
    grant_id, tokens = legacy(o)
    assert role_of_token(o, tokens) == "admin"
    assert o.pin_legacy_roles() == (1, 0)
    view = o.list_grants(OWNER)[0]
    assert (view.role, view.legacy_full) == ("admin", True)  # still says nobody chose it
    assert o.pin_legacy_roles() == (0, 0)  # nothing left to do
    o.store.delete(f"oauth:role:{grant_id}")
    assert role_of_token(o, tokens) == "viewer"
    o.store.delete(f"oauth:features:{grant_id}")
    assert not any(o.features_of(grant_id).values())


def test_ending_a_connection_leaves_nothing_kept_beside_it() -> None:
    inner = MemoryStore()
    o = server(ActorStore(inner, None))
    grant_id, _ = legacy(o)
    assert o.pin_legacy_roles() == (1, 0)
    o.set_label(grant_id, OWNER, "Mine")
    assert o.revoke(grant_id, OWNER)
    # Only the short-lived marker that stops a token request already under way.
    assert [k for k in inner._values if grant_id in k] == [f"oauth:revoked:{grant_id}"]


def test_pinning_keeps_a_role_the_owner_already_picked() -> None:
    o = server(ActorStore(MemoryStore(), None))
    grant_id, tokens = legacy(o)
    o.store.set(f"oauth:role:{grant_id}", "editor")
    assert o.pin_legacy_roles() == (1, 0)
    assert role_of_token(o, tokens) == "editor"


def test_pinning_an_app_that_has_a_role_only_writes_down_its_switches() -> None:
    o = server(ActorStore(MemoryStore(), None))
    _, tokens = connected(o, "editor")
    grant_id = grant_id_of(o)
    edit_grant(o, grant_id, features_saved=None)
    o.store.delete(f"oauth:features:{grant_id}")
    assert o.pin_legacy_roles() == (1, 0)
    assert role_of_token(o, tokens) == "editor"
    o.store.delete(f"oauth:features:{grant_id}")
    assert not any(o.features_of(grant_id).values())  # now a deleted record is all off


def test_pinning_reports_what_it_could_not_write_and_changes_no_access() -> None:
    """A store with no compare-and-swap cannot mark a grant safely, so it does not."""
    o = server()  # a bare MemoryStore has no `hreplace`
    grant_id, tokens = legacy(o)
    o.store.hset(GRANTS_KEY, "corrupt-grant-row", "{not json")
    assert o.pin_legacy_roles() == (0, 1)
    assert role_of_token(o, tokens) == "admin"
    # Choosing a role still takes effect at once, marked or not.
    assert o.set_role(grant_id, OWNER, "viewer") is True
    assert role_of_token(o, tokens) == "viewer"
    assert o.set_features(grant_id, OWNER, {"shared": False}) is True
    assert o.features_of(grant_id)["shared"] is False


def test_a_grant_rewritten_while_it_was_being_marked_is_left_for_the_next_run() -> None:
    class Racing(MemoryStore):
        def hreplace(self, key: str, field: str, old: str, new: str) -> bool:
            return False  # a token refresh got there first

    o = server(Racing())
    legacy(o)
    assert o.pin_legacy_roles() == (0, 1)

    class Failing(MemoryStore):
        def hreplace(self, key: str, field: str, old: str, new: str) -> bool:
            raise RuntimeError("store unavailable")

    o = server(Failing())
    _, tokens = legacy(o)
    assert o.pin_legacy_roles() == (0, 1)
    assert works(o, tokens)


# ---- the handoff between Allow and the redirect ----------------------------------------


def test_only_an_allowed_redirect_can_be_parked_and_only_by_someone_who_may_act() -> None:
    o = server()
    good = GROK + "?code=abc&state=s"
    for url in (
        "https://evil.example/cb?code=abc",
        GROK + "?code=abc#fragment",
        GROK + '?code="><script>',
        GROK + "?code=a b",
        GROK + "?code=a\r\nLocation: https://evil.example",
        GROK.rstrip("/") + "?code=abc",
        "",
    ):
        with pytest.raises(AuthorizeError):
            o.park_completion(url, OWNER)
        assert o.completion_url_ok(url) is False
    with pytest.raises(AuthorizeError):
        o.park_completion(good, OTHER)
    assert o.store._values == {}


def test_a_parked_redirect_is_given_once_to_the_person_who_parked_it() -> None:
    o = server(signed_in=lambda email: True)
    # A code that cannot turn up by chance in a hex hash or in base64 ciphertext.
    good = GROK + "?code=the~one~time~code&state=s"
    ticket = o.park_completion(good, OWNER)
    assert "the~one~time~code" not in repr(o.store._values)  # the code is not readable in the store
    assert o.take_completion(ticket, OTHER) is None  # and asking as someone else spends it
    assert o.take_completion(ticket, OWNER) is None
    ticket = o.park_completion(good, OWNER)
    assert o.take_completion(ticket, None) is None
    assert o.take_completion("", OWNER) is None
    assert o.take_completion("t" * 201, OWNER) is None
    assert o.take_completion("not-a-ticket", OWNER) is None
    assert o.take_completion(ticket, OWNER) == good
    assert o.take_completion(ticket, OWNER) is None


def planted_ticket(o: McpOAuth, value: str) -> str:
    o.store.set(f"oauth:bounce:{mcp_oauth.hash_token('ticket')}", value)
    return "ticket"


def test_a_parked_redirect_the_server_did_not_seal_itself_is_refused() -> None:
    good = json.dumps({"url": GROK + "?code=abc", "email": OWNER})
    sealed_elsewhere = "enc1." + Fernet(Fernet.generate_key()).encrypt(good.encode()).decode()
    o = server()
    for value in (good, sealed_elsewhere, "enc1.not-a-token", "enc1."):
        assert o.take_completion(planted_ticket(o, value), OWNER) is None
    # Without a key nothing sealed can be opened, and what is readable is still checked.
    bare = server(encryption_key=None)
    ticket = bare.park_completion(GROK + "?code=abc", OWNER)
    assert bare.take_completion(ticket, OWNER) == GROK + "?code=abc"
    for value in (
        sealed_elsewhere,
        "{not json",
        json.dumps({"url": "https://evil.example/cb?code=abc", "email": OWNER}),
        json.dumps({"url": 5, "email": OWNER}),
        json.dumps({"url": GROK + "?code=abc", "email": OTHER}),
        json.dumps({"url": GROK + "?code=abc"}),
    ):
        assert bare.take_completion(planted_ticket(bare, value), OWNER) is None


# ---- the two public endpoints ----------------------------------------------------------


def http(o: McpOAuth) -> TestClient:
    return TestClient(Starlette(routes=o.routes()), base_url=BASE, raise_server_exceptions=False)


def answer(response: Any) -> tuple[int, str]:
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"error", "error_description"}
    return response.status_code, body["error"]


def test_metadata_for_a_role_is_served_only_for_a_well_formed_name() -> None:
    c = http(server())
    good = c.get("/.well-known/oauth-protected-resource/mcp/role/research")
    assert good.status_code == 200 and good.json()["resource"] == MCP + "/role/research"
    assert c.get("/mcp/role/research/.well-known/oauth-protected-resource").json()["resource"] == (
        MCP + "/role/research"
    )
    for name in ("Research", "a_b", "-a", "a" * 40):
        bad = c.get(f"/.well-known/oauth-protected-resource/mcp/role/{name}")
        assert bad.status_code == 404 and bad.json()["error"] == "not_found"
    assert c.get("/.well-known/oauth-protected-resource").json()["resource"] == MCP
    meta = c.get("/.well-known/oauth-authorization-server").json()
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert meta["token_endpoint_auth_methods_supported"] == ["none"]


@pytest.mark.parametrize(
    ("content_type", "body", "status"),
    [
        ("text/plain", b'{"redirect_uris": []}', 400),
        ("application/x-www-form-urlencoded", b"redirect_uris=x", 400),
        ("application/json", b"{not json", 400),
        ("application/json", b"", 400),
        ("application/json", b"\xff\xfe", 400),
        ("application/json", b'["a list"]', 400),
        ("application/json", b'"text"', 400),
        ("application/json", b"null", 400),
    ],
)
def test_a_registration_body_that_is_not_a_json_object_is_refused(
    content_type: str, body: bytes, status: int
) -> None:
    response = http(server()).post(
        "/oauth/register", content=body, headers={"content-type": content_type}
    )
    assert answer(response) == (status, "invalid_client_metadata")


def test_registration_over_http_answers_201_or_the_error() -> None:
    c = http(server())
    made = c.post("/oauth/register", json={"redirect_uris": [GROK]})
    assert made.status_code == 201 and made.headers["cache-control"] == "no-store"
    assert made.json()["client_id"].startswith("c1.")
    assert answer(c.post("/oauth/register", json={"redirect_uris": ["https://evil.example/"]})) == (
        400,
        "invalid_redirect_uri",
    )


def chunks(total: int) -> Iterator[bytes]:
    for _ in range(total // 8192 + 1):
        yield b"a" * 8192


def test_a_body_over_the_limit_is_refused_whether_or_not_it_says_how_long_it_is() -> None:
    c = http(server())
    big = b"a" * (MAX_BODY + 1)
    json_type = {"content-type": "application/json"}
    assert answer(c.post("/oauth/register", content=big, headers=json_type)) == (
        413,
        "invalid_request",
    )
    assert answer(c.post("/oauth/token", content=big)) == (413, "invalid_request")
    # No Content-Length (chunked): read no further than the limit, then refused.
    assert answer(c.post("/oauth/register", content=chunks(MAX_BODY), headers=json_type)) == (
        400,
        "invalid_client_metadata",
    )
    assert answer(c.post("/oauth/token", content=chunks(MAX_BODY))) == (400, "invalid_request")


@pytest.mark.parametrize(
    ("content_type", "body", "error"),
    [
        ("application/json", b"{not json", "invalid_request"),
        ("application/json", b'["grant_type"]', "invalid_request"),
        ("application/json", b"{}", "unsupported_grant_type"),
        # A value that is not text is dropped, not passed on as a list or a number.
        ("application/json", b'{"grant_type": ["authorization_code"]}', "unsupported_grant_type"),
        ("multipart/form-data; boundary=x", b"--x--", "invalid_request"),
        ("application/x-www-form-urlencoded", b"grant_type=\xff\xfe", "invalid_request"),
        ("application/x-www-form-urlencoded", b"", "unsupported_grant_type"),
        ("application/x-www-form-urlencoded", b"grant_type=password", "unsupported_grant_type"),
        ("text/plain", b"grant_type=refresh_token&client_id=x", "invalid_request"),
    ],
)
def test_a_token_request_the_endpoint_cannot_read_is_refused_with_400(
    content_type: str, body: bytes, error: str
) -> None:
    response = http(server()).post(
        "/oauth/token", content=body, headers={"content-type": content_type}
    )
    assert answer(response) == (400, error)


def test_the_token_endpoint_takes_a_form_or_json_and_answers_with_the_tokens() -> None:
    o = server()
    c = http(o)
    client_id, code = approved(o)
    issued = c.post("/oauth/token", data=code_form(client_id, code))
    assert issued.status_code == 200 and issued.headers["cache-control"] == "no-store"
    tokens = issued.json()
    assert set(tokens) == {"access_token", "token_type", "expires_in", "refresh_token", "scope"}
    assert (tokens["token_type"], tokens["scope"]) == ("Bearer", "drive")
    again = c.post("/oauth/token", json=refresh_form(client_id, tokens["refresh_token"]))
    assert again.status_code == 200 and works(o, again.json())
    assert answer(c.post("/oauth/token", data=code_form("unknown", "x"))) == (401, "invalid_client")


def test_a_failure_inside_the_server_is_a_500_that_says_nothing_about_it() -> None:
    class Down(MemoryStore):
        def getdel(self, key: str) -> str | None:
            raise RuntimeError("redis://user:password@10.0.0.5 refused the connection")

    o = server(Down())
    c = http(o)
    response = c.post("/oauth/token", data=code_form(registered(o), "any"))
    assert answer(response) == (500, "server_error")
    assert "password" not in response.text and "redis" not in response.text
    o.register = lambda payload: 1 / 0  # type: ignore[method-assign,assignment,misc]
    response = c.post("/oauth/register", json={"redirect_uris": [GROK]})
    assert answer(response) == (500, "server_error") and "division" not in response.text


def test_each_endpoint_has_its_own_allowance_per_address() -> None:
    o = server(rate_limit=(2, 60))
    c = http(o)
    form = {"grant_type": "password"}
    assert [c.post("/oauth/token", data=form).status_code for _ in range(3)] == [400, 400, 429]
    limited = c.post("/oauth/token", data=form)
    assert answer(limited) == (429, "slow_down") and limited.headers["retry-after"] == "60"
    assert c.post("/oauth/register", json={"redirect_uris": [GROK]}).status_code == 201


@pytest.mark.parametrize(
    ("headers", "refused"),
    [
        ({"origin": "https://evil.example"}, True),
        ({"origin": "http://drive-test.example.com"}, True),  # another scheme is another site
        ({"origin": "https://drive-test.example.com.evil.example"}, True),
        ({"origin": "null", "sec-fetch-site": "cross-site"}, True),
        ({"sec-fetch-site": "Cross-Site"}, True),
        ({"origin": BASE}, False),
        ({"origin": BASE.upper() + "/"}, False),
        ({"origin": "null"}, False),
        ({"origin": "null", "sec-fetch-site": "same-origin"}, False),
        ({"origin": "vscode-file://vscode-app", "sec-fetch-site": "cross-site"}, False),
        ({}, False),
    ],
)
def test_a_page_on_another_site_cannot_use_the_endpoints_or_spend_their_allowance(
    headers: dict[str, str], refused: bool
) -> None:
    o = server(rate_limit=(1, 60))
    c = http(o)
    for path in ("/oauth/token", "/oauth/register"):
        first = c.post(path, data={"grant_type": "password"}, headers=headers)
        if refused:
            assert answer(first) == (403, "invalid_request")
            # Not counted: the visitor's own app still gets through afterwards.
            assert c.post(path, data={"grant_type": "password"}).status_code == 400
        else:
            assert first.status_code == 400


def test_the_test_page_exists_only_when_switched_on_and_never_shows_markup() -> None:
    assert http(server()).get("/oauth/done").status_code == 404
    page = http(server(test_callback=True)).get(
        "/oauth/done", params={"error": "<script>x</script>", "code": "the~one~time~code"}
    )
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    assert "<script>" not in page.text and "&lt;script&gt;" in page.text
    assert "the~one~time~code" not in page.text  # the code is never shown

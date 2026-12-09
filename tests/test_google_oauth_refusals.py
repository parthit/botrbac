"""The Google side of sign-in when Google answers badly, or not at all.

`GoogleOAuthClient` and `refresh_access_token` talk to Google with httpx. Here Google's answer
is replaced, and the test asks what the caller gets: tokens, a message that is safe to show, or
nothing. Never a token wider than was asked for, and never the client secret in an error.
"""

from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from scoped_drive_mcp import oauth
from scoped_drive_mcp.drive_client import DRIVE_FILE_SCOPE, TOKEN_URI
from scoped_drive_mcp.oauth import GoogleOAuthClient, OAuthError, refresh_access_token

SECRET = "client-secret-value"
REDIRECT = "https://drive-test.example.com/auth/callback"
FULL_DRIVE = "https://www.googleapis.com/auth/drive"


class Google:
    """Stands in for httpx: answers every call with one response, or fails to connect."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.reply: Callable[[], httpx.Response] = lambda: httpx.Response(200, json={})
        monkeypatch.setattr(oauth.httpx, "post", self._call("POST"))
        monkeypatch.setattr(oauth.httpx, "get", self._call("GET"))

    def _call(self, method: str) -> Callable[..., httpx.Response]:
        def call(url: str, **kwargs: Any) -> httpx.Response:
            self.calls.append((method, url, kwargs))
            return self.reply()

        return call

    def answers(self, status: int, **kwargs: Any) -> None:
        self.reply = lambda: httpx.Response(status, **kwargs)

    def is_down(self) -> None:
        def fail() -> httpx.Response:
            raise httpx.ConnectError(f"cannot connect; secret was {SECRET}")

        self.reply = fail


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> Google:
    return Google(monkeypatch)


def client() -> GoogleOAuthClient:
    return GoogleOAuthClient("client-id", SECRET, REDIRECT)


def test_sign_in_asks_google_for_identity_only_and_no_refresh_token() -> None:
    params = parse_qs(urlparse(client().authorization_url("state-1")).query)
    assert params["scope"] == ["openid email"] and params["access_type"] == ["online"]
    assert params["prompt"] == ["select_account"] and "login_hint" not in params
    assert params["include_granted_scopes"] == ["false"]
    assert params["redirect_uri"] == [REDIRECT] and params["state"] == ["state-1"]
    assert SECRET not in client().authorization_url("state-1")


def test_connecting_asks_for_exactly_the_named_scope_and_not_what_was_granted_before() -> None:
    url = client().authorization_url("s", "a@example.com", (DRIVE_FILE_SCOPE,), offline=True)
    params = parse_qs(urlparse(url).query)
    assert params["scope"] == [DRIVE_FILE_SCOPE] and params["access_type"] == ["offline"]
    assert params["prompt"] == ["consent"] and params["include_granted_scopes"] == ["false"]
    assert params["login_hint"] == ["a@example.com"]


def test_the_picker_page_asks_for_picked_files_only_and_no_new_refresh_token() -> None:
    params = parse_qs(urlparse(client().picker_url("s")).query)
    assert params["scope"] == [DRIVE_FILE_SCOPE] and params["access_type"] == ["online"]
    assert params["trigger_onepick"] == ["true"] and "login_hint" not in params
    hinted = parse_qs(urlparse(client().picker_url("s", "a@example.com")).query)
    assert hinted["login_hint"] == ["a@example.com"]


def test_a_code_google_accepts_becomes_tokens_with_the_scopes_google_named(google: Google) -> None:
    google.answers(200, json={"access_token": "at", "refresh_token": "rt", "scope": "openid email"})
    tokens = client().exchange_code("the-code")
    assert (tokens.access_token, tokens.refresh_token) == ("at", "rt")
    assert tokens.scopes == {"openid", "email"}
    method, url, sent = google.calls[0]
    assert (method, url) == ("POST", TOKEN_URI)
    assert sent["data"]["code"] == "the-code" and sent["data"]["redirect_uri"] == REDIRECT
    google.answers(200, json={"access_token": "at"})  # sign-in: no refresh token, no scope
    tokens = client().exchange_code("the-code")
    assert tokens.refresh_token is None and tokens.scopes == frozenset()


@pytest.mark.parametrize(
    ("status", "body", "said"),
    [
        (400, {"json": {"error": "invalid_grant"}}, "rejected the sign-in code"),
        (500, {"text": "upstream broke"}, "rejected the sign-in code"),
        (200, {"text": "<html>not json</html>"}, "unexpected sign-in response"),
        (200, {"json": {"refresh_token": "rt"}}, "unexpected sign-in response"),
        (200, {"json": ["a", "list"]}, "unexpected sign-in response"),
        (200, {"json": None}, "unexpected sign-in response"),
    ],
)
def test_a_code_exchange_google_does_not_honour_yields_no_tokens(
    google: Google, status: int, body: dict[str, Any], said: str
) -> None:
    google.answers(status, **body)
    with pytest.raises(OAuthError, match=said) as raised:
        client().exchange_code("the-code")
    assert SECRET not in str(raised.value)


def test_when_google_cannot_be_reached_the_message_carries_nothing_from_the_failure(
    google: Google,
) -> None:
    google.is_down()
    for call in (
        lambda: client().exchange_code("the-code"),
        lambda: client().userinfo("at"),
        lambda: refresh_access_token("client-id", SECRET, "rt"),
    ):
        with pytest.raises(OAuthError) as raised:
            call()
        assert str(raised.value) == "could not reach Google"
        assert raised.value.__cause__ is None  # the secret-bearing error is not chained on
    assert client().drive_account("at") is None
    assert client().revoke("rt") is False


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (401, {"json": {"error": "invalid_token"}}),
        (200, {"text": "not json"}),
        (200, {"json": ["someone@example.com"]}),
        (200, {"json": "someone@example.com"}),
        (200, {"json": None}),
    ],
)
def test_no_account_is_named_unless_google_returns_one(
    google: Google, status: int, body: dict[str, Any]
) -> None:
    google.answers(status, **body)
    with pytest.raises(OAuthError, match="did not return the account's email"):
        client().userinfo("at")


def test_userinfo_is_asked_with_the_access_token_as_a_bearer(google: Google) -> None:
    google.answers(200, json={"email": "a@example.com", "email_verified": True})
    assert client().userinfo("the-token")["email"] == "a@example.com"
    assert google.calls[0][2]["headers"] == {"Authorization": "Bearer the-token"}


@pytest.mark.parametrize(
    ("status", "body", "account"),
    [
        (200, {"json": {"user": {"emailAddress": "  Person@Example.COM "}}}, "person@example.com"),
        (200, {"json": {"user": {"emailAddress": "   "}}}, None),
        (200, {"json": {"user": {"emailAddress": 5}}}, None),
        (200, {"json": {"user": "person@example.com"}}, None),
        (200, {"json": {}}, None),
        (200, {"json": ["person@example.com"]}, None),
        (200, {"text": "not json"}, None),
        (403, {"json": {"user": {"emailAddress": "person@example.com"}}}, None),
    ],
)
def test_the_drive_account_is_whoever_google_says_or_nobody(
    google: Google, status: int, body: dict[str, Any], account: str | None
) -> None:
    google.answers(status, **body)
    assert client().drive_account("at") == account


@pytest.mark.parametrize(
    ("status", "body", "gone"),
    [
        (200, {"json": {}}, True),
        (400, {"json": {"error": "invalid_token"}}, True),  # already gone
        (400, {"json": {"error": "invalid_request"}}, False),
        (400, {"text": "not json"}, False),
        (403, {"json": {"error": "invalid_token"}}, False),
        (503, {"text": ""}, False),
    ],
)
def test_a_token_counts_as_revoked_only_when_google_confirms_it(
    google: Google, status: int, body: dict[str, Any], gone: bool
) -> None:
    google.answers(status, **body)
    assert client().revoke("the-refresh-token") is gone
    assert google.calls[0][2]["data"] == {"token": "the-refresh-token"}


def test_the_picker_token_is_asked_for_and_accepted_only_as_picked_files(google: Google) -> None:
    google.answers(
        200, json={"access_token": "narrow", "scope": f"{DRIVE_FILE_SCOPE} openid email"}
    )
    assert refresh_access_token("client-id", SECRET, "rt") == "narrow"
    assert google.calls[0][2]["data"]["scope"] == DRIVE_FILE_SCOPE


@pytest.mark.parametrize(
    ("status", "body", "said"),
    [
        # Google kept the wider grant: page script must never get this token.
        (
            200,
            {"access_token": "wide", "scope": f"{DRIVE_FILE_SCOPE} {FULL_DRIVE}"},
            "limited to picked",
        ),
        (200, {"access_token": "wide", "scope": FULL_DRIVE}, "limited to picked"),
        (200, {"access_token": "wide", "scope": "openid email"}, "limited to picked"),
        (200, {"access_token": "unknown"}, "limited to picked"),  # Google did not say
        (200, {"access_token": "unknown", "scope": None}, "limited to picked"),
        (200, {"access_token": "", "scope": DRIVE_FILE_SCOPE}, "did not refresh"),
        (200, {"access_token": 7, "scope": DRIVE_FILE_SCOPE}, "did not refresh"),
        (200, {"scope": DRIVE_FILE_SCOPE}, "did not refresh"),
        (400, {"error": "invalid_scope"}, "limited to picked"),
        (401, {"access_token": "narrow", "scope": DRIVE_FILE_SCOPE}, "limited to picked"),
    ],
)
def test_no_picker_token_is_handed_out_unless_google_says_it_is_narrow(
    google: Google, status: int, body: dict[str, Any], said: str
) -> None:
    google.answers(status, json=body)
    with pytest.raises(OAuthError, match=said):
        refresh_access_token("client-id", SECRET, "rt")


@pytest.mark.xfail(
    strict=True,
    raises=(ValueError, AttributeError),
    reason="refresh_access_token calls resp.json() and body.get() unguarded: a 200 from Google "
    "that is not a JSON object raises ValueError/AttributeError instead of OAuthError, so "
    "/picker/token answers 500 rather than its 502 (no token is issued either way)",
)
@pytest.mark.parametrize("body", [{"text": "<html>"}, {"json": ["access_token"]}])
def test_a_refresh_answer_that_is_not_a_json_object_is_a_plain_refusal(
    google: Google, body: dict[str, Any]
) -> None:
    google.answers(200, **body)
    with pytest.raises(OAuthError):
        refresh_access_token("client-id", SECRET, "rt")

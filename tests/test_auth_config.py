import datetime
import hashlib
import re
import secrets

import httpx
import pytest
from google.auth import exceptions
from pydantic import ValidationError

from scoped_drive_mcp.auth import extract_token, hash_token, verify_token
from scoped_drive_mcp.config import Role, Settings, parse_api_tokens
from scoped_drive_mcp.drive_client import DRIVE_SCOPE, TOKEN_URI, oauth_credentials
from scoped_drive_mcp.oauth import USERINFO_URL, GoogleOAuthClient, OAuthError
from tests.conftest import (
    API_TOKENS,
    CLIENT_ID,
    CLIENT_SECRET,
    REFRESH_TOKEN,
    ROOT,
    TOKENS,
    make_settings,
    sha,
)


def test_hash_token_is_sha256_hex() -> None:
    value = secrets.token_urlsafe(16)
    assert hash_token(value) == hashlib.sha256(value.encode()).hexdigest()
    assert re.fullmatch(r"[0-9a-f]{64}", hash_token(value))


def test_verify_token() -> None:
    entries = parse_api_tokens(API_TOKENS)
    for role, token in TOKENS.items():
        principal = verify_token(token, entries)
        assert principal is not None
        assert principal.role == Role(role) and principal.token_name == f"{role}-tok"
    assert verify_token("wrong", entries) is None
    assert verify_token(sha(TOKENS["admin"]), entries) is None  # the hash itself is not a token


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("Bearer abc", "abc"),
        ("bearer abc", "abc"),
        ("Bearer   abc  ", "abc"),
        ("abc", "abc"),
        ("Basic abc", None),
        ("Bearer a b", None),
        ("Bearer ", None),
        ("", None),
        (None, None),
    ],
)
def test_extract_token(header, expected) -> None:
    assert extract_token(header) == expected


def test_parse_api_tokens() -> None:
    entries = parse_api_tokens(f" a:viewer:{sha('1')} , b:ADMIN:{sha('2').upper()} ,")
    assert [(e.name, e.role) for e in entries] == [("a", Role.VIEWER), ("b", Role.ADMIN)]
    assert entries[1].sha256 == sha("2")


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "a:viewer",
        f"a:root:{sha('1')}",
        "a:viewer:nothex",
        f"a:viewer:{sha('1')},a:admin:{sha('2')}",
        f"bad name:viewer:{sha('1')}",
        f"a:viewer:{sha('1')}:extra",
    ],
)
def test_parse_api_tokens_rejects(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_api_tokens(raw)


def test_settings_from_env(monkeypatch) -> None:
    monkeypatch.setenv("ROOT_FOLDER_ID", ROOT)
    monkeypatch.setenv("API_TOKENS", API_TOKENS)
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "id")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setenv("GOOGLE_OAUTH_REFRESH_TOKEN", REFRESH_TOKEN)
    monkeypatch.setenv("MAX_BYTES", "2048")
    s = Settings()
    assert s.root_folder_id == ROOT
    assert len(s.api_tokens) == 3
    assert s.max_bytes == 2048
    assert s.max_chars == 100_000
    assert s.scope_cache_ttl == 60
    assert CLIENT_SECRET not in repr(s) and REFRESH_TOKEN not in repr(s)
    assert s.google_oauth_refresh_token.get_secret_value() == REFRESH_TOKEN


def test_refresh_token_and_root_are_optional() -> None:
    s = make_settings(google_oauth_refresh_token=None, root_folder_id=None)
    assert s.env_bot_refresh_token is None and s.root_folder_id is None
    # blank env values count as unset (the .env.example ships with empty values)
    s = make_settings(google_oauth_refresh_token="  ", root_folder_id="")
    assert s.env_bot_refresh_token is None and s.root_folder_id is None
    with pytest.raises(ValidationError):
        make_settings(root_folder_id="root")


def test_credentials_ask_only_for_picked_files() -> None:
    creds = oauth_credentials(make_settings(), REFRESH_TOKEN)
    assert creds.refresh_token == REFRESH_TOKEN
    assert creds.client_id == CLIENT_ID
    assert creds.token_uri == TOKEN_URI
    # Every refresh asks Google for drive.file only, whatever the refresh token holds.
    assert creds.scopes == ["https://www.googleapis.com/auth/drive.file"]
    assert DRIVE_SCOPE == "https://www.googleapis.com/auth/drive.file"


@pytest.mark.parametrize("raw", [None, "", "  "])
def test_api_tokens_optional(monkeypatch, raw) -> None:
    monkeypatch.delenv("API_TOKENS", raising=False)
    if raw is not None:
        monkeypatch.setenv("API_TOKENS", raw)
    assert Settings().api_tokens == []


@pytest.mark.parametrize(
    ("granted", "ok"),
    [
        ("https://www.googleapis.com/auth/drive.file", True),
        ("https://www.googleapis.com/auth/drive", False),
        (
            "https://www.googleapis.com/auth/drive.file https://www.googleapis.com/auth/drive",
            False,
        ),
        (None, False),  # Google did not say what it granted: refuse
    ],
)
def test_every_refresh_is_checked_against_what_google_granted(monkeypatch, granted, ok) -> None:
    """Even a refresh token that holds full Drive only ever yields drive.file access
    tokens: the refresh asks for drive.file, and Google's answer is checked."""
    sent: dict = {}

    def fake_refresh_grant(request, token_uri, refresh_token, client_id, client_secret, **kw):
        sent["scopes"] = kw.get("scopes")
        response = {"access_token": "at-1"}
        if granted is not None:
            response["scope"] = granted
        expiry = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        return "at-1", refresh_token, expiry + datetime.timedelta(hours=1), response, None

    monkeypatch.setattr("google.oauth2.reauth.refresh_grant", fake_refresh_grant)
    creds = oauth_credentials(make_settings(), REFRESH_TOKEN)
    if ok:
        creds.refresh(None)
        assert creds.token == "at-1"
    else:
        with pytest.raises(exceptions.RefreshError):
            creds.refresh(None)
        assert creds.token is None
    assert sent["scopes"] == ["https://www.googleapis.com/auth/drive.file"]


GOOGLE = GoogleOAuthClient("id", "secret", "https://app.example/auth/callback")


def _down(*a, **k):
    raise httpx.ConnectError("no route")


def test_google_revoke_reports_whether_google_confirmed(monkeypatch) -> None:
    answers = iter(
        [
            httpx.Response(200),
            httpx.Response(400, json={"error": "invalid_token"}),
            httpx.Response(400, json={"error": "invalid_request"}),
            httpx.Response(503),
        ]
    )
    monkeypatch.setattr(httpx, "post", lambda *a, **k: next(answers))
    assert [GOOGLE.revoke("t") for _ in range(4)] == [True, True, False, False]

    monkeypatch.setattr(httpx, "post", _down)
    assert GOOGLE.revoke("t") is False


def test_google_code_exchange(monkeypatch) -> None:
    """The real sign-in calls to Google: what is sent, and every way the answer can fail
    surfaces as an OAuthError with a message safe to show (never a 500)."""
    sent: list = []
    answer = httpx.Response(
        200, json={"access_token": "at", "refresh_token": "rt", "scope": "openid email"}
    )

    def fake_post(url, data, timeout):
        sent.append((url, data))
        return answer

    monkeypatch.setattr(httpx, "post", fake_post)
    tokens = GOOGLE.exchange_code("the-code")
    assert (tokens.access_token, tokens.refresh_token) == ("at", "rt")
    assert tokens.scopes == frozenset({"openid", "email"})
    url, data = sent[0]
    assert url == TOKEN_URI
    assert data["code"] == "the-code" and data["grant_type"] == "authorization_code"
    assert data["redirect_uri"] == "https://app.example/auth/callback"
    answer = httpx.Response(200, json={"access_token": "at"})
    assert GOOGLE.exchange_code("c").refresh_token is None  # a sign-in gets no refresh token

    for bad, message in (
        (httpx.Response(400, json={"error": "invalid_grant"}), "rejected"),
        (httpx.Response(200, text="not json"), "unexpected"),
        (httpx.Response(200, json={"no": "token"}), "unexpected"),
        (httpx.Response(200, json=["a", "list"]), "unexpected"),
    ):
        answer = bad
        with pytest.raises(OAuthError, match=message):
            GOOGLE.exchange_code("c")
    monkeypatch.setattr(httpx, "post", _down)
    with pytest.raises(OAuthError, match="could not reach Google"):
        GOOGLE.exchange_code("c")


def test_google_userinfo(monkeypatch) -> None:
    seen: list = []
    answer = httpx.Response(200, json={"email": "a@example.com", "email_verified": True})

    def fake_get(url, headers, timeout):
        seen.append((url, headers))
        return answer

    monkeypatch.setattr(httpx, "get", fake_get)
    assert GOOGLE.userinfo("at")["email"] == "a@example.com"
    assert seen == [(USERINFO_URL, {"Authorization": "Bearer at"})]
    for bad in (
        httpx.Response(401),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=["not", "an", "object"]),
    ):
        answer = bad
        with pytest.raises(OAuthError, match="email"):
            GOOGLE.userinfo("at")
    monkeypatch.setattr(httpx, "get", _down)
    with pytest.raises(OAuthError, match="could not reach Google"):
        GOOGLE.userinfo("at")

"""The Google Drive card on Services once Google stops renewing a connection."""

import dataclasses
import datetime
import html
import json
import re
from urllib.parse import parse_qs, urlparse

import httplib2
import pytest
from google.auth import exceptions

from scoped_drive_mcp.server import build_app
from tests.conftest import FakeOAuth, make_settings
from tests.dash import client, connect_drive, login, post
from tests.test_multi_user import _grok, _mcp

DOC = "doc-one"
OWNER, EVE = "owner-code", "eve-code"


class FakeGoogle(FakeOAuth):
    """Sign-in, the token service and a small Drive. A connection it ended is refused at the
    token service, and access tokens it issued for that connection stop working."""

    def __init__(self) -> None:
        super().__init__()
        self.issued = 0
        self.current: dict[str, str] = {}  # sign-in code -> its newest refresh token
        self.ended: set[str] = set()
        self.live: dict[str, str] = {}  # access token -> the refresh token it came from

    def exchange_code(self, code: str):
        tokens = super().exchange_code(code)
        if not tokens.refresh_token:
            return tokens
        self.issued += 1
        self.current[code] = f"{tokens.refresh_token}-{self.issued}"  # new on each connect
        return dataclasses.replace(tokens, refresh_token=self.current[code])

    def end(self, code: str) -> None:
        self.ended.add(self.current[code])
        self.live = {at: rt for at, rt in self.live.items() if rt != self.current[code]}

    def renew_again(self, code: str) -> None:
        self.ended.discard(self.current[code])

    def refresh_grant(self, request, token_uri, refresh_token, *_a, **_k):
        if refresh_token in self.ended:
            raise exceptions.RefreshError(
                "invalid_grant: Token has been expired or revoked.",
                {"error": "invalid_grant"},
            )
        self.issued += 1
        token = f"at-{self.issued}"
        self.live[token] = refresh_token
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        answer = {"access_token": token, "scope": "https://www.googleapis.com/auth/drive.file"}
        return token, refresh_token, now + datetime.timedelta(hours=1), answer, None

    def drive_api(self, _http, uri, method="GET", body=None, headers=None, **_k):
        def text(value) -> str:
            return value.decode() if isinstance(value, bytes) else str(value)

        sent = {text(k).lower(): text(v) for k, v in (headers or {}).items()}
        if sent.get("authorization", "").removeprefix("Bearer ") not in self.live:
            return httplib2.Response({"status": 401}), b"{}"
        url = urlparse(text(uri))
        item = url.path.partition("/files/")[2]
        if "media" in parse_qs(url.query).get("alt", []):
            return httplib2.Response({"status": 200, "content-type": "text/plain"}), b"hello"
        answer: dict = {"files": []}
        if item:
            answer = {
                "id": "my-drive-root" if item == "root" else item,
                "name": "Plan.txt",
                "mimeType": "text/plain",
                "size": "5",
                "trashed": False,
                "parents": [],
                "modifiedTime": "2026-01-01T00:00:00Z",
            }
        kind = {"status": 200, "content-type": "application/json"}
        return httplib2.Response(kind), json.dumps(answer).encode()


@pytest.fixture
def google(monkeypatch) -> FakeGoogle:
    fake = FakeGoogle()
    monkeypatch.setattr("google.oauth2.reauth.refresh_grant", fake.refresh_grant)
    monkeypatch.setattr(
        httplib2.Http, "request", lambda self, *a, **k: fake.drive_api(self, *a, **k)
    )
    return fake


@pytest.fixture
def app(google, memstore):
    settings = make_settings(
        root_folder_id=None, google_oauth_refresh_token=None, allowlist_cache_ttl=0
    )
    return build_app(settings, store=memstore, oauth=google)


def connected(app, code: str):
    """A browser signed in with Drive connected, which has used Files once."""
    c = client(app)
    assert login(c, code).status_code == 303
    open_files(c, works=True)
    assert not asks_to_reconnect(c)
    return c


def open_files(c, *, works: bool) -> None:
    page = c.get("/files")
    assert page.status_code == 200
    assert ('id="drive-ended"' not in page.text) is works


def assistant_reads(c, token: str, *, works: bool) -> None:
    answer = _mcp(c, token, "read_file", file_id=DOC)
    assert answer["isError"] is not works, answer
    if not works:
        assert answer["structuredContent"]["error"] == "not_connected"


def drive_card(c) -> str:
    page = c.get("/connections")
    assert page.status_code == 200
    return page.text.split('id="connection-google_drive"', 1)[1].split("</article>", 1)[0]


def asks_to_reconnect(c) -> bool:
    words = html.unescape(re.sub(r"<[^>]*>", " ", drive_card(c)))
    return "reconnect needed" in " ".join(words.split()).lower()


def test_the_card_asks_to_reconnect_after_files_was_refused(app, google) -> None:
    c = connected(app, OWNER)
    google.end(OWNER)
    open_files(c, works=False)
    assert asks_to_reconnect(c)
    assert 'action="/connect/google_drive"' in drive_card(c)


def test_the_card_asks_to_reconnect_after_an_assistant_was_refused(app, google) -> None:
    c = connected(app, OWNER)
    assert post(c, "/grant", file_id=DOC).status_code == 303
    token = _grok(c, "Grok")
    assistant_reads(c, token, works=True)
    google.end(OWNER)
    assistant_reads(c, token, works=False)
    assert asks_to_reconnect(c)


def test_connecting_again_or_a_later_renewal_clears_it(app, google) -> None:
    c = connected(app, OWNER)
    google.end(OWNER)
    open_files(c, works=False)
    assert asks_to_reconnect(c)
    google.renew_again(OWNER)
    open_files(c, works=True)
    assert not asks_to_reconnect(c)

    google.end(OWNER)
    open_files(c, works=False)
    assert asks_to_reconnect(c)
    assert connect_drive(c).status_code == 303
    assert not asks_to_reconnect(c)


def test_a_second_person_sees_that_their_own_connection_ended(app, google) -> None:
    connected(app, OWNER)
    eve = connected(app, EVE)
    google.end(EVE)
    open_files(eve, works=False)
    assert asks_to_reconnect(eve)


def test_someone_elses_refusal_leaves_the_admins_warning_up(app, google) -> None:
    admin = connected(app, OWNER)
    eve = connected(app, EVE)
    google.end(OWNER)
    google.end(EVE)
    open_files(admin, works=False)
    assert asks_to_reconnect(admin)
    open_files(eve, works=False)
    assert asks_to_reconnect(admin)


def test_a_second_persons_warning_goes_once_files_works_again(app, google) -> None:
    connected(app, OWNER)
    eve = connected(app, EVE)
    assert post(eve, "/grant", file_id=DOC).status_code == 303
    token = _grok(eve, "Grok Eve")
    google.end(EVE)
    assistant_reads(eve, token, works=False)
    assert asks_to_reconnect(eve)
    google.renew_again(EVE)
    open_files(eve, works=True)
    assert not asks_to_reconnect(eve)

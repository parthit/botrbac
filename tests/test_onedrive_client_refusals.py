"""The OneDrive client when Microsoft answers badly: what the caller gets, and where the
access token is and is not sent.

Microsoft is a `httpx.MockTransport` here (Graph and the download addresses) and a patched
`httpx.post` for the token endpoint.
"""

from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from scoped_drive_mcp.onedrive import client as onedrive_client
from scoped_drive_mcp.onedrive.client import (
    GRAPH,
    READ_SCOPES,
    SCOPES,
    HttpOneDriveApi,
    OneDriveApiError,
    OneDriveForbiddenError,
    OneDriveNotFoundError,
    OneDriveOAuth,
    OneDriveOAuthError,
    OneDriveOAuthUnavailableError,
    OneDriveUnauthorizedError,
    kind_of,
    mime_of,
    normalize_item_id,
    normalize_scopes,
    parent_id_of,
    validate_item_name,
)

SECRET = "client-secret-value"
TOKEN = "access-token-value"
ITEM = "01ABCDEF2345GHIJKL"
CDN = "https://download.example.net/blob?sig=abc"

Handler = Callable[[httpx.Request], httpx.Response]


def graph(handler: Handler) -> tuple[HttpOneDriveApi, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    return HttpOneDriveApi(TOKEN, transport=httpx.MockTransport(record)), seen


def always(status: int, **kwargs: Any) -> Handler:
    return lambda request: httpx.Response(status, **kwargs)


def api_error(call: Callable[[], Any]) -> OneDriveApiError:
    with pytest.raises(OneDriveApiError) as raised:
        call()
    return raised.value


# ---- the token endpoint ----------------------------------------------------------------


def oauth() -> OneDriveOAuth:
    return OneDriveOAuth("client-id", SECRET, "https://drive-test.example.com/onedrive/callback")


def microsoft_answers(monkeypatch: pytest.MonkeyPatch, reply: Any) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    def post(url: str, **kwargs: Any) -> httpx.Response:
        sent.append({"url": url, **kwargs})
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(onedrive_client.httpx, "post", post)
    return sent


def test_the_consent_url_asks_for_the_scopes_named_and_lets_the_person_pick_the_account() -> None:
    params = parse_qs(urlparse(oauth().authorization_url("state-1", READ_SCOPES)).query)
    assert params["scope"] == [" ".join(READ_SCOPES)] and params["state"] == ["state-1"]
    assert params["response_type"] == ["code"] and params["prompt"] == ["select_account"]
    assert SECRET not in oauth().authorization_url("state-1")


def test_a_code_microsoft_accepts_becomes_tokens_that_expire_a_minute_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(onedrive_client.time, "time", lambda: 1000.0)
    body = {
        "access_token": "at",
        "refresh_token": "rt",
        "expires_in": 3600,
        "scope": "Files.Read User.Read",
    }
    sent = microsoft_answers(monkeypatch, httpx.Response(200, json=body))
    tokens = oauth().exchange_code("the-code", READ_SCOPES)
    assert (tokens.access_token, tokens.refresh_token) == ("at", "rt")
    assert tokens.expires_at == 1000.0 + 3600 - 60
    assert tokens.scopes == ("Files.Read", "User.Read")
    assert sent[0]["data"]["grant_type"] == "authorization_code"
    assert sent[0]["data"]["code"] == "the-code" and sent[0]["data"]["scope"] == " ".join(
        READ_SCOPES
    )
    # A refresh that returns no new refresh token, no lifetime and no scope list.
    sent = microsoft_answers(
        monkeypatch, httpx.Response(200, json={"access_token": "at2", "refresh_token": ""})
    )
    tokens = oauth().refresh("rt")
    assert (tokens.access_token, tokens.refresh_token, tokens.scopes) == ("at2", None, ())
    assert tokens.expires_at == 1000.0 + 3600 - 60
    assert sent[0]["data"]["grant_type"] == "refresh_token"
    assert sent[0]["data"]["refresh_token"] == "rt" and sent[0]["data"]["scope"] == " ".join(SCOPES)
    # A lifetime shorter than the margin never yields a token that is already expired.
    microsoft_answers(
        monkeypatch, httpx.Response(200, json={"access_token": "at3", "expires_in": 5})
    )
    assert oauth().refresh("rt").expires_at == 1000.0


@pytest.mark.parametrize(
    ("reply", "unavailable", "said"),
    [
        (httpx.ConnectError(f"refused; secret {SECRET}"), True, "could not reach Microsoft"),
        (httpx.Response(503, text="down"), True, "not answering"),
        (httpx.Response(429, text="slow down"), True, "not answering"),
        (httpx.Response(400, json={"error": "invalid_grant"}), False, "rejected"),
        (httpx.Response(401, json={"error": "invalid_client"}), False, "rejected"),
        (httpx.Response(200, text="<html>"), False, "unexpected response"),
        (httpx.Response(200, json=["a list"]), False, "unexpected response"),
        (httpx.Response(200, json={"refresh_token": "rt"}), False, "unexpected response"),
        (httpx.Response(200, json={"access_token": ""}), False, "unexpected response"),
        (httpx.Response(200, json={"access_token": 5}), False, "unexpected response"),
        (
            httpx.Response(200, json={"access_token": "at", "expires_in": "soon"}),
            False,
            "unexpected",
        ),
    ],
)
def test_a_token_call_microsoft_does_not_honour_yields_no_tokens(
    monkeypatch: pytest.MonkeyPatch, reply: Any, unavailable: bool, said: str
) -> None:
    """ "Try again later" and "this connection is no good" are told apart: only the second
    may end a stored connection."""
    microsoft_answers(monkeypatch, reply)
    for call in (lambda: oauth().exchange_code("code"), lambda: oauth().refresh("rt")):
        with pytest.raises(OneDriveOAuthError, match=said) as raised:
            call()
        assert isinstance(raised.value, OneDriveOAuthUnavailableError) is unavailable
        assert SECRET not in str(raised.value) and raised.value.__cause__ is None


# ---- Graph reads -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (404, OneDriveNotFoundError),
        (401, OneDriveUnauthorizedError),
        (403, OneDriveForbiddenError),
        (500, OneDriveApiError),
        (429, OneDriveApiError),
    ],
)
def test_graph_errors_keep_their_status_and_code_whatever_the_body_is(
    status: int, kind: type[OneDriveApiError]
) -> None:
    api, _ = graph(always(status, json={"error": {"code": "someCode", "message": "detail"}}))
    error = api_error(lambda: api.get_item(ITEM))
    assert type(error) is kind and (error.status, error.code) == (status, "someCode")
    for body in ({"text": "<html>"}, {"json": ["list"]}, {"json": {"error": "text"}}, {"json": {}}):
        api, _ = graph(always(status, **body))
        error = api_error(lambda api=api: api.children(ITEM))
        assert type(error) is kind and (error.status, error.code) == (status, "")


@pytest.mark.parametrize("body", [{"text": "<html>"}, {"json": ["a", "list"]}, {"json": "text"}])
def test_a_200_that_is_not_a_json_object_is_an_error_not_an_item(body: dict[str, Any]) -> None:
    api, _ = graph(always(200, **body))
    assert api_error(lambda: api.get_item(ITEM)).code == "bad_response"
    assert api_error(lambda: api.rename(ITEM, "new.txt", None)).code == "bad_response"


def test_graph_being_unreachable_is_reported_without_the_transport_error() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"connection refused carrying {TOKEN}")

    api, _ = graph(down)
    for call in (
        lambda: api.get_item(ITEM),
        lambda: api.create_folder(ITEM, "New"),
        lambda: api.download(ITEM, 100),
    ):
        error = api_error(call)
        assert (error.status, error.code) == (0, "unreachable")
        assert TOKEN not in str(error) and error.__cause__ is None


def test_the_next_page_link_is_followed_only_back_to_graph() -> None:
    api, seen = graph(always(200, json={"value": []}))
    for elsewhere in (
        "https://evil.example/v1.0/me/drive/root/children",
        GRAPH + ".evil.example/me/drive",
        GRAPH.replace("https://", "http://") + "/me/drive/root/children",
        "/me/drive/root/children",
    ):
        assert (
            api_error(lambda cursor=elsewhere: api.children(None, cursor=cursor)).code
            == "bad_next_link"
        )
        assert (
            api_error(lambda cursor=elsewhere: api.search("plan", cursor=cursor)).code
            == "bad_next_link"
        )
    assert seen == []  # the token went nowhere
    api.children(ITEM, cursor=GRAPH + "/me/drive/items/x/children?$skiptoken=abc")
    assert str(seen[0].url).startswith(GRAPH + "/") and "skiptoken=abc" in str(seen[0].url)
    assert seen[0].headers["authorization"] == f"Bearer {TOKEN}"


def test_listing_and_search_ask_for_the_place_named_and_a_query_cannot_change_the_path() -> None:
    api, seen = graph(always(200, json={"value": []}))
    api.children(None)
    api.children(ITEM)
    api.search("it's/../../users('x')#?", folder_id=ITEM)
    api.search("plan")
    paths = [request.url.raw_path.decode() for request in seen]
    assert paths[0].startswith("/v1.0/me/drive/root/children?")
    assert paths[1].startswith(f"/v1.0/me/drive/items/{ITEM}/children?")
    assert paths[2].startswith(f"/v1.0/me/drive/items/{ITEM}/search(q='it%27%27s%2F..%2F..%2Fusers")
    assert "#" not in paths[2] and paths[2].count("?") == 1
    assert paths[3].startswith("/v1.0/me/drive/root/search(q='plan')")


def test_the_account_is_named_by_address_when_graph_gives_one_and_by_owner_otherwise() -> None:
    drive = {
        "id": "drive-1",
        "driveType": "personal",
        "owner": {"user": {"displayName": "Pat Doe"}},
    }

    def with_me(me: httpx.Response) -> Handler:
        return lambda request: (
            httpx.Response(200, json=drive) if request.url.path.endswith("/me/drive") else me
        )

    api, _ = graph(
        with_me(httpx.Response(200, json={"mail": "pat@example.com", "displayName": "Pat"}))
    )
    account = api.account()
    assert (account.drive_id, account.drive_type, account.name) == (
        "drive-1",
        "personal",
        "pat@example.com",
    )
    api, _ = graph(with_me(httpx.Response(200, json={"userPrincipalName": "pat@upn.example"})))
    assert api.account().name == "pat@upn.example"
    api, _ = graph(with_me(httpx.Response(200, json={"displayName": "Pat"})))
    assert api.account().name == "Pat"
    api, _ = graph(with_me(httpx.Response(403, json={})))  # /me refused: the drive's owner
    assert api.account().name == "Pat Doe"
    api, _ = graph(always(200, json={}))
    account = api.account()
    assert (account.drive_id, account.drive_type, account.name) == ("", "", "")
    api, _ = graph(always(401, json={}))
    with pytest.raises(OneDriveUnauthorizedError):
        api.account()
    api.close()


# ---- Graph writes ----------------------------------------------------------------------


def test_writes_never_overwrite_by_name_and_carry_the_version_that_was_checked() -> None:
    api, seen = graph(always(201, json={"id": "new"}))
    assert api.create_folder(ITEM, "Reports")["id"] == "new"
    assert api.upload_new(ITEM, "a b&c=d.txt", b"data")["id"] == "new"
    api.replace_content(ITEM, b"new bytes", '"etag-1"')
    api.rename(ITEM, "renamed.txt", '"etag-2"')
    api.rename(ITEM, "renamed.txt", None)
    folder, upload, replace, rename, unconditional = seen
    assert b'"@microsoft.graph.conflictBehavior":"fail"' in folder.content.replace(b" ", b"")
    assert upload.method == "PUT" and upload.content == b"data"
    raw = upload.url.raw_path.decode()
    assert raw.startswith(f"/v1.0/me/drive/items/{ITEM}:/a%20b%26c%3Dd.txt:/content?")
    assert raw.endswith("@microsoft.graph.conflictBehavior=fail")
    assert upload.headers["content-type"] == "application/octet-stream"
    assert replace.headers["if-match"] == '"etag-1"' and replace.content == b"new bytes"
    assert rename.method == "PATCH" and rename.headers["if-match"] == '"etag-2"'
    assert "if-match" not in unconditional.headers


@pytest.mark.parametrize("name", ["../escape.txt", "a/b.txt", "100%.txt", "", "con", "x" * 300, 5])
def test_an_upload_under_a_name_onedrive_would_reinterpret_is_never_sent(name: Any) -> None:
    api, seen = graph(always(201, json={"id": "new"}))
    with pytest.raises(ValueError):
        api.upload_new(ITEM, name, b"data")
    assert seen == []


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (409, OneDriveApiError),
        (412, OneDriveApiError),
        (403, OneDriveForbiddenError),
        (404, OneDriveNotFoundError),
    ],
)
def test_a_refused_write_is_an_error_with_graphs_status(status: int, kind: type[Exception]) -> None:
    api, _ = graph(always(status, json={"error": {"code": "nameAlreadyExists"}}))
    error = api_error(lambda: api.upload_new(ITEM, "a.txt", b"data"))
    assert type(error) is kind and (error.status, error.code) == (status, "nameAlreadyExists")


def test_a_write_does_not_follow_a_redirect_with_the_token() -> None:
    api, seen = graph(always(307, headers={"location": "https://evil.example/steal"}))
    assert api_error(lambda: api.replace_content(ITEM, b"data", None)).status == 307
    assert [request.url.host for request in seen] == ["graph.microsoft.com"]


# ---- downloads -------------------------------------------------------------------------


def serving(**routes: httpx.Response) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        return routes.get(request.url.host.replace(".", "_").replace("-", "_"), httpx.Response(404))

    return handler


def test_a_download_follows_graphs_redirect_without_the_token_and_is_cut_at_the_limit() -> None:
    api, seen = graph(
        serving(
            graph_microsoft_com=httpx.Response(302, headers={"location": CDN}),
            download_example_net=httpx.Response(200, content=b"0123456789" * 100),
        )
    )
    assert api.download(ITEM, 25) == b"0123456789012345678901234"
    assert api.download(ITEM, 5000) == b"0123456789" * 100
    to_graph, to_cdn = seen[0], seen[1]
    assert to_graph.headers["authorization"] == f"Bearer {TOKEN}"
    assert to_cdn.url.host == "download.example.net" and "authorization" not in to_cdn.headers


def ranged(answer: httpx.Response) -> tuple[HttpOneDriveApi, list[httpx.Request]]:
    return graph(
        serving(
            graph_microsoft_com=httpx.Response(302, headers={"location": CDN}),
            download_example_net=answer,
        )
    )


def test_a_later_part_of_a_download_asks_for_its_range() -> None:
    headers = {"content-range": "bytes 10-99/100"}
    api, seen = ranged(httpx.Response(206, headers=headers, content=b"abcdef"))
    assert api.download(ITEM, 4, start=10) == b"abcd"
    assert "range" not in seen[0].headers and seen[1].headers["range"] == "bytes=10-"


def test_a_part_past_the_end_is_empty_and_a_wrong_range_is_refused() -> None:
    api, _ = ranged(httpx.Response(416))
    assert api.download(ITEM, 4, start=10) == b""
    headers = {"content-range": "bytes 0-99/100"}
    api, _ = ranged(httpx.Response(206, headers=headers, content=b"abcdef"))
    assert api_error(lambda: api.download(ITEM, 4, start=10)).code == "wrong_range"


def test_a_host_that_ignores_the_range_still_gives_the_right_part(monkeypatch) -> None:
    api, _ = ranged(httpx.Response(200, content=b"0123456789"))
    assert api.download(ITEM, 3, start=4) == b"456"
    assert api.download(ITEM, 3, start=40) == b""
    # It reads and drops only so much to get there.
    monkeypatch.setattr("scoped_drive_mcp.onedrive.client.MAX_SKIP", 3)
    assert api_error(lambda: api.download(ITEM, 3, start=4)).code == "no_ranges"


def test_a_download_graph_serves_itself_is_cut_at_the_limit_too() -> None:
    api, _ = graph(always(200, content=b"x" * 1000))
    assert api.download(ITEM, 10) == b"x" * 10
    assert api.download(ITEM, 0) == b""


@pytest.mark.parametrize(
    "location",
    [
        "http://download.example.net/blob",
        "",
        "/relative/path",
        "file:///etc/passwd",
        "ftp://x.example/a",
    ],
)
def test_a_download_address_that_is_not_https_is_never_fetched(location: str) -> None:
    headers = {"location": location} if location else {}
    api, seen = graph(always(302, headers=headers))
    assert api_error(lambda: api.download(ITEM, 100)).code == "bad_download_url"
    assert len(seen) == 1


def test_a_download_that_hops_to_plain_http_or_never_stops_hopping_is_refused() -> None:
    def downgrade(request: httpx.Request) -> httpx.Response:
        if request.url.host == "graph.microsoft.com":
            return httpx.Response(302, headers={"location": CDN})
        if request.url.scheme == "https":
            return httpx.Response(302, headers={"location": "http://download.example.net/plain"})
        return httpx.Response(200, content=b"served over plain http")

    api, seen = graph(downgrade)
    assert api_error(lambda: api.download(ITEM, 100)).code == "bad_download_url"
    assert all(request.url.scheme == "https" for request in seen)

    def forever(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": CDN})

    api, seen = graph(forever)
    assert api_error(lambda: api.download(ITEM, 100)).code == "too_many_redirects"
    assert len(seen) <= onedrive_client.MAX_DOWNLOAD_REDIRECTS + 3


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (404, OneDriveNotFoundError),
        (403, OneDriveForbiddenError),
        (401, OneDriveUnauthorizedError),
        (500, OneDriveApiError),
    ],
)
def test_a_download_graph_refuses_is_that_refusal(status: int, kind: type[Exception]) -> None:
    api, _ = graph(always(status, json={"error": {"code": "itemNotFound"}}))
    error = api_error(lambda: api.download(ITEM, 100))
    assert type(error) is kind and error.code == "itemNotFound"


def test_a_download_address_that_fails_gives_no_bytes() -> None:
    api, _ = graph(
        serving(
            graph_microsoft_com=httpx.Response(302, headers={"location": CDN}),
            download_example_net=httpx.Response(403, content=b"<Error>expired signature</Error>"),
        )
    )
    error = api_error(lambda: api.download(ITEM, 100))
    assert (error.status, error.code) == (403, "download_failed")


# ---- names, ids, scopes and item shapes ------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [5, None, "", "   ", "x" * 300, "a/b", "a\\b", "a:b", "what?", "50%", "a#b", "tab\tname",
     "trailing.", "~$lock.docx", "my_vti_folder", "CON", "nul.txt", "Com1", ".lock", "desktop.ini"],
)  # fmt: skip
def test_names_onedrive_would_refuse_or_reinterpret_are_refused_here(name: Any) -> None:
    with pytest.raises(ValueError) as raised:
        validate_item_name(name, "new_name")
    assert str(raised.value).startswith("new_name ")


@pytest.mark.parametrize(
    "name",
    [
        "invoice\u202efdp.exe",  # right-to-left override: shows as invoiceexe.pdf
        "a\u2066b\u2069",  # isolates
        "a\u200bb",  # zero-width space
        "a\ufeffb",  # zero-width no-break space
        "a\u00adb",  # soft hyphen
        "reports\u2215q3.docx",  # division slash
        "reports\uff0fq3.docx",  # fullwidth solidus
        "reports\u2044q3.docx",  # fraction slash
        "reports\uff3cq3.docx",  # fullwidth reverse solidus
    ],
)
def test_names_that_would_mislead_the_person_are_refused(name: str) -> None:
    with pytest.raises(ValueError, match="invisible formatting"):
        validate_item_name(name, "name")


def test_joiners_in_emoji_and_scripts_are_kept() -> None:
    assert (
        validate_item_name("\U0001f469\u200d\U0001f4bb notes") == "\U0001f469\u200d\U0001f4bb notes"
    )
    assert validate_item_name("\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645.txt")
    assert validate_item_name("Résumé – 2026.pdf") == "Résumé – 2026.pdf"


def test_an_ordinary_name_is_accepted_trimmed() -> None:
    assert validate_item_name("  Q3 report (final).docx ") == "Q3 report (final).docx"
    assert validate_item_name("console.log") == "console.log"


@pytest.mark.parametrize("raw", [None, 5, "", "a/b", "../x", "id with space", "x" * 500, "a?b"])
def test_what_is_not_shaped_like_an_item_id_is_not_one(raw: Any) -> None:
    assert normalize_item_id(raw) is None


def test_scopes_are_compared_without_case_or_graphs_prefix() -> None:
    granted = [
        "https://graph.microsoft.com/Files.Read",
        "USER.READ",
        "  ",
        "https://graph.microsoft.com/",
    ]
    assert normalize_scopes(granted) == {"files.read", "user.read"}
    assert onedrive_client.scopes_can_write(granted) is False
    assert onedrive_client.scopes_can_write(["Files.ReadWrite"]) is True


def test_what_kind_of_thing_an_item_is_comes_from_its_shape_not_its_name() -> None:
    assert (kind_of({"folder": {}}), mime_of({"folder": {}})) == ("folder", "onedrive/folder")
    notebook = {"package": {"type": "oneNote"}, "name": "notes.txt"}
    assert (kind_of(notebook), mime_of(notebook)) == ("package", "onedrive/package")
    assert kind_of({"folder": "yes", "package": None}) == "file"
    assert mime_of({"file": {"mimeType": "text/plain"}}) == "text/plain"
    assert mime_of({"file": "text/plain"}) == mime_of({}) != "text/plain"
    assert parent_id_of({"parentReference": {"id": "P1"}}) == "P1"
    for item in (
        {},
        {"parentReference": "P1"},
        {"parentReference": {"id": ""}},
        {"parentReference": {"id": 5}},
    ):
        assert parent_id_of(item) is None

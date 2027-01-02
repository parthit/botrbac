"""Google's file picker as a full page (POST /picker/redirect, back through /auth/callback).

The in-page picker cannot load where the browser blocks Google's cookies inside a frame:
every iPhone and iPad browser, and Safari by default. The full page needs none.
"""

import html
import re
from urllib.parse import parse_qs, urlparse

import pytest

from botrbac_server.oauth import GoogleOAuthClient
from botrbac_server.pages.common import REQUEST_OVER
from tests.conftest import OWNER_EMAIL
from tests.dash import client, csrf, login, mcp_call, start_oauth
from tests.test_ui_and_limits import with_picker

DRIVE_FILE = "https://www.googleapis.com/auth/drive.file"


@pytest.fixture
def c(p2_app):
    return client(p2_app)


@pytest.fixture
def owner_c(c):
    assert login(c).status_code == 303
    return c


def start_pick(c, **form) -> str:
    return start_oauth(c, "/picker/redirect", csrf=csrf(c, "/connections"), **form)


def allowed(c) -> str:
    return c.get("/files?tab=allowed").text


def test_picker_url_is_googles_redirect_picker() -> None:
    oauth = GoogleOAuthClient("id", "secret", "https://app.example/auth/callback")
    query = parse_qs(urlparse(oauth.picker_url("state-token", "me@example.com")).query)
    # Google allows only drive.file here, on its own.
    assert query["scope"] == [DRIVE_FILE]
    assert query["trigger_onepick"] == ["true"]
    assert query["prompt"] == ["consent"]
    assert query["allow_multiple"] == ["true"]
    assert query["allow_folder_selection"] == ["true"]
    assert query["redirect_uri"] == ["https://app.example/auth/callback"]
    assert query["login_hint"] == ["me@example.com"]
    # No new refresh token: the server keeps the one from Connect.
    assert query["access_type"] == ["online"]
    assert query["include_granted_scopes"] == ["false"]


def test_picked_items_are_allowed_and_no_token_is_revoked(owner_c, oauth) -> None:
    state = start_pick(owner_c, next="/files?tab=allowed")
    assert oauth.hints[-1] == OWNER_EMAIL
    assert oauth.requested[-1] == ((DRIVE_FILE,), False)
    back = owner_c.get(
        "/auth/callback",
        params={"code": "owner-code", "state": state, "picked_file_ids": "proj,proj-notes"},
    )
    assert back.status_code == 303
    assert back.headers["location"] == "/files?tab=allowed"
    page = allowed(owner_c)
    assert "Allowed 2 items for your assistants." in page
    assert mcp_call(owner_c, "get_metadata", file_id="proj-notes").get("isError") is not True
    assert oauth.revoked == []


def test_one_picked_item_is_named(owner_c) -> None:
    state = start_pick(owner_c)
    back = owner_c.get(
        "/auth/callback", params={"code": "owner-code", "state": state, "picked_file_ids": "proj"}
    )
    assert back.headers["location"] == "/files?folder=proj#folder"
    assert "Allowed “" in owner_c.get("/files").text


def test_one_picked_folder_opens_that_folder(owner_c) -> None:
    """Google leaves the files already in a picked folder closed: the folder's own page says so."""
    state = start_pick(owner_c, next="/files?tab=allowed")
    back = owner_c.get(
        "/auth/callback", params={"code": "owner-code", "state": state, "picked_file_ids": "proj"}
    )
    assert back.headers["location"] == "/files?folder=proj#folder"
    assert "Allowed “" in owner_c.get("/files?folder=proj").text


def test_one_picked_file_returns_to_the_page(owner_c) -> None:
    state = start_pick(owner_c, next="/files?tab=allowed")
    back = owner_c.get(
        "/auth/callback",
        params={"code": "owner-code", "state": state, "picked_file_ids": "proj-notes"},
    )
    assert back.headers["location"] == "/files?tab=allowed"


@pytest.mark.parametrize("page", ["/requests/{}", "/files"])
def test_one_folder_picked_for_a_request_returns_to_the_request(owner_c, page) -> None:
    denied = mcp_call(owner_c, "get_metadata", file_id="proj")
    request_id = denied["structuredContent"]["request_id"]
    # Again, once it is approved: nothing is added, and it lands on the same page.
    for said in ("Approved: ", REQUEST_OVER):
        state = start_pick(owner_c, next=page.format(request_id), request=request_id)
        back = owner_c.get(
            "/auth/callback",
            params={"code": "owner-code", "state": state, "picked_file_ids": "proj"},
        )
        assert back.headers["location"] == f"/requests/{request_id}"
        assert said in html.unescape(owner_c.get(back.headers["location"]).text)


def test_one_folder_picked_inside_another_opens_the_picked_one(owner_c) -> None:
    state = start_pick(owner_c, next="/files?folder=priv")
    back = owner_c.get(
        "/auth/callback", params={"code": "owner-code", "state": state, "picked_file_ids": "proj"}
    )
    assert back.headers["location"] == "/files?folder=proj#folder"


def test_a_pick_with_another_google_account_adds_nothing(owner_c, oauth) -> None:
    state = start_pick(owner_c)
    back = owner_c.get(
        "/auth/callback", params={"code": "eve-code", "state": state, "picked_file_ids": "proj"}
    )
    assert back.status_code == 303
    page = owner_c.get("/files").text
    assert "different Google account" in page
    assert mcp_call(owner_c, "get_metadata", file_id="proj").get("isError") is True
    # Revoking would end that other account's whole grant, so it is left alone.
    assert oauth.revoked == []


def test_an_item_the_connection_cannot_open_is_refused(owner_c, oauth) -> None:
    # Google did not say whose token it was: the grant check itself still decides.
    oauth.drive_account_unknown = True
    state = start_pick(owner_c)
    owner_c.get(
        "/auth/callback",
        params={"code": "eve-code", "state": state, "picked_file_ids": "no-such-item"},
    )
    assert "not found in your Drive" in owner_c.get("/files").text


def test_coming_back_with_nothing_picked_changes_nothing(owner_c) -> None:
    state = start_pick(owner_c)
    back = owner_c.get("/auth/callback", params={"code": "owner-code", "state": state})
    assert back.status_code == 303
    assert "Nothing came back from Google’s file picker" in owner_c.get("/files").text


def test_cancelling_the_picker_returns_to_the_page(owner_c) -> None:
    state = start_pick(owner_c, next="/files?tab=allowed")
    back = owner_c.get("/auth/callback", params={"error": "access_denied", "state": state})
    assert back.status_code == 303
    assert back.headers["location"] == "/files?tab=allowed"
    assert "nothing changed" in allowed(owner_c)


def test_ids_that_are_not_drive_items_are_refused(owner_c) -> None:
    state = start_pick(owner_c)
    owner_c.get(
        "/auth/callback",
        params={"code": "owner-code", "state": state, "picked_file_ids": "proj,../x"},
    )
    assert "not a Drive item" in owner_c.get("/files").text
    assert mcp_call(owner_c, "get_metadata", file_id="proj").get("isError") is True


def test_a_callback_cannot_be_replayed_or_forged(owner_c) -> None:
    state = start_pick(owner_c)
    params = {"code": "owner-code", "state": state, "picked_file_ids": "proj"}
    assert owner_c.get("/auth/callback", params=params).status_code == 303
    again = owner_c.get("/auth/callback", params=params)
    assert again.status_code == 400
    forged = owner_c.get("/auth/callback", params={**params, "state": "forged"})
    assert forged.status_code == 400


def test_the_picker_needs_a_csrf_token(owner_c) -> None:
    assert owner_c.post("/picker/redirect", data={"next": "/files"}).status_code == 403


def test_next_cannot_leave_the_site(owner_c) -> None:
    state = start_pick(owner_c, next="https://evil.example/")
    back = owner_c.get(
        "/auth/callback", params={"code": "owner-code", "state": state, "picked_file_ids": "proj"}
    )
    assert back.headers["location"].startswith("/")
    assert "evil.example" not in back.headers["location"]


def test_picking_for_a_request_approves_it(owner_c) -> None:
    denied = mcp_call(owner_c, "get_metadata", file_id="proj-notes")
    request_id = denied["structuredContent"]["request_id"]
    state = start_pick(owner_c, next=f"/requests/{request_id}", request=request_id)
    back = owner_c.get(
        "/auth/callback",
        params={"code": "owner-code", "state": state, "picked_file_ids": "proj-notes"},
    )
    assert back.headers["location"] == f"/requests/{request_id}"
    assert "Approved" in owner_c.get(f"/requests/{request_id}").text
    assert mcp_call(owner_c, "get_metadata", file_id="proj-notes").get("isError") is not True


def test_signed_out_callback_adds_nothing(p2_app) -> None:
    c = client(p2_app)
    login(c)
    state = start_pick(c)
    c.post("/logout", data={"csrf": csrf(c, "/connections")})
    # The session is gone; the callback must not act for anyone.
    back = c.get(
        "/auth/callback", params={"code": "owner-code", "state": state, "picked_file_ids": "proj"}
    )
    assert back.status_code == 400


def note(c, path: str = "/files") -> str:
    return re.search(r"<div[^>]*data-safari-note[^>]*>", c.get(path).text).group(0)


def test_an_unknown_account_still_allows_what_the_connection_opens(owner_c, oauth) -> None:
    # Google did not name the account; the grant check is the backstop and passes here.
    oauth.drive_account_unknown = True
    state = start_pick(owner_c)
    owner_c.get(
        "/auth/callback", params={"code": "owner-code", "state": state, "picked_file_ids": "proj"}
    )
    assert "Allowed “" in owner_c.get("/files").text
    assert mcp_call(owner_c, "get_metadata", file_id="proj").get("isError") is not True


def test_the_account_check_ignores_case(owner_c, oauth) -> None:
    oauth.accounts["owner-upper"] = (OWNER_EMAIL.upper(), True)
    state = start_pick(owner_c)
    owner_c.get(
        "/auth/callback", params={"code": "owner-upper", "state": state, "picked_file_ids": "proj"}
    )
    page = owner_c.get("/files").text
    assert "different Google account" not in page
    assert mcp_call(owner_c, "get_metadata", file_id="proj").get("isError") is not True


def test_a_request_is_approved_with_the_first_item_that_was_allowed(owner_c) -> None:
    denied = mcp_call(owner_c, "get_metadata", file_id="proj-notes")
    request_id = denied["structuredContent"]["request_id"]
    state = start_pick(owner_c, next=f"/requests/{request_id}", request=request_id)
    back = owner_c.get(
        "/auth/callback",
        params={
            "code": "owner-code",
            "state": state,
            "picked_file_ids": "no-such-item,proj-notes",
        },
    )
    assert back.headers["location"] == f"/requests/{request_id}"
    page = owner_c.get(f"/requests/{request_id}").text
    assert "Approved" in page
    assert "not found in your Drive" in page
    assert mcp_call(owner_c, "get_metadata", file_id="proj-notes").get("isError") is not True


def test_nothing_allowed_means_the_request_is_left_alone(owner_c) -> None:
    denied = mcp_call(owner_c, "get_metadata", file_id="proj-notes")
    request_id = denied["structuredContent"]["request_id"]
    state = start_pick(owner_c, request=request_id)
    back = owner_c.get(
        "/auth/callback",
        params={"code": "owner-code", "state": state, "picked_file_ids": "no-such-item"},
    )
    assert back.headers["location"] == "/files"
    assert "Approved" not in owner_c.get(f"/requests/{request_id}").text


def test_cancelling_while_signed_out_acts_for_no_one(p2_app) -> None:
    c = client(p2_app)
    login(c)
    state = start_pick(c)
    c.post("/logout", data={"csrf": csrf(c, "/connections")})
    back = c.get("/auth/callback", params={"error": "access_denied", "state": state})
    assert back.status_code == 400
    assert "Sign-in cancelled" in back.text


@with_picker
def test_cancelling_does_not_turn_off_the_full_page(owner_c) -> None:
    state = start_pick(owner_c)
    owner_c.get("/auth/callback", params={"error": "access_denied", "state": state})
    assert "data-fullpage-failed" not in note(owner_c)


@with_picker
def test_google_refusing_the_full_page_switches_to_the_in_page_picker(owner_c) -> None:
    # Google may reject trigger_onepick for a Web application client.
    assert "data-fullpage-failed" not in note(owner_c)
    state = start_pick(owner_c, next="/files?tab=allowed")
    back = owner_c.get("/auth/callback", params={"error": "invalid_request", "state": state})
    assert back.headers["location"] == "/files?tab=allowed"
    page = allowed(owner_c)
    assert "wouldn’t open its file picker as a full page" in page
    assert "data-fullpage-failed" in note(owner_c)


@with_picker
def test_google_skipping_the_picker_switches_to_the_in_page_picker(owner_c) -> None:
    # A code without picked_file_ids: Google ignored trigger_onepick.
    state = start_pick(owner_c)
    owner_c.get("/auth/callback", params={"code": "owner-code", "state": state})
    assert "data-fullpage-failed" in note(owner_c)
    # A pick that works turns the full page back on.
    state = start_pick(owner_c)
    owner_c.get(
        "/auth/callback", params={"code": "owner-code", "state": state, "picked_file_ids": "proj"}
    )
    assert "data-fullpage-failed" not in note(owner_c)


def test_disconnecting_while_on_googles_page_sends_to_connect(owner_c) -> None:
    state = start_pick(owner_c, next="/files?tab=allowed")
    r = owner_c.post(
        "/connect/google_drive/disconnect", data={"csrf": csrf(owner_c, "/connections")}
    )
    assert r.status_code == 303
    back = owner_c.get(
        "/auth/callback", params={"code": "owner-code", "state": state, "picked_file_ids": "proj"}
    )
    assert back.status_code == 303
    assert back.headers["location"].startswith("/connect?")

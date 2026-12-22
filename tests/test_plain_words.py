"""Sentences on the dashboard that must match what the server does, and markup that must
never be shown as text."""

import html
import re

import pytest

from scoped_drive_mcp.pages.common import for_owner
from scoped_drive_mcp.policy import PayloadToolError
from scoped_drive_mcp.rendering import _env, started_text
from tests.dash import client, login, post
from tests.test_mcp_oauth import GROK, auth_params, register

NOW = "2026-12-21T12:00:00Z"


@pytest.fixture
def owner_c(p2_app):
    c = client(p2_app)
    login(c)
    return c


def test_allowing_an_assistant_says_when_there_is_nothing_to_open(owner_c) -> None:
    created = register(owner_c, GROK, name="Grok Bot")
    _verifier, params = auth_params(created.json()["client_id"], GROK)
    assert 'id="consent-empty"' in owner_c.get("/oauth/authorize", params=params).text
    post(owner_c, "/grant", file_id="proj")
    assert 'id="consent-empty"' not in owner_c.get("/oauth/authorize", params=params).text


def test_how_a_pairing_began_is_markup_with_a_name_that_cannot_add_any() -> None:
    by = {"how": "dashboard", "at": NOW}
    assert str(started_text(by)).startswith("Started by you on the dashboard, <time")
    hostile = {"how": "assistant", "label": "<img src=x onerror=alert(1)>", "at": NOW}
    text = str(started_text(hostile))
    assert "<time" in text and "<img" not in text


def test_an_invite_shows_its_time_and_no_raw_html(owner_c) -> None:
    post(owner_c, "/bridge/invite")
    page = owner_c.get("/sharing?tab=people").text
    assert "Started by you on the dashboard" in page
    assert "&lt;time" not in page


def test_an_item_on_a_file_list_still_says_who_else_reaches_it(owner_c) -> None:
    post(owner_c, "/grant", file_id="proj")
    post(owner_c, "/roles/save", name="Planning", level="viewer", item="proj", new="1")
    page = owner_c.get("/files?tab=allowed").text
    cell = re.search(r"data-audience>(.*?)</td>", page, re.S).group(1)
    assert "Planning" in cell
    lead = page.split('id="audience-lead"')[1].split("</p>")[0]
    assert "Assistants can use everything here, unless you connected them through a" in lead


def test_a_reconnect_message_speaks_to_its_reader() -> None:
    said = "X no longer accepts this connection. Ask your human to choose Connect X again."
    exc = PayloadToolError({"error": "twitter_reconnect", "message": said})
    assert for_owner(exc, "") == ("X no longer accepts this connection. Choose Connect X again.")


def test_the_way_back_to_a_waiting_connection(owner_c) -> None:
    created = register(owner_c, GROK, name="Grok Bot")
    _verifier, params = auth_params(created.json()["client_id"], GROK)
    assert "unfinished-connection" not in owner_c.get("/files").text
    owner_c.get("/oauth/authorize", params=params)
    waiting = owner_c.get("/files").text
    assert "is waiting to connect" in waiting and "Allow a file or folder first" in waiting
    post(owner_c, "/grant", file_id="proj")
    banner = owner_c.get("/files").text.split('id="unfinished-connection"')[1].split("</div>")[0]
    back = html.unescape(re.search(r'href="([^"]+)"', banner).group(1))
    page = owner_c.get(back)
    assert page.status_code == 200 and "consent-empty" not in page.text
    assert params["state"] in back and "consent_id" not in back
    # Something is allowed now, so an ordinary approval page leaves no banner behind.
    assert "unfinished-connection" not in owner_c.get("/files").text


def test_a_service_that_opens_the_whole_account_says_so_while_connected() -> None:
    from scoped_drive_mcp.connections import CONNECTIONS

    assert {k for k, c in CONNECTIONS.items() if c.whole} == {"onedrive", "twitter", "gmail"}


def test_the_menu_calls_the_extras_optional_and_marks_them(owner_c) -> None:
    menu = owner_c.get("/overview").text.split('class="nav-more-menu"')[1].split("</details>")[0]
    assert "Optional." in menu and "Beta" in menu and "Experimental" in menu


def test_sign_in_mentions_terminal_only_on_the_way_there(p2_app) -> None:
    c = client(p2_app)
    said = "Each computer you add to Terminal"
    assert said not in c.get("/login").text
    assert said in c.get("/login?next=/device").text


def test_approving_says_it_is_for_every_assistant_before_the_button() -> None:
    env = _env.loader
    assert env is not None
    inbox = env.get_source(_env, "inbox.html")[0]
    assert inbox.index("every assistant you connected") < inbox.index("quick_decide(r, chosen.who")
    decide = env.get_source(_env, "_request.html")[0]
    assert "for all your assistants, asked for by" in decide


def test_refusals_have_a_heading_of_their_own(p2_app, owner_c) -> None:
    page = owner_c.get("/oauth/authorize?client_id=x&redirect_uri=https://evil.example/cb")
    assert page.status_code == 400 and "Something went wrong" not in page.text
    assert "Folder not found" in owner_c.get("/files?folder=nosuchfolder000").text


def test_the_site_says_it_is_new_and_unaudited(p2_app) -> None:
    c = client(p2_app)
    for path in ("/login", "/docs/security"):
        assert "no outside security audit" in " ".join(c.get(path).text.split()), path

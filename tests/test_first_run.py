"""What a new person sees on the dashboard: Drive first, extras folded, nothing at zero, and
words on each button and dialog that say what happens."""

import html
import re

import pytest

from tests.dash import client, connect_drive, login, mcp_call, post, sign_in
from tests.test_mcp_oauth import GROK, auth_params, connect, register


@pytest.fixture
def new_c(p2_app):
    """Signed in, nothing connected."""
    c = client(p2_app)
    sign_in(c)
    return c


@pytest.fixture
def owner_c(p2_app):
    c = client(p2_app)
    assert login(c).status_code == 303
    return c


def _form(page: str, action: str) -> str:
    return page.split(f'action="{action}"', 1)[1].split("</form>", 1)[0]


def test_overview_goes_straight_to_google(new_c) -> None:
    page = new_c.get("/overview").text
    form = _form(page, "/connect/google_drive")
    assert 'name="csrf"' in form and 'name="next" value="/files"' in form
    # What Google will ask for is said before the button, as its policy asks.
    assert page.index("See, edit, create, and delete") < page.index("Connect Google Drive</button>")
    # Without the token nothing starts, as on /connect.
    refused = new_c.post("/connect/google_drive", data={"next": "/files"})
    assert refused.status_code == 403
    r = post(new_c, "/connect/google_drive", next="/files")
    assert r.status_code == 303 and r.headers["location"].startswith("https://accounts.google.com/")


def test_a_new_account_has_no_tiles_at_zero(new_c) -> None:
    assert 'class="stat-label"' not in new_c.get("/overview").text
    assert connect_drive(new_c).status_code == 303
    assert 'class="stat-label"' not in new_c.get("/overview").text
    post(new_c, "/grant", file_id="proj")
    assert 'class="stat-label"' in new_c.get("/overview").text


def test_disconnecting_drive_says_what_happens_to_the_list_and_it_does(owner_c) -> None:
    post(owner_c, "/grant", file_id="proj")
    page = html.unescape(owner_c.get("/connections").text)
    asked = re.search(r'data-confirm="(Disconnect Google Drive\?[^"]*)"', page)
    assert asked and "Your Allowed list is kept and applies again" in asked[1]
    post(owner_c, "/connect/google_drive/disconnect")
    assert connect_drive(owner_c).status_code == 303
    assert "Project" in owner_c.get("/files?tab=allowed").text


def test_one_click_approve_says_who_gets_the_item(owner_c) -> None:
    mcp_call(owner_c, "read_file", file_id="priv-secret")
    page = html.unescape(owner_c.get("/requests").text)
    asked = re.search(r'/approve" data-confirm="([^"]*)"', page)
    assert asked and "every assistant you connected can use" in asked[1]
    assert "One limited to a file list sees it only once you add" in re.sub(r"\s+", " ", page)


def test_both_kinds_of_pairing_name_the_other(owner_c) -> None:
    people = owner_c.get("/sharing").text.split('id="pair-own"', 1)[1].split("</section>")[0]
    assert 'href="/activity?tab=mailbox#pairs"' in people
    own = owner_c.get("/activity?tab=mailbox").text
    assert 'href="/sharing"' in own.split('id="pairs-people"', 1)[1].split("</p>")[0]
    assert 'id="pairs"' in own


def test_the_two_activity_pages_name_each_other(owner_c) -> None:
    assert 'href="/terminal/activity"' in owner_c.get("/activity").text.split("<main", 1)[1]
    terminal = owner_c.get("/terminal/activity").text.split("<main", 1)[1]
    assert "Agent activity" in terminal and 'href="/activity"' in terminal


def test_optional_parts_carry_their_maturity(owner_c) -> None:
    connect(owner_c)
    assistants = owner_c.get("/connections").text
    extras = assistants.split('class="extras" id="extras-', 1)[1].split("</details>", 1)[0]
    assert "Experimental" in extras and "Beta" in extras
    assert "Beta" in owner_c.get("/sharing").text.split("<h1", 1)[1][:400]
    client_id = register(owner_c, GROK).json()["client_id"]
    page = owner_c.get("/oauth/authorize", params=auth_params(client_id, GROK)[1]).text
    assert "Experimental" in page.split('id="consent-features"', 1)[1].split("</fieldset>")[0]


def test_an_unknown_sign_in_says_what_to_do(owner_c) -> None:
    r = owner_c.get("/oauth/authorize", params=auth_params("gone", GROK)[1])
    assert r.status_code == 400
    page = html.unescape(r.text)
    assert "This assistant needs to be added again" in page
    assert "remove the Bot RBAC connector and add it again" in page
    assert "Unknown client" not in page and 'href="/docs/connect"' in page

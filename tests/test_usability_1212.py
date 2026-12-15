"""Usability fixes from the 2026-12-12 review: Requests lives under the Inbox, one Save per
assistant card, Forget on Files, blocked Activity rows that point at their waiting request,
and the Mailbox switch starting off on the consent page."""

import re

import pytest

from tests.dash import client, login, post
from tests.test_dashboard_flows import _refused_read
from tests.test_launch_fixes import _grant_id
from tests.test_mcp_oauth import connect
from tests.test_multi_user import _app


@pytest.fixture
def owner(world, memstore, oauth):
    c = client(_app(world, memstore, oauth))
    assert login(c).status_code == 303
    return c


@pytest.fixture
def owner_c(p2_app):
    c = client(p2_app)
    assert login(c).status_code == 303
    return c


# ---- the menu: Requests is part of the Inbox -------------------------------------------------


def _menu(page: str) -> str:
    return re.search(r'<nav id="site-nav".*?</nav>', page, re.S).group(0)


def test_menu_has_no_requests_link_and_requests_marks_the_inbox(owner) -> None:
    menu = _menu(owner.get("/overview").text)
    assert 'href="/inbox"' in menu and 'href="/requests"' not in menu
    on_requests = _menu(owner.get("/requests").text)
    current = r'<a href="/inbox" class="on" aria-current="page">(?:<svg.*?</svg>\s*)?Inbox'
    assert re.search(current, on_requests, re.S)
    # The way back: Requests is a tab of the Inbox, next to its Unread and All tabs.
    page = owner.get("/requests").text
    assert "<h1>Inbox</h1>" in page and '<a href="/inbox">Unread</a>' in page


def test_requests_uses_the_same_words_as_the_inbox(owner) -> None:
    rid = _refused_read(owner, "loose-two")
    page = owner.get("/requests").text
    assert f'href="/requests/{rid}">More choices' in page
    assert ">Review<" not in page.split("<h2>Waiting for you</h2>")[1].split("<h2>")[0]
    inbox = owner.get(f"/inbox?item=request:{rid}").text
    assert "More choices" in inbox


# ---- Activity: a blocked file that is still being asked for ---------------------------------


def test_blocked_row_links_to_its_waiting_request(owner) -> None:
    rid = _refused_read(owner, "loose-two")
    page = owner.get("/activity").text
    assert f'href="/requests/{rid}"' in page
    assert "Approve or deny its request" in page
    # Once decided, the row goes back to pointing at Files.
    post(owner, f"/requests/{rid}/deny")
    page = owner.get("/activity").text
    assert f'href="/requests/{rid}"' not in page
    assert "Choose what is allowed" in page


def test_activity_filter_for_refusals_is_called_blocked(owner) -> None:
    _refused_read(owner, "loose-two")
    page = owner.get("/activity").text
    assert "Needs attention" not in page
    assert re.search(r">Blocked\s*<span", page)


# ---- Connections: one Save per assistant -------------------------------------------------------


def test_one_save_sets_the_role_and_the_switches(owner_c, p2_app) -> None:
    connect(owner_c)
    gid = _grant_id(p2_app)
    oauth = p2_app.state.dashboard.mcp_oauth
    page = owner_c.get("/connections").text
    card = page.split(f'id="app-{gid}"')[1].split("</article>")[0]
    # One form on the card carries the role and the switches (it saves on each change).
    assert card.count('action="/oauth/grants/features"') == 1
    assert 'name="feature_mailbox"' in card and "/oauth/grants/role" not in card
    r = post(
        owner_c,
        "/oauth/grants/features",
        grant_id=gid,
        role="editor",
        features_shown="mailbox,shared",
        feature_shared="on",
    )
    assert r.status_code == 303
    views = {g.id: g for g in oauth.list_grants("owner@example.com")}
    assert views[gid].role == "editor"
    features = oauth.features_of(gid)
    assert features["mailbox"] is False and features["shared"] is True


def test_role_alone_leaves_the_switches_as_they_were(owner_c, p2_app) -> None:
    connect(owner_c)
    gid = _grant_id(p2_app)
    oauth = p2_app.state.dashboard.mcp_oauth
    before = oauth.features_of(gid)
    # No features_shown (an older page, or a card that shows no switches).
    post(owner_c, "/oauth/grants/role", grant_id=gid, role="editor")
    assert oauth.features_of(gid) == before


def test_old_features_route_still_works(owner_c, p2_app) -> None:
    connect(owner_c)
    gid = _grant_id(p2_app)
    oauth = p2_app.state.dashboard.mcp_oauth
    post(owner_c, "/oauth/grants/features", grant_id=gid, features_shown="mailbox")
    assert oauth.features_of(gid)["mailbox"] is False
    r = post(owner_c, "/oauth/grants/features", grant_id="x" * 16, features_shown="mailbox")
    assert "That assistant is not connected." in owner_c.get(r.headers["location"]).text


# ---- Overview's banner leads to the Inbox --------------------------------------------------------


def test_overview_banner_opens_the_inbox(owner) -> None:
    _refused_read(owner, "loose-two")
    page = owner.get("/overview").text
    banner = page.split('id="pending-banner"')[1].split("</div>")[0]
    assert 'href="/inbox"' in banner


def test_one_save_says_so_when_the_switches_could_not_be_saved(
    owner_c, p2_app, monkeypatch
) -> None:
    connect(owner_c)
    gid = _grant_id(p2_app)
    oauth = p2_app.state.dashboard.mcp_oauth
    # Revoked between the role and the switches: set_features refuses it.
    monkeypatch.setattr(oauth, "set_features", lambda *a, **k: False)
    r = post(owner_c, "/oauth/grants/role", grant_id=gid, role="viewer", features_shown="mailbox")
    page = owner_c.get(r.headers["location"]).text
    assert "That assistant is not connected." in page and "Saved." not in page

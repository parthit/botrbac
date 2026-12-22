"""Page-to-page loading: prefetch hints, and what a prefetch may and may not do.

The skeletons themselves live in ui.js (checked with `node --check` in scripts/check);
these pin the server side of the same work."""

import json

import pytest

from tests.dash import client, login, post

PREFETCH = {"sec-purpose": "prefetch"}
MENU_LINKS = "#site-nav > a[href], .nav-more-menu a[href], main nav.tabs a[href]"
FLASH = "Allowed “Projects” for your assistants."


@pytest.fixture
def owner_c(p2_app):
    c = client(p2_app)
    login(c)
    return c


def test_signed_in_pages_name_the_prefetch_rules(owner_c) -> None:
    page = owner_c.get("/files")
    value = page.headers["speculation-rules"]
    assert value.startswith('"/speculation-rules.json?v=') and value.endswith('"')
    rules = owner_c.get(value.strip('"'))
    assert rules.status_code == 200
    assert rules.headers["content-type"].startswith("application/speculationrules+json")
    assert "immutable" in rules.headers["cache-control"]
    where = json.loads(rules.content)["prefetch"][0]["where"]["and"]
    # Only the header menu and page tabs: plain pages, never a download or a form.
    assert {"selector_matches": MENU_LINKS} in where


def test_signed_out_pages_prefetch_nothing(p2_app) -> None:
    page = client(p2_app).get("/login")
    assert "speculation-rules" not in page.headers


def test_a_prefetch_leaves_messages_for_the_page_that_is_shown(owner_c) -> None:
    post(owner_c, "/grant", file_id="proj")
    # The browser fetches Inbox ahead of a click that may never come.
    guessed = owner_c.get("/inbox", headers=PREFETCH)
    assert guessed.status_code == 200
    assert FLASH not in guessed.text
    assert FLASH in owner_c.get("/files").text


def test_a_change_drops_prefetched_pages(owner_c) -> None:
    r = post(owner_c, "/grant", file_id="proj")
    assert r.headers.get("clear-site-data") == '"prefetchCache"'
    # Reads keep what was prefetched.
    assert "clear-site-data" not in owner_c.get("/files").headers


def test_mcp_calls_carry_no_browser_hints(owner_c) -> None:
    r = owner_c.post("/mcp", json={})
    assert "clear-site-data" not in r.headers


def test_a_prefetch_leaves_the_session_cookie_alone(owner_c) -> None:
    owner_c.get("/files")  # the session already holds what pages need (csrf)
    guessed = owner_c.get("/sharing", headers=PREFETCH)
    assert guessed.status_code == 200
    assert "set-cookie" not in guessed.headers


def test_every_menu_page_has_a_loading_skeleton() -> None:
    """ui.js shows a skeleton only for addresses its PAGE pattern and TITLES know. A menu
    item it does not know (as /overview was once) opens with no skeleton and no title."""
    import re

    from scoped_drive_mcp.dashboard import TEMPLATES_DIR

    ui = (TEMPLATES_DIR / "ui.js").read_text()
    page_src = re.search(r"var PAGE = /(.+)/;", ui)
    assert page_src, "ui.js: `var PAGE = /.../;` not found; update this test to match"
    titles_src = re.search(r"var TITLES = \{(.*?)\};", ui, re.S)
    assert titles_src, "ui.js: `var TITLES = {...};` not found; update this test to match"
    page = re.compile(page_src.group(1))
    titles = set(re.findall(r'"(/[^"]*)":', titles_src.group(1)))

    base = (TEMPLATES_DIR / "base.html").read_text()
    assert '<nav id="site-nav"' in base, "base.html: the site-nav menu was not found"
    nav = base.split('<nav id="site-nav"', 1)[1].split("</nav>", 1)[0]
    # Every link in the menu, whatever its attributes, apart from the account menu's own.
    hrefs = re.findall(r'<a\b[^>]*\bhref="(/[^"?#]*)', nav.split('<details class="account', 1)[0])
    assert "/overview" in hrefs, hrefs
    # Help opens the public guides, a page of the site rather than the dashboard.
    for href in (h for h in hrefs if h != "/docs"):
        assert page.match(href), f"{href} is in the menu but not in ui.js PAGE"
        assert href in titles, f"{href} is in the menu but not in ui.js TITLES"

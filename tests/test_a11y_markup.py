"""Accessibility markup the dashboard relies on: current page, live region, button context."""

import re
from pathlib import Path

import pytest

from tests.dash import client, login, mcp_call, post

TEMPLATES = Path(__file__).resolve().parents[1] / "src/botrbac_server/templates"


@pytest.fixture
def owner_c(p2_app):
    c = client(p2_app)
    assert login(c).status_code == 303
    return c


def test_active_nav_item_has_aria_current(owner_c) -> None:
    page = owner_c.get("/files?tab=allowed").text
    current = re.findall(r'<a href="([^"]+)" class="on" aria-current="page">', page)
    assert current == ["/files"]
    assert page.count('aria-current="page"') == 1


def test_one_persistent_live_region_and_no_role_on_flash(owner_c) -> None:
    post(owner_c, "/grant", file_id="proj")
    page = owner_c.get("/files?tab=allowed").text
    assert page.count('id="live"') == 1
    assert 'aria-live="polite"' in page
    assert re.search(r'<div class="flash ok">[^<]*Projects', page)
    assert '<div class="flash ok" role=' not in page


def test_repeated_row_buttons_name_their_row(owner_c) -> None:
    post(owner_c, "/grant", file_id="proj")
    browse = owner_c.get("/files").text
    assert re.search(r'Remove<span class="sr-only"> Projects</span></button>', browse)
    access = owner_c.get("/files?tab=allowed").text
    assert 'Remove<span class="sr-only"> Projects</span>' in access
    # The search label uses the real class, no inline clipping styles.
    assert '<label class="sr-only" for="q">' in browse


def test_requests_last_column_has_a_header(owner_c) -> None:
    mcp_call(owner_c, "request_access", description="the Q3 memo", reason="summary")
    page = owner_c.get("/requests").text
    assert "<th></th>" not in page
    assert "<th>Decision</th>" in page
    assert 'data-label="Decision"' in page
    # The reason the assistant gave is in the list, so a request can be judged at a glance.
    assert '<span class="sr-only">Why it is asking: </span>“summary”' in page
    assert 'Review<span class="sr-only"> the Q3 memo: approve or deny</span>' in page


def test_requests_list_cuts_a_long_reason_and_escapes_it(owner_c) -> None:
    long_reason = "because " + "the quarterly figures need checking " * 6
    assert len(long_reason) > 140
    mcp_call(owner_c, "request_access", description="the long one", reason=long_reason)
    mcp_call(
        owner_c,
        "request_access",
        description="the markup one",
        reason="<script>alert(1)</script> & more",
    )
    page = owner_c.get("/requests").text
    shown = re.findall(r"Why it is asking: </span>“(.*?)”</span>", page)
    cut = next(s for s in shown if s.startswith("because"))
    # Cut near 140 characters, ending in one ellipsis character, not three dots.
    assert cut.endswith("…") and not cut.endswith("...…") and "..." not in cut
    assert len(cut) <= 141
    assert long_reason.strip() not in page
    # The assistant's words are text, never markup.
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt; &amp; more" in page


def test_not_found_page_says_so_and_other_errors_stay_generic(owner_c) -> None:
    page = owner_c.get("/no-such-page")
    assert page.status_code == 404
    assert "<title>Page not found · Bot RBAC</title>" in page.text
    assert "<h1>Page not found</h1>" in page.text
    assert "Something went wrong" not in page.text
    # A sign-in callback with a forged state is a plain error, not a missing page.
    page = owner_c.get("/auth/callback", params={"code": "owner-code", "state": "forged"})
    assert page.status_code == 400
    assert "<h1>That sign-in didn’t go through</h1>" in page.text
    assert "Page not found" not in page.text


def test_admin_title_matches_heading(owner_c) -> None:
    page = owner_c.get("/admin").text
    assert "<title>People · Bot RBAC</title>" in page
    assert "<h1>People</h1>" in page


def test_css_defines_sr_only_and_dark_palette() -> None:
    css = (TEMPLATES / "app.css").read_text()
    assert ".sr-only {" in css
    assert "color-scheme: light dark" in css
    assert "@media (prefers-color-scheme: dark)" in css
    assert "overflow-wrap: anywhere" in css


def test_ui_js_keeps_focus_and_closes_phone_menu() -> None:
    script = (TEMPLATES / "ui.js").read_text()
    assert 'getElementById("live")' in script
    assert '"Escape"' in script and "focusout" in script
    # removeRow moves focus to a neighbouring row instead of leaving it on <body>.
    assert "rowTarget(next) || rowTarget(prev)" in script


@pytest.mark.parametrize("path", ["/files", "/files?q=memo", "/files?tab=allowed&q=memo"])
def test_search_boxes_search_as_you_type(owner_c, path) -> None:
    """ui.js swaps [data-live-region] parts by id: every one needs an id, and the
    search box itself must sit outside them so it keeps focus (and a phone its keyboard)."""
    page = owner_c.get(path).text
    form = re.search(r'<form[^>]*role="search"[^>]*>(.*?)</form>', page, re.S)
    assert form and "data-live-search" in form.group(0)
    box = re.search(r'<input[^>]*type="search"[^>]*>', form.group(1))
    assert box
    for attr in ('enterkeyhint="search"', 'autocapitalize="none"', 'spellcheck="false"'):
        assert attr in box.group(0)
    regions = re.findall(r"<[a-z0-9]+([^>]*)\sdata-live-region", page)
    assert len(regions) >= 2
    ids = [re.search(r'id="([^"]+)"', r) for r in regions]
    assert all(ids) and len({m.group(1) for m in ids if m}) == len(ids)
    # The Search button stays in the markup for pages without JavaScript.
    assert '<button type="submit">Search</button>' in form.group(1)


def test_live_search_script_keeps_a_plain_fallback() -> None:
    script = (TEMPLATES / "ui.js").read_text()
    assert "form[data-live-search]" in script and "[data-live-region]" in script
    # A failed explicit search loads the page the plain way; stale answers are dropped.
    assert "if (explicit || (error && error.moved)) location.assign(url);" in script
    assert "mine !== seq" in script
    # What ui.js sets up on load is set up again for rows drawn in by a search.
    assert "window.__initBatch = initBatch;" in script and "window.__pickReady = true;" in script
    pages = (
        "_shared_search.html",
        "browse.html",
        "access.html",
        "notion.html",
        "onedrive.html",
        "twitter.html",
    )
    for name in pages:
        assert "data-live-search" in (TEMPLATES / name).read_text(), name

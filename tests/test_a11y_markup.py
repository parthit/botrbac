"""Accessibility markup the dashboard relies on: current page, live region, button context."""

import re
from html.parser import HTMLParser
from itertools import pairwise
from pathlib import Path

import pytest

from tests.dash import client, login, mcp_call, post
from tests.test_mcp_oauth import connect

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
    # The search box's label can be seen, not only heard.
    assert '<label class="field-label" for="q">' in browse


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


def test_home_page_landmarks_sections_and_links_have_names(p2_app) -> None:
    page = client(p2_app).get("/").text
    assert page.count("<main") == 1 and '<a class="skip" href="#main">' in page
    main = page.split("<main", 1)[1].split("</main>", 1)[0]
    # Every part of the page after the hero is named by its own heading.
    names = re.findall(r'<section class="band[^>]*aria-labelledby="([^"]+)"', main)
    assert len(names) == main.count('<section class="band')
    for name in names:
        assert re.search(rf'<h2 id="{name}">[^<]+</h2>', main), name
    # A link's words say where it goes when a screen reader lists links on their own.
    links = {
        re.sub(r"<[^>]+>", "", text).strip()
        for text in re.findall(r"<a [^>]*>(.*?)</a>", main, re.S)
    }
    assert "" not in links
    assert not {text.lower() for text in links} & {"here", "click here", "read more", "learn more"}


def _luminance(colour: str) -> float:
    parts = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    red, green, blue = (p / 12.92 if p <= 0.04045 else ((p + 0.055) / 1.055) ** 2.4 for p in parts)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast(one: str, two: str) -> float:
    light, dark = sorted((_luminance(one), _luminance(two)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


def test_colours_are_readable_in_light_and_dark() -> None:
    """WCAG 2.2 AA asks for 4.5:1 for text and 3:1 for the edge of a control."""
    css = (TEMPLATES / "app.css").read_text()
    blocks = re.findall(r":root \{(.*?)\}", css, re.S)
    assert len(blocks) == 2
    light = dict(re.findall(r"--([\w-]+): (#[0-9a-f]{6});", blocks[0]))
    dark = light | dict(re.findall(r"--([\w-]+): (#[0-9a-f]{6});", blocks[1]))
    for mode, c in (("light", light), ("dark", dark)):
        for ground in ("paper", "card", "wash"):
            for text in ("ink", "ink2", "ink3", "accent", "ok", "bad", "warn"):
                assert _contrast(c[text], c[ground]) >= 4.5, (mode, text, ground)
        assert _contrast(c["on-accent"], c["accent"]) >= 4.5, mode
        assert _contrast(c["on-accent"], c["bad"]) >= 4.5, mode
        assert _contrast(c["bad"], c["bad-wash"]) >= 4.5, mode
        for text in ("ink", "accent", "accent-hover"):
            assert _contrast(c[text], c["accent-wash"]) >= 4.5, (mode, text)
        for text in ("on-deep", "on-deep2"):
            assert _contrast(c[text], c["deep"]) >= 4.5, (mode, text)
        assert _contrast(c["line2"], c["wash"]) >= 3, mode
    # Yellow is not readable as text on white, so it only ever fills a dot beside a word.
    assert set(re.findall(r"([\w-]+): var\(--asked\)", css)) == {"background"}


# ---- every page, from the shared parts ------------------------------------------------

PAGES = [
    "/overview",
    "/inbox",
    "/requests",
    "/files",
    "/files?tab=allowed",
    "/files?tab=vault",
    "/connections",
    "/activity",
    "/activity?tab=mailbox",
    "/sharing",
    "/sharing?tab=by-me",
    "/sharing?tab=with-me",
    "/tasks",
    "/tasks?tab=alarms",
    "/tasks?tab=events",
    "/handoffs",
    "/handoffs/new",
    "/terminal",
    "/terminal/roles",
    "/terminal/roles/new",
    "/settings",
    "/settings/delete",
    "/device",
    "/status",
]


class _Outline(HTMLParser):
    """Headings, form fields without a name, and landmarks of one page."""

    def __init__(self) -> None:
        super().__init__()
        self.headings: list[int] = []
        self.fors: set[str] = set()
        self.fields: list[tuple[str, dict[str, str | None]]] = []
        self.tags: list[str] = []
        self.in_label = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        found = dict(attrs)
        self.tags.append(tag)
        if re.fullmatch("h[1-6]", tag):
            self.headings.append(int(tag[1]))
        if tag == "label":
            self.in_label += 1
            self.fors.add(found.get("for") or "")
        named = self.in_label or found.get("aria-label") or found.get("aria-labelledby")
        shown = tag in ("input", "select", "textarea") and found.get("type") != "hidden"
        if shown and not named:
            self.fields.append((tag, found))

    def handle_endtag(self, tag: str) -> None:
        if tag == "label":
            self.in_label -= 1


@pytest.mark.parametrize("path", PAGES)
def test_every_page_has_one_title_landmarks_and_named_fields(owner_c, path) -> None:
    r = owner_c.get(path)
    assert r.status_code == 200, path
    page = _Outline()
    page.feed(r.text)
    assert page.headings.count(1) == 1 and page.headings[0] == 1, page.headings
    for before, after in pairwise(page.headings):
        assert after <= before + 1, page.headings
    assert page.tags.count("main") == 1 and {"header", "nav", "footer"} <= set(page.tags)
    nameless = [f for f in page.fields if (f[1].get("id") or "-") not in page.fors]
    assert not nameless, nameless


@pytest.mark.parametrize("path", [p for p in PAGES if p != "/inbox" and p != "/requests"])
def test_every_page_says_what_it_is_for(owner_c, path) -> None:
    """One short paragraph near the title. Inbox and Requests say it beside their filters."""
    main = owner_c.get(path).text.split('<main id="main"', 1)[1]
    start = main.split("</h1>", 1)[1]
    said = re.search(r"<p[^>]*>(.*?)</p>", start, re.S)
    assert said, path
    assert len(re.sub(r"<[^>]+>|\s+", " ", said.group(1)).split()) >= 5, said.group(1)


def test_search_boxes_and_links_to_copy_have_a_label_you_can_see() -> None:
    hidden = re.compile(r'<label class="sr-only" for="([^"]+)"')
    allowed = {"akind", "awho", "test_days"}  # selects whose choices say what they are
    for path in TEMPLATES.glob("*.html"):
        for name in hidden.findall(path.read_text()):
            assert name in allowed or path.name == "terminal.html", (path.name, name)


def test_a_refused_form_names_the_field(owner_c) -> None:
    """The message goes to the field it is about: ui.js needs the box's id on the message
    and a box with that id on the page."""
    for path, back, field, form in (
        (
            "/roles/save",
            "/connections",
            "role-items-new",
            {"new": "1", "level": "viewer", "name": "Zed"},
        ),
        (
            "/roles/save",
            "/connections",
            "role-name-new",
            {"new": "1", "level": "viewer", "name": "!!!"},
        ),
        ("/vault/add", "/files?tab=vault", "vault-name", {"name": "bad name", "value": "x"}),
        ("/vault/add", "/files?tab=vault", "vault-value", {"name": "GOOD", "value": ""}),
        ("/bridge/join", "/sharing", "invite-code", {"invite_code": "zzzzzzzzzz"}),
    ):
        post(owner_c, "/grant", file_id="proj")
        owner_c.get("/overview")  # reads the message about the item just allowed
        post(owner_c, path, **form)
        page = owner_c.get(back).text
        shown = re.findall(r'<div class="flash[^>]*>[^<]*', page)
        assert f'<div class="flash error" data-field="{field}">' in page, shown
        assert f'id="{field}"' in page, field
        assert "data-field=" not in owner_c.get(back).text


def test_the_next_step_after_a_first_item_is_an_assistant(owner_c) -> None:
    before = owner_c.get("/files").text
    assert re.search(r'id="next-assistant" hidden>', before)
    post(owner_c, "/grant", file_id="proj")
    after = owner_c.get("/files").text
    assert re.search(r'id="next-assistant">', after)
    assert 'href="/connections#mcp-address">Connect an assistant</a>' in after
    connect(owner_c)
    assert "next-assistant" not in owner_c.get("/files").text


def test_shared_rules_stay_in_the_stylesheet_and_script() -> None:
    css = (TEMPLATES / "app.css").read_text()
    script = (TEMPLATES / "ui.js").read_text()
    calm = css.split("@media (prefers-reduced-motion: reduce)", 1)[1][:400]
    assert "animation: none !important" in calm and "transition: none !important" in calm
    assert "@media (forced-colors: active)" in css
    assert "label.check, label.term-later { min-height: 44px; }" in css
    assert 'field.setAttribute("aria-invalid", "true")' in script
    # Every scroll the script animates asks first whether to.
    assert script.count('"smooth"') == script.count('calm() ? "auto" : "smooth"')


def test_field_borders_stand_out_in_light_and_dark() -> None:
    """WCAG 1.4.11: the edge of a box you type in is 3:1 against what is around it."""
    css = (TEMPLATES / "app.css").read_text()
    light, dark = css.split("@media (prefers-color-scheme: dark)", 1)
    for part in (light, dark):
        colors = dict(re.findall(r"--(field|card|paper|bg): (#[0-9a-fA-F]{6})", part[:6000]))
        around = [v for k, v in colors.items() if k != "field"]
        assert "field" in colors and around, colors
        for color in around:
            assert _contrast(colors["field"], color) >= 3, colors

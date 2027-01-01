"""The public home page: what it says Bot RBAC is, its calls to action, the steps, the access
levels, what Bot RBAC can see, and the links signed-out visitors get in the header and footer."""

import re

import pytest

from tests.dash import client, login


@pytest.fixture
def c(p2_app):
    return client(p2_app)


@pytest.fixture
def home(c) -> str:
    r = c.get("/")
    assert r.status_code == 200
    return r.text


def _section(page: str, marker: str) -> str:
    return page.split(marker, 1)[1].split("</section>", 1)[0]


def _band(page: str, title_id: str) -> str:
    return _section(page, f'aria-labelledby="{title_id}">')


def test_hero_says_what_bot_rbac_is_in_one_sentence(home) -> None:
    hero = _section(home, '<section class="hero">')
    assert hero.count("<h1>") == 1 and "whole Drive.<br>It needs one folder.</h1>" in hero
    # The definition is further down, so the hero stays short.
    covers = _band(home, "covers-title")
    assert "open-source access-control gateway" in covers
    assert "role-based access control (RBAC)" in covers
    # The pitch stays short and still names every assistant and service.
    sub = re.search(r'<p class="sub">(.*?)</p>', hero, re.S)
    assert sub
    assert len(sub.group(1).split()) <= 35
    for name in ("Claude,", "ChatGPT", "Drive", "Notion", "OneDrive"):
        assert name in sub.group(1), name
    # Files lead; coding agents have their own part of the same section.
    assert "Claude Code" in covers and "Codex" in covers


def test_hero_has_a_secondary_call_to_action(home) -> None:
    hero = _section(home, '<section class="hero">')
    assert 'class="gsi-button" href="/login"' in hero
    more = '<a class="hero-more" href="/docs/how-it-works" data-track="See how it works">'
    assert more + "See how it works</a>" in hero


def test_the_cost_the_license_and_the_way_to_check_are_stated(home) -> None:
    trust = _band(home, "trust-title")
    assert "Free and open source under the MIT license." in trust
    assert 'href="https://github.com/' in trust
    assert "Vercel’s free plan" in trust and 'href="/docs/self-hosting"' in trust
    # The page asks for trust, so it also says what has not been done.
    assert "No external audit yet" in trust and 'href="/docs/security"' in trust
    assert 'href="/faq"' in _band(home, "start-title")


def test_hero_buttons_come_right_after_the_pitch_and_caption(home) -> None:
    """On a phone the two buttons are on the first screen: only the pitch and the sign-in
    caption sit between the heading and them; the picture follows."""
    hero = _section(home, '<section class="hero">')
    order = [
        hero.index("<h1>"),
        hero.index('<p class="sub">'),
        hero.index('<p class="disclosure">Signing in shares only your email'),
        hero.index('<div class="ctas">'),
        hero.index('<figure class="mock"'),
    ]
    assert order == sorted(order)


def test_the_three_checks_are_an_ordered_list(home) -> None:
    checks = _band(home, "how-title").split('<ol class="checks">', 1)[1].split("</ol>", 1)[0]
    assert re.findall(r"<li><h3>([^<]+)</h3>", checks) == [
        "Access level",
        "Google",
        "Your Allowed list",
    ]


def test_the_handoff_is_shown_and_called_experimental(home) -> None:
    how = _band(home, "how-title")
    steps = how.split('<ol class="checks handoff">', 1)[1].split("</ol>", 1)[0]
    assert re.findall(r"<li><h3>([^<]+)</h3>", steps) == [
        "You choose",
        "The agent works",
        "You get proof",
    ]
    assert 'href="/docs/hand-off-a-task"' in how
    assert "Handing work to another person is Experimental." in how


def test_what_each_connection_opens_to_bot_rbac_is_said_plainly(home) -> None:
    """Drive and Notion are limited on their own side; the others are not, and the page says
    so in view, not behind a control."""
    sees = _band(home, "data-title")
    facts = dict(re.findall(r"<dt>([^<]+)</dt><dd>(.*?)</dd>", sees))
    assert "files and folders you pick" in facts["Google Drive"]
    assert "pages you share" in facts["Notion"]
    assert "The whole account" in facts["OneDrive, Gmail, Outlook and X"]
    assert "only limit" in facts["OneDrive, Gmail, Outlook and X"]
    assert "<details" not in home.split("<main", 1)[1]


def test_the_page_is_short(home) -> None:
    """The landing page says what it is, shows the dashboard, and gets out of the way: the
    detail lives in the guides and on /faq."""
    main = home.split('<main id="main">', 1)[1].split("</main>", 1)[0]
    assert main.count("<section") <= 7


def test_access_level_table_has_headers_with_scope(home) -> None:
    levels = _band(home, "levels-title")
    assert "<table" in levels and "<caption" in levels
    assert re.findall(r'<th scope="col">([^<]+)</th>', levels)[1:] == [
        "Read only",
        "Read and edit",
        "Full",
    ]
    cells = r'<tr><th scope="row">([^<]+)</th>' + r"<td[^>]*>(\w+)</td>" * 3
    rows = {name: answers for name, *answers in re.findall(cells, levels)}
    assert len(rows) == 7
    assert rows["Upload, update and rename files"] == ["No", "Yes", "Yes"]
    assert rows["Change who a Drive file is shared with"] == ["Never"] * 3
    assert rows["Delete a file for good"] == ["Never"] * 3
    assert "trash" in levels and "30 days" in levels


def test_headings_go_in_order(home) -> None:
    main = home.split('<main id="main">', 1)[1].split("</main>", 1)[0]
    levels = [int(n) for n in re.findall(r"<h([1-6])\b", main)]
    assert levels.count(1) == 1 and levels[0] == 1
    for before, after in zip(levels, levels[1:], strict=False):
        assert after <= before + 1, levels


def _mock(page: str) -> str:
    start = '<figure class="mock" aria-labelledby="mock-caption">'
    return page.split(start, 1)[1].split("</figure>", 1)[0]


def test_dashboard_preview_is_described_and_its_buttons_send_nothing(home) -> None:
    preview = _mock(home)
    assert 'id="mock-caption"' in preview
    # Send and Change work in the page (tests/browser/dashboard): no form, no link, no address.
    buttons = re.findall(r"<button ([^>]*)>(\w+)</button>", preview)
    assert [label for _, label in buttons] == ["Send", "Change"]
    assert all('type="button"' in attributes for attributes, _ in buttons)
    assert "<form" not in preview and "<a " not in preview and "<input" not in preview
    assert "Nothing was sent." in preview


def test_dashboard_preview_matches_the_real_activity_and_inbox(home) -> None:
    preview = _mock(home)
    states = re.findall(r'<li[^>]*>.*?<span class="mock-state (\w+)">(\w+)</span></li>', preview)
    assert len(states) == 8
    # Every state is a word as well as a colour, so it reads without seeing the colour.
    assert all(css == word.lower() for css, word in states)
    assert {word for _, word in states} == {"Asked", "Blocked", "Allowed", "Approved"}
    # What follows from Send is hidden until it is pressed.
    assert preview.count('<li data-example="later" hidden>') == 4
    # The handoff as its page shows it before it is sent.
    assert "Not sent yet" in preview and "20 reads" in preview


def test_signed_out_visitors_get_guides_and_faq_links(home) -> None:
    header = home.split("<header>", 1)[1].split("</header>", 1)[0]
    nav = header.split('<nav class="pub-nav" aria-label="Site">', 1)[1].split("</nav>", 1)[0]
    assert re.search(r'<a href="/docs"\s*data-track="Guides: header">Guides</a>', nav)
    assert re.search(r'<a href="/faq"\s*data-track="FAQ: header">FAQ</a>', nav)
    assert 'class="nav-github"' in header and 'class="btn ghost nav-signin" href="/login"' in header
    footer = home.split("<footer>", 1)[1].split("</footer>", 1)[0]
    for href, label in (
        ("/docs", "Guides"),
        ("/faq", "FAQ"),
        ("/about", "About"),
        ("/docs/security", "Security"),
        ("/privacy", "Privacy policy"),
        ("/terms", "Terms of service"),
        ("/login", "Sign in"),
    ):
        assert f'<a href="{href}">{label}</a>' in footer, label


def test_signed_in_owners_keep_their_own_header_and_footer(c) -> None:
    assert login(c).status_code == 303
    # "/" sends a signed-in person to their Overview.
    page = c.get("/overview").text
    header = page.split("<header>", 1)[1].split("</header>", 1)[0]
    assert "pub-nav" not in header and 'href="/faq"' not in header
    assert 'id="site-nav"' in header
    footer = page.split("<footer>", 1)[1].split("</footer>", 1)[0]
    for gone in ('href="/docs"', 'href="/faq"', 'href="/about"', 'href="/login"'):
        assert gone not in footer, gone
    assert '<a href="/privacy">Privacy policy</a>' in footer


def test_both_sign_in_buttons_say_the_same_about_what_is_shared(p2_app) -> None:
    page = client(p2_app).get("/").text
    notes = re.findall(r'<p class="disclosure">(.*?)</p>', page, re.S)
    assert len(notes) == 2
    assert all(note.startswith("Signing in shares only your email. ") for note in notes)

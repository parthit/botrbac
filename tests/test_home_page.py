"""The public home page: what it says Bot RBAC is, its calls to action, the steps, the role
table, the questions teaser, and the links signed-out visitors get in the header and footer."""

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


def test_hero_says_what_bot_rbac_is_in_one_sentence(home) -> None:
    hero = _section(home, '<section class="hero">')
    assert hero.count("<h1>") == 1 and "Pick what agents see.<br>Refuse the rest.</h1>" in hero
    # The definition is one section down, so the hero stays short.
    define = _section(home, '<section class="audience"')
    assert "open-source access-control gateway" in define
    assert "role-based access control (RBAC)" in define
    # The pitch stays short and still names every assistant and service.
    sub = re.search(r'<p class="sub">(.*?)</p>', hero, re.S)
    assert sub
    assert len(sub.group(1).split()) <= 35
    for name in ("Claude,", "ChatGPT", "Drive", "Notion", "OneDrive"):
        assert name in sub.group(1), name
    # Files lead; coding agents have their own card right below.
    audience = _section(home, '<section class="audience"')
    assert "Claude Code" in audience and "Codex" in audience


def test_hero_has_a_secondary_call_to_action(home) -> None:
    hero = _section(home, '<section class="hero">')
    assert 'class="gsi-button" href="/login"' in hero
    more = '<a class="btn ghost cta-more" href="/docs/how-it-works" data-track="See how it works">'
    assert more + "See how it works</a>" in hero
    assert "Free and open source" in hero


def test_closing_call_to_action_states_the_cost(home) -> None:
    closing = _section(home, '<section class="closing"')
    assert "Free and open source." in closing and "MIT licensed" in closing
    assert "no billing" in closing and "Vercel’s free plan" in closing
    assert 'href="/login"' in closing and 'href="/docs/how-it-works"' in closing
    # The source link closes it; there is no separate open-source section after it.
    assert "Read the code that checks every call." in closing
    assert 'href="https://github.com/' in closing
    assert "open-source" not in home.split('<section class="closing"', 1)[1].split("</main>", 1)[0]


def test_hero_buttons_come_right_after_the_pitch_and_caption(home) -> None:
    """On a phone the two buttons are on the first screen: only the pitch and the sign-in
    caption sit between the heading and them; the trust points follow."""
    hero = _section(home, '<section class="hero">')
    order = [
        hero.index("<h1>"),
        hero.index('<p class="sub">'),
        hero.index('<p class="disclosure short">Signing in shares only your email'),
        hero.index('<div class="ctas">'),
        hero.index('<ul class="trust">'),
    ]
    assert order == sorted(order)


def test_setup_steps_are_an_ordered_list_in_the_closing_box(home) -> None:
    closing = _section(home, '<section class="closing"')
    steps = closing.split('<ol class="closing-steps" id="setup">', 1)[1].split("</ol>", 1)[0]
    assert re.findall(r"<li><b>([^<]+)</b>", steps) == ["Sign in", "Connect", "Allow"]
    assert closing.index("closing-steps") < closing.index('href="/login"')


def test_the_page_is_short(home) -> None:
    """The landing page says what it is, shows the dashboard, and gets out of the way: the
    setup cards, the boundary list, the call diagram and the FAQ teaser were cut (their
    content lives in the guides and on /faq)."""
    main = home.split('<main id="main">', 1)[1].split("</main>", 1)[0]
    assert main.count("<section") <= 5
    for gone in ('class="setup"', 'class="split boundary"', 'class="diagram"', "faq-teaser"):
        assert gone not in main, gone
    assert 'href="/faq"' in _section(home, '<section class="closing"')


def test_role_table_has_headers_with_scope(home) -> None:
    roles = _section(home, '<section class="roles"')
    assert "<table" in roles and "<caption" in roles
    assert roles.count('<th scope="col">') == 2
    rows = re.findall(r'<th scope="row">([^<]+)</th>', roles)
    assert rows == ["Read only", "Read and edit", "Full"]
    assert "trash" in roles and "30 days" in roles


def test_headings_go_in_order(home) -> None:
    main = home.split('<main id="main">', 1)[1].split("</main>", 1)[0]
    levels = [int(n) for n in re.findall(r"<h([1-6])\b", main)]
    assert levels.count(1) == 1 and levels[0] == 1
    for before, after in zip(levels, levels[1:], strict=False):
        assert after <= before + 1, levels


def test_dashboard_preview_is_described_and_not_interactive(home) -> None:
    preview = _section(home, '<section class="preview"')
    assert '<figure class="mock" aria-labelledby="mock-caption">' in preview
    assert 'id="mock-caption"' in preview
    # A picture of the dashboard: nothing in it can be clicked or focused.
    assert "<button" not in preview and "<a " not in preview and "<input" not in preview


def test_dashboard_preview_matches_the_real_allowed_tab_and_inbox(home) -> None:
    preview = _section(home, '<section class="preview"')
    # The Allowed tab's own columns: name, type, how it got there, and Remove.
    rows = re.findall(
        r'<li><span class="mock-name">([^<]+)</span><span class="mock-type">[^<]+</span>'
        r'<span class="mock-how">([^<]+)</span><span class="mock-btn"[^>]*>Remove</span></li>',
        preview,
    )
    assert len(rows) == 3 and {how for _, how in rows} <= {"You allowed", "Approved request"}
    # The request as the Inbox shows it, with the same three buttons.
    assert "Waiting for you" in preview and "Claude asks for “Q4 forecast”" in preview
    for label in ("Approve", "Deny", "More choices"):
        assert f">{label}</span>" in preview, label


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

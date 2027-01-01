"""The public guides, FAQ and about page (SITE_PAGES): served, crawlable and consistent."""

import html
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from botrbac_server.site_pages import FAQ_ITEMS, SITE_PAGES, nav_pages
from tests.dash import client

TEMPLATES = Path(__file__).resolve().parents[1] / "src/botrbac_server/templates"
PAGE_IDS = [p.path for p in SITE_PAGES]
PAGES = {p.path: p for p in SITE_PAGES}


def _full_title(title: str) -> str:
    return title if "Bot RBAC" in title else f"{title} · Bot RBAC"


@pytest.fixture
def c(p2_app):
    return client(p2_app)


def _get(c, path: str) -> str:
    r = c.get(path)
    assert r.status_code == 200, (path, r.status_code)
    return r.text


def _text(fragment: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", fragment))


def _words(fragment: str) -> int:
    return len(_text(fragment).split())


def _main(page_html: str) -> str:
    return page_html.split('<main id="main">', 1)[1].split("</main>", 1)[0]


def test_registry_is_consistent() -> None:
    assert len(set(PAGE_IDS)) == len(PAGE_IDS)
    for page in SITE_PAGES:
        assert (TEMPLATES / page.template).is_file(), page.template
        assert len(_full_title(page.title)) <= 60, page.title
        assert 120 <= len(page.description) <= 160, (page.path, len(page.description))
    assert {"/docs", "/faq", "/about"} <= PAGES.keys()


@pytest.mark.parametrize("path", PAGE_IDS)
def test_page_is_served_with_one_h1_title_and_date(c, path: str) -> None:
    page = PAGES[path]
    r = c.get(path)
    assert r.status_code == 200
    assert "set-cookie" not in {name.lower() for name in r.headers}
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    text = r.text
    assert len(re.findall(r"<h1[\s>]", text)) == 1
    title = html.unescape(re.search(r"<title>(.*?)</title>", text, re.S).group(1))
    # base.html adds the brand unless the title already names it.
    assert title == _full_title(page.title)
    assert len(title) <= 60
    assert page.description in html.unescape(text)
    # A visible date, machine-readable too.
    when = f"{page.updated.strftime('%B')} {page.updated.day}, {page.updated.year}"
    assert f'Updated <time datetime="{page.updated.isoformat()}">{when}</time>' in text
    # Breadcrumbs and the guides menu.
    assert 'aria-label="Breadcrumb"' in text and '<a href="/">Home</a>' in text
    for g in nav_pages():
        assert f'href="{g.path}"' in text, g.path
    # Anyone with a Google account can sign in; the pages must not say otherwise.
    assert "only the owner" not in text.lower()


@pytest.mark.parametrize("path", PAGE_IDS)
def test_page_has_no_inline_script(c, path: str) -> None:
    text = _get(c, path)
    for tag, body in re.findall(r"(<script\b[^>]*>)(.*?)</script[^>]*>", text, re.S | re.I):
        if 'type="application/ld+json"' in tag:
            json.loads(body)  # a data block, never run; it must at least be valid JSON
            continue
        assert "src=" in tag and not body.strip(), tag
    assert not re.search(r"\son[a-z]+=", _main(text)), "inline event handler"


@pytest.mark.parametrize("path", PAGE_IDS)
def test_guide_sections_are_short_and_not_empty(c, path: str) -> None:
    """An `answer` paragraph opens a section and is set larger, so it stays short. There is no
    minimum: a section that is only a list, a table or steps needs no paragraph above it."""
    body = _main(_get(c, path)).split('<div class="guide-body">', 1)[1]
    main = body.split('<nav class="guide-pager"', 1)[0]
    for a in re.findall(r'<p class="answer">(.*?)</p>', main, re.S):
        assert 0 < _words(a) <= 60, (_words(a), _text(a)[:80])
    sections = re.split(r"<h2\b[^>]*>", main)[1:]
    assert sections, "a guide has headings"
    for section in sections:
        heading, content = section.split("</h2>", 1)
        assert _words(heading) and _words(content), heading


@pytest.mark.parametrize("path", PAGE_IDS)
def test_heading_ids_are_unique(c, path: str) -> None:
    ids = re.findall(r'\sid="([^"]+)"', _get(c, path))
    assert len(ids) == len(set(ids)), [i for i in ids if ids.count(i) > 1]


def test_internal_links_resolve(c) -> None:
    """Every same-site link on every site page leads somewhere, and its #anchor exists."""
    seen: dict[str, str] = {}
    targets: set[str] = set()
    for page in SITE_PAGES:
        seen[page.path] = _get(c, page.path)
        for href in re.findall(r'href="(/[^"]*)"', seen[page.path]):
            if not href.startswith("//"):
                targets.add(html.unescape(href))
    for href in sorted(targets):
        parts = urlsplit(href)
        if parts.path == "/mcp" or parts.path.startswith("/mcp/"):
            continue
        if parts.path not in seen:
            r = c.get(parts.path + (f"?{parts.query}" if parts.query else ""))
            ok = r.status_code == 200 or (
                r.status_code in (302, 303, 307) and r.headers["location"].startswith("/login")
            )
            assert ok, (href, r.status_code)
            if r.status_code == 200:
                seen[parts.path] = r.text
        if parts.fragment and parts.path in seen:
            assert f'id="{parts.fragment}"' in seen[parts.path], href


def test_faq_page_renders_every_question(c) -> None:
    text = _get(c, "/faq")
    for item in FAQ_ITEMS:
        assert f'<h2 id="{item.anchor}">{html.escape(item.question, quote=False)}</h2>' in (
            text.replace("&#39;", "'")
        ), item.question
    blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', text, re.S)
    faq = [json.loads(b) for b in blocks if '"FAQPage"' in b]
    if faq:  # filled in by the structured-data macros
        names = [q["name"] for q in faq[0]["mainEntity"]]
        assert names == [item.question for item in FAQ_ITEMS]


def test_faq_items_are_plain_short_answers() -> None:
    anchors = [item.anchor for item in FAQ_ITEMS]
    assert all(anchors) and len(set(anchors)) == len(anchors)
    for item in FAQ_ITEMS:
        assert item.question.endswith("?")
        assert "<" not in item.answer and ">" not in item.answer, item.question
        assert 0 < len(item.answer.split()) <= 60, (item.question, len(item.answer.split()))


def test_faq_answers_say_it_is_free_and_open_source() -> None:
    answers = {item.anchor: item.answer for item in FAQ_ITEMS}
    assert "free and open source" in answers["cost"]
    assert "MIT" in answers["open-source"]


def test_connect_page_has_numbered_steps(c) -> None:
    text = _get(c, "/docs/connect")
    steps = text.split('<ol class="guide-steps">', 1)[1].split("</ol>", 1)[0]
    assert steps.count("<li>") >= 5
    assert "/mcp</code>" in text


def test_roles_table_has_header_cells(c) -> None:
    text = _get(c, "/docs/roles")
    table = text.split('<table class="gtable gtable-matrix">', 1)[1].split("</table>", 1)[0]
    for role in ("Read only", "Read and edit", "Full", "Through a file list"):
        assert f'<th scope="col">{role}</th>' in table
    assert table.count('<th scope="row">') >= 8


def test_about_names_no_person() -> None:
    # The maintainer is named by the repository's GitHub account, derived at render time.
    source = (TEMPLATES / "site/about.html").read_text()
    assert "@" not in source.replace("mailto:", "").replace("{{ site.contact }}", "")


def test_site_pages_render_without_a_github_repo(world, memstore) -> None:
    from botrbac_server.server import build_app
    from tests.conftest import OWNER_EMAIL, make_settings

    app = build_app(
        make_settings(source_repo_url="https://git.example.org/me/botrbac"),
        world.as_user(OWNER_EMAIL),
        store=memstore,
    )
    c = client(app)
    for page in SITE_PAGES:
        r = c.get(page.path)
        assert r.status_code == 200, page.path
        assert "github.com/" not in _main(r.text) or page.path == "/docs/connect", page.path


def test_the_legal_pages_say_how_to_reach_the_operator(world, memstore) -> None:
    from botrbac_server.server import build_app
    from tests.conftest import OWNER_EMAIL, make_settings

    for contact in ("help@example.org", None):
        app = build_app(
            make_settings(contact_email=contact, source_repo_url="https://github.com/me/fork"),
            world.as_user(OWNER_EMAIL),
            store=memstore,
        )
        c = client(app)
        for path in ("/privacy", "/terms"):
            said = _get(c, path).split('id="contact"', 1)[1]
            assert ('href="mailto:help@example.org"' in said) is bool(contact), path
            assert ("support email shown on the Google sign-in screen" in said) is (
                contact is None
            ), path
        # A copy sends people to its own repository.
        assert "https://github.com/me/fork/blob/main/SECURITY.md" in _main(_get(c, "/terms"))


# --- What the public guides promise ---------------------------------------------------------------
# The guides tell people what an assistant can never do and how fast revoking works. These tests
# fail when the code changes under those sentences, so the pages are corrected in the same change.

_PROMISES = ("limit_drive.html", "roles.html", "compare.html", "prompt_injection.html")


def _every_tool() -> set[str]:
    from botrbac_server import policy

    names: set[str] = set()
    for attr, value in vars(policy).items():
        if attr.endswith("TOOLS") and isinstance(value, frozenset):
            names |= value
    for group in (policy.ROLE_TOOLS, policy.OPT_IN_TOOLS):
        for tools in group.values():
            names |= set(tools)
    return names


def test_no_tool_shares_moves_or_deletes() -> None:
    names = _every_tool()
    assert "read_file" in names and "trash_file" in names, "found no tools; read policy.py"
    # An assistant's own alarm is no file: the sentences below are about files.
    names -= {"delete_alarm"}
    risky = sorted(t for t in names if re.search(r"(^|_)(share|permissions?|delete|move)(_|$)", t))
    assert not risky, (
        f"{risky}: the public guides ({', '.join(_PROMISES)}) say no role can share, change "
        "permissions, move a file or delete it for good. Change those sentences in the same change."
    )


def test_only_full_can_trash() -> None:
    from botrbac_server.config import Role
    from botrbac_server.policy import ROLE_TOOLS

    can_trash = {role for role, tools in ROLE_TOOLS.items() if "trash_file" in tools}
    assert can_trash == {Role.ADMIN}, (
        "the guides say only Full can move a file to Drive's trash; update roles.html, "
        "limit_drive.html and prompt_injection.html with the new rule"
    )


def test_revoking_takes_about_two_seconds() -> None:
    from botrbac_server.config import Settings

    ttl = Settings.model_fields["allowlist_cache_ttl"].default
    pages = sorted(
        p.name for p in TEMPLATES.glob("site/*.html") if "about two seconds" in p.read_text()
    )
    assert pages, "no guide mentions how fast revoking works any more; drop this test"
    assert ttl == 2.0, (
        f"ALLOWLIST_CACHE_TTL now defaults to {ttl}s, but {pages} say revoking takes about "
        "two seconds. Change those pages in the same change."
    )

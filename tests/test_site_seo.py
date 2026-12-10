"""Search and AI-engine readiness of the public site: robots.txt, sitemap.xml, llms.txt, the
share image, and each public page's head (title, description, canonical, share tags,
structured data). Signed-in pages stay out of all of it."""

import datetime as dt
import json
import re
import struct
import xml.etree.ElementTree as ET
from html import unescape

import pytest
from starlette.routing import Mount, Route

from scoped_drive_mcp.dashboard import (
    AI_CRAWLERS,
    HOME_UPDATED,
    LEGAL_UPDATED,
    STRICT_CSP,
    _env,
    sitemap_entries,
)
from scoped_drive_mcp.server import build_app
from scoped_drive_mcp.site_pages import SITE_PAGES, SitePage, faq_items
from tests.conftest import BASE_URL, OWNER_EMAIL, make_settings
from tests.dash import client, login

BASE = BASE_URL.rstrip("/")
INDEXABLE = ["/", "/privacy", "/terms", *(p.path for p in SITE_PAGES)]
SM = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
# Addresses assistants' own backends fetch (MCP and its OAuth metadata, registration and
# token). Left open in robots.txt on purpose; nothing there is a page.
MACHINE = ("/mcp", "/.well-known/", "/oauth/register", "/oauth/token")


@pytest.fixture
def c(p2_app):
    return client(p2_app)


# ---- robots.txt ------------------------------------------------------------------------


def _rules(text: str) -> tuple[list[str], list[tuple[str, str]], list[str]]:
    agents, rules, sitemaps = [], [], []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            assert not rules, "one group: every User-agent line comes before the rules"
            agents.append(value)
        elif key in ("allow", "disallow"):
            rules.append((key, value))
        elif key == "sitemap":
            sitemaps.append(value)
    return agents, rules, sitemaps


def _allowed(rules: list[tuple[str, str]], path: str) -> bool:
    """Google's reading: the longest matching rule wins, Allow on a tie. `$` anchors."""
    best: tuple[int, bool] = (-1, True)
    for kind, pattern in rules:
        anchored = pattern.endswith("$")
        prefix = pattern[:-1] if anchored else pattern
        hit = path == prefix if anchored else path.startswith(prefix)
        if hit and pattern:
            rank = (len(pattern), kind == "allow")
            if rank > best:
                best = rank
    return best[1]


def test_robots_lets_crawlers_render_the_public_site(c) -> None:
    r = c.get("/robots.txt")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    agents, rules, sitemaps = _rules(r.text)
    assert agents[0] == "*"
    for bot in AI_CRAWLERS:
        assert bot in agents, bot
    public = [
        *INDEXABLE,
        "/login",
        "/llms.txt",
        "/sitemap.xml",
        "/app.css",
        "/ui.js",
        "/confirm.js",
        "/fonts/geist-400.woff2",
        "/favicon.svg",
        "/icons/icon-512.png",
        "/icons/og-image.png",
        "/apple-touch-icon.png",
        "/manifest.webmanifest",
        "/terminal/setup.md",
        "/terminal/install.sh",
    ]
    for path in public:
        assert _allowed(rules, path), path
    assert sitemaps == [f"{BASE}/sitemap.xml"]


@pytest.mark.parametrize(
    "path",
    [
        "/inbox",
        "/files",
        "/connections",
        "/connect",
        "/requests/abc",
        "/sharing",
        "/shared/browse",
        "/activity",
        "/settings",
        "/admin",
        "/terminal",
        "/terminal/roles",
        "/device",
        "/auth/login",
        "/oauth/authorize",
        "/oauth/continue",
        "/api/terminal/policy",
        "/internal/sweep",
        "/health",
        "/drops/x/download",
    ],
)
def test_robots_keeps_crawlers_out_of_the_app(c, path: str) -> None:
    _agents, rules, _ = _rules(c.get("/robots.txt").text)
    assert not _allowed(rules, path)


def _get_routes(routes, prefix: str = ""):
    for route in routes:
        if isinstance(route, Mount):
            yield from _get_routes(route.routes, prefix + route.path)
        elif isinstance(route, Route) and "GET" in (route.methods or set()):
            yield prefix + route.path


def test_every_page_route_is_public_or_disallowed(c, p2_app) -> None:
    """A new route must be added to robots.txt: as private (PRIVATE_PREFIXES) or public."""
    _agents, rules, _ = _rules(c.get("/robots.txt").text)
    paths = set(_get_routes(p2_app.routes))
    assert "/inbox" in paths and "/terminal" in paths and "/docs" in paths or not SITE_PAGES
    for path in sorted(paths):
        if path == "/{path:path}" or path.startswith(MACHINE):
            continue
        public = (
            path in INDEXABLE
            or path in ("/login", "/robots.txt", "/llms.txt", "/sitemap.xml", "/favicon.ico")
            or path == "/docs/"  # redirects to /docs
            or path.startswith(("/fonts/", "/icons/", "/terminal/setup", "/terminal/install"))
            or path.endswith((".js", ".css", ".svg", ".png", ".webmanifest"))
        )
        literal = path.split("{", 1)[0]
        assert _allowed(rules, literal) == public, path


# ---- sitemap.xml and llms.txt ----------------------------------------------------------


def test_sitemap_lists_every_public_page(c) -> None:
    r = c.get("/sitemap.xml")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/xml")
    root = ET.fromstring(r.content)  # noqa: S314 (this server's own sitemap)
    assert root.tag == f"{SM}urlset"
    found = {u.findtext(f"{SM}loc"): u.findtext(f"{SM}lastmod") for u in root.findall(f"{SM}url")}
    assert set(found) == {BASE + path for path in INDEXABLE}
    assert found[f"{BASE}/"] == HOME_UPDATED.isoformat()
    assert found[f"{BASE}/privacy"] == found[f"{BASE}/terms"] == LEGAL_UPDATED.isoformat()
    for page in SITE_PAGES:
        assert found[BASE + page.path] == page.updated.isoformat()
    # The sign-in page says noindex, so it is not offered to crawlers.
    assert f"{BASE}/login" not in found
    assert [path for path, _ in sitemap_entries()] == INDEXABLE


def test_llms_txt_summarises_the_site_for_ai_engines(c) -> None:
    r = c.get("/llms.txt")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/markdown")
    text = r.text
    assert text.startswith("# Bot RBAC\n\n> ")
    assert "Claude" in text and "Google Drive" in text and "MIT" in text
    for page in SITE_PAGES:
        assert f"]({BASE}{page.path})" in text, page.path
    assert f"]({BASE}/privacy)" in text and f"]({BASE}/terms)" in text
    for item in faq_items():
        assert item.question in text
    # Not the repository's llms.txt, which is for coding agents working on the code.
    assert "scripts/check" not in text and "{%" not in text


def test_share_image_is_a_small_1200x630_png(c) -> None:
    r = c.get("/icons/og-image.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert r.content[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", r.content[16:24])
    assert (width, height) == (1200, 630)
    assert len(r.content) < 100_000


# ---- page heads ------------------------------------------------------------------------


def _meta(page: str, attr: str, name: str) -> list[str]:
    pattern = rf'<meta {attr}="{re.escape(name)}" content="([^"]*)">'
    return [unescape(m) for m in re.findall(pattern, page)]


def _title(page: str) -> str:
    m = re.search(r"<title>(.*?)</title>", page, re.S)
    assert m
    return unescape(m.group(1))


def _canonical(page: str) -> list[str]:
    return re.findall(r'<link rel="canonical" href="([^"]+)">', page)


def _jsonld(page: str) -> list[dict]:
    blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.S)
    return [json.loads(b) for b in blocks]


def _types(blocks: list[dict]) -> set[str]:
    found = set()
    for block in blocks:
        for item in block.get("@graph", [block]):
            found.add(item["@type"])
    return found


@pytest.mark.parametrize("path", INDEXABLE)
def test_public_pages_have_search_and_share_tags(c, path: str) -> None:
    r = c.get(path)
    assert r.status_code == 200
    page = r.text
    title = _title(page)
    assert len(title) <= 60, title
    assert title.count("Bot RBAC") == 1, title
    (desc,) = _meta(page, "name", "description")
    assert 120 <= len(desc) <= 160, (len(desc), desc)
    assert _canonical(page) == [BASE + path]
    assert _meta(page, "property", "og:url") == [BASE + path]
    assert _meta(page, "property", "og:image") == [f"{BASE}/icons/og-image.png"]
    assert _meta(page, "property", "og:image:width") == ["1200"]
    assert _meta(page, "property", "og:image:height") == ["630"]
    assert _meta(page, "property", "og:image:alt")
    assert _meta(page, "property", "og:site_name") == ["Bot RBAC"]
    assert _meta(page, "property", "og:title")
    assert _meta(page, "property", "og:description") == [desc]
    assert _meta(page, "name", "twitter:card") == ["summary_large_image"]
    assert not _meta(page, "name", "robots")
    for block in _jsonld(page):
        assert block["@context"] == "https://schema.org"
    # Data blocks are not run: the page keeps the strict policy.
    assert r.headers["content-security-policy"] == STRICT_CSP.decode()


def test_homepage_title_leads_with_the_brand(c) -> None:
    page = c.get("/").text
    assert _title(page).startswith("Bot RBAC:")
    assert _title(page).count("Bot RBAC") == 1


def test_homepage_structured_data(c) -> None:
    page = c.get("/").text
    blocks = _jsonld(page)
    assert {"Organization", "WebSite", "SoftwareApplication", "WebPage"} <= _types(blocks)
    graph = next(b for b in blocks if "@graph" in b)["@graph"]
    org = next(item for item in graph if item["@type"] == "Organization")
    assert org["url"] == f"{BASE}/" and org["logo"]["url"] == f"{BASE}/icons/icon-512.png"
    assert org["sameAs"] and org["sameAs"][0].startswith("https://")
    # The name is written several ways; say they are one thing.
    assert "botrbac" in org["alternateName"]
    app = next(b for b in blocks if b.get("@type") == "SoftwareApplication")
    assert app["applicationCategory"] == "SecurityApplication"
    assert app["offers"] == {"@type": "Offer", "price": "0", "priceCurrency": "USD"}
    assert app["license"] == "https://opensource.org/licenses/MIT"
    speak = next(b for b in blocks if b.get("@type") == "WebPage")
    assert speak["speakable"]["cssSelector"] == [".hero h1", ".hero .sub"]
    faq = [b for b in blocks if b.get("@type") == "FAQPage"]
    shown = faq_items()[:4]
    if not shown:
        assert not faq
        return
    # FAQ structured data only for questions the page shows (Google's rule).
    (faq_block,) = faq
    questions = [q["name"] for q in faq_block["mainEntity"]]
    assert questions == [item.question for item in shown]
    body = unescape(page.split("</head>", 1)[1])
    for q in faq_block["mainEntity"]:
        assert q["name"] in body and q["acceptedAnswer"]["text"] in body


@pytest.mark.skipif(not SITE_PAGES, reason="no content pages yet")
def test_content_pages_carry_breadcrumbs_and_article(c) -> None:
    for page in SITE_PAGES:
        blocks = _jsonld(c.get(page.path).text)
        types = _types(blocks)
        assert "BreadcrumbList" in types, page.path
        crumbs = next(b for b in blocks if b["@type"] == "BreadcrumbList")["itemListElement"]
        assert crumbs[0]["item"] == f"{BASE}/" and crumbs[-1]["item"] == BASE + page.path
        assert [c["position"] for c in crumbs] == list(range(1, len(crumbs) + 1))
        article = next((b for b in blocks if b["@type"] == "TechArticle"), None)
        if article:
            assert article["headline"] == page.title
            assert article["dateModified"] == page.updated.isoformat()
            assert article["publisher"]["name"] == "Bot RBAC"


def test_login_is_kept_out_of_search(c) -> None:
    page = c.get("/login").text
    assert _meta(page, "name", "robots") == ["noindex, follow"]
    assert not _canonical(page)
    assert len(_title(page)) <= 60
    (desc,) = _meta(page, "name", "description")
    assert 120 <= len(desc) <= 160
    assert _meta(page, "property", "og:title")


def test_unknown_page_is_noindex_without_share_tags(c) -> None:
    page = c.get("/no-such-page").text
    assert _meta(page, "name", "robots") == ["noindex"]
    assert not _canonical(page) and 'property="og:' not in page and "ld+json" not in page


def test_signed_in_pages_carry_no_marketing_tags(c) -> None:
    assert login(c).status_code == 303
    for path in ("/overview", "/files", "/settings", "/activity"):
        r = c.get(path)
        assert r.status_code == 200, path
        page = r.text
        assert OWNER_EMAIL in page
        assert 'property="og:' not in page and "twitter:card" not in page, path
        assert "application/ld+json" not in page, path
        assert not _canonical(page), path
        assert _meta(page, "name", "robots") == ["noindex"], path


def test_jsonld_escapes_page_text() -> None:
    hostile = SitePage(
        path="/docs/x",
        template="site/x.html",
        title='</script><script>alert("x")</script>',
        description="a & b < c",
        updated=dt.date(2026, 1, 2),
    )
    out = _env.from_string(
        '{% import "_jsonld.html" as ld with context %}'
        "{{ ld.breadcrumbs(p) }}{{ ld.article(p) }}{{ ld.howto('h', [p.title]) }}"
        "{{ ld.faq_page([]) }}{{ ld.howto('none', []) }}"
    ).render(p=hostile)
    assert out.count("<script") == 3 and out.count("</script>") == 3
    titles = [b.get("headline") for b in _jsonld(out)]
    assert hostile.title in titles


def test_without_a_base_url_absolute_tags_are_left_out(world, memstore, oauth) -> None:
    settings = make_settings(root_folder_id=None, allowlist_cache_ttl=0, app_base_url=None)
    app = build_app(settings, world.as_user(OWNER_EMAIL), store=memstore, oauth=oauth)
    c = client(app)
    assert c.get("/sitemap.xml").status_code == 404
    assert "Sitemap:" not in c.get("/robots.txt").text
    # Without APP_BASE_URL the dashboard is not configured: "/" is the setup page.
    for path in ("/privacy", "/terms"):
        page = c.get(path).text
        assert not _canonical(page) and not _meta(page, "property", "og:image"), path
        assert _meta(page, "name", "description"), path
    llms = c.get("/llms.txt").text
    assert "](/privacy)" in llms and "http" not in llms.split("## Optional")[0]


def test_unlisted_paths_are_closed_by_the_catch_all(c) -> None:
    _agents, rules, _ = _rules(c.get("/robots.txt").text)
    assert not _allowed(rules, "/some-future-private-page")
    assert _allowed(rules, "/") and not _allowed(rules, "/anything-else")


def test_docs_with_a_trailing_slash_redirects(c) -> None:
    if not any(p.path == "/docs" for p in SITE_PAGES):
        return
    r = c.get("/docs/", follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == "/docs"


def test_site_pages_mark_the_current_header_link(c) -> None:
    if not any(p.path == "/faq" for p in SITE_PAGES):
        return
    page = c.get("/faq").text
    assert re.search(r'href="/faq"[^>]*aria-current="page"', page)


def test_signed_in_person_keeps_the_dashboard_menu_on_guides(c) -> None:
    if not SITE_PAGES:
        return
    from tests.dash import login

    login(c)
    page = c.get(SITE_PAGES[0].path)
    assert page.status_code == 200
    assert 'id="site-nav"' in page.text and 'class="btn ghost nav-signin"' not in page.text
    assert "application/ld+json" not in page.text and 'property="og:' not in page.text


def test_machine_endpoints_stay_open_to_assistant_fetchers(c) -> None:
    """The catch-all Disallow must not close MCP and its OAuth discovery and token addresses."""
    _agents, rules, _ = _rules(c.get("/robots.txt").text)
    for path in (*MACHINE, "/mcp/role/researcher", "/.well-known/oauth-authorization-server"):
        assert _allowed(rules, path), path
    assert not _allowed(rules, "/oauth/authorize") and not _allowed(rules, "/oauth/grants/x")

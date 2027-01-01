"""The public side of the site: the legal pages, robots.txt, the sitemap, llms.txt and
the route list for everything a signed-out visitor or a crawler may fetch.

`PUBLIC_PATHS`, `PUBLIC_ASSETS`, `PRIVATE_PREFIXES` and `MACHINE_PATHS` are what
robots.txt says; tests/test_site_seo.py checks every GET route is in one of them.
"""

import datetime as dt
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from . import site_pages as site_registry
from .rendering import _env, cached_for_everyone, render_plain
from .site_pages import site_routes
from .static_assets import (
    apple_touch_icon,
    favicon,
    font_asset,
    icon_asset,
    observability_script,
    push_script,
    service_worker,
    speculation_rules,
    stylesheet,
    ui_script,
    web_manifest,
)


async def terms_page(_: Request) -> Response:
    return cached_for_everyone(render_plain("terms.html"))


async def privacy_page(request: Request) -> Response:
    return cached_for_everyone(
        render_plain(
            "privacy.html",
            notion_create=getattr(request.app.state, "notion_create", False),
            twitter_post=getattr(request.app.state, "twitter_post", False),
            twitter_engage=getattr(request.app.state, "twitter_engage", False),
            drop_hours=getattr(request.app.state, "drop_hours", 24),
            terminal_days=getattr(request.app.state, "terminal_days", 180),
            terminal_rows=getattr(request.app.state, "terminal_rows", 20_000),
        )
    )


# robots.txt, /sitemap.xml and /llms.txt. Public pages are the homepage, the legal pages and
# every SITE_PAGES entry; the assets they load stay crawlable so search engines can render
# them. Signed-in pages are listed as disallowed (they also say noindex themselves).
PUBLIC_PATHS = (
    "/robots.txt",
    "/privacy",
    "/terms",
    # Allowed although it says noindex: a crawler must fetch the page to see that.
    "/login",
    "/llms.txt",
    "/sitemap.xml",
    # Public instructions a coding agent fetches to set a computer up (terminal/feature.py).
    "/terminal/setup.md",
    "/terminal/install.sh",
)
PUBLIC_ASSETS = (
    "/app.css",
    "/ui.js",
    "/confirm.js",
    "/observability.js",
    "/push.js",
    "/sw.js",
    "/fonts/",
    "/icons/",
    "/favicon.svg",
    "/favicon.ico",
    "/apple-touch-icon.png",
    "/manifest.webmanifest",
)
# Every route a signed-in person (or a device) uses. A prefix covers what is under it, e.g.
# /connect also covers /connections. tests/test_site_seo.py checks every GET route is either
# public or listed here.
PRIVATE_PREFIXES = (
    "/overview",
    "/inbox",
    # Signed-in pages name it in a header; crawlers have no use for it.
    "/speculation-rules.json",
    "/files",
    "/browse",
    "/access",
    "/picker/",
    "/grant",
    "/revoke",
    "/connect",
    "/notion/",
    "/onedrive/",
    "/twitter/",
    "/requests",
    "/tasks",
    "/handoff",
    "/sharing",
    "/shared",
    "/drops/",
    "/first-reads/",
    "/bridge",
    "/push/",
    "/roles/",
    "/activity",
    "/keys",
    "/settings",
    "/admin",
    "/terminal",
    "/device",
    "/auth/",
    "/logout",
    "/oauth/authorize",
    "/oauth/continue",
    "/oauth/grants/",
    "/oauth/done",
    "/api/",
    "/internal/",
    "/health",
    "/readyz",
)
# Allowed on purpose: the MCP endpoint and its OAuth discovery, registration and token
# addresses. Assistants' own backends fetch those, and some agents honour robots.txt for
# user-initiated requests; nothing there is a page to index (they answer JSON, not HTML).
# Prefixes on purpose: "/mcp" also keeps /mcp/role/<role> open. A new route that starts
# with one of these (e.g. /mcp-admin) would be crawlable too, so name it differently or list
# it in PRIVATE_PREFIXES (a longer Disallow wins).
MACHINE_PATHS = ("/mcp", "/.well-known/", "/oauth/register", "/oauth/token")
#
# Search and AI-answer crawlers named outright, in the same group as "*", so one list of
# rules applies to all of them.
AI_CRAWLERS = (
    "GPTBot",
    "OAI-SearchBot",
    "ChatGPT-User",
    "PerplexityBot",
    "ClaudeBot",
    "Claude-SearchBot",
    "Google-Extended",
    "Applebot-Extended",
)
# lastmod in the sitemap for the pages not in SITE_PAGES. Move each when that page's text
# changes: HOME_UPDATED for home.html, LEGAL_UPDATED for privacy.html and terms.html.
HOME_UPDATED = dt.date(2026, 12, 31)
LEGAL_UPDATED = dt.date(2026, 12, 31)


def _site_base() -> str:
    site: Any = _env.globals["site"]
    return str(site["base_url"])


def robots(_: Request) -> Response:
    lines = ["# Bot RBAC: the public pages and guides are open to every crawler.", ""]
    lines += [f"User-agent: {agent}" for agent in ("*", *AI_CRAWLERS)]
    lines.append("Allow: /$")
    public = [
        *PUBLIC_PATHS,
        *(p.path for p in site_registry.SITE_PAGES),
        *PUBLIC_ASSETS,
        *MACHINE_PATHS,
    ]
    # Allow lines come first: Google takes the longest match (Allow: /terminal/setup.md
    # beats Disallow: /terminal), and parsers that take the first match agree.
    lines += [f"Allow: {path}" for path in dict.fromkeys(public)]
    lines += [f"Disallow: {prefix}" for prefix in PRIVATE_PREFIXES]
    # Anything not named above stays closed: a new route is private until it is listed.
    lines.append("Disallow: /")
    base = _site_base()
    if base:
        lines += ["", f"Sitemap: {base}/sitemap.xml"]
    return cached_for_everyone(
        Response("\n".join(lines) + "\n", media_type="text/plain; charset=utf-8")
    )


def sitemap_entries() -> list[tuple[str, dt.date]]:
    """(path, last modified) for every indexable page. /login is left out: it says noindex."""
    entries = [("/", HOME_UPDATED), ("/privacy", LEGAL_UPDATED), ("/terms", LEGAL_UPDATED)]
    entries += [(p.path, p.updated) for p in site_registry.SITE_PAGES]
    return list(dict(entries).items())


def sitemap(_: Request) -> Response:
    # A sitemap needs absolute addresses; a copy with no APP_BASE_URL has none to give.
    base = _site_base()
    if not base:
        return PlainTextResponse("No sitemap: APP_BASE_URL is not set.\n", 404)
    urls = "".join(
        f"<url><loc>{xml_escape(base + path)}</loc><lastmod>{day.isoformat()}</lastmod></url>"
        for path, day in sitemap_entries()
    )
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>\n'
    )
    return Response(body, media_type="application/xml", headers={"cache-control": "no-cache"})


def llms_txt(_: Request) -> Response:
    """A plain summary of the product for AI search engines (llmstxt.org)."""
    body = _env.get_template("llms_site.txt").render(
        site_pages=site_registry.SITE_PAGES, faq=site_registry.faq_items()
    )
    return cached_for_everyone(Response(body, media_type="text/markdown; charset=utf-8"))


SECURITY_TXT_DAYS = 90


def security_txt(_: Request) -> Response:
    """Where to report a security problem (RFC 9116). The file must name a contact and an
    end date, so a copy with neither a GitHub repository nor CONTACT_EMAIL has none."""
    site: Any = _env.globals["site"]
    repo = str(site["repo_url"])
    contacts = []
    if repo.lower().startswith("https://github.com/"):
        contacts.append(f"{repo}/security/advisories/new")
    if site.get("contact"):
        contacts.append(f"mailto:{site['contact']}")
    if not contacts:
        return PlainTextResponse("No security contact: CONTACT_EMAIL is not set.\n", 404)
    ends = dt.datetime.now(dt.UTC) + dt.timedelta(days=SECURITY_TXT_DAYS)
    lines = [f"Contact: {contact}" for contact in contacts]
    lines.append(f"Expires: {ends:%Y-%m-%dT00:00:00Z}")
    lines.append("Preferred-Languages: en")
    base = _site_base()
    if base:
        lines.append(f"Canonical: {base}/.well-known/security.txt")
        lines.append(f"Policy: {base}/docs/security#report")
    return cached_for_everyone(
        Response("\n".join(lines) + "\n", media_type="text/plain; charset=utf-8")
    )


def legal_routes() -> list[Route]:
    """Public pages and assets. Google's OAuth screen links to /terms and /privacy."""
    return [
        Route("/terms", terms_page, methods=["GET"]),
        Route("/privacy", privacy_page, methods=["GET"]),
        Route("/favicon.ico", favicon, methods=["GET"]),
        Route("/favicon.svg", favicon, methods=["GET"]),
        Route("/robots.txt", robots, methods=["GET"]),
        Route("/sitemap.xml", sitemap, methods=["GET"]),
        Route("/llms.txt", llms_txt, methods=["GET"]),
        Route("/.well-known/security.txt", security_txt, methods=["GET"]),
        Route("/app.css", stylesheet, methods=["GET"]),
        Route("/speculation-rules.json", speculation_rules, methods=["GET"]),
        Route("/ui.js", ui_script, methods=["GET"]),
        Route("/observability.js", observability_script, methods=["GET"]),
        Route("/fonts/{name}", font_asset, methods=["GET"]),
        Route("/push.js", push_script, methods=["GET"]),
        Route("/sw.js", service_worker, methods=["GET"]),
        Route("/manifest.webmanifest", web_manifest, methods=["GET"]),
        Route("/icons/{name}", icon_asset, methods=["GET"]),
        Route("/apple-touch-icon.png", apple_touch_icon, methods=["GET"]),
        *site_routes(),
    ]

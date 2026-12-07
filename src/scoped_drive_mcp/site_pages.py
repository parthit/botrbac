"""Public content pages: the guides, FAQ and about page anyone can read without signing in.

One list, SITE_PAGES, says which pages exist. The routes, the sitemap, robots.txt and each
page's head (title, description, canonical address, structured data) are all built from it,
so a page added here is served, listed and crawlable in one step.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route


@dataclass(frozen=True)
class SitePage:
    path: str  # served address, e.g. "/docs/roles"
    template: str  # Jinja template under templates/, e.g. "site/roles.html"
    title: str  # <title> text before " · Bot RBAC"; keep the whole title under about 60 chars
    description: str  # meta description, 120 to 160 characters
    updated: dt.date  # shown on the page and used as the sitemap's lastmod
    nav_label: str = ""  # label in the guides menu; empty keeps it out of the menu


SITE_PAGES: list[SitePage] = []


def page_for(path: str) -> SitePage | None:
    return next((p for p in SITE_PAGES if p.path == path), None)


def site_routes() -> list[Route]:
    # Imported here: dashboard imports this module for the sitemap.
    from .dashboard import render_plain

    def handler(page: SitePage):  # type: ignore[no-untyped-def]
        async def endpoint(_: Request) -> Response:
            return render_plain(page.template, page=page, site_pages=SITE_PAGES)

        return endpoint

    return [Route(p.path, handler(p), methods=["GET"]) for p in SITE_PAGES]

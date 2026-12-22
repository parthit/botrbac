"""The files bundled under templates/ that are served as they are: CSS, scripts, fonts,
icons, the web manifest and the prefetch rules.

Each is answered with an ETag; asked for by its versioned URL (`asset_url`) it is
immutable, so browsers and the CDN keep it. Nothing here needs a session.
"""

import functools
import hashlib
import json
from pathlib import Path

from starlette.requests import Request
from starlette.responses import Response

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


@functools.lru_cache(maxsize=16)
def _asset(name: str) -> tuple[bytes, str]:
    data = (TEMPLATES_DIR / name).read_bytes()
    return data, '"' + hashlib.sha256(data).hexdigest()[:32] + '"'


# A page links its CSS and JS as /app.css?v=<hash of the file>. That URL can only ever
# mean those bytes, so the browser keeps it for a year without asking again, and the CDN
# (s-maxage) answers for it without starting the function.
IMMUTABLE = "public, max-age=31536000, s-maxage=31536000, immutable"
# Fonts never change under the same name.
FONT_CACHE = "public, max-age=2592000, s-maxage=2592000"


def _version(etag: str) -> str:
    return etag.strip('"')[:16]


def asset_url(name: str) -> str:
    """The versioned URL for a bundled CSS or JS file (a Jinja global)."""
    if name == CONFIRM_JS_NAME:
        return f"/{name}?v={_version(CONFIRM_JS_ETAG)}"
    return f"/{name}?v={_version(_asset(name)[1])}"


def _bytes_response(
    request: Request, data: bytes, etag: str, media: str, cache: str = "no-cache"
) -> Response:
    """A bundled asset. Asked for by its versioned URL it is immutable. Asked for any
    other way (no `v`, or the `v` of another deployment) it is `no-cache`: the browser may
    keep it but revalidates with the ETag, so it never shows one deployment's page with
    another's CSS."""
    if request.query_params.get("v") == _version(etag):
        cache = IMMUTABLE
    headers = {"etag": etag, "cache-control": cache}
    if etag in (request.headers.get("if-none-match") or ""):
        return Response(status_code=304, headers=headers)
    return Response(data, media_type=media, headers=headers)


def _file_response(request: Request, name: str, media: str, cache: str = "no-cache") -> Response:
    data, etag = _asset(name)
    return _bytes_response(request, data, etag, media, cache)


# Asks before a form marked data-confirm is sent. ui.js asks itself on background
# (data-async) forms, and lends its in-page dialog when it loaded; otherwise this falls
# back to the browser's own confirm().
CONFIRM_JS_NAME = "confirm.js"
CONFIRM_JS = (
    b"document.addEventListener('submit',function(e){"
    b"var f=e.target;if(!f||!f.getAttribute)return;"
    b"if(window.__asyncForms&&f.hasAttribute('data-async'))return;"
    b"var m=f.getAttribute('data-confirm');if(!m)return;"
    b"if(f.__confirmed){f.__confirmed=false;return;}"
    b"e.preventDefault();var s=e.submitter;"
    b"var ask=window.__askConfirm||function(x){"
    b"return Promise.resolve(window.confirm(x.getAttribute('data-confirm')));};"
    b"ask(f).then(function(ok){if(!ok)return;f.__confirmed=true;"
    b"if(f.requestSubmit)f.requestSubmit(s||undefined);else f.submit();});});"
)
CONFIRM_JS_ETAG = '"' + hashlib.sha256(CONFIRM_JS).hexdigest()[:32] + '"'


def confirm_script(request: Request) -> Response:
    return _bytes_response(request, CONFIRM_JS, CONFIRM_JS_ETAG, "text/javascript; charset=utf-8")


def favicon(_: Request) -> Response:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" role="img">'
        '<rect width="64" height="64" rx="14" fill="#f6f2ea"/>'
        '<g transform="translate(3.8 4.975) scale(2.35)">'
        '<path id="scoped-mark" fill="#1e1915" fill-rule="evenodd" '
        'd="M5 20V10a7 7 0 0 1 14 0v10h-3.2V10a3.8 3.8 0 0 0-7.6 0v10H5z"/>'
        "</g></svg>"
    )
    return Response(svg, media_type="image/svg+xml")


_FONT_FILES = {
    "geist-400.woff2": "fonts/geist-400.woff2",
    "geist-500.woff2": "fonts/geist-500.woff2",
    "geist-600.woff2": "fonts/geist-600.woff2",
    "geist-mono-500.woff2": "fonts/geist-mono-500.woff2",
}


def font_asset(request: Request) -> Response:
    rel = _FONT_FILES.get(request.path_params["name"])
    if rel is None:
        return Response(status_code=404)
    # Font files never change under the same name.
    return _file_response(request, rel, "font/woff2", FONT_CACHE)


def stylesheet(request: Request) -> Response:
    return _file_response(request, "app.css", "text/css; charset=utf-8")


def ui_script(request: Request) -> Response:
    return _file_response(request, "ui.js", "text/javascript; charset=utf-8")


def observability_script(request: Request) -> Response:
    return _file_response(request, "observability.js", "text/javascript; charset=utf-8")


def push_script(request: Request) -> Response:
    return _file_response(request, "push.js", "text/javascript; charset=utf-8")


def service_worker(request: Request) -> Response:
    # Served from the root so it may show notifications for the whole site. Browsers check
    # it for changes themselves; no-cache keeps a new deployment's copy from waiting.
    return _file_response(request, "sw.js", "text/javascript; charset=utf-8")


_ICON_FILES = {
    "icon-192.png": "icons/icon-192.png",
    "icon-512.png": "icons/icon-512.png",
    "apple-touch-icon.png": "icons/apple-touch-icon.png",
    # The share preview for links to the home page (og:image, twitter:image).
    "og-image.png": "icons/og-image.png",
}


def icon_asset(request: Request) -> Response:
    rel = _ICON_FILES.get(request.path_params["name"])
    if rel is None:
        return Response(status_code=404)
    return _file_response(request, rel, "image/png", FONT_CACHE)


def apple_touch_icon(request: Request) -> Response:
    # iOS asks for this address itself when a page is added to the Home Screen.
    return _file_response(request, "icons/apple-touch-icon.png", "image/png", FONT_CACHE)


# Lets a phone add the dashboard to its Home Screen. On iPhone and iPad that is where
# push notifications work (iOS 16.4 and later): Safari tabs cannot receive them.
MANIFEST = json.dumps(
    {
        "name": "Bot RBAC",
        "short_name": "Bot RBAC",
        "id": "/inbox",
        "start_url": "/inbox",
        "scope": "/",
        "display": "standalone",
        "background_color": "#f6f2ea",
        "theme_color": "#f6f2ea",
        "icons": [
            {"src": "/icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
            {
                "src": "/icons/icon-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            },
        ],
    },
    separators=(",", ":"),
).encode()
MANIFEST_ETAG = '"' + hashlib.sha256(MANIFEST).hexdigest()[:32] + '"'


def web_manifest(request: Request) -> Response:
    return _bytes_response(request, MANIFEST, MANIFEST_ETAG, "application/manifest+json")


# Chromium fetches a dashboard page while the pointer rests on its menu item or tab, so the
# click shows it at once. Only the header menu and page tabs: plain GET pages with no side
# effects. Sent as a Speculation-Rules header naming this file, so the page needs no inline
# script and the CSP stays as it is. A POST clears what was fetched (Clear-Site-Data
# "prefetchCache"), so a page fetched before a change is not shown after it.
SPECULATION_RULES = json.dumps(
    {
        "prefetch": [
            {
                "where": {
                    "and": [
                        {"href_matches": "/*"},
                        {
                            "selector_matches": "#site-nav > a[href], "
                            ".nav-more-menu a[href], main nav.tabs a[href]"
                        },
                        {"not": {"selector_matches": "a[href^='#']"}},
                    ]
                },
                "eagerness": "moderate",
            }
        ]
    },
    separators=(",", ":"),
).encode()
SPECULATION_RULES_ETAG = '"' + hashlib.sha256(SPECULATION_RULES).hexdigest()[:32] + '"'
SPECULATION_RULES_URL = "/speculation-rules.json?v=" + SPECULATION_RULES_ETAG.strip('"')[:16]


def speculation_rules(request: Request) -> Response:
    return _bytes_response(
        request,
        SPECULATION_RULES,
        SPECULATION_RULES_ETAG,
        "application/speculationrules+json",
    )

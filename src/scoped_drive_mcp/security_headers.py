"""Response headers every page gets: the content security policies, the other security
headers and the two middlewares that add them (and time each answer).

`STRICT_CSP` is the default; pages that open the Google Picker or send held files
straight to the store get a wider one from `rendering.render`. The dashboard and the app
around it are both wrapped in `SecurityHeadersMiddleware`; a header that is already there
stays as it is.
"""

import logging
import time

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .drop_storage import BLOB_API_HOST, BLOB_API_PATH

# The name these lines were always logged under (they moved here from dashboard.py).
logger = logging.getLogger("scoped_drive_mcp.dashboard")

# Connect Notion posts a form that redirects to Notion's consent screen, which may pass
# through Notion's sign-in. form-action is checked along that redirect chain.
NOTION_FORM_HOSTS = b"https://api.notion.com https://www.notion.so https://app.notion.com"
# Connect OneDrive does the same with Microsoft's sign-in (personal accounts pass through
# login.live.com).
MICROSOFT_FORM_HOSTS = b"https://login.microsoftonline.com https://login.live.com"
# Connect X does the same with X's consent screen (older links still use twitter.com).
TWITTER_FORM_HOSTS = b"https://x.com https://twitter.com https://api.x.com"

# Connect Link does the same with Link's sign-in, and "Open in Link" with a purchase.
LINK_FORM_HOSTS = b"https://link.com https://*.link.com"

# Every page: scripts and everything else only from this site. Sign-in forms redirect to
# Google, which form-action checks along the redirect chain. frame-ancestors stays none
# so this site is not embedded.
STRICT_CSP = (
    b"default-src 'self'; "
    b"script-src 'self'; "
    b"style-src 'self' 'unsafe-inline'; "
    b"img-src 'self' data:; "
    b"connect-src 'self'; "
    b"frame-src 'none'; "
    b"worker-src 'self'; "
    b"form-action 'self' https://accounts.google.com "
    + NOTION_FORM_HOSTS
    + b" "
    + MICROSOFT_FORM_HOSTS
    + b" "
    + TWITTER_FORM_HOSTS
    + b" "
    + LINK_FORM_HOSTS
    + b"; "
    b"frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
)
# Only pages that can open the Google Picker (PICKER_TEMPLATES): it loads api.js from
# apis.google.com (that script evaluates code), then opens Drive in a frame.
PICKER_CSP = (
    b"default-src 'self'; "
    b"script-src 'self' https://apis.google.com https://www.gstatic.com 'unsafe-eval'; "
    b"style-src 'self' 'unsafe-inline'; "
    b"img-src 'self' data: https://*.googleusercontent.com https://*.gstatic.com; "
    b"connect-src 'self' https://www.googleapis.com https://content.googleapis.com; "
    b"frame-src https://docs.google.com https://drive.google.com https://accounts.google.com "
    b"https://content.googleapis.com https://*.google.com https://*.googleusercontent.com; "
    b"worker-src 'self' blob:; "
    b"form-action 'self' https://accounts.google.com; "
    b"frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
)
# Sharing → Shared with me when the browser sends and fetches held files straight to and
# from Vercel Blob (drop_storage.BlobSigner): uploads go to the Blob API (that path only),
# downloads come from this deployment's own private store. Same as STRICT_CSP otherwise.
_CONNECT_SELF = b"connect-src 'self'; "
# The replace below must match, or the page would block its own uploads silently.
assert _CONNECT_SELF in STRICT_CSP, "STRICT_CSP lost its connect-src 'self'"


def direct_drop_csp(store_host: str) -> str:
    """`store_host` is the connected store's own host: no other store is allowed."""
    connect = f"https://{BLOB_API_HOST}{BLOB_API_PATH} https://{store_host}".encode()
    return STRICT_CSP.replace(_CONNECT_SELF, b"connect-src 'self' " + connect + b"; ").decode()


# Templates with a picker button (#pick-drive or [data-pick]). They get PICKER_CSP when
# the picker is configured (render's `picker_ready`); every other response gets STRICT_CSP.
PICKER_TEMPLATES = frozenset({"browse.html", "access.html", "request.html"})

PERMISSIONS_POLICY = (
    b"accelerometer=(), camera=(), display-capture=(), geolocation=(), gyroscope=(), "
    b"magnetometer=(), microphone=(), midi=(), payment=(), usb=()"
)

SECURITY_HEADERS = [
    (b"x-frame-options", b"DENY"),
    (b"x-content-type-options", b"nosniff"),
    # Other sites get only this site's origin, never a path (so ids in URLs such as
    # /requests/<id> stay here), and nothing over a downgrade to http. Google needs
    # that origin: a Picker API key restricted to this website is checked against the
    # Referer, and `same-origin` sent none, so Google rejected the key.
    # `no-referrer` would also break forms: browsers then send `Origin: null` on HTML
    # form POSTs, which check_csrf rejects (Sign out would fail).
    (b"referrer-policy", b"strict-origin-when-cross-origin"),
    (b"cache-control", b"no-store"),
    # No page here uses the camera, microphone, location or the other device features,
    # so no script on one (or in a frame, were one ever allowed) can ask for them.
    (b"permissions-policy", PERMISSIONS_POLICY),
    # A response that already carries a policy (a Picker page) keeps it.
    (b"content-security-policy", STRICT_CSP),
]


# A window this site did not open cannot hold on to one of its pages (or the reverse),
# while Google's Picker and sign-in, which this site opens itself, still can.
OPENER_POLICY = (b"cross-origin-opener-policy", b"same-origin-allow-popups")
# Not sent on the way through connecting an app. ChatGPT and others open /oauth/authorize
# in a window of their own and watch it: with the header their hold on it is cut, and they
# take the person to have closed it. Sign-in and connecting Drive are part of that way.
_OPENED_BY_APPS = ("/oauth/", "/login", "/auth/", "/connect")


def _keeps_opener(path: str) -> bool:
    if path.startswith("/connections"):
        return False
    return path.startswith(_OPENED_BY_APPS)


# Two years, the value browsers' preload lists expect. Only sent over HTTPS deployments.
HSTS_HEADER = (b"strict-transport-security", b"max-age=63072000; includeSubDomains")


# Only the prefetched pages (see SPECULATION_RULES); cookies, storage and the cache stay.
PREFETCH_CLEAR_HEADER = (b"clear-site-data", b'"prefetchCache"')


def _is_api(path: str) -> bool:
    """Paths assistants and programs call, where a browser hint means nothing."""
    return path.startswith(("/mcp", "/api/", "/oauth/token", "/oauth/register", "/internal/"))


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp, *, hsts: bool = False):
        self.app = app
        self.hsts = hsts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                # Pages are never cached. A static asset sets its own policy and keeps it.
                # A header that is already there stays as it is, so wrapping both the
                # dashboard and the app around it does not send anything twice.
                present = {key.lower() for key, _ in headers}
                headers += [item for item in SECURITY_HEADERS if item[0] not in present]
                path = scope.get("path", "")
                if OPENER_POLICY[0] not in present and not _keeps_opener(path):
                    headers.append(OPENER_POLICY)
                if self.hsts and HSTS_HEADER[0] not in present:
                    headers.append(HSTS_HEADER)
                if (
                    scope.get("method") == "POST"
                    and not _is_api(scope.get("path", ""))
                    and PREFETCH_CLEAR_HEADER[0] not in present
                ):
                    # A change was made: pages the browser prefetched before it are stale.
                    headers.append(PREFETCH_CLEAR_HEADER)
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


# A page should answer well inside a second. One that takes longer is logged (path only:
# a query string can hold search text), so slow pages show up without being hunted for.
SLOW_REQUEST_MS = 1000.0


class TimingMiddleware:
    """Says how long the app took to start answering, in a Server-Timing header (shown
    in the browser's network panel), and logs the pages that were slow."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()

        async def send_timed(message: Message) -> None:
            if message["type"] == "http.response.start":
                took = (time.perf_counter() - started) * 1000
                headers = list(message.get("headers") or [])
                headers.append((b"server-timing", f"app;dur={took:.0f}".encode()))
                message["headers"] = headers
                # Pages only: a tool call on /mcp that reads a large file is not a page.
                is_page = any(
                    key.lower() == b"content-type" and value.startswith(b"text/html")
                    for key, value in headers
                )
                if is_page and took >= SLOW_REQUEST_MS:
                    logger.info(
                        "slow page: %s %s took %.0f ms",
                        scope.get("method", ""),
                        scope.get("path", ""),
                        took,
                    )
            await send(message)

        await self.app(scope, receive, send_timed)

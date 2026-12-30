"""One connection pool per API host (Notion, Microsoft Graph, X), kept across requests.

Each call to those services makes its own `httpx.Client`, with that call's token in its
headers. The clients share one pool of open connections, so a page or a tool call does not
start with a TLS handshake.

What the pool holds is connections, never credentials: the token travels in each
request's own Authorization header, set on the per-call client. So sharing it between
people is no different from two people's requests going out through the same server.

`close()` on a client closes its transport; the shared one ignores that, so one call
finishing never closes the connections another call is using. httpx's pool is
thread-safe, so parallel lookups can use it at once.
"""

import threading
import urllib.request
from functools import cached_property

import httpx

from .observability import upstream_call

# Written down rather than left to httpx's defaults: up to 20 idle connections per pool are
# kept for 30 s, enough for a page's parallel lookups and the next page after it.
LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=30.0)


class SharedTransport(httpx.BaseTransport):
    """An `httpx.HTTPTransport` that outlives the clients using it.

    A client given a transport skips httpx's own reading of HTTP_PROXY, HTTPS_PROXY,
    ALL_PROXY and NO_PROXY, so this reads them itself (as urllib does, which is what httpx
    follows) and keeps one pool per proxy. Without it, a deployment behind an egress
    proxy would quietly send these calls around it. They are read once, at import (the
    connections themselves are opened on first use): a change to them takes a restart,
    as for the rest of the settings.
    `close()` does nothing, so the pools last as long as the process."""

    def __init__(self, service: str = "") -> None:
        # What its calls are timed as, when the host alone does not say (Outlook and OneDrive
        # are both graph.microsoft.com).
        self._service = service
        env = urllib.request.getproxies_environment()
        # NO_PROXY too, so every proxy setting is the one the process started with.
        self._env = env
        self._build = threading.Lock()

    # The pools are built the first time a call goes out, not at import: each one makes a
    # TLS context (about 25 ms), and a cold start that never calls Notion, Graph, X or
    # Gmail should not pay for four of them. The proxy settings were read above, at import.
    @cached_property
    def _inner(self) -> httpx.BaseTransport:
        with self._build:
            # Another thread may have built it while this one waited.
            made = self.__dict__.get("_inner")
            return made if made is not None else httpx.HTTPTransport(limits=LIMITS)

    @cached_property
    def _proxied(self) -> dict[str, httpx.BaseTransport]:
        with self._build:
            made = self.__dict__.get("_proxied")
            if made is not None:
                return made
            return {
                scheme: httpx.HTTPTransport(proxy=self._env[scheme], limits=LIMITS)
                for scheme in ("http", "https", "all")
                if self._env.get(scheme)
            }

    def transport_for(self, url: httpx.URL) -> httpx.BaseTransport:
        """The pool a request to `url` goes through: its proxy, unless NO_PROXY names it."""
        # With its port when the address names one, so a NO_PROXY entry such as
        # "host:8443" matches only that port, as urllib reads it.
        target = url.host if url.port is None else f"{url.host}:{url.port}"
        # typeshed does not list urllib's proxy_bypass_environment.
        if not self._proxied or urllib.request.proxy_bypass_environment(target, self._env):  # type: ignore[attr-defined]
            return self._inner
        return self._proxied.get(url.scheme) or self._proxied.get("all") or self._inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        with upstream_call(
            self._service or request.url.host
        ):  # timed for the request's metric line
            return self.transport_for(request.url).handle_request(request)

    def close(self) -> None:
        """Left open on purpose: other clients are using it."""

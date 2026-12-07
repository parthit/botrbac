"""One connection pool per API host (Notion, Microsoft Graph, X), kept across requests.

Each call to those services used to build a new `httpx.Client`, which also built a new
TLS context and opened a new connection: a TLS handshake before every request, on every
page and tool call. The clients are still made per call, with that call's token in their
headers, but they now share one pool of open connections.

What the pool holds is connections, never credentials: the token travels in each
request's own Authorization header, set on the per-call client. So sharing it between
people is no different from two people's requests going out through the same server.

`close()` on a client closes its transport; the shared one ignores that, so one call
finishing never closes the connections another call is using. httpx's pool is
thread-safe, so parallel lookups can use it at once.
"""

import httpx


class SharedTransport(httpx.BaseTransport):
    """An `httpx.HTTPTransport` that outlives the clients using it."""

    def __init__(self) -> None:
        self._inner = httpx.HTTPTransport()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return self._inner.handle_request(request)

    def close(self) -> None:
        """Left open on purpose: other clients are using it."""

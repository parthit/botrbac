"""Fixed-window rate limits backed by the same key/value store as the rest of the app.

Memory, Redis and Postgres all implement `incr`, so the counter is shared across
instances when the deployment has a real store. A store error fails open: a
limiter outage must not take down sign-in or `/mcp`.
"""

import hashlib
import ipaddress
import logging
import os
import time
from collections.abc import Callable, Iterable, Mapping

import anyio.to_thread
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .auth import current_principal

logger = logging.getLogger(__name__)


def trusted_proxy_hops() -> int:
    """How many proxies in front of this server add to X-Forwarded-For.

    TRUSTED_PROXY_HOPS when set. Otherwise 1 on Vercel, which replaces the header with the
    caller's address, and 0 elsewhere: the header is then whatever the caller typed."""
    raw = os.environ.get("TRUSTED_PROXY_HOPS", "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            _warn_once("bad-hops", "TRUSTED_PROXY_HOPS is not a number; using 0")
            return 0
    return 1 if os.environ.get("VERCEL") else 0


_warned: set[str] = set()


def _warn_once(key: str, message: str) -> None:
    if key not in _warned:
        _warned.add(key)
        logger.warning(message)


def client_ip(headers: list[tuple[bytes, bytes]], fallback: str) -> str:
    """The caller's address: the socket peer, or the X-Forwarded-For entry written by the
    outermost proxy this deployment trusts. Entries to the left of that one come from the
    caller and are ignored, so a made-up address does not get its own rate-limit bucket."""
    hops = trusted_proxy_hops()
    if hops:
        chain = [
            part.strip()
            for key, value in headers
            if key.lower() == b"x-forwarded-for"
            for part in value.decode("latin-1", "replace").split(",")
            if part.strip()
        ]
        if len(chain) >= hops:
            return chain[-hops][:80]
        # The proxy this deployment trusts did not write the header. Every caller then
        # shares the proxy's own address, so say so once instead of failing quietly.
        _warn_once(
            "short-xff",
            "X-Forwarded-For has fewer entries than TRUSTED_PROXY_HOPS expects, so rate "
            "limits use the socket address.",
        )
    elif any(key.lower() == b"x-forwarded-for" for key, _ in headers):
        # Behind a reverse proxy every caller then shares the proxy's address, and one
        # of them can use up the limit for all. Said once, so the log is not flooded.
        _warn_once(
            "ignored-xff",
            "X-Forwarded-For is present but ignored, so rate limits use the socket address. "
            "Behind a reverse proxy, set TRUSTED_PROXY_HOPS to the number of proxies.",
        )
    return (fallback or "unknown")[:80]


def address_bucket(address: str) -> str:
    """The rate-limit bucket for one address. An IPv6 caller usually holds a whole /64
    and can pick a new address from it for every request, so IPv6 is counted per /64. An
    IPv4-mapped IPv6 address counts as the IPv4 address it carries. Anything that is not
    an address (a test client's "testclient", "unknown") is used as it is."""
    try:
        parsed = ipaddress.ip_address(address.strip().strip("[]"))
    except ValueError:
        return address
    if isinstance(parsed, ipaddress.IPv6Address):
        if parsed.ipv4_mapped is not None:
            return str(parsed.ipv4_mapped)
        network = ipaddress.IPv6Network((int(parsed) >> 64 << 64, 64))
        return str(network)
    return str(parsed)


def ip_identity(scope: Scope) -> str:
    host = "unknown"
    client = scope.get("client")
    if client:
        host = str(client[0])
    return "ip:" + address_bucket(client_ip(list(scope.get("headers") or []), host))


def principal_identity(_scope: Scope) -> str | None:
    """The caller `BearerAuthMiddleware` resolved, for a limiter placed inside it.

    Keyed on what stays the same while an app keeps working: its connection (OAuth grant
    id) or its `API_TOKENS` name. A raw bearer would not do: every OAuth refresh hands
    out a new access token, and each would start with a fresh allowance."""
    principal = current_principal.get()
    if principal is None:
        return None
    if principal.grant_id:
        return "g:" + principal.grant_id
    digest = hashlib.sha256(principal.token_name.encode()).hexdigest()[:24]
    return "k:" + digest


def account_identity(_scope: Scope) -> str | None:
    """The person a call acts for, whichever of their connections made it."""
    principal = current_principal.get()
    if principal is None or not principal.email:
        return None
    return "a:" + principal.email.strip().lower()


def _key(name: str, ident: str, window: int, now: float | None = None) -> str:
    bucket = int((now if now is not None else time.time()) // window)
    safe = "".join(ch for ch in ident if ch.isascii() and (ch.isalnum() or ch in ":-_@./"))
    if safe != ident or len(safe) > 80 or "@" in ident:
        # An address never stands in a key. So deleting the account, which takes every record
        # that holds the address, does not hand out a new allowance with it.
        # Dropping or cutting characters would give two identities (a+b@x and ab@x) one
        # counter, so one could use up the other's allowance. A hash keeps them apart.
        named = f"limit\x00{ident}".encode("utf-8", "surrogatepass")
        safe = "h:" + hashlib.sha256(named).hexdigest()[:40]
    safe = safe or "anon"
    return f"rl:{name}:{safe}:{bucket}"


def allow(
    store: object, name: str, ident: str, limit: int, window: int, now: float | None = None
) -> bool:
    """True when this identity is still inside the window. Fail open on store errors."""
    try:
        count = store.incr(_key(name, ident, window, now), ex=window + 5)  # type: ignore[attr-defined]
    except Exception:
        logger.warning("rate limit store failed for %s", name)
        return True
    return int(count) <= limit


class AccountLimiter:
    """Limits how fast one signed-in account may use the dashboard.

    A page load can cost several Google Drive calls, and everyone here shares one Google
    project's allowance, so one account (or a script holding its cookie) must not be able
    to use it up. Counted per account in the shared store. An account that went over is
    remembered here until its window ends, so refusing it costs no store call."""

    def __init__(self, store: object, *, window: int = 60, clock: Callable[[], float] = time.time):
        self.store = store
        self.window = window
        self.clock = clock
        self._over: dict[tuple[str, str], int] = {}

    def over(self, names: Iterable[str], email: str) -> bool:
        """Whether an earlier request in this window already went over. No store call."""
        now = int(self.clock() // self.window)
        return any(self._over.get((name, email)) == now for name in names)

    def allow(self, limits: Mapping[str, int], email: str) -> bool:
        """Count one request under each name in `limits`."""
        now = self.clock()
        ok = True
        for name, limit in limits.items():
            if not allow(self.store, name, email, limit, self.window, now):
                if len(self._over) > 1000:
                    self._over.clear()
                self._over[(name, email)] = int(now // self.window)
                ok = False
        return ok


class RateLimitApp:
    """ASGI wrapper that counts requests per caller. Over-limit requests get 429 JSON and
    never reach the inner app.

    Placed inside `BearerAuthMiddleware`, so it counts callers whose bearer was already
    accepted, per connection (`principal_identity`): one busy assistant does not throttle
    others behind the same address, and refreshing tokens does not reset the count.
    Callers with no resolved identity are counted per address.

    With `account_limit`, a call inside its connection's allowance is also counted for the
    person: everyone here shares one Google project's allowance, and one person may have
    many connections. A connection that is over its own limit does not use up the person's,
    so one looping app never locks out their others.
    """

    def __init__(
        self,
        app: ASGIApp,
        store: object,
        *,
        name: str,
        limit: int,
        window: int,
        identify: Callable[[Scope], str | None] = principal_identity,
        account_limit: int | None = None,
    ):
        self.app = app
        self.store = store
        self.name = name
        self.limit = limit
        self.window = window
        self.identify = identify
        self.account_limit = account_limit

    def _within(self, ident: str, account: str | None) -> bool:
        if not allow(self.store, self.name, ident, self.limit, self.window):
            return False
        if self.account_limit is None or account is None:
            return True
        return allow(self.store, f"{self.name}-acct", account, self.account_limit, self.window)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        ident = self.identify(scope) or ip_identity(scope)
        account = account_identity(scope) if self.account_limit is not None else None
        if await anyio.to_thread.run_sync(self._within, ident, account):
            await self.app(scope, receive, send)
            return
        await _too_many(send, self.window)


class AuthFailureLimitApp:
    """ASGI wrapper around `BearerAuthMiddleware` that limits rejected bearers per address.

    A made-up token cannot be told apart from a real one without asking the auth layer,
    so every request goes through to it. Only a 401 for a presented token that was refused
    is counted against the caller's address, and once that address used up its allowance
    those 401s become 429 (still carrying the challenge). A request with no token always
    gets its 401, so clients can always discover how to sign in. A valid token from the
    same address is never refused by this counter, so someone sending bad tokens from a
    shared address (an office NAT, a hosted assistant's egress) cannot lock out the
    others there.
    """

    def __init__(self, app: ASGIApp, store: object, *, name: str, limit: int, window: int):
        self.app = app
        self.store = store
        self.name = f"{name}-401"
        self.limit = limit
        self.window = window

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        ip = ip_identity(scope)
        swallowing = False

        async def watch(message: Message) -> None:
            nonlocal swallowing
            if swallowing:
                return
            if message["type"] == "http.response.start" and message["status"] == 401:
                challenge = _header(message, b"www-authenticate")
                # Only a presented token that was refused counts. A request with no token
                # is how a client discovers where to sign in, and it must keep getting the
                # 401 that says so, whatever anyone else at this address sends.
                if b"invalid_token" in challenge:
                    allowed = await anyio.to_thread.run_sync(
                        lambda: allow(self.store, self.name, ip, self.limit, self.window)
                    )
                    if not allowed:
                        swallowing = True
                        # Keep the challenge, so a client whose token simply expired still
                        # learns it should refresh.
                        await _too_many(send, self.window, challenge)
                        return
            await send(message)

        await self.app(scope, receive, watch)


def _header(message: Message, name: bytes) -> bytes:
    for key, value in message.get("headers") or []:
        if key.lower() == name:
            return bytes(value)
    return b""


async def _too_many(send: Send, window: int, challenge: bytes = b"") -> None:
    body = b'{"error":"rate_limited"}'
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
        (b"retry-after", str(window).encode()),
        (b"cache-control", b"no-store"),
    ]
    if challenge:
        headers.append((b"www-authenticate", challenge))
    await send({"type": "http.response.start", "status": 429, "headers": headers})
    await send({"type": "http.response.body", "body": body})

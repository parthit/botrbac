"""Link's OAuth exchange and the five API calls Bot RBAC makes (https://docs.link.com).

Link's scope `payment_methods.agentic` lets an app ask for purchases. The calls here are
the whole of what this server can do with it: create one request, read it (with or without
its card), ask the person to approve it, and cancel it. There is deliberately no call for
anything that spends without the person approving that one purchase in Link: no delegated
approval, no approval policy, no recurring purchase, no raising of an amount, no list of
the person's cards.

A card, a token or Link's own error text never goes into an exception, so none can reach
a log.
"""

import base64
import hashlib
import re
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlencode, urlsplit

import httpx

from ..httppool import SharedTransport

API_BASE = "https://api.link.com"
AUTHORIZE_URL = "https://login.link.com/auth"
TOKEN_URL = "https://login.link.com/auth/token"  # noqa: S105 - public endpoint, not a secret
REVOKE_URL = "https://login.link.com/auth/revoke"

SCOPE = "payment_methods.agentic"
SCOPES: tuple[str, ...] = (SCOPE,)
# A token with anything outside this is refused, ended at Link and not stored. Stripe adds
# userinfo:read to every registered app; Bot RBAC does not ask for it or use it.
ALLOWED_SCOPES: frozenset[str] = frozenset({SCOPE, "userinfo:read"})

_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
_CODE = re.compile(r"[a-z0-9_]{1,60}")


class LinkOAuthError(Exception):
    """The OAuth exchange with Link failed; the message is safe to show."""


class LinkOAuthUnavailableError(LinkOAuthError):
    """Link's token endpoint did not answer, or answered 429/5xx."""


class LinkApiError(Exception):
    """A Link API call failed. Whether it took effect is not known."""

    def __init__(self, status: int, code: str = "") -> None:
        super().__init__(f"Link returned {status} {code}".strip())
        self.status = status
        self.code = code


class LinkRefusedError(LinkApiError):
    """4xx: Link did not do it."""

    def __init__(self, status: int, code: str = "", about_buffer: bool = False) -> None:
        super().__init__(status, code)
        self.about_buffer = about_buffer


class LinkUnauthorizedError(LinkRefusedError):
    """401: the access token is no longer valid."""


class LinkRateLimitedError(LinkRefusedError):
    """429: too many requests, or one like it was just made."""


def normalize_scopes(raw: object) -> set[str]:
    """Link takes scopes separated by spaces or commas."""
    return set(re.split(r"[\s,]+", raw.strip())) - {""} if isinstance(raw, str) else set()


def scopes_acceptable(granted: set[str]) -> bool:
    return SCOPE in granted and granted <= ALLOWED_SCOPES


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def link_page(raw: object) -> str | None:
    """`raw` when it is a page of Link's own site, else None. The person is sent there to
    approve a purchase, so an address anywhere else is never followed."""
    if not isinstance(raw, str) or len(raw) > 2048 or not raw.isascii():
        return None
    if any(ch in raw for ch in "\\\r\n\t ") or not raw.startswith("https://"):
        return None
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return None
    host = parts.hostname or ""
    if port is not None or "@" in parts.netloc:
        return None
    return raw if host == "link.com" or host.endswith(".link.com") else None


def valid_request_id(raw: object) -> str | None:
    return raw if isinstance(raw, str) and _REQUEST_ID.fullmatch(raw) else None


@dataclass(frozen=True)
class LinkTokens:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: float
    scopes: set[str]
    # Link also granted data-source access, which was never asked for.
    extra: bool = False


class LinkOAuth:
    """Link's authorization-code flow for a registered (confidential) application."""

    # Shorter than the time a refresh is reserved for (service.REFRESH_LOCK_SECONDS).
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        publishable_key: str,
        redirect_uri: str,
        timeout: float = 10,
    ) -> None:
        self.client_id = client_id
        self._secret = client_secret
        self._key = publishable_key
        self.redirect_uri = redirect_uri
        self.timeout = timeout

    def authorization_url(self, state: str, challenge: str) -> str:
        params = {
            "key": self._key,
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return f"{AUTHORIZE_URL}?{urlencode(params)}"

    def _post(self, url: str, body: dict[str, str]) -> httpx.Response:
        return httpx.post(
            url,
            data={**body, "client_id": self.client_id, "client_secret": self._secret},
            headers={"Authorization": f"Bearer {self._key}"},
            timeout=self.timeout,
        )

    def _token_call(self, body: dict[str, str]) -> LinkTokens:
        try:
            resp = self._post(TOKEN_URL, body)
        except httpx.HTTPError:
            raise LinkOAuthUnavailableError("could not reach Link") from None
        if resp.status_code >= 500 or resp.status_code == 429:
            raise LinkOAuthUnavailableError("Link is not answering right now")
        if resp.status_code != 200:
            raise LinkOAuthError("Link refused the connection")
        try:
            data = resp.json()
            access, refresh = data["access_token"], data["refresh_token"]
            if not (isinstance(access, str) and access and isinstance(refresh, str) and refresh):
                raise ValueError
            return LinkTokens(
                access_token=access,
                refresh_token=refresh,
                # A minute early, so a call does not start with a token about to lapse.
                expires_at=time.time() + max(int(data.get("expires_in") or 3600) - 60, 0),
                scopes=normalize_scopes(data.get("scope")),
                extra=bool(data.get("authorization_details")),
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            raise LinkOAuthError("Link returned an unexpected response") from None

    def exchange_code(self, code: str, verifier: str) -> LinkTokens:
        return self._token_call(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri,
                "code_verifier": verifier,
            }
        )

    def refresh(self, refresh_token: str) -> LinkTokens:
        return self._token_call({"grant_type": "refresh_token", "refresh_token": refresh_token})

    def revoke(self, refresh_token: str) -> bool:
        """End the whole grant at Link. True only when Link confirms."""
        body = {"token": refresh_token, "token_type_hint": "refresh_token"}
        try:
            return self._post(REVOKE_URL, body).status_code == 200
        except httpx.HTTPError:
            return False


# When the page being built should stop waiting for Link (time.monotonic), if there is one.
_ENDS: ContextVar[float | None] = ContextVar("link_ends", default=None)
# A call that is started gets at least this long.
LEAST_SECONDS = 0.5


@contextmanager
def within(seconds: float) -> Iterator[None]:
    """Calls to Link's API, and waits for another call's token, end by then."""
    before = _ENDS.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        _ENDS.reset(before)


def time_left() -> float | None:
    """Seconds until `within` ends, or None where nothing is waiting."""
    ends = _ENDS.get()
    return None if ends is None else ends - time.monotonic()


class LinkApi(Protocol):
    def create(self, body: dict[str, Any]) -> dict[str, Any]: ...
    def request(self, request_id: str, card: bool = False) -> dict[str, Any]: ...
    def ask_approval(self, request_id: str) -> dict[str, Any]: ...
    def cancel(self, request_id: str) -> dict[str, Any]: ...


# Connections to api.link.com, shared by every HttpLinkApi (httppool.py).
_POOL = SharedTransport()


class HttpLinkApi:
    """Link's API with one person's access token. Redirects are never followed."""

    def __init__(self, access_token: str, timeout: float = 20) -> None:
        self._timeout = timeout
        self._client = httpx.Client(
            base_url=API_BASE,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=timeout,
            transport=_POOL,
            follow_redirects=False,
        )

    def close(self) -> None:
        self._client.close()

    def _send(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            left = time_left()
            timeout = self._timeout
            if left is not None:
                timeout = min(timeout, max(left, LEAST_SECONDS))
            resp = self._client.request(method, path, timeout=timeout, **kwargs)
        except httpx.HTTPError:
            raise LinkApiError(0, "unreachable") from None
        try:
            data = resp.json()
        except ValueError:
            data = None
        if resp.status_code in (200, 201):
            if not isinstance(data, dict):
                raise LinkApiError(resp.status_code, "bad_response")
            return data
        error = data.get("error") if isinstance(data, dict) else None
        error = error if isinstance(error, dict) else {}
        raw = error.get("code")
        code = raw if isinstance(raw, str) and _CODE.fullmatch(raw) else ""
        if resp.status_code == 401:
            raise LinkUnauthorizedError(401, code)
        if resp.status_code == 429:
            raise LinkRateLimitedError(429, code)
        if 400 <= resp.status_code < 500 and resp.status_code != 408:
            said = f"{error.get('param')} {error.get('message')}"
            raise LinkRefusedError(resp.status_code, code, about_buffer="buffer_amount" in said)
        raise LinkApiError(resp.status_code, code)

    @staticmethod
    def _path(request_id: str) -> str:
        if valid_request_id(request_id) is None:
            raise LinkApiError(0, "bad_id")
        return f"/spend_requests/{request_id}"

    def create(self, body: dict[str, Any]) -> dict[str, Any]:
        return self._send("POST", "/spend_requests", json=body)

    def request(self, request_id: str, card: bool = False) -> dict[str, Any]:
        params = {"include": "card"} if card else None
        return self._send("GET", self._path(request_id), params=params)

    def ask_approval(self, request_id: str) -> dict[str, Any]:
        return self._send("POST", self._path(request_id) + "/request_approval")

    def cancel(self, request_id: str) -> dict[str, Any]:
        return self._send("POST", self._path(request_id) + "/cancel")

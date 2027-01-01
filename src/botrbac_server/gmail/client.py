"""Gmail API: the OAuth exchange, the few read calls Bot RBAC makes, and reading a message.

Connecting Gmail is its own Google OAuth flow, with its own OAuth client
(GMAIL_OAUTH_CLIENT_ID), apart from sign-in and from Google Drive. Gmail's scopes are
restricted, so keeping them on a separate Google Cloud project leaves the Drive project's
verification untouched (docs/gmail.md). The scope asked for is `gmail.readonly`: it
reaches the whole mailbox, so it is the outer limit only. Bot RBAC's label allowlist
(chosen on Files → Gmail) is the inner limit assistants are held to.

A person who chooses "Let assistants write drafts" is also asked for `gmail.compose`, the
narrowest scope Google offers that can create a draft. Google lets that scope send mail
too; Bot RBAC has no call that does. The only write here is `create_draft`.

The calls are: the mailbox's address, its labels, a list of message ids (with a search
query and one label), one message, one thread, and creating one draft. Nothing here
sends, labels, moves or deletes mail, or changes or sends a draft.
"""

import base64
import contextlib
import html
import re
import time
from dataclasses import dataclass
from email.message import EmailMessage
from email.policy import SMTP
from html.parser import HTMLParser
from typing import Any, Protocol
from urllib.parse import urlencode

import httpx

from ..httppool import SharedTransport
from ..jsontext import json_object

API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 - public endpoint, not a secret
REVOKE_URL = "https://oauth2.googleapis.com/revoke"

READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
# Creating drafts. Asked for only when the person chooses "Let assistants write drafts".
# Google has no drafts-only scope: this one can also send, which Bot RBAC never does.
COMPOSE_SCOPE = "https://www.googleapis.com/auth/gmail.compose"
# What Connect Gmail asks Google for. Not openid or email: the mailbox's own address
# (users.getProfile) says whose it is.
SCOPES: tuple[str, ...] = (READONLY_SCOPE,)
DRAFT_SCOPES: tuple[str, ...] = (READONLY_SCOPE, COMPOSE_SCOPE)
# A token carrying anything outside this is refused, revoked and not stored. The sign-in
# scopes are tolerated because Google may add them back on the same token.
ALLOWED_SCOPES: frozenset[str] = frozenset(
    {
        READONLY_SCOPE,
        COMPOSE_SCOPE,
        "openid",
        "email",
        "https://www.googleapis.com/auth/userinfo.email",
    }
)

# Labels a message may carry that keep it unreadable whatever else it carries: spam is
# where mail written to steer an assistant most often lands, and trash is on its way out.
BLOCKED_LABELS: frozenset[str] = frozenset({"SPAM", "TRASH"})
# Gmail's own (system) labels that may be allowed, id -> the name shown. Only the Inbox:
# Sent, Starred, Important, Drafts, Unread, the categories and the rest stay refused.
# Allowing it lets assistants read every message received, strangers' mail included; a
# message archived out of the inbox stops being readable unless another allowed label
# covers it. BLOCKED_LABELS still win over it.
ALLOWABLE_SYSTEM_LABELS: dict[str, str] = {"INBOX": "Inbox"}

# A message, thread or label id: Gmail's are short and URL-safe.
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# The headers shown for a message. Everything in them is the sender's text.
HEADERS: tuple[str, ...] = ("From", "To", "Cc", "Date", "Subject")
# The headers a reply is built from: who to answer, and how to stay in the conversation.
REPLY_HEADERS: tuple[str, ...] = (
    "From",
    "Reply-To",
    "To",
    "Cc",
    "Subject",
    "Message-ID",
    "References",
)
# One part's body is decoded only up to this many bytes; a longer one is cut.
MAX_PART_BYTES = 2_000_000
# A header's value is cut to this many characters.
HEADER_CHARS = 500


class GmailOAuthError(Exception):
    """The OAuth exchange with Google failed; the message is safe to show."""


class GmailOAuthUnavailableError(GmailOAuthError):
    """Google's token endpoint did not answer, or answered 429/5xx."""


class GmailApiError(Exception):
    """A Gmail API call failed."""

    def __init__(self, status: int, code: str = "") -> None:
        super().__init__(f"Gmail returned {status} {code}".strip())
        self.status = status
        self.code = code


class GmailNotFoundError(GmailApiError):
    """Not found (or an id Gmail could not read)."""


class GmailUnauthorizedError(GmailApiError):
    """The access token is no longer valid (revoked at Google, or expired)."""


class GmailForbiddenError(GmailApiError):
    """403: this token may not make the call (a missing scope, or the API is off)."""


class GmailRateLimitedError(GmailApiError):
    """429: too many calls."""


def normalize_scopes(raw: object) -> set[str]:
    if not isinstance(raw, str):
        return set()
    return {s for s in raw.split() if s}


def scopes_acceptable(granted: set[str]) -> bool:
    """Google granted gmail.readonly, and nothing outside ALLOWED_SCOPES."""
    return READONLY_SCOPE in granted and granted <= ALLOWED_SCOPES


def can_draft(granted: set[str]) -> bool:
    """The connection may create drafts: the person granted gmail.compose too."""
    return scopes_acceptable(granted) and COMPOSE_SCOPE in granted


def valid_id(raw: object) -> str | None:
    """A Gmail message, thread or label id, or None."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    return text if _ID.fullmatch(text) else None


@dataclass(frozen=True)
class GmailTokens:
    access_token: str
    refresh_token: str | None
    expires_at: float
    scopes: str


class GoogleOAuth:
    """Google's OAuth 2.0 authorization-code flow, for a service with an OAuth client of its
    own: Gmail here, Google Calendar in google_calendar/client.py."""

    def __init__(
        self, client_id: str, client_secret: str, redirect_uri: str, timeout: float = 15
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.timeout = timeout

    def consent_url(self, state: str, login_hint: str, scopes: tuple[str, ...]) -> str:
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": " ".join(scopes),
            "state": state,
            # A refresh token, and the consent screen every time so one always comes back.
            "access_type": "offline",
            "prompt": "consent",
            # Only what is asked for here, never scopes granted to this client before.
            "include_granted_scopes": "false",
        }
        if login_hint:
            params["login_hint"] = login_hint
        return f"{AUTHORIZE_URL}?{urlencode(params)}"

    def _token_call(self, body: dict[str, str]) -> GmailTokens:
        try:
            resp = httpx.post(
                TOKEN_URL,
                data={**body, "client_id": self.client_id, "client_secret": self.client_secret},
                timeout=self.timeout,
            )
        except httpx.HTTPError:
            raise GmailOAuthUnavailableError("could not reach Google") from None
        if resp.status_code >= 500 or resp.status_code == 429:
            raise GmailOAuthUnavailableError("Google is not answering right now")
        if resp.status_code != 200:
            raise GmailOAuthError("Google rejected the connection code")
        try:
            data = json_object(resp.content)
            token = data["access_token"]
            if not isinstance(token, str) or not token:
                raise ValueError
            refresh = data.get("refresh_token")
            expires_in = int(data.get("expires_in") or 3600)
            scope = data.get("scope")
            return GmailTokens(
                access_token=token,
                refresh_token=refresh if isinstance(refresh, str) and refresh else None,
                # A minute early, so a call does not start with a token about to lapse.
                expires_at=time.time() + max(expires_in - 60, 0),
                scopes=scope if isinstance(scope, str) else "",
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            raise GmailOAuthError("Google returned an unexpected response") from None

    def exchange_code(self, code: str) -> GmailTokens:
        return self._token_call(
            {"grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri}
        )

    def refresh(self, refresh_token: str) -> GmailTokens:
        return self._token_call({"grant_type": "refresh_token", "refresh_token": refresh_token})

    def revoke(self, token: str) -> bool:
        """Ask Google to end this token (and with it the whole grant). True when Google
        confirms; False when it could not be reached or refused."""
        try:
            resp = httpx.post(REVOKE_URL, data={"token": token}, timeout=self.timeout)
        except httpx.HTTPError:
            return False
        return resp.status_code == 200


class GmailOAuth(GoogleOAuth):
    """Connect Gmail."""

    def authorization_url(self, state: str, login_hint: str, drafts: bool = False) -> str:
        """Google's consent screen: reading mail, and with `drafts` creating drafts too."""
        return self.consent_url(state, login_hint, DRAFT_SCOPES if drafts else SCOPES)


class GmailApi(Protocol):
    def close(self) -> None: ...
    def profile(self) -> dict[str, Any]: ...
    def labels(self) -> dict[str, Any]: ...
    def label(self, label_id: str) -> dict[str, Any]: ...
    def list_messages(self, query: str, label_id: str, max_results: int) -> dict[str, Any]: ...
    def message(self, message_id: str, metadata_only: bool = False) -> dict[str, Any]: ...
    def thread(self, thread_id: str) -> dict[str, Any]: ...
    def create_draft(self, raw: str, thread_id: str | None = None) -> dict[str, Any]: ...


# Connections to gmail.googleapis.com, shared by every HttpGmailApi (httppool.py).
_POOL = SharedTransport()


class HttpGmailApi:
    """Gmail's REST API with one OAuth 2.0 access token."""

    def __init__(self, access_token: str, timeout: float = 20) -> None:
        self._client = httpx.Client(
            base_url=API_BASE,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=timeout,
            transport=_POOL,
        )

    def close(self) -> None:
        self._client.close()

    def _get(self, path: str, params: Any = None) -> dict[str, Any]:
        try:
            resp = self._client.get(path, params=params)
        except httpx.HTTPError as exc:
            raise GmailApiError(0, "unreachable") from exc
        return self._answer(resp)

    def _answer(self, resp: httpx.Response) -> dict[str, Any]:
        # Every failure is a GmailApiError; a raw network error would surface as a 500.
        data: Any = None
        with contextlib.suppress(ValueError):
            data = resp.json()
        if resp.status_code == 200:
            if not isinstance(data, dict):
                raise GmailApiError(200, "bad_response")
            return data
        code = _error_code(data)
        if resp.status_code in (400, 404):
            # Gmail answers an id it cannot read with 400: the same as missing.
            raise GmailNotFoundError(resp.status_code, code)
        if resp.status_code == 401:
            raise GmailUnauthorizedError(401, code)
        if resp.status_code == 403:
            if code in ("rateLimitExceeded", "userRateLimitExceeded"):
                raise GmailRateLimitedError(403, code)
            raise GmailForbiddenError(403, code)
        if resp.status_code == 429:
            raise GmailRateLimitedError(429, code)
        raise GmailApiError(resp.status_code, code)

    def profile(self) -> dict[str, Any]:
        return self._get("/profile")

    def labels(self) -> dict[str, Any]:
        return self._get("/labels")

    def label(self, label_id: str) -> dict[str, Any]:
        return self._get(f"/labels/{label_id}")

    def list_messages(self, query: str, label_id: str, max_results: int) -> dict[str, Any]:
        # labelIds is a separate parameter from q, so no query can widen it; Gmail ANDs
        # them. Spam and trash are left out.
        params = [
            ("labelIds", label_id),
            ("maxResults", max(1, min(max_results, 100))),
            ("includeSpamTrash", "false"),
        ]
        if query:
            params.append(("q", query))
        return self._get("/messages", params=params)

    def message(self, message_id: str, metadata_only: bool = False) -> dict[str, Any]:
        if metadata_only:
            params: list[tuple[str, str]] = [("format", "metadata")]
            params += [("metadataHeaders", h) for h in HEADERS]
            return self._get(f"/messages/{message_id}", params=params)
        return self._get(f"/messages/{message_id}", params={"format": "full"})

    def thread(self, thread_id: str) -> dict[str, Any]:
        """The thread's message ids and labels only (format=minimal): no headers or
        bodies, so nothing of a message under a label that is not allowed is fetched,
        and the bodies come one message at a time through message()."""
        return self._get(f"/threads/{thread_id}", params={"format": "minimal"})

    def create_draft(self, raw: str, thread_id: str | None = None) -> dict[str, Any]:
        """users.drafts.create: one new draft, left in Drafts. The one write Bot RBAC makes
        to Gmail; there is no call here that sends, changes or deletes a draft."""
        message: dict[str, str] = {"raw": raw}
        if thread_id:
            message["threadId"] = thread_id
        try:
            resp = self._client.post("/drafts", json={"message": message})
        except httpx.HTTPError as exc:
            raise GmailApiError(0, "unreachable") from exc
        return self._answer(resp)


def _error_code(data: object) -> str:
    """Google's short reason, e.g. "rateLimitExceeded", from an error body."""
    if not isinstance(data, dict):
        return ""
    error = data.get("error")
    if not isinstance(error, dict):
        return ""
    errors = error.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        reason = errors[0].get("reason")
        if isinstance(reason, str):
            return reason[:60]
    status = error.get("status")
    return status[:60] if isinstance(status, str) else ""


# ---- reading a message ---------------------------------------------------------------


class _TextOnly(HTMLParser):
    """The visible text of an HTML body. Scripts, styles and the title are dropped; links
    are kept as text, with their address after them. Nothing is fetched."""

    _BLOCK = frozenset(
        {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table", "blockquote"}
    )
    # Not "head": its end tag is optional, and all of its text is in these three.
    _SKIP = frozenset({"script", "style", "title"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skipping = 0
        self._href: list[str | None] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skipping += 1
        elif tag in self._BLOCK:
            self.out.append("\n")
        if tag == "a":
            href = dict(attrs).get("href")
            keep = href if href and href.lower().startswith(("http://", "https://")) else None
            self._href.append(keep)

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self._skipping = max(0, self._skipping - 1)
        elif tag in self._BLOCK:
            self.out.append("\n")
        if tag == "a" and self._href:
            href = self._href.pop()
            if href and not self._skipping:
                self.out.append(f" <{href[:2000]}>")

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            self.out.append(data)


def html_to_text(raw: str) -> str:
    parser = _TextOnly()
    try:
        parser.feed(raw)
        parser.close()
    except Exception:  # noqa: BLE001 - malformed HTML: fall back to stripping tags
        return html.unescape(re.sub(r"<[^>]*>", " ", raw))
    lines = (" ".join(line.split()) for line in "".join(parser.out).splitlines())
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _decode(data: object) -> str:
    if not isinstance(data, str) or not data:
        return ""
    raw = data[: MAX_PART_BYTES * 4 // 3 + 4]
    try:
        decoded = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    except (ValueError, TypeError):
        return ""
    return decoded[:MAX_PART_BYTES].decode("utf-8", errors="replace")


@dataclass
class MessageParts:
    plain: list[str]
    html: list[str]
    attachments: list[dict[str, Any]]


def _walk(part: object, found: MessageParts, depth: int = 0) -> None:
    if not isinstance(part, dict) or depth > 20:
        return
    mime = str(part.get("mimeType") or "").lower()
    raw_body = part.get("body")
    body: dict[str, Any] = raw_body if isinstance(raw_body, dict) else {}
    filename = part.get("filename")
    if isinstance(filename, str) and filename:
        found.attachments.append(
            {
                "filename": " ".join(filename.split())[:200],
                "mime_type": mime[:100],
                "size": body.get("size") if isinstance(body.get("size"), int) else None,
            }
        )
        return
    children = part.get("parts")
    if isinstance(children, list) and children:
        for child in children:
            _walk(child, found, depth + 1)
        return
    if mime == "text/plain":
        found.plain.append(_decode(body.get("data")))
    elif mime == "text/html":
        found.html.append(_decode(body.get("data")))


def message_parts(message: dict[str, Any]) -> MessageParts:
    found = MessageParts([], [], [])
    _walk(message.get("payload"), found)
    return found


def message_body(message: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """(text, attachments) of a message. The text is its plain-text parts, or the visible
    text of its HTML parts when it has no plain text. Attachments are named, not read."""
    parts = message_parts(message)
    plain = "\n".join(p for p in parts.plain if p.strip())
    text = plain if plain.strip() else "\n".join(html_to_text(h) for h in parts.html if h.strip())
    return text.replace("\r\n", "\n").strip(), parts.attachments


def headers_of(message: dict[str, Any]) -> dict[str, str]:
    """The HEADERS a message carries, each on one line and cut to HEADER_CHARS."""
    payload = message.get("payload")
    raw = payload.get("headers") if isinstance(payload, dict) else None
    out: dict[str, str] = {}
    wanted = {h.lower(): h for h in HEADERS}
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").lower()
        if name in wanted and wanted[name] not in out:
            out[wanted[name]] = " ".join(str(item.get("value") or "").split())[:HEADER_CHARS]
    return out


def raw_headers(message: dict[str, Any], names: tuple[str, ...]) -> dict[str, str]:
    """The first value of each of `names` a message carries, on one line and uncut (a
    References header can be long). Sender's text: check before using any of it."""
    payload = message.get("payload")
    raw = payload.get("headers") if isinstance(payload, dict) else None
    wanted = {h.lower(): h for h in names}
    out: dict[str, str] = {}
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").lower()
        if name in wanted and wanted[name] not in out:
            out[wanted[name]] = " ".join(str(item.get("value") or "").split())[:10_000]
    return out


def build_raw(
    sender: str,
    to: list[str],
    cc: list[str],
    subject: str,
    body: str,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> str:
    """A plain-text email as Gmail's `raw`: base64url of its RFC 5322 bytes. The caller has
    checked every address and the subject; EmailMessage refuses a line break in a header
    as well."""
    msg = EmailMessage(policy=SMTP)
    msg["From"] = sender
    if to:
        msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = subject
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = references or in_reply_to
    msg.set_content(body)
    return base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")


def draft_url(message_id: str) -> str:
    """Where the person opens a draft in Gmail to check and send it."""
    return f"https://mail.google.com/mail/u/0/#drafts?compose={message_id}"


def label_ids(message: dict[str, Any]) -> set[str]:
    raw = message.get("labelIds")
    return {x for x in raw if isinstance(x, str)} if isinstance(raw, list) else set()


def received_at(message: dict[str, Any]) -> str | None:
    """When Gmail received the message, as an ISO time in UTC."""
    raw = message.get("internalDate")
    try:
        ms = int(str(raw))
    except (TypeError, ValueError):
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ms / 1000))


def message_url(message_id: str) -> str:
    return f"https://mail.google.com/mail/u/0/#all/{message_id}"

"""Notion's public API: the OAuth exchange and the few calls Bot RBAC makes.

Connecting Notion is a separate OAuth flow from Google sign-in. Notion shows its own
consent screen, where the person picks which pages Bot RBAC's connection may see. Those
pages are the outer limit. Bot RBAC's own Notion allowlist (chosen on Files) is the inner
limit that assistants are held to.

The reads are: search, retrieve a page, database or block, list a block's children and
query a database. The one write is creating a new page: under a page (`create_page`) or
as a row of a database (`create_row`), with a body this module builds from plain text
(`blocks_from_text`) and, for a row, property values it builds from simple values
(`property_value`). Nothing here edits, moves or deletes what is already in Notion.
"""

import base64
import contextlib
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol
from urllib.parse import unquote, urlencode

import httpx

from ..httppool import SharedTransport
from ..jsontext import json_object

API_BASE = "https://api.notion.com/v1"
AUTHORIZE_URL = f"{API_BASE}/oauth/authorize"
TOKEN_URL = f"{API_BASE}/oauth/token"
REVOKE_URL = f"{API_BASE}/oauth/revoke"
# Pinned so a Notion change to response shapes cannot change what this code reads.
# Notion still serves 2022-06-28, but on it a database with more than one data source
# answers with a validation error. Moving to 2025-09-03 (data sources) is a follow-up.
NOTION_VERSION = "2022-06-28"

PAGE = "page"
DATABASE = "database"
BLOCK = "block"

_HEX = "[0-9a-fA-F]"
# An id ending the segment, not glued to a hex character before it (a slug's own dash
# before the id is fine: the groups have fixed widths, so slug letters cannot join in).
_DASHED_ID_AT_END = re.compile(
    rf"(?<![0-9a-fA-F])({_HEX}{{8}}-{_HEX}{{4}}-{_HEX}{{4}}-{_HEX}{{4}}-{_HEX}{{12}})\Z"
)
_HEX32_AT_END = re.compile(rf"(?<![0-9a-fA-F])({_HEX}{{32}})\Z")


class NotionOAuthError(Exception):
    """The OAuth exchange with Notion failed; the message is safe to show."""


class NotionOAuthUnavailableError(NotionOAuthError):
    """Notion's token endpoint did not answer, or answered 429/5xx."""


class NotionApiError(Exception):
    """A Notion API call failed."""

    def __init__(self, status: int, code: str = "") -> None:
        super().__init__(f"Notion returned {status} {code}".strip())
        self.status = status
        self.code = code


class NotionNotFoundError(NotionApiError):
    """Not found, or not shared with this connection (Notion answers 404 for both)."""


class NotionForbiddenError(NotionApiError):
    """403 restricted_resource: this connection may not read it."""


class NotionUnauthorizedError(NotionApiError):
    """The access token is no longer valid (revoked in Notion, or expired)."""


def normalize_notion_id(raw: object) -> str | None:
    """A Notion id in its dashed form, from a dashed or undashed id or a Notion URL.

    None when `raw` holds no id. Only an id at the end of the last path segment counts,
    which is where Notion links keep it (`.../My-page-1a2b...`, `.../p/<id>`). The slug
    is never merged into it, so a slug made of hex letters ("Bad-Face") cannot change
    which id is read."""
    if not isinstance(raw, str) or len(raw) > 500:
        return None
    text = raw.strip().split("?", 1)[0].split("#", 1)[0].rstrip("/")
    segment = text.rsplit("/", 1)[-1]
    match = _DASHED_ID_AT_END.search(segment) or _HEX32_AT_END.search(segment)
    if not match:
        return None
    h = match.group(1).replace("-", "").lower()
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


@dataclass(frozen=True)
class NotionTokens:
    access_token: str
    refresh_token: str | None
    workspace_id: str
    workspace_name: str


class NotionOAuth:
    """Notion's authorization-code flow for a public connection."""

    def __init__(
        self, client_id: str, client_secret: str, redirect_uri: str, timeout: float = 15
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.timeout = timeout

    def _basic(self) -> str:
        pair = f"{self.client_id}:{self.client_secret}".encode()
        return "Basic " + base64.b64encode(pair).decode()

    def authorization_url(self, state: str) -> str:
        params = {
            "client_id": self.client_id,
            "response_type": "code",
            "owner": "user",
            "redirect_uri": self.redirect_uri,
            "state": state,
        }
        return f"{AUTHORIZE_URL}?{urlencode(params)}"

    def _token_call(self, body: dict[str, str]) -> NotionTokens:
        try:
            resp = httpx.post(
                TOKEN_URL,
                json=body,
                headers={
                    "Authorization": self._basic(),
                    "Notion-Version": NOTION_VERSION,
                    "Content-Type": "application/json",
                },
                timeout=self.timeout,
            )
        except httpx.HTTPError:
            raise NotionOAuthUnavailableError("could not reach Notion") from None
        if resp.status_code >= 500 or resp.status_code == 429:
            raise NotionOAuthUnavailableError("Notion is not answering right now")
        if resp.status_code != 200:
            raise NotionOAuthError("Notion rejected the connection code")
        try:
            data = json_object(resp.content)
            token = data["access_token"]
            if not isinstance(token, str) or not token:
                raise ValueError
            refresh = data.get("refresh_token")
            return NotionTokens(
                access_token=token,
                refresh_token=refresh if isinstance(refresh, str) and refresh else None,
                workspace_id=str(data.get("workspace_id") or ""),
                workspace_name=str(data.get("workspace_name") or "")[:200],
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            raise NotionOAuthError("Notion returned an unexpected response") from None

    def exchange_code(self, code: str) -> NotionTokens:
        return self._token_call(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri,
            }
        )

    def refresh(self, refresh_token: str) -> NotionTokens:
        return self._token_call({"grant_type": "refresh_token", "refresh_token": refresh_token})

    def revoke(self, token: str) -> bool:
        """Ask Notion to end this token (one token per call). True when Notion confirms, or
        says the token is already invalid. False when Notion could not be reached or
        refused, so the caller can tell the person to remove the connection in Notion."""
        try:
            resp = httpx.post(
                REVOKE_URL,
                json={"token": token},
                headers={
                    "Authorization": self._basic(),
                    "Notion-Version": NOTION_VERSION,
                    "Content-Type": "application/json",
                },
                timeout=self.timeout,
            )
        except httpx.HTTPError:
            return False
        if resp.status_code == 200:
            return True
        # 400 invalid_grant: the token is already invalid, so it is gone either way.
        # 401 is invalid_client (wrong client id or secret): nothing was revoked.
        if resp.status_code == 400:
            with contextlib.suppress(ValueError, AttributeError):
                return json_object(resp.content).get("code") == "invalid_grant"
        return False


class NotionApi(Protocol):
    def close(self) -> None: ...
    def search(
        self, query: str, cursor: str | None = None, page_size: int = 100
    ) -> dict[str, Any]: ...
    def get_page(self, page_id: str) -> dict[str, Any]: ...
    def get_database(self, database_id: str) -> dict[str, Any]: ...
    def get_block(self, block_id: str) -> dict[str, Any]: ...
    def block_children(self, block_id: str, cursor: str | None = None) -> dict[str, Any]: ...
    def query_database(self, database_id: str, cursor: str | None = None) -> dict[str, Any]: ...
    def create_page(
        self, parent_page_id: str, title: str, children: list[dict[str, Any]]
    ) -> dict[str, Any]: ...
    def create_row(
        self, database_id: str, properties: dict[str, Any], children: list[dict[str, Any]]
    ) -> dict[str, Any]: ...


# Connections to api.notion.com, shared by every HttpNotionApi (httppool.py).
_POOL = SharedTransport()


class HttpNotionApi:
    """Notion's REST API with one access token."""

    def __init__(self, access_token: str, timeout: float = 20) -> None:
        self._client = httpx.Client(
            base_url=API_BASE,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Notion-Version": NOTION_VERSION,
                "Content-Type": "application/json",
            },
            timeout=timeout,
            # Open connections to Notion are reused across calls (httppool.py).
            transport=_POOL,
        )

    def close(self) -> None:
        self._client.close()

    def _call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        # Every failure is a NotionApiError, which the tools and the dashboard report as
        # "Notion didn't answer"; a raw network error would surface as a 500.
        try:
            resp = self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise NotionApiError(0, "unreachable") from exc
        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError:
                raise NotionApiError(200, "bad_response") from None
            if not isinstance(data, dict):
                raise NotionApiError(resp.status_code, "bad_response")
            return data
        code = ""
        with contextlib.suppress(ValueError, AttributeError):
            code = str(json_object(resp.content).get("code") or "")
        if resp.status_code == 404:
            raise NotionNotFoundError(404, code)
        if resp.status_code == 401:
            raise NotionUnauthorizedError(401, code)
        if resp.status_code == 403:
            raise NotionForbiddenError(403, code)
        raise NotionApiError(resp.status_code, code)

    def search(self, query: str, cursor: str | None = None, page_size: int = 100) -> dict[str, Any]:
        body: dict[str, Any] = {"page_size": max(1, min(page_size, 100))}
        if query:
            body["query"] = query
        if cursor:
            body["start_cursor"] = cursor
        return self._call("POST", "/search", json=body)

    def get_page(self, page_id: str) -> dict[str, Any]:
        return self._call("GET", f"/pages/{page_id}")

    def get_database(self, database_id: str) -> dict[str, Any]:
        return self._call("GET", f"/databases/{database_id}")

    def get_block(self, block_id: str) -> dict[str, Any]:
        return self._call("GET", f"/blocks/{block_id}")

    def block_children(self, block_id: str, cursor: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"page_size": 100}
        if cursor:
            params["start_cursor"] = cursor
        return self._call("GET", f"/blocks/{block_id}/children", params=params)

    def query_database(self, database_id: str, cursor: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"page_size": 100}
        if cursor:
            body["start_cursor"] = cursor
        return self._call("POST", f"/databases/{database_id}/query", json=body)

    def create_page(
        self, parent_page_id: str, title: str, children: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """A new page under a page. Needs the connection's "Insert content" capability;
        without it Notion answers 403. `children` comes from `blocks_from_text`."""
        body: dict[str, Any] = {
            "parent": {"type": "page_id", "page_id": parent_page_id},
            "properties": {"title": {"title": rich_text(title)}},
        }
        if children:
            body["children"] = children
        return self._call("POST", "/pages", json=body)

    def create_row(
        self, database_id: str, properties: dict[str, Any], children: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """A new page in a database (a row). `properties` is keyed by the database's own
        property names, each value built by `property_value`. Same capability as
        `create_page`."""
        body: dict[str, Any] = {
            "parent": {"type": "database_id", "database_id": database_id},
            "properties": properties,
        }
        if children:
            body["children"] = children
        return self._call("POST", "/pages", json=body)


# ---- reading Notion objects ------------------------------------------------------


# Whether a mentioned page or database (kind, id) may be named: the allowlist covers it.
MentionCheck = Callable[[str, str], bool]
# What a page or database mention reads as when the allowlist does not cover it.
HIDDEN_MENTION = "[page mention]"


def _piece(r: dict[str, Any], mentions: MentionCheck | None) -> str:
    """One rich-text object as text. A page or database mention carries the mentioned
    item's title, so it is named only when `mentions` says the allowlist covers it."""
    if r.get("type") == "mention":
        mention = r.get("mention")
        kind = mention.get("type") if isinstance(mention, dict) else None
        if isinstance(mention, dict) and kind in (PAGE, DATABASE):
            target = mention.get(kind)
            raw = target.get("id") if isinstance(target, dict) else None
            target_id = normalize_notion_id(raw) if isinstance(raw, str) else None
            if mentions is None or target_id is None or not mentions(kind, target_id):
                return HIDDEN_MENTION
    return str(r.get("plain_text") or "")


def plain(rich: object, mentions: MentionCheck | None = None) -> str:
    """The plain text of a rich-text array. Page and database mentions read as
    HIDDEN_MENTION unless `mentions` says the allowlist covers them."""
    if not isinstance(rich, list):
        return ""
    return "".join(_piece(r, mentions) for r in rich if isinstance(r, dict))


def title_of(obj: dict[str, Any]) -> str:
    """A page's or database's title, or "Untitled"."""
    if obj.get("object") == DATABASE:
        text = plain(obj.get("title"))
    else:
        text = ""
        props = obj.get("properties")
        if isinstance(props, dict):
            for prop in props.values():
                if isinstance(prop, dict) and prop.get("type") == "title":
                    text = plain(prop.get("title"))
                    break
    return text.strip() or "Untitled"


def parent_of(obj: dict[str, Any]) -> tuple[str, str] | None:
    """(kind, id) of an object's parent, or None at the top of the workspace."""
    parent = obj.get("parent")
    if not isinstance(parent, dict):
        return None
    kind = parent.get("type")
    if kind == "page_id":
        return PAGE, str(parent.get("page_id") or "")
    if kind == "database_id":
        return DATABASE, str(parent.get("database_id") or "")
    if kind == "block_id":
        return BLOCK, str(parent.get("block_id") or "")
    # "workspace", or a kind this version does not know: nothing above it to check.
    return None


_PREFIX = {
    "heading_1": "# ",
    "heading_2": "## ",
    "heading_3": "### ",
    "bulleted_list_item": "- ",
    "numbered_list_item": "1. ",
    "quote": "> ",
    "callout": "> ",
    "toggle": "▸ ",
}


def block_line(block: dict[str, Any], mentions: MentionCheck | None = None) -> str | None:
    """One block as a line of Markdown-like text. None for blocks with no text."""
    kind = str(block.get("type") or "")
    body = block.get(kind)
    if not isinstance(body, dict):
        body = {}
    if kind == "child_page":
        return f"[page] {body.get('title') or 'Untitled'} (id {block.get('id')})"
    if kind == "child_database":
        return f"[database] {body.get('title') or 'Untitled'} (id {block.get('id')})"
    if kind == "divider":
        return "---"
    if kind == "equation":
        return str(body.get("expression") or "")
    if kind in ("bookmark", "embed", "link_preview"):
        url = body.get("url")
        return f"<{url}>" if url else None
    text = plain(body.get("rich_text"), mentions)
    if kind == "to_do":
        return f"[{'x' if body.get('checked') else ' '}] {text}"
    if kind == "code":
        return f"```{body.get('language') or ''}\n{text}\n```"
    if kind in _PREFIX:
        return _PREFIX[kind] + text
    if kind == "table_row":
        cells = body.get("cells")
        if isinstance(cells, list):
            return " | ".join(plain(c, mentions) for c in cells)
        return None
    return text or None


# A formula is computed by Notion and can reach through a relation into pages the
# allowlist does not cover (`prop("Client").map(current.prop("Notes"))`). Its value is
# shown only when the database's schema shows it reads the row's own properties alone.
HIDDEN_FORMULA = "[formula hidden: it may use pages that are not allowed]"
# Property types whose values come from other pages: never shown, nor through a formula.
_FOREIGN_TYPES = frozenset({"relation", "rollup"})
# The two ways a formula expression names a property: `prop("Name")` (escaped quotes
# inside) and Formulas 2.0's `{{notion:block_property:<property id>:...}}` token.
_FORMULA_PROP_NAME = re.compile(r'prop\(\s*"((?:[^"\\]|\\.)*)"\s*\)')
_FORMULA_PROP_TOKEN = re.compile(r"\{\{notion:block_property:([^:{}]+):[^{}]*\}\}")
_FORMULA_DEPTH = 10


def local_formulas(schema: object) -> frozenset[str]:
    """Names of the formula properties in a database schema whose value comes only from
    the row's own properties: every property the expression names exists, none is a
    relation or rollup, and every formula it names is local too. Anything that cannot
    be told (no expression, an unknown reference, a cycle) is not local."""
    if not isinstance(schema, dict):
        return frozenset()
    by_name: dict[str, dict[str, Any]] = {}
    by_id: dict[str, dict[str, Any]] = {}
    for name, spec in schema.items():
        if not isinstance(name, str) or not isinstance(spec, dict):
            continue
        by_name[name] = spec
        pid = spec.get("id")
        if isinstance(pid, str) and pid:
            by_id[pid] = spec
            by_id[unquote(pid)] = spec

    def refs(expression: str) -> list[dict[str, Any]] | None:
        found: list[dict[str, Any]] = []
        for m in _FORMULA_PROP_NAME.finditer(expression):
            spec = by_name.get(re.sub(r"\\(.)", r"\1", m.group(1)))
            if spec is None:
                return None
            found.append(spec)
        for m in _FORMULA_PROP_TOKEN.finditer(expression):
            key = m.group(1)
            spec = by_id.get(key) or by_id.get(unquote(key))
            if spec is None:
                return None
            found.append(spec)
        rest = _FORMULA_PROP_TOKEN.sub("", _FORMULA_PROP_NAME.sub("", expression))
        if "prop" in rest or "{{" in rest:
            return None  # a reference written some other way: cannot tell
        return found

    def is_local(spec: dict[str, Any], seen: tuple[int, ...]) -> bool:
        if id(spec) in seen or len(seen) >= _FORMULA_DEPTH:
            return False
        body = spec.get("formula")
        expression = body.get("expression") if isinstance(body, dict) else None
        if not isinstance(expression, str) or not expression.strip():
            return False
        found = refs(expression)
        if found is None:
            return False
        for ref in found:
            kind = ref.get("type")
            if not isinstance(kind, str) or kind in _FOREIGN_TYPES:
                return False
            if kind == "formula" and not is_local(ref, (*seen, id(spec))):
                return False
        return True

    formulas = (name for name, spec in by_name.items() if spec.get("type") == "formula")
    return frozenset(name for name in formulas if is_local(by_name[name], ()))


def property_text(
    prop: dict[str, Any],
    mentions: MentionCheck | None = None,
    formula_shown: bool = False,
) -> str:
    """A database row's property value as short text.

    A formula's value is shown only with `formula_shown` (see local_formulas); otherwise
    a set value reads as HIDDEN_FORMULA. Relations and rollups are never shown."""
    kind = prop.get("type")
    value = prop.get(kind) if isinstance(kind, str) else None
    if kind in ("title", "rich_text"):
        return plain(value, mentions)
    if kind in ("select", "status") and isinstance(value, dict):
        return str(value.get("name") or "")
    if kind == "multi_select" and isinstance(value, list):
        return ", ".join(str(v["name"]) for v in value if isinstance(v, dict) and v.get("name"))
    if kind == "date" and isinstance(value, dict):
        start, end = value.get("start"), value.get("end")
        return f"{start} → {end}" if end else str(start or "")
    if kind == "checkbox":
        return "yes" if value else "no"
    if kind in ("number", "url", "email", "phone_number") and value is not None:
        return str(value)
    if kind == "people" and isinstance(value, list):
        # A person Notion won't name (a bot, or someone who left) is left out, not "Ada, ".
        return ", ".join(str(p["name"]) for p in value if isinstance(p, dict) and p.get("name"))
    if kind == "formula" and isinstance(value, dict):
        inner = value.get(value.get("type")) if isinstance(value.get("type"), str) else None
        if inner is None or inner == "":
            return ""
        return str(inner) if formula_shown else HIDDEN_FORMULA
    return ""


# ---- writing: plain text to blocks -----------------------------------------------

# Notion allows 2000 UTF-16 units in one text object, and a character can be two.
TEXT_CHUNK = 1000
# Notion accepts at most 100 blocks in one create call.
MAX_BLOCKS = 100

_HEADING = re.compile(r"(#{1,3})\s+(.*)")
_TODO = re.compile(r"[-*]\s+\[([ xX])\]\s+(.*)")
_BULLET = re.compile(r"[-*]\s+(.*)")
_NUMBERED = re.compile(r"\d{1,9}[.)]\s+(.*)")
_QUOTE = re.compile(r">\s?(.*)")
_DIVIDER = re.compile(r"(-{3,}|\*{3,}|_{3,})")


class TooManyBlocksError(ValueError):
    """The text would need more blocks than one page creation may carry."""


def rich_text(text: str) -> list[dict[str, Any]]:
    """Plain text as Notion rich text: no links, mentions or formatting."""
    return [
        {"type": "text", "text": {"content": text[i : i + TEXT_CHUNK]}}
        for i in range(0, len(text), TEXT_CHUNK)
    ]


def _block(kind: str, text: str = "", **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {} if kind == "divider" else {"rich_text": rich_text(text), **extra}
    return {"object": "block", "type": kind, kind: body}


def blocks_from_text(text: str, max_blocks: int = MAX_BLOCKS) -> list[dict[str, Any]]:
    """Markdown-like plain text as a flat list of simple Notion blocks.

    Every block is built here, from a fixed set of kinds (paragraph, heading 1 to 3,
    bulleted, numbered and to-do items, quote, code, divider), and holds plain text only.
    Nothing a caller writes is passed to Notion as block JSON. Lines that follow each other
    make one paragraph; a blank line ends it. Inline Markdown (bold, links) stays as typed.
    Raises TooManyBlocksError past `max_blocks`."""
    blocks: list[dict[str, Any]] = []
    paragraph: list[str] = []
    code: list[str] | None = None

    def add(block: dict[str, Any]) -> None:
        if len(blocks) >= max_blocks:
            raise TooManyBlocksError
        blocks.append(block)

    def flush() -> None:
        if paragraph:
            add(_block("paragraph", "\n".join(paragraph)))
            paragraph.clear()

    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip()
        if code is not None:
            if line.startswith("```"):
                add(_block("code", "\n".join(code), language="plain text"))
                code = None
            else:
                code.append(raw)
            continue
        if line.startswith("```"):
            flush()
            code = []
        elif not line:
            flush()
        elif _DIVIDER.fullmatch(line):
            flush()
            add(_block("divider"))
        elif m := _HEADING.fullmatch(line):
            flush()
            add(_block(f"heading_{len(m.group(1))}", m.group(2)))
        elif m := _TODO.fullmatch(line):
            flush()
            add(_block("to_do", m.group(2), checked=m.group(1) != " "))
        elif m := _BULLET.fullmatch(line):
            flush()
            add(_block("bulleted_list_item", m.group(1)))
        elif m := _NUMBERED.fullmatch(line):
            flush()
            add(_block("numbered_list_item", m.group(1)))
        elif m := _QUOTE.fullmatch(line):
            flush()
            add(_block("quote", m.group(1)))
        else:
            paragraph.append(line)
    if code is not None:
        # A fence that was never closed: keep what followed it as code.
        add(_block("code", "\n".join(code), language="plain text"))
    flush()
    return blocks


# ---- writing: simple values to a database row's properties ---------------------------

# The property types a new row may set, and what a caller sends for each. Everything else
# (people, relation, files, formula, rollup and the rest) is refused, never dropped.
WRITABLE_PROPERTY_TYPES = (
    "title",
    "rich_text",
    "number",
    "checkbox",
    "select",
    "multi_select",
    "status",
    "date",
    "url",
    "email",
    "phone_number",
)
# Characters in one text or URL value, and in an email address or phone number.
PROPERTY_TEXT_CHARS = 2000
PROPERTY_SHORT_CHARS = 200
# Options one multi-select value may name.
PROPERTY_OPTIONS = 20

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_DATE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,3})?)?(Z|[+-]\d{2}:\d{2})")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_TYPE_NAME = re.compile(r"[a-z_]{1,40}")


class PropertyValueError(ValueError):
    """A value does not fit its property. The message says what the property takes and
    holds nothing read from Notion."""


def option_names(schema: dict[str, Any]) -> list[str]:
    """The option names of a select, multi-select or status property, from its schema."""
    kind = schema.get("type")
    body = schema.get(kind) if isinstance(kind, str) else None
    options = body.get("options") if isinstance(body, dict) else None
    if not isinstance(options, list):
        return []
    return [o["name"] for o in options if isinstance(o, dict) and isinstance(o.get("name"), str)]


def _one_line(value: object, what: str, limit: int) -> str:
    if not isinstance(value, str):
        raise PropertyValueError(f"takes {what} as text")
    text = value.strip()
    if not text:
        raise PropertyValueError("must not be empty; leave the property out instead")
    if len(text) > limit:
        raise PropertyValueError(f"is too long (at most {limit} characters)")
    if _CONTROL.search(text):
        raise PropertyValueError(f"takes {what} on one line")
    return text


def _option(value: object, known: list[str]) -> dict[str, str]:
    # Notion adds an option it has not seen to the database (select, multi-select). That
    # would change something that already exists, so only an existing name is sent.
    if not isinstance(value, str) or value not in known:
        raise PropertyValueError("takes the exact name of one of its existing options")
    return {"name": value}


def property_value(schema: dict[str, Any], value: object) -> dict[str, Any]:
    """One simple value as the Notion property value for a property with this schema.

    Built here from a fixed set of shapes: a caller's value is never passed to Notion as
    JSON of its own. Raises PropertyValueError for a type outside WRITABLE_PROPERTY_TYPES
    (and for the title, which is not set this way) or a value that does not fit."""
    kind = schema.get("type")
    if kind == "rich_text":
        if not isinstance(value, str):
            raise PropertyValueError("takes text")
        if not value.strip():
            raise PropertyValueError("must not be empty; leave the property out instead")
        if len(value) > PROPERTY_TEXT_CHARS:
            raise PropertyValueError(f"is too long (at most {PROPERTY_TEXT_CHARS} characters)")
        return {"rich_text": rich_text(value)}
    if kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PropertyValueError("takes a number")
        # An int too big for a float would make isfinite raise OverflowError.
        if isinstance(value, int) and abs(value) > 10**15:
            raise PropertyValueError("takes a number Notion can hold")
        if not math.isfinite(value) or abs(value) > 1e15:
            raise PropertyValueError("takes a number Notion can hold")
        return {"number": value}
    if kind == "checkbox":
        if not isinstance(value, bool):
            raise PropertyValueError("takes true or false")
        return {"checkbox": value}
    if kind in ("select", "status"):
        return {kind: _option(value, option_names(schema))}
    if kind == "multi_select":
        if not isinstance(value, list):
            raise PropertyValueError("takes a list of its existing option names")
        if len(value) > PROPERTY_OPTIONS:
            raise PropertyValueError(f"takes at most {PROPERTY_OPTIONS} options")
        known = option_names(schema)
        chosen = [_option(v, known) for v in value]
        if len({c["name"] for c in chosen}) != len(chosen):
            raise PropertyValueError("names the same option twice")
        return {"multi_select": chosen}
    if kind == "date":
        wanted = "a date (2026-09-15) or a date and time with an offset (2026-09-15T14:30:00Z)"
        if not isinstance(value, str):
            raise PropertyValueError(f"takes {wanted}")
        text = value.strip()
        try:
            if _DATE.fullmatch(text):
                date.fromisoformat(text)
            elif _DATE_TIME.fullmatch(text):
                datetime.fromisoformat(text.replace("Z", "+00:00"))
            else:
                raise ValueError
        except ValueError:
            raise PropertyValueError(f"takes {wanted}") from None
        return {"date": {"start": text}}
    if kind == "url":
        text = _one_line(value, "a web address", PROPERTY_TEXT_CHARS)
        if not text.lower().startswith(("https://", "http://")) or " " in text:
            raise PropertyValueError("takes a web address starting with https:// or http://")
        return {"url": text}
    if kind == "email":
        text = _one_line(value, "an email address", PROPERTY_SHORT_CHARS)
        if "@" not in text or " " in text:
            raise PropertyValueError("takes an email address")
        return {"email": text}
    if kind == "phone_number":
        return {"phone_number": _one_line(value, "a phone number", PROPERTY_SHORT_CHARS)}
    if kind == "title":
        raise PropertyValueError("is the row's title; set it with title, not in properties")
    # Notion's own type name (people, relation, formula, ...), kept only if it looks like one.
    named = f"is a {kind} property" if isinstance(kind, str) and _TYPE_NAME.fullmatch(kind) else ""
    raise PropertyValueError(
        f"{named or 'has a type'}, which cannot be set here. The types that can: "
        + ", ".join(t for t in WRITABLE_PROPERTY_TYPES if t != "title")
    )

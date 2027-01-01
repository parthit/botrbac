"""What a call through a saved key looks like: the base URL it may go to, the method, the
path template and the names of what was sent. Pure functions, no I/O.

A path is always given as a template plus values (`/v1/customers/{id}` and `id`), so the
template is stored exactly and never guessed from a concrete path. Everything here is
strict on purpose: a path the API could read another way than Bot RBAC does is refused,
not repaired.
"""

import hashlib
import ipaddress
import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

READ_METHODS: tuple[str, ...] = ("GET", "HEAD")
WRITE_METHODS: tuple[str, ...] = ("POST", "PUT", "PATCH", "DELETE")
METHODS: tuple[str, ...] = READ_METHODS + WRITE_METHODS

# How a key is sent. "bearer" is `Authorization: Bearer <key>`; every other choice is the
# name of the header that carries the key by itself.
BEARER = "bearer"
KEY_HEADERS: tuple[str, ...] = (
    "x-api-key",
    "api-key",
    "x-goog-api-key",
    "x-auth-token",
    "private-token",
)
AUTH_CHOICES: tuple[str, ...] = (BEARER, *KEY_HEADERS)

MAX_SECRET = 4096
MAX_PATH = 1024
MAX_SEGMENTS = 24
MAX_VALUE = 200
MAX_QUERY_ITEMS = 40
MAX_BODY_BYTES = 64 * 1024
MAX_HEADERS = 8
MAX_HEADER_VALUE = 256
MAX_SHAPE_NAMES = 40

_LITERAL = re.compile(r"[A-Za-z0-9._~-]{1,128}")
_PARAM = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]{0,39})\}")
_HOST = re.compile(r"(?=.{4,253}\Z)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9-]{1,63})+")
_NAME = re.compile(r"[A-Za-z0-9_.\[\]-]{1,80}")
_HEADER_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_HEADER_VALUE = re.compile(rf"[\x20-\x7e]{{1,{MAX_HEADER_VALUE}}}")
# Headers a caller may never set: the ones that carry a key, the ones a server may take
# the host, the method or the path from, and the ones that frame the request.
_REFUSED_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "host",
        "content-length",
        "content-type",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "upgrade",
        "expect",
        "te",
        "trailer",
        # Each could make a host that repeats the key send it back in a form it would not be
        # found in, and so not taken out: in part, compressed, or in another encoding.
        "range",
        "if-range",
        "accept-encoding",
        "accept-charset",
        "forwarded",
        "x-http-method",
        "x-http-method-override",
        "x-method-override",
        "x-original-url",
        "x-rewrite-url",
        *KEY_HEADERS,
    }
)
_REFUSED_HEADER_PREFIXES = ("x-forwarded-", "proxy-", "sec-")


class ShapeError(ValueError):
    """A base URL, method, path or value this module refuses. The message is for the
    person or the assistant that sent it; `field` is the id of the box on the Vault or key
    page it is about, if it is about one."""

    def __init__(self, message: str, field: str = "") -> None:
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class BaseUrl:
    host: str
    # "" or "/v1": literal segments only, no trailing slash.
    path: str

    def text(self) -> str:
        return f"https://{self.host}{self.path}"


def parse_base_url(raw: str) -> BaseUrl:
    """`https://api.example.com/v1` as a host and a path prefix. HTTPS on port 443 only,
    a host by name, and a plain path: no sign-in, query, fragment, wildcard or `..`."""
    text = (raw or "").strip()
    if not text or len(text) > MAX_PATH or any(ch.isspace() or ord(ch) < 0x20 for ch in text):
        raise ShapeError(
            "Type the API’s base URL, such as https://api.example.com/v1.", "vault-base"
        )
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        raise ShapeError("That isn’t a web address.", "vault-base") from None
    if parts.scheme != "https":
        raise ShapeError("The base URL must start with https://.", "vault-base")
    if parts.username or parts.password or parts.query or parts.fragment or "?" in text:
        raise ShapeError("The base URL can’t hold a sign-in, a query or a # part.", "vault-base")
    if port not in (None, 443):
        raise ShapeError("Only the standard HTTPS port (443) is supported.", "vault-base")
    host = (parts.hostname or "").lower().rstrip(".")
    if not _HOST.fullmatch(host) or _is_ip(host):
        raise ShapeError(
            "The base URL needs a host by name, such as api.example.com.", "vault-base"
        )
    path = parts.path.rstrip("/")
    if path:
        segments = path.split("/")[1:]
        if len(segments) > MAX_SEGMENTS or any(not _plain(seg) for seg in segments):
            raise ShapeError(
                "The path in the base URL can only hold plain names, such as /v1 or /api/v2.",
                "vault-base",
            )
    return BaseUrl(host, path)


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        # An all-digit last label is how a dotted or shortened address looks.
        return host.rsplit(".", 1)[-1].isdigit()
    return True


def _plain(segment: str) -> bool:
    return bool(_LITERAL.fullmatch(segment)) and segment not in (".", "..")


def clean_method(raw: object) -> str:
    """The method exactly as it must be written: upper case, one of METHODS."""
    if not isinstance(raw, str) or raw not in METHODS:
        raise ShapeError("method must be one of " + ", ".join(METHODS) + ", in upper case.")
    return raw


def clean_auth(raw: object) -> str:
    text = str(raw or BEARER).strip().lower()
    if text not in AUTH_CHOICES:
        raise ShapeError("Choose how the key is sent from the list.")
    return text


def clean_secret(raw: str | None) -> str:
    """The key itself, as it goes out in a header: one line, nothing a header cannot hold."""
    text = (raw or "").strip()
    if not text or len(text) > MAX_SECRET or any(not 0x21 <= ord(ch) <= 0x7E for ch in text):
        raise ShapeError(
            "Paste the key itself: one line of letters, digits and symbols, no spaces.",
            "vault-value",
        )
    return text


def blocks(blocked: str, method: str) -> bool:
    """Whether a block on one method covers another: HEAD asks for what GET would answer."""
    return method == blocked or (blocked == "GET" and method == "HEAD")


def clean_template(raw: object) -> str:
    """A path template below the base URL: `/customers/{id}`. Each segment is a plain
    name or one `{param}`; the first is a plain name, so a template always names
    something. No query, no `.` or `..`, no empty segment, no trailing slash."""
    if not isinstance(raw, str):
        raise ShapeError("path must be text, such as /customers/{id}.")
    text = raw.strip()
    if text in ("", "/"):
        raise ShapeError(
            "path must name something below the base URL, such as /customers/{id}. Give "
            "its values in path_params and anything after ? in query."
        )
    if len(text) > MAX_PATH or not text.startswith("/"):
        raise ShapeError("path must start with / and be at most 1024 characters.")
    segments = text.split("/")[1:]
    if len(segments) > MAX_SEGMENTS:
        raise ShapeError("path has too many segments.")
    seen: set[str] = set()
    for index, segment in enumerate(segments):
        param = _PARAM.fullmatch(segment)
        if param:
            if index == 0:
                raise ShapeError(
                    "path must start with a plain name, not a {value}: write "
                    "/customers/{id}, not /{kind}/{id}."
                )
            if param.group(1) in seen:
                raise ShapeError("path names the same {value} twice.")
            seen.add(param.group(1))
        elif not _plain(segment):
            raise ShapeError(
                "path can only hold plain names and {values}: no ?, %, spaces, empty "
                "segments, . or .. (send what follows ? in query)."
            )
    return text


def template_params(template: str) -> list[str]:
    return [m.group(1) for seg in template.split("/") if (m := _PARAM.fullmatch(seg))]


def endpoint_id(method: str, template: str) -> str:
    """A short id for one method and template of one key."""
    return hashlib.sha256(f"{method} {template}".encode()).hexdigest()[:12]


def render_path(template: str, values: object) -> str:
    """The template with its values put in, each as exactly one path segment."""
    names = template_params(template)
    given = values if isinstance(values, dict) else {}
    if values is not None and not isinstance(values, dict):
        raise ShapeError("path_params must be an object of name and value.")
    extra = sorted(set(map(str, given)) - set(names))
    if extra:
        raise ShapeError(f"path_params names values the path does not use: {', '.join(extra)}.")
    out: list[str] = []
    for segment in template.split("/")[1:]:
        param = _PARAM.fullmatch(segment)
        if not param:
            out.append(segment)
            continue
        name = param.group(1)
        if name not in given:
            raise ShapeError(f"path_params is missing a value for {{{name}}}.")
        out.append(_segment_value(name, given[name]))
    return "/" + "/".join(out)


def _segment_value(name: str, value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise ShapeError(f"The value for {{{name}}} must be text or a whole number.")
    text = str(value)
    if (
        not text
        or len(text) > MAX_VALUE
        or text in (".", "..")
        or any(ch in "/\\%?#;" or ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)
    ):
        raise ShapeError(
            f"The value for {{{name}}} must be one path segment: no /, \\, %, ?, #, ; or "
            "spaces, and not . or .."
        )
    return quote(text, safe="")


def matches(template: str, path: str) -> bool:
    """Whether a rendered path (below the base URL) is one this template can produce.
    Plain names are compared without case: this decides what a blocked endpoint covers,
    and an API may read /Customers as /customers."""
    wanted = template.split("/")[1:]
    got = path.split("/")[1:]
    if len(wanted) != len(got):
        return False
    return all(
        bool(g) and (_PARAM.fullmatch(w) is not None or w.lower() == g.lower())
        for w, g in zip(wanted, got, strict=True)
    )


def clean_query(raw: object) -> list[tuple[str, str]]:
    """Query parameters as name and text pairs. Values are text, numbers or true/false,
    or a list of those (sent as the name repeated)."""
    if raw is None:
        return []
    if not isinstance(raw, dict):
        raise ShapeError("query must be an object of name and value.")
    pairs: list[tuple[str, str]] = []
    for name, value in raw.items():
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ShapeError("A query name can only hold letters, digits and _ . - [ ].")
        for item in value if isinstance(value, list) else [value]:
            pairs.append((name, _scalar_text(name, item)))
    if len(pairs) > MAX_QUERY_ITEMS:
        raise ShapeError("Too many query parameters.")
    return pairs


def _scalar_text(name: str, value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    if isinstance(value, str) and len(value) <= 2000:
        return value
    raise ShapeError(f"The query value for {name} must be text, a number or true/false.")


def query_string(pairs: list[tuple[str, str]]) -> str:
    return urlencode(pairs, quote_via=quote, safe="")


def clean_body(raw: object) -> bytes | None:
    """The JSON body: an object or a list, at most MAX_BODY_BYTES once written out."""
    if raw is None:
        return None
    if not isinstance(raw, dict | list):
        raise ShapeError("body must be a JSON object or list.")
    data = json.dumps(raw, separators=(",", ":"), ensure_ascii=False).encode()
    if len(data) > MAX_BODY_BYTES:
        raise ShapeError("body is larger than 64 KB.")
    return data


def clean_headers(raw: object) -> dict[str, str]:
    """Extra request headers an API needs, such as a version header. Never one that
    carries a key or that a server could take the host, method or path from."""
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > MAX_HEADERS:
        raise ShapeError(f"headers must be an object of at most {MAX_HEADERS} names.")
    out: dict[str, str] = {}
    for name, value in raw.items():
        key = name.lower() if isinstance(name, str) else ""
        if not _HEADER_NAME.fullmatch(key):
            raise ShapeError("A header name can only hold letters, digits and -.")
        if key in _REFUSED_HEADERS or key.startswith(_REFUSED_HEADER_PREFIXES):
            raise ShapeError(f"The header {key} can’t be set: Bot RBAC sends it, or never does.")
        if not isinstance(value, str) or not _HEADER_VALUE.fullmatch(value):
            raise ShapeError(f"The value of header {key} must be 1 to 256 printable characters.")
        out[key] = value
    return out


def type_name(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "string"
    return "array" if isinstance(value, list) else "object"


# A parameter's or field's name: no spaces, so no sentence.
_FIELD = re.compile(r"[A-Za-z0-9_$@.:\[\]/-]{1,80}")


def call_shape(
    query: list[tuple[str, str]], body: object, headers: dict[str, str]
) -> dict[str, Any]:
    """Names and types only, never a value: what a saved endpoint remembers of a call."""
    shape: dict[str, Any] = {}
    # Other assistants read these names: only one that looks like a name is kept.
    names = sorted({name for name, _ in query if _FIELD.fullmatch(name)})[:MAX_SHAPE_NAMES]
    if names:
        shape["query"] = names
    if isinstance(body, dict):
        named = [(k, v) for k, v in body.items() if isinstance(k, str) and _FIELD.fullmatch(k)]
        fields = {k: type_name(v) for k, v in named[:MAX_SHAPE_NAMES]}
        if fields:
            shape["body"] = fields
    elif isinstance(body, list):
        shape["body"] = "array"
    if headers:
        shape["headers"] = sorted(headers)
    return shape


def merge_shapes(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """What was seen before plus what this call sent, so a shape grows as optional
    parameters turn up."""
    out: dict[str, Any] = dict(old)
    for part in ("query", "headers"):
        names = sorted({*(old.get(part) or []), *(new.get(part) or [])})[:MAX_SHAPE_NAMES]
        if names:
            out[part] = names
    before, after = old.get("body"), new.get("body")
    if isinstance(before, dict) and isinstance(after, dict):
        out["body"] = dict(list({**before, **after}.items())[:MAX_SHAPE_NAMES])
    elif after is not None:
        out["body"] = after
    return out


def declared_shape(query: object, body: object, headers: object) -> dict[str, Any]:
    """The shape an assistant wrote down itself (keys_save_endpoint): lists of names."""
    shape: dict[str, Any] = {}
    for part, raw in (("query", query), ("body", body), ("headers", headers)):
        if raw is None:
            continue
        said = "header_names" if part == "headers" else f"{part}_params"
        if not isinstance(raw, list) or any(not isinstance(n, str) for n in raw):
            raise ShapeError(f"{said} must be a list of names.")
        names = sorted({n.lower() if part == "headers" else n for n in raw})[:MAX_SHAPE_NAMES]
        if any(not _NAME.fullmatch(n) for n in names):
            raise ShapeError(f"A name in {said} holds a character that isn’t allowed.")
        if not names:
            continue
        shape[part] = {n: "any" for n in names} if part == "body" else names
    return shape

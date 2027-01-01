"""The sandbox's network proxy (prototype): the agent reaches only the hosts the `net/` rules allow.

In `--network rules` mode the agent runs in a network namespace of its own that holds only
loopback. Root creates that namespace (`botrbac vm isolate`) before it drops every privilege,
opens a listening socket on 127.0.0.1 inside it, and hands that socket to this proxy over a Unix
socket under /srv (root's only). The proxy runs in the container's ordinary namespace, so it
accepts the agent's connections on one side and opens its own on the other. There is no relay
process for the agent to change, and no route out but the proxy.

For each connection (HTTP CONNECT, a plain-HTTP request in absolute form, or SOCKS5 CONNECT):

1. The host is checked against the rules (`netrules`): `net/deny` first, then `net/allow`,
   refused by default. For a plain-HTTP request the `Host` header must name the same host; for a
   TLS tunnel the ClientHello's server name (SNI) must too.
2. The proxy resolves the name itself. Any address that is not public is refused unless a rule
   names it. The connection then goes to an address it checked, never to the name again, so a
   second DNS answer cannot swap in another address. (Through an upstream proxy the upstream
   connects by name; see below.)
3. Every decision is an audit row (op `net`), rate limited like the file rows.

Secrets (`vm run --secret NAME=host,…`): the agent gets `NAME=botrbac-placeholder-…`; the real
value is in a root-only file the proxy reads. A host may carry a path (`host/prefix`) and
`--secret-methods NAME=GET,…` names methods: the secret is then for those requests only, and any
other request to that host is refused. For a host a secret is bound to, the proxy ends the
agent's TLS itself with a certificate from a per-run CA (whose key never leaves this process,
which can sign only for the bound names, and which expires after a week), puts the value in place
of the placeholder in request headers, and opens TLS to the real host, checking its certificate
against the system CAs (and the upstream proxy's CA, if one is given). A placeholder sent to any
other host, in clear text or inside a TLS session the proxy opened, closes the connection.

An upstream proxy (`BOTRBAC_UPSTREAM_PROXY`, else `HTTPS_PROXY`) carries the proxy's own
connections. The upstream then resolves names itself: this proxy still refuses a name that
resolves to a non-public address here, but cannot pin the address the upstream uses.
"""

import asyncio
import base64
import contextlib
import contextvars
import dataclasses
import datetime
import fcntl
import ipaddress
import json
import os
import re
import secrets as _random
import socket
import ssl
import stat
import struct
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .netrules import (
    MARKED_ONLY,
    IPAddress,
    NetRules,
    RuleError,
    normalize_host,
    numeric_address,
    parse_ip,
    split_host_port,
    valid_name,
)
from .policyfs import Audit

PLACEHOLDER_PREFIX = "botrbac-placeholder-"
PROXY_PORT = 3128
MAX_HEAD = 64 * 1024
CONNECT_TIMEOUT = 30.0
HEAD_TIMEOUT = 60.0
SELF_CHECK_TARGET = ("1.1.1.1", 443)
_SECRET_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
_TOKEN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
_METHOD = re.compile(r"[A-Z]+")
# What a path limit may be written with: no `%`, `;`, `\`, `?`, `#`, `*`, comma or space, so a
# limit reads one way only (and nobody takes `*` for a wildcard: there are none).
_PREFIX = re.compile(r"(?:/[A-Za-z0-9._~!$&'()+=:@-]+)+")
_BAD_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")
# Headers some servers and frameworks take the method or the path from, over the request line. A
# request with one could be read by the host as another request than the one the limit was
# checked against, so a limited secret is not for it.
OVERRIDE_HEADERS = frozenset(
    {
        "x-http-method-override",
        "x-http-method",
        "x-method-override",
        "x-original-url",
        "x-rewrite-url",
    }
)
# Variables the agent must not inherit from the sandbox's root processes.
_PRIVATE_ENV = ("BOTRBAC_UPSTREAM_PROXY", "BOTRBAC_UPSTREAM_CA", "BOTRBAC_SECRETS")
_PROXY_ENV = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
_CA_ENV = (
    "SSL_CERT_FILE", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE", "GIT_SSL_CAINFO", "PIP_CERT",
    "AWS_CA_BUNDLE", "CARGO_HTTP_CAINFO",
)  # fmt: skip


# The agent's connection being served by the current task, so `open_target` can note where it
# goes (EgressProxy.mark closes the ones to hosts a marked run may no longer reach).
_CLIENT: contextvars.ContextVar[asyncio.StreamWriter | None] = contextvars.ContextVar(
    "botrbac_egress_client", default=None
)


class Refused(Exception):
    """The rules (or a check) say no; the message is the reason, safe for the audit."""


class BadRequest(Exception):
    """The agent's bytes are not HTTP the proxy can check."""


# -- rules, reloaded -------------------------------------------------------------------------


class NetRulesFile:
    """The `net/` rules, read again (at most once a second) when the file changes. Fails closed."""

    def __init__(
        self, path: str | Path, *, learn: bool = False, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.path = Path(path)
        self.learn = learn
        self._clock = clock
        self._lock = threading.Lock()
        self._checked = float("-inf")
        self._stamp: tuple[int, int, int] | None = None
        self._rules = NetRules()
        self.error: str | None = None

    def current(self) -> NetRules:
        with self._lock:
            now = self._clock()
            if now - self._checked >= 1.0:
                self._checked = now
                self._reload()
            return self._rules

    def _reload(self) -> None:
        try:
            st = self.path.stat()
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            if stamp == self._stamp:
                return
            rules = NetRules.from_text(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, RuleError) as exc:
            if self.error is None or self._stamp is not None:
                print(f"botrbac egress: rules unusable, refusing all: {exc}", file=sys.stderr)
            self._rules, self._stamp, self.error = NetRules(), None, str(exc)
            return
        self._rules = dataclasses.replace(rules, learn=self.learn)
        self._stamp, self.error = stamp, None


# -- secrets ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Secret:
    name: str
    value: str = dataclasses.field(repr=False)
    hosts: tuple[str, ...]
    placeholder: str
    # Limits (`--secret NAME=host/prefix`, `--secret-methods NAME=GET,…`). `paths` holds
    # (host, prefix) pairs: a host with none takes any path. No `methods`: any method.
    paths: tuple[tuple[str, str], ...] = ()
    methods: tuple[str, ...] = ()

    def __str__(self) -> str:  # never the value
        return f"secret {self.name}"

    def limited(self, host: str) -> bool:
        return bool(self.methods) or any(h == host for h, _ in self.paths)

    def allows(self, host: str, method: str, path: str | None) -> bool:
        """Whether the secret is for this request to `host`. `path` is from `request_path`:
        None (a path that could be read two ways) fits no path limit."""
        if self.methods and method not in self.methods:
            return False
        prefixes = [p for h, p in self.paths if h == host]
        if not prefixes:
            return True
        # On a segment boundary: `/repos/x` takes `/repos/x` and `/repos/x/…`, not `/repos/xy`.
        return path is not None and any(path == p or path.startswith(p + "/") for p in prefixes)


def new_placeholder() -> str:
    return PLACEHOLDER_PREFIX + _random.token_hex(16)


def check_secret_value(name: str, value: str) -> None:
    if not value:
        raise ValueError(f"the secret {name} is empty")
    if any(c in value for c in "\r\n\0"):
        raise ValueError(f"the secret {name} holds a line break or NUL; it cannot go in a header")
    if not (value.isascii() and value.isprintable()):
        raise ValueError(f"the secret {name} holds characters a header cannot carry")


def parse_bound_hosts(name: str, text: str) -> tuple[str, ...]:
    """'api.example.com,uploads.example.com' -> exact, normalized names (no wildcards)."""
    if not _SECRET_NAME.match(name):
        raise ValueError(f"{name!r} is not a variable name")
    hosts = []
    for part in text.split(","):
        host = normalize_host(part)
        if not host or not valid_name(host) or parse_ip(host) is not None or numeric_address(host):
            raise ValueError(
                f"--secret {name}: {part.strip()!r} is not a host name (exact names only, "
                "no wildcards or addresses)"
            )
        hosts.append(host)
    return tuple(dict.fromkeys(hosts))


def check_path_prefix(name: str, text: str) -> str:
    """A path limit as it is compared: `/repos/x` (no trailing slash; '' for `/`, any path)."""
    if text == "/":
        return ""
    prefix = text.removesuffix("/")
    if not _PREFIX.fullmatch(prefix) or any(seg in (".", "..") for seg in prefix.split("/")):
        raise ValueError(
            f"--secret {name}: {text!r} is not a path to limit to (write it plain, as "
            "/repos/me/project: no %, ;, ?, #, *, \\, comma, space, empty or dot segments)"
        )
    return prefix


def parse_binding(name: str, text: str) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    """'api.example.com/v1,uploads.example.com' -> the hosts, and (host, path prefix) pairs for
    the hosts given with a path. A host is given with paths or without, not both."""
    hosts: list[str] = []
    paths: list[tuple[str, str]] = []
    open_hosts: set[str] = set()
    for part in text.split(","):
        host_text, slash, rest = part.strip().partition("/")
        (host,) = parse_bound_hosts(name, host_text)
        prefix = check_path_prefix(name, "/" + rest) if slash else ""
        if prefix:
            paths.append((host, prefix))
        else:
            open_hosts.add(host)
        hosts.append(host)
    both = sorted(open_hosts & {h for h, _ in paths})
    if both:
        raise ValueError(
            f"--secret {name}: {both[0]} is given both with a path and without; without one "
            "the secret is for every path there"
        )
    return tuple(dict.fromkeys(hosts)), tuple(dict.fromkeys(paths))


def parse_bound_methods(name: str, text: str) -> tuple[str, ...]:
    """'GET,head' -> ('GET', 'HEAD'). Requests are matched exactly, in upper case."""
    if not _SECRET_NAME.match(name):
        raise ValueError(f"{name!r} is not a variable name")
    methods = []
    for part in text.split(","):
        method = part.strip().upper()
        if not _METHOD.fullmatch(method) or method == "CONNECT":
            raise ValueError(f"--secret-methods {name}: {part.strip()!r} is not a method")
        methods.append(method)
    return tuple(dict.fromkeys(methods))


def request_path(target: str) -> str | None:
    """The path of a request target (`/v1/x?y` -> `/v1/x`), decoded, to check against a path
    limit; None when the host could read the path another way than this proxy does.

    Nothing is tidied up: the request goes out as it came, so a path is either one every server
    reads alike, or it fits no limit. That leaves out a path with `.` or `..` segments (also
    percent-encoded, or with `;parameters`, which some servers drop first), an empty segment
    (`//`), a backslash, an encoded `/` or `%` (`%2f`, `%25`: decoded once more they change the
    path), a control character, bytes that are not UTF-8 (overlong forms) and text that Unicode
    normalization would change (full-width dots and slashes). Case is kept: `/Repos` is not
    `/repos`."""
    raw = target.partition("?")[0]
    if not raw.startswith("/") or "#" in raw or not raw.isascii() or _BAD_ESCAPE.search(raw):
        return None
    lowered = raw.lower()
    if "%2f" in lowered or "%25" in lowered:
        return None
    try:
        path = urllib.parse.unquote_to_bytes(raw).decode("utf-8")
    except UnicodeDecodeError:
        return None
    if "\\" in path or any(ord(c) < 0x20 or ord(c) == 0x7F for c in path):
        return None
    if unicodedata.normalize("NFKC", path) != path:
        return None
    segments = path.split("/")[1:]
    for i, segment in enumerate(segments):
        if segment.partition(";")[0] in ("", ".", "..") and not (
            segment == "" and i == len(segments) - 1  # a trailing slash
        ):
            return None
    return path


def load_secrets(path: str | Path) -> tuple[Secret, ...]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("the secrets file does not hold a list")
    out = []
    for item in data:
        name, value, placeholder = item["name"], item["value"], item["placeholder"]
        check_secret_value(name, value)
        if not placeholder.startswith(PLACEHOLDER_PREFIX) or placeholder in value:
            raise ValueError(f"bad placeholder for the secret {name}")
        hosts = parse_bound_hosts(name, ",".join(item["hosts"]))
        paths = []
        for host, prefix in item.get("paths") or []:
            if host not in hosts or not prefix or check_path_prefix(name, prefix) != prefix:
                raise ValueError(f"bad path limit for the secret {name}")
            paths.append((host, prefix))
        listed = item.get("methods") or []
        methods = parse_bound_methods(name, ",".join(listed)) if listed else ()
        out.append(Secret(name, value, hosts, placeholder, tuple(paths), methods))
    return tuple(out)


def substitute(value: str, secret: Secret) -> str | None:
    """The header value with the real secret, or None when it holds the placeholder in no shape we
    replace: the placeholder alone, `Bearer <ph>` / `Token <ph>`, or `Basic base64(user:<ph>)`."""
    ph = secret.placeholder
    text = value.strip()
    if text == ph:
        return secret.value
    scheme, sp, rest = text.partition(" ")
    rest = rest.strip()
    if sp and scheme.lower() in ("bearer", "token") and rest == ph:
        return f"{scheme} {secret.value}"
    if sp and scheme.lower() == "basic":
        try:
            decoded = base64.b64decode(rest, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
        user, colon, password = decoded.partition(":")
        if colon and password == ph and ph not in user:
            raw = f"{user}:{secret.value}".encode()
            return f"{scheme} {base64.b64encode(raw).decode('ascii')}"
    return None


def placeholders_in(data: str | bytes, secrets: Iterable[Secret]) -> list[Secret]:
    text = data.decode("latin-1") if isinstance(data, bytes) else data
    found = [s for s in secrets if s.placeholder in text]
    if not found and PLACEHOLDER_PREFIX in text:
        # Not one of this run's, but still a placeholder: never let one through to a stray host.
        found = [Secret("(unknown)", "-", (), PLACEHOLDER_PREFIX)]
    return found


# -- HTTP/1.1 plumbing -----------------------------------------------------------------------

Headers = list[tuple[str, str]]


async def read_head(reader: asyncio.StreamReader, *, first: bytes = b"") -> bytes | None:
    """One request or response head, ending in a blank line; None at a clean end of stream."""
    try:
        data = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial and not first:
            return None
        raise BadRequest("the connection ended in the middle of a head") from exc
    except asyncio.LimitOverrunError as exc:
        raise BadRequest("the head is too long") from exc
    data = first + data
    if len(data) > MAX_HEAD:
        raise BadRequest("the head is too long")
    return data


def parse_head(data: bytes) -> tuple[str, Headers]:
    text = data.decode("latin-1")
    lines = text[:-4].split("\r\n")
    start, headers = lines[0], []
    # A bare CR or LF (or a NUL) inside a line: a host that reads a bare LF as the end of a
    # line would see a header this proxy never parsed, perhaps another Content-Length, and the
    # two would disagree on where the message ends.
    if any(c in line for line in lines for c in "\r\n\0"):
        raise BadRequest("a bare line break or NUL in the head")
    for line in lines[1:]:
        if not line or line[0] in " \t":
            raise BadRequest("folded or empty header line")
        name, sep, value = line.partition(":")
        if not sep or not _TOKEN.match(name):
            raise BadRequest(f"bad header line {line[:40]!r}")
        headers.append((name, value.strip()))
    return start, headers


def serialize(start: str, headers: Headers) -> bytes:
    out = start + "\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers) + "\r\n"
    return out.encode("latin-1")


def get_all(headers: Headers, name: str) -> list[str]:
    name = name.lower()
    return [v for k, v in headers if k.lower() == name]


def connection_tokens(headers: Headers) -> set[str]:
    return {t.strip().lower() for v in get_all(headers, "connection") for t in v.split(",")}


def body_framing(
    headers: Headers, *, request: bool, method: str = "", status: int = 0
) -> tuple[str, int]:
    """('none', 0) | ('length', n) | ('chunked', 0) | ('close', 0)."""
    if not request and (method == "HEAD" or 100 <= status < 200 or status in (204, 304)):
        return "none", 0
    te = get_all(headers, "transfer-encoding")
    lengths = {v.strip() for v in get_all(headers, "content-length")}
    if te:
        if request and (lengths or len(te) != 1 or te[0].strip().lower() != "chunked"):
            raise BadRequest("only Transfer-Encoding: chunked, without Content-Length")
        codings = [c.strip().lower() for v in te for c in v.split(",")]
        return ("chunked", 0) if codings[-1] == "chunked" else ("close", 0)
    if lengths:
        if len(lengths) != 1 or not next(iter(lengths)).isdigit():
            raise BadRequest("bad Content-Length")
        return "length", int(next(iter(lengths)))
    return ("none", 0) if request else ("close", 0)


async def copy_body(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, framing: tuple[str, int]
) -> None:
    kind, n = framing
    if kind == "length":
        while n > 0:
            chunk = await reader.read(min(n, 65536))
            if not chunk:
                raise BadRequest("the body ended early")
            writer.write(chunk)
            await writer.drain()
            n -= len(chunk)
    elif kind == "chunked":
        while True:
            line = await reader.readuntil(b"\r\n")
            size, ext = chunk_size(line)
            # The size written out again in one form, so the host reads the size the proxy read.
            writer.write(b"%x%s\r\n" % (size, ext))
            if size == 0:
                while True:  # trailers, then the blank line
                    trailer = await reader.readuntil(b"\r\n")
                    if b"\n" in trailer[:-2] or b"\r" in trailer[:-2]:
                        raise BadRequest("a bare line break in a chunk trailer")
                    writer.write(trailer)
                    if trailer == b"\r\n":
                        break
                await writer.drain()
                return
            await copy_body(reader, writer, ("length", size))
            end = await reader.readexactly(2)
            if end != b"\r\n":
                raise BadRequest("bad chunk end")
            writer.write(end)
    elif kind == "close":
        while chunk := await reader.read(65536):
            writer.write(chunk)
            await writer.drain()


_CHUNK_LINE = re.compile(rb"([0-9A-Fa-f]{1,16})((?:;[\t -~]*)?)\r\n")


def chunk_size(line: bytes) -> tuple[int, bytes]:
    """(size, `;extension` or b"") of a chunk-size line (hex digits, extension, CRLF), strictly.

    Python's `int(x, 16)` also takes `0x10`, `1_0`, `+5` and spaces, which a host may read as
    another size: the body would then end in a different place for the proxy and the host."""
    match = _CHUNK_LINE.fullmatch(line)
    if match is None:
        raise BadRequest("bad chunk size")
    return int(match.group(1), 16), match.group(2)


def origin_form(target: str, host: str) -> str:
    """The request target as a path (`/v1?x`), for a request to the bound `host`.

    A server must take the host from an absolute URL and ignore `Host` (RFC 9112 3.2.2), so an
    absolute URL naming another host would carry the key there: only `host` itself is accepted,
    and it is rewritten to the path."""
    if target.startswith("/") and not target.startswith("//"):  # `//host/x` reads as a host
        return target
    url = urllib.parse.urlsplit(target)
    if url.scheme.lower() not in ("http", "https") or not url.hostname:
        raise BadRequest("the request target must be a path")
    try:
        same = normalize_host(url.hostname) == host and url.username is None
    except RuleError:
        same = False
    if not same:
        raise BadRequest(f"the request target names another host than {host}")
    return (url.path or "/") + (f"?{url.query}" if url.query else "")


class Scanner:
    """Finds placeholders in a byte stream. Nothing is held back (that would stall a protocol
    waiting for its answer); the last bytes are kept so a placeholder split over two reads is
    still found, and at most the start of its fixed prefix (no secret) has gone out by then."""

    def __init__(self, secrets: Sequence[Secret] = ()) -> None:
        self.token = PLACEHOLDER_PREFIX.encode()  # every placeholder starts with it
        self.tail = b""

    def feed(self, data: bytes) -> bytes | None:
        """`data`, safe to send, or None when a placeholder is in the stream."""
        buf = self.tail + data
        if self.token in buf:
            return None
        self.tail = buf[-(len(self.token) - 1) :]
        return data


class _PlaceholderFound(Exception):
    pass


class _ScanningWriter:
    """A writer for `copy_body` that refuses a secret placeholder going through it."""

    def __init__(self, writer: asyncio.StreamWriter, scanner: Scanner) -> None:
        self.writer = writer
        self.scanner = scanner

    def write(self, data: bytes) -> None:
        safe = self.scanner.feed(data)
        if safe is None:
            raise _PlaceholderFound
        self.writer.write(safe)

    async def drain(self) -> None:
        await self.writer.drain()


async def pipe(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    scanner: Scanner | None = None,
    on_found: Callable[[], None] | None = None,
) -> None:
    try:
        while chunk := await reader.read(65536):
            if scanner is not None:
                safe = scanner.feed(chunk)
                if safe is None:
                    if on_found:
                        on_found()
                    return
                chunk = safe
            writer.write(chunk)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except (OSError, asyncio.IncompleteReadError, ssl.SSLError):
        pass


async def splice(
    a_r: asyncio.StreamReader,
    a_w: asyncio.StreamWriter,
    b_r: asyncio.StreamReader,
    b_w: asyncio.StreamWriter,
    scanner: Scanner | None = None,
    on_found: Callable[[], None] | None = None,
) -> None:
    """Copy both ways until both sides end (or the scanner finds a placeholder going a -> b)."""
    found = asyncio.Event()

    def hit() -> None:
        found.set()
        if on_found:
            on_found()

    up = asyncio.ensure_future(pipe(a_r, b_w, scanner, hit))
    down = asyncio.ensure_future(pipe(b_r, a_w))
    done, _ = await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
    if up in done and not found.is_set():
        await down  # the agent finished sending; let the answer arrive
    for task in (up, down):
        task.cancel()
    await asyncio.gather(up, down, return_exceptions=True)


def sni_from_client_hello(data: bytes) -> tuple[bool, str | None]:
    """(complete, server name) for the first TLS record; complete=False if it cannot be parsed."""
    try:
        if data[0] != 0x16 or data[5] != 0x01:
            return False, None
        rec_len = struct.unpack("!H", data[3:5])[0]
        body = data[5 : 5 + rec_len]
        hs_len = int.from_bytes(body[1:4], "big")
        if hs_len + 4 > len(body):
            return False, None  # a ClientHello split over several records
        p = 4 + 2 + 32  # type+len, version, random
        p += 1 + body[p]  # session id
        p += 2 + struct.unpack("!H", body[p : p + 2])[0]  # cipher suites
        p += 1 + body[p]  # compression
        if p >= 4 + hs_len:
            return True, None
        end = p + 2 + struct.unpack("!H", body[p : p + 2])[0]
        p += 2
        while p + 4 <= end:
            ext, ext_len = struct.unpack("!HH", body[p : p + 4])
            p += 4
            if ext == 0:
                q = p + 2
                while q + 3 <= p + ext_len:
                    kind, n = body[q], struct.unpack("!H", body[q + 1 : q + 3])[0]
                    if kind == 0:
                        return True, body[q + 3 : q + 3 + n].decode("ascii")
                    q += 3 + n
            p += ext_len
        return True, None
    except (IndexError, struct.error, UnicodeDecodeError):
        return False, None


async def read_tls_record(reader: asyncio.StreamReader) -> bytes:
    head = await reader.readexactly(1)  # no time limit: the host may speak first
    if head != b"\x16":
        return head
    rest = await asyncio.wait_for(reader.readexactly(4), HEAD_TIMEOUT)
    n = struct.unpack("!H", rest[2:4])[0]
    body = await asyncio.wait_for(reader.readexactly(n), HEAD_TIMEOUT)
    return head + rest + body


# -- the per-run CA --------------------------------------------------------------------------


class CertAuthority:
    """A CA made for one run: its key stays in this process, it signs only for `hosts` (X.509 name
    constraints), and it expires after `lifetime`. Leaf keys go in a root-only folder."""

    def __init__(
        self,
        hosts: Iterable[str],
        *,
        lifetime: datetime.timedelta = datetime.timedelta(days=7),
        state_dir: str | Path | None = None,
    ) -> None:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        self._x509, self._hashes, self._ec, self._ser = x509, hashes, ec, serialization
        self.hosts = tuple(hosts)
        self.lifetime = lifetime
        self._key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.datetime.now(datetime.UTC)
        self._not_before = now - datetime.timedelta(hours=1)
        self._not_after = now + lifetime
        name = x509.Name(
            [x509.NameAttribute(NameOID.COMMON_NAME, "botrbac sandbox CA (one run only)")]
        )
        builder = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(self._key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(self._not_before)
            .not_valid_after(self._not_after)
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(False, False, False, False, False, True, True, False, False),
                critical=True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(self._key.public_key()), critical=False
            )
        )
        if self.hosts:
            permitted: list[x509.GeneralName] = [x509.DNSName(h) for h in self.hosts]
            builder = builder.add_extension(
                x509.NameConstraints(permitted_subtrees=permitted, excluded_subtrees=None),
                critical=True,
            )
        self.cert = builder.sign(self._key, hashes.SHA256())
        self.cert_pem = self.cert.public_bytes(serialization.Encoding.PEM)
        self._dir = Path(state_dir) if state_dir else Path(tempfile.mkdtemp(prefix="botrbac-tls-"))
        self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self._dir, 0o700)
        self._contexts: dict[str, ssl.SSLContext] = {}

    def server_context(self, host: str) -> ssl.SSLContext:
        if host in self._contexts:
            return self._contexts[host]
        x509, ec = self._x509, self._ec
        key = ec.generate_private_key(ec.SECP256R1())
        cert = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(x509.oid.NameOID.COMMON_NAME, host)]))
            .issuer_name(self.cert.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(self._not_before)
            .not_valid_after(self._not_after)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(self._key.public_key()),
                critical=False,
            )
            .sign(self._key, self._hashes.SHA256())
        )
        ser = self._ser
        path = self._dir / f"{_random.token_hex(8)}.pem"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(
                key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())
                + cert.public_bytes(ser.Encoding.PEM)
                + self.cert_pem
            )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(path)
        path.unlink()
        ctx.set_alpn_protocols(["http/1.1"])
        self._contexts[host] = ctx
        return ctx


def system_ca_file() -> str | None:
    paths = ssl.get_default_verify_paths()
    for candidate in (paths.cafile, paths.openssl_cafile, "/etc/ssl/certs/ca-certificates.crt"):
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


def write_trust(ca: CertAuthority, out_dir: str | Path) -> tuple[Path, Path]:
    """The CA certificate alone, and the system CAs plus it, readable by the agent."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    os.chmod(out, 0o755)  # noqa: S103 - the agent reads the CA certificate
    ca_path, bundle = out / "egress-ca.pem", out / "ca-bundle.pem"
    system = system_ca_file()
    base = Path(system).read_bytes() if system else b""
    for path, data in ((ca_path, ca.cert_pem), (bundle, base.rstrip(b"\n") + b"\n" + ca.cert_pem)):
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    return ca_path, bundle


# -- the proxy -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Upstream:
    host: str
    port: int
    auth: str | None = None  # a Proxy-Authorization value

    @classmethod
    def from_url(cls, url: str) -> "Upstream":
        parts = urllib.parse.urlsplit(url if "://" in url else f"http://{url}")
        if parts.scheme != "http" or not parts.hostname:
            raise ValueError("the upstream proxy must be an http:// URL")
        auth = None
        if parts.username is not None:
            user = urllib.parse.unquote(parts.username)
            pw = urllib.parse.unquote(parts.password or "")
            auth = "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode("ascii")
        return cls(parts.hostname, parts.port or 80, auth)


Resolver = Callable[[str, int], Awaitable[list[IPAddress]]]
Reply = Callable[[bool, int, str], Awaitable[None]]


async def system_resolve(host: str, port: int) -> list[IPAddress]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    out: list[IPAddress] = []
    for info in infos:
        addr = parse_ip(str(info[4][0]).split("%")[0])
        if addr is not None and addr not in out:
            out.append(addr)
    return out


def _authority(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


class EgressProxy:
    def __init__(
        self,
        rules: Callable[[], NetRules],
        audit: Audit | None = None,
        *,
        secrets: Sequence[Secret] = (),
        ca: CertAuthority | None = None,
        upstream: Upstream | None = None,
        upstream_ca: str | None = None,
        resolve: Resolver = system_resolve,
        verify: ssl.SSLContext | None = None,
    ) -> None:
        self.rules = rules
        self.audit = audit or Audit(None)
        self.secrets = tuple(secrets)
        if self.secrets and ca is None:
            ca = CertAuthority({h for s in self.secrets for h in s.hosts})
        self.ca = ca
        self.upstream = upstream
        self.resolve = resolve
        if verify is None:
            verify = ssl.create_default_context()
            verify.minimum_version = ssl.TLSVersion.TLSv1_2
            if upstream_ca:
                verify.load_verify_locations(cafile=upstream_ca)
        verify.set_alpn_protocols(["http/1.1"])
        self.verify = verify
        # Set once the agent has read a marked file (marks.py): the path that did it.
        self.marked: str | None = None
        # The agent's open connections -> (host, port) once known.
        self._conns: dict[asyncio.StreamWriter, tuple[str, int] | None] = {}

    # -- marked files --

    def mark(self, path: str) -> None:
        """The agent is about to read a marked file. From here on only `net/allow-marked`
        hosts are allowed, and connections open to any other host are closed now, so nothing
        read after this can leave through one. The filesystem waits for this to return."""
        if self.marked is None:
            self.marked = path or "?"
            self.audit.write(
                "net-marked", "-", "-", f"a marked file was read ({_shown(path)}); "
                "only net/allow-marked hosts from now on",
            )  # fmt: skip
        rules = self.rules()
        for writer, target in list(self._conns.items()):
            if target is not None and rules.decide(*target, marked=True).allowed:
                continue
            if target is not None:
                self.log(_authority(*target), False, f"{MARKED_ONLY}; connection closed")
            transport = writer.transport
            if transport is not None:
                transport.abort()

    # -- decisions --

    def log(self, target: str, allowed: bool, reason: str) -> None:
        self.audit.write("net", target, "allow" if allowed else "deny", reason)

    async def open_target(
        self, host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, str]:
        """Check the rules, resolve, check every address, connect to one that was checked."""
        try:
            name = normalize_host(host)
        except RuleError as exc:
            raise Refused("not a host name") from exc
        client = _CLIENT.get()
        if client is not None and client in self._conns:
            self._conns[client] = (name, port)
        rules = self.rules()
        decision = rules.decide(name, port, marked=self.marked is not None)
        if not decision.allowed:
            raise Refused(decision.reason)
        literal = parse_ip(name)
        if literal is not None:
            addrs = [literal]
        else:
            try:
                addrs = await asyncio.wait_for(self.resolve(name, port), CONNECT_TIMEOUT)
            except (OSError, TimeoutError) as exc:
                if self.upstream is None:
                    raise Refused(f"cannot resolve {name}") from exc
                addrs = []  # the upstream proxy resolves it
            if not addrs and self.upstream is None:
                raise Refused(f"{name} has no address")
        for addr in addrs:
            # One non-public answer refuses the name: the agent must not pick it by retrying.
            checked = rules.check_address(addr, port)
            if not checked.allowed:
                raise Refused(checked.reason)
        if self.upstream is not None:
            target = str(literal) if literal is not None else name
            reader, writer = await self._via_upstream(target, port)
            self._still_allowed(name, port, writer)
            return reader, writer, decision.reason + " (via the upstream proxy)"
        last: Exception | None = None
        for addr in addrs:
            try:
                reader, writer = await self.connect_direct(str(addr), port)
            except (OSError, TimeoutError) as exc:
                last = exc
                continue
            self._still_allowed(name, port, writer)
            return reader, writer, f"{decision.reason}, {addr}"
        raise OSError(f"cannot connect to {name}:{port}: {last}")

    def _still_allowed(self, name: str, port: int, writer: asyncio.StreamWriter) -> None:
        """A marked file may have been read while this connection was being made."""
        if self.marked is not None and not self.rules().decide(name, port, marked=True).allowed:
            writer.close()
            raise Refused(MARKED_ONLY)

    async def connect_direct(
        self, addr: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Connect to an address already checked (never a name: nothing is resolved again)."""
        assert parse_ip(addr) is not None
        return await asyncio.wait_for(
            asyncio.open_connection(addr, port, limit=MAX_HEAD + 1), CONNECT_TIMEOUT
        )

    async def _via_upstream(
        self, target: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        assert self.upstream is not None
        up = self.upstream
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(up.host, up.port, limit=MAX_HEAD + 1), CONNECT_TIMEOUT
        )
        auth = _authority(target, port)
        lines = [f"CONNECT {auth} HTTP/1.1", f"Host: {auth}"]
        if up.auth:
            lines.append(f"Proxy-Authorization: {up.auth}")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        await writer.drain()
        try:
            head = await read_head(reader)
            if head is None:
                raise OSError("the upstream proxy closed the connection")
            start, _ = parse_head(head)
        except BadRequest as exc:
            writer.close()
            raise OSError(f"the upstream proxy answered badly: {exc}") from exc
        parts = start.split(" ", 2)
        if len(parts) < 2 or parts[1] != "200":
            writer.close()
            raise OSError(f"the upstream proxy refused: {start[:80]}")
        return reader, writer

    def bound(self, host: str) -> list[Secret]:
        return [s for s in self.secrets if host in s.hosts]

    # -- connections --

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._conns[writer] = None
        _CLIENT.set(writer)
        try:
            first = await asyncio.wait_for(reader.readexactly(1), HEAD_TIMEOUT)
            if first == b"\x05":
                await self._socks(reader, writer)
                return
            head = await read_head(reader, first=first)
            if head is None:
                return
            start, headers = parse_head(head)
            parts = start.split(" ")
            if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
                raise BadRequest("not an HTTP/1.x request")
            method, target, _ = parts
            if method == "CONNECT":
                await self._connect(reader, writer, target)
            else:
                await self._plain(reader, writer, method, target, headers, head)
        except BadRequest as exc:
            self.log("-", False, f"bad request: {exc}")
            await _send_error(writer, 400, str(exc))
        except (OSError, asyncio.IncompleteReadError, TimeoutError, ssl.SSLError):
            pass
        finally:
            self._conns.pop(writer, None)
            writer.close()
            with contextlib.suppress(Exception):  # noqa: BLE001 - closing
                await writer.wait_closed()

    async def _connect(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, target: str
    ) -> None:
        try:
            host, port = split_host_port(target)
        except RuleError as exc:
            raise BadRequest(str(exc)) from exc
        if port is None:
            raise BadRequest("CONNECT needs host:port")

        async def reply(ok: bool, status: int, reason: str) -> None:
            if ok:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
            else:
                await _send_error(writer, status, reason)

        await self.tunnel(reader, writer, host, port, reply)

    async def tunnel(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        host: str,
        port: int,
        reply: Reply,
    ) -> None:
        try:
            name = normalize_host(host)
        except RuleError:
            name = host
        where = _authority(name, port)
        try:
            up_r, up_w, why = await self.open_target(name, port)
        except Refused as exc:
            self.log(where, False, str(exc))
            await reply(False, 403, f"botrbac: {where} is not allowed: {exc}")
            return
        except (OSError, TimeoutError) as exc:
            self.log(where, False, f"cannot connect: {exc}")
            await reply(False, 502, f"botrbac: cannot connect to {where}")
            return
        try:
            bound = self.bound(name)
            if bound:
                self.log(where, True, f"{why}; TLS opened by the proxy for {_names(bound)}")
                await reply(True, 200, "")
                await self._mitm(reader, writer, up_r, up_w, name, where, bound)
                return
            await reply(True, 200, "")
            # The host's bytes flow at once (SSH and SMTP servers speak first); the agent's
            # first bytes are held until their TLS server name, if any, has been checked.
            down = asyncio.ensure_future(pipe(up_r, writer))
            try:
                hello = await read_tls_record(reader)
            except (asyncio.IncompleteReadError, TimeoutError, OSError):
                down.cancel()
                return
            if hello[:1] == b"\x16":
                complete, sni = sni_from_client_hello(hello)
                problem = None
                if not complete:
                    problem = "a TLS ClientHello the proxy cannot read"
                elif sni is not None and normalize_host(sni) != name:
                    problem = f"TLS server name {sni[:100]!r} is not {name}"
                if problem:
                    down.cancel()
                    self.log(where, False, problem)
                    return
            self.log(where, True, why)
            scanner = Scanner(self.secrets)
            if scanner.feed(hello) is None:
                down.cancel()
                self._log_placeholder(where, hello)
                return
            up_w.write(hello)
            found = asyncio.Event()

            def hit() -> None:
                found.set()
                self._log_placeholder(where, b"")

            up = asyncio.ensure_future(pipe(reader, up_w, scanner, hit))
            done, _ = await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
            if up in done and not found.is_set():
                await down
            for task in (up, down):
                task.cancel()
            await asyncio.gather(up, down, return_exceptions=True)
        finally:
            up_w.close()

    def _log_placeholder(self, where: str, data: bytes) -> None:
        found = placeholders_in(data, self.secrets) if data else []
        names = _names(found) if found else "a secret placeholder"
        self.log(where, False, f"{names} sent to a host it is not bound to; connection closed")

    async def _plain(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        method: str,
        target: str,
        headers: Headers,
        head: bytes,
    ) -> None:
        url = urllib.parse.urlsplit(target)
        if url.scheme != "http" or not url.hostname:
            raise BadRequest("send http:// URLs in absolute form, and use CONNECT for https")
        try:
            name = normalize_host(url.hostname)
            port = url.port or 80
        except (ValueError, RuleError) as exc:
            raise BadRequest("bad URL") from exc
        where = _authority(name, port)
        hosts = get_all(headers, "host")
        if len(hosts) > 1:
            raise BadRequest("more than one Host header")
        if hosts:
            try:
                header_host = normalize_host(split_host_port(hosts[0])[0])
            except RuleError as exc:
                raise BadRequest("bad Host header") from exc
            if header_host != name:
                self.log(where, False, f"Host header names {header_host[:100]}, not {name}")
                await _send_error(writer, 403, "botrbac: the Host header must match the URL")
                return
        found = placeholders_in(head, self.secrets)
        if found:
            self.log(where, False, f"{_names(found)} in a plain-HTTP request; secrets go only over "
                     "HTTPS to their bound hosts")  # fmt: skip
            await _send_error(writer, 403, "botrbac: a secret placeholder cannot go there")
            return
        origin = (url.path or "/") + (f"?{url.query}" if url.query else "")
        drop = {"proxy-authorization", "proxy-connection", "connection", "keep-alive"}
        drop |= connection_tokens(headers)
        kept = [(k, v) for k, v in headers if k.lower() not in drop]
        if not hosts:
            kept.insert(0, ("Host", url.netloc.rpartition("@")[2]))
        kept.append(("Connection", "close"))
        # The body is framed by the headers that go out, so a Content-Length named in
        # `Connection` (and so dropped) leaves no body to send.
        framing = body_framing(kept, request=True)
        try:
            up_r, up_w, why = await self.open_target(name, port)
        except Refused as exc:
            self.log(where, False, str(exc))
            await _send_error(writer, 403, f"botrbac: {where} is not allowed: {exc}")
            return
        except (OSError, TimeoutError) as exc:
            self.log(where, False, f"cannot connect: {exc}")
            await _send_error(writer, 502, f"botrbac: cannot connect to {where}")
            return
        self.log(where, True, why)
        try:
            up_w.write(serialize(f"{method} {origin} HTTP/1.1", kept))
            await up_w.drain()
            # One request per connection: its body as its headers frame it, and nothing after.
            # Bytes past it would be a second request the checks above never saw (another Host,
            # on a server that hosts several), so they end the connection.
            up = asyncio.ensure_future(self._plain_body(reader, up_w, framing, where))
            down = asyncio.ensure_future(pipe(up_r, writer))
            done, _ = await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
            if up in done and not up.cancelled() and up.exception() is None and up.result():
                await down  # the request went out whole; let the answer arrive
            for task in (up, down):
                task.cancel()
            await asyncio.gather(up, down, return_exceptions=True)
        finally:
            up_w.close()

    async def _plain_body(
        self,
        reader: asyncio.StreamReader,
        up_w: asyncio.StreamWriter,
        framing: tuple[str, int],
        where: str,
    ) -> bool:
        """Send a plain-HTTP request's body, then wait for the agent to stop sending. True if it
        sent nothing more; False (with the connection to end) if it did, or if the body held a
        secret placeholder or was malformed."""
        scanning = _ScanningWriter(up_w, Scanner(self.secrets))
        try:
            await copy_body(reader, scanning, framing)  # type: ignore[arg-type]
        except _PlaceholderFound:
            self._log_placeholder(where, b"")
            return False
        except BadRequest as exc:
            self.log(where, False, f"bad request body: {exc}")
            return False
        except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            return False
        try:
            more = await reader.read(1)
        except (OSError, asyncio.IncompleteReadError):
            return False
        if more:
            self.log(where, False, "more bytes after the request: one request per plain-HTTP "
                     "connection; connection closed")  # fmt: skip
            return False
        return True

    async def _mitm(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        up_r: asyncio.StreamReader,
        up_w: asyncio.StreamWriter,
        name: str,
        where: str,
        bound: list[Secret],
    ) -> None:
        assert self.ca is not None
        try:
            await writer.start_tls(self.ca.server_context(name))
        except (OSError, ssl.SSLError, ConnectionError) as exc:
            self.log(where, False, f"TLS with the agent failed: {type(exc).__name__}")
            return
        try:
            await up_w.start_tls(self.verify, server_hostname=name)
        except (OSError, ssl.SSLError, ConnectionError) as exc:
            self.log(where, False, f"the certificate of {name} is not trusted: {exc}")
            await _send_error(writer, 502, f"botrbac: cannot verify {name}")
            return
        others = [s for s in self.secrets if s not in bound]
        while True:
            try:
                head = await read_head(reader)
                if head is None:
                    return
                start, headers = parse_head(head)
                parts = start.split(" ")
                if len(parts) != 3 or not parts[2].startswith("HTTP/1.") or parts[0] == "CONNECT":
                    raise BadRequest("not an HTTP/1.x request")
                method = parts[0]
                hosts = get_all(headers, "host")
                header_host = (
                    normalize_host(split_host_port(hosts[0])[0]) if len(hosts) == 1 else ""
                )
                if header_host != name:
                    self.log(where, False, f"Host header is not {name}; nothing sent")
                    await _send_error(writer, 403, "botrbac: the Host header must name the host")
                    return
                target = origin_form(parts[1], name)
                start = f"{method} {target} {parts[2]}"
                # A secret limited to methods or paths is for those requests only. A request
                # that fits no secret bound here is refused, with or without a placeholder:
                # this TLS session is open only to put a key in.
                override = any(k.strip().lower() in OVERRIDE_HEADERS for k, _ in headers)
                path = request_path(target)
                usable = [
                    s
                    for s in bound
                    if not s.limited(name) or (not override and s.allows(name, method, path))
                ]
                if not usable:
                    shown = _shown(target)
                    self.log(where, False, f"{method} {shown}: outside what {_names(bound)} "
                             "is limited to; nothing sent")  # fmt: skip
                    await _send_error(writer, 403, "botrbac: the secret is not for this request")
                    return
                rest = head.decode("latin-1")
                for secret in usable:
                    rest = rest.replace(secret.placeholder, "")
                outside = [s for s in bound if s not in usable and s.placeholder in rest]
                if outside:
                    self.log(where, False, f"{method} {_shown(target)}: outside what "
                             f"{_names(outside)} is limited to; nothing sent")  # fmt: skip
                    await _send_error(writer, 403, "botrbac: the secret is not for this request")
                    return
                stray = placeholders_in(rest, others)
                if stray:
                    self.log(where, False, f"{_names(stray)} sent to a host it is not bound to")
                    await _send_error(writer, 403, "botrbac: that placeholder is not for this host")
                    return
                out, used = inject(headers, usable)
                framing = body_framing(out, request=True)
            except (BadRequest, RuleError) as exc:
                self.log(where, False, f"bad request: {exc}")
                await _send_error(writer, 400, str(exc))
                return
            self.log(where, True, f"{method}: {_names(used)} put in" if used else f"{method}")
            up_w.write(serialize(start, out))
            body = asyncio.ensure_future(copy_body(reader, up_w, framing))
            try:
                keep = await self._relay_response(up_r, writer, up_w, reader, method, bound)
                await body
            except (BadRequest, asyncio.IncompleteReadError, OSError, ssl.SSLError):
                body.cancel()
                return
            if not keep or "close" in connection_tokens(headers):
                return

    async def _relay_response(
        self,
        up_r: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        up_w: asyncio.StreamWriter,
        reader: asyncio.StreamReader,
        method: str,
        bound: list[Secret],
    ) -> bool:
        """Copy one response; mask secret values in its headers. True to keep the connection."""
        while True:
            head = await read_head(up_r)
            if head is None:
                raise BadRequest("the host closed the connection")
            start, headers = parse_head(head)
            parts = start.split(" ", 2)
            status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
            writer.write(serialize(start, mask(headers, bound)))
            await writer.drain()
            if status == 101:
                await splice(reader, writer, up_r, up_w)
                return False
            if 100 <= status < 200:
                continue
            framing = body_framing(headers, request=False, method=method, status=status)
            await copy_body(up_r, writer, framing)
            return framing[0] != "close" and "close" not in connection_tokens(headers)

    async def _socks(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        n = (await reader.readexactly(1))[0]
        methods = await reader.readexactly(n)
        if 0 not in methods:
            writer.write(b"\x05\xff")
            return
        writer.write(b"\x05\x00")
        ver, cmd, _, atyp = await reader.readexactly(4)
        if atyp == 1:
            host = str(ipaddress.IPv4Address(await reader.readexactly(4)))
        elif atyp == 4:
            host = str(ipaddress.IPv6Address(await reader.readexactly(16)))
        elif atyp == 3:
            size = (await reader.readexactly(1))[0]
            host = (await reader.readexactly(size)).decode("ascii", "replace")
        else:
            writer.write(b"\x05\x08\x00\x01" + bytes(6))
            return
        port = struct.unpack("!H", await reader.readexactly(2))[0]
        if ver != 5 or cmd != 1:
            writer.write(b"\x05\x07\x00\x01" + bytes(6))  # only CONNECT
            return

        async def reply(ok: bool, status: int, reason: str) -> None:
            code = 0 if ok else (2 if status == 403 else 5)
            writer.write(bytes([5, code, 0, 1]) + bytes(6))
            await writer.drain()

        await self.tunnel(reader, writer, host, port, reply)

    async def serve(self, sockets: Sequence[socket.socket]) -> None:
        servers = [
            await asyncio.start_server(self.handle, sock=s, limit=MAX_HEAD + 1) for s in sockets
        ]
        await asyncio.gather(*(s.serve_forever() for s in servers))


# The request headers a key is put into: the ones APIs read credentials from. A placeholder in
# any other header (a custom one a host might echo back, `Cookie`, `User-Agent`) stays as it is,
# so a bound host that reflects request headers cannot hand the agent the real value through them.
CREDENTIAL_HEADERS = frozenset(
    {
        "authorization",
        "x-api-key",
        "api-key",
        "x-auth-token",
        "private-token",
        "x-goog-api-key",
    }
)


def inject(headers: Headers, bound: Sequence[Secret]) -> tuple[Headers, list[Secret]]:
    out, used = [], []
    for key, value in headers:
        if key.strip().lower() not in CREDENTIAL_HEADERS:
            out.append((key, value))
            continue
        for secret in bound:
            # (a Basic value holds the placeholder base64-encoded, so every value is tried)
            new = substitute(value, secret)
            if new is not None:
                value = new
                if secret not in used:
                    used.append(secret)
                break
        out.append((key, value))
    return out, used


def mask(headers: Headers, secrets: Sequence[Secret]) -> Headers:
    out = []
    for key, value in headers:
        for secret in secrets:
            if secret.value in value:
                value = value.replace(secret.value, secret.placeholder)
        out.append((key, value))
    return out


def _names(secrets: Sequence[Secret]) -> str:
    return ", ".join(f"secret {s.name}" for s in secrets)


def _shown(target: str) -> str:
    """A request target for an audit row: the path only (a query may hold a token), cut short."""
    path = "".join(c if 0x20 < ord(c) < 0x7F else "?" for c in target.partition("?")[0])
    return path if len(path) <= 120 else path[:120] + "…"


async def _send_error(writer: asyncio.StreamWriter, status: int, text: str) -> None:
    reason = {400: "Bad Request", 403: "Forbidden", 502: "Bad Gateway"}.get(status, "Error")
    body = (text.replace("\r", " ").replace("\n", " ") + "\n").encode("utf-8", "replace")
    head = (
        f"HTTP/1.1 {status} {reason}\r\nContent-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    )
    with contextlib.suppress(Exception):  # noqa: BLE001 - the other side may be gone
        writer.write(head.encode("latin-1") + body)
        await writer.drain()


# -- inside the sandbox: the proxy process and the agent's namespace -------------------------


def upstream_from_env(explicit: str | None = None) -> Upstream | None:
    for value in (
        explicit,
        os.environ.get("BOTRBAC_UPSTREAM_PROXY"),
        os.environ.get("HTTPS_PROXY"),
        os.environ.get("https_proxy"),
    ):
        if value:
            return Upstream.from_url(value)
    return None


async def _accept_handoffs(
    proxy: EgressProxy, control: socket.socket, started: list[asyncio.Server]
) -> None:
    """Listening sockets arrive here from `vm isolate` (root only), one per message."""
    loop = asyncio.get_running_loop()
    while True:
        conn, _ = await loop.sock_accept(control)
        with conn:
            creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            _, uid, _ = struct.unpack("3i", creds)
            if uid != 0:
                continue
            conn.setblocking(True)
            conn.settimeout(5)
            try:
                _, fds, _, _ = await asyncio.to_thread(socket.recv_fds, conn, 16, 4)
            except OSError:
                continue
            for fd in fds:
                # Each descriptor on its own: one that is not a listening stream socket is
                # closed and skipped, and never ends this task or strands the ones after it.
                # fstat first: socket.socket(fileno=) raises on anything that is no socket.
                try:
                    if not stat.S_ISSOCK(os.fstat(fd).st_mode):
                        os.close(fd)
                        continue
                    sock = socket.socket(fileno=fd)
                except OSError:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                    continue
                try:
                    if sock.type != socket.SOCK_STREAM:
                        sock.close()
                        continue
                    sock.setblocking(False)
                    server = await asyncio.start_server(proxy.handle, sock=sock, limit=MAX_HEAD + 1)
                except (OSError, ValueError):
                    sock.close()
                    continue
                started.append(server)
            with contextlib.suppress(OSError):
                conn.sendall(b"K")


async def _serve_marks(proxy: EgressProxy, path: str, uid: int = 0) -> asyncio.Server:
    """The filesystem (root, `marks.proxy_notifier`) says here that a marked file is about
    to be read, and waits for the `K`: by then the proxy has narrowed. Any peer but `uid`
    (root) is hung up on without an answer, which the filesystem reads as "refuse"."""

    async def told(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            sock = writer.get_extra_info("socket")
            creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            if struct.unpack("3i", creds)[1] != uid:
                return
            line = await asyncio.wait_for(reader.readline(), 5)
            try:
                said = json.loads(line)
            except ValueError:
                said = {}
            path = said.get("marked") if isinstance(said, dict) else None
            proxy.mark(path if isinstance(path, str) else "")
            writer.write(b"K")
            await writer.drain()
        except (OSError, TimeoutError, struct.error):
            pass
        finally:
            writer.close()

    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    old = os.umask(0o077)
    try:
        return await asyncio.start_unix_server(told, path, limit=8192)
    finally:
        os.umask(old)


def run_proxy(args: Any) -> int:
    """`botrbac vm egress`: serve until killed."""
    audit = Audit(args.audit)
    rules = NetRulesFile(args.rules, learn=bool(args.learn))
    rules.current()
    if rules.error:
        print(f"botrbac egress: {rules.error}", file=sys.stderr)
    secrets: tuple[Secret, ...] = ()
    if args.secrets:
        try:
            secrets = load_secrets(args.secrets)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"botrbac egress: cannot read the secrets: {exc}", file=sys.stderr)
            return 1
    ca = None
    if secrets:
        ca = CertAuthority({h for s in secrets for h in s.hosts}, state_dir=args.state_dir)
        if args.trust_dir:
            write_trust(ca, args.trust_dir)
    try:
        upstream = upstream_from_env(args.upstream_proxy)
    except ValueError as exc:
        print(f"botrbac egress: {exc}", file=sys.stderr)
        return 1
    upstream_ca = args.upstream_ca or os.environ.get("BOTRBAC_UPSTREAM_CA") or None
    if upstream_ca and not os.path.isfile(upstream_ca):
        upstream_ca = None
    proxy = EgressProxy(
        rules.current, audit, secrets=secrets, ca=ca, upstream=upstream, upstream_ca=upstream_ca
    )

    async def main() -> None:
        tasks = []
        servers: list[asyncio.Server] = []
        if args.listen:
            host, port = split_host_port(args.listen)
            servers.append(
                await asyncio.start_server(
                    proxy.handle, host, port or PROXY_PORT, limit=MAX_HEAD + 1
                )
            )
        if getattr(args, "marks", None):
            # Before the control socket, which the entrypoint waits for: once the agent can
            # start, the filesystem can already reach this.
            servers.append(await _serve_marks(proxy, args.marks))
        if args.control:
            control = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(args.control)
            old = os.umask(0o077)
            try:
                control.bind(args.control)
            finally:
                os.umask(old)
            control.listen(4)
            control.setblocking(False)
            tasks.append(asyncio.ensure_future(_accept_handoffs(proxy, control, servers)))
        print("botrbac egress: ready", file=sys.stderr, flush=True)
        await asyncio.Event().wait()

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
    return 0


def loopback_up() -> None:
    """`ip link set lo up` in this network namespace (needs CAP_NET_ADMIN)."""
    siocgifflags, siocsifflags, iff_up = 0x8913, 0x8914, 0x1
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        ifr = struct.pack("16sh22x", b"lo", 0)
        flags = struct.unpack("16sh22x", fcntl.ioctl(s, siocgifflags, ifr))[1]
        fcntl.ioctl(s, siocsifflags, struct.pack("16sh22x", b"lo", flags | iff_up))


def agent_env(base: dict[str, str], port: int, trust_dir: str | None) -> dict[str, str]:
    """The agent's environment: the proxy, the run's CA if any, and nothing private."""
    env = {k: v for k, v in base.items() if k not in _PRIVATE_ENV}
    url = f"http://127.0.0.1:{port}"
    for key in _PROXY_ENV:
        env[key] = url
    env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
    if trust_dir:
        bundle = Path(trust_dir) / "ca-bundle.pem"
        ca = Path(trust_dir) / "egress-ca.pem"
        if bundle.is_file() and ca.is_file():
            for key in _CA_ENV:
                env[key] = str(bundle)
            env["NODE_EXTRA_CA_CERTS"] = str(ca)
    return env


def self_check(target: tuple[str, int] = SELF_CHECK_TARGET, timeout: float = 2.0) -> str | None:
    """None when the agent's namespace cannot reach the internet directly; else what got through."""
    try:
        with socket.create_connection(target, timeout=timeout):
            return f"a direct connection to {target[0]}:{target[1]} succeeded"
    except OSError:
        return None


def run_isolate(args: Any) -> int:
    """`botrbac vm isolate` (root, in the sandbox): a network namespace with only loopback, its
    listening socket handed to the proxy, then the command in that namespace."""
    command = list(args.command_line)
    if not command:
        print("botrbac vm isolate: give a command after --", file=sys.stderr)
        return 2
    audit = Audit(args.audit)
    try:
        os.unshare(os.CLONE_NEWNET)
        loopback_up()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", args.port))
        listener.listen(128)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as ctl:
            ctl.settimeout(10)
            ctl.connect(args.control)
            socket.send_fds(ctl, [b"L"], [listener.fileno()])
            if ctl.recv(1) != b"K":
                raise OSError("the proxy did not take the socket")
        listener.close()
    except (OSError, AttributeError) as exc:
        print(f"botrbac vm isolate: not starting the agent: {exc}", file=sys.stderr)
        return 1
    leak = self_check()
    audit.write("net-self-check", _authority(*SELF_CHECK_TARGET), "deny" if leak else "allow",
                leak or "no direct route out of the agent's namespace")  # fmt: skip
    if leak:
        print(f"botrbac vm isolate: not starting the agent: {leak}", file=sys.stderr)
        return 1
    env = agent_env(dict(os.environ), args.port, args.trust_dir)
    os.execvpe(command[0], command, env)  # noqa: S606 - the sandbox's own command line

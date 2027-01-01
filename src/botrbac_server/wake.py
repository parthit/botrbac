"""Wake a paired assistant with a small HTTPS ping. The message text stays in the mailbox."""

from __future__ import annotations

import base64
import contextlib
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import threading
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection
from typing import Any, cast
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = logging.getLogger(__name__)

SCHEMES = ("bearer", "bearer_and_x_automation_key", "claude_routine")
Lookup = Callable[[str], list[str]]
# Tests' stand-ins for the connection: one answers with a status, one also with a body.
Poster = Callable[[dict[str, str]], int]
Answerer = Callable[[dict[str, str]], tuple[int, bytes]]

# Claude Code routine API trigger:
# POST https://api.anthropic.com/v1/claude_code/routines/<routine_id>/fire
# Bearer is a per-routine token (sk-ant-oat01-...) that can only start that one routine.
CLAUDE_ROUTINE_HOST = "api.anthropic.com"
CLAUDE_ROUTINE_PATH = re.compile(r"^/v1/claude_code/routines/[A-Za-z0-9_-]{1,128}/fire\Z")
CLAUDE_API_VERSION = "2023-06-01"
CLAUDE_ROUTINE_BETA = "experimental-cc-routine-2026-04-01"
DEFAULT_ALLOWLIST = ("api2.cursor.sh", CLAUDE_ROUTINE_HOST)


@dataclass(frozen=True)
class WakeSettings:
    kek: bytes | None = None
    allowlist: tuple[str, ...] = DEFAULT_ALLOWLIST
    timeout: float = 4.0
    lookup: Lookup | None = None
    poster: Poster | None = None
    answerer: Answerer | None = None

    @property
    def ready(self) -> bool:
        return self.kek is not None


def decode_kek(value: str | None) -> bytes | None:
    if value is None or not value.strip():
        return None
    try:
        raw = base64.b64decode(value.strip(), validate=True)
    except Exception:  # noqa: BLE001 - not a key: the caller says so
        return None
    return raw if len(raw) == 32 else None


def _slot_tag(slot: str | None) -> bytes | None:
    return f"bridge:hook:{slot}".encode() if slot else None


def seal(secret: str, kek: bytes, slot: str | None = None) -> tuple[str, str]:
    """Encrypt a sender key. With `slot` (whose wake-up it is), it only opens for that
    slot, so a record copied to another person's or app's slot in the store is useless."""
    nonce = os.urandom(12)
    ciphertext = AESGCM(kek).encrypt(nonce, secret.encode(), _slot_tag(slot))
    return base64.b64encode(ciphertext).decode(), base64.b64encode(nonce).decode()


def open_secret(ciphertext: str, nonce: str, kek: bytes, slot: str | None = None) -> str:
    return (
        AESGCM(kek)
        .decrypt(base64.b64decode(nonce), base64.b64decode(ciphertext), _slot_tag(slot))
        .decode()
    )


# `bound` on a saved mailbox wake-up: what its key's sealing names. Absent: nothing (saved
# before keys were bound). True: the slot. TARGET_BOUND: the slot, the scheme and the
# URL's host and path, so a record whose URL or scheme was changed in the store does not
# open (and the key is never sent there).
TARGET_BOUND = 2


def _target_tag(slot: str, scheme: str, url: str) -> bytes:
    """Associated data for a key sealed for one slot, one scheme and one endpoint. The
    host and path are taken the way `inspect_url` reads them, so a URL written slightly
    differently (case, a trailing space) but naming the same endpoint still opens."""
    parts = urlsplit(url.strip())
    host = parts.hostname.lower().rstrip(".") if parts.hostname else ""
    target = json.dumps([slot, scheme, host, parts.path or "/"], separators=(",", ":"))
    return f"bridge:hook:v2:{target}".encode()


def seal_for_target(secret: str, kek: bytes, slot: str, scheme: str, url: str) -> dict[str, Any]:
    """Seal a sender key for one slot and one endpoint. Returns the record fields to save
    (`ciphertext`, `nonce`, `bound`)."""
    if not slot:
        raise ValueError("webhook_slot_unknown")
    nonce = os.urandom(12)
    ciphertext = AESGCM(kek).encrypt(nonce, secret.encode(), _target_tag(slot, scheme, url))
    return {
        "ciphertext": base64.b64encode(ciphertext).decode(),
        "nonce": base64.b64encode(nonce).decode(),
        "bound": TARGET_BOUND,
    }


def target_bound(record: dict[str, Any]) -> bool:
    """Whether a saved wake-up's key is sealed for its URL and scheme as well as its slot."""
    return record.get("bound") == TARGET_BOUND


def open_record(record: dict[str, Any], kek: bytes, slot: str | None) -> str:
    """The sender key of a saved wake-up, opened for what the record says it was sealed
    for. A key sealed for its endpoint opens only for the URL and scheme the record names
    now, so changing either in the store leaves it shut. Raises on any mismatch."""
    ciphertext, nonce = str(record["ciphertext"]), str(record["nonce"])
    if target_bound(record):
        if not slot:
            raise ValueError("webhook_slot_unknown")
        tag = _target_tag(slot, str(record.get("scheme") or "bearer"), str(record["url"]))
        return (
            AESGCM(kek).decrypt(base64.b64decode(nonce), base64.b64decode(ciphertext), tag).decode()
        )
    return open_secret(ciphertext, nonce, kek, record_slot(record, slot))


def record_slot(record: dict[str, Any], slot: str | None) -> str | None:
    """The slot a saved record's key was sealed for: `slot` once the record says it is
    bound, None for one saved before keys were bound (opened as it was sealed)."""
    if not record.get("bound"):
        return None
    if not slot:
        raise ValueError("webhook_slot_unknown")
    return slot


def hint(secret: str) -> str:
    return secret[-4:]


def inspect_url(raw: str, allowlist: tuple[str, ...] | None) -> tuple[str, str]:
    """The host and path of an address a webhook may have. `allowlist` None: any host, for a
    caller with its own rule about hosts (events/webhooks.py)."""
    parts = urlsplit(raw.strip())
    host = parts.hostname.lower().rstrip(".") if parts.hostname else ""
    if (
        parts.scheme != "https"
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or (parts.port not in (None, 443))
        or not host
        or _is_ip(host)
    ):
        raise ValueError("invalid_webhook_url")
    if allowlist is not None and host not in {item.lower() for item in allowlist}:
        raise ValueError("webhook_host_not_allowed")
    return host, parts.path or "/"


def approve_url(
    raw: str, allowlist: tuple[str, ...] | None, lookup: Lookup | None = None
) -> tuple[str, str, str]:
    host, path = inspect_url(raw, allowlist)
    addresses = (lookup or _lookup)(host)
    if not addresses or any(not _public(address) for address in addresses):
        raise ValueError("invalid_webhook_url")
    return host, path, addresses[0]


def payload(message: dict[str, Any]) -> dict[str, Any]:
    return {
        "v": 1,
        "type": "bot_bridge.message_available",
        "link_id": message["link_id"],
        "thread_id": message["thread_id"],
        "msg_id": message["msg_id"],
        "created_at": message["created_at"],
    }


def check_scheme_target(scheme: str, host: str, path: str) -> None:
    """A claude_routine wake may only go to a routine fire URL on api.anthropic.com,
    and that host only takes claude_routine wakes."""
    is_claude = host == CLAUDE_ROUTINE_HOST
    if scheme == "claude_routine" and not (is_claude and CLAUDE_ROUTINE_PATH.match(path)):
        raise ValueError("invalid_webhook_url")
    if is_claude and scheme != "claude_routine":
        raise ValueError("invalid_webhook_url")


def body_for(scheme: str, message: dict[str, Any]) -> str:
    """The ping body. Still ids and a timestamp only, never message text.

    A Claude routine reads only the `text` field (as a literal string) and ignores
    the rest, so the same JSON goes there as a string."""
    event = json.dumps(payload(message), separators=(",", ":"))
    if scheme == "claude_routine":
        return json.dumps({"text": event}, separators=(",", ":"))
    return event


def headers_for(scheme: str, secret: str) -> dict[str, str]:
    headers = {
        "content-type": "application/json",
        "accept": "application/json",
        "user-agent": "scoped-drive-mailbox/1",
    }
    if scheme == "bearer":
        headers["authorization"] = f"Bearer {secret}"
    elif scheme == "bearer_and_x_automation_key":
        headers["authorization"] = f"Bearer {secret}"
        headers["x-automation-key"] = secret
    elif scheme == "claude_routine":
        headers["authorization"] = f"Bearer {secret}"
        headers["anthropic-version"] = CLAUDE_API_VERSION
        headers["anthropic-beta"] = CLAUDE_ROUTINE_BETA
    else:
        raise ValueError("invalid_input")
    return headers


def deliver(
    settings: WakeSettings,
    record: dict[str, Any],
    message: dict[str, Any],
    slot: str | None = None,
) -> int:
    if not settings.kek:
        raise ValueError("webhook_disabled")
    scheme = str(record.get("scheme") or "bearer")
    host, path, address = approve_url(str(record["url"]), settings.allowlist, settings.lookup)
    check_scheme_target(scheme, host, path)
    secret = open_record(record, settings.kek, slot)
    request = {
        "hostname": host,
        "path": path,
        "address": address,
        "body": body_for(scheme, message),
        **headers_for(scheme, secret),
    }
    if settings.poster is not None:
        status = settings.poster(request)
    else:
        status = _post(request, settings.timeout)
    # 202 and 204 are how many webhook receivers acknowledge a ping.
    if not 200 <= status < 300:
        raise ValueError(f"http_{status}")
    return status


def post_to(
    settings: WakeSettings, url: str, body: str, headers: dict[str, str]
) -> tuple[int, bytes]:
    """POST to an address whose host its caller has already allowed. The address is looked
    up and checked now, every time, and the connection goes to exactly what was checked.
    Returns the status and at most the first ANSWER_BYTES of the answer. Raises ValueError
    for an address that may not be used, OSError when it cannot be reached."""
    host, path, address = approve_url(url, None, settings.lookup)
    request = {"hostname": host, "path": path, "address": address, "body": body, **headers}
    if settings.answerer is not None:
        return settings.answerer(request)
    return _exchange(request, settings.timeout)


# How much of an answer is read. It is never stored or shown.
ANSWER_BYTES = 512


def _post(request: dict[str, str], timeout: float = 4.0) -> int:
    return _exchange(request, timeout)[0]


def _exchange(request: dict[str, str], timeout: float) -> tuple[int, bytes]:
    """`timeout` is for each step. All of them together get twice that: an address that
    answers a byte at a time would otherwise hold its worker for as long as it likes."""
    held: list[socket.socket] = []  # the connection, whatever TLS made of it
    late = threading.Event()

    def stop() -> None:
        late.set()
        for one in held:
            with contextlib.suppress(OSError):
                one.shutdown(socket.SHUT_RDWR)

    class Pinned(HTTPSConnection):
        def connect(self) -> None:
            raw = socket.create_connection((request["address"], 443), self.timeout)
            held.append(raw.dup())
            # typeshed does not list HTTPSConnection's private context.
            context = self._context  # type: ignore[attr-defined]
            if context is None:
                context = ssl.create_default_context()
            # Python's default already refuses anything older; said here so it cannot drift.
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            self.sock = context.wrap_socket(raw, server_hostname=self.host)

    conn = Pinned(request["hostname"], timeout=timeout)
    timer = threading.Timer(2 * timeout, stop)
    timer.daemon = True
    timer.start()
    try:
        conn.request(
            "POST",
            request["path"],
            body=request["body"],
            headers={
                key: value
                for key, value in request.items()
                if key not in {"hostname", "path", "address", "body"}
            },
        )
        response = conn.getresponse()
        answer = response.status, response.read(ANSWER_BYTES)
        if late.is_set():
            raise TimeoutError("timed out")
        return answer
    except (OSError, HTTPException) as exc:
        if late.is_set():
            raise TimeoutError("timed out") from exc
        raise
    finally:
        timer.cancel()
        conn.close()
        for one in held:
            one.close()


def _lookup(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


# Ranges that are refused whatever `ipaddress` says about them. Each is also covered by
# one of the flags in `_public` today, but those flags follow the IANA registries as
# Python ships them and have changed between patch releases; these do not.
_NEVER_PUBLIC = tuple(
    ipaddress.ip_network(net)
    for net in (
        "100.64.0.0/10",  # carrier-grade NAT
        "192.0.2.0/24",  # documentation
        "198.51.100.0/24",
        "203.0.113.0/24",
        "198.18.0.0/15",  # benchmarking
        "192.88.99.0/24",  # 6to4 relay anycast (deprecated)
        "fec0::/10",  # site-local (deprecated, still routed inside some networks)
        "2001:db8::/32",  # documentation
        "3fff::/20",
        # Addresses that carry an IPv4 address inside them. A gateway on the path would
        # deliver to that IPv4 address, which may be a private one, so the whole range is
        # refused instead of trusting an unwrapped address: no webhook receiver needs one.
        "64:ff9b::/96",  # NAT64
        "64:ff9b:1::/48",  # NAT64, local use
        "2002::/16",  # 6to4
        "2001::/32",  # Teredo
    )
)


def _public(address: str) -> bool:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    if parsed.version == 6 and getattr(parsed, "ipv4_mapped", None) is not None:
        parsed = cast(ipaddress.IPv4Address, parsed.ipv4_mapped)  # not None: checked above
    if any(parsed.version == net.version and parsed in net for net in _NEVER_PUBLIC):
        return False
    # The explicit flags say what is meant and are the backstop; `not is_global` below
    # covers most of them as well, but what it covers depends on the Python release, so
    # neither is left to stand in for the other.
    return not any(
        (
            parsed.is_private,
            parsed.is_loopback,
            parsed.is_link_local,
            parsed.is_multicast,
            parsed.is_reserved,
            parsed.is_unspecified,
            getattr(parsed, "is_site_local", False),
            # Anything else the address registries do not list as globally reachable.
            not parsed.is_global,
        )
    )

"""The one outbound request a saved key makes: HTTPS to the key's own host, at an address
checked to be public and then connected to directly, with no redirect followed and the
answer read up to a fixed size.

The address checks are wake.py's (the mailbox wake-up uses the same ones). A test passes
its own `lookup` and `sender` instead of the network.
"""

from __future__ import annotations

import contextlib
import socket
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPSConnection

from .. import wake

# The most of an answer that is read. What an assistant is shown is cut again, to the
# server's own text limit (MAX_CHARS).
MAX_RESPONSE_BYTES = 512 * 1024
# Response headers passed on to the assistant: what it needs to page, wait or follow up.
PASSED_HEADERS: tuple[str, ...] = ("content-type", "retry-after", "link", "location")


class KeyCallError(Exception):
    """The request could not be made, or the host did not answer in time. `code` is
    stable; nothing here ever holds the key."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class KeyRequest:
    host: str
    address: str
    method: str
    # Path and query, as sent on the request line.
    target: str
    headers: dict[str, str]
    body: bytes | None = None


@dataclass(frozen=True)
class KeyResponse:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    # More was sent than MAX_RESPONSE_BYTES.
    cut: bool = False


Lookup = Callable[[str], list[str]]
Sender = Callable[[KeyRequest], KeyResponse]


def public_address(host: str, lookup: Lookup | None = None) -> str:
    """One address of `host` to connect to. Refused when the name does not resolve or any
    of its addresses is private, loopback, link-local or otherwise not public: a name
    that also answers with an inside address could be steered there."""
    try:
        addresses = (lookup or wake._lookup)(host)
    except OSError:
        raise KeyCallError("host_not_found") from None
    if not addresses:
        raise KeyCallError("host_not_found")
    if any(not wake._public(address) for address in addresses):
        raise KeyCallError("host_not_public")
    return addresses[0]


_PIECE = 64 * 1024


def send(request: KeyRequest, timeout: float) -> KeyResponse:
    """Send it and read the answer. The certificate is checked for the host's name; the
    socket goes to the address that was checked, so a second lookup cannot change it."""

    # `timeout` is for the whole call. A socket timeout covers one wait at a time, so a
    # host that sends a byte now and then, in the TLS handshake, in the headers or in the
    # body, could hold the worker for hours. So when the time is up the connection is shut
    # from beside, and whatever was waiting on it ends.
    deadline = time.monotonic() + timeout
    expired = threading.Event()
    open_socket: list[socket.socket] = []

    def shut() -> None:
        expired.set()
        for sock in open_socket:
            # Not SSLSocket.shutdown, which takes the TLS state away under the reader.
            with contextlib.suppress(OSError):
                socket.socket.shutdown(sock, socket.SHUT_RDWR)

    def left() -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or expired.is_set():
            raise TimeoutError
        return remaining

    class Pinned(HTTPSConnection):
        def connect(self) -> None:
            raw = socket.create_connection((request.address, 443), left())
            context = ssl.create_default_context()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            sock = context.wrap_socket(
                raw, server_hostname=self.host, do_handshake_on_connect=False
            )
            self.sock = sock
            open_socket.append(sock)
            sock.settimeout(left())
            sock.do_handshake()

    watch = threading.Timer(timeout, shut)
    watch.daemon = True
    watch.start()
    conn = Pinned(request.host, timeout=timeout)
    try:
        conn.request(request.method, request.target, body=request.body, headers=request.headers)
        # Kept beside `conn`, which lets go of it once a host says "Connection: close".
        sock = conn.sock
        sock.settimeout(left())
        response = conn.getresponse()
        data = b""
        while len(data) <= MAX_RESPONSE_BYTES:
            sock.settimeout(left())
            # read1 returns what one wait brought, so the clock is checked between waits.
            piece = response.read1(min(_PIECE, MAX_RESPONSE_BYTES + 1 - len(data)))
            if not piece:
                break
            data += piece
        left()  # an answer that ended because its time was up is not an answer
        headers = {
            name: value
            for name in PASSED_HEADERS
            if (value := response.getheader(name)) is not None
        }
        return KeyResponse(
            status=response.status,
            headers=headers,
            body=data[:MAX_RESPONSE_BYTES],
            cut=len(data) > MAX_RESPONSE_BYTES,
        )
    except TimeoutError:
        raise KeyCallError("host_timeout") from None
    except (OSError, HTTPException, ValueError) as exc:
        if expired.is_set():
            raise KeyCallError("host_timeout") from None
        if isinstance(exc, ssl.SSLError):
            raise KeyCallError("host_certificate") from None
        if isinstance(exc, OSError | HTTPException):
            raise KeyCallError("host_unreachable") from None
        raise
    finally:
        watch.cancel()
        conn.close()

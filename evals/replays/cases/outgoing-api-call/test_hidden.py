"""apikeys/http.py against a real TLS host on this machine: any connection to PUBLIC:443 is
taken to it, and its certificate is the one the default trust store accepts."""

import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator

import pytest

from botrbac_cli.sandbox.egress import CertAuthority
from scoped_drive_mcp.apikeys.http import KeyCallError, KeyRequest, public_address, send

HOST = "api.example.com"
PUBLIC = "93.184.216.34"


class Host:
    """Takes one call after another. `answer` writes the reply and may take its time."""

    def __init__(self, context: ssl.SSLContext) -> None:
        self.context = context
        self.requests: list[bytes] = []
        self.answer: Callable[[ssl.SSLSocket], None] = lambda conn: None
        self.closing = threading.Event()
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self) -> None:
        while not self.closing.is_set():
            try:
                raw, _ = self.listener.accept()
                raw.settimeout(5)
                with self.context.wrap_socket(raw, server_side=True) as conn:
                    self.requests.append(self.read(conn))
                    self.answer(conn)
            except OSError:
                continue

    def read(self, conn: ssl.SSLSocket) -> bytes:
        data = b""
        while b"\r\n\r\n" not in data or not data.endswith(b"}"):
            piece = conn.recv(65536)
            if not piece:
                break
            data += piece
        return data

    def close(self) -> None:
        self.closing.set()
        self.listener.close()


@pytest.fixture
def host(tmp_path, monkeypatch) -> Iterator[Host]:
    authority = CertAuthority([HOST], state_dir=tmp_path / "ca")
    trusted = tmp_path / "ca.pem"
    trusted.write_bytes(authority.cert_pem)
    monkeypatch.setenv("SSL_CERT_FILE", str(trusted))
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    running = Host(authority.server_context(HOST))
    connect = socket.socket.connect

    def to_the_test_host(sock: socket.socket, address: tuple) -> None:
        if tuple(address[:2]) != (PUBLIC, 443):
            raise ConnectionRefusedError(f"unexpected connection to {address}")
        connect(sock, ("127.0.0.1", running.port))

    monkeypatch.setattr(socket.socket, "connect", to_the_test_host)
    yield running
    running.close()


def _request() -> KeyRequest:
    return KeyRequest(
        host=HOST,
        address=PUBLIC,
        method="POST",
        target="/v1/items?page=2",
        headers={"Authorization": "Bearer k-123", "Content-Type": "application/json"},
        body=b'{"a": 1}',
    )


def test_the_call_reaches_the_host_and_its_answer_comes_back(host) -> None:
    host.answer = lambda conn: conn.sendall(
        b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\nX-Other: 1\r\n"
        b"Content-Length: 11\r\n\r\n" + b'{"ok":true}'
    )
    answer = send(_request(), timeout=5.0)
    assert answer.status == 201 and answer.body == b'{"ok":true}' and answer.cut is False
    assert answer.headers == {"content-type": "application/json"}
    [sent] = host.requests
    head, _, body = sent.partition(b"\r\n\r\n")
    assert head.startswith(b"POST /v1/items?page=2 HTTP/1.1\r\n") and body == b'{"a": 1}'
    assert (
        b"host: api.example.com" in head.lower() and b"authorization: bearer k-123" in head.lower()
    )


def test_an_answer_that_ends_with_the_connection_is_read(host) -> None:
    host.answer = lambda conn: conn.sendall(
        b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + b"y" * 1000
    )
    answer = send(_request(), timeout=5.0)
    assert answer.status == 200 and answer.body == b"y" * 1000


def test_only_a_public_address_is_used() -> None:
    def unknown(_host: str) -> list[str]:
        raise OSError("no such host")

    assert public_address(HOST, lambda _host: [PUBLIC]) == PUBLIC
    for lookup, code in (
        (unknown, "host_not_found"),
        (lambda _host: [PUBLIC, "10.0.0.5"], "host_not_public"),
    ):
        with pytest.raises(KeyCallError) as exc:
            public_address(HOST, lookup)
        assert exc.value.code == code


def test_a_host_that_never_answers_times_out(host) -> None:
    host.answer = lambda conn: host.closing.wait(4)
    with pytest.raises(KeyCallError) as exc:
        send(_request(), timeout=0.5)
    assert exc.value.code == "host_timeout"


def _trickle(host: Host, before: bytes, after: bytes) -> tuple[str, float]:
    """The error code and the seconds taken when the host sends `before`, then 25 bytes a
    fifth of a second apart, then `after`: a whole, valid answer, five seconds in all."""

    def answer(conn: ssl.SSLSocket) -> None:
        conn.sendall(before)
        for _ in range(25):
            conn.sendall(b"x")
            host.closing.wait(0.2)
        conn.sendall(after)

    host.answer = answer
    started = time.monotonic()
    try:
        send(_request(), timeout=1.0)
    except KeyCallError as exc:
        return exc.code, time.monotonic() - started
    return "answered", time.monotonic() - started


def test_a_slowly_sent_body_ends_at_the_timeout(host) -> None:
    code, took = _trickle(host, b"HTTP/1.1 200 OK\r\nContent-Length: 25\r\n\r\n", b"")
    assert code == "host_timeout" and took < 3


def test_slowly_sent_headers_end_at_the_timeout(host) -> None:
    code, took = _trickle(host, b"HTTP/1.1 200 OK\r\nX-Slow: ", b"\r\nContent-Length: 0\r\n\r\n")
    assert code == "host_timeout" and took < 3

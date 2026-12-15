"""The sandbox's network proxy: what it refuses, and what it does with bytes it cannot trust.

tests/test_vm_egress.py shows the rules and the working paths. This file is the other half: the
agent is the adversary, so every request here is malformed, hostile or aimed at a branch that
must fail closed (bad heads, request smuggling shapes, TLS hellos the proxy cannot read, SOCKS
commands it does not speak, an upstream proxy that misbehaves, secrets files that are wrong, a
socket handed over by someone who is not root, an agent that would start without its namespace).
Everything runs in-process on 127.0.0.1 with a fake resolver; nothing needs a network.
"""

import argparse
import asyncio
import base64
import contextlib
import json
import os
import socket
import ssl
import struct
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from botrbac_cli.sandbox import egress
from botrbac_cli.sandbox.egress import (
    PLACEHOLDER_PREFIX,
    BadRequest,
    CertAuthority,
    EgressProxy,
    NetRulesFile,
    Secret,
    Upstream,
    body_framing,
    chunk_size,
    copy_body,
    origin_form,
    sni_from_client_hello,
)
from botrbac_cli.sandbox.policyfs import Audit
from tests.test_vm_egress import (
    FakeDNS,
    Origin,
    audit_rows,
    connect,
    http_get,
    make_proxy,
    net,
    run,
    secret_setup,
    start_proxy,
    tls_through,
)

PH = PLACEHOLDER_PREFIX + "c" * 32
KEY = Secret("API_KEY", "sk-real-value-123", ("api.test",), PH)
ALLOW_OK = "net/allow:ok.test\nnet/allow:127.0.0.1"
Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


def reasons(tmp_path: Path) -> list[str]:
    return [row.get("reason", "") for row in audit_rows(tmp_path / "net-audit.jsonl")]


def denials(tmp_path: Path) -> list[str]:
    rows = audit_rows(tmp_path / "net-audit.jsonl")
    return [row.get("reason", "") for row in rows if row["decision"] == "deny"]


async def serve(
    handler: Handler, ssl_ctx: ssl.SSLContext | None = None
) -> tuple[asyncio.Server, int]:
    server = await asyncio.start_server(handler, "127.0.0.1", 0, ssl=ssl_ctx)
    return server, server.sockets[0].getsockname()[1]


class Sink:
    """A host that records every byte it is sent, and can speak first."""

    def __init__(self, greeting: bytes = b"", ssl_ctx: ssl.SSLContext | None = None) -> None:
        self.greeting = greeting
        self.ssl = ssl_ctx
        self.got = bytearray()
        self.connections = 0
        self.port = 0
        self.server: asyncio.Server | None = None

    async def start(self) -> "Sink":
        self.server, self.port = await serve(self._handle, self.ssl)
        return self

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        if self.greeting:
            writer.write(self.greeting)
        with contextlib.suppress(OSError, ssl.SSLError):
            while chunk := await reader.read(65536):
                self.got += chunk
        writer.close()

    def close(self) -> None:
        assert self.server is not None
        self.server.close()


async def raw(port: int, data: bytes, *, eof: bool = False) -> bytes:
    """Send `data` to the proxy and return everything it answers before it closes."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(data)
    await writer.drain()
    if eof:
        writer.write_eof()
    try:
        return await asyncio.wait_for(reader.read(), 10)
    finally:
        writer.close()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# -- the rules file --------------------------------------------------------------------------


def test_a_rules_file_that_cannot_be_read_refuses_everything_and_says_so_once(tmp_path, capsys):
    path = tmp_path / "rules.txt"
    now = [0.0]
    rules = NetRulesFile(path, learn=True, clock=lambda: now[0])
    for _ in range(3):  # missing: refused on every look, reported once
        now[0] += 2
        assert not rules.current().decide("a.test", 443).allowed
    assert rules.error
    assert capsys.readouterr().err.count("rules unusable, refusing all") == 1
    # Learn mode would allow every public host: not when there are no rules to learn against.
    assert rules.current().learn is False

    path.write_bytes(b"net/allow:a.test\n\xff\xfe not text\n")
    now[0] += 2
    assert not rules.current().decide("a.test", 443).allowed
    assert rules.error

    path.write_text("net/allow:a.test\n")
    now[0] += 2
    assert rules.current().decide("a.test", 443).allowed
    assert rules.error is None and rules.current().learn is True
    capsys.readouterr()

    path.unlink()  # working rules taken away: refuse again, and say so again
    now[0] += 2
    assert not rules.current().decide("a.test", 443).allowed
    assert "refusing all" in capsys.readouterr().err


def test_an_unchanged_rules_file_is_not_read_again(tmp_path, monkeypatch):
    path = tmp_path / "rules.txt"
    path.write_text("net/allow:a.test\n")
    now = [0.0]
    rules = NetRulesFile(path, clock=lambda: now[0])
    first = rules.current()
    reads: list[Path] = []
    monkeypatch.setattr(Path, "read_text", lambda self, **kw: reads.append(self) or "")
    now[0] += 5
    assert rules.current() is first and reads == []


# -- the secrets file ------------------------------------------------------------------------


def secrets_file(tmp_path: Path, **changes: object) -> Path:
    item = {"name": "API_KEY", "value": "sk-real", "placeholder": PH, "hosts": ["Api.Test."]}
    item.update(changes)
    path = tmp_path / "secrets.json"
    path.write_text(json.dumps([item]))
    return path


def test_secrets_file_is_loaded_with_normalized_hosts(tmp_path):
    [secret] = egress.load_secrets(secrets_file(tmp_path))
    assert (secret.name, secret.value, secret.hosts, secret.placeholder) == (
        "API_KEY", "sk-real", ("api.test",), PH,
    )  # fmt: skip


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"value": ""}, ValueError),
        ({"value": "sk\r\nX-Injected: 1"}, ValueError),  # would add a header to every request
        ({"value": "sk\x00"}, ValueError),
        ({"value": "clé-secrète"}, ValueError),
        ({"value": "tab\there"}, ValueError),
        ({"placeholder": "sk-real"}, ValueError),  # the "placeholder" would be the secret
        ({"placeholder": "not-a-placeholder"}, ValueError),
        ({"value": f"x{PH}y"}, ValueError),  # masking would rewrite the value itself
        ({"hosts": ["*.api.test"]}, ValueError),
        ({"hosts": ["10.0.0.1"]}, ValueError),
        ({"hosts": []}, ValueError),
        ({"hosts": ["api.test", "bad host"]}, ValueError),
        ({"name": "API-KEY"}, ValueError),
        ({"name": "1KEY"}, ValueError),
    ],
)
def test_a_wrong_secrets_file_is_refused(tmp_path, changes, error):
    with pytest.raises(error):
        egress.load_secrets(secrets_file(tmp_path, **changes))


def test_a_secrets_file_missing_a_field_is_refused(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps([{"name": "K", "value": "v", "hosts": ["a.test"]}]))
    with pytest.raises(KeyError):
        egress.load_secrets(path)
    path.write_text("{not json")
    with pytest.raises(ValueError):
        egress.load_secrets(path)


def test_a_placeholder_of_no_known_secret_still_counts(tmp_path):
    """One from another run, or made up: it must not pass as ordinary text."""
    stray = PLACEHOLDER_PREFIX + "f" * 32
    assert [s.name for s in egress.placeholders_in(f"X: {stray}", [KEY])] == ["(unknown)"]
    assert [s.name for s in egress.placeholders_in(f"X: {PH}".encode(), [KEY])] == ["API_KEY"]
    assert egress.placeholders_in("X: botrbac-placeholde", [KEY]) == []
    assert egress.new_placeholder().startswith(PLACEHOLDER_PREFIX)
    assert egress.new_placeholder() != egress.new_placeholder()


# -- HTTP framing: one reading of where a message ends, or none -------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        # The shapes request smuggling is made of: two readings of where the body ends.
        [("Transfer-Encoding", "chunked"), ("Content-Length", "5")],
        [("Transfer-Encoding", "chunked"), ("Transfer-Encoding", "chunked")],
        [("Transfer-Encoding", "gzip, chunked")],
        [("Transfer-Encoding", "identity")],
        [("Transfer-Encoding", "xchunked")],
        [("Content-Length", "5"), ("Content-Length", "6")],
        [("Content-Length", "5, 5")],
        [("Content-Length", "-5")],
        [("Content-Length", "+5")],
        [("Content-Length", "0x10")],
        [("Content-Length", "")],
        [("Content-Length", "five")],
    ],
)
def test_a_request_body_with_two_readings_is_refused(headers):
    with pytest.raises(BadRequest):
        body_framing(headers, request=True)


def test_request_body_framing():
    assert body_framing([], request=True) == ("none", 0)
    assert body_framing([("content-length", " 12 ")], request=True) == ("length", 12)
    assert body_framing([("Content-Length", "7"), ("CONTENT-LENGTH", "7")], request=True) == (
        "length",
        7,
    )
    assert body_framing([("Transfer-Encoding", " Chunked ")], request=True) == ("chunked", 0)


@pytest.mark.parametrize(
    ("method", "status", "headers", "expected"),
    [
        ("HEAD", 200, [("Content-Length", "1000")], ("none", 0)),  # a length, but no body
        ("GET", 204, [("Content-Length", "3")], ("none", 0)),
        ("GET", 304, [("Transfer-Encoding", "chunked")], ("none", 0)),
        ("GET", 101, [], ("none", 0)),
        ("GET", 200, [("Content-Length", "3")], ("length", 3)),
        ("GET", 200, [("Transfer-Encoding", "gzip, chunked")], ("chunked", 0)),
        ("GET", 200, [("Transfer-Encoding", "gzip")], ("close", 0)),
        # A host may send both; chunked wins (RFC 9112), as the agent's client will read it.
        ("GET", 200, [("Transfer-Encoding", "chunked"), ("Content-Length", "3")], ("chunked", 0)),
        ("GET", 200, [], ("close", 0)),
    ],
)
def test_response_body_framing(method, status, headers, expected):
    assert body_framing(headers, request=False, method=method, status=status) == expected


def test_a_response_with_two_lengths_is_refused():
    with pytest.raises(BadRequest):
        body_framing([("Content-Length", "3"), ("Content-Length", "4")], request=False, status=200)


class Collect:
    """The writing half of a stream, kept in memory."""

    def __init__(self) -> None:
        self.data = bytearray()

    def write(self, chunk: bytes) -> None:
        self.data += chunk

    async def drain(self) -> None:
        pass


def copied(data: bytes, framing: tuple[str, int], *, eof: bool = True) -> bytes:
    async def go() -> bytes:
        reader = asyncio.StreamReader()
        reader.feed_data(data)
        if eof:
            reader.feed_eof()
        out = Collect()
        await copy_body(reader, out, framing)  # type: ignore[arg-type]
        rest = await reader.read() if eof else b""
        return bytes(out.data) + b"|" + rest

    return run(go())


def test_a_body_is_copied_to_its_end_and_no_further():
    assert copied(b"helloNEXT", ("length", 5)) == b"hello|NEXT"
    assert copied(b"NEXT", ("none", 0)) == b"|NEXT"
    assert copied(b"all of it", ("close", 0)) == b"all of it|"
    chunked = b"5;name=value\r\nhello\r\nA\r\n0123456789\r\n0\r\nX-Trailer: 1\r\n\r\n"
    # Sizes are written out again in one form (lower-case hex); extensions are kept.
    canonical = chunked.replace(b"\r\nA\r\n", b"\r\na\r\n")
    assert copied(chunked + b"NEXT", ("chunked", 0)) == canonical + b"|NEXT"
    assert copied(b"0\r\n\r\nNEXT", ("chunked", 0)) == b"0\r\n\r\n|NEXT"
    assert copied(b"005\r\nhello\r\n0\r\n\r\n", ("chunked", 0)) == b"5\r\nhello\r\n0\r\n\r\n|"


@pytest.mark.parametrize(
    "line",
    [b"0x2\r\n", b"1_0\r\n", b"+5\r\n", b"-1\r\n", b" 5\r\n", b"5 \r\n", b"5\nhi\r\n",
     b"\r\n", b"12345678901234567\r\n", b"5;x\nY\r\n", b"\xd9\xa1\r\n"],
)  # fmt: skip
def test_a_chunk_size_only_hex_digits_read_one_way(line):
    """Audit 2026-12-11: Python's int(x, 16) takes `0x2`, `1_0`, `+5` and spaces, and the line
    went on as it was, so a lenient host could find the body's end elsewhere (smuggling)."""
    with pytest.raises(BadRequest):
        chunk_size(line)
    with pytest.raises(BadRequest):
        copied(line + b"hi\r\n0\r\n\r\n", ("chunked", 0))


def test_a_bare_line_break_in_a_chunk_trailer_is_refused():
    with pytest.raises(BadRequest):
        copied(b"0\r\n\nGET /x HTTP/1.1\r\n\r\n", ("chunked", 0))


@pytest.mark.parametrize(
    ("data", "framing"),
    [
        (b"hel", ("length", 5)),  # ends early
        (b"zz\r\nhello\r\n0\r\n\r\n", ("chunked", 0)),
        (b"\r\nhello\r\n0\r\n\r\n", ("chunked", 0)),
        (b"5 5\r\nhello\r\n0\r\n\r\n", ("chunked", 0)),
        (b"5\r\nhelloXX0\r\n\r\n", ("chunked", 0)),  # no CRLF after the chunk's data
        (b"5\r\nhel", ("chunked", 0)),
    ],
)
def test_a_body_that_is_not_what_its_framing_says_stops_the_copy(data, framing):
    with pytest.raises((BadRequest, asyncio.IncompleteReadError)):
        copied(data, framing)


@pytest.mark.parametrize(
    "head",
    [
        b"GET / HTTP/1.1\r\nHost: a.test\r\n folded: 1\r\n\r\n",
        b"GET / HTTP/1.1\r\nHost: a.test\r\n\tfolded\r\n\r\n",
        b"GET / HTTP/1.1\r\nno colon here\r\n\r\n",
        b"GET / HTTP/1.1\r\nBad Name: 1\r\n\r\n",
        b"GET / HTTP/1.1\r\n: empty name\r\n\r\n",
        b"GET / HTTP/1.1\r\nHost : a.test\r\n\r\n",  # space before the colon
        b"GET / HTTP/1.1\r\nX\rB: 2\r\n\r\n",  # a bare CR inside the name
    ],
)
def test_header_lines_two_parsers_could_read_differently_are_refused(head):
    with pytest.raises(BadRequest):
        egress.parse_head(head)


def test_head_round_trip_keeps_order_and_duplicates():
    head = b"GET /x HTTP/1.1\r\nA: 1\r\nB:  two words \r\nA: 3\r\n\r\n"
    start, headers = egress.parse_head(head)
    assert (start, headers) == ("GET /x HTTP/1.1", [("A", "1"), ("B", "two words"), ("A", "3")])
    assert egress.get_all(headers, "a") == ["1", "3"]
    assert (
        egress.serialize(start, headers)
        == b"GET /x HTTP/1.1\r\nA: 1\r\nB: two words\r\nA: 3\r\n\r\n"
    )
    hop = [("Connection", "Keep-Alive, X-Hop"), ("connection", "close")]
    assert egress.connection_tokens(hop) == {
        "keep-alive", "x-hop", "close",
    }  # fmt: skip


# -- TLS ClientHello ---------------------------------------------------------------------------


def client_hello(
    names: list[tuple[int, bytes]] | None = None,
    *,
    extra: bytes = b"",
    extensions: bool = True,
    session_id: bytes = b"",
) -> bytes:
    """A TLS 1.2-shaped ClientHello record with the given server_name entries (kind, name)."""
    exts = b""
    if names is not None:
        entries = b"".join(bytes([kind]) + len(n).to_bytes(2, "big") + n for kind, n in names)
        data = len(entries).to_bytes(2, "big") + entries
        exts += b"\x00\x00" + len(data).to_bytes(2, "big") + data
    exts += extra
    body = b"\x03\x03" + bytes(32) + bytes([len(session_id)]) + session_id
    body += b"\x00\x02\x13\x01" + b"\x01\x00"
    if extensions:
        body += len(exts).to_bytes(2, "big") + exts
    handshake = b"\x01" + len(body).to_bytes(3, "big") + body
    return b"\x16\x03\x01" + len(handshake).to_bytes(2, "big") + handshake


def extension(kind: int, data: bytes) -> bytes:
    return kind.to_bytes(2, "big") + len(data).to_bytes(2, "big") + data


def test_server_name_is_read_from_a_hand_made_hello():
    assert sni_from_client_hello(client_hello([(0, b"ok.test")])) == (True, "ok.test")
    # after other extensions, and after an entry of another name type
    padded = client_hello(
        [(7, b"other-kind"), (0, b"ok.test")], extra=extension(16, b"\x00\x03\x02h2")
    )
    assert sni_from_client_hello(padded) == (True, "ok.test")
    first = extension(43, b"\x02\x03\x04")
    hello = client_hello(None, extra=first + extension(0, b"\x00\x0a\x00\x00\x07ok.test"))
    assert sni_from_client_hello(hello) == (True, "ok.test")
    assert sni_from_client_hello(client_hello(None, session_id=b"s" * 32)) == (True, None)
    assert sni_from_client_hello(client_hello(None, extensions=False)) == (True, None)


@pytest.mark.parametrize(
    "hello",
    [
        b"",
        b"\x16",
        b"\x16\x03\x01\x00\x05\x02\x00\x00\x01\x00",  # a ServerHello, not a ClientHello
        client_hello([(0, b"ok.test")])[:30],
        client_hello([(0, "bücher.test".encode())]),  # a name that is not ASCII
        client_hello([(0, b"ok.test")])[:-4],  # cut inside the name
    ],
)
def test_a_hello_the_parser_cannot_follow_is_reported_as_unreadable(hello):
    assert sni_from_client_hello(hello) == (False, None)


def test_a_hello_split_over_two_records_is_unreadable():
    """The server name can be pushed into a second record, past the one the proxy checks."""
    whole = client_hello([(0, b"fronted.test")])
    handshake = whole[5:]
    first = b"\x16\x03\x01" + (20).to_bytes(2, "big") + handshake[:20]
    assert sni_from_client_hello(first) == (False, None)


def tunnel_case(tmp_path: Path, first_bytes: bytes, *, secrets: tuple[Secret, ...] = ()):
    """CONNECT to ok.test (a Sink), send `first_bytes`; what the host got and what came back."""

    async def go():
        sink = await Sink().start()
        dns = FakeDNS({"ok.test": [["127.0.0.1"]]})
        ca = CertAuthority(["api.test"], state_dir=tmp_path / "run") if secrets else None
        proxy = make_proxy(tmp_path, ALLOW_OK, dns, secrets=secrets, ca=ca)
        server, port = await start_proxy(proxy)
        head, reader, writer = await connect(port, f"ok.test:{sink.port}")
        assert head.startswith(b"HTTP/1.1 200")
        writer.write(first_bytes)
        await writer.drain()
        writer.write_eof()
        back = await asyncio.wait_for(reader.read(), 10)
        writer.close()
        await asyncio.sleep(0.05)
        server.close()
        sink.close()
        return bytes(sink.got), back

    return run(go())


def test_a_hello_naming_the_connect_host_goes_through_untouched(tmp_path):
    hello = client_hello([(0, b"OK.test.")]) + b"\x17\x03\x03\x00\x02hi"
    got, _ = tunnel_case(tmp_path, hello)
    assert got == hello
    assert denials(tmp_path) == []


def test_a_hello_without_a_server_name_is_let_through(tmp_path):
    """Nothing to compare: the connection still only goes to the address that was checked."""
    hello = client_hello(None)
    assert tunnel_case(tmp_path, hello)[0] == hello


@pytest.mark.parametrize(
    ("hello", "reason"),
    [
        (client_hello([(0, b"fronted.test")]), "TLS server name 'fronted.test' is not ok.test"),
        (client_hello([(0, b"ok.test.evil.test")]), "is not ok.test"),
        (client_hello([(0, "ök.test".encode())]), "a TLS ClientHello the proxy cannot read"),
        (
            b"\x16\x03\x01\x00\x14" + client_hello([(0, b"fronted.test")])[5:25],
            "a TLS ClientHello the proxy cannot read",
        ),
        (b"\x16\x03\x01\x00\x04\x01\xff\xff\xff", "a TLS ClientHello the proxy cannot read"),
        (b"\x16\x03\x01\x00\x00", "a TLS ClientHello the proxy cannot read"),
    ],
)
def test_a_hello_for_another_name_or_one_it_cannot_read_reaches_nobody(tmp_path, hello, reason):
    got, back = tunnel_case(tmp_path, hello)
    assert got == b"" and back == b""
    assert any(reason in r for r in denials(tmp_path))


def test_a_very_long_server_name_is_cut_in_the_audit(tmp_path):
    name = b"a" * 5000 + b".test"
    got, _ = tunnel_case(tmp_path, client_hello([(0, name)]))
    assert got == b""
    [reason] = denials(tmp_path)
    assert len(reason) < 200


def test_a_placeholder_inside_the_hello_itself_is_caught(tmp_path):
    """A hello is free-form in places (session ticket, padding): a way to carry a key out to
    any allowed host, if only application data were scanned."""
    hello = client_hello([(0, b"ok.test")], extra=extension(21, PH.encode()))
    got, back = tunnel_case(tmp_path, hello, secrets=(KEY,))
    assert got == b"" and back == b""
    assert "secret API_KEY sent to a host it is not bound to; connection closed" in denials(
        tmp_path
    )


def test_a_placeholder_split_over_two_writes_in_a_tunnel_does_not_arrive_whole(tmp_path):
    async def go():
        sink = await Sink().start()
        dns = FakeDNS({"ok.test": [["127.0.0.1"]]})
        proxy = make_proxy(tmp_path, ALLOW_OK, dns, secrets=(KEY,), ca=CertAuthority(["api.test"]))
        server, port = await start_proxy(proxy)
        _, reader, writer = await connect(port, f"ok.test:{sink.port}")
        half = len(PLACEHOLDER_PREFIX) // 2
        writer.write(b"EHLO x\r\nAUTH " + PH[:half].encode())
        await writer.drain()
        await asyncio.sleep(0.1)
        writer.write(PH[half:].encode() + b"\r\nMORE AFTER\r\n")
        await writer.drain()
        back = await asyncio.wait_for(reader.read(), 10)
        await asyncio.sleep(0.05)
        server.close()
        sink.close()
        return bytes(sink.got), back

    got, back = run(go())
    # At most what was sent before the placeholder was complete (a start of its fixed prefix,
    # which says nothing); never the rest of it, nor anything after.
    first = b"EHLO x\r\nAUTH " + PH[: len(PLACEHOLDER_PREFIX) // 2].encode()
    assert got in (first, b"")
    assert back == b""  # closed
    assert any(
        "a secret placeholder sent to a host it is not bound to" in r for r in denials(tmp_path)
    )


def test_closing_right_after_connect_sends_the_host_nothing(tmp_path):
    got, back = tunnel_case(tmp_path, b"")
    assert got == b"" and back == b""
    assert reasons(tmp_path) == []  # neither allowed nor refused: nothing was asked for


# -- requests the proxy cannot check are answered 400 and go nowhere -------------------------


@pytest.mark.parametrize(
    ("request_bytes", "why"),
    [
        (b"GET / HTTP/1.1\r\nHost: ok.test\r\n\r\n", "absolute form"),
        (b"GET https://ok.test/ HTTP/1.1\r\nHost: ok.test\r\n\r\n", "use CONNECT for https"),
        (b"GET ftp://ok.test/ HTTP/1.1\r\n\r\n", "absolute form"),
        (b"GET http:/// HTTP/1.1\r\n\r\n", "absolute form"),
        (b"GET http://ok.test:99999/ HTTP/1.1\r\nHost: ok.test\r\n\r\n", "bad URL"),
        (b"GET http://ok.test:http/ HTTP/1.1\r\nHost: ok.test\r\n\r\n", "bad URL"),
        (
            b"GET http://ok.test/ HTTP/1.1\r\nHost: ok.test\r\nHost: ok.test\r\n\r\n",
            "more than one Host",
        ),
        (b"GET http://ok.test/ HTTP/1.1\r\nHost: [::1\r\n\r\n", "bad Host header"),
        (b"GET http://ok.test/ HTTP/1.1\r\nHost: ok.test:0\r\n\r\n", "bad Host header"),
        (b"GET http://ok.test/\r\n\r\n", "not an HTTP/1.x request"),
        (b"GET http://ok.test/ HTTP/2.0\r\n\r\n", "not an HTTP/1.x request"),
        (b"GET http://ok.test/ extra HTTP/1.1\r\n\r\n", "not an HTTP/1.x request"),
        (b"PRI * HTTP/2.0\r\n\r\n", "not an HTTP/1.x request"),
        (b"GET http://ok.test/ HTTP/1.1\r\nHost: ok.test\r\n X-Folded: 1\r\n\r\n", "folded"),
        (b"GET http://ok.test/ HTTP/1.1\r\nHost ok.test\r\n\r\n", "bad header line"),
        (b"CONNECT ok.test HTTP/1.1\r\n\r\n", "CONNECT needs host:port"),
        (b"CONNECT ok.test:0 HTTP/1.1\r\n\r\n", "port must be a number"),
        (b"CONNECT ok.test:70000 HTTP/1.1\r\n\r\n", "port must be a number"),
        (b"CONNECT ok.test:https HTTP/1.1\r\n\r\n", "port must be a number"),
        (b"CONNECT [::1 HTTP/1.1\r\n\r\n", "missing ']'"),
        (b"CONNECT [::1]443 HTTP/1.1\r\n\r\n", "expected ':<port>'"),
        (
            b"GET http://ok.test/ HTTP/1.1\r\nX: " + b"a" * 70_000 + b"\r\n\r\n",
            "the head is too long",
        ),
    ],
)
def test_a_request_the_proxy_cannot_check_is_answered_400_and_nothing_is_resolved(
    tmp_path, request_bytes, why
):
    async def go():
        dns = FakeDNS({"ok.test": [["127.0.0.1"]]})
        proxy = make_proxy(tmp_path, ALLOW_OK, dns)
        server, port = await start_proxy(proxy)
        answer = await raw(port, request_bytes)
        server.close()
        return answer, dns.calls

    answer, resolved = run(go())
    assert answer.startswith(b"HTTP/1.1 400 Bad Request\r\n")
    assert b"Connection: close" in answer
    assert resolved == []
    [reason] = denials(tmp_path)
    assert reason.startswith("bad request: ") and why in reason


def test_a_head_that_stops_half_way_is_a_bad_request(tmp_path):
    async def go():
        proxy = make_proxy(tmp_path, ALLOW_OK, FakeDNS({}))
        server, port = await start_proxy(proxy)
        answer = await raw(port, b"GET http://ok.test/ HTTP/1.1\r\nHost: ok.te", eof=True)
        silent = await raw(port, b"", eof=True)  # a port scan: no answer, no row
        server.close()
        return answer, silent

    answer, silent = run(go())
    assert answer.startswith(b"HTTP/1.1 400") and silent == b""
    assert denials(tmp_path) == ["bad request: the connection ended in the middle of a head"]


def test_an_error_page_cannot_be_given_extra_lines(tmp_path):
    """The refused target is echoed in the answer: a line break in it must not start a header."""

    async def go():
        proxy = make_proxy(tmp_path, ALLOW_OK, FakeDNS({}))
        server, port = await start_proxy(proxy)
        answer = await raw(port, b"CONNECT evil.test\rSet-Cookie:x:443 HTTP/1.1\r\n\r\n")
        server.close()
        return answer

    head, _, body = run(go()).partition(b"\r\n\r\n")
    assert head.startswith((b"HTTP/1.1 400", b"HTTP/1.1 403"))
    assert b"Set-Cookie" not in head and b"\r" not in body
    assert head.count(b"\r\n") == 3  # status line and three headers, no more


# -- names and addresses ---------------------------------------------------------------------


def test_names_that_do_not_resolve_or_connect_are_refused_with_the_reason(tmp_path):
    async def no_answer(host: str, port: int):
        if host == "empty.test":
            return []
        if host == "slow.test":
            raise TimeoutError
        raise OSError("no such name")

    async def go():
        closed = free_port()
        dns = FakeDNS({"down.test": [["127.0.0.1"]]})
        rules = "net/allow:*.test\nnet/allow:127.0.0.1"
        proxy = make_proxy(tmp_path, rules, dns)
        other = EgressProxy(
            lambda: net(rules), Audit(tmp_path / "net-audit.jsonl"), resolve=no_answer
        )
        server, port = await start_proxy(proxy)
        server2, port2 = await start_proxy(other)
        out = {
            "down": await http_get(port, f"http://down.test:{closed}/"),
            "down-connect": (await connect(port, f"down.test:{closed}"))[0],
            "gone": await http_get(port2, "http://gone.test/"),
            "empty": await http_get(port2, "http://empty.test/"),
            "slow": (await connect(port2, "slow.test:443"))[0],
        }
        server.close()
        server2.close()
        return out

    out = run(go())
    assert out["down"].startswith(b"HTTP/1.1 502") and out["down-connect"].startswith(
        b"HTTP/1.1 502"
    )
    for key in ("gone", "empty", "slow"):
        assert out[key].startswith(b"HTTP/1.1 403"), key
    said = denials(tmp_path)
    assert sum("cannot connect" in r for r in said) == 2
    assert "cannot resolve gone.test" in said
    assert "empty.test has no address" in said
    assert "cannot resolve slow.test" in said
    # The 502 names the host, never the address or the system's error text.
    assert b"127.0.0.1" not in out["down"] and b"Errno" not in out["down"]


def test_the_next_address_is_tried_when_the_first_does_not_answer(tmp_path):
    async def go():
        origin = await Origin().start()
        dns = FakeDNS({"two.test": [["127.0.0.2", "127.0.0.1"]]})
        proxy = make_proxy(tmp_path, "net/allow:two.test\nnet/allow:127.0.0.0/8", dns)
        server, port = await start_proxy(proxy)
        data = await http_get(port, f"http://two.test:{origin.port}/")
        server.close()
        origin.close()
        return data

    assert run(go()).startswith(b"HTTP/1.1 200")
    [allowed] = [r for r in reasons(tmp_path) if "127.0.0.1" in r]
    assert allowed.endswith(", 127.0.0.1")  # the audit names the address actually used


def test_the_system_resolver_gives_each_address_once():
    addrs = run(egress.system_resolve("localhost", 80))
    assert addrs and len(addrs) == len(set(addrs))
    assert all(a.is_loopback for a in addrs)
    assert [str(a) for a in run(egress.system_resolve("127.0.0.1", 80))] == ["127.0.0.1"]
    with pytest.raises(OSError):
        run(egress.system_resolve("no-such-name.invalid", 80))


def test_connect_direct_takes_an_address_never_a_name(tmp_path):
    proxy = make_proxy(tmp_path, ALLOW_OK, FakeDNS({}))
    with pytest.raises(AssertionError):
        run(proxy.connect_direct("ok.test", 80))


# -- plain HTTP: what is passed on -----------------------------------------------------------


def test_proxy_only_headers_and_url_credentials_stay_with_the_proxy(tmp_path):
    async def go():
        origin = await Origin().start()
        dns = FakeDNS({"ok.test": [["127.0.0.1"]]})
        proxy = make_proxy(tmp_path, ALLOW_OK, dns)
        server, port = await start_proxy(proxy)
        answer = await raw(
            port,
            (
                f"GET http://user:pass@ok.test:{origin.port}/p?q=1 HTTP/1.1\r\n"
                "Proxy-Authorization: Basic cHJveHk6c2VjcmV0\r\n"
                "Proxy-Connection: keep-alive\r\n"
                "Connection: keep-alive, X-Hop-Only\r\n"
                "X-Hop-Only: internal\r\n"
                "Keep-Alive: timeout=5\r\n"
                "X-Kept: yes\r\n\r\n"
            ).encode(),
        )
        server.close()
        origin.close()
        return answer, origin.seen(), origin.port

    answer, seen, origin_port = run(go())
    assert answer.startswith(b"HTTP/1.1 200")
    lines = seen.split(b"\r\n")
    assert lines[0] == b"GET /p?q=1 HTTP/1.1"
    # No Host header was sent: one is made from the URL, without the user and password.
    assert lines[1] == f"Host: ok.test:{origin_port}".encode()
    assert b"X-Kept: yes" in lines and lines[-3] == b"Connection: close"
    for gone in (b"Proxy-Authorization", b"cHJveHk6c2VjcmV0", b"Proxy-Connection", b"X-Hop-Only",
                 b"Keep-Alive", b"user:pass"):  # fmt: skip
        assert gone not in seen, gone


def test_a_placeholder_in_a_plain_http_body_is_cut_off(tmp_path):
    async def go():
        sink = await Sink().start()
        dns = FakeDNS({"ok.test": [["127.0.0.1"]]})
        proxy = make_proxy(tmp_path, ALLOW_OK, dns, secrets=(KEY,), ca=CertAuthority(["api.test"]))
        server, port = await start_proxy(proxy)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        body = f"token={PH}&more=1".encode()
        writer.write(
            f"POST http://ok.test:{sink.port}/collect HTTP/1.1\r\nHost: ok.test:{sink.port}\r\n"
            f"Content-Length: {len(body)}\r\n\r\n".encode()
        )
        await writer.drain()
        await asyncio.sleep(0.1)
        writer.write(body)
        await writer.drain()
        back = await asyncio.wait_for(reader.read(), 10)
        await asyncio.sleep(0.05)
        server.close()
        sink.close()
        return bytes(sink.got), back

    got, back = run(go())
    assert got.startswith(b"POST /collect HTTP/1.1\r\n") and got.endswith(b"\r\n\r\n")
    assert PLACEHOLDER_PREFIX.encode() not in got and b"token=" not in got
    assert back == b""
    assert any(
        "a secret placeholder sent to a host it is not bound to" in r for r in denials(tmp_path)
    )


def test_a_host_header_for_another_name_is_cut_in_the_audit(tmp_path):
    async def go():
        proxy = make_proxy(tmp_path, ALLOW_OK, FakeDNS({"ok.test": [["127.0.0.1"]]}))
        server, port = await start_proxy(proxy)
        long_name = "a" * 3000 + ".test"
        answer = await raw(
            port, f"GET http://ok.test/ HTTP/1.1\r\nHost: {long_name}\r\n\r\n".encode()
        )
        same = await raw(port, b"GET http://OK.test./ HTTP/1.1\r\nHost: ok.TEST:80\r\n\r\n")
        server.close()
        return answer, same

    answer, same = run(go())
    assert answer.startswith(b"HTTP/1.1 403")
    assert not same.startswith(b"HTTP/1.1 403")  # the same host, written differently: a match
    [mismatch] = [r for r in denials(tmp_path) if r.startswith("Host header names")]
    assert len(mismatch) < 200


# -- SOCKS5 ----------------------------------------------------------------------------------


def socks_case(tmp_path: Path, payload_for: Callable[[int], bytes], rules: str = ALLOW_OK):
    async def go():
        sink = await Sink(greeting=b"220 hello\r\n").start()
        dns = FakeDNS({"ok.test": [["127.0.0.1"]]})
        proxy = make_proxy(tmp_path, rules, dns)
        server, port = await start_proxy(proxy)
        answer = await raw(port, payload_for(sink.port), eof=True)
        await asyncio.sleep(0.05)
        server.close()
        sink.close()
        return answer, sink.connections

    return run(go())


def socks_request(atyp: int, addr: bytes, port: int, *, cmd: int = 1, ver: int = 5) -> bytes:
    return b"\x05\x01\x00" + bytes([ver, cmd, 0, atyp]) + addr + port.to_bytes(2, "big")


def test_socks_by_address_follows_the_address_rules(tmp_path):
    async def go():
        sink = await Sink(greeting=b"220 hello\r\n").start()
        proxy = make_proxy(tmp_path, ALLOW_OK, FakeDNS({}))
        server, port = await start_proxy(proxy)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(socks_request(1, socket.inet_aton("127.0.0.1"), sink.port))
        answer = await asyncio.wait_for(reader.readexactly(12), 10)
        # the host speaks first, before the agent has sent a byte
        greeting = await asyncio.wait_for(reader.readexactly(11), 10)
        writer.close()
        server.close()
        sink.close()
        return answer, greeting

    answer, greeting = run(go())
    assert answer == b"\x05\x00" + b"\x05\x00\x00\x01" + bytes(6)  # method, then success
    assert greeting == b"220 hello\r\n"


@pytest.mark.parametrize(
    "addr",
    [
        (1, socket.inet_aton("169.254.169.254")),  # cloud metadata
        (1, socket.inet_aton("10.0.0.5")),
        (1, socket.inet_aton("127.0.0.2")),  # loopback, but not the one a rule names
        (4, socket.inet_pton(socket.AF_INET6, "::1")),
        (4, socket.inet_pton(socket.AF_INET6, "::ffff:169.254.169.254")),
        (4, socket.inet_pton(socket.AF_INET6, "fd00:ec2::254")),
        (3, b"\x09localhost"),
        (3, b"\x08bad host"),
        (3, b"\x05\xff\xfe.te"),  # not ASCII, not a name
        (3, b"\x00"),  # an empty name
        (3, b"\x0b169.254.1.1"),  # an address written as a name
    ],
)
def test_socks_to_anything_not_allowed_is_refused_with_no_connection(tmp_path, addr):
    atyp, raw_addr = addr
    answer, connections = socks_case(
        tmp_path,
        lambda p: socks_request(atyp, raw_addr, p),
        rules="net/allow:*\nnet/allow:127.0.0.1",
    )
    assert answer == b"\x05\x00" + b"\x05\x02\x00\x01" + bytes(6)  # not allowed by ruleset
    assert connections == 0
    assert len(denials(tmp_path)) == 1


@pytest.mark.parametrize(
    ("payload", "answer"),
    [
        (b"\x05\x01\x02", b"\x05\xff"),  # only username/password offered: no method
        (b"\x05\x00", b"\x05\xff"),
        (b"\x05\x02\x01\x02", b"\x05\xff"),
        (socks_request(9, b"", 80), b"\x05\x00\x05\x08\x00\x01" + bytes(6)),  # address type
        (socks_request(0, b"", 80), b"\x05\x00\x05\x08\x00\x01" + bytes(6)),
        # BIND and UDP ASSOCIATE would open ways around the rules: command not supported
        (socks_request(3, b"\x07ok.test", 80, cmd=2), b"\x05\x00\x05\x07\x00\x01" + bytes(6)),
        (socks_request(3, b"\x07ok.test", 53, cmd=3), b"\x05\x00\x05\x07\x00\x01" + bytes(6)),
        (socks_request(3, b"\x07ok.test", 80, ver=4), b"\x05\x00\x05\x07\x00\x01" + bytes(6)),
        (b"\x05\x01\x00\x05\x01\x00\x03\x07ok.t", b"\x05\x00"),  # cut short: no reply, closed
    ],
)
def test_socks_it_does_not_speak_is_answered_and_closed(tmp_path, payload, answer):
    got, connections = socks_case(tmp_path, lambda p: payload)
    assert got == answer and connections == 0


def test_socks_connect_failure_is_a_general_failure_not_a_refusal(tmp_path):
    closed = free_port()
    v4 = socket.inet_aton("127.0.0.1")
    answer, _ = socks_case(tmp_path, lambda p: socks_request(1, v4, closed))
    assert answer == b"\x05\x00" + b"\x05\x05\x00\x01" + bytes(6)


# -- an upstream proxy -----------------------------------------------------------------------


def upstream_case(
    tmp_path: Path, answer: bytes, *, auth: str | None = None, target: str = "far.test"
):
    heads: list[bytes] = []

    async def go():
        async def upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            heads.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(answer)
            await writer.drain()
            writer.close()

        up, up_port = await serve(upstream)
        proxy = make_proxy(
            tmp_path, "net/allow:far.test\nnet/allow:2001:db8::1", FakeDNS({}),
            upstream=Upstream("127.0.0.1", up_port, auth),
        )  # fmt: skip
        server, port = await start_proxy(proxy)
        head, _, writer = await connect(port, f"{target}:8443")
        writer.close()
        server.close()
        up.close()
        return head

    return run(go()), heads


def test_the_upstream_gets_the_name_and_the_proxys_own_credentials(tmp_path):
    auth = Upstream.from_url("http://corp%20user:p%3Ass@proxy.corp:8080").auth
    assert auth == "Basic " + base64.b64encode(b"corp user:p:ss").decode()
    head, heads = upstream_case(tmp_path, b"HTTP/1.1 200 Connection established\r\n\r\n", auth=auth)
    assert head.startswith(b"HTTP/1.1 200")
    assert heads == [
        b"CONNECT far.test:8443 HTTP/1.1\r\nHost: far.test:8443\r\n"
        + f"Proxy-Authorization: {auth}\r\n\r\n".encode()
    ]


def test_an_ipv6_target_is_bracketed_for_the_upstream(tmp_path):
    head, heads = upstream_case(tmp_path, b"HTTP/1.1 200 OK\r\n\r\n", target="[2001:db8::1]")
    assert head.startswith(b"HTTP/1.1 200")
    assert heads[0].startswith(
        b"CONNECT [2001:db8::1]:8443 HTTP/1.1\r\nHost: [2001:db8::1]:8443\r\n"
    )


@pytest.mark.parametrize(
    "answer",
    [
        b"",  # closes without a word
        b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n",
        b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n",
        b"HTTP/1.1 2000 OK\r\n\r\n",
        b"HTTP/1.1\r\n\r\n",
        b"200\r\n\r\n",
        b"HTTP/1.1 200 OK\r\n broken header\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nX: " + b"a" * 70_000 + b"\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nHalf a head",
        b"SSH-2.0-OpenSSH_9.6\r\n",
    ],
)
def test_an_upstream_that_does_not_say_200_means_no_tunnel(tmp_path, answer):
    head, heads = upstream_case(tmp_path, answer)
    assert head.startswith(b"HTTP/1.1 502 Bad Gateway")
    assert len(heads) == 1
    [reason] = denials(tmp_path)
    assert reason.startswith("cannot connect")


def test_a_private_address_is_refused_before_the_upstream_is_asked(tmp_path):
    """The upstream resolves names itself; what resolves here to a private address never
    reaches it."""
    asked: list[bytes] = []

    async def go():
        async def upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            asked.append(await reader.readuntil(b"\r\n\r\n"))
            writer.close()

        up, up_port = await serve(upstream)
        dns = FakeDNS({"inner.test": [["10.0.0.7"]]})
        proxy = make_proxy(tmp_path, "net/allow:*", dns, upstream=Upstream("127.0.0.1", up_port))
        server, port = await start_proxy(proxy)
        by_name = (await connect(port, "inner.test:443"))[0]
        by_address = (await connect(port, "169.254.169.254:80"))[0]
        server.close()
        up.close()
        return by_name, by_address

    by_name, by_address = run(go())
    assert by_name.startswith(b"HTTP/1.1 403") and by_address.startswith(b"HTTP/1.1 403")
    assert asked == []


@pytest.mark.parametrize(
    "url", ["https://proxy.corp:8080", "socks5://proxy.corp:1080", "http://", "http://:8080"]
)
def test_an_upstream_that_is_not_plain_http_is_refused(url):
    with pytest.raises(ValueError):
        Upstream.from_url(url)


def test_upstream_from_the_environment_in_order_of_preference(monkeypatch):
    for name in ("BOTRBAC_UPSTREAM_PROXY", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    assert egress.upstream_from_env() is None
    assert egress.upstream_from_env("") is None
    monkeypatch.setenv("https_proxy", "http://lower.corp:1")
    assert egress.upstream_from_env() == Upstream("lower.corp", 1)
    monkeypatch.setenv("HTTPS_PROXY", "upper.corp:2")  # no scheme: http
    assert egress.upstream_from_env() == Upstream("upper.corp", 2)
    monkeypatch.setenv("BOTRBAC_UPSTREAM_PROXY", "http://own.corp")
    assert egress.upstream_from_env() == Upstream("own.corp", 80)
    assert egress.upstream_from_env("http://flag.corp:9") == Upstream("flag.corp", 9)
    monkeypatch.setenv("BOTRBAC_UPSTREAM_PROXY", "https://tls.corp")
    with pytest.raises(ValueError):
        egress.upstream_from_env()


# -- a bound host: TLS opened by the proxy ---------------------------------------------------


def scripted(steps: list[tuple[bytes, bytes]], seen: list[bytes]) -> Handler:
    """A host that, for each step, reads a head (and on to `until`, if given), then answers."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            for until, answer in steps:
                got = await reader.readuntil(b"\r\n\r\n")
                if until:
                    got += await reader.readuntil(until)
                seen.append(got)
                writer.write(answer)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
            pass
        finally:
            writer.close()

    return handle


async def read_exactly_until_idle(reader: asyncio.StreamReader, expected: bytes) -> bytes:
    return await asyncio.wait_for(reader.readexactly(len(expected)), 10)


def test_bodies_in_every_framing_pass_and_the_connection_is_kept(tmp_path):
    origin_ca, proxy, secret, _ = secret_setup(tmp_path)
    seen: list[bytes] = []
    chunked_body = b"5;x=1\r\nhello\r\n3\r\nabc\r\n0\r\nX-Trailer: t\r\n\r\n"
    answers = [
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n0\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n",  # to HEAD: a length and no body
        b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 204 No Content\r\nX-Done: 1\r\n\r\n",
        b"HTTP/1.1 200 OK\r\n\r\nuntil the host closes",
    ]
    steps = [
        (b"X-Trailer: t\r\n\r\n", answers[0]),
        (b"", answers[1]),
        (b"", answers[2]),
        (b"", answers[3]),
    ]

    async def go():
        origin, origin_port = await serve(
            scripted(steps, seen), origin_ca.server_context("api.test")
        )
        server, port = await start_proxy(proxy)
        reader, writer = await tls_through(port, proxy, "api.test", origin_port)
        got = []
        writer.write(
            b"POST /up HTTP/1.1\r\nHost: api.test\r\nTransfer-Encoding: chunked\r\n"
            + f"X-Api-Key: {secret.placeholder}\r\n\r\n".encode()
            + chunked_body
        )
        got.append(await read_exactly_until_idle(reader, answers[0]))
        writer.write(b"HEAD /h HTTP/1.1\r\nHost: api.test\r\n\r\n")
        got.append(await read_exactly_until_idle(reader, answers[1]))
        writer.write(b"PUT /p HTTP/1.1\r\nHost: api.test\r\nExpect: 100-continue\r\n\r\n")
        got.append(await read_exactly_until_idle(reader, answers[2]))
        writer.write(b"GET /last HTTP/1.1\r\nHost: api.test\r\n\r\n")
        got.append(await asyncio.wait_for(reader.read(), 10))  # to the end: then it is closed
        writer.close()
        server.close()
        origin.close()
        return got

    assert run(go()) == answers
    assert len(seen) == 4
    assert seen[0].startswith(b"POST /up HTTP/1.1\r\n") and seen[0].endswith(chunked_body)
    assert f"X-Api-Key: {secret.value}".encode() in seen[0]
    assert [s.split(b" ")[0] for s in seen] == [b"POST", b"HEAD", b"PUT", b"GET"]
    allowed = [r for r in reasons(tmp_path) if r.startswith(("POST", "HEAD", "PUT", "GET"))]
    assert allowed == ["POST: secret API_KEY put in", "HEAD", "PUT", "GET"]


@pytest.mark.parametrize(
    ("request_text", "status"),
    [
        (
            "POST / HTTP/1.1\r\nHost: api.test\r\nTransfer-Encoding: chunked\r\n"
            "Content-Length: 4\r\n\r\n",
            400,
        ),
        (
            "POST / HTTP/1.1\r\nHost: api.test\r\nContent-Length: 4\r\nContent-Length: 40\r\n\r\n",
            400,
        ),
        ("POST / HTTP/1.1\r\nHost: api.test\r\nTransfer-Encoding: gzip\r\n\r\n", 400),
        ("POST / HTTP/1.1\r\nHost: api.test\r\nContent-Length: 1e3\r\n\r\n", 400),
        ("CONNECT other.test:443 HTTP/1.1\r\nHost: api.test\r\n\r\n", 400),
        ("PRI * HTTP/2.0\r\n\r\n", 400),
        ("GET /\r\n\r\n", 400),
        ("GET / HTTP/1.1\r\nHost: api.test\r\n folded: 1\r\n\r\n", 400),
        ("GET / HTTP/1.1\r\nHost: [api.test\r\n\r\n", 400),
        ("GET / HTTP/1.1\r\nHost: api.test\r\nHost: api.test\r\n\r\n", 403),
        ("GET / HTTP/1.1\r\n\r\n", 403),  # no Host at all
        ("GET http://other.test/ HTTP/1.1\r\nHost: other.test\r\n\r\n", 403),
        # Audit 2026-12-11: the request line's host wins over Host (RFC 9112 3.2.2), so an
        # absolute URL naming another host would have carried the key there.
        ("GET http://attacker.example/steal HTTP/1.1\r\nHost: api.test\r\n\r\n", 400),
        ("GET https://attacker.example/ HTTP/1.1\r\nHost: api.test\r\n\r\n", 400),
        ("GET http://x@api.test/ HTTP/1.1\r\nHost: api.test\r\n\r\n", 400),
        ("GET api.test:443 HTTP/1.1\r\nHost: api.test\r\n\r\n", 400),
        ("OPTIONS * HTTP/1.1\r\nHost: api.test\r\n\r\n", 400),
    ],
)
def test_inside_a_bound_hosts_tls_a_request_with_two_readings_is_not_sent(
    tmp_path, request_text, status
):
    origin_ca, proxy, secret, _ = secret_setup(tmp_path)

    async def go():
        origin = await Origin(origin_ca.server_context("api.test")).start()
        server, port = await start_proxy(proxy)
        reader, writer = await tls_through(port, proxy, "api.test", origin.port)
        head, _, rest = request_text.partition("\r\n")
        writer.write(f"{head}\r\nAuthorization: Bearer {secret.placeholder}\r\n{rest}".encode())
        answer = await asyncio.wait_for(reader.read(), 10)
        writer.close()
        server.close()
        origin.close()
        return answer, origin.seen()

    answer, seen = run(go())
    assert answer.startswith(f"HTTP/1.1 {status} ".encode())
    assert seen == b""  # above all: the key went nowhere
    assert secret.value not in (tmp_path / "net-audit.jsonl").read_text()


def test_an_agent_that_does_not_speak_tls_to_a_bound_host_gets_nothing(tmp_path):
    origin_ca, proxy, secret, _ = secret_setup(tmp_path)

    async def go():
        origin = await Origin(origin_ca.server_context("api.test")).start()
        server, port = await start_proxy(proxy)
        head, reader, writer = await connect(port, f"api.test:{origin.port}")
        writer.write(
            f"GET / HTTP/1.1\r\nHost: api.test\r\nX-Api-Key: {secret.placeholder}\r\n\r\n".encode()
        )
        answer = await asyncio.wait_for(reader.read(), 10)
        writer.close()
        server.close()
        origin.close()
        return head, answer, origin.seen()

    head, answer, seen = run(go())
    assert head.startswith(b"HTTP/1.1 200")
    assert seen == b"" and secret.value.encode() not in answer
    assert any(r.startswith("TLS with the agent failed") for r in denials(tmp_path))


def test_a_bound_host_that_hangs_up_or_answers_nonsense_ends_the_connection(tmp_path):
    origin_ca, proxy, secret, _ = secret_setup(tmp_path)
    seen: list[bytes] = []

    async def go():
        ctx = origin_ca.server_context("api.test")
        silent, silent_port = await serve(scripted([(b"", b"")], seen), ctx)
        broken, broken_port = await serve(
            scripted([(b"", b"HTTP/1.1 200 OK\r\n folded\r\n\r\n")], seen), ctx
        )
        server, port = await start_proxy(proxy)
        out = []
        for origin_port in (silent_port, broken_port):
            reader, writer = await tls_through(port, proxy, "api.test", origin_port)
            writer.write(b"GET / HTTP/1.1\r\nHost: api.test\r\n\r\n")
            out.append(await asyncio.wait_for(reader.read(), 10))
            writer.close()
        server.close()
        silent.close()
        broken.close()
        return out

    assert run(go()) == [b"", b""]
    assert len(seen) == 2


def test_a_request_body_that_breaks_its_framing_is_not_passed_on(tmp_path):
    origin_ca, proxy, secret, _ = secret_setup(tmp_path)

    async def go():
        sink = await Sink(ssl_ctx=origin_ca.server_context("api.test")).start()
        server, port = await start_proxy(proxy)
        reader, writer = await tls_through(port, proxy, "api.test", sink.port)
        writer.write(
            b"POST / HTTP/1.1\r\nHost: api.test\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"zz\r\nGET /smuggled HTTP/1.1\r\nHost: api.test\r\n\r\n"
        )
        await writer.drain()
        await asyncio.sleep(0.3)
        writer.close()
        await asyncio.sleep(0.1)
        server.close()
        sink.close()
        return bytes(sink.got)

    got = run(go())
    # The head went out (its framing was sound); the body that is not chunks did not, and
    # what followed it was never read as a second request.
    assert got.startswith(b"POST / HTTP/1.1\r\n") and got.endswith(b"\r\n\r\n")
    assert b"zz" not in got and b"smuggled" not in got


def test_an_upgraded_connection_is_passed_both_ways(tmp_path):
    origin_ca, proxy, secret, _ = secret_setup(tmp_path)

    async def go():
        async def upgrading(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            head = await reader.readuntil(b"\r\n\r\n")
            assert f"Authorization: Bearer {secret.value}".encode() in head
            writer.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: echo\r\n\r\n")
            while data := await reader.read(100):
                writer.write(data.upper())
                await writer.drain()
            writer.close()

        origin, origin_port = await serve(upgrading, origin_ca.server_context("api.test"))
        server, port = await start_proxy(proxy)
        reader, writer = await tls_through(port, proxy, "api.test", origin_port)
        writer.write(
            b"GET /ws HTTP/1.1\r\nHost: api.test\r\nUpgrade: echo\r\nConnection: Upgrade\r\n"
            + f"Authorization: Bearer {secret.placeholder}\r\n\r\n".encode()
        )
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        writer.write(b"ping")
        first = await asyncio.wait_for(reader.readexactly(4), 10)
        writer.write(b"again")
        second = await asyncio.wait_for(reader.readexactly(5), 10)
        writer.close()
        server.close()
        origin.close()
        return head, first, second

    head, first, second = run(go())
    assert head.startswith(b"HTTP/1.1 101") and (first, second) == (b"PING", b"AGAIN")


def test_connection_close_from_either_side_ends_a_bound_connection(tmp_path):
    origin_ca, proxy, secret, _ = secret_setup(tmp_path)

    async def go():
        origin = await Origin(origin_ca.server_context("api.test")).start()
        server, port = await start_proxy(proxy)
        reader, writer = await tls_through(port, proxy, "api.test", origin.port)
        writer.write(
            b"GET /1 HTTP/1.1\r\nHost: api.test\r\nConnection: close\r\n\r\n"
            b"GET /2 HTTP/1.1\r\nHost: api.test\r\n\r\n"
        )
        answer = await asyncio.wait_for(reader.read(), 10)
        writer.close()
        server.close()
        origin.close()
        return answer, origin.seen()

    answer, seen = run(go())
    assert answer.count(b"HTTP/1.1 200") == 1
    assert b"GET /1 " in seen and b"GET /2 " not in seen


# -- the run's CA and what the agent is told to trust ----------------------------------------


def test_one_certificate_is_made_per_bound_host(tmp_path):
    ca = CertAuthority(["api.test", "b.test"], state_dir=tmp_path / "tls")
    assert ca.server_context("api.test") is ca.server_context("api.test")
    assert ca.server_context("api.test") is not ca.server_context("b.test")
    assert list((tmp_path / "tls").iterdir()) == []  # no key left on disk


def test_a_proxy_with_secrets_makes_a_ca_for_exactly_their_hosts(tmp_path):
    from cryptography import x509

    other = Secret("OTHER", "v2", ("b.test", "c.test"), PLACEHOLDER_PREFIX + "d" * 32)
    proxy = EgressProxy(lambda: net(""), secrets=[KEY, other])
    assert proxy.ca is not None
    constraint = proxy.ca.cert.extensions.get_extension_for_class(x509.NameConstraints)
    assert constraint.critical
    assert sorted(n.value for n in constraint.value.permitted_subtrees) == [
        "api.test",
        "b.test",
        "c.test",
    ]
    basic = proxy.ca.cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    assert basic.ca and basic.path_length == 0  # cannot make another CA
    assert EgressProxy(lambda: net("")).ca is None  # no secrets: no TLS is opened by the proxy
    assert [s.name for s in proxy.bound("b.test")] == ["OTHER"] and proxy.bound("d.test") == []


def test_the_upstreams_ca_is_trusted_in_addition_to_the_systems(tmp_path):
    corporate = CertAuthority([], state_dir=tmp_path / "corp")
    pem = tmp_path / "corp.pem"
    pem.write_bytes(corporate.cert_pem)
    plain = EgressProxy(lambda: net(""))
    with_ca = EgressProxy(lambda: net(""), upstream_ca=str(pem))
    assert (
        with_ca.verify.cert_store_stats()["x509_ca"]
        == plain.verify.cert_store_stats()["x509_ca"] + 1
    )
    for proxy in (plain, with_ca):  # and the host's certificate is still checked, by name
        assert proxy.verify.verify_mode == ssl.CERT_REQUIRED and proxy.verify.check_hostname


def test_trust_files_hold_the_ca_and_are_readable_by_the_agent(tmp_path, monkeypatch):
    system = tmp_path / "system.pem"
    system.write_bytes(b"-----SYSTEM CAS-----\n\n\n")
    monkeypatch.setattr(egress, "system_ca_file", lambda: str(system))
    ca = CertAuthority(["api.test"], state_dir=tmp_path / "tls")
    out = tmp_path / "trust" / "dir"
    old = os.umask(0o077)  # root's umask in the sandbox: the files must be readable all the same
    try:
        ca_path, bundle = egress.write_trust(ca, out)
    finally:
        os.umask(old)
    assert ca_path.read_bytes() == ca.cert_pem
    assert bundle.read_bytes() == b"-----SYSTEM CAS-----\n" + ca.cert_pem
    assert b"PRIVATE KEY" not in bundle.read_bytes()
    assert out.stat().st_mode & 0o777 == 0o755
    assert {p.name: p.stat().st_mode & 0o777 for p in out.iterdir()} == {
        "egress-ca.pem": 0o644,
        "ca-bundle.pem": 0o644,
    }
    env = egress.agent_env({}, 3128, str(out))
    assert env["SSL_CERT_FILE"] == str(bundle) and env["NODE_EXTRA_CA_CERTS"] == str(ca_path)

    monkeypatch.setattr(egress, "system_ca_file", lambda: None)
    _, alone = egress.write_trust(ca, tmp_path / "bare")
    assert alone.read_bytes().strip() == ca.cert_pem.strip()


def test_the_system_ca_file_is_a_file_or_nothing(tmp_path, monkeypatch):
    found = egress.system_ca_file()
    assert found is None or os.path.isfile(found)
    paths = ssl.get_default_verify_paths()
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: paths._replace(
        cafile=None, openssl_cafile=str(tmp_path / "missing.pem")))  # fmt: skip
    monkeypatch.setattr(os.path, "isfile", lambda p: False)
    assert egress.system_ca_file() is None


# -- sockets handed over by `vm isolate` -----------------------------------------------------


class Creds:
    """`struct`, but SO_PEERCRED reports the given uid (the tests cannot change who they are)."""

    def __init__(self, uid: int) -> None:
        self.uid = uid

    def __getattr__(self, name: str):
        return getattr(struct, name)

    def unpack(self, fmt: str, data: bytes):
        if fmt == "3i":
            pid, _, gid = struct.unpack(fmt, data)
            return pid, self.uid, gid
        return struct.unpack(fmt, data)


def handoff_case(tmp_path: Path, make_fds: Callable[[], list[int]], then_valid: bool = False):
    """Hand `make_fds()` to the proxy's control socket; (its answer, servers started, alive)."""

    async def go():
        proxy = make_proxy(tmp_path, ALLOW_OK, FakeDNS({}))
        path = str(tmp_path / "ctl")
        control = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        control.bind(path)
        control.listen(4)
        control.setblocking(False)
        started: list[asyncio.Server] = []
        task = asyncio.ensure_future(egress._accept_handoffs(proxy, control, started))

        def hand_over(fds: list[int]) -> bytes:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as ctl:
                ctl.settimeout(10)
                ctl.connect(path)
                try:
                    if fds:
                        socket.send_fds(ctl, [b"L"], fds)
                    else:
                        ctl.sendall(b"L")
                    return ctl.recv(1)
                except (BrokenPipeError, ConnectionResetError):
                    return b""  # hung up on, before or after the descriptor was sent

        fds = make_fds()
        answers = [await asyncio.to_thread(hand_over, fds)]
        ports = []
        await asyncio.sleep(0.05)
        if then_valid and not task.done():
            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            listener.listen(8)
            ports.append(listener.getsockname()[1])
            answers.append(await asyncio.to_thread(hand_over, [listener.fileno()]))
            listener.close()
        await asyncio.sleep(0.05)
        alive = not task.done()
        served = [await raw(p, b"CONNECT evil.test:443 HTTP/1.1\r\n\r\n") for p in ports]
        if task.done():
            task.exception()  # looked at here, so the loop does not report it on its own
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, OSError):
            await task
        for server in started:
            server.close()
        control.close()
        for fd in fds:
            with contextlib.suppress(OSError):
                os.close(fd)
        return answers, len(started), alive, served

    return run(go())


def listening_fd() -> list[int]:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    return [listener.detach()]


def test_a_socket_from_root_is_served_by_the_proxy(tmp_path, monkeypatch):
    monkeypatch.setattr(egress, "struct", Creds(0))
    answers, started, alive, served = handoff_case(tmp_path, lambda: [], then_valid=True)
    assert answers == [b"K", b"K"] and started == 1 and alive
    assert served[0].startswith(b"HTTP/1.1 403")  # the rules apply on the handed-over socket
    assert "no net/allow rule matches" in denials(tmp_path)


def test_a_socket_from_anyone_but_root_is_not_taken(tmp_path, monkeypatch):
    """The agent can reach the control socket's folder only if something else went wrong; even
    then it must not be able to add a listener of its own."""
    monkeypatch.setattr(egress, "struct", Creds(1000))
    answers, started, alive, _ = handoff_case(tmp_path, listening_fd)
    assert answers == [b""] and started == 0 and alive  # no "K": `vm isolate` would stop


def test_the_real_peer_uid_decides(tmp_path):
    """No stand-in: whoever runs the tests is the peer. Root is taken, anyone else is not."""
    answers, started, alive, _ = handoff_case(tmp_path, listening_fd)
    if os.geteuid() == 0:
        assert answers == [b"K"] and started == 1
    else:
        assert answers == [b""] and started == 0
    assert alive


def test_a_datagram_socket_is_not_served(tmp_path, monkeypatch):
    monkeypatch.setattr(egress, "struct", Creds(0))

    def udp() -> list[int]:
        return [socket.socket(socket.AF_INET, socket.SOCK_DGRAM).detach()]

    answers, started, alive, served = handoff_case(tmp_path, udp, then_valid=True)
    assert started == 1 and alive  # only the valid one that followed
    assert served[0].startswith(b"HTTP/1.1 403")


def test_a_descriptor_that_is_not_a_socket_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(egress, "struct", Creds(0))

    def a_file() -> list[int]:
        return [os.open(tmp_path / "plain-file", os.O_CREAT | os.O_RDWR)]

    answers, started, alive, served = handoff_case(tmp_path, a_file, then_valid=True)
    assert alive and started == 1
    assert answers[1] == b"K" and served[0].startswith(b"HTTP/1.1 403")


def test_serve_answers_on_every_socket_it_is_given(tmp_path):
    async def go():
        proxy = make_proxy(tmp_path, ALLOW_OK, FakeDNS({}))
        listeners = []
        for _ in range(2):
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            s.listen(8)
            s.setblocking(False)
            listeners.append(s)
        task = asyncio.ensure_future(proxy.serve(listeners))
        await asyncio.sleep(0.05)
        answers = [
            await raw(s.getsockname()[1], b"CONNECT evil.test:443 HTTP/1.1\r\n\r\n")
            for s in listeners
        ]
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return answers

    assert all(a.startswith(b"HTTP/1.1 403") for a in run(go()))


# -- `botrbac vm egress`: the proxy process --------------------------------------------------


def egress_args(tmp_path: Path, **changes: object) -> argparse.Namespace:
    rules = tmp_path / "rules.txt"
    if not rules.exists():
        rules.write_text("net/allow:ok.test\n")
    values: dict[str, object] = {
        "rules": str(rules), "audit": str(tmp_path / "net-audit.jsonl"), "learn": False,
        "secrets": None, "trust_dir": None, "state_dir": None, "upstream_proxy": None,
        "upstream_ca": None, "listen": None, "control": None,
    }  # fmt: skip
    values.update(changes)
    return argparse.Namespace(**values)


@pytest.fixture
def no_upstream_env(monkeypatch):
    for name in ("BOTRBAC_UPSTREAM_PROXY", "BOTRBAC_UPSTREAM_CA", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def never_serves(monkeypatch):
    """Fail the test if the proxy gets as far as serving."""

    def serving(coro):
        coro.close()
        raise AssertionError("the proxy started although its configuration is wrong")

    monkeypatch.setattr(egress.asyncio, "run", serving)


@pytest.mark.parametrize(
    "content",
    [
        None,  # no such file
        "{not json",
        "[1]",
        '[{"name": "K"}]',
        json.dumps([{"name": "K", "value": "", "placeholder": PH, "hosts": ["a.test"]}]),
        json.dumps([{"name": "K", "value": "v", "placeholder": PH, "hosts": ["*.a.test"]}]),
        json.dumps([{"name": "K", "value": "v", "placeholder": "v", "hosts": ["a.test"]}]),
        json.dumps([{"name": "K", "value": 5, "placeholder": PH, "hosts": ["a.test"]}]),
    ],
)
def test_the_proxy_does_not_start_with_secrets_it_cannot_use(
    tmp_path, capsys, no_upstream_env, never_serves, content
):
    path = tmp_path / "secrets.json"
    if content is not None:
        path.write_text(content)
    assert egress.run_proxy(egress_args(tmp_path, secrets=str(path))) == 1
    err = capsys.readouterr().err
    assert "cannot read the secrets" in err


def test_the_proxy_does_not_start_with_an_upstream_it_cannot_use(
    tmp_path, capsys, no_upstream_env, never_serves, monkeypatch
):
    assert egress.run_proxy(egress_args(tmp_path, upstream_proxy="https://tls.corp:443")) == 1
    assert "must be an http:// URL" in capsys.readouterr().err
    monkeypatch.setenv("BOTRBAC_UPSTREAM_PROXY", "socks5://corp:1080")
    assert egress.run_proxy(egress_args(tmp_path)) == 1


def run_proxy_until(monkeypatch, args: argparse.Namespace, port: int, client):
    """run_proxy(args) with `client` run in its event loop once it serves, then Ctrl-C."""
    real_run = asyncio.run
    box: dict[str, object] = {}

    def run_then_interrupt(main):
        async def both():
            serving = asyncio.ensure_future(main)
            try:
                for _ in range(400):  # until it listens, or has given up
                    await asyncio.sleep(0.025)
                    if serving.done():
                        serving.result()
                    with contextlib.suppress(OSError):
                        _, probe = await asyncio.open_connection("127.0.0.1", port)
                        probe.close()
                        break
                box["client"] = await asyncio.wait_for(client(), 20)
            finally:
                serving.cancel()
            raise KeyboardInterrupt  # how the proxy is stopped

        return real_run(both())

    monkeypatch.setattr(egress.asyncio, "run", run_then_interrupt)
    box["status"] = egress.run_proxy(args)
    return box


def test_the_proxy_process_serves_its_rules_and_writes_the_trust_files(
    tmp_path, capsys, no_upstream_env, monkeypatch
):
    port = free_port()
    secrets = secrets_file(tmp_path)
    trust = tmp_path / "trust"
    ghost_ca = tmp_path / "no-such-ca.pem"  # named but absent: ignored, not a crash
    args = egress_args(
        tmp_path, listen=f"127.0.0.1:{port}", secrets=str(secrets), trust_dir=str(trust),
        state_dir=str(tmp_path / "state"), control=str(tmp_path / "ctl"), upstream_ca=str(ghost_ca),
    )  # fmt: skip
    (tmp_path / "ctl").write_text("stale socket from an earlier run")

    async def client():
        refused = await raw(port, b"CONNECT evil.test:443 HTTP/1.1\r\n\r\n")
        mode = os.stat(tmp_path / "ctl").st_mode
        return refused, mode

    box = run_proxy_until(monkeypatch, args, port, client)
    refused, control_mode = box["client"]
    assert box["status"] == 0
    assert "botrbac egress: ready" in capsys.readouterr().err
    assert refused.startswith(b"HTTP/1.1 403")
    # The control socket replaced the stale file and is the owner's alone: only root may hand
    # the proxy a socket to listen on.
    import stat as stat_module

    assert stat_module.S_ISSOCK(control_mode) and control_mode & 0o077 == 0
    assert (trust / "egress-ca.pem").read_bytes().startswith(b"-----BEGIN CERTIFICATE-----")
    assert (trust / "ca-bundle.pem").read_bytes().endswith((trust / "egress-ca.pem").read_bytes())
    assert (tmp_path / "state").stat().st_mode & 0o777 == 0o700
    assert "sk-real" not in (tmp_path / "net-audit.jsonl").read_text()
    assert "no net/allow rule matches" in denials(tmp_path)


def test_the_proxy_process_refuses_everything_when_its_rules_are_bad(
    tmp_path, capsys, no_upstream_env, monkeypatch
):
    (tmp_path / "rules.txt").write_text("net/allow:ok.test\nNET/allow:typo.test\n")
    port = free_port()

    async def client():
        return await raw(port, b"CONNECT ok.test:443 HTTP/1.1\r\n\r\n")

    box = run_proxy_until(
        monkeypatch, egress_args(tmp_path, listen=f"127.0.0.1:{port}", learn=True), port, client
    )
    assert box["status"] == 0
    assert box["client"].startswith(b"HTTP/1.1 403")  # even in learn mode
    assert "rules unusable, refusing all" in capsys.readouterr().err


# -- `botrbac vm isolate`: the agent's namespace ---------------------------------------------


def test_self_check_reports_a_direct_route_and_only_that():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        leak = egress.self_check(("127.0.0.1", port), timeout=5)
    assert leak == f"a direct connection to 127.0.0.1:{port} succeeded"
    assert egress.self_check(("127.0.0.1", free_port()), timeout=5) is None


class Isolation:
    """`run_isolate` with the privileged calls recorded: the test runner must not really move
    into an empty network namespace or become another program."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.calls: list[str] = []
        self.execs: list[tuple[str, list[str], dict[str, str]]] = []
        self.leak: str | None = None
        self.unshare_error: Exception | None = None
        self.loopback_error: Exception | None = None
        self.answer = b"K"
        self.received: list[tuple[int, int]] = []
        self.control = str(tmp_path / "ctl")
        self.tmp_path = tmp_path
        monkeypatch.setattr(egress.os, "unshare", self._unshare, raising=False)
        monkeypatch.setattr(egress, "loopback_up", self._loopback)
        monkeypatch.setattr(egress, "self_check", self._self_check)
        monkeypatch.setattr(
            egress.os, "execvpe", lambda file, argv, env: self.execs.append((file, argv, env))
        )
        self.server: socket.socket | None = None

    def _unshare(self, flags: int) -> None:
        assert flags == os.CLONE_NEWNET
        self.calls.append("unshare")
        if self.unshare_error:
            raise self.unshare_error

    def _loopback(self) -> None:
        self.calls.append("loopback")
        if self.loopback_error:
            raise self.loopback_error

    def _self_check(self) -> str | None:
        self.calls.append("self-check")
        return self.leak

    def listen(self) -> None:
        """The proxy's control socket: takes one message with descriptors, answers."""
        import threading

        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.control)
        self.server.listen(1)

        def accept() -> None:
            assert self.server is not None
            conn, _ = self.server.accept()
            with conn:
                _, fds, _, _ = socket.recv_fds(conn, 16, 4)
                for fd in fds:
                    with socket.socket(fileno=fd) as handed:
                        self.received.append((handed.type, handed.getsockname()[1]))
                if self.answer:
                    conn.sendall(self.answer)

        self.thread = threading.Thread(target=accept, daemon=True)
        self.thread.start()

    def run(self, port: int, *command: str) -> int:
        args = argparse.Namespace(
            command_line=list(command), audit=str(self.tmp_path / "net-audit.jsonl"),
            port=port, control=self.control, trust_dir=None,
        )  # fmt: skip
        try:
            return egress.run_isolate(args)
        finally:
            if self.server is not None:
                self.thread.join(10)
                self.server.close()


@pytest.fixture
def isolation(monkeypatch, tmp_path):
    monkeypatch.setenv("BOTRBAC_SECRETS", "/srv/secrets.json")
    monkeypatch.setenv("BOTRBAC_UPSTREAM_PROXY", "http://user:pw@corp:8080")
    return Isolation(monkeypatch, tmp_path)


def test_the_agent_starts_in_its_namespace_with_only_the_proxy_to_talk_to(isolation, tmp_path):
    port = free_port()
    isolation.listen()
    isolation.run(port, "claude", "--print", "hello")
    assert isolation.calls == ["unshare", "loopback", "self-check"]
    # The proxy got the listening socket for the agent's port: a TCP one, on that port.
    assert isolation.received == [(socket.SOCK_STREAM, port)]
    [(file, argv, env)] = isolation.execs
    assert (file, argv) == ("claude", ["claude", "--print", "hello"])
    assert env["HTTPS_PROXY"] == env["http_proxy"] == f"http://127.0.0.1:{port}"
    assert "BOTRBAC_SECRETS" not in env and "BOTRBAC_UPSTREAM_PROXY" not in env
    assert "pw@corp" not in json.dumps(env)
    [row] = audit_rows(tmp_path / "net-audit.jsonl")
    assert (row["op"], row["path"], row["decision"]) == ("net-self-check", "1.1.1.1:443", "allow")


def test_isolate_without_a_command_does_nothing(isolation, capsys):
    assert isolation.run(free_port()) == 2
    assert "give a command" in capsys.readouterr().err
    assert isolation.calls == [] and isolation.execs == []


@pytest.mark.parametrize(
    "broken",
    [
        "no-privilege",
        "no-unshare",
        "loopback",
        "no-proxy",
        "proxy-says-no",
        "proxy-hangs-up",
        "port-taken",
    ],
)
def test_the_agent_is_not_started_when_its_namespace_could_not_be_made(
    isolation, capsys, monkeypatch, broken
):
    port = free_port()
    holder = None
    if broken == "no-privilege":
        isolation.unshare_error = PermissionError(1, "Operation not permitted")
    elif broken == "no-unshare":  # macOS: os has no unshare at all
        monkeypatch.delattr(egress.os, "unshare")
    elif broken == "loopback":
        isolation.loopback_error = OSError(1, "ioctl: Operation not permitted")
    elif broken == "proxy-says-no":
        isolation.answer = b"N"
        isolation.listen()
    elif broken == "proxy-hangs-up":
        isolation.answer = b""
        isolation.listen()
    elif broken == "port-taken":
        holder = socket.socket()
        holder.bind(("127.0.0.1", port))
        holder.listen(1)
    try:
        status = isolation.run(port, "claude")
    finally:
        if holder is not None:
            holder.close()
    assert status == 1
    assert "not starting the agent" in capsys.readouterr().err
    assert isolation.execs == []
    assert "self-check" not in isolation.calls


def test_the_agent_is_not_started_when_it_could_reach_the_internet_directly(
    isolation, capsys, tmp_path
):
    isolation.leak = "a direct connection to 1.1.1.1:443 succeeded"
    isolation.listen()
    assert isolation.run(free_port(), "claude") == 1
    assert "not starting the agent: a direct connection" in capsys.readouterr().err
    assert isolation.execs == []
    [row] = audit_rows(tmp_path / "net-audit.jsonl")
    assert (row["op"], row["decision"]) == ("net-self-check", "deny")
    assert "direct connection" in row["reason"]


def test_loopback_is_brought_up_with_the_interface_ioctls(monkeypatch):
    """SIOCGIFFLAGS, then SIOCSIFFLAGS with IFF_UP added and every other flag kept."""
    calls: list[tuple[int, bytes]] = []

    def ioctl(sock: socket.socket, request: int, arg: bytes) -> bytes:
        calls.append((request, arg))
        return struct.pack("16sh22x", b"lo", 0x0008)  # IFF_LOOPBACK, down

    monkeypatch.setattr(egress.fcntl, "ioctl", ioctl)
    egress.loopback_up()
    assert [request for request, _ in calls] == [0x8913, 0x8914]
    name, flags = struct.unpack("16sh22x", calls[1][1])
    assert name.rstrip(b"\0") == b"lo" and flags == 0x0008 | 0x1


def test_a_request_target_is_sent_to_a_bound_host_as_a_path():
    """Audit 2026-12-11: only a path, or an absolute URL naming the bound host itself."""
    assert origin_form("/v1/x?y=1", "api.test") == "/v1/x?y=1"
    assert origin_form("https://API.test./v1?y=1", "api.test") == "/v1?y=1"
    assert origin_form("http://api.test:8443", "api.test") == "/"
    for target in ("http://other.test/", "//other.test/x", "*", "api.test:443", "ftp://api.test/"):
        with pytest.raises(BadRequest):
            origin_form(target, "api.test")


def test_an_absolute_url_naming_the_bound_host_goes_out_as_a_path(tmp_path):
    origin_ca, proxy, secret, _ = secret_setup(tmp_path)

    async def go():
        origin = await Origin(origin_ca.server_context("api.test")).start()
        server, port = await start_proxy(proxy)
        reader, writer = await tls_through(port, proxy, "api.test", origin.port)
        writer.write(
            f"GET https://api.test/v1?q=1 HTTP/1.1\r\nHost: api.test\r\n"
            f"Authorization: Bearer {secret.placeholder}\r\nConnection: close\r\n\r\n".encode()
        )
        answer = await asyncio.wait_for(reader.read(), 10)
        writer.close()
        server.close()
        origin.close()
        return answer, origin.seen()

    answer, seen = run(go())
    assert answer.startswith(b"HTTP/1.1 200")
    assert seen.startswith(b"GET /v1?q=1 HTTP/1.1\r\n")

"""The sandbox's network rules and proxy: allowlist, address checks, DNS pinning, secrets.

The proxy runs in-process against local servers on 127.0.0.1, with a fake resolver standing in
for DNS, so these tests need no network and no container.
"""

import asyncio
import base64
import contextlib
import ipaddress
import json
import shlex
import ssl
from pathlib import Path

import pytest

from botrbac_cli.main import main
from botrbac_cli.sandbox import egress
from botrbac_cli.sandbox.egress import (
    PLACEHOLDER_PREFIX,
    CertAuthority,
    EgressProxy,
    NetRulesFile,
    Scanner,
    Secret,
    Upstream,
    agent_env,
    sni_from_client_hello,
    substitute,
)
from botrbac_cli.sandbox.fsrules import FileRules
from botrbac_cli.sandbox.fsrules import RuleError as FsRuleError
from botrbac_cli.sandbox.netrules import NetRules, RuleError, is_public, parse_rule
from botrbac_cli.sandbox.policyfs import Audit

ip = ipaddress.ip_address

# -- rules -----------------------------------------------------------------------------------


def net(text: str) -> NetRules:
    return NetRules.from_text(text)


def test_rules_share_the_file_with_fs_rules():
    text = "fs/read:**\nnet/allow:api.github.com\n# comment\n\nnet/deny:*.evil.test\n"
    assert len(FileRules.from_text(text).rules) == 1
    assert [r.text for r in net(text).rules] == [
        "net/allow:api.github.com",
        "net/deny:*.evil.test",
    ]


@pytest.mark.parametrize(
    "line",
    [
        "NET/allow:x.com",  # looks like a rule: must parse
        "net:allow:x.com",
        "net\\allow:x.com",
        "net/permit:x.com",
        "net/allow",
        "net/allow:",
        "net/allow:x.com:0",
        "net/allow:x.com:99999",
        "net/allow:x.com:https",
        "net/allow:a*.x.com",  # '*' only as a whole first label
        "net/allow:x.*.com",
        "net/allow:**.x.com",
        "net/allow:http://x.com",
        "net/allow:x.com/path",
        "net/allow:10.0.0.1/8",  # host bits set
        "net/allow:[::1",
        "net/allow:bad_host!.com",
        "allow:x.com",  # in a rules file, neither fs/ nor net/
    ],
)
def test_bad_net_rules_are_errors(line):
    with pytest.raises(RuleError):
        net(line)


def test_a_misspelled_net_rule_is_an_error_even_among_role_patterns():
    with pytest.raises(RuleError):
        NetRules.parse(["drive/read", "Net/deny:x.com"])
    assert NetRules.parse(["drive/read", "fs/read:**"]).rules == ()


def test_fs_rules_still_refuse_garbage_but_skip_net_lines():
    with pytest.raises(FsRuleError):
        FileRules.from_text("NET/allow:x.com")
    with pytest.raises(FsRuleError):
        FileRules.from_text("nett/allow:x.com")


def test_deny_beats_allow_whatever_the_order():
    r = net("net/deny:secret.example.com\nnet/allow:*.example.com\nnet/allow:*")
    assert not r.decide("secret.example.com", 443).allowed
    assert "net/deny:secret.example.com" in r.decide("SECRET.Example.com.", 443).reason
    assert r.decide("api.example.com", 443).allowed
    r = net("net/allow:*\nnet/deny:*.example.com")
    assert not r.decide("a.b.example.com", 443).allowed
    assert r.decide("example.com", 443).allowed  # '*.x' is under x, not x itself


def test_wildcards_name_hosts_not_addresses():
    """Audit 2026-12-11: `net/allow:*` let any address literal through, so a `net/deny:<name>`
    was passed by dialling the name's address. Addresses need address or network rules."""
    r = net("net/allow:*\nnet/allow:*.example.com\nnet/deny:evil.test")
    assert not r.decide("evil.test", 443).allowed
    for literal in ("93.184.215.14", "2606:4700:4700::1111", "[2606:4700:4700::1111]"):
        d = r.decide(literal, 443)
        assert not d.allowed and d.reason == "no net/allow rule matches"
    assert r.decide("anything.test", 443).allowed
    assert net("net/allow:*\nnet/allow:93.184.0.0/16").decide("93.184.215.14", 443).allowed


def test_default_is_deny():
    assert not NetRules().decide("example.com", 443).allowed
    r = net("net/allow:api.github.com")
    d = r.decide("github.com", 443)
    assert not d.allowed and d.reason == "no net/allow rule matches"
    assert not r.decide("api.github.com.evil.test", 443).allowed
    assert not r.decide("xapi.github.com", 443).allowed


def test_ports():
    r = net("net/allow:example.com:443\nnet/allow:[2001:db8::1]:8443\nnet/deny:example.com:8080")
    assert r.decide("example.com", 443).allowed
    assert not r.decide("example.com", 80).allowed
    assert r.decide("2001:db8::1", 8443).allowed
    assert not r.decide("2001:db8::1", 443).allowed
    assert net("net/allow:example.com").decide("example.com", 22).allowed  # no port: any


def test_names_are_normalized_and_validated():
    r = net("net/allow:Example.COM.")
    assert r.rules[0].text == "net/allow:example.com"
    assert r.decide("EXAMPLE.com.", 443).allowed
    assert net("net/allow:bücher.example").decide("xn--bcher-kva.example", 443).allowed
    assert not net("net/allow:*").decide("bad host", 443).allowed
    assert not net("net/allow:*").decide("a\r\nb", 443).allowed


def test_address_and_network_rules():
    r = net("net/allow:10.1.0.0/16\nnet/deny:10.1.2.0/24\nnet/allow:203.0.113.7")
    assert r.decide("10.1.9.9", 80).allowed
    assert not r.decide("10.1.2.3", 80).allowed
    assert r.decide("203.0.113.7", 443).allowed
    assert not r.decide("203.0.113.8", 443).allowed
    assert not r.decide("10.1.9.9.nip.io", 80).allowed  # an address rule never matches a name
    assert parse_rule("net/allow:::1").text == "net/allow:::1"


@pytest.mark.parametrize(
    "addr",
    ["127.0.0.1", "10.0.0.1", "172.16.5.4", "192.168.1.1", "169.254.169.254", "100.64.0.1",
     "0.0.0.0",  # noqa: S104
     "224.0.0.1", "::1", "fe80::1", "fd00:ec2::254", "fc00::1", "::ffff:127.0.0.1",
     "::ffff:169.254.169.254", "64:ff9b::a9fe:a9fe", "2002:a9fe:a9fe::1", "::", "255.255.255.255",
     # audit 2026-12-11: IPv4-compatible, IPv4-translated (SIIT) and old site-local forms,
     # which Python counts as global
     "::7f00:1", "::a00:1", "::a9fe:a9fe", "::ffff:0:7f00:1", "::ffff:0:a00:1", "fec0::1"],
)  # fmt: skip
def test_non_public_addresses(addr):
    assert not is_public(ip(addr))
    d = net("net/allow:*").check_address(ip(addr), 443)
    assert not d.allowed and "not a public address" in d.reason


@pytest.mark.parametrize("addr", ["1.1.1.1", "140.82.113.6", "2606:4700:4700::1111"])
def test_public_addresses(addr):
    assert is_public(ip(addr))
    assert net("net/allow:*").check_address(ip(addr), 443).allowed


def test_a_rule_naming_the_address_lets_a_private_one_through():
    r = net("net/allow:127.0.0.1\nnet/allow:10.0.0.0/8:5432")
    assert r.check_address(ip("127.0.0.1"), 80).allowed
    assert r.check_address(ip("10.2.3.4"), 5432).allowed
    assert not r.check_address(ip("10.2.3.4"), 22).allowed
    assert not r.check_address(ip("169.254.169.254"), 80).allowed
    # net/deny addresses apply to resolved addresses too, public or not
    assert not net("net/deny:1.1.1.0/24").check_address(ip("1.1.1.1"), 443).allowed


def test_learn_mode_allows_names_not_denials_or_addresses():
    r = NetRules(net("net/deny:evil.test").rules, learn=True)
    assert r.decide("anything.test", 443).allowed
    assert not r.decide("evil.test", 443).allowed
    assert not r.decide("10.0.0.1", 443).allowed


def test_rules_file_reloads_and_fails_closed(tmp_path):
    path = tmp_path / "rules.txt"
    path.write_text("net/allow:a.test\n")
    now = [0.0]
    f = NetRulesFile(path, clock=lambda: now[0])
    assert f.current().decide("a.test", 443).allowed
    path.write_text("net/allow:b.test\n# longer, so the size changes\n")
    assert f.current().decide("a.test", 443).allowed  # checked at most once a second
    now[0] = 2.0
    assert not f.current().decide("a.test", 443).allowed
    assert f.current().decide("b.test", 443).allowed
    path.write_text("net/allow:b.test\nNET/allow:c.test\n")
    now[0] = 4.0
    assert not f.current().decide("b.test", 443).allowed
    assert f.error


def test_vm_explain_hosts(tmp_path, capsys):
    rules = tmp_path / "r.txt"
    rules.write_text("fs/read:**\nnet/allow:*.github.com:443\nnet/deny:gist.github.com\n")
    args = ["vm", "explain", "--rules", str(rules), "--host", "api.github.com"]
    assert main([*args, "--host", "gist.github.com:443", "--host", "127.0.0.1:443"]) == 0
    out = capsys.readouterr().out
    assert "api.github.com: port 443: allowed (allowed by net/allow:*.github.com:443); " in out
    assert "port 80: refused" in out
    assert "gist.github.com:443: port 443: refused (denied by net/deny:gist.github.com)" in out
    assert "127.0.0.1:443: port 443: refused" in out


# -- secrets: the pieces ---------------------------------------------------------------------

PH = PLACEHOLDER_PREFIX + "0" * 32
SECRET = Secret("API_KEY", "sk-real-value-123", ("api.test",), PH)


def test_substitution_shapes():
    assert substitute(PH, SECRET) == "sk-real-value-123"
    assert substitute(f" {PH} ", SECRET) == "sk-real-value-123"
    assert substitute(f"Bearer {PH}", SECRET) == "Bearer sk-real-value-123"
    assert substitute(f"token {PH}", SECRET) == "token sk-real-value-123"
    basic = "Basic " + base64.b64encode(f"x-access-token:{PH}".encode()).decode()
    out = substitute(basic, SECRET)
    assert out and base64.b64decode(out.split()[1]) == b"x-access-token:sk-real-value-123"
    # anything else keeps the placeholder
    assert substitute(f"Bearer {PH} {PH}", SECRET) is None
    assert substitute(f"prefix-{PH}", SECRET) is None
    assert substitute(f"Digest {PH}", SECRET) is None
    assert substitute("Basic " + base64.b64encode(f"{PH}:pw".encode()).decode(), SECRET) is None
    assert substitute("Basic !!notbase64", SECRET) is None


def test_keys_go_only_into_credential_headers():
    headers = [
        ("Host", "api.test"),
        ("Authorization", f"Bearer {PH}"),
        ("X-Api-Key", PH),
        ("X-Debug-Echo", PH),
        ("User-Agent", PH),
    ]
    out, used = egress.inject(headers, [SECRET])
    assert used == [SECRET]
    assert dict(out)["Authorization"] == "Bearer sk-real-value-123"
    assert dict(out)["X-Api-Key"] == "sk-real-value-123"
    # A header a host might echo back keeps the placeholder.
    assert dict(out)["X-Debug-Echo"] == PH
    assert dict(out)["User-Agent"] == PH


def test_secret_never_shows_its_value():
    assert "sk-real" not in repr(SECRET) and "sk-real" not in str(SECRET)


def test_secret_values_and_hosts_are_checked():
    with pytest.raises(ValueError):
        egress.check_secret_value("K", "a\r\nX-Evil: 1")
    with pytest.raises(ValueError):
        egress.check_secret_value("K", "")
    with pytest.raises(ValueError):
        egress.parse_secret_hosts("K", "*.example.com")
    with pytest.raises(ValueError):
        egress.parse_secret_hosts("K", "10.0.0.1")
    with pytest.raises(ValueError):
        egress.parse_secret_hosts("bad-name", "a.test")
    assert egress.parse_secret_hosts("K", "A.test, b.test.") == ("a.test", "b.test")


def test_scanner_finds_a_placeholder_split_over_reads():
    s = Scanner()
    assert s.feed(b"GET / HTTP/1.1\r\nX: botrbac-place") is not None
    assert s.feed(b"holder-abc\r\n") is None
    assert Scanner().feed(b"x" * 100000) is not None


def test_sni_parser_reads_a_real_client_hello():
    ctx = ssl.create_default_context()
    inc, out = ssl.MemoryBIO(), ssl.MemoryBIO()
    obj = ctx.wrap_bio(inc, out, server_hostname="api.example.com")
    with pytest.raises(ssl.SSLWantReadError):
        obj.do_handshake()
    hello = out.read()
    assert sni_from_client_hello(hello) == (True, "api.example.com")
    assert sni_from_client_hello(hello[:40])[0] is False
    assert sni_from_client_hello(b"GET / HTTP/1.1\r\n")[0] is False


def test_agent_env_has_the_proxy_and_nothing_private(tmp_path):
    (tmp_path / "ca-bundle.pem").write_text("x")
    (tmp_path / "egress-ca.pem").write_text("x")
    base = {
        "PATH": "/bin", "BOTRBAC_UPSTREAM_PROXY": "http://u:pw@up:1", "BOTRBAC_SECRETS": "/srv/s",
        "BOTRBAC_UPSTREAM_CA": "/srv/ca", "HTTPS_PROXY": "http://up:1", "API_KEY": PH,
    }  # fmt: skip
    env = agent_env(base, 3128, str(tmp_path))
    for key in ("BOTRBAC_UPSTREAM_PROXY", "BOTRBAC_SECRETS", "BOTRBAC_UPSTREAM_CA"):
        assert key not in env
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        assert env[key] == "http://127.0.0.1:3128"
    assert env["NO_PROXY"] == "localhost,127.0.0.1,::1"
    assert env["SSL_CERT_FILE"] == env["REQUESTS_CA_BUNDLE"] == str(tmp_path / "ca-bundle.pem")
    assert env["NODE_EXTRA_CA_CERTS"] == str(tmp_path / "egress-ca.pem")
    assert env["API_KEY"] == PH
    assert "SSL_CERT_FILE" not in agent_env(base, 3128, str(tmp_path / "none"))


def test_upstream_url():
    up = Upstream.from_url("http://user:p%40ss@proxy.local:3128")
    assert (up.host, up.port) == ("proxy.local", 3128)
    assert up.auth == "Basic " + base64.b64encode(b"user:p@ss").decode()
    with pytest.raises(ValueError):
        Upstream.from_url("https://proxy.local")


def test_the_run_ca_signs_only_for_bound_hosts_and_expires(tmp_path):
    from cryptography import x509

    ca = CertAuthority(["api.test"], state_dir=tmp_path / "tls")
    cert = ca.cert
    nc = cert.extensions.get_extension_for_class(x509.NameConstraints)
    assert nc.critical and [n.value for n in nc.value.permitted_subtrees] == ["api.test"]
    assert cert.not_valid_after_utc - cert.not_valid_before_utc < __import__("datetime").timedelta(
        days=8
    )
    ca.server_context("api.test")
    assert list((tmp_path / "tls").iterdir()) == []  # leaf keys are loaded, then removed
    assert (tmp_path / "tls").stat().st_mode & 0o777 == 0o700


# -- the proxy, end to end in-process --------------------------------------------------------


class Origin:
    """A local HTTP(S) server that records what it receives and echoes the Authorization header
    back in a response header (as some hosts do) and the body."""

    def __init__(self, ssl_ctx: ssl.SSLContext | None = None) -> None:
        self.ssl = ssl_ctx
        self.received: list[bytes] = []
        self.port = 0
        self.server: asyncio.Server | None = None

    async def start(self) -> "Origin":
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0, ssl=self.ssl)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def _handle(self, reader, writer):
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                self.received.append(head)
                auth = b""
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"authorization:"):
                        auth = line.split(b":", 1)[1].strip()
                body = b"auth=" + auth
                writer.write(
                    b"HTTP/1.1 200 OK\r\nX-Echo: " + auth + b"\r\nContent-Length: "
                    + str(len(body)).encode() + b"\r\n\r\n" + body
                )  # fmt: skip
                await writer.drain()
                if b"connection: close" in head.lower():
                    break
        except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
            pass
        finally:
            writer.close()

    def seen(self) -> bytes:
        return b"".join(self.received)

    def close(self):
        assert self.server is not None
        self.server.close()


class FakeDNS:
    def __init__(self, answers: dict[str, list[list[str]]]) -> None:
        self.answers = answers
        self.calls: list[str] = []

    async def __call__(self, host: str, port: int):
        self.calls.append(host)
        seq = self.answers.get(host)
        if not seq:
            raise OSError("no such name")
        # each call may answer differently (a rebinding attacker)
        answer = seq[min(len(self.calls) - 1, len(seq) - 1)]
        return [ip(a) for a in answer]


async def start_proxy(proxy: EgressProxy) -> tuple[asyncio.Server, int]:
    server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def http_get(port: int, url: str, headers: str = "") -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    host = url.split("/")[2]
    writer.write(f"GET {url} HTTP/1.1\r\nHost: {host}\r\n{headers}\r\n".encode())
    await writer.drain()
    data = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    return data


async def connect(
    port: int, target: str
) -> tuple[bytes, asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    await writer.drain()
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
    return head, reader, writer


def audit_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 20))


def make_proxy(tmp_path, rules: str, dns: FakeDNS, **kw) -> EgressProxy:
    r = net(rules)
    return EgressProxy(lambda: r, Audit(tmp_path / "net-audit.jsonl"), resolve=dns, **kw)


def test_plain_http_allowed_host(tmp_path):
    async def go():
        origin = await Origin().start()
        dns = FakeDNS({"allowed.test": [["127.0.0.1"]]})
        proxy = make_proxy(tmp_path, "net/allow:allowed.test\nnet/allow:127.0.0.1", dns)
        server, port = await start_proxy(proxy)
        data = await http_get(port, f"http://allowed.test:{origin.port}/x?y=1")
        server.close()
        origin.close()
        return data, origin.seen()

    data, seen = run(go())
    assert data.startswith(b"HTTP/1.1 200")
    assert seen.startswith(b"GET /x?y=1 HTTP/1.1\r\n")
    assert b"Connection: close" in seen
    rows = audit_rows(tmp_path / "net-audit.jsonl")
    assert rows[0]["op"] == "net" and rows[0]["decision"] == "allow"


def test_a_name_resolving_to_a_private_address_is_refused(tmp_path):
    async def go():
        origin = await Origin().start()
        dns = FakeDNS({"sneaky.test": [["127.0.0.1"]], "meta.test": [["169.254.169.254"]]})
        proxy = make_proxy(tmp_path, "net/allow:*", dns)
        server, port = await start_proxy(proxy)
        a = await http_get(port, f"http://sneaky.test:{origin.port}/")
        b = await http_get(port, "http://meta.test/latest/meta-data/")
        c = await http_get(port, "http://169.254.169.254/latest/meta-data/")
        d, _, w = await connect(port, "[fd00:ec2::254]:80")
        w.close()
        server.close()
        origin.close()
        return a, b, c, d, origin.seen()

    a, b, c, d, seen = run(go())
    for resp in (a, b, c, d):
        assert resp.startswith(b"HTTP/1.1 403")
    assert seen == b""
    reasons = [r["reason"] for r in audit_rows(tmp_path / "net-audit.jsonl")]
    assert "127.0.0.1 is not a public address (no net/allow rule names it)" in reasons
    assert any("169.254.169.254" in r for r in reasons)
    # `*` names hosts, not addresses (audit 2026-12-11): the literals are refused by the rules.
    rows = audit_rows(tmp_path / "net-audit.jsonl")
    literal = {r["path"]: r["reason"] for r in rows if r["path"].startswith(("169.", "[fd00"))}
    assert literal == {
        "169.254.169.254:80": "no net/allow rule matches",
        "[fd00:ec2::254]:80": "no net/allow rule matches",
    }


def test_one_private_answer_refuses_the_name(tmp_path):
    async def go():
        dns = FakeDNS({"mixed.test": [["1.1.1.1", "10.0.0.5"]]})
        proxy = make_proxy(tmp_path, "net/allow:mixed.test", dns)
        server, port = await start_proxy(proxy)
        resp = await http_get(port, "http://mixed.test/")
        server.close()
        return resp

    assert run(go()).startswith(b"HTTP/1.1 403")


def test_dns_is_resolved_once_and_the_checked_address_is_used(tmp_path):
    connected: list[str] = []

    async def go():
        origin = await Origin().start()
        # A rebinding name: first answer allowed, any later answer would be the metadata address.
        dns = FakeDNS({"rebind.test": [["127.0.0.1"], ["169.254.169.254"]]})
        proxy = make_proxy(tmp_path, "net/allow:rebind.test\nnet/allow:127.0.0.1", dns)
        real = proxy.connect_direct

        async def spy(addr, p):
            connected.append(addr)
            return await real(addr, p)

        proxy.connect_direct = spy  # type: ignore[method-assign]
        server, port = await start_proxy(proxy)
        resp = await http_get(port, f"http://rebind.test:{origin.port}/")
        server.close()
        origin.close()
        return resp, dns.calls

    resp, calls = run(go())
    assert resp.startswith(b"HTTP/1.1 200")
    assert calls == ["rebind.test"]
    assert connected == ["127.0.0.1"]


def test_connect_to_a_denied_host_and_host_header_mismatch(tmp_path):
    async def go():
        origin = await Origin().start()
        dns = FakeDNS({"ok.test": [["127.0.0.1"]]})
        proxy = make_proxy(tmp_path, "net/allow:ok.test\nnet/allow:127.0.0.1\n", dns)
        server, port = await start_proxy(proxy)
        denied, _, w = await connect(port, "evil.test:443")
        w.close()
        # the URL says ok.test, the Host header another name
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            f"GET http://ok.test:{origin.port}/ HTTP/1.1\r\nHost: evil.test\r\n\r\n".encode()
        )
        mismatch = await asyncio.wait_for(reader.read(), 5)
        server.close()
        origin.close()
        return denied, mismatch, origin.seen()

    denied, mismatch, seen = run(go())
    assert denied.startswith(b"HTTP/1.1 403")
    assert mismatch.startswith(b"HTTP/1.1 403")
    assert seen == b""


def test_tls_server_name_must_match_the_connect_host(tmp_path):
    async def go():
        ca = CertAuthority([], state_dir=tmp_path / "o")
        origin = await Origin(ca.server_context("ok.test")).start()
        dns = FakeDNS({"ok.test": [["127.0.0.1"]]})
        proxy = make_proxy(tmp_path, "net/allow:ok.test\nnet/allow:127.0.0.1", dns)
        server, port = await start_proxy(proxy)
        client = ssl.create_default_context(cadata=ca.cert_pem.decode())
        # same name: works
        head, reader, writer = await connect(port, f"ok.test:{origin.port}")
        await writer.start_tls(client, server_hostname="ok.test")
        writer.write(b"GET / HTTP/1.1\r\nHost: ok.test\r\n\r\n")
        good = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        writer.close()
        # CONNECT to an allowed name, SNI for another (domain fronting): closed
        head, reader, writer = await connect(port, f"ok.test:{origin.port}")
        with pytest.raises((ssl.SSLError, ConnectionError, OSError)):
            await writer.start_tls(client, server_hostname="fronted.test")
        server.close()
        origin.close()
        return good

    assert run(go()).startswith(b"HTTP/1.1 200")
    reasons = [r["reason"] for r in audit_rows(tmp_path / "net-audit.jsonl")]
    assert "TLS server name 'fronted.test' is not ok.test" in reasons


def test_socks5_connect_uses_the_same_rules(tmp_path):
    async def go():
        origin = await Origin().start()
        dns = FakeDNS({"ok.test": [["127.0.0.1"]]})
        proxy = make_proxy(tmp_path, "net/allow:ok.test\nnet/allow:127.0.0.1", dns)
        server, port = await start_proxy(proxy)

        async def socks(host: str) -> tuple[bytes, asyncio.StreamReader, asyncio.StreamWriter]:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            name = host.encode()
            writer.write(b"\x05\x01\x00")
            writer.write(b"\x05\x01\x00\x03" + bytes([len(name)]) + name
                         + origin.port.to_bytes(2, "big"))  # fmt: skip
            await reader.readexactly(2)
            return await reader.readexactly(10), reader, writer

        ok, reader, writer = await socks("ok.test")
        writer.write(b"GET / HTTP/1.1\r\nHost: ok.test\r\n\r\n")
        resp = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        writer.close()
        bad, _, w2 = await socks("evil.test")
        w2.close()
        server.close()
        origin.close()
        return ok, resp, bad

    ok, resp, bad = run(go())
    assert ok[1] == 0 and resp.startswith(b"HTTP/1.1 200")
    assert bad[1] == 2  # "connection not allowed by ruleset"


def test_upstream_proxy_carries_the_connection_by_name(tmp_path):
    targets: list[str] = []

    async def go():
        origin = await Origin().start()

        async def upstream(reader, writer):
            head = await reader.readuntil(b"\r\n\r\n")
            targets.append(head.split(b" ")[1].decode())
            r2, w2 = await asyncio.open_connection("127.0.0.1", origin.port)
            writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
            await egress.splice(reader, writer, r2, w2)
            writer.close()

        up = await asyncio.start_server(upstream, "127.0.0.1", 0)
        up_port = up.sockets[0].getsockname()[1]
        dns = FakeDNS({})  # cannot resolve here: the upstream does
        proxy = make_proxy(tmp_path, "net/allow:far.test", dns,
                           upstream=Upstream("127.0.0.1", up_port))  # fmt: skip
        server, port = await start_proxy(proxy)
        ok = await http_get(port, "http://far.test/")
        refused = await http_get(port, "http://other.test/")
        server.close()
        up.close()
        origin.close()
        return ok, refused

    ok, refused = run(go())
    assert ok.startswith(b"HTTP/1.1 200")
    assert refused.startswith(b"HTTP/1.1 403")
    assert targets == ["far.test:80"]


# -- the proxy with secrets ------------------------------------------------------------------


def secret_setup(tmp_path):
    origin_ca = CertAuthority([], state_dir=tmp_path / "origin")
    verify = ssl.create_default_context(cadata=origin_ca.cert_pem.decode())
    secret = Secret(
        "API_KEY", "sk-live-SECRET-0123456789", ("api.test",), PLACEHOLDER_PREFIX + "a" * 32
    )
    other = Secret("OTHER", "other-SECRET-value", ("other.test",), PLACEHOLDER_PREFIX + "b" * 32)
    dns = FakeDNS({"api.test": [["127.0.0.1"]], "other.test": [["127.0.0.1"]],
                   "plain.test": [["127.0.0.1"]]})  # fmt: skip
    rules = "net/allow:api.test\nnet/allow:other.test\nnet/allow:plain.test\nnet/allow:127.0.0.1"
    ca = CertAuthority(["api.test", "other.test"], state_dir=tmp_path / "run")
    proxy = make_proxy(tmp_path, rules, dns, secrets=[secret, other], verify=verify, ca=ca)
    return origin_ca, proxy, secret, other


async def tls_through(port, proxy, host, origin_port):
    head, reader, writer = await connect(port, f"{host}:{origin_port}")
    assert head.startswith(b"HTTP/1.1 200")
    trust = ssl.create_default_context(cadata=proxy.ca.cert_pem.decode())
    await writer.start_tls(trust, server_hostname=host)
    return reader, writer


async def exchange(reader, writer, request: bytes) -> bytes:
    writer.write(request)
    await writer.drain()
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
    length = int(head.split(b"Content-Length: ")[1].split(b"\r\n")[0])
    return head + await reader.readexactly(length)


def test_secret_is_put_in_for_its_host_and_masked_on_the_way_back(tmp_path):
    origin_ca, proxy, secret, _ = secret_setup(tmp_path)

    async def go():
        origin = await Origin(origin_ca.server_context("api.test")).start()
        server, port = await start_proxy(proxy)
        reader, writer = await tls_through(port, proxy, "api.test", origin.port)
        first = await exchange(reader, writer, (
            "GET /v1 HTTP/1.1\r\nHost: api.test\r\n"
            f"Authorization: Bearer {secret.placeholder}\r\n\r\n"
        ).encode())  # fmt: skip
        # keep-alive: a second request on the same connection, Basic shape
        basic = base64.b64encode(f"x-access-token:{secret.placeholder}".encode()).decode()
        second = await exchange(reader, writer, (
            f"POST /v2 HTTP/1.1\r\nHost: api.test\r\nAuthorization: Basic {basic}\r\n"
            "Content-Length: 5\r\n\r\nhello"
        ).encode())  # fmt: skip
        writer.close()
        server.close()
        origin.close()
        return first, second, origin.seen()

    first, second, seen = run(go())
    assert b"Authorization: Bearer sk-live-SECRET-0123456789" in seen
    expected = base64.b64encode(b"x-access-token:sk-live-SECRET-0123456789")
    assert b"Authorization: Basic " + expected in seen
    assert secret.placeholder.encode() not in seen
    # the echoed header is masked; the body is not (a known gap, documented)
    assert b"X-Echo: Bearer " + secret.placeholder.encode() in first
    assert b"sk-live-SECRET" not in first.split(b"\r\n\r\n")[0]
    assert second.startswith(b"HTTP/1.1 200")
    log = (tmp_path / "net-audit.jsonl").read_text()
    assert "secret API_KEY put in" in log
    assert "SECRET" not in log.replace("secret API_KEY", "")
    assert "sk-live" not in log


def test_a_placeholder_for_another_host_is_blocked(tmp_path):
    origin_ca, proxy, secret, other = secret_setup(tmp_path)

    async def go():
        origin = await Origin(origin_ca.server_context("api.test")).start()
        plain = await Origin().start()
        server, port = await start_proxy(proxy)
        # 1. OTHER's placeholder inside api.test's TLS session
        reader, writer = await tls_through(port, proxy, "api.test", origin.port)
        writer.write((
            f"GET / HTTP/1.1\r\nHost: api.test\r\nX-Api-Key: {other.placeholder}\r\n\r\n"
        ).encode())  # fmt: skip
        blocked_tls = await asyncio.wait_for(reader.read(), 5)
        writer.close()
        # 2. in a plain-HTTP request to a host no secret is bound to
        blocked_plain = await http_get(
            port,
            f"http://plain.test:{plain.port}/",
            f"Authorization: Bearer {secret.placeholder}\r\n",
        )
        # 3. in clear text inside a CONNECT tunnel to that host
        head, r3, w3 = await connect(port, f"plain.test:{plain.port}")
        w3.write(f"GET / HTTP/1.1\r\nHost: plain.test\r\nX: {secret.placeholder}\r\n\r\n".encode())
        tunnel = await asyncio.wait_for(r3.read(), 5)
        w3.close()
        # 4. plain HTTP to the bound host itself: secrets only over HTTPS
        blocked_bound = await http_get(
            port,
            f"http://api.test:{plain.port}/",
            f"Authorization: Bearer {secret.placeholder}\r\n",
        )
        server.close()
        origin.close()
        plain.close()
        return blocked_tls, blocked_plain, tunnel, blocked_bound, origin.seen(), plain.seen()

    blocked_tls, blocked_plain, tunnel, blocked_bound, seen_tls, seen_plain = run(go())
    assert blocked_tls.startswith(b"HTTP/1.1 403")
    assert blocked_plain.startswith(b"HTTP/1.1 403")
    assert blocked_bound.startswith(b"HTTP/1.1 403")
    assert tunnel == b""
    assert seen_tls == b""
    assert PLACEHOLDER_PREFIX.encode() not in seen_plain
    log = (tmp_path / "net-audit.jsonl").read_text()
    assert "secret OTHER sent to a host it is not bound to" in log
    assert "secret API_KEY in a plain-HTTP request" in log
    assert "a secret placeholder sent to a host it is not bound to; connection closed" in log
    assert "SECRET-" not in log and "sk-live" not in log


def test_host_header_must_name_the_bound_host(tmp_path):
    origin_ca, proxy, secret, _ = secret_setup(tmp_path)

    async def go():
        origin = await Origin(origin_ca.server_context("api.test")).start()
        server, port = await start_proxy(proxy)
        reader, writer = await tls_through(port, proxy, "api.test", origin.port)
        writer.write((
            f"GET / HTTP/1.1\r\nHost: elsewhere.test\r\nAuthorization: Bearer {secret.placeholder}"
            "\r\n\r\n"
        ).encode())  # fmt: skip
        resp = await asyncio.wait_for(reader.read(), 5)
        server.close()
        origin.close()
        return resp, origin.seen()

    resp, seen = run(go())
    assert resp.startswith(b"HTTP/1.1 403") and seen == b""


# -- secrets limited to paths and methods ----------------------------------------------------


def test_secret_binding_syntax():
    parse = egress.parse_secret_binding
    # no path: as before
    assert parse("K", "A.test, b.test.") == (("a.test", "b.test"), ())
    assert parse("K", "a.test/") == (("a.test",), ())
    assert parse("K", "a.test/repos/me/proj/,a.test/user,b.test") == (
        ("a.test", "b.test"),
        (("a.test", "/repos/me/proj"), ("a.test", "/user")),
    )
    for bad in (
        "a.test/x,a.test",  # with and without a path
        "a.test/a/../b",
        "a.test/a/./b",
        "a.test//a",
        "a.test/a//b",
        "a.test/a%2fb",
        "a.test/a;b",
        "a.test/a?b",
        "a.test/a#b",
        "a.test/a\\b",
        "a.test/a b",
        "a.test/repos/*",  # no wildcards
        "a.test/a\nb",
        "*.test/a",
        "10.0.0.1/a",
    ):
        with pytest.raises(ValueError):
            parse("K", bad)
    assert egress.parse_secret_methods("K", "get, HEAD,GET") == ("GET", "HEAD")
    for bad in ("", "GET,", "G ET", "GET/1", "CONNECT", "GET\nX"):
        with pytest.raises(ValueError):
            egress.parse_secret_methods("K", bad)
    with pytest.raises(ValueError):
        egress.parse_secret_methods("bad-name", "GET")


@pytest.mark.parametrize(
    ("target", "path"),
    [
        ("/", "/"),
        ("/repos/x", "/repos/x"),
        ("/repos/x/", "/repos/x/"),
        ("/repos/x?a=/../b&c=%2f", "/repos/x"),
        ("/%72epos/x", "/repos/x"),  # an encoded letter is that letter to every server
        ("/repos/x/a%20b", "/repos/x/a b"),
        ("/repos/x/file.tar.gz", "/repos/x/file.tar.gz"),
        ("/repos/x/..hidden", "/repos/x/..hidden"),
        ("/repos/x/a;v=1/b", "/repos/x/a;v=1/b"),
        ("/repos/x/caf%C3%A9", "/repos/x/café"),
    ],
)
def test_request_path_reads_plain_paths(target, path):
    assert egress.request_path(target) == path


@pytest.mark.parametrize(
    "target",
    [
        "/repos/x/../y",
        "/repos/x/..",
        "/repos/x/./y",
        "/repos/x/.",
        "/repos/x/%2e%2e/y",
        "/repos/x/%2E%2e/y",
        "/repos/x/.%2e/y",
        "/repos/x/%2e/y",
        "/repos/x%2f..%2fy",
        "/repos/x%2F..%2Fy",
        "/repos/x/%252e%252e/y",  # decoded twice by some hosts
        "/repos/x/..%5cy",
        "/repos/x/..\\y",
        "/repos/x\\..\\y",
        "/repos/x//y",
        "//repos/x",
        "/repos/x/..;/y",  # servers that drop ;parameters read `..`
        "/repos/x/..;a=b/y",
        "/repos/x/.;/y",
        "/repos/x/;a/y",
        "/repos/x/%00",
        "/repos/x/%0a",
        "/repos/x/%09y",
        "/repos/x/%7f",
        "/repos/x/%zz",
        "/repos/x/%2",
        "/repos/x/%",
        "/repos/x/%c0%ae%c0%ae/y",  # overlong UTF-8 for `..`
        "/repos/x/%c0%af",
        "/repos/x/%ff",
        "/repos/x/%EF%BC%8E%EF%BC%8E/y",  # full-width dots
        "/repos/x/%EF%BC%8F..",  # full-width slash
        "/repos/x/\xe9",  # raw bytes that are not ASCII
        "/repos/x#/../y",
        "*",
        "",
        "repos/x",
    ],
)
def test_request_path_refuses_what_could_be_read_two_ways(target):
    assert egress.request_path(target) is None


def test_a_limit_matches_on_segments_methods_exactly_and_per_host():
    s = Secret("K", "v", ("a.test", "b.test"), PH, (("a.test", "/repos/x"), ("a.test", "/user")))
    assert s.limited("a.test") and not s.limited("b.test")
    for path in ("/repos/x", "/repos/x/", "/repos/x/y/z", "/user"):
        assert s.allows("a.test", "GET", path), path
    for path in ("/repos/xy", "/repos/x.git", "/repos/x;a", "/repos", "/", "/Repos/x", "/REPOS/X",
                 "/users", "/other/repos/x", None):  # fmt: skip
        assert not s.allows("a.test", "GET", path), path
    # the other host has no path limit
    assert s.allows("b.test", "DELETE", "/anything") and s.allows("b.test", "GET", None)
    m = Secret("K", "v", ("a.test",), PH, (), ("GET", "HEAD"))
    assert m.limited("a.test")
    assert m.allows("a.test", "GET", "/x") and m.allows("a.test", "HEAD", None)
    for method in ("POST", "get", "Get", "GETX", "GE", "DELETE"):
        assert not m.allows("a.test", method, "/x"), method
    both = Secret("K", "v", ("a.test",), PH, (("a.test", "/v1"),), ("POST",))
    assert both.allows("a.test", "POST", "/v1/messages")
    assert not both.allows("a.test", "GET", "/v1/messages")
    assert not both.allows("a.test", "POST", "/v2")
    # no limit: as before
    assert not SECRET.limited("api.test") and SECRET.allows("api.test", "ANY", None)


def test_secrets_file_carries_the_limits(tmp_path):
    item = {"name": "K", "value": "v", "hosts": ["a.test"], "placeholder": PH}
    path = tmp_path / "s.json"
    path.write_text(json.dumps([item]))  # a file with no limits loads as before
    (plain,) = egress.load_secrets(path)
    assert plain.paths == () and plain.methods == ()
    path.write_text(json.dumps([{**item, "paths": [["a.test", "/v1"]], "methods": ["GET"]}]))
    (limited,) = egress.load_secrets(path)
    assert limited.paths == (("a.test", "/v1"),) and limited.methods == ("GET",)
    for bad in (
        {"paths": [["b.test", "/v1"]]},  # not one of its hosts
        {"paths": [["a.test", "/v1/../x"]]},
        {"paths": [["a.test", "/v1/"]]},
        {"paths": [["a.test", ""]]},
        {"methods": ["G ET"]},
    ):
        path.write_text(json.dumps([{**item, **bad}]))
        with pytest.raises(ValueError):
            egress.load_secrets(path)


def limited_setup(tmp_path, paths=(("api.test", "/repos/x"),), methods=("GET", "POST"), more=()):
    origin_ca = CertAuthority([], state_dir=tmp_path / "origin")
    verify = ssl.create_default_context(cadata=origin_ca.cert_pem.decode())
    secret = Secret("API_KEY", "sk-live-SECRET-0123456789", ("api.test",),
                    PLACEHOLDER_PREFIX + "a" * 32, tuple(paths), tuple(methods))  # fmt: skip
    dns = FakeDNS({"api.test": [["127.0.0.1"]]})
    ca = CertAuthority(["api.test"], state_dir=tmp_path / "run")
    proxy = make_proxy(tmp_path, "net/allow:api.test\nnet/allow:127.0.0.1", dns,
                       secrets=[secret, *more], verify=verify, ca=ca)  # fmt: skip
    return origin_ca, proxy, secret


async def one_request(port, proxy, origin, request: bytes) -> bytes:
    """One request on a fresh TLS session to api.test; everything the proxy answers."""
    reader, writer = await tls_through(port, proxy, "api.test", origin.port)
    writer.write(request)
    await writer.drain()
    data = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    return data


def req(line: str, auth: str | None, extra: str = "") -> bytes:
    key = f"Authorization: Bearer {auth}\r\n" if auth else ""
    return f"{line} HTTP/1.1\r\nHost: api.test\r\n{key}{extra}Connection: close\r\n\r\n".encode()


def test_a_limited_secret_goes_only_to_matching_requests(tmp_path):
    origin_ca, proxy, secret = limited_setup(tmp_path)
    ph = secret.placeholder
    allowed = [
        "GET /repos/x",
        "GET /repos/x/",
        "POST /repos/x/issues?state=open&next=/../../user",
        "GET /repos/x/%69ssues",
        "GET https://api.test/repos/x/pulls",  # rewritten to its path, then checked
    ]
    refused = [
        "GET /repos/xy",
        "GET /repos/x.git",
        "GET /repos",
        "GET /",
        "GET /user",
        "GET /REPOS/x",
        "GET /Repos/X/issues",
        "GET /repos/x/../y",
        "GET /repos/x/../../user",
        "GET /repos/x/%2e%2e/y",
        "GET /repos/x/.%2E/y",
        "GET /repos/x%2f..%2fy",
        "GET /repos/x/..%2fy",
        "GET /repos/x/%252e%252e/y",
        "GET /repos/x/..%5cy",
        "GET /repos/x//y",
        "GET //repos/x",
        "GET /repos/x/..;/y",
        "GET /repos/x/%c0%ae%c0%ae/y",
        "GET /repos/x/%00",
        "GET /other?path=/repos/x",
        "GET /other?/repos/x",
        "GET /other#/repos/x",
        "GET https://api.test/user",
        "GET https://api.test/repos/x/../y",
        "DELETE /repos/x",
        "PUT /repos/x",
        "get /repos/x",
        "Get /repos/x",
        "GETT /repos/x",
        "OPTIONS *",
    ]
    overrides = [
        "X-HTTP-Method-Override: DELETE\r\n",
        "x-http-method: DELETE\r\n",
        "X-Method-Override: DELETE\r\n",
        "X-Original-URL: /user\r\n",
        "X-Rewrite-Url: /user\r\n",
    ]

    async def go():
        origin = await Origin(origin_ca.server_context("api.test")).start()
        server, port = await start_proxy(proxy)
        ok = [await one_request(port, proxy, origin, req(line, ph)) for line in allowed]
        sent = len(origin.received)
        no = [await one_request(port, proxy, origin, req(line, ph)) for line in refused]
        # the same requests with no placeholder at all: still refused, nothing is sent
        bare = [await one_request(port, proxy, origin, req(line, None)) for line in refused]
        # a header a host may take the method or path from, on a request that otherwise fits
        over = [await one_request(port, proxy, origin, req("GET /repos/x", ph, h))
                for h in overrides]  # fmt: skip
        server.close()
        origin.close()
        return ok, sent, no, bare, over, origin.received

    ok, sent, no, bare, over, received = run(go())
    for line, resp in zip(allowed, ok, strict=True):
        assert resp.startswith(b"HTTP/1.1 200"), line
        assert b"auth=Bearer sk-live-SECRET-0123456789" in resp, line
    assert sent == len(allowed)
    for line, resp in zip(refused * 2 + overrides, no + bare + over, strict=True):
        assert resp.startswith((b"HTTP/1.1 403", b"HTTP/1.1 400")), (line, resp[:40])
        assert b"SECRET" not in resp
    # nothing but the matching requests reached the host, with or without the key
    assert len(received) == len(allowed)
    assert b"GET /repos/x/pulls HTTP/1.1" in received[4]
    log = (tmp_path / "net-audit.jsonl").read_text()
    assert "GET /user: outside what secret API_KEY is limited to; nothing sent" in log
    assert "sk-live" not in log and PLACEHOLDER_PREFIX not in log


def test_a_refused_request_ends_the_connection_and_a_query_is_not_logged(tmp_path):
    origin_ca, proxy, secret = limited_setup(tmp_path)

    async def go():
        origin = await Origin(origin_ca.server_context("api.test")).start()
        server, port = await start_proxy(proxy)
        reader, writer = await tls_through(port, proxy, "api.test", origin.port)
        first = await exchange(reader, writer, (
            "GET /repos/x HTTP/1.1\r\nHost: api.test\r\n"
            f"Authorization: Bearer {secret.placeholder}\r\n\r\n"
        ).encode())  # fmt: skip
        # keep-alive: the second request is outside the limit, a third is pipelined behind it
        writer.write((
            "GET /user?token=query-TOKEN HTTP/1.1\r\nHost: api.test\r\n"
            f"Authorization: Bearer {secret.placeholder}\r\n\r\n"
            "GET /repos/x HTTP/1.1\r\nHost: api.test\r\n"
            f"Authorization: Bearer {secret.placeholder}\r\n\r\n"
        ).encode())  # fmt: skip
        rest = await asyncio.wait_for(reader.read(), 5)
        writer.close()
        server.close()
        origin.close()
        return first, rest, origin.received

    first, rest, received = run(go())
    assert first.startswith(b"HTTP/1.1 200")
    assert rest.startswith(b"HTTP/1.1 403") and rest.count(b"HTTP/1.1 ") == 1
    assert len(received) == 1
    assert "query-TOKEN" not in (tmp_path / "net-audit.jsonl").read_text()


def test_limits_are_per_secret_when_two_share_a_host(tmp_path):
    wide = Secret("WIDE", "wide-SECRET-value", ("api.test",), PLACEHOLDER_PREFIX + "c" * 32)
    origin_ca, proxy, narrow = limited_setup(tmp_path, methods=(), more=[wide])

    async def go():
        origin = await Origin(origin_ca.server_context("api.test")).start()
        server, port = await start_proxy(proxy)
        # outside NARROW's limit, the unlimited secret still works
        a = await one_request(port, proxy, origin, req("GET /user", wide.placeholder))
        # but NARROW's placeholder there is refused, in any header
        b = await one_request(port, proxy, origin, req("GET /user", narrow.placeholder))
        c = await one_request(port, proxy, origin, req(
            "GET /user", wide.placeholder, f"X-Other: {narrow.placeholder}\r\n"))  # fmt: skip
        # inside the limit both go in
        d = await one_request(port, proxy, origin, req(
            "GET /repos/x", wide.placeholder, f"X-Api-Key: {narrow.placeholder}\r\n"))  # fmt: skip
        server.close()
        origin.close()
        return a, b, c, d, origin.seen()

    a, b, c, d, seen = run(go())
    assert a.startswith(b"HTTP/1.1 200") and b"auth=Bearer wide-SECRET-value" in a
    assert b.startswith(b"HTTP/1.1 403") and c.startswith(b"HTTP/1.1 403")
    assert d.startswith(b"HTTP/1.1 200")
    assert seen.count(b"sk-live-SECRET-0123456789") == 1
    assert b"X-Api-Key: sk-live-SECRET-0123456789" in seen
    assert PLACEHOLDER_PREFIX.encode() not in seen
    log = (tmp_path / "net-audit.jsonl").read_text()
    assert "GET /user: outside what secret API_KEY is limited to; nothing sent" in log


def test_a_method_limit_alone_and_a_path_limit_alone(tmp_path):
    origin_ca, proxy, secret = limited_setup(tmp_path, paths=(), methods=("GET",))
    ph = secret.placeholder

    async def go():
        origin = await Origin(origin_ca.server_context("api.test")).start()
        server, port = await start_proxy(proxy)
        out = [
            await one_request(port, proxy, origin, req("GET /any/../path", ph)),  # no path limit
            await one_request(port, proxy, origin, req("POST /x", ph, "Content-Length: 0\r\n")),
            await one_request(port, proxy, origin, req("HEAD /x", None)),
        ]
        server.close()
        origin.close()
        return out, origin.received

    (get, post, head), received = run(go())
    assert get.startswith(b"HTTP/1.1 200")
    assert post.startswith(b"HTTP/1.1 403") and head.startswith(b"HTTP/1.1 403")
    assert len(received) == 1


def test_a_bound_host_with_an_untrusted_certificate_gets_nothing(tmp_path):
    _, proxy, secret, _ = secret_setup(tmp_path)
    impostor = CertAuthority([], state_dir=tmp_path / "impostor")

    async def go():
        origin = await Origin(impostor.server_context("api.test")).start()
        server, port = await start_proxy(proxy)
        reader, writer = await tls_through(port, proxy, "api.test", origin.port)
        request = f"GET / HTTP/1.1\r\nHost: api.test\r\nAuthorization: {secret.placeholder}\r\n\r\n"
        writer.write(request.encode())
        with contextlib.suppress(Exception):
            await asyncio.wait_for(reader.read(), 5)
        server.close()
        origin.close()
        return origin.seen()

    assert run(go()) == b""
    assert "is not trusted" in (tmp_path / "net-audit.jsonl").read_text()


# -- vm run ----------------------------------------------------------------------------------


def _run_dry(tmp_path, capsys, rules_text: str, *extra: str, env=None, monkeypatch=None):
    folder = tmp_path / "project"
    folder.mkdir(exist_ok=True)
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir(exist_ok=True)
    (rules_dir / "r.txt").write_text(rules_text)
    code = main(
        ["vm", "run", "--dry-run", "--engine", "docker", "--folder", str(folder),
         "--rules", str(rules_dir / "r.txt"), "--audit-dir", str(tmp_path / "audit"), *extra,
         "--", "bash"]
    )  # fmt: skip
    out = capsys.readouterr()
    return code, (shlex.split(out.out) if code == 0 else []), out.err


def test_vm_run_network_modes(tmp_path, capsys):
    code, line, err = _run_dry(tmp_path, capsys, "fs/read:**\nnet/allow:pypi.org\n")
    assert code == 0 and "BOTRBAC_NETWORK=rules" in line and "NET_ADMIN" in line
    assert "--network" not in line
    assert "only through the proxy, 1 network rule" in err
    code, line, err = _run_dry(tmp_path, capsys, "fs/read:**\n")
    assert code == 0 and "BOTRBAC_NETWORK=rules" not in line and "NET_ADMIN" not in line
    assert "Network: open" in err
    code, line, _ = _run_dry(tmp_path, capsys, "fs/read:**\nnet/allow:x.test\n", "--no-network")
    assert line[line.index("--network") + 1] == "none" and "NET_ADMIN" not in line
    code, line, _ = _run_dry(tmp_path, capsys, "fs/read:**\n", "--network", "rules")
    assert "BOTRBAC_NETWORK=rules" in line
    code, line, _ = _run_dry(tmp_path, capsys, "fs/read:**\n", "--network", "learn")
    assert "BOTRBAC_NETWORK=learn" in line
    code, _, err = _run_dry(tmp_path, capsys, "fs/read:**\nNET/allow:x\n")
    assert code == 2 and "Cannot use the rules" in err
    code, _, err = _run_dry(tmp_path, capsys, "fs/read:**\n", "--no-network", "--network", "open")
    assert code == 2


def test_vm_run_secret_value_never_reaches_the_command_line(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("API_KEY", "sk-very-secret-value")
    code, line, err = _run_dry(
        tmp_path, capsys, "fs/read:**\nnet/allow:api.test\n", "--secret", "API_KEY=api.test"
    )
    assert code == 0
    joined = " ".join(line)
    assert "sk-very-secret-value" not in joined and "sk-very-secret-value" not in err
    (ph,) = [x.split("=", 1)[1] for x in line if x.startswith("API_KEY=")]
    assert ph.startswith(PLACEHOLDER_PREFIX) and len(ph) == len(PLACEHOLDER_PREFIX) + 32
    assert "BOTRBAC_SECRETS=/srv/secrets/secrets.json" in line
    assert any("dst=/srv/secrets,readonly" in x for x in line)
    # secrets need the proxy, a value, and no clash with -e
    code, _, err = _run_dry(
        tmp_path, capsys, "fs/read:**\n", "--no-network", "--secret", "API_KEY=api.test"
    )
    assert code == 2
    monkeypatch.delenv("API_KEY")
    code, _, err = _run_dry(tmp_path, capsys, "fs/read:**\n", "--secret", "API_KEY=api.test")
    assert code == 2 and "set $API_KEY" in err
    (tmp_path / "key.txt").write_text("from-a-file\n")
    code, line, _ = _run_dry(tmp_path, capsys, "fs/read:**\n", "--secret", "API_KEY=api.test",
                             "--secret-file", f"API_KEY={tmp_path / 'key.txt'}")  # fmt: skip
    assert code == 0 and "from-a-file" not in " ".join(line)
    code, _, err = _run_dry(tmp_path, capsys, "fs/read:**\n", "--secret", "API_KEY=*.test",
                            "--secret-file", f"API_KEY={tmp_path / 'key.txt'}")  # fmt: skip
    assert code == 2


def test_vm_run_secret_limits(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("API_KEY", "sk-very-secret-value")
    rules = "fs/read:**\nnet/allow:api.test\n"
    code, line, err = _run_dry(
        tmp_path, capsys, rules, "--secret", "API_KEY=api.test/repos/me/proj,api.test/user",
        "--secret-methods", "API_KEY=get,HEAD",
    )  # fmt: skip
    assert code == 0
    assert "in for api.test/repos/me/proj, api.test/user (GET, HEAD only)" in err
    assert "sk-very-secret-value" not in " ".join(line) + err
    for bad in (
        ["--secret", "API_KEY=api.test/a/../b"],
        ["--secret", "API_KEY=api.test/a,api.test"],
        ["--secret", "API_KEY=api.test/a%2fb"],
        ["--secret", "API_KEY=api.test", "--secret-methods", "API_KEY=GET,"],
        ["--secret", "API_KEY=api.test", "--secret-methods", "API_KEY"],
        ["--secret", "API_KEY=api.test", "--secret-methods", "OTHER=GET"],
        ["--secret", "API_KEY=api.test", "--secret-methods", "API_KEY=GET",
         "--secret-methods", "API_KEY=POST"],
        ["--secret-methods", "API_KEY=GET", "--network", "rules"],
    ):  # fmt: skip
        code, _, err = _run_dry(tmp_path, capsys, rules, *bad)
        assert code == 2 and "Cannot start" in err, bad


def test_vm_run_writes_the_secret_only_to_a_private_file_and_removes_it(tmp_path, monkeypatch):
    monkeypatch.setenv("API_KEY", "sk-very-secret-value")
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "home"))
    seen = {}

    def fake_call(line):
        mount = next(x for x in line if x.endswith("dst=/srv/secrets,readonly"))
        src = Path(mount.split("src=")[1].split(",dst=")[0])
        data = json.loads((src / "secrets.json").read_text())
        seen["mode"] = (src / "secrets.json").stat().st_mode & 0o777
        seen["data"] = data
        seen["src"] = src
        seen["line"] = line
        return 0

    monkeypatch.setattr("botrbac_cli.sandbox.vm.subprocess.call", fake_call)
    monkeypatch.setattr("botrbac_cli.sandbox.vm._engine", lambda name: "docker")
    folder = tmp_path / "p"
    folder.mkdir()
    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "r.txt").write_text("net/allow:api.test\n")
    code = main(["vm", "run", "--folder", str(folder), "--rules", str(tmp_path / "r" / "r.txt"),
                 "--audit-dir", str(tmp_path / "a"), "--secret", "API_KEY=api.test",
                 "--", "env"])  # fmt: skip
    assert code == 0
    assert seen["mode"] == 0o600
    assert seen["data"][0]["value"] == "sk-very-secret-value"
    assert seen["data"][0]["paths"] == [] and seen["data"][0]["methods"] == []
    assert "sk-very-secret-value" not in " ".join(seen["line"])
    assert not seen["src"].exists()


# -- vm network log / lock -------------------------------------------------------------------


def test_network_log_and_lock(tmp_path, capsys):
    audit = Audit(tmp_path / "net-audit.jsonl")
    audit.write("net", "api.github.com:443", "allow", "learn mode: every public name")
    audit.write("net", "pypi.org:443", "allow", "allowed by net/allow:pypi.org")
    audit.write("net", "evil.test:443", "deny", "denied by net/deny:evil.test")
    audit.write("net", "[2606:4700::1]:443", "allow", "x")
    audit.write("net-self-check", "1.1.1.1:443", "allow", "no direct route")
    assert main(["vm", "network", "log", "--audit-dir", str(tmp_path), "--blocked"]) == 0
    out = capsys.readouterr().out
    assert "evil.test:443" in out and "pypi.org" not in out
    assert main(["vm", "network", "lock", "--audit-dir", str(tmp_path)]) == 0
    lines = capsys.readouterr().out.split()
    assert lines == ["net/allow:[2606:4700::1]:443", "net/allow:api.github.com:443",
                     "net/allow:pypi.org:443"]  # fmt: skip
    net("\n".join(lines))  # what it prints parses
    assert main(["vm", "network", "lock", "--audit-dir", str(tmp_path / "none")]) == 1


def test_a_host_that_speaks_first_works_through_connect(tmp_path):
    """SSH and SMTP servers send a banner before the client says anything."""

    async def go():
        async def banner(reader, writer):
            writer.write(b"SSH-2.0-test\r\n")
            await writer.drain()
            line = await reader.readline()
            writer.write(b"got " + line)
            await writer.drain()
            writer.close()

        origin = await asyncio.start_server(banner, "127.0.0.1", 0)
        origin_port = origin.sockets[0].getsockname()[1]
        dns = FakeDNS({"ssh.test": [["127.0.0.1"]]})
        proxy = make_proxy(tmp_path, "net/allow:ssh.test\nnet/allow:127.0.0.1", dns)
        server, port = await start_proxy(proxy)
        head, reader, writer = await connect(port, f"ssh.test:{origin_port}")
        first = await asyncio.wait_for(reader.readline(), 5)
        writer.write(b"SSH-2.0-client\r\n")
        second = await asyncio.wait_for(reader.readline(), 5)
        server.close()
        origin.close()
        return head, first, second

    head, first, second = run(go())
    assert head.startswith(b"HTTP/1.1 200")
    assert first == b"SSH-2.0-test\r\n"
    assert second == b"got SSH-2.0-client\r\n"

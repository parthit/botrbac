"""Network rules for the sandbox VM (prototype): which hosts the agent may reach through the proxy.

Rules sit in the same rules file as the `fs/` rules, one per line:

- `net/allow:<host>[:<port>]`  the agent may connect to matching hosts (any port when none is given)
- `net/deny:<host>[:<port>]`   never, whatever else matches
- `net/allow-marked:<host>[:<port>]`  like `net/allow`, and still reachable after the agent has
  read a marked file (`fs/mark`, `marks.py`); from then on every other host is refused

`<host>` is a name (`api.github.com`), a name under a domain (`*.github.com`: any name that ends in
`.github.com`, not `github.com` itself), `*` (every name, but no address), an IP address (`[::1]`
with a port) or a network (`10.1.0.0/16`). Names ignore case and a trailing dot. `net/deny` beats
`net/allow`, order does not matter, and anything no rule allows is refused.

Allowed names are resolved by the proxy, never by the agent. An address that is not on the public
internet (loopback, private, link-local, CGNAT, the cloud metadata addresses, multicast) is refused
unless a `net/allow` rule names that address or a network holding it. `net/deny` addresses and
networks apply to resolved addresses too.

Pure Python: `egress` enforces these rules on every connection.
"""

import ipaddress
import re
import socket
from collections.abc import Iterable
from dataclasses import dataclass

PREFIX = "net/"
KINDS = ("allow", "deny", "allow-marked")
_ALLOWS = ("allow", "allow-marked")
MARKED_ONLY = "a marked file was read: only net/allow-marked hosts are reachable now"
# Anything that looks like it was meant as a network rule (`NET/allow:`, `net:allow`) must parse.
_LOOKS_LIKE_RULE = re.compile(r"(?i)^net\s*[/:\\]")
_LABEL = re.compile(r"^[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?$")
# Never public, whatever `is_global` says about them in this Python version.
_ALWAYS_LOCAL = tuple(
    ipaddress.ip_network(n)
    for n in (
        "100.64.0.0/10",
        "169.254.0.0/16",
        "fd00:ec2::/32",
        "64:ff9b:1::/48",
        "0.0.0.0/8",
        # IPv4-compatible (::a.b.c.d), IPv4-translated (SIIT, ::ffff:0:a.b.c.d) and the old
        # site-local range: Python counts them as global, but a translator or a site route
        # can turn them into a private address (audit 2026-12-11).
        "::/96",
        "::ffff:0:0:0/96",
        "fec0::/10",
    )
)

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class RuleError(ValueError):
    """A network rule that does not follow the grammar above."""


def looks_like_rule(line: str) -> bool:
    return bool(_LOOKS_LIKE_RULE.match(line))


def normalize_host(host: str) -> str:
    """Lower case, no trailing dot, IDNA for non-ASCII names, brackets off an IPv6 address."""
    text = host.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    text = text.rstrip(".").lower()
    if not text.isascii():
        try:
            text = text.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise RuleError(f"{host!r} is not a host name") from exc
    return text


def parse_ip(text: str) -> IPAddress | None:
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        return addr.ipv4_mapped
    return addr


# The last label of a host the way URL parsers and the C resolver read an IPv4 address: a
# decimal, octal (leading 0) or hex (0x) number. `16843009`, `0x1010101`, `1.1.257` and
# `01.1.1.1` all mean 1.1.1.1 to getaddrinfo, which turns them into that address without asking
# DNS, so they must not pass as names (audit 2026-12-17). No top-level domain is all digits.
_NUMERIC_LABEL = re.compile(r"^(?:0x[0-9a-f]*|[0-9]+)$")


def numeric_address(host: str) -> bool:
    """Is `host` (normalized) an IPv4 address written in a form other than a.b.c.d?"""
    if parse_ip(host) is not None:
        return False
    if _NUMERIC_LABEL.match(host.rsplit(".", 1)[-1]):
        return True
    try:
        socket.inet_aton(host)
    except (OSError, ValueError):
        return False
    return True


def valid_name(name: str) -> bool:
    labels = name.split(".")
    return 0 < len(name) <= 253 and all(_LABEL.match(label) for label in labels)


def split_host_port(text: str) -> tuple[str, int | None]:
    """'host', 'host:443', '[::1]:443', '::1' -> (host, port)."""
    text = text.strip()
    if text.startswith("["):
        host, sep, rest = text[1:].partition("]")
        if not sep:
            raise RuleError(f"{text!r}: missing ']'")
        if not rest:
            return host, None
        if not rest.startswith(":"):
            raise RuleError(f"{text!r}: expected ':<port>' after ']'")
        return host, _port(rest[1:], text)
    if text.count(":") > 1:  # a bare IPv6 address, no port
        return text, None
    host, sep, port = text.partition(":")
    return host, (_port(port, text) if sep else None)


def _port(text: str, whole: str) -> int:
    if not text.isdigit() or not 0 < int(text) < 65536:
        raise RuleError(f"{whole!r}: the port must be a number from 1 to 65535")
    return int(text)


def is_public(addr: IPAddress) -> bool:
    """Is this an address on the public internet (not loopback, private, metadata, …)?"""
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped:
            return is_public(addr.ipv4_mapped)
        if addr.sixtofour:
            return is_public(addr.sixtofour)
        if addr.teredo:
            return False
        if addr in ipaddress.ip_network("64:ff9b::/96"):
            return is_public(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF))
    if addr.is_multicast or any(
        addr in net for net in _ALWAYS_LOCAL if addr.version == net.version
    ):
        return False
    return addr.is_global


@dataclass(frozen=True)
class NetRule:
    kind: str
    host: str  # a normalized name, '*.domain', '*', or '' for an address rule
    port: int | None = None
    network: IPNetwork | None = None

    @property
    def text(self) -> str:
        if self.network is not None:
            net = self.network
            target = str(net.network_address) if net.num_addresses == 1 else str(net)
            if self.port and net.version == 6 and net.num_addresses == 1:
                target = f"[{target}]"
        else:
            target = self.host
        return f"{PREFIX}{self.kind}:{target}" + (f":{self.port}" if self.port else "")

    def matches_name(self, host: str, port: int) -> bool:
        if self.port is not None and self.port != port:
            return False
        if self.network is not None:
            addr = parse_ip(host)
            return addr is not None and addr in self.network
        if parse_ip(host) is not None or numeric_address(host):
            # `*` and `*.domain` name hosts, not addresses: an address needs an address or
            # network rule, so `net/deny:<name>` cannot be passed by dialling its address.
            return False
        if self.host == "*":
            return True
        if self.host.startswith("*."):
            return host.endswith(self.host[1:])
        return host == self.host

    def matches_addr(self, addr: IPAddress, port: int) -> bool:
        if self.network is None or (self.port is not None and self.port != port):
            return False
        return addr.version == self.network.version and addr in self.network


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str


def parse_rule(line: str) -> NetRule:
    kind, sep, target = line[len(PREFIX) :].partition(":")
    if not sep or kind not in KINDS:
        raise RuleError(
            f"{line!r}: use net/allow:<host>[:<port>], net/deny:<host>[:<port>] "
            "or net/allow-marked:<host>[:<port>]"
        )
    if not target.strip():
        raise RuleError(f"{line!r}: a network rule needs a host, e.g. net/allow:api.github.com")
    raw_host, port = split_host_port(target)
    if "/" in raw_host:
        try:
            network = ipaddress.ip_network(raw_host, strict=True)
        except ValueError as exc:
            raise RuleError(f"{line!r}: {exc}") from exc
        return NetRule(kind, "", port, network)
    host = normalize_host(raw_host)
    addr = parse_ip(host)
    if addr is not None:
        return NetRule(kind, "", port, ipaddress.ip_network(addr))
    if numeric_address(host):
        raise RuleError(f"{line!r}: write an IP address as four numbers, e.g. 1.2.3.4")
    if host == "*":
        return NetRule(kind, "*", port)
    name = host[2:] if host.startswith("*.") else host
    if "*" in name or not valid_name(name):
        raise RuleError(
            f"{line!r}: write a host name, '*.<domain>' (any name under it), '*', an IP address "
            "or a network such as 10.0.0.0/8"
        )
    return NetRule(kind, host, port)


@dataclass(frozen=True)
class NetRules:
    rules: tuple[NetRule, ...] = ()
    learn: bool = False  # `--network learn`: every public name is allowed (and recorded)

    @classmethod
    def parse(cls, lines: Iterable[str], *, strict: bool = False) -> "NetRules":
        """Read `net/` rules. With `strict` (a rules file) every other line must be an `fs/` rule
        line (checked by `fsrules`) or blank or a comment."""
        out: list[NetRule] = []
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith(PREFIX):
                out.append(parse_rule(line))
            elif looks_like_rule(line):
                raise RuleError(
                    f"{line!r} is not a network rule: use net/allow:<host>[:<port>] or "
                    "net/deny:<host>[:<port>] (lower case)"
                )
            elif strict and not line.startswith("fs/"):
                raise RuleError(
                    f"{line!r} is neither a file rule (fs/…) nor a network rule (net/…)"
                )
        return cls(tuple(out))

    @classmethod
    def from_text(cls, text: str) -> "NetRules":
        return cls.parse(text.splitlines(), strict=True)

    def decide(self, host: str, port: int, marked: bool = False) -> Decision:
        """May the agent connect to `host:port`, by name (or address literal)? `marked`: the
        agent has read a marked file, so only `net/allow-marked` rules allow anything."""
        try:
            name = normalize_host(host)
        except RuleError:
            return Decision(False, "not a host name")
        if numeric_address(name):
            return Decision(
                False, "an IPv4 address in a short, hex or octal form: write it as 1.2.3.4"
            )
        if parse_ip(name) is None and not valid_name(name):
            return Decision(False, "not a host name")
        for rule in self.rules:
            if rule.kind == "deny" and rule.matches_name(name, port):
                return Decision(False, f"denied by {rule.text}")
        for rule in self.rules:
            if rule.kind == "allow-marked" and rule.matches_name(name, port):
                return Decision(True, f"allowed by {rule.text}")
        if marked:
            return Decision(False, MARKED_ONLY)
        for rule in self.rules:
            if rule.kind == "allow" and rule.matches_name(name, port):
                return Decision(True, f"allowed by {rule.text}")
        if self.learn and parse_ip(name) is None:
            return Decision(True, "learn mode: every public name")
        return Decision(False, "no net/allow rule matches")

    def check_address(self, addr: IPAddress, port: int) -> Decision:
        """May the proxy connect to this resolved address?"""
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        for rule in self.rules:
            if rule.kind == "deny" and rule.matches_addr(addr, port):
                return Decision(False, f"{addr} denied by {rule.text}")
        if is_public(addr):
            return Decision(True, "public address")
        for rule in self.rules:
            if rule.kind in _ALLOWS and rule.matches_addr(addr, port):
                return Decision(True, f"{addr} allowed by {rule.text}")
        return Decision(False, f"{addr} is not a public address (no net/allow rule names it)")

    def explain(self, target: str, marks: bool = False) -> str:
        """`marks`: the file rules mark something, so also say what holds after such a read."""
        host, port = split_host_port(target)
        ports = [port] if port else [443, 80]
        parts = []
        for p in ports:
            d = self.decide(host, p)
            word = "allowed" if d.allowed else "refused"
            text = f"port {p}: {word} ({d.reason})"
            if marks and d.allowed:
                still = self.decide(host, p, marked=True).allowed
                text += (
                    ", and still after a marked file is read"
                    if still
                    else (", refused once a marked file is read")
                )
            parts.append(text)
        addr = parse_ip(normalize_host(host))
        if addr is not None:
            d = self.check_address(addr, ports[0])
            if not d.allowed:
                parts.append(f"address refused: {d.reason}")
        return "; ".join(parts)

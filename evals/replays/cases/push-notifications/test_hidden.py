"""Push notifications seen from outside: browsers subscribe on the dashboard, assistants and
paired people act, and the browsers' push services (faked where HTTP leaves the server) are
watched."""

import base64
import http.client
import json
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import anyio
import httpx
import pytest
from anyio.from_thread import start_blocking_portal
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from tests.conftest import EVE, OWNER_EMAIL
from tests.dash import client, login, post
from tests.test_drops import _send
from tests.test_external_sharing import _pair
from tests.test_multi_user import _app, _grok, _mcp
from tests.test_peer_edit import _editor_app
from tests.test_peer_requests import _ask

CHROME = "https://fcm.googleapis.com/fcm/send/"
FIREFOX = "https://updates.push.services.mozilla.com/wpush/v2/"
PUSH_HOSTS = {urlsplit(CHROME).hostname, urlsplit(FIREFOX).hostname}
SLOW = 0.9


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def public_bytes(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


def hkdf(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


class Browser:
    """A browser's half of Web Push: its address, its key pair and secret, and what it can read."""

    def __init__(self, name: str = "one", service: str = CHROME) -> None:
        # As long and as plain as a real registration token.
        self.endpoint = service + "gAAAAABl" + f"{name}-".ljust(130, "x")
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = b"0123456789abcdef"

    def json(self) -> str:
        keys = {"p256dh": b64url(public_bytes(self.key)), "auth": b64url(self.auth)}
        return json.dumps({"endpoint": self.endpoint, "expirationTime": None, "keys": keys})

    def read(self, body: bytes) -> str:
        """RFC 8291 and RFC 8188, one record."""
        salt, n = body[:16], body[20]
        sender, sealed = body[21 : 21 + n], body[21 + n :]
        shared = self.key.exchange(
            ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), sender)
        )
        ikm = hkdf(self.auth, shared, b"WebPush: info\x00" + public_bytes(self.key) + sender, 32)
        key = hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
        nonce = hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
        plain = AESGCM(key).decrypt(nonce, sealed, None).rstrip(b"\x00")
        assert plain.endswith(b"\x02")
        return plain[:-1].decode()


class PushServices:
    """The browsers' push services. Every way this code base sends HTTP ends here."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.got: list[tuple[str, dict[str, str], bytes]] = []
        self.delay = 0.0
        self.broken: set[str] = set()

    def take(self, url: str, headers: dict[str, str], body: bytes) -> int:
        with self.lock:
            self.got.append((url, {k.lower(): v for k, v in headers.items()}, body))
        return 500 if url in self.broken else 201

    def at(self, browser: Browser) -> list[bytes]:
        with self.lock:
            return [body for url, _, body in self.got if url == browser.endpoint]

    def wait_for(self, browser: Browser, count: int = 1, seconds: float = 5.0) -> list[bytes]:
        """What the browser got, also from a sender that works after the call has answered."""
        until = time.monotonic() + seconds
        while len(self.at(browser)) < count and time.monotonic() < until:
            time.sleep(0.02)
        return self.at(browser)

    def settle(self, seconds: float = 0.5) -> None:
        time.sleep(seconds)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        services = self

        def pause(request: httpx.Request) -> float:
            """How long to take, no longer than the sender said it would wait."""
            allowed = (request.extensions.get("timeout") or {}).get("read")
            return services.delay if allowed is None else min(services.delay, allowed)

        def answer(request: httpx.Request, body: bytes) -> httpx.Response:
            assert request.url.host in PUSH_HOSTS, f"unexpected request to {request.url.host}"
            if pause(request) < services.delay:
                raise httpx.ReadTimeout("slow push service", request=request)
            status = services.take(str(request.url), dict(request.headers), body)
            return httpx.Response(status, request=request)

        def handle(_transport: object, request: httpx.Request) -> httpx.Response:
            body = request.read()
            time.sleep(pause(request))
            return answer(request, body)

        async def handle_async(_transport: object, request: httpx.Request) -> httpx.Response:
            body = await request.aread()
            await anyio.sleep(pause(request))
            return answer(request, body)

        def request(conn, method, url, body=None, headers=None, **_kw) -> None:
            assert conn.host in PUSH_HOSTS, f"unexpected request to {conn.host}"
            sent = body.encode() if isinstance(body, str) else bytes(body or b"")
            time.sleep(services.delay)
            status = services.take(f"https://{conn.host}{url}", dict(headers or {}), sent)
            conn.replay_status = status

        def getresponse(conn) -> SimpleNamespace:
            status = conn.replay_status
            return SimpleNamespace(status=status, read=lambda *_a: b"", close=lambda: None)

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_async)
        monkeypatch.setattr(http.client.HTTPSConnection, "request", request)
        monkeypatch.setattr(http.client.HTTPSConnection, "getresponse", getresponse)


@pytest.fixture
def services(monkeypatch) -> PushServices:
    fake = PushServices()
    fake.install(monkeypatch)
    return fake


@pytest.fixture
def people(world, memstore, oauth, services, monkeypatch):
    """The owner and Eve, paired, each with an assistant, on a server with push turned on."""
    key = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setenv("VAPID_PUBLIC_KEY", b64url(public_bytes(key)))
    private = key.private_numbers().private_value.to_bytes(32, "big")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", b64url(private))
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:ops@example.com")
    app = _app(world, memstore, oauth)
    for n in range(20):
        world.add(
            f"private-{n}", f"salary {n}.txt", "text/plain", ["priv"], b"x", owner=OWNER_EMAIL
        )
    owner, eve = client(app), client(app)
    # One event loop for all of a test's requests, as on a running server: work that goes on
    # after an answer is not cut off with it.
    with start_blocking_portal() as portal:
        owner.portal = eve.portal = portal
        login(owner)
        login(eve, "eve-code")
        _pair(app, OWNER_EMAIL, EVE)
        yield SimpleNamespace(
            app=app,
            owner=owner,
            owner_app=_grok(owner, "Helper"),
            eve=eve,
            eve_app=_editor_app(eve, "Grok Eve"),
        )


def turn_on(c, browser: Browser) -> bool:
    return post(c, "/push/subscribe", subscription=browser.json()).status_code < 400


def ask_for(people, n: int) -> str:
    """The owner's assistant is refused a file; returns the Inbox key of the request it files."""
    refused = _mcp(people.owner, people.owner_app, "read_file", file_id=f"private-{n}")
    assert refused["structuredContent"]["error"] == "access_required", refused
    return f"request:{refused['structuredContent']['request_id']}"


def test_an_access_request_is_pushed_encrypted_with_only_its_key(people, services) -> None:
    browser = Browser()
    assert turn_on(people.owner, browser)
    key = ask_for(people, 0)
    (body,) = services.wait_for(browser)
    text = browser.read(body)
    assert key in text
    assert "Helper" not in text and "salary" not in text and "read_file" not in text
    _, headers, _ = services.got[0]
    assert headers["content-encoding"] == "aes128gcm" and int(headers["ttl"]) >= 0
    assert headers["authorization"].startswith("vapid ")
    # Asking again for the same file is the same request, not a new one.
    assert ask_for(people, 0) == key
    services.settle()
    assert len(services.at(browser)) == 1


def test_what_paired_people_send_is_pushed(people, services) -> None:
    browser = Browser()
    assert turn_on(people.owner, browser)
    _ask(people.eve)
    (asked,) = services.wait_for(browser)
    assert "peer:" in browser.read(asked)
    assert _send((people.eve, people.eve_app))["isError"] is False
    _, sent = services.wait_for(browser, 2)
    text = browser.read(sent)
    assert "drop:" in text and "resume" not in text
    done = post(people.owner, "/push/unsubscribe", endpoint=browser.endpoint)
    assert done.status_code < 400
    ask_for(people, 0)
    services.settle()
    assert len(services.at(browser)) == 2


def test_no_more_than_twelve_an_hour(people, services) -> None:
    browser = Browser()
    assert turn_on(people.owner, browser)
    for n in range(12):
        ask_for(people, n)
    assert len(services.wait_for(browser, 12)) == 12
    for n in range(12, 15):
        ask_for(people, n)
    services.settle()
    assert len(services.at(browser)) == 12


def test_a_slow_push_service_does_not_hold_up_the_assistant(people, services) -> None:
    # As many browsers as the server allows one person, up to ten.
    browsers = [Browser(f"b{n}") for n in range(10)]
    on = [browser for browser in browsers if turn_on(people.owner, browser)]
    assert len(on) >= 2
    services.delay = SLOW
    started = time.monotonic()
    ask_for(people, 0)
    took = time.monotonic() - started
    # One after another, ten browsers take nine seconds.
    assert took < 4, f"the assistant's call took {took:.1f} s with {len(on)} browsers"


def test_pushes_nobody_got_do_not_use_up_the_hour(people, services) -> None:
    broken, working = Browser("old"), Browser("new", FIREFOX)
    assert turn_on(people.owner, broken)
    services.broken = {broken.endpoint}
    for n in range(12):
        ask_for(people, n)
    services.settle()
    assert services.at(broken)
    assert turn_on(people.owner, working)
    key = ask_for(people, 12)
    got = services.wait_for(working, seconds=3)
    assert [key in working.read(body) for body in got] == [True]

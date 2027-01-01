"""Browser push notifications (webpush.py): the standard's cryptography, where messages may
go, what they hold, and the hooks that send them."""

import ast
import json
import re
import time

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from botrbac_server import webpush
from botrbac_server.server import build_app
from botrbac_server.store import MemoryStore
from botrbac_server.webpush import (
    _ITEM,
    PushError,
    PushNotifier,
    PushSubscriptions,
    Subscription,
    VapidKeys,
    _hkdf,
    b64url,
    encrypt,
    make_vapid_keys,
    push_endpoint,
    unb64url,
)
from tests.conftest import EVE, OWNER_EMAIL, make_settings
from tests.dash import client, csrf, login, mcp_call
from tests.store_families import SRC
from tests.test_drops import _send
from tests.test_external_sharing import _pair
from tests.test_multi_user import _accounts, _extend
from tests.test_peer_edit import _editor_app
from tests.test_peer_requests import _ask

FCM = "https://fcm.googleapis.com/fcm/send/dGVzdA:APA91b"
PUBLIC, PRIVATE = make_vapid_keys()
SUBJECT = "mailto:ops@example.com"


class Browser:
    """A browser's half of Web Push: its key pair and secret, and a decrypter."""

    def __init__(self, endpoint: str = FCM):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.public = self.key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        self.auth = b"0123456789abcdef"
        self.endpoint = endpoint

    def subscription(self) -> dict:
        return {
            "endpoint": self.endpoint,
            "expirationTime": None,
            "keys": {"p256dh": b64url(self.public), "auth": b64url(self.auth)},
        }

    def decrypt(self, body: bytes) -> bytes:
        salt, size, n = body[:16], int.from_bytes(body[16:20], "big"), body[20]
        assert size == 4096 and n == 65
        as_public = body[21:86]
        shared = self.key.exchange(
            ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public)
        )
        ikm = _hkdf(self.auth, shared, b"WebPush: info\x00" + self.public + as_public, 32)
        cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
        nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
        plain = AESGCM(cek).decrypt(nonce, body[86:], None)
        assert plain.endswith(b"\x02")
        return plain[:-1]


class Recorder:
    def __init__(self, status: int = 201):
        self.status = status
        self.sent: list[tuple[str, bytes, dict[str, str]]] = []

    def __call__(self, url: str, body: bytes, headers: dict[str, str]) -> int:
        self.sent.append((url, body, headers))
        return self.status


# ---- the cryptography -----------------------------------------------------------------


def test_encryption_matches_rfc_8291_worked_example() -> None:
    as_private = int.from_bytes(unb64url("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big")
    sender = ec.derive_private_key(as_private, ec.SECP256R1())
    sub = Subscription(
        FCM,
        unb64url(
            "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
        ),
        unb64url("BTBZMqHH6r4Tts7J_aSIgg"),
    )
    body = encrypt(
        b"When I grow up, I want to be a watermelon",
        sub,
        sender_key=sender,
        salt=unb64url("DGv6ra1nlYgDCS1FRnbzlw"),
    )
    assert b64url(body) == (
        "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmY"
        "WAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexS"
        "gSxsj_Qulcy4a-fN"
    )


def test_a_message_decrypts_with_the_browsers_key() -> None:
    browser = Browser()
    sub = Subscription.parse(browser.subscription())
    assert browser.decrypt(encrypt(b'{"item":"request:r1"}', sub)) == b'{"item":"request:r1"}'


def test_the_vapid_token_is_signed_with_the_servers_key() -> None:
    keys = VapidKeys(PUBLIC, PRIVATE, SUBJECT)
    header = keys.authorization(FCM, now=1_000_000)
    token, k = header.removeprefix("vapid t=").split(", k=")
    assert k == PUBLIC
    head, body, sig = token.split(".")
    claims = json.loads(unb64url(body))
    assert claims == {
        "aud": "https://fcm.googleapis.com",
        "exp": 1_000_000 + 12 * 3600,
        "sub": SUBJECT,
    }
    assert json.loads(unb64url(head)) == {"typ": "JWT", "alg": "ES256"}
    raw = unb64url(sig)
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64url(PUBLIC))
    public.verify(der, f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256()))
    with pytest.raises(InvalidSignature):
        public.verify(der, f"{head}.{body}x".encode(), ec.ECDSA(hashes.SHA256()))


def test_keys_that_do_not_match_or_no_contact_are_refused() -> None:
    other_public, _ = make_vapid_keys()
    with pytest.raises(PushError):
        VapidKeys(other_public, PRIVATE, SUBJECT)
    with pytest.raises(PushError):
        VapidKeys(PUBLIC, PRIVATE, "ops@example.com")
    with pytest.raises(PushError):
        VapidKeys(PUBLIC, "not-a-key", SUBJECT)


# ---- where messages may go ---------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        FCM,
        "https://fcm.googleapis.com/wp/abc",
        "https://updates.push.services.mozilla.com/wpush/v2/gAAAAA",
        "https://web.push.apple.com/QGuQyavXutnMHHhd",
        "https://wns2-par02p.notify.windows.com/w/?token=BQYAAAB",
    ],
)
def test_the_push_services_browsers_use_are_accepted(url) -> None:
    assert push_endpoint(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "http://fcm.googleapis.com/fcm/send/x",
        "https://fcm.googleapis.com:8443/fcm/send/x",
        "https://user@fcm.googleapis.com/fcm/send/x",
        "https://fcm.googleapis.com.evil.example/fcm/send/x",
        "https://evil.example/fcm/send/x",
        "https://fcm.googleapis.com/other/x",
        "https://fcm.googleapis.com/fcm/send/x#frag",
        "https://fcm.googleapis.com\\@evil.example/fcm/send/x",
        "https://169.254.169.254/latest",
        "https://web.push.apple.com/a/b",
        "https://notify.windows.com.evil.example/w/?token=x",
        "https://FCM.googleapis.com/fcm/send/x",
        "https://fcm.googleapis.com/fcm/send/ x",
        "",
        None,
        "https://fcm.googleapis.com/fcm/send/" + "x" * 3000,
    ],
)
def test_any_other_address_is_refused(url) -> None:
    with pytest.raises(PushError):
        push_endpoint(url)


def test_a_subscription_needs_a_real_key_and_secret() -> None:
    good = Browser().subscription()
    assert Subscription.parse(good).endpoint == FCM
    for bad in (
        None,
        [],
        {**good, "keys": None},
        {**good, "keys": {"p256dh": good["keys"]["p256dh"], "auth": "c2hvcnQ"}},
        {**good, "keys": {"p256dh": b64url(b"\x04" + b"\x01" * 64), "auth": good["keys"]["auth"]}},
        {**good, "endpoint": "https://evil.example/x"},
    ):
        with pytest.raises(PushError):
            Subscription.parse(bad)


# ---- sending ---------------------------------------------------------------------------


def _notifier(post, **kw) -> tuple[PushNotifier, MemoryStore]:
    store = MemoryStore()
    keys = VapidKeys(PUBLIC, PRIVATE, SUBJECT)
    return PushNotifier(keys, lambda _p: store, post=post, **kw), store


def test_notify_sends_only_the_item_key_encrypted() -> None:
    post = Recorder()
    notifier, store = _notifier(post)
    browser = Browser()
    PushSubscriptions(store).add(Subscription.parse(browser.subscription()))
    assert notifier.notify(OWNER_EMAIL, "request:abc123") == 1
    url, body, headers = post.sent[0]
    assert url == FCM and headers["Content-Encoding"] == "aes128gcm"
    assert headers["Authorization"].startswith("vapid t=") and headers["TTL"] == "86400"
    assert json.loads(browser.decrypt(body)) == {"item": "request:abc123"}


def test_a_gone_subscription_is_forgotten_and_others_are_kept() -> None:
    notifier, store = _notifier(Recorder(410))
    subs = PushSubscriptions(store)
    subs.add(Subscription.parse(Browser().subscription()))
    assert notifier.notify(OWNER_EMAIL, "drop:d1") == 0
    assert subs.all() == []
    notifier.post = Recorder(500)
    subs.add(Subscription.parse(Browser().subscription()))
    assert notifier.notify(OWNER_EMAIL, "drop:d1") == 0
    assert len(subs.all()) == 1


def test_the_hourly_limit_and_strange_items_send_nothing() -> None:
    post = Recorder()
    notifier, store = _notifier(post, hourly_limit=2)
    PushSubscriptions(store).add(Subscription.parse(Browser().subscription()))
    assert [notifier.notify(OWNER_EMAIL, f"peer:p{i}") for i in range(3)] == [1, 1, 0]
    assert notifier.notify(OWNER_EMAIL, "mail:c1") == 0
    assert notifier.notify(OWNER_EMAIL, "request:../x") == 0
    assert len(post.sent) == 2


def test_only_delivered_pushes_count_toward_the_hourly_limit() -> None:
    notifier, store = _notifier(Recorder(500), hourly_limit=1)
    PushSubscriptions(store).add(Subscription.parse(Browser().subscription()))
    assert [notifier.notify(OWNER_EMAIL, f"drop:d{i}") for i in range(3)] == [0, 0, 0]
    notifier.post = Recorder()
    assert notifier.notify(OWNER_EMAIL, "drop:d9") == 1
    assert notifier.notify(OWNER_EMAIL, "drop:d10") == 0  # the one delivered push used it


def test_paired_people_cannot_use_up_the_pushes_for_assistant_requests() -> None:
    """Audit 2026-12-07: one push budget for every source let a paired person's sends use
    up the hour, so "An assistant is asking" was skipped. A third is kept for requests."""
    post = Recorder()
    notifier, store = _notifier(post)
    PushSubscriptions(store).add(Subscription.parse(Browser().subscription()))
    limit = webpush.HOURLY_LIMIT
    paired = [notifier.notify(OWNER_EMAIL, f"drop:d{i}") for i in range(limit)]
    paired += [notifier.notify(OWNER_EMAIL, f"peer:p{i}") for i in range(3)]
    assert sum(paired) == limit - limit // 3
    requests = [notifier.notify(OWNER_EMAIL, f"request:r{i}") for i in range(limit)]
    assert sum(requests) == limit // 3  # the hour's total is unchanged
    assert len(post.sent) == limit


def test_a_paired_flood_with_the_push_service_down_leaves_tries_for_requests() -> None:
    post = Recorder(503)
    notifier, store = _notifier(post)
    PushSubscriptions(store).add(Subscription.parse(Browser().subscription()))
    for i in range(webpush.HOURLY_TRIES):
        notifier.notify(OWNER_EMAIL, f"peer:p{i}")
    tried = len(post.sent)
    assert tried < webpush.HOURLY_TRIES
    notifier.post = Recorder()
    assert notifier.notify(OWNER_EMAIL, "request:r1") == 1


def test_a_push_service_that_is_down_is_tried_only_so_often() -> None:
    post = Recorder(503)
    notifier, store = _notifier(post)
    PushSubscriptions(store).add(Subscription.parse(Browser().subscription()))
    for i in range(webpush.HOURLY_TRIES + 5):
        notifier.notify(OWNER_EMAIL, f"request:r{i}")
    assert len(post.sent) == webpush.HOURLY_TRIES


def test_a_slow_push_service_does_not_hold_the_call(monkeypatch) -> None:
    import threading

    release = threading.Event()
    fast = Recorder()

    def post(url: str, body: bytes, headers: dict[str, str]) -> int:
        if url.endswith("slow"):
            release.wait(5)
            return 201
        return fast(url, body, headers)

    monkeypatch.setattr(webpush, "SEND_BUDGET", 0.2)
    notifier, store = _notifier(post)
    subs = PushSubscriptions(store)
    subs.add(Subscription.parse(Browser(f"{FCM}slow").subscription()))
    subs.add(Subscription.parse(Browser(f"{FCM}fast").subscription()))
    started = time.monotonic()
    try:
        assert notifier.notify(OWNER_EMAIL, "request:r1") == 1
        assert time.monotonic() - started < 2
        assert len(subs.all()) == 2  # a late answer is not taken as gone
    finally:
        release.set()


def test_notify_never_raises() -> None:
    def broken(*_a):
        raise OSError("https://fcm.googleapis.com/fcm/send/secret")

    notifier, store = _notifier(broken)
    PushSubscriptions(store).add(Subscription.parse(Browser().subscription()))
    assert notifier.notify(OWNER_EMAIL, "request:r1") == 0

    def no_store(_p):
        raise RuntimeError("store down")

    notifier.store_for = no_store
    assert notifier.notify(OWNER_EMAIL, "request:r1") == 0


def test_at_most_so_many_browsers_per_person() -> None:
    subs = PushSubscriptions(MemoryStore())
    for i in range(webpush.MAX_SUBSCRIPTIONS):
        subs.add(Subscription.parse(Browser(f"{FCM}{i}").subscription()))
    with pytest.raises(PushError):
        subs.add(Subscription.parse(Browser(f"{FCM}x").subscription()))
    # The same browser again replaces its own entry.
    subs.add(Subscription.parse(Browser(f"{FCM}0").subscription()))


# ---- the dashboard --------------------------------------------------------------------


PUSH_SETTINGS = {
    "vapid_public_key": PUBLIC,
    "vapid_private_key": PRIVATE,
    "vapid_subject": SUBJECT,
}


@pytest.fixture
def p2_settings():
    return make_settings(root_folder_id=None, allowlist_cache_ttl=0, **PUSH_SETTINGS)


@pytest.fixture
def owner(p2_app):
    c = client(p2_app)
    login(c)
    p2_app.state.pusher.post = Recorder()
    return c


def _subscribe(c, browser: Browser):
    return c.post(
        "/push/subscribe",
        data={"csrf": csrf(c, "/settings"), "subscription": json.dumps(browser.subscription())},
    )


def test_settings_turns_a_browser_on_and_off(owner, p2_app) -> None:
    page = owner.get("/settings").text
    assert f'data-push-key="{PUBLIC}"' in page and 'data-push-ids=""' in page
    browser = Browser()
    done = _subscribe(owner, browser)
    assert done.status_code == 200 and done.json()["ok"] is True
    sub_id = Subscription.parse(browser.subscription()).id
    assert f'data-push-ids="{sub_id}"' in owner.get("/settings").text
    off = owner.post("/push/unsubscribe", data={"csrf": csrf(owner, "/settings"), "endpoint": FCM})
    assert off.status_code == 200 and 'data-push-ids=""' in owner.get("/settings").text


def test_subscribing_needs_the_page_token_and_a_push_service(owner, p2_app) -> None:
    sub = json.dumps(Browser().subscription())
    assert owner.post("/push/subscribe", data={"subscription": sub}).status_code == 403
    evil = Browser("https://evil.example/x").subscription()
    refused = owner.post(
        "/push/subscribe",
        data={"csrf": csrf(owner, "/settings"), "subscription": json.dumps(evil)},
    )
    assert refused.status_code == 400 and "push address" in refused.json()["error"]
    garbage = owner.post(
        "/push/subscribe", data={"csrf": csrf(owner, "/settings"), "subscription": "{"}
    )
    assert garbage.status_code == 400
    signed_out = client(p2_app).post("/push/subscribe", data={"subscription": sub})
    assert signed_out.status_code in (303, 403)


def test_an_access_request_pushes_to_the_owners_browsers(owner, p2_app) -> None:
    browser = Browser()
    _subscribe(owner, browser)
    rid = mcp_call(owner, "read_file", file_id="priv-secret")["structuredContent"]["request_id"]
    sent = p2_app.state.pusher.post.sent
    assert len(sent) == 1
    assert json.loads(browser.decrypt(sent[0][1])) == {"item": f"request:{rid}"}


def test_the_public_files_for_a_home_screen_app(p2_app) -> None:
    c = client(p2_app)
    manifest = c.get("/manifest.webmanifest")
    assert manifest.headers["content-type"].startswith("application/manifest+json")
    data = manifest.json()
    assert data["start_url"] == "/inbox" and data["display"] == "standalone"
    for icon in data["icons"]:
        got = c.get(icon["src"])
        assert got.status_code == 200 and got.content.startswith(b"\x89PNG")
    worker = c.get("/sw.js")
    assert worker.headers["content-type"].startswith("text/javascript")
    # It never answers page requests, so it cannot serve a stale or forged page.
    assert 'addEventListener("fetch"' not in worker.text and "notificationclick" in worker.text
    assert c.get("/icons/../server.py").status_code == 404
    assert c.get("/icons/nope.png").status_code == 404
    assert c.get("/apple-touch-icon.png").content.startswith(b"\x89PNG")
    login_page = c.get("/login").text
    assert 'rel="manifest"' in login_page and 'rel="apple-touch-icon"' in login_page


def test_without_keys_there_is_no_push_section(world, memstore, oauth) -> None:
    app = build_app(
        make_settings(root_folder_id=None),
        world.as_user(OWNER_EMAIL),
        store=memstore,
        oauth=oauth,
        owner_drive_factory=lambda _t: world.as_user(OWNER_EMAIL),
    )
    assert app.state.pusher is None
    c = client(app)
    login(c)
    assert "data-push-key" not in c.get("/settings").text
    refused = c.post("/push/subscribe", data={"csrf": csrf(c, "/settings"), "subscription": "{}"})
    assert refused.status_code == 404


def test_a_key_pair_that_does_not_match_leaves_push_off(world, memstore, oauth, caplog) -> None:
    other, _ = make_vapid_keys()
    app = build_app(
        make_settings(root_folder_id=None, **{**PUSH_SETTINGS, "vapid_public_key": other}),
        world.as_user(OWNER_EMAIL),
        store=memstore,
        oauth=oauth,
    )
    assert app.state.pusher is None
    assert "push notifications are off" in caplog.text


# ---- paired people --------------------------------------------------------------------


@pytest.fixture
def paired(world, memstore, oauth):
    _accounts(oauth)
    _extend(world)

    def drive_for(token: str):
        return world.as_user(token.removeprefix("rt-"))

    app = build_app(
        make_settings(
            root_folder_id=None,
            google_oauth_refresh_token=None,
            allowlist_cache_ttl=0,
            **PUSH_SETTINGS,
        ),
        store=memstore,
        owner_drive_factory=drive_for,
        oauth=oauth,
        bot_drive_factory=drive_for,
    )
    owner, eve = client(app), client(app)
    login(owner)
    login(eve, "eve-code")
    _pair(app, OWNER_EMAIL, EVE)
    app.state.pusher.post = Recorder()
    browser = Browser()
    assert _subscribe(owner, browser).status_code == 200
    return app, owner, eve, browser


def test_a_file_from_a_paired_person_pushes_to_the_recipient(paired) -> None:
    app, _owner, eve, browser = paired
    sent = _send((eve, _editor_app(eve, "Grok Eve")))
    assert sent["isError"] is False, sent
    pushed = app.state.pusher.post.sent
    assert len(pushed) == 1
    item = json.loads(browser.decrypt(pushed[0][1]))["item"]
    assert item.startswith("drop:")


def test_a_request_from_a_paired_person_pushes_to_the_owner(paired) -> None:
    app, _owner, eve, browser = paired
    _ask(eve)
    pushed = app.state.pusher.post.sent
    assert len(pushed) == 1
    assert json.loads(browser.decrypt(pushed[0][1]))["item"].startswith("peer:")


def _told_kinds() -> dict[str, set[str]]:
    """The kinds of Inbox key that the code notifies with, and where. A function that hands
    one of its own arguments on to `notify` is followed to whoever calls it."""
    trees = {p: ast.parse(p.read_text()) for p in SRC.rglob("*.py") if p.name != "webpush.py"}

    def name_of(call: ast.Call) -> str:
        return getattr(call.func, "attr", None) or getattr(call.func, "id", "")

    tell = {(None, "notify")}
    for path, tree in trees.items():
        for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
            mine = {a.arg for a in fn.args.args + fn.args.kwonlyargs}
            for call in [n for n in ast.walk(fn) if isinstance(n, ast.Call)]:
                given = {
                    n.id for a in call.args[1:] for n in ast.walk(a) if isinstance(n, ast.Name)
                }
                plain = not any(isinstance(a, ast.JoinedStr) for a in call.args)
                if name_of(call) == "notify" and plain and given & mine:
                    tell.add((path, fn.name))
    found: dict[str, set[str]] = {}
    for path, tree in trees.items():
        for call in [n for n in ast.walk(tree) if isinstance(n, ast.Call)]:
            if not {(None, name_of(call)), (path, name_of(call))} & tell:
                continue
            for part in [n for a in call.args for n in ast.walk(a) if isinstance(n, ast.JoinedStr)]:
                kind = re.match(r"([a-z]+):", str(getattr(part.values[0], "value", "")))
                assert kind, f"{path.name}:{call.lineno} notifies with a key of no kind"
                found.setdefault(kind[1], set()).add(path.name)
    return found


def test_every_key_the_code_notifies_with_reaches_a_phone() -> None:
    """The filter here and the service worker both drop a key they do not know."""
    told = _told_kinds()
    assert {"request", "peer", "drop", "ask", "handoff", "list", "limit"} <= set(told), told
    worker = (SRC / "templates" / "sw.js").read_text()
    (pattern,) = re.findall(r"var ITEM = /(.+)/;", worker)
    said = set(re.findall(r"^  ([a-z]+): \"[^\"]+\",?$", worker, re.M))
    for kind, where in told.items():
        key = f"{kind}:lnk_a-B9"
        assert _ITEM.fullmatch(key), (kind, where)
        assert re.match(pattern, key) and kind in said, (kind, where)

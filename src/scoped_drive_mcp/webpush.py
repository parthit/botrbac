"""Browser push notifications (Web Push) when something waits for a person.

A person turns them on per browser on Settings. Their browser hands us a subscription: an
address at its push service and two keys. When an assistant asks for access, a paired person
asks for something, or a paired person sends a file, we send that browser a short message
through its push service, and the page's service worker (templates/sw.js) shows it.

What a notification holds, and why so little:

- The message we send is the Inbox key of the item and nothing else ({"item":
  "request:<id>"}), encrypted to the browser (RFC 8291), so the push service cannot read it.
  The service worker shows a fixed sentence ("An assistant is asking for access") and opens
  that item in the Inbox. No app name, file name or words from the request ever reach a lock
  screen or the push service; the person reads those on the Inbox, signed in.

Where messages may go:

- Only to the push services browsers use (Google, Mozilla, Apple, Microsoft), checked when a
  subscription is saved and again before each send, over HTTPS, without following redirects.
  A signed-in browser cannot make this server send requests anywhere else.

Sending never fails what caused it: a refused or slow push service is logged and the item
waits in the Inbox as before. A subscription the push service says is gone (404 or 410) is
deleted. A person's browsers are sent to at the same time, and the call that caused the
push waits at most SEND_BUDGET for them. Each person gets at most HOURLY_LIMIT delivered
pushes an hour, of which paired people's items may use only two thirds.

The cryptography is the standard's: VAPID (RFC 8292) signs a short-lived token with this
server's P-256 key so push services know who sends; aes128gcm (RFC 8188, RFC 8291) encrypts
the message to the browser's key. tests/test_webpush.py checks it against RFC 8291's
worked example.
"""

import base64
import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .store import KeyValueStore

logger = logging.getLogger(__name__)

# Per person: their browsers' subscriptions, one hash field each (keyed by a hash of the
# endpoint).
SUBSCRIPTIONS_KEY = "push:subs"
# Per person: pushes delivered in the current hour (a fixed window). A push no browser
# took does not count.
COUNT_KEY = "push:sent"
HOURLY_LIMIT = 12
# Per person: pushes tried in the current hour, delivered or not. When a push service is
# down nothing is delivered, so without this cap every new item would wait SEND_BUDGET.
TRIED_KEY = "push:tried"
HOURLY_TRIES = 3 * HOURLY_LIMIT
# Per person: what paired people's items (a peer request, a sent file) used of those two.
# They may use only part of each, so a paired person cannot use up the pushes for "An
# assistant is asking for access": a third of each limit is kept for those.
PAIRED_COUNT_KEY = "push:sent:paired"
PAIRED_TRIED_KEY = "push:tried:paired"
PAIRED_KINDS = frozenset({"peer", "drop"})
# Browsers one person may have subscribed at once.
MAX_SUBSCRIPTIONS = 10
SEND_TIMEOUT = 4.0
# How long the call that caused a push waits for it. One person's browsers are sent to at
# the same time, so a slow push service costs the call at most this, however many
# browsers there are. A send still going after it finishes on its own, unwaited.
SEND_BUDGET = 3.0
# How long a push service keeps a message for a browser that is offline.
TTL_SECONDS = 24 * 3600
# A VAPID token's lifetime (RFC 8292 allows up to 24 hours).
VAPID_TOKEN_SECONDS = 12 * 3600
MAX_ENDPOINT = 2048
# One aes128gcm record holds the whole message.
RECORD_SIZE = 4096

# What each kind of item says on the lock screen: fixed words, nothing from the item.
MESSAGES = {
    "request": "An assistant is asking for access",
    "peer": "Someone you are paired with is asking you for something",
    "drop": "Someone you are paired with sent you a file",
}
_ITEM = re.compile(r"(request|peer|drop):[A-Za-z0-9_-]{1,64}")
_B64URL = re.compile(r"[A-Za-z0-9_-]+")


class PushError(ValueError):
    """A subscription or key this server will not use. The message is safe to show."""


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64url(text: object) -> bytes:
    if not isinstance(text, str) or not _B64URL.fullmatch(text):
        raise PushError("Not base64url.")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# ---- where messages may go ----------------------------------------------------------


def push_endpoint(raw: Any) -> str:
    """`raw` when it is an address at a browser's push service, else PushError.

    Exact host names only, HTTPS, no port, no user name, nothing a URL parser could read two
    ways. Chrome and Edge use FCM; Firefox uses Mozilla's service; Safari (macOS, and iOS
    16.4+ for a site added to the Home Screen) uses Apple's; old Edge used WNS."""
    if not isinstance(raw, str) or not raw or len(raw) > MAX_ENDPOINT:
        raise PushError("Not a push address this server sends to.")
    if not raw.startswith("https://") or re.search(r"[^\x21-\x7e]|[\\#@]", raw):
        raise PushError("Not a push address this server sends to.")
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    path = parts.path
    if parts.port is not None or parts.username or parts.password or parts.netloc != host:
        raise PushError("Not a push address this server sends to.")
    ok = (
        (host == "fcm.googleapis.com" and re.fullmatch(r"/(fcm/send|wp)/[^/]+", path))
        or (
            host == "updates.push.services.mozilla.com"
            and re.fullmatch(r"/wpush/v[0-9]+/[^/]+", path)
        )
        or (host == "web.push.apple.com" and re.fullmatch(r"/[^/]+", path))
        or (
            re.fullmatch(r"([a-z0-9-]+\.)?notify\.windows\.com", host)
            and re.fullmatch(r"/w/?", path)
            and "token=" in parts.query
        )
    )
    if not ok:
        raise PushError("Not a push address this server sends to.")
    return raw


@dataclass(frozen=True)
class Subscription:
    endpoint: str
    p256dh: bytes
    auth: bytes

    @property
    def id(self) -> str:
        return hashlib.sha256(self.endpoint.encode()).hexdigest()[:32]

    def to_json(self) -> str:
        return json.dumps(
            {
                "endpoint": self.endpoint,
                "keys": {"p256dh": b64url(self.p256dh), "auth": b64url(self.auth)},
            },
            separators=(",", ":"),
        )

    @classmethod
    def parse(cls, data: Any) -> "Subscription":
        """A browser's PushSubscription.toJSON(), checked: a push service address, a P-256
        public key and a 16-byte secret."""
        if not isinstance(data, dict):
            raise PushError("Not a push subscription.")
        endpoint = push_endpoint(data.get("endpoint"))
        keys = data.get("keys")
        if not isinstance(keys, dict):
            raise PushError("Not a push subscription.")
        try:
            p256dh = unb64url(keys.get("p256dh"))
            auth = unb64url(keys.get("auth"))
        except (PushError, ValueError):
            raise PushError("Not a push subscription.") from None
        if len(p256dh) != 65 or len(auth) != 16:
            raise PushError("Not a push subscription.")
        try:
            ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), p256dh)
        except ValueError:
            raise PushError("Not a push subscription.") from None
        return cls(endpoint, p256dh, auth)


# ---- the cryptography -----------------------------------------------------------------


def _hkdf(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def encrypt(
    payload: bytes,
    sub: Subscription,
    *,
    sender_key: ec.EllipticCurvePrivateKey | None = None,
    salt: bytes | None = None,
) -> bytes:
    """`payload` encrypted to the browser (RFC 8291, aes128gcm). `sender_key` and `salt`
    are fresh for every message; tests pass RFC 8291's to check the result."""
    sender_key = sender_key or ec.generate_private_key(ec.SECP256R1())
    salt = salt or os.urandom(16)
    if len(payload) > RECORD_SIZE - 17 - 1 - 86:
        raise PushError("Message too long.")
    as_public = sender_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    ua_public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), sub.p256dh)
    shared = sender_key.exchange(ec.ECDH(), ua_public)
    ikm = _hkdf(sub.auth, shared, b"WebPush: info\x00" + sub.p256dh + as_public, 32)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    # One record, so it is the last: the padding delimiter is 0x02 (RFC 8188).
    body = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    header = salt + RECORD_SIZE.to_bytes(4, "big") + bytes([len(as_public)]) + as_public
    return header + body


class VapidKeys:
    """This server's VAPID key pair (RFC 8292). The private key is the raw 32-byte P-256
    scalar, base64url, as `web-push generate-vapid-keys` and scripts/make_secrets.py print it.
    The public key must be the one that goes with it: a mismatch is refused at start, rather
    than every push failing later."""

    def __init__(self, public_key: str, private_key: str, subject: str):
        try:
            scalar = int.from_bytes(unb64url(private_key.strip()), "big")
            self.key = ec.derive_private_key(scalar, ec.SECP256R1())
        except (PushError, ValueError):
            raise PushError("VAPID_PRIVATE_KEY is not a P-256 private key.") from None
        derived = self.key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        if b64url(derived) != public_key.strip():
            raise PushError("VAPID_PUBLIC_KEY does not match VAPID_PRIVATE_KEY.")
        self.public_key = b64url(derived)
        subject = subject.strip()
        contact = re.fullmatch(r"mailto:[^\s@]+@[^\s@]+", subject) or re.fullmatch(
            r"https://[^\s@/]+(/\S*)?", subject
        )
        if not contact:
            raise PushError("VAPID_SUBJECT must be a mailto: address or an https URL.")
        self.subject = subject

    def authorization(self, endpoint: str, now: float) -> str:
        parts = urlsplit(endpoint)
        claims = {
            "aud": f"{parts.scheme}://{parts.netloc}",
            "exp": int(now) + VAPID_TOKEN_SECONDS,
            "sub": self.subject,
        }
        head = b64url(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
        body = b64url(json.dumps(claims, separators=(",", ":")).encode())
        signing_input = f"{head}.{body}".encode()
        r, s = decode_dss_signature(self.key.sign(signing_input, ec.ECDSA(hashes.SHA256())))
        signature = b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
        return f"vapid t={head}.{body}.{signature}, k={self.public_key}"


# ---- subscriptions and sending -----------------------------------------------------------

Post = Callable[[str, bytes, dict[str, str]], int]


def _post(url: str, body: bytes, headers: dict[str, str]) -> int:
    # The endpoint was checked against the push services just before; redirects are not
    # followed, so the request cannot be sent on anywhere else.
    with httpx.Client(timeout=SEND_TIMEOUT, follow_redirects=False) as client:
        return client.post(push_endpoint(url), content=body, headers=headers).status_code


class PushSubscriptions:
    """One person's browsers. `store` is that person's own store."""

    def __init__(self, store: KeyValueStore):
        self.store = store

    def all(self) -> list[Subscription]:
        out: list[Subscription] = []
        for field_id, raw in self.store.hgetall(SUBSCRIPTIONS_KEY).items():
            try:
                out.append(Subscription.parse(json.loads(raw)))
            except (PushError, ValueError):
                # Stored before a rule here changed, or not ours: not sent to.
                self.store.hdel(SUBSCRIPTIONS_KEY, field_id)
        return out

    def add(self, sub: Subscription) -> None:
        existing = self.store.hgetall(SUBSCRIPTIONS_KEY)
        if sub.id not in existing and len(existing) >= MAX_SUBSCRIPTIONS:
            raise PushError(
                f"Notifications are on in {MAX_SUBSCRIPTIONS} browsers already. Turn them off "
                "in one first."
            )
        self.store.hset(SUBSCRIPTIONS_KEY, sub.id, sub.to_json())

    def remove(self, endpoint: str) -> None:
        self.store.hdel(SUBSCRIPTIONS_KEY, hashlib.sha256(endpoint.encode()).hexdigest()[:32])

    def has(self, endpoint: str) -> bool:
        field_id = hashlib.sha256(endpoint.encode()).hexdigest()[:32]
        return field_id in self.store.hgetall(SUBSCRIPTIONS_KEY)


class PushNotifier:
    """Sends a person's browsers a notice that an item waits in their Inbox."""

    def __init__(
        self,
        keys: VapidKeys,
        store_for: Callable[[str | None], KeyValueStore],
        *,
        post: Post = _post,
        clock: Callable[[], float] = time.time,
        hourly_limit: int = HOURLY_LIMIT,
    ):
        self.keys = keys
        self.store_for = store_for
        self.post = post
        self.clock = clock
        self.hourly_limit = hourly_limit

    @property
    def public_key(self) -> str:
        return self.keys.public_key

    def subscriptions(self, person: str | None) -> PushSubscriptions:
        return PushSubscriptions(self.store_for(person))

    @staticmethod
    def _paired_share(limit: int) -> int:
        """What paired people's items may use of `limit`: all but a third of it."""
        return limit - limit // 3

    def notify(self, person: str | None, item: str) -> int:
        """Tell `person`'s browsers that `item` (an Inbox key) waits for them. Returns how
        many browsers took the message. Never raises."""
        try:
            if not _ITEM.fullmatch(item):
                return 0
            store = self.store_for(person)
            subs = PushSubscriptions(store).all()
            if not subs:
                return 0
            paired = item.split(":", 1)[0] in PAIRED_KINDS
            tries = max(HOURLY_TRIES, self.hourly_limit)
            if int(store.get(COUNT_KEY) or 0) >= self.hourly_limit or (
                paired
                and int(store.get(PAIRED_COUNT_KEY) or 0) >= self._paired_share(self.hourly_limit)
            ):
                logger.info("push skipped: hourly limit reached")
                return 0
            if paired and store.incr(PAIRED_TRIED_KEY, 3600) > self._paired_share(tries):
                logger.info("push skipped: too many tries this hour")
                return 0
            if store.incr(TRIED_KEY, 3600) > tries:
                logger.info("push skipped: too many tries this hour")
                return 0
            payload = json.dumps({"item": item}, separators=(",", ":")).encode()
            statuses = self._send_all(subs, payload)
            sent = 0
            for sub, status in zip(subs, statuses, strict=True):
                if status in (404, 410):
                    # The browser unsubscribed or the subscription expired: forget it.
                    PushSubscriptions(store).remove(sub.endpoint)
                elif status is not None and 200 <= status < 300:
                    sent += 1
                elif status is not None:
                    logger.info("push service answered %s", status)
            if sent:
                store.incr(COUNT_KEY, 3600)
                if paired:
                    store.incr(PAIRED_COUNT_KEY, 3600)
            return sent
        except Exception as exc:
            # The class only: an error can repeat a push address, which works as a secret.
            logger.warning("push not sent: %s", type(exc).__name__)
            return 0

    def _send_all(self, subs: list[Subscription], payload: bytes) -> list[int | None]:
        """Each browser's push service's answer, sent at the same time; None for one that
        failed or did not answer within SEND_BUDGET. Touches no store: the threads may
        outlive this call."""
        pool = ThreadPoolExecutor(max_workers=len(subs), thread_name_prefix="webpush")
        try:
            futures = [pool.submit(self._send, sub, payload) for sub in subs]
            done, late = wait(futures, timeout=SEND_BUDGET)
            if late:
                logger.info("push: %d browser(s) did not answer in time", len(late))
            return [f.result() if f in done else None for f in futures]
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def _send(self, sub: Subscription, payload: bytes) -> int | None:
        try:
            body = encrypt(payload, sub)
            return self.post(
                sub.endpoint,
                body,
                {
                    "Authorization": self.keys.authorization(sub.endpoint, self.clock()),
                    "Content-Encoding": "aes128gcm",
                    "Content-Type": "application/octet-stream",
                    "TTL": str(TTL_SECONDS),
                    "Urgency": "high",
                },
            )
        except Exception as exc:
            # The class only: an error can repeat a push address, which works as a secret.
            logger.warning("push not sent: %s", type(exc).__name__)
            return None


def make_vapid_keys() -> tuple[str, str]:
    """A new (public, private) pair, both base64url, for VAPID_PUBLIC_KEY and
    VAPID_PRIVATE_KEY."""
    key = ec.generate_private_key(ec.SECP256R1())
    private = key.private_numbers().private_value.to_bytes(32, "big")
    public = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return b64url(public), b64url(private)

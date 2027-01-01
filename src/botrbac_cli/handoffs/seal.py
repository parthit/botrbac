"""Sealing what one computer hands to another, so that only that computer can open it.

The website passes sealed boxes on and cannot read or change them. Each computer has two key
pairs, made at login (identity.py): an X25519 one that boxes are sealed to, and the Ed25519
one that signs. A box is made as in `sealing.py`: X25519 between a one-time key and the
receiver's key, HKDF-SHA256 over the shared secret bound to both public keys, AES-256-GCM.
The sender then signs all of it with its Ed25519 key.

What is not secret but must match is the associated data: the version, the handoff's id, the
direction, the turn, the sequence number, and for both computers the address, id and both
public keys. It is covered by the encryption and by the signature, and it is never sent: each
side fills in what it expects. A box moved to another handoff, person, computer, turn,
direction or place in the order does not open, and neither does one with a changed bit.

Format: "h1." + base64(one-time public key 32 | nonce 12 | signature 64 | ciphertext and tag).
The version is in the mark and in the associated data. This module opens version 1 only, and
a later one must not fall back to it.

`seal` and `open_sealed` keep no state, so they cannot know that a box was opened before:
`known.open_next` does. They do not know whether a key is really the other person's either:
`known.check` and the words (words.py) do.

What this does not give: forward secrecy for the receiver. Whoever later takes a computer's
own key file can open boxes sealed to it that they kept. Sizes and times are not hidden.
"""

import base64
import binascii
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

VERSION = 1
PREFIX = f"h{VERSION}."
_INFO = b"botrbac sealed handoff v1"
_SIGNED = b"botrbac signed handoff v1\0"
# From who handed the work over to who took it, and the way back.
OUT, BACK = "out", "back"
MAX_PLAIN = 8 * 1024 * 1024
_HEAD = 32 + 12 + 64
_MAX_BOX = len(PREFIX) + 4 * ((_HEAD + MAX_PLAIN + 16 + 2) // 3)
_HANDOFF_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_COMPUTER_ID = re.compile(r"t_[0-9a-f]{16}\Z")
_ADDRESS = re.compile(r"[^\s@]{1,64}@[^\s@]{1,255}\Z")
_P = 2**255 - 19
# The heights of the Ed25519 points of small order. A signature by such a "key" fits any
# message, so one of them must never be taken for a computer's key.
_SMALL_ORDER = frozenset(
    {
        0,
        1,
        _P - 1,
        int.from_bytes(
            bytes.fromhex("26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05"),
            "little",
        ),
        int.from_bytes(
            bytes.fromhex("c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a"),
            "little",
        ),
    }
)


class SealError(ValueError):
    """A box that is not opened, or a key that is not used. The text never holds either."""


def _key_bytes(text: Any) -> bytes:
    """32 bytes from the one base64 text that stands for them."""
    if not isinstance(text, str) or len(text) != 44:
        raise SealError("not a public key")
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise SealError("not a public key") from None
    if len(raw) != 32 or base64.b64encode(raw).decode() != text:
        raise SealError("not a public key")
    return raw


def sealing_public(text: Any) -> X25519PublicKey:
    """A computer's sealing key from its text. Refuses an all-zero key and every other one of
    low order: with those the shared secret is the same for everybody."""
    raw = _key_bytes(text)
    if int.from_bytes(raw, "little") >= _P:
        raise SealError("not a public key")  # a second spelling of another key
    key = X25519PublicKey.from_public_bytes(raw)
    try:
        X25519PrivateKey.generate().exchange(key)
    except ValueError:
        raise SealError("this public key is not safe to use") from None
    return key


def signing_public(text: Any) -> Ed25519PublicKey:
    """A computer's signing key from its text, refusing the ones that would fit any message."""
    raw = _key_bytes(text)
    height = int.from_bytes(raw, "little") & (2**255 - 1)
    if height >= _P or height in _SMALL_ORDER:
        raise SealError("this public key is not safe to use")
    try:
        return Ed25519PublicKey.from_public_bytes(raw)
    except ValueError:
        raise SealError("not a public key") from None


@dataclass(frozen=True)
class Computer:
    """One person's computer as another sees it. Everything here is public. A key that is
    malformed or unsafe is refused when this is made, so none can reach `seal`."""

    email: str
    id: str
    seal_key: str
    sign_key: str

    def __post_init__(self) -> None:
        if not isinstance(self.email, str) or not isinstance(self.id, str):
            raise SealError("not a computer")
        object.__setattr__(self, "email", self.email.strip().lower())
        if not _ADDRESS.match(self.email) or not self.email.isprintable():
            raise SealError("not an address")
        if not _COMPUTER_ID.match(self.id):
            raise SealError("not a computer's id")
        sealing_public(self.seal_key)
        signing_public(self.sign_key)

    def facts(self) -> list[str]:
        return [self.email, self.id, self.seal_key, self.sign_key]


@dataclass(frozen=True)
class Own:
    """This computer, with the private halves of its keys. They stay out of its repr."""

    computer: Computer
    seal_private: X25519PrivateKey = field(repr=False)
    sign_private: Ed25519PrivateKey = field(repr=False)

    def __post_init__(self) -> None:
        if (
            _text(self.seal_private.public_key()) != self.computer.seal_key
            or _text(self.sign_private.public_key()) != self.computer.sign_key
        ):
            raise SealError("these are not this computer's keys")


@dataclass(frozen=True)
class Place:
    """Where a box belongs. `seq` counts the boxes of one handoff, turn and direction, from 1.
    Turn 0 is what the two say to each other (talk.py); work starts at turn 1."""

    handoff_id: str
    turn: int
    direction: str
    seq: int

    def __post_init__(self) -> None:
        if not isinstance(self.handoff_id, str) or not _HANDOFF_ID.match(self.handoff_id):
            raise SealError("not a handoff's id")
        if self.direction not in (OUT, BACK):
            raise SealError("not a direction")
        for number, least in ((self.turn, 0), (self.seq, 1)):
            if type(number) is not int or not least <= number < 2**53:
                raise SealError("not a place in a handoff")


def _raw(key: X25519PublicKey | Ed25519PublicKey) -> bytes:
    return key.public_bytes(Encoding.Raw, PublicFormat.Raw)


def _text(key: X25519PublicKey | Ed25519PublicKey) -> str:
    return base64.b64encode(_raw(key)).decode()


def _facts(place: Place, sender: Computer, receiver: Computer) -> bytes:
    """The associated data. JSON quotes each part, so no two sets of facts read the same."""
    if sender.id == receiver.id or sender.seal_key == receiver.seal_key:
        raise SealError("a computer does not seal to itself")
    facts = [
        VERSION, place.handoff_id, place.direction, place.turn, place.seq,
        sender.facts(), receiver.facts(),
    ]  # fmt: skip
    return json.dumps(facts, separators=(",", ":")).encode()


def _aead(shared: bytes, one_time: bytes, receiver: bytes) -> AESGCM:
    salt = one_time + receiver
    return AESGCM(HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=_INFO).derive(shared))


def _to_sign(facts: bytes, one_time: bytes, nonce: bytes, sealed: bytes) -> bytes:
    """Its first part has a stated length, so no byte can move from one part to the next."""
    return _SIGNED + len(facts).to_bytes(4, "big") + facts + one_time + nonce + sealed


def seal(plain: bytes, place: Place, own: Own, receiver: Computer) -> str:
    """`plain` as a box that only `receiver` opens, only at `place`, only as from `own`."""
    if len(plain) > MAX_PLAIN:
        raise SealError("too large to seal")
    facts = _facts(place, own.computer, receiver)
    to = sealing_public(receiver.seal_key)
    one_time = X25519PrivateKey.generate()
    head, nonce = _raw(one_time.public_key()), os.urandom(12)
    try:
        shared = one_time.exchange(to)
    except ValueError:
        raise SealError("this public key is not safe to use") from None
    sealed = _aead(shared, head, _raw(to)).encrypt(nonce, plain, facts)
    signature = own.sign_private.sign(_to_sign(facts, head, nonce, sealed))
    return PREFIX + base64.b64encode(head + nonce + signature + sealed).decode()


def open_sealed(box: str, place: Place, own: Own, sender: Computer) -> bytes:
    """What `sender` sealed for this computer at `place`. SealError for anything else: the
    caller learns that it does not open, not which part was wrong."""
    if not isinstance(box, str) or not box.startswith(PREFIX):
        raise SealError("not a sealed handoff of a version this botrbac opens")
    if len(box) > _MAX_BOX:
        raise SealError("too large")
    facts = _facts(place, sender, own.computer)
    try:
        blob = base64.b64decode(box[len(PREFIX) :], validate=True)
    except (binascii.Error, ValueError):
        raise SealError("cannot be opened") from None
    # base64 has several texts for the same bytes. Only the one `seal` writes is a box.
    if len(blob) < _HEAD + 16 or base64.b64encode(blob).decode() != box[len(PREFIX) :]:
        raise SealError("cannot be opened")
    head, nonce, signature, sealed = blob[:32], blob[32:44], blob[44:_HEAD], blob[_HEAD:]
    try:
        signing_public(sender.sign_key).verify(signature, _to_sign(facts, head, nonce, sealed))
        shared = own.seal_private.exchange(X25519PublicKey.from_public_bytes(head))
        aead = _aead(shared, head, _raw(own.seal_private.public_key()))
        return aead.decrypt(nonce, sealed, facts)
    except (InvalidSignature, InvalidTag, ValueError):
        raise SealError("cannot be opened") from None

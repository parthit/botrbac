"""Red team 2026-12-17: files on messages against someone who can write to the store but
has no ENCRYPTION_KEY. Their records, pieces and download links are signed with the key
name, so a piece copied over another attachment's, or a link written by hand, reads as
missing. The daily and held caps are counted atomically."""

import base64
import json
import threading

import pytest

from scoped_drive_mcp.bridge import Assistant, Mailbox, MailboxError, as_assistant
from scoped_drive_mcp.bridge.attachments import (
    ATTACHMENT_BYTES_PER_DAY,
    AttachmentRights,
    _download_key,
)
from scoped_drive_mcp.store import MemoryStore
from scoped_drive_mcp.store.wrappers import SignedStore, signing_key
from tests.mail import self_pair

KEY = base64.urlsafe_b64encode(bytes(range(32))).decode()
ALL = AttachmentRights(send=True, read=True)
VICTIM, ATTACKER = "victim@example.com", "mallory@example.com"
V1, V2 = Assistant("grant-v1", "V1"), Assistant("grant-v2", "V2")
M1, M2 = Assistant("grant-m1", "M1"), Assistant("grant-m2", "M2")


def _png(n: int, fill: bytes) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + fill * (n - 8)


def _world():
    inner = MemoryStore(clock=lambda: 1_700_000_000.0)
    store = SignedStore(inner, signing_key(KEY), require=True)
    box = Mailbox(
        store, base_url="https://rbac.example.com", clock=inner._clock, encryption_key=KEY
    )
    return inner, box, self_pair(box, V1, V2, email=VICTIM), self_pair(box, M1, M2, email=ATTACKER)


def _send(box, email, who, link, data: bytes) -> str:
    with as_assistant(who):
        sent = box.send_message(
            email,
            link,
            "a file",
            rights=ALL,
            attachments=[
                {
                    "filename": "f.png",
                    "mime_type": "image/png",
                    "content_base64": base64.b64encode(data).decode(),
                }
            ],
        )
    return str(sent["attachments"][0]["attachment_id"])


def test_pieces_copied_over_another_attachment_are_not_read() -> None:
    inner, box, vlink, mlink = _world()
    secret = _send(box, VICTIM, V1, vlink, _png(1_500_000, b"S"))
    mine = _send(box, ATTACKER, M1, mlink, _png(1_500_000, b"M"))
    for key in [k for k in inner._values if k.startswith(f"bridge:attpart:{secret}:")]:
        inner.set(f"bridge:attpart:{mine}:{key.rsplit(':', 1)[1]}", inner.get(key))
    with as_assistant(M2), pytest.raises(MailboxError):
        box.get_attachment(ATTACKER, mine, ALL, byte_offset=0)
    # Nor can the victim's record and pieces be swapped for the attacker's file.
    inner.set(f"bridge:att:{secret}", inner.get(f"bridge:att:{mine}"))
    with as_assistant(V2), pytest.raises(MailboxError):
        box.get_attachment(VICTIM, secret, ALL)


def test_a_download_link_written_into_the_store_does_not_open() -> None:
    inner, box, vlink, _ = _world()
    att = _send(box, VICTIM, V1, vlink, _png(2000, b"S"))
    record = {"a": att, "r": f"{VICTIM}#grant-v2", "e": 1_800_000_000, "s": "", "g": ["image"]}
    record["m"] = 10_000_000
    token = "A" * 32
    inner.set(_download_key(token), json.dumps(record))
    inner.set(f"bridge:attdl:{token}", json.dumps(record))
    with pytest.raises(MailboxError):
        box.open_download(token)


def test_a_download_link_is_not_kept_under_its_own_token() -> None:
    inner, box, vlink, _ = _world()
    att = _send(box, VICTIM, V1, vlink, _png(2000, b"S"))
    with as_assistant(V2):
        url = box.get_attachment(VICTIM, att, ALL)["download_url"]
    token = url.rsplit("/", 1)[1]
    assert not any(token in key for key in inner._values)


def test_sends_at_the_same_moment_cannot_pass_the_daily_cap() -> None:
    _, box, _, mlink = _world()
    data = _png(9 * 1024 * 1024, b"M")
    accepted: list[int] = []

    def one() -> None:
        try:
            _send(box, ATTACKER, M1, mlink, data)
            accepted.append(len(data))
        except MailboxError:
            pass

    threads = [threading.Thread(target=one) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(accepted) <= ATTACHMENT_BYTES_PER_DAY


@pytest.mark.parametrize("name", ["bridge:attdl:abc", "bridge:attpart:a:0", "bridge:att:a"])
def test_attachment_records_are_never_read_unsigned(name: str) -> None:
    """Even with REQUIRE_SIGNED_RECORDS off: these were signed from the day they existed."""
    inner = MemoryStore(clock=lambda: 1_700_000_000.0)
    loose = SignedStore(inner, signing_key(KEY), require=False)
    for key in (name, f"u:{VICTIM}:{name}"):
        inner.set(key, json.dumps({"forged": True}))
        assert loose.get(key) is None

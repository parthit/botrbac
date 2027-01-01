"""Views over a store: the key prefix, signed records and the per-person (actor) view."""

import base64
import hashlib
import hmac
import logging
import re
import time
from typing import Any

from ..auth import current_actor, require_actor
from ..jsontext import json_object
from ..observability import note_store_op
from . import page_reads
from .keys import (
    AGENT_ROLES_KEY,
    ALLOWLIST_KEY,
    API_KEY_ENDPOINTS_KEY,
    API_KEYS_KEY,
    EXTERNAL_ALLOWLIST_KEY,
    GMAIL_ALLOWLIST_KEY,
    GOOGLE_CALENDAR_ALLOWLIST_KEY,
    KEY_PREFIX,
    NOTION_ALLOWLIST_KEY,
    ONEDRIVE_ALLOWLIST_KEY,
    OUTLOOK_ALLOWLIST_KEY,
    OUTLOOK_CALENDAR_ALLOWLIST_KEY,
    TWITTER_ACTIONS_KEY,
    TWITTER_ALLOWLIST_KEY,
)
from .protocol import (
    Budget,
    HashValue,
    KeyValueStore,
    NewRow,
    Once,
    OverNote,
    Read,
    log_row,
    log_rows,
    read_many,
)

# One logger name for the whole package, which log searches use.
logger = logging.getLogger("botrbac_server.store")


class PrefixedStore:
    """Namespaces every key so the Redis database can be shared safely."""

    def __init__(self, inner: KeyValueStore, prefix: str = KEY_PREFIX):
        self.inner = inner
        self.prefix = prefix
        self.kind = getattr(inner, "kind", "custom")
        # The store that holds the full key. A person's view (`u:{email}:` on top of
        # this one) passes straight through, so page_reads.py sees each key once, whole.
        self._root = prefix == KEY_PREFIX

    def __getattr__(self, name: str) -> Any:
        method = getattr(self.inner, name)

        def run(key: str, *args: Any, **kwargs: Any) -> Any:
            note_store_op()
            return method(self.prefix + key, *args, **kwargs)

        if not self._root:
            return run
        if name not in page_reads.READS:

            def change(key: str, *args: Any, **kwargs: Any) -> Any:
                page_reads.changed(self.prefix + key)
                try:
                    return run(key, *args, **kwargs)
                finally:
                    # Again afterwards: a read that began before the change finished
                    # must not be kept either.
                    page_reads.changed(self.prefix + key)

            return change

        def read(key: str, *args: Any, **kwargs: Any) -> Any:
            # While a dashboard page is being built, a read it already made is not sent
            # again (page_reads.py). Everywhere else this is a plain call.
            if kwargs or not page_reads.active():
                return run(key, *args, **kwargs)
            named = page_reads.read_key(name, self.prefix + key, args)
            if named is None:
                return run(key, *args, **kwargs)
            return page_reads.read_through(named, lambda: run(key, *args))

        return read

    def scan_keys(self, prefix: str = "", kind: str | None = None) -> list[str]:
        """Every live key that starts with `prefix`, without this view's own prefix. Reads
        the whole key space, so only account erasure and key rotation use it."""
        note_store_op()
        found = self.inner.scan_keys(self.prefix + prefix, kind)  # type: ignore[attr-defined]
        return [key[len(self.prefix) :] for key in found]

    # The calls that name more than one key.
    def read_many(self, reads: list[Read]) -> list[str | None]:
        full = [(self.prefix + key, field) for key, field in reads]

        def run() -> list[str | None]:
            note_store_op()
            return read_many(self.inner, full)

        if not self._root or not page_reads.active():
            return run()
        named = page_reads.read_key("read_many", full, ())
        return run() if named is None else list(page_reads.read_through(named, run))

    def log_row(
        self,
        key: str,
        value: str,
        max_items: int,
        *,
        once: Once | None = None,
        budgets: tuple[Budget, ...] = (),
        over: OverNote | None = None,
    ) -> str:
        note_store_op()
        if self._root:
            page_reads.changed()
        return log_row(
            self.inner,
            self.prefix + key,
            value,
            max_items,
            once=None if once is None else (self.prefix + once[0], once[1]),
            budgets=tuple((self.prefix + counter, ex, limit) for counter, ex, limit in budgets),
            over=None if over is None else (self.prefix + over[0], over[1]),
        )

    def log_rows(self, rows: list[NewRow], ex: int, also: HashValue | None = None) -> list[bool]:
        note_store_op()
        if self._root:
            page_reads.changed()
        at = self.prefix.__add__
        full = [(at(once), mark, tuple(map(at, keys)), row) for once, mark, keys, row in rows]
        return log_rows(self.inner, full, ex, also and (at(also[0]), *also[1:]))


# ---- signed records ---------------------------------------------------------
#
# The records that decide who may reach what: allowlist and Sharing entries, connected
# apps (grants, roles, access and refresh tokens, codes) and pairings. Each is stored
# with an HMAC over its key, its hash field and its value, made with a key derived from
# ENCRYPTION_KEY. Someone who can write to the store but does not have that key cannot
# add one or move one to another person's keys. It does not stop them deleting a
# record, or putting back an older value they copied from the same place, so the code
# that reads these records must not treat a missing one as permission.
SIGNED_MARK = "s1."
_MAC_LENGTH = 43  # urlsafe base64 of 32 bytes, without padding
_MAC_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
_SIGNED_HASHES = frozenset(
    {
        ALLOWLIST_KEY,
        EXTERNAL_ALLOWLIST_KEY,
        NOTION_ALLOWLIST_KEY,
        ONEDRIVE_ALLOWLIST_KEY,
        TWITTER_ALLOWLIST_KEY,
        TWITTER_ACTIONS_KEY,
        GMAIL_ALLOWLIST_KEY,
        GOOGLE_CALENDAR_ALLOWLIST_KEY,
        OUTLOOK_ALLOWLIST_KEY,
        OUTLOOK_CALENDAR_ALLOWLIST_KEY,
        AGENT_ROLES_KEY,
        # Keys: where a saved API key may be sent, and which endpoints pass.
        API_KEYS_KEY,
        API_KEY_ENDPOINTS_KEY,
        # The Vault (item_vault.py): each item's facts, among them whether it is paused,
        # when it ends and how many reads it has left.
        "items:index",
        # People whose sent files this person's assistants may open without being asked.
        "drops:trusted",
        # Where events are posted, what wakes an assistant, and how much it may use
        # (docs/design/handoffs-and-events.md). None of the four is ever read unsigned.
        "events:subs",
        "clocks",
        "monitors",
        "limits",
    }
)
# Single records signed like the hashes above. `drops:folder` is the one folder a saved
# held file may be written into: the whole allowlist of the save guard.
# `site:notice` is what every page shows from the admin (site_notice.py).
_SIGNED_KEYS = frozenset({"drops:folder", "site:notice"})
# Mail and held files: who a message is for, and which pieces are a held file. The text
# and the pieces are encrypted, but the server decrypts them for whoever the record
# names, so the record itself must be one a store writer cannot rewrite or copy to
# another person's keys.
_SIGNED_CONTENT_HASHES = frozenset({"drops:index"})
_SIGNED_CONTENT_PREFIXES = ("bridge:msg:", "drops:part:")
# Records of those kinds (and `drops:folder`) written before they were signed are read
# until this moment even when REQUIRE_SIGNED_RECORDS is on, so mail and held files in
# flight at the upgrade are not lost. Mail lives 14 days and a held file DROP_HOLD_HOURS,
# so every such record has expired well before it. 2027-01-15T00:00:00Z.
UNSIGNED_CONTENT_UNTIL = 1799971200
_HANDOFF_PREFIXES = (
    "handoff:rec:",
    "handoff:part:",
    "handoff:invite:",
    "handoff:list:",
    "handoff:tasks:",
    "handoff:key:",
)
_SIGNED_PREFIXES = (
    *_SIGNED_CONTENT_PREFIXES,
    "oauth:",
    "bridge:link:",
    "bridge:appr:",
    "bridge:peer:",
    "bridge:user:",
    "bridge:invite:",
    "bridge:selfclaim:",
    # The Vault's encrypted values: signed under their own key, so one cannot be moved.
    "items:value:",
    # Bot RBAC Terminal: roles, terminals, their tokens, revoked sessions, settings.
    "term:roles:",
    "term:terminal:",
    "term:terminals:",
    "term:device:",
    "term:usercode:",
    "term:at:",
    "term:rt:",
    "term:revoked:",
    # A blocked call the person is asked about, and their answer (terminal/approvals.py).
    "term:requests:",
    "term:answered:",
    # Whether commands are recorded: a store writer must not be able to switch it on.
    "term:settings:",
    # Where audit rows are posted, and whether commands go with them.
    "term:webhook:",
    # A request from a paired person (peer_requests.py): it names who would get access.
    "peerreq:",
    # A question between two people (asks.py): who it is from and for, how far it got, and
    # the file list that may read it. Never read unsigned.
    "bridge:ask:",
    # Files on messages (bridge/attachments.py): the record of each file, its encrypted
    # pieces and its download links. Signed with the key name, so a piece or a record
    # copied over another attachment's, or a link written by hand, reads as missing.
    # Never read unsigned: none were signed before, and those are refused.
    "bridge:att:",
    "bridge:attpart:",
    "bridge:attdl:",
    # A file one assistant passed another (bridge/passing.py): it opens that file.
    "bridge:passed:",
    # Organizations (orgs.py): who is above whom, who joined, and which computers count.
    # They decide who may see whose activity. Never read unsigned.
    "org:rec:",
    "org:of:",
    "org:term:",
    # Which Google account an address belongs to (tenancy.py): it decides who may sign in.
    "acct:sub:",
    # Tasks: who holds one, and which files it names.
    "tasks:",
    # Handoffs: the record is the grant (handoffs/), so it is what a store writer must not
    # be able to write. Also the pieces, invites, shared lists and computers' keys.
    *_HANDOFF_PREFIXES,
)
_TENANT_PREFIX = re.compile(r"^u:[^:]+:")
# A tenant email becomes part of `u:{email}:`, so it may not hold the ':' delimiter (the
# prefix would end early and `signs()` would read the rest as the record name), nor
# whitespace, control characters or Redis glob characters.
_TENANT_EMAIL = re.compile(r"^[^@:\s\x00-\x1f\x7f*?\[\]\\]+@[^@:\s\x00-\x1f\x7f*?\[\]\\]+\Z")


def usable_email(email: object) -> bool:
    """Whether `email` can name one person's records (see `tenant_prefix`)."""
    return isinstance(email, str) and bool(_TENANT_EMAIL.fullmatch(email))


def tenant_prefix(email: str) -> str:
    """`u:{email}:` for one person's keys. Refuses an address that could break the prefix."""
    if not isinstance(email, str) or not _TENANT_EMAIL.fullmatch(email):
        raise ValueError("not a usable account address")
    return f"u:{email}:"


def signs(key: str) -> bool:
    """Whether `key` (as seen below the `sdm:` prefix) holds a signed record."""
    name = _TENANT_PREFIX.sub("", key, count=1)
    return (
        name in _SIGNED_HASHES
        or name in _SIGNED_KEYS
        or name in _SIGNED_CONTENT_HASHES
        or name.startswith(_SIGNED_PREFIXES)
    )


# Records that were signed from the day they existed: refused unsigned even with
# REQUIRE_SIGNED_RECORDS off, so a hand-written download link or a swapped piece of a
# file never reads as real.
_NEVER_UNSIGNED_PREFIXES = (
    "bridge:att:",
    "bridge:attpart:",
    "bridge:attdl:",
    "bridge:passed:",
    "bridge:ask:",
    "term:requests:",
    "term:answered:",
    "items:",
    "org:",
    "oauth:org:",
    "events:subs",
    "clocks",
    "monitors",
    "limits",
    "tasks:",
    *_HANDOFF_PREFIXES,
)


def _never_unsigned(key: str) -> bool:
    return _TENANT_PREFIX.sub("", key, count=1).startswith(_NEVER_UNSIGNED_PREFIXES)


def _unsigned_still_read(key: str, now: float) -> bool:
    """Whether an unsigned `key` is one of the kinds signed only since mail and held
    files were, and the time for reading those unsigned has not run out."""
    if now >= UNSIGNED_CONTENT_UNTIL:
        return False
    name = _TENANT_PREFIX.sub("", key, count=1)
    return (
        name == "drops:folder"
        or name in _SIGNED_CONTENT_HASHES
        or name.startswith(_SIGNED_CONTENT_PREFIXES)
    )


class KeyRing(str):
    """ENCRYPTION_KEY, together with the keys it replaced (ENCRYPTION_KEY_PREVIOUS).

    It is the current key wherever a string is expected, so everything that encrypts or
    signs does it with the current key. What opens a record (`purpose_fernet`,
    `ring_fernet`, SignedStore, the Blob pieces) also tries `previous`, newest first.
    With no previous key nothing but the current one opens anything."""

    previous: tuple[str, ...]

    def __new__(cls, current: str, previous: tuple[str, ...] = ()) -> "KeyRing":
        # As it was given: what is derived from it must not change with this class.
        ring = super().__new__(cls, current)
        ring.previous = tuple(
            key
            for key in dict.fromkeys(k.strip() for k in previous)
            if key and key != current.strip()
        )
        return ring


def previous_keys(encryption_key: str) -> tuple[str, ...]:
    """The keys `encryption_key` replaced, newest first; none for a plain string."""
    return encryption_key.previous if isinstance(encryption_key, KeyRing) else ()


def signing_key(encryption_key: str) -> bytes:
    return hmac.new(
        encryption_key.strip().encode(), b"botrbac record signing v1", hashlib.sha256
    ).digest()


def purpose_fernet(encryption_key: str, purpose: str) -> Any:
    """A Fernet made from ENCRYPTION_KEY for one use only (`purpose` names it).

    The Drive sign-in vault uses ENCRYPTION_KEY itself. Everything else that encrypts
    gets its own derived key, so no other feature can be made to decrypt a vault record,
    or to produce one, for someone who can write to the store.
    """
    from cryptography.fernet import Fernet, MultiFernet

    def derived(key: str) -> Fernet:
        digest = hmac.new(
            key.strip().encode(),
            f"botrbac {purpose} encryption v1".encode(),
            hashlib.sha256,
        ).digest()
        return Fernet(base64.urlsafe_b64encode(digest))

    current, older = derived(encryption_key), previous_keys(encryption_key)
    return MultiFernet([current, *map(derived, older)]) if older else current


def ring_fernet(encryption_key: str) -> Any:
    """ENCRYPTION_KEY used as it is (the sign-in vault), which also opens what the keys
    it replaced encrypted."""
    from cryptography.fernet import Fernet, MultiFernet

    current, older = Fernet(encryption_key.strip().encode()), previous_keys(encryption_key)
    if not older:
        return current
    return MultiFernet([current, *(Fernet(key.encode()) for key in older)])


def _looks_signed(raw: str) -> bool:
    """`s1.<43 characters>.<value>`. A value from before signing that merely starts with
    `s1.` (an address such as s1.smith@example.com) is not mistaken for a signed one."""
    head = len(SIGNED_MARK) + _MAC_LENGTH
    return (
        raw.startswith(SIGNED_MARK)
        and len(raw) > head
        and raw[head] == "."
        and all(ch in _MAC_CHARS for ch in raw[len(SIGNED_MARK) : head])
    )


class SignedStore:
    """Signs the records `signs()` names on the way in and checks them on the way out.

    A record whose signature does not match is treated as missing. An unsigned record is
    accepted until `require` is on (REQUIRE_SIGNED_RECORDS), and is treated as missing
    after that. Reading never writes: records from before signing are signed by
    `sign_existing_records`, one compare-and-swap each, so a change made at the same
    moment is never undone. Every other key passes straight through."""

    def __init__(
        self,
        inner: KeyValueStore,
        key: bytes,
        *,
        require: bool = False,
        previous: tuple[bytes, ...] = (),
    ):
        self.inner = inner
        self.kind = getattr(inner, "kind", "custom")
        self.require = require
        self._key = key
        # Signing keys made from ENCRYPTION_KEY_PREVIOUS: they check, and never sign.
        self._previous = previous
        self.refused = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def key_id(self) -> str:
        """A short id of the signing key, safe to store in the open. A record can carry it
        to say which key signed it, so one signed under an earlier ENCRYPTION_KEY can be
        told apart from one that was tampered with. It reveals nothing about the key."""
        digest = hmac.new(self._key, b"botrbac signing key id v1", hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest[:9]).decode()

    def _mac(self, key: str, field: str | None, value: str, by: bytes | None = None) -> str:
        message = "\x00".join((key, field or "", value)).encode()
        digest = hmac.new(self._key if by is None else by, message, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()

    def _signed_by_earlier(self, key: str, field: str | None, mac: str, value: str) -> bool:
        return any(
            hmac.compare_digest(mac.encode(), self._mac(key, field, value, old).encode())
            for old in self._previous
        )

    def resign(self, key: str, field: str | None, raw: str) -> str | None:
        """`raw` signed with the current key, when it holds a good signature made with an
        earlier one (ENCRYPTION_KEY_PREVIOUS); None when there is nothing to do."""
        if not signs(key) or not _looks_signed(raw):
            return None
        mac, _, value = raw[len(SIGNED_MARK) :].partition(".")
        if hmac.compare_digest(mac.encode(), self._mac(key, field, value).encode()):
            return None
        if not self._signed_by_earlier(key, field, mac, value):
            return None
        return self._seal(key, field, value)

    def _seal(self, key: str, field: str | None, value: str) -> str:
        return f"{SIGNED_MARK}{self._mac(key, field, value)}.{value}"

    def _open(self, key: str, field: str | None, raw: Any) -> str | None:
        """The value, or None when the record is refused."""
        if not isinstance(raw, str):
            return raw
        if _looks_signed(raw):
            mac, _, value = raw[len(SIGNED_MARK) :].partition(".")
            if hmac.compare_digest(mac.encode(), self._mac(key, field, value).encode()):
                return value
            if self._signed_by_earlier(key, field, mac, value):
                return value
            self.refused += 1
            logger.warning("stored record failed its signature check and was ignored")
            return None
        if (self.require and not _unsigned_still_read(key, time.time())) or _never_unsigned(key):
            self.refused += 1
            logger.warning("unsigned stored record ignored (REQUIRE_SIGNED_RECORDS is on)")
            return None
        return raw

    # For the rotation pass (key_rotation.py), which works on records as they are stored.
    def ring_id(self) -> str:
        """Which keys are in use, current and previous, safe to store in the open."""
        digests = b"".join(
            hmac.new(key, b"botrbac signing key id v1", hashlib.sha256).digest()
            for key in (self._key, *self._previous)
        )
        return hashlib.sha256(digests).hexdigest()[:24]

    @staticmethod
    def is_signed(raw: str) -> bool:
        return _looks_signed(raw)

    def sealed(self, key: str, field: str | None, value: str) -> str:
        return self._seal(key, field, value)

    def verified(self, key: str, field: str | None, raw: str) -> str | None:
        """What `raw` says. None for a signed record whose signature no key matches."""
        if not signs(key) or not _looks_signed(raw):
            return raw
        mac, _, value = raw[len(SIGNED_MARK) :].partition(".")
        good = hmac.compare_digest(mac.encode(), self._mac(key, field, value).encode())
        return value if good or self._signed_by_earlier(key, field, mac, value) else None

    def get(self, key: str) -> str | None:
        raw = self.inner.get(key)
        if raw is None or not signs(key):
            return raw
        return self._open(key, None, raw)

    def getdel(self, key: str) -> str | None:
        if not signs(key):
            return self.inner.getdel(key)
        # Checked before it is taken, so a record that is refused is left where it is.
        raw = self.inner.get(key)
        if raw is None or self._open(key, None, raw) is None:
            return None
        taken = self.inner.getdel(key)
        if taken is None:
            return None  # someone else took it first
        return self._open(key, None, taken)

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        stored = self._seal(key, None, value) if signs(key) else value
        if ex is None:
            self.inner.set(key, stored)
        else:
            self.inner.set(key, stored, ex=ex)

    def set_if_absent(self, key: str, value: str, ex: int) -> bool:
        stored = self._seal(key, None, value) if signs(key) else value
        return self.inner.set_if_absent(key, stored, ex=ex)

    def hset(self, key: str, field: str, value: str) -> None:
        self.inner.hset(key, field, self._seal(key, field, value) if signs(key) else value)

    def hget(self, key: str, field: str) -> str | None:
        raw = self.inner.hget(key, field)
        if raw is None or not signs(key):
            return raw
        return self._open(key, field, raw)

    def hgetall(self, key: str) -> dict[str, str]:
        rows = self.inner.hgetall(key)
        if not signs(key):
            return rows
        out: dict[str, str] = {}
        for name, raw in rows.items():
            value = self._open(key, name, raw)
            if value is not None:
                out[name] = value
        return out

    def read_many(self, reads: list[Read]) -> list[str | None]:
        """Each value checked exactly as `get` and `hget` check it."""
        raws = read_many(self.inner, reads)
        return [
            raw if raw is None or not signs(key) else self._open(key, field, raw)
            for (key, field), raw in zip(reads, raws, strict=True)
        ]

    def log_row(
        self,
        key: str,
        value: str,
        max_items: int,
        *,
        once: Once | None = None,
        budgets: tuple[Budget, ...] = (),
        over: OverNote | None = None,
    ) -> str:
        """Passed on as it is. It writes rows and counters unsealed, so it is refused for
        a key whose records are signed."""
        touched = [key, *(k for k, _ in filter(None, (once, over))), *(b[0] for b in budgets)]
        if any(signs(name) for name in touched):
            raise ValueError("log_row cannot write a signed record")
        return log_row(self.inner, key, value, max_items, once=once, budgets=budgets, over=over)

    def log_rows(self, rows: list[NewRow], ex: int, also: HashValue | None = None) -> list[bool]:
        """Passed on as it is, and refused for a signed key as `log_row` is."""
        touched = [key for once, _, lists, _ in rows for key in (once, *lists)]
        if any(signs(name) for name in (*touched, *(also or ())[:1])):
            raise ValueError("log_rows cannot write a signed record")
        return log_rows(self.inner, rows, ex, also)

    def replace_raw(self, key: str, raw: str, new: str) -> bool:
        """Replace the stored record only if it is still exactly `raw`, as stored and
        whether or not it verifies, with `new` signed. For a record signed under an
        earlier key, which `replace` cannot match. False when it changed meanwhile."""
        return self.inner.swap(key, raw, self._seal(key, None, new) if signs(key) else new)

    def replace(self, key: str, old: str | None, new: str) -> bool:
        """Change a string from `old` to `new` only if it still says `old`. Keeps its expiry.
        False when it changed meanwhile. `old` None: only if `get` still finds none, which
        is also so for a record that is refused, and that one is replaced."""
        if not signs(key):
            # Read as `get` reads it: a record of a kind that is never signed is not
            # refused for having no signature.
            return self.inner.swap(key, old, new)
        raw = self.inner.get(key)
        if (None if raw is None else self._open(key, None, raw)) != old:
            return False
        return self.inner.swap(key, raw, self._seal(key, None, new))

    def hreplace(self, key: str, field: str, old: str | None, new: str) -> bool:
        """`replace` for one field of a hash."""
        swap = getattr(self.inner, "hswap", None)
        if swap is None:
            return False
        if not signs(key):
            return bool(swap(key, field, old, new))  # as `replace`: never refused as unsigned
        raw = self.inner.hget(key, field)
        if (None if raw is None else self._open(key, field, raw)) != old:
            return False
        return bool(swap(key, field, raw, self._seal(key, field, new)))

    def sign_in_place(self, key: str, field: str | None = None) -> str:
        """Sign one record from before signing. "signed", "already", "missing", or
        "failed" when it changed at that moment or this store cannot swap."""
        raw = self.inner.get(key) if field is None else self.inner.hget(key, field)
        if raw is None:
            return "missing"
        if _looks_signed(raw):
            return "already"
        sealed = self._seal(key, field, raw)
        try:
            if field is None:
                done = self.inner.swap(key, raw, sealed)
            else:
                swap = getattr(self.inner, "hswap", None)
                done = swap is not None and swap(key, field, raw, sealed)
        except Exception:
            logger.warning("could not sign a stored record in place", exc_info=True)
            done = False
        return "signed" if done else "failed"


def sign_existing_records(
    store: Any, people: list[str], admin_email: str | None
) -> tuple[int, int]:
    """Sign every record from before signing. Returns (signed, could not be signed).

    Run from the admin page before REQUIRE_SIGNED_RECORDS is turned on, and again until
    the second number is 0: a record that changed at the moment it was being signed is
    left for the next run. Authorization codes and other records that live for minutes
    are left out."""
    if not isinstance(store, SignedStore):
        return 0, 0
    tally = {"signed": 0, "failed": 0}

    def sign(key: str, field: str | None = None) -> None:
        outcome = store.sign_in_place(key, field)
        if outcome in tally:
            tally[outcome] += 1

    def sign_hash(key: str) -> list[str]:
        fields = list(store.inner.hgetall(key))
        for name in fields:
            sign(key, name)
        return fields

    for email in dict.fromkeys([*people, *([admin_email] if admin_email else [])]):
        if email != admin_email and not _TENANT_EMAIL.fullmatch(email):
            continue
        prefix = "" if email == admin_email else tenant_prefix(email)
        sign_hash(prefix + ALLOWLIST_KEY)
        sign_hash(prefix + EXTERNAL_ALLOWLIST_KEY)
        for name in _SIGNED_KEYS:
            sign(prefix + name)
        for link_id in sign_hash(f"bridge:user:{email}"):
            sign(f"bridge:link:{link_id}")
            sign_hash(f"bridge:appr:{link_id}")
            sign(f"bridge:peer:{link_id}")
            sign(f"bridge:selfclaim:{link_id}")
            try:
                code = json_object(store.get(f"bridge:link:{link_id}") or "{}").get("invite_code")
            except (ValueError, AttributeError):
                code = None
            if isinstance(code, str) and code:
                sign(f"bridge:invite:{code}")
    sign_hash("oauth:clients")
    for grant_id in sign_hash("oauth:grants"):
        for name in ("role", "rolechosen", "seen", "revoked"):
            sign(f"oauth:{name}:{grant_id}")
        try:
            grant = json_object(store.hget("oauth:grants", grant_id) or "{}")
        except ValueError:
            continue
        for digest in grant.get("access_hashes") or []:
            sign(f"oauth:at:{digest}")
        if grant.get("refresh_hash"):
            sign(f"oauth:rt:{grant['refresh_hash']}")
    return tally["signed"], tally["failed"]


class ActorStore:
    """Routes each call to the admin's legacy keys or to `u:{email}:`.

    The actor comes from `current_actor`. When it is unset, or it is the admin, keys stay
    where they are today (`allowlist`, `vault:...`). Other people get a prefix on this
    already-prefixed store, so the full key is `sdm:u:eve@example.com:allowlist`.

    With `strict` an unset actor raises instead (NoActorError): the running app uses it,
    so a path that forgot to say whose data it is after cannot read the admin's.
    """

    def __init__(self, inner: KeyValueStore, admin_email: str | None, *, strict: bool = False):
        self.inner = inner
        self.admin_email = admin_email
        self.strict = strict
        self.kind = getattr(inner, "kind", "custom")

    def _key(self, key: str) -> str:
        actor = require_actor() if self.strict else current_actor.get()
        if not actor or actor == self.admin_email:
            return key
        return tenant_prefix(actor) + key

    def hreplace(self, key: str, field: str, old: str | None, new: str) -> bool:
        """Change one hash field from `old` to `new` only if it still says `old`. False
        when it changed meanwhile, or the store below cannot do that in one step."""
        # `hreplace` first: on a signing store it checks and signs, `hswap` would not.
        for name in ("hreplace", "hswap"):
            swap = getattr(self.inner, name, None)
            if swap is not None:
                return bool(swap(self._key(key), field, old, new))
        return False

    def get(self, key: str) -> str | None:
        return self.inner.get(self._key(key))

    def getdel(self, key: str) -> str | None:
        return self.inner.getdel(self._key(key))

    def swap(self, key: str, old: str | None, new: str) -> bool:
        """Change a string from `old` to `new` only if it still says `old`."""
        # `replace` first: on a signing store it checks and signs, `swap` would not.
        replace = getattr(self.inner, "replace", None) or self.inner.swap
        return bool(replace(self._key(key), old, new))

    def replace_list(self, key: str, items: list[str]) -> None:
        self.inner.replace_list(self._key(key), items)

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.inner.set(self._key(key), value, ex=ex)

    def delete(self, key: str) -> None:
        self.inner.delete(self._key(key))

    def hset(self, key: str, field: str, value: str) -> None:
        self.inner.hset(self._key(key), field, value)

    def hget(self, key: str, field: str) -> str | None:
        return self.inner.hget(self._key(key), field)

    def hgetall(self, key: str) -> dict[str, str]:
        return self.inner.hgetall(self._key(key))

    def hdel(self, key: str, field: str) -> None:
        self.inner.hdel(self._key(key), field)

    def lpush(self, key: str, value: str) -> None:
        self.inner.lpush(self._key(key), value)

    def ltrim(self, key: str, start: int, stop: int) -> None:
        self.inner.ltrim(self._key(key), start, stop)

    def lrange(self, key: str, start: int, stop: int) -> list[str]:
        return self.inner.lrange(self._key(key), start, stop)

    def lrem(self, key: str, value: str) -> int:
        return int(self.inner.lrem(self._key(key), value))

    def lreplace(self, key: str, old: str, new: str) -> int:
        return int(self.inner.lreplace(self._key(key), old, new))

    def ldrop_expired(self, key: str, now: int) -> int:
        return int(self.inner.ldrop_expired(self._key(key), now))

    def incr(self, key: str, ex: int, by: int = 1) -> int:
        return int(self.inner.incr(self._key(key), ex, by))

    def set_if_absent(self, key: str, value: str, ex: int) -> bool:
        return bool(self.inner.set_if_absent(self._key(key), value, ex))

    def read_many(self, reads: list[Read]) -> list[str | None]:
        return read_many(self.inner, [(self._key(key), field) for key, field in reads])

    def log_row(
        self,
        key: str,
        value: str,
        max_items: int,
        *,
        once: Once | None = None,
        budgets: tuple[Budget, ...] = (),
        over: OverNote | None = None,
    ) -> str:
        return log_row(
            self.inner,
            self._key(key),
            value,
            max_items,
            once=None if once is None else (self._key(once[0]), once[1]),
            budgets=tuple((self._key(counter), ex, limit) for counter, ex, limit in budgets),
            over=None if over is None else (self._key(over[0]), over[1]),
        )

    def log_rows(self, rows: list[NewRow], ex: int, also: HashValue | None = None) -> list[bool]:
        at = self._key
        full = [(at(once), mark, tuple(map(at, keys)), row) for once, mark, keys, row in rows]
        return log_rows(self.inner, full, ex, also and (at(also[0]), *also[1:]))

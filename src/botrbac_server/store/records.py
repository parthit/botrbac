"""What is kept in a person's store: the allowlist, encrypted tokens, the activity log, first
reads and hidden files."""

import hashlib
import heapq
import json
import logging
import secrets
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, ClassVar

from ..auth import current_actor
from ..jsontext import json_object
from ..request_memo import DRIVE_SIGN_IN, forget
from . import page_reads
from .change import change_field
from .keys import (
    ACCESS_EDIT,
    ACCESS_READ,
    ACTIVITY_CHANGES_KEY,
    ACTIVITY_KEY,
    ACTIVITY_MAX,
    ALLOWLIST_KEY,
    BOT_TOKEN_KEY,
    GMAIL_EPOCH_KEY,
    GMAIL_TOKEN_KEY,
    GOOGLE_CALENDAR_EPOCH_KEY,
    GOOGLE_CALENDAR_TOKEN_KEY,
    GUEST_ROW_EVERY,
    NOTION_EPOCH_KEY,
    NOTION_TOKEN_KEY,
    ONEDRIVE_EPOCH_KEY,
    ONEDRIVE_TOKEN_KEY,
    OUTLOOK_CALENDAR_EPOCH_KEY,
    OUTLOOK_CALENDAR_TOKEN_KEY,
    OUTLOOK_EPOCH_KEY,
    OUTLOOK_TOKEN_KEY,
    OWNER_ENDED_KEY,
    OWNER_TOKEN_KEY,
    TWITTER_EPOCH_KEY,
    TWITTER_TOKEN_KEY,
)
from .protocol import Budget, KeyValueStore, Once, OverNote, log_row, utc_now
from .wrappers import ring_fernet

# One logger name for the whole package, which log searches use.
logger = logging.getLogger("botrbac_server.store")

# ---- allowlist -------------------------------------------------------------


# AllowEntry.source: added by syncing who the person follows on X.
SOURCE_FOLLOWS = "follows"

# AllowEntry.until: every assistant. A tag is hex, so no assistant can be called this.
ALL_ASSISTANTS = "*"
# AllowEntry.end_for: sorts after every ISO time.
NEVER_ENDS = "~"


@dataclass(frozen=True)
class AllowEntry:
    id: str
    name: str
    mime_type: str
    permission_id: str | None
    granted_at: str = field(default_factory=utc_now)
    request_id: str | None = None
    # The bot address `permission_id` belongs to; None when no Drive share was made.
    shared_with: str | None = None
    # Only set on external entries: who may read it. AUDIENCE_LINKED (or None, from rows
    # written before audiences existed) is every paired person; a tuple names the people.
    audience: str | tuple[str, ...] | None = None
    # Only on external entries: when this share stops working (ISO UTC), or None.
    expires_at: str | None = None
    # Only on external entries: "read" (default), or "edit" to let the people who can see it
    # have their assistants create, edit and rename inside it (never trash or move).
    access: str = "read"
    # Only on X accounts: SOURCE_FOLLOWS when syncing who the person follows added it, so a
    # later sync may take it off again. None is one the person chose, which a sync keeps.
    source: str | None = None
    # Only on the person's own lists: the assistants that may use it, by tag
    # (auth.assistant_tag). None, as in every row from before this was kept, is all of them.
    only: tuple[str, ...] | None = None
    # Only on the person's own lists: who else may use it, and when that stops, as pairs of a
    # tag (or ALL_ASSISTANTS) and an ISO UTC time. An item that has only these has `only` ().
    until: tuple[tuple[str, str], ...] = ()

    def to_json(self) -> str:
        data = asdict(self)
        data["until"] = dict(self.until)
        if isinstance(self.audience, tuple):
            data["audience"] = list(self.audience)
        return json.dumps(data, separators=(",", ":"))

    @property
    def for_everyone(self) -> bool:
        return not isinstance(self.audience, tuple)

    def expired(self, now: str | None = None) -> bool:
        return bool(self.expires_at) and str(self.expires_at) <= (now or utc_now())

    def editable_by(self, guest: str | None, now: str | None = None) -> bool:
        return self.access == ACCESS_EDIT and self.readable_by(guest, now)

    def readable_by(self, guest: str | None, now: str | None = None) -> bool:
        """Whether `guest` (a paired person) may read this external entry right now. No
        guest means nobody: a caller that forgot to say who is reading gets nothing."""
        if not guest or self.expired(now):
            return False
        return self.for_everyone or guest.strip().lower() in self.audience  # type: ignore[operator]

    def open_to(self, assistant: str | None) -> bool:
        """Whether this assistant may use this entry. No assistant named means only what is
        open to all of them: a caller that forgot to say who is asking gets no more."""
        return self.end_for(assistant or ALL_ASSISTANTS) > utc_now()

    def end_for(self, assistant: str) -> str:
        """When this assistant's use of the entry stops (ISO UTC): NEVER_ENDS when it goes on
        until the person removes the item, "" when it has none."""
        if self.only is None or assistant in self.only:
            return NEVER_ENDS
        ends = dict(self.until)
        return max(ends.get(ALL_ASSISTANTS, ""), ends.get(assistant, ""))

    def covers(self, only: tuple[str, ...] | None, end: str | None = None) -> bool:
        """Whether everyone `only` names may use this entry (None: every assistant): now, or
        with `end` for at least as long as that."""
        who = (ALL_ASSISTANTS,) if only is None else only
        if end is not None:
            return all(self.end_for(tag) >= end for tag in who)
        now = utc_now()
        return all(self.end_for(tag) > now for tag in who)

    def covers_all_of(self, other: "AllowEntry") -> bool:
        """Whether everyone who may use `other` may use this one too, for at least as long."""
        return self.covers(other.only, NEVER_ENDS) and all(
            self.end_for(tag) >= end for tag, end in other.until
        )

    def in_use(self) -> bool:
        """False when nobody is left who may use it: every end has passed."""
        now = utc_now()
        return self.only is None or bool(self.only) or any(end > now for _tag, end in self.until)

    def opened_to(self, only: tuple[str, ...] | None, end: str | None = None) -> "AllowEntry":
        """This entry with the assistants in `only` (None: all of them) let in too, until
        `end` or for good. Nobody who has it gets less."""
        if self.covers(only, end or NEVER_ENDS):
            return self
        if end is not None:
            now = utc_now()
            ends = {tag: old for tag, old in self.until if old > now}
            for tag in (ALL_ASSISTANTS,) if only is None else only:
                ends[tag] = max(end, ends.get(tag, ""))
            return replace(self, until=tuple(sorted(ends.items())))
        if only is None:
            return replace(self, only=None, until=())
        both = tuple(sorted({*(self.only or ()), *only}))
        return replace(
            self, only=both, until=tuple((tag, old) for tag, old in self.until if tag not in both)
        )

    @classmethod
    def from_json(cls, raw: str) -> "AllowEntry":
        data = json_object(raw)
        return cls(
            id=str(data["id"]),
            name=str(data.get("name", "")),
            mime_type=str(data.get("mime_type", "")),
            permission_id=data.get("permission_id"),
            granted_at=str(data.get("granted_at", "")),
            request_id=data.get("request_id"),
            shared_with=data.get("shared_with"),
            audience=_audience(data.get("audience")),
            expires_at=data.get("expires_at") or None,
            access=ACCESS_EDIT if data.get("access") == ACCESS_EDIT else ACCESS_READ,
            source=SOURCE_FOLLOWS if data.get("source") == SOURCE_FOLLOWS else None,
            only=_only(data.get("only")),
            until=_until(data.get("until")),
        )


def _only(value: Any) -> tuple[str, ...] | None:
    """Unreadable names nobody, never everybody."""
    if value is None:
        return None
    if not isinstance(value, list | tuple):
        return ()
    return tuple(sorted({v for v in value if isinstance(v, str) and v}))


def _until(value: Any) -> tuple[tuple[str, str], ...]:
    """What does not read as a time lets nobody in."""
    if not isinstance(value, dict):
        return ()
    found = []
    for tag, end in value.items():
        try:
            when = datetime.fromisoformat(end).astimezone(UTC)
        except (ValueError, TypeError, OverflowError):
            continue
        found.append((str(tag), when.isoformat(timespec="seconds")))
    return tuple(sorted(found))


def _audience(value: Any) -> str | tuple[str, ...] | None:
    if isinstance(value, list | tuple):
        return tuple(sorted({str(v).strip().lower() for v in value if str(v).strip()}))
    return value if value is None else str(value)


# Fields of a list's hash that are not entries: `kept:{id}` is an item the owner took out
# of a folder on that list. A Drive id never holds a colon, so the two cannot collide.
KEPT_OUT_FIELD = "kept:"


@dataclass(frozen=True)
class KeptOutEntry:
    id: str
    name: str
    mime_type: str
    since: str = field(default_factory=utc_now)

    def to_json(self) -> str:
        # No "id" in the record: the field name carries it. (A version of this code from
        # before kept-out items would skip such a record instead of reading it as an entry.)
        data = {"kept": True, "name": self.name, "mime_type": self.mime_type, "since": self.since}
        return json.dumps(data, separators=(",", ":"))

    @classmethod
    def from_json(cls, file_id: str, raw: str) -> "KeptOutEntry":
        try:
            data = json_object(raw)
            return cls(
                id=file_id,
                name=str(data.get("name", "")),
                mime_type=str(data.get("mime_type", "")),
                since=str(data.get("since", "")),
            )
        except (ValueError, AttributeError, TypeError):
            # Unreadable, but someone kept this id out: it stays out.
            return cls(id=file_id, name="", mime_type="", since="")


class KeptOut:
    """Items the owner took out of a folder that is on a list: the folder stays on the
    list, and these (with everything inside them) are refused all the same.

    One per list (`Allowlist.kept_out`), stored in the list's own hash, so the list and
    what is kept out of it are read together in one round trip and never disagree, and
    the records are signed and copied with the list's. A store writer cannot add one or
    move one to another person. They can still delete one; the item is then reachable
    again through the folder its owner allowed, and through nothing else.
    """

    def __init__(self, store: KeyValueStore, key: str):
        self.store = store
        self.key = key

    def entries(self) -> dict[str, KeptOutEntry]:
        out: dict[str, KeptOutEntry] = {}
        for name, raw in self.store.hgetall(self.key).items():
            if name.startswith(KEPT_OUT_FIELD):
                file_id = name[len(KEPT_OUT_FIELD) :]
                out[file_id] = KeptOutEntry.from_json(file_id, raw)
        return out

    def ids(self) -> frozenset[str]:
        return frozenset(self.entries())

    def get(self, file_id: str) -> KeptOutEntry | None:
        raw = self.store.hget(self.key, KEPT_OUT_FIELD + file_id)
        return KeptOutEntry.from_json(file_id, raw) if raw else None

    def add(self, entry: KeptOutEntry) -> None:
        self.store.hset(self.key, KEPT_OUT_FIELD + entry.id, entry.to_json())

    def remove(self, file_id: str) -> bool:
        """Whether `file_id` was in here."""
        if self.store.hget(self.key, KEPT_OUT_FIELD + file_id) is None:
            return False
        self.store.hdel(self.key, KEPT_OUT_FIELD + file_id)
        return True


class Allowlist:
    """A hash of AllowEntry records. `key` picks which list: the owner's own-bot list
    (ALLOWLIST_KEY) or the list shared with paired people (EXTERNAL_ALLOWLIST_KEY)."""

    def __init__(self, store: KeyValueStore, key: str = ALLOWLIST_KEY):
        self.store = store
        self.key = key
        # What the owner took out of a folder on this list. Read by the Google Drive
        # scope guards; the other sources' lists never hold any.
        self.kept_out = KeptOut(store, key)

    def read(self) -> tuple[dict[str, AllowEntry], frozenset[str]]:
        """The entries and the kept-out ids, from one read of the list."""
        entries: dict[str, AllowEntry] = {}
        kept: set[str] = set()
        for name, raw in self.store.hgetall(self.key).items():
            if name.startswith(KEPT_OUT_FIELD):
                kept.add(name[len(KEPT_OUT_FIELD) :])
                continue
            try:
                entries[name] = AllowEntry.from_json(raw)
            except (ValueError, KeyError, TypeError):
                continue
        return entries, frozenset(kept)

    def lists(self) -> tuple[dict[str, str], frozenset[str]]:
        """For a scope guard: id -> mime type of every entry that someone may still use, and
        the kept-out ids."""
        entries, kept = self.read()
        return {fid: e.mime_type for fid, e in entries.items() if e.in_use()}, kept

    def lists_open_to(self, assistant: str | None) -> tuple[dict[str, str], frozenset[str]]:
        """`lists`, with only the entries this assistant (auth.assistant_tag) may use. What is
        kept out of a folder is kept out for all of them, except for the ones its own entry
        names: that way it can be opened to one without the folder opening it to the rest."""
        entries, kept = self.read()
        mine = {fid: e for fid, e in entries.items() if e.open_to(assistant)}
        named = {fid for fid, e in mine.items() if e.only is not None}
        return {fid: e.mime_type for fid, e in mine.items()}, kept - named

    def lists_for(
        self, guest: str | None, *, edit: bool = False
    ) -> tuple[dict[str, str], frozenset[str]]:
        """For a guest's scope guard: what `guest` may read (or, with `edit`, write into)
        now, and the kept-out ids, which hold for every guest."""
        entries, kept = self.read()
        now = utc_now()
        return {
            fid: e.mime_type
            for fid, e in entries.items()
            if (e.editable_by(guest, now) if edit else e.readable_by(guest, now))
        }, kept

    def entries(self) -> dict[str, AllowEntry]:
        return self.read()[0]

    def get(self, file_id: str) -> AllowEntry | None:
        raw = self.store.hget(self.key, file_id)
        return AllowEntry.from_json(raw) if raw else None

    def add(self, entry: AllowEntry) -> None:
        self.store.hset(self.key, entry.id, entry.to_json())

    def change(self, file_id: str, edit: Callable[[AllowEntry], AllowEntry]) -> AllowEntry | None:
        """Change an entry as it is at this moment. None when it is not on the list, also
        when it was taken off just now: a plain `add` would put it back."""
        saved: AllowEntry | None = None

        def edited(raw: str | None) -> str | None:
            nonlocal saved
            saved = edit(AllowEntry.from_json(raw)) if raw else None
            return saved.to_json() if saved is not None else None

        change_field(self.store, self.key, file_id, edited)
        return saved

    def open_more(
        self,
        file_id: str,
        only: tuple[str, ...] | None,
        end: str | None = None,
        *,
        shut: bool = False,
    ) -> AllowEntry | None:
        """AllowEntry.opened_to, on the list. `shut`: nobody can use the item now, so only
        these get it. None when the item is not on it."""
        return self.change(
            file_id,
            lambda entry: (replace(entry, only=(), until=()) if shut else entry).opened_to(
                only, end
            ),
        )

    def remove(self, file_id: str) -> None:
        self.store.hdel(self.key, file_id)

    def mime_map(self) -> dict[str, str]:
        return {fid: e.mime_type for fid, e in self.entries().items()}

    def entries_for(self, guest: str | None) -> dict[str, AllowEntry]:
        """External entries `guest` may read now: shared with everyone paired, or with
        them by name, and not expired."""
        now = utc_now()
        return {fid: e for fid, e in self.entries().items() if e.readable_by(guest, now)}

    def edit_map_for(self, guest: str | None) -> dict[str, str]:
        """The entries `guest`'s assistant may write into: shared with them and editable."""
        now = utc_now()
        return {fid: e.mime_type for fid, e in self.entries().items() if e.editable_by(guest, now)}

    def forget_person(self, person: str) -> list[str]:
        """Take `person` off every item that names them. Items shared with everyone are
        unchanged. Returns the ids changed; an item that named only them then names
        nobody, and the Sharing page says so."""
        who = person.strip().lower()
        changed: list[str] = []
        swap = getattr(self.store, "hreplace", None) or getattr(self.store, "hswap", None)
        for file_id in list(self.entries()):
            # Each item is changed only if it still says what was just read. The owner
            # may stop sharing it, or change who it names, at the same moment: a plain
            # write here would put the old entry back.
            for _attempt in range(5):
                raw = self.store.hget(self.key, file_id)
                if not raw:
                    break
                try:
                    entry = AllowEntry.from_json(raw)
                except (ValueError, KeyError, TypeError):
                    break
                if entry.for_everyone or who not in entry.audience:  # type: ignore[operator]
                    break
                rest = tuple(a for a in entry.audience if a != who)  # type: ignore[union-attr]
                updated = replace(entry, audience=rest)
                if swap is None:
                    self.add(updated)
                elif not swap(self.key, file_id, raw, updated.to_json()):
                    continue
                changed.append(file_id)
                break
            else:
                # It kept changing, or this store cannot swap. Taking the person off
                # matters more than the race, so write it plainly.
                logger.warning("unpair: entry kept changing; written without a swap")
                # From a fresh read, so what the owner changed meanwhile is kept.
                latest = self.get(file_id)
                if latest is not None and not latest.for_everyone and who in latest.audience:  # type: ignore[operator]
                    rest = tuple(a for a in latest.audience if a != who)  # type: ignore[union-attr]
                    self.add(replace(latest, audience=rest))
                    changed.append(file_id)
        return changed


# ---- encrypted refresh tokens ---------------------------------------------


class TokenVault:
    """Refresh tokens for the owner and the bot, encrypted with Fernet (ENCRYPTION_KEY)."""

    def __init__(
        self,
        store: KeyValueStore,
        encryption_key: str | None,
        expected: Callable[[], str | None] | None = None,
    ):
        self.store = store
        # Whose sign-in this vault should hold. The encrypted record names its account,
        # so one copied into another person's slot in the store is refused.
        self.expected = expected
        self._fernet: Any = None
        if encryption_key:
            self._fernet = ring_fernet(encryption_key)

    @property
    def enabled(self) -> bool:
        return self._fernet is not None

    def _put(self, key: str, token: str, email: str, scopes: str | None = None) -> None:
        if self._fernet is None:
            raise RuntimeError("ENCRYPTION_KEY is not set")
        payload: dict[str, str] = {"t": token, "email": email, "at": utc_now()}
        if scopes:
            payload["scopes"] = scopes
        self.store.set(key, self._seal(key, payload))

    def _seal(self, key: str, payload: dict[str, str]) -> str:
        """The record encrypted, naming the slot it is saved in. Every connection shares
        one key, so without this a record copied into another connection's slot (a Gmail
        token into X's) would be sent to that other service."""
        if self._fernet is None:
            raise RuntimeError("ENCRYPTION_KEY is not set")
        sealed = {**payload, "slot": key}
        return self._fernet.encrypt(json.dumps(sealed).encode()).decode()

    def _take(self, key: str) -> dict[str, str] | None:
        if self._fernet is None:
            return None
        raw = self.store.get(key)
        if not raw:
            return None
        from cryptography.fernet import InvalidToken

        try:
            record = json.loads(self._fernet.decrypt(raw.encode()))
        except (InvalidToken, ValueError):
            return None
        if not isinstance(record, dict):
            return None
        # A record saved for another slot was moved here: refused. One saved before
        # records named their slot has none, and is read as before.
        if record.get("slot", key) != key:
            return None
        return record

    def set_owner(self, token: str, email: str, scopes: str | None = None) -> None:
        self._put(OWNER_TOKEN_KEY, token, email, scopes)
        self.store.delete(OWNER_ENDED_KEY)  # a new connection starts unrefused
        forget(DRIVE_SIGN_IN)  # this request reads the new sign-in from here on

    def owner(self) -> dict[str, str] | None:
        """The stored Drive sign-in, only if it is limited to drive.file.

        An older record that carries the full Drive scope, or has no scope stamp, is not
        returned: the person counts as not connected until they reconnect. Use
        `legacy_owner()` to find such a record so it can be revoked.
        """
        return self.usable(self.stored_owner())

    def legacy_owner(self) -> dict[str, str] | None:
        """A stored sign-in this server no longer uses (full Drive or unstamped), if any."""
        return self.unused(self.stored_owner())

    @staticmethod
    def usable(record: dict[str, str] | None) -> dict[str, str] | None:
        """`owner()` for a record `stored_owner()` returned."""
        from ..drive_client import scopes_acceptable

        if record and not scopes_acceptable(record.get("scopes")):
            return None
        return record

    @staticmethod
    def unused(record: dict[str, str] | None) -> dict[str, str] | None:
        """`legacy_owner()` for a record `stored_owner()` returned."""
        from ..drive_client import scopes_acceptable

        if record and record.get("t") and not scopes_acceptable(record.get("scopes")):
            return record
        return None

    def stored_owner(self) -> dict[str, str] | None:
        """The stored Drive sign-in whatever its scopes, read from the store. `usable`
        and `unused` say which of `owner()` and `legacy_owner()` it is, so a caller
        that needs both answers reads once."""
        return self._owner_any()

    def _owner_any(self) -> dict[str, str] | None:
        record = self._take(OWNER_TOKEN_KEY)
        want = self.expected() if self.expected is not None else None
        have = record.get("email") if record else None
        # A record saved before the account was written into it has no email and is
        # accepted. Every record written since has one, so a copied one is caught.
        if want and have and str(have).strip().lower() != want.strip().lower():
            logger.warning("stored Drive sign-in belongs to a different account; ignored")
            return None
        return record

    def set_notion(
        self,
        access_token: str,
        refresh_token: str | None,
        email: str,
        workspace_id: str = "",
        workspace_name: str = "",
        *,
        epoch: str | None = None,
    ) -> bool:
        """This person's Notion connection. Encrypted like the Drive token, and naming the
        account it belongs to, so a record copied into another person's slot is refused.
        `epoch` works as for set_onedrive: a refresh passes the epoch it read before calling
        Notion, and its write is refused (False) once the connection was ended or replaced."""
        if self._fernet is None:
            raise RuntimeError("ENCRYPTION_KEY is not set")
        payload = {
            "t": access_token,
            "email": email,
            "at": utc_now(),
            "workspace_id": workspace_id,
            "workspace_name": workspace_name,
        }
        if refresh_token:
            payload["r"] = refresh_token
        blob = self._seal(NOTION_TOKEN_KEY, payload)
        if epoch is not None:
            return self._put_refreshed(
                NOTION_TOKEN_KEY, NOTION_EPOCH_KEY, epoch, access_token, blob
            )
        self._change(NOTION_EPOCH_KEY, lambda: self.store.set(NOTION_TOKEN_KEY, blob))
        return True

    def notion(self) -> dict[str, str] | None:
        """The stored Notion connection for the current person, or None."""
        record = self._take(NOTION_TOKEN_KEY)
        if not record or not record.get("t"):
            return None
        want = self.expected() if self.expected is not None else None
        have = record.get("email")
        if want and (not have or str(have).strip().lower() != want.strip().lower()):
            logger.warning("stored Notion connection belongs to a different account; ignored")
            return None
        return record

    def clear_notion(self) -> None:
        # A refresh still running sees the new epoch and does not write back.
        self._change(NOTION_EPOCH_KEY, lambda: self.store.delete(NOTION_TOKEN_KEY))

    # ---- connection epochs (Notion, OneDrive, X) ---------------------------------------

    def connection_epoch(self, key: str) -> str:
        """The current epoch of a connection (NOTION_EPOCH_KEY, ONEDRIVE_EPOCH_KEY or
        TWITTER_EPOCH_KEY)."""
        return self.store.get(key) or ""

    def _new_epoch(self, key: str) -> None:
        self.store.set(key, secrets.token_hex(16))

    def _change(self, epoch_key: str, change: Callable[[], None]) -> None:
        """Make or end a connection: a new epoch, the change, a new epoch, the change
        again. A refresh reads the epoch and then the record. One that read a stale
        record holds an epoch from before the second change, so its write is refused,
        or lands before the second change and is replaced or removed by it."""
        self._new_epoch(epoch_key)
        change()
        self._new_epoch(epoch_key)
        change()

    def _put_refreshed(
        self, token_key: str, epoch_key: str, epoch: str, access_token: str, blob: str
    ) -> bool:
        """Write a refreshed connection only while it is still the connection that was
        refreshed. False when it was ended or replaced meanwhile; then nothing is left of
        what this call wrote. Checked before the write and again after it, so a disconnect
        that lands while the write happens is still honoured: the connection is removed
        rather than brought back (the person reconnects in the rare case that a new
        connection was made at that very moment). A page that renews a connection must not
        answer these checks from what it read earlier, hence `read_anew`."""
        with page_reads.read_anew():
            if self.connection_epoch(epoch_key) != epoch:
                return False
            self.store.set(token_key, blob)
            if self.connection_epoch(epoch_key) == epoch:
                return True
            current = self._take(token_key)
            if current and current.get("t") == access_token:
                self.store.delete(token_key)
            return False

    def set_onedrive(
        self,
        access_token: str,
        refresh_token: str | None,
        email: str,
        expires_at: float,
        drive_id: str = "",
        account: str = "",
        drive_type: str = "",
        scopes: str = "",
        *,
        epoch: str | None = None,
    ) -> bool:
        """This person's OneDrive connection. Encrypted like the Drive token, and naming
        the account it belongs to, so a record copied into another person's slot is
        refused. `scopes` is what Microsoft granted (space-separated); a record without
        it was made before writing existed and is read-only.

        Without `epoch` this is a new connection: it starts a new epoch. A refresh passes
        the epoch it read before calling Microsoft, and the write happens only if the
        connection was neither ended nor replaced since (False otherwise)."""
        if self._fernet is None:
            raise RuntimeError("ENCRYPTION_KEY is not set")
        payload = {
            "t": access_token,
            "email": email,
            "at": utc_now(),
            "exp": str(int(expires_at)),
            "drive_id": drive_id,
            "account": account,
            "drive_type": drive_type,
        }
        if scopes:
            payload["scp"] = scopes
        if refresh_token:
            payload["r"] = refresh_token
        blob = self._seal(ONEDRIVE_TOKEN_KEY, payload)
        if epoch is not None:
            return self._put_refreshed(
                ONEDRIVE_TOKEN_KEY, ONEDRIVE_EPOCH_KEY, epoch, access_token, blob
            )
        self._change(ONEDRIVE_EPOCH_KEY, lambda: self.store.set(ONEDRIVE_TOKEN_KEY, blob))
        return True

    def onedrive(self) -> dict[str, str] | None:
        """The stored OneDrive connection for the current person, or None."""
        record = self._take(ONEDRIVE_TOKEN_KEY)
        if not record or not record.get("t"):
            return None
        want = self.expected() if self.expected is not None else None
        have = record.get("email")
        if want and (not have or str(have).strip().lower() != want.strip().lower()):
            logger.warning("stored OneDrive connection belongs to a different account; ignored")
            return None
        return record

    def clear_onedrive(self) -> None:
        # A refresh still running sees the new epoch and does not write back.
        self._change(ONEDRIVE_EPOCH_KEY, lambda: self.store.delete(ONEDRIVE_TOKEN_KEY))

    def set_twitter(
        self,
        access_token: str,
        refresh_token: str | None,
        email: str,
        expires_at: float,
        user_id: str = "",
        username: str = "",
        scopes: str = "",
        *,
        epoch: str | None = None,
        actions_saved: bool = False,
    ) -> bool:
        """This person's X connection. Encrypted like the Drive token, and naming the
        account it belongs to, so a record copied into another person's slot is refused.
        `scopes` is what X granted (space-separated); posting needs tweet.write in it.
        `epoch` works as for set_onedrive. `actions_saved` says the person's choices of
        what assistants may do on X were written down with this connection, so a choices
        record that later goes missing turns every action off (TwitterActions.chosen)."""
        if self._fernet is None:
            raise RuntimeError("ENCRYPTION_KEY is not set")
        payload = {
            "t": access_token,
            "email": email,
            "at": utc_now(),
            "exp": str(int(expires_at)),
            "user_id": user_id,
            "username": username,
            "scp": scopes,
        }
        if refresh_token:
            payload["r"] = refresh_token
        if actions_saved:
            payload["acts"] = "1"
        blob = self._seal(TWITTER_TOKEN_KEY, payload)
        if epoch is not None:
            return self._put_refreshed(
                TWITTER_TOKEN_KEY, TWITTER_EPOCH_KEY, epoch, access_token, blob
            )
        self._change(TWITTER_EPOCH_KEY, lambda: self.store.set(TWITTER_TOKEN_KEY, blob))
        return True

    def twitter(self) -> dict[str, str] | None:
        """The stored X connection for the current person, or None."""
        record = self._take(TWITTER_TOKEN_KEY)
        if not record or not record.get("t"):
            return None
        want = self.expected() if self.expected is not None else None
        have = record.get("email")
        if want and (not have or str(have).strip().lower() != want.strip().lower()):
            logger.warning("stored X connection belongs to a different account; ignored")
            return None
        return record

    def clear_twitter(self) -> None:
        # A refresh still running sees the new epoch and does not write back.
        self._change(TWITTER_EPOCH_KEY, lambda: self.store.delete(TWITTER_TOKEN_KEY))

    def set_gmail(
        self,
        access_token: str,
        refresh_token: str | None,
        email: str,
        expires_at: float,
        scopes: str,
        *,
        epoch: str | None = None,
    ) -> bool:
        """This person's Gmail connection. Encrypted like the Drive token, and naming the
        account it belongs to (the mailbox's own address, checked to be the signed-in
        one), so a record copied into another person's slot is refused. `scopes` is what
        Google granted; a record whose scopes are not acceptable is never used
        (gmail.service). `epoch` works as for set_onedrive."""
        if self._fernet is None:
            raise RuntimeError("ENCRYPTION_KEY is not set")
        payload = {
            "t": access_token,
            "email": email,
            "at": utc_now(),
            "exp": str(int(expires_at)),
            "scp": scopes,
        }
        if refresh_token:
            payload["r"] = refresh_token
        blob = self._seal(GMAIL_TOKEN_KEY, payload)
        if epoch is not None:
            return self._put_refreshed(GMAIL_TOKEN_KEY, GMAIL_EPOCH_KEY, epoch, access_token, blob)
        self._change(GMAIL_EPOCH_KEY, lambda: self.store.set(GMAIL_TOKEN_KEY, blob))
        return True

    def gmail(self) -> dict[str, str] | None:
        """The stored Gmail connection for the current person, or None."""
        record = self._take(GMAIL_TOKEN_KEY)
        if not record or not record.get("t"):
            return None
        want = self.expected() if self.expected is not None else None
        have = record.get("email")
        if want and (not have or str(have).strip().lower() != want.strip().lower()):
            logger.warning("stored Gmail connection belongs to a different account; ignored")
            return None
        return record

    def clear_gmail(self) -> None:
        # A refresh still running sees the new epoch and does not write back.
        self._change(GMAIL_EPOCH_KEY, lambda: self.store.delete(GMAIL_TOKEN_KEY))

    def set_google_calendar(
        self,
        access_token: str,
        refresh_token: str | None,
        email: str,
        expires_at: float,
        scopes: str,
        *,
        epoch: str | None = None,
    ) -> bool:
        """This person's Google Calendar connection: as set_gmail, with the signed-in
        address it was checked to belong to."""
        if self._fernet is None:
            raise RuntimeError("ENCRYPTION_KEY is not set")
        payload = {
            "t": access_token,
            "email": email,
            "at": utc_now(),
            "exp": str(int(expires_at)),
            "scp": scopes,
        }
        if refresh_token:
            payload["r"] = refresh_token
        blob = self._seal(GOOGLE_CALENDAR_TOKEN_KEY, payload)
        if epoch is not None:
            return self._put_refreshed(
                GOOGLE_CALENDAR_TOKEN_KEY, GOOGLE_CALENDAR_EPOCH_KEY, epoch, access_token, blob
            )
        self._change(
            GOOGLE_CALENDAR_EPOCH_KEY, lambda: self.store.set(GOOGLE_CALENDAR_TOKEN_KEY, blob)
        )
        return True

    def google_calendar(self) -> dict[str, str] | None:
        """The stored Google Calendar connection for the current person, or None."""
        record = self._take(GOOGLE_CALENDAR_TOKEN_KEY)
        if not record or not record.get("t"):
            return None
        want = self.expected() if self.expected is not None else None
        have = record.get("email")
        if want and (not have or str(have).strip().lower() != want.strip().lower()):
            logger.warning(
                "stored Google Calendar connection belongs to a different account; ignored"
            )
            return None
        return record

    def clear_google_calendar(self) -> None:
        # A refresh still running sees the new epoch and does not write back.
        self._change(
            GOOGLE_CALENDAR_EPOCH_KEY, lambda: self.store.delete(GOOGLE_CALENDAR_TOKEN_KEY)
        )

    # Outlook email and Outlook Calendar are two connections, each with its own sign-in.
    # `service` is "outlook" or "outlook_calendar".
    _OUTLOOK_KEYS: ClassVar[dict[str, tuple[str, str]]] = {
        "outlook": (OUTLOOK_TOKEN_KEY, OUTLOOK_EPOCH_KEY),
        "outlook_calendar": (OUTLOOK_CALENDAR_TOKEN_KEY, OUTLOOK_CALENDAR_EPOCH_KEY),
    }

    def set_outlook(
        self,
        service: str,
        access_token: str,
        refresh_token: str | None,
        email: str,
        expires_at: float,
        account_id: str,
        account: str,
        scopes: str,
        *,
        epoch: str | None = None,
    ) -> bool:
        """This person's Outlook email or calendar connection. Encrypted like the Drive token,
        and naming the person it belongs to, so a record copied into another person's slot is
        refused. `account_id` and `account` say which Microsoft account it is; `scopes` is what
        the person chose of what Microsoft granted. `epoch` works as for set_onedrive."""
        if self._fernet is None:
            raise RuntimeError("ENCRYPTION_KEY is not set")
        payload = {
            "t": access_token,
            "email": email,
            "at": utc_now(),
            "exp": str(int(expires_at)),
            "account_id": account_id,
            "account": account,
            "scp": scopes,
        }
        if refresh_token:
            payload["r"] = refresh_token
        token_key, epoch_key = self._OUTLOOK_KEYS[service]
        blob = self._seal(token_key, payload)
        if epoch is not None:
            return self._put_refreshed(token_key, epoch_key, epoch, access_token, blob)
        self._change(epoch_key, lambda: self.store.set(token_key, blob))
        return True

    def outlook(self, service: str = "outlook") -> dict[str, str] | None:
        """The stored Outlook email or calendar connection for the current person, or None."""
        record = self._take(self._OUTLOOK_KEYS[service][0])
        if not record or not record.get("t"):
            return None
        want = self.expected() if self.expected is not None else None
        have = record.get("email")
        if want and (not have or str(have).strip().lower() != want.strip().lower()):
            logger.warning("stored Outlook connection belongs to a different account; ignored")
            return None
        return record

    def outlook_calendar(self) -> dict[str, str] | None:
        return self.outlook("outlook_calendar")

    def outlook_epoch(self, service: str) -> str:
        return self.connection_epoch(self._OUTLOOK_KEYS[service][1])

    def clear_outlook(self, service: str = "outlook") -> None:
        # A refresh still running sees the new epoch and does not write back.
        token_key, epoch_key = self._OUTLOOK_KEYS[service]
        self._change(epoch_key, lambda: self.store.delete(token_key))

    def bot(self) -> dict[str, str] | None:
        """A bot-account token from before sign-in became per person. Nothing writes
        one any more; this only reads what an old store may still hold."""
        return self._take(BOT_TOKEN_KEY)

    def clear_owner(self) -> None:
        self.store.delete(OWNER_TOKEN_KEY)
        self.store.delete(OWNER_ENDED_KEY)
        forget(DRIVE_SIGN_IN)

    # Google refusing to renew the Drive connection. Only a hash of the refused token is
    # kept, apart from the token's record, so marking never races a reconnect: the new
    # token's hash differs, and the old mark then matches nothing.
    @staticmethod
    def _ended_tag(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()[:32]

    def mark_owner_ended(self, token: str) -> None:
        """Google refused to renew `token`: the Services card asks to reconnect."""
        tag = self._ended_tag(token)
        if self.store.get(OWNER_ENDED_KEY) != tag:
            self.store.set(OWNER_ENDED_KEY, tag)

    def mark_owner_renewed(self, token: str) -> None:
        """Google renewed `token` after all (its client settings were put back)."""
        if self.store.get(OWNER_ENDED_KEY) == self._ended_tag(token):
            self.store.delete(OWNER_ENDED_KEY)

    def owner_ended(self, record: dict[str, str] | None) -> bool:
        """Whether Google refused to renew the token in `record` (from `owner()`)."""
        token = record.get("t") if record else None
        if not token:
            return False
        return self.store.get(OWNER_ENDED_KEY) == self._ended_tag(token)


# ---- activity log -----------------------------------------------------------


# At most this many read or refused rows an hour, and a day, from one connected app or
# one paired person (see ActivityLog._checks).
APP_ROWS_PER_HOUR = 120
APP_ROWS_PER_DAY = 300
_DAY = 24 * 3600
# The fields that name what a call was about, most specific first.
_TARGET_FIELDS = (
    "file_id",
    "folder_id",
    "page_id",
    "item_id",
    "parent_id",
    "request_id",
    "upload_id",
    "link_id",
    "msg_id",
    "drop_id",
)


def _is_change(record: dict[str, Any]) -> bool:
    """Rows that must outlive any amount of reading: the person's own dashboard actions
    and every allowed call that changed something or reached someone (policy marks
    those `kind: change`)."""
    if record.get("event") == "owner":
        return True
    return record.get("kind") == "change" and record.get("decision") == "allow"


class ActivityLog:
    """The last ACTIVITY_MAX audit records, newest first.

    Two lists: changes (writes, sends, dashboard actions) and everything else (reads,
    refusals). Reading and refusals are what a steered bot can produce in bulk, so only
    they are folded and budgeted, and they can never push a change out."""

    def __init__(self, store: KeyValueStore, max_items: int = ACTIVITY_MAX):
        self.store = store
        self.max_items = max_items

    def __call__(self, record: dict[str, Any]) -> None:
        """Rows anyone can produce in bulk must not be able to push the others out.
        Every record still goes to the server log.

        A rejected bearer token is kept once an hour per reason. A read or refusal by one
        of the person's apps, or by a paired person, is kept once an hour per tool,
        outcome and item, and each of them has an hourly and daily row budget; one row
        says when it ran out. Changes are always kept.

        A chunked upload sends hundreds of pieces. Each accepted piece goes to the server
        log only; its start, its finish and any refused piece are kept here.

        Whatever applies, the checks and the write are one call to the store
        (`log_row`), so a tool call waits for one round trip here and not five."""
        if record.get("tool") == "append_chunk" and record.get("decision") == "allow":
            return
        key = ACTIVITY_CHANGES_KEY if _is_change(record) else ACTIVITY_KEY
        row = json.dumps(record, separators=(",", ":"))
        once, budgets, over = self._checks(record)
        if once is None:
            log_row(self.store, key, row, self.max_items)
            return
        try:
            log_row(self.store, key, row, self.max_items, once=once, budgets=budgets, over=over)
        except Exception:
            # Not knowing whether it is a repeat, or within budget, is no reason to lose
            # the record. Redis and Postgres do `log_row` in one step, so nothing was
            # written. MemoryStore does it in several: there a failure after its push
            # would leave the row twice, which a test store can live with.
            logger.warning("activity checks failed; keeping the row", exc_info=True)
            log_row(self.store, key, row, self.max_items)

    def _checks(
        self, record: dict[str, Any]
    ) -> tuple[Once | None, tuple[Budget, ...], OverNote | None]:
        """What limits this row: the key that folds its repeats for an hour, the budgets
        of whoever made the call, and the row that says a budget ran out. (None, (), None)
        for a row that is always kept."""
        if record.get("event") == "auth":
            return self._once(["auth", str(record.get("reason"))]), (), None
        if record.get("event") == "owner" and record.get("decision") == "deny":
            if current_actor.get() is None:
                # A refusal with nobody signed in (a sign-in by an account that is not let
                # in) lands in the admin's list, and anyone can cause one.
                parts = ["nobody", str(record.get("action")), str(record.get("reason"))]
            else:
                # Refusals the server noticed for a signed-in person (a reused token, a
                # form from another site): once an hour per kind and app.
                parts = [
                    "refused",
                    str(record.get("action")),
                    str(record.get("reason")),
                    str(record.get("app") or record.get("terminal") or ""),
                ]
            return self._once(parts), (), None
        if record.get("event") != "tool_call" or _is_change(record):
            return None, (), None
        who = str(record.get("guest") or record.get("app") or record.get("token_name") or "")
        target = next(
            (str(record[k]) for k in _TARGET_FIELDS if isinstance(record.get(k), str)), ""
        )
        if record.get("guest") and record.get("decision") != "allow":
            # A paired person's refused calls on made-up ids fold together.
            target = ""
        parts = [
            "call",
            who,
            str(record.get("tool")),
            str(record.get("decision")),
            str(record.get("reason")),
            target,
        ]
        digest = hashlib.sha256(who.encode()).hexdigest()[:32]
        budgets: tuple[Budget, ...] = (
            (f"activity_app:{digest}", GUEST_ROW_EVERY, APP_ROWS_PER_HOUR),
            (f"activity_app_day:{digest}", _DAY, APP_ROWS_PER_DAY),
        )
        # Said once, on the changes list, so the note itself cannot be pushed out.
        note = {
            "ts": record.get("ts"),
            "event": "owner",
            "action": "activity_limited",
            "token_name": record.get("token_name"),
            "guest": record.get("guest"),
            "app": record.get("app"),
            "decision": "deny",
            "reason": "too_many_calls",
        }
        over = (ACTIVITY_CHANGES_KEY, json.dumps(note, separators=(",", ":")))
        return self._once(parts), budgets, over

    @staticmethod
    def _once(parts: list[str]) -> Once:
        digest = hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:32]
        return f"activity_seen:{digest}", GUEST_ROW_EVERY

    def _read(self, key: str, limit: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for raw in self.store.lrange(key, 0, limit - 1):
            try:
                out.append(json_object(raw))
            except ValueError:
                continue
        return out

    def recent(self, limit: int = ACTIVITY_MAX) -> list[dict[str, Any]]:
        """Newest first: up to `limit` changes and up to `limit` other rows, so neither
        kind can crowd the other out of what the page shows."""
        # Each list is already newest first; merging keeps each one's own order.
        return list(
            heapq.merge(
                self._read(ACTIVITY_CHANGES_KEY, limit),
                self._read(ACTIVITY_KEY, limit),
                key=lambda r: str(r.get("ts") or ""),
                reverse=True,
            )
        )


FIRST_READS_KEY = "first_reads"
FIRST_READS_MAX = 20
# How long a person's first read stays "first": after this, the next read is news again.
FIRST_READ_EVERY = 365 * 24 * 3600


class FirstReads:
    """Newest first: the first time each paired person's assistant read something this
    person shares. Shown on Overview so a new reader does not go unnoticed."""

    def __init__(self, store: KeyValueStore, max_items: int = FIRST_READS_MAX):
        self.store = store
        self.max_items = max_items

    def add(self, guest: str, tool: str, file_id: str | None) -> bool:
        """Record `guest`'s first read. Returns False if they were already seen. The seen
        mark is claimed first so two reads at once give one notice; if writing the notice
        then fails, the mark is released so the next read tries again."""
        seen = f"first_read_seen:{guest}"
        if not self.store.set_if_absent(seen, "1", ex=FIRST_READ_EVERY):
            return False
        try:
            row = {"at": utc_now(), "guest": guest, "tool": tool, "file_id": file_id}
            self.store.lpush(FIRST_READS_KEY, json.dumps(row, separators=(",", ":")))
            self.store.ltrim(FIRST_READS_KEY, 0, self.max_items - 1)
        except Exception:
            self.store.delete(seen)
            raise
        return True

    def recent(self, limit: int = 5) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for raw in self.store.lrange(FIRST_READS_KEY, 0, limit - 1):
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("guest"):
                out.append(row)
        return out

    def clear(self) -> None:
        self.store.delete(FIRST_READS_KEY)


HIDDEN_FILES_KEY = "files_hidden"


class HiddenFiles:
    """Items this person removed from Bot RBAC on Files.

    Google gives an app no way to hand back one file picked in its file picker, so
    "Remove from Bot RBAC" takes the item off both lists and hides it here. The page says
    that Google still lists the app as able to open it. Picking it again brings it back.
    """

    def __init__(self, store: KeyValueStore):
        self.store = store

    def hide(self, file_id: str) -> None:
        self.store.hset(HIDDEN_FILES_KEY, file_id, utc_now())

    def unhide(self, file_id: str) -> None:
        self.store.hdel(HIDDEN_FILES_KEY, file_id)

    def ids(self) -> set[str]:
        return set(self.store.hgetall(HIDDEN_FILES_KEY))

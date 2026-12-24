"""Deleting everything stored for one person.

Used by "Delete my account" (Settings) and by the admin's reset (/admin), so both mean
the same thing. There are two parts:

* `erase_records` is the store. It does not go by a list of record kinds that someone has
  to remember to extend: it walks every key and takes the ones that belong to the person,
  by where they are kept (`u:{email}:`), by the address or one of the person's ids in the
  key, or by a record that names them as its owner. tests/test_account_erase.py puts one
  of each kind in a store and fails if anything about the person is left.
* `end_connections` ends what lives outside the store first, while its tokens are still
  there: sessions, assistants, terminals, and the sign-ins at Google, Notion, X and Gmail.

What stays, on purpose: files in Google Drive, OneDrive and Notion (never touched); lines
in *other* people's Activity that mention the person (they are those people's record);
and counters that hold no address (rate limits, the Blob budget), which expire.
"""

import hashlib
import json
import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

from .auth import current_actor
from .bridge.attachments import give_back_held
from .store import (
    EXTERNAL_ALLOWLIST_KEY,
    SIGNED_MARK,
    USERS_INDEX,
    Allowlist,
    SignedStore,
    TenantDirectory,
    account_id_key,
    read_many,
    tenant_prefix,
)

if TYPE_CHECKING:
    from .dashboard_context import DashboardContext

logger = logging.getLogger(__name__)

# Records that belong to the whole server, or are told apart by an address or an id in
# them. The admin's own records are at the root of the store beside these, so for the
# admin everything else at the root is theirs.
SHARED_PREFIXES = (
    "u:",
    "oauth:",
    "bridge:",
    "term:",
    "session:",
    "sessions:of:",
    "acct:sub:",
    USERS_INDEX,
    "reqowner",
    "upload:",
    "rl:",
    "metrics:",
    "meta:",
    "site:",
    "drops:blob:",
)
# Counters under `rl:` that are kept per person, not per server (item_vault.py).
_PERSON_COUNTERS = ("rl:vault:", "rl:vaultapp:", "rl:vaultsave:", "rl:linkask:")
# Counters of what someone already used of a shared allowance. They carry a digest, not an
# address, and expire. Deleting them would hand a new allowance to anyone who deletes their
# account and signs up again. The counters kept under a digest that is nobody's id
# (bridge/common.py `counted_as`, ratelimit.py) stay by themselves for the same reason.
_KEPT_COUNTERS = ("drops:blob:",)
# Shared records whose value is never read here: counters, pieces of files (their keys
# carry the file's id) and text people wrote, which may mention anyone.
_VALUE_SKIP = (
    "rl:",
    "metrics:",
    "meta:",
    "site:",
    "drops:blob:",
    "bridge:attpart:",
    "bridge:note:",
    "bridge:plan:",
    "bridge:task:",
    "bridge:card:",
    "bridge:hookerr:",
    "oauth:label:",
    "oauth:wagjwks",
)
# The fields of a shared record that say whose it is, or which record of theirs it belongs
# to. Only these count: any other text in it (a message's subject, the name an app gave
# itself) can be someone else's address, and must never get that other person's or this
# person's records deleted.
_OWNER_FIELDS = (
    "email",
    "email_a",
    "email_b",
    "from",
    "to",
    "grant_id",
    "link_id",
    "msg_id",
    "att_id",
    "terminal_id",
)
# `prefix:{id}`: once one of these is the person's, so is every record named after its id.
# In the order they are deleted: a link leads to its messages, a message to its files.
_ID_PREFIXES = (
    "bridge:att:",
    "bridge:msg:",
    "bridge:peer:",
    "bridge:link:",
    "term:device:",
    "term:terminal:",
    "upload:",
)
_BATCH = 100
HELD_FILES = "held files"
LATE_SESSIONS = "sessions"


def _plain(raw: str) -> str:
    """A stored value without its signature (read only to see whose record it is)."""
    return raw[len(SIGNED_MARK) :].partition(".")[2] if SignedStore.is_signed(raw) else raw


def _record(raw: str) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _names(raw: str) -> set[str]:
    """Whose a stored value says it is: itself, or a JSON object's _OWNER_FIELDS."""
    text = _plain(raw)
    data = _record(text)
    if isinstance(data, dict):
        return {
            value.partition("#")[0]
            for name in _OWNER_FIELDS
            if isinstance(value := data.get(name), str)
        }
    return {text.partition("#")[0]}


def _segments(key: str) -> set[str]:
    """The parts of a key an address or an id can be: `bridge:inbox:{email}#{grant}`."""
    parts: set[str] = set()
    for piece in key.replace("|", ":").split(":"):
        parts.update(piece.split("#"))
    return parts


@dataclass
class ErasedRecords:
    removed: int = 0
    # Rows about the person taken out of other people's records.
    mentions: int = 0
    # Sessions opened while this ran, ended after the address was untied.
    late_sessions: int = 0
    failed: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """Every record is gone. Held files may still be waiting for their expiry."""
        return not set(self.failed) - {HELD_FILES, LATE_SESSIONS}


class _Records:
    def __init__(
        self,
        directory: TenantDirectory,
        email: str,
        drop_parts: Callable[[dict[str, Any]], None],
        drop_blob: Callable[[str], None],
    ):
        # As stored, under the signatures: what is taken is not opened, and a record that
        # no key verifies any more is still theirs to have deleted.
        self.raw: Any = (
            directory.store.inner if isinstance(directory.store, SignedStore) else directory.store
        )
        self.directory = directory
        self.email = email
        self.is_admin = email == directory.admin_email
        self.prefix = "" if self.is_admin else tenant_prefix(email)
        self.drop_parts = drop_parts
        self.drop_blob = drop_blob
        self.done = ErasedRecords()
        # The address, its hashed form in other people's keys (peer_requests._who), and
        # then every id of theirs found on the way.
        self.mine: set[str] = {email, hashlib.sha256(email.encode()).hexdigest()[:24]}

    # ---- whose is it -----------------------------------------------------------------

    def _in_their_store(self, key: str) -> bool:
        if not self.is_admin:
            return key.startswith(self.prefix)
        return not key.startswith(SHARED_PREFIXES) or key.startswith(_PERSON_COUNTERS)

    def _own_ids(self) -> None:
        """The ids of theirs that a shared list holds: connected apps (with the hashes
        their tokens are stored under), pairings and terminals."""
        for grant_id, raw in self.raw.hgetall("oauth:grants").items():
            row = _record(_plain(raw))
            if not isinstance(row, dict) or row.get("email") != self.email:
                continue
            tenant = row.get("wag_tenant")
            found = [
                grant_id,
                *(row.get("access_hashes") or []),
                row.get("refresh_hash"),
                row.get("code_hash"),
                hashlib.sha256(tenant.encode()).hexdigest() if isinstance(tenant, str) else None,
            ]
            self.mine.update(str(value) for value in found if value)
        for index in (f"bridge:user:{self.email}", f"term:terminals:{self.email}"):
            self.mine.update(self.raw.hgetall(index))

    def _shared_keys(self, keys: list[str]) -> list[str]:
        """The shared records that are theirs: named after the address or an id of
        theirs, or naming one as whose they are. Each round may find more ids (a pairing
        leads to its messages, a message to its files), so it goes on until none do."""
        shared = [
            key
            for key in keys
            if key.startswith(SHARED_PREFIXES) and not key.startswith(("u:", *_KEPT_COUNTERS))
        ]
        parts = {key: _segments(key) for key in shared}
        names: dict[str, set[str]] = {}
        strings = set(self.raw.scan_keys("", "string"))
        readable = [k for k in shared if k in strings and not k.startswith(_VALUE_SKIP)]
        for start in range(0, len(readable), _BATCH):
            batch = readable[start : start + _BATCH]
            values = read_many(self.raw, [(key, None) for key in batch])
            names.update((k, _names(v)) for k, v in zip(batch, values, strict=True) if v)
        taken: set[str] = set()
        while True:
            fresh = [
                key
                for key in shared
                if key not in taken
                and (parts[key] & self.mine or names.get(key, frozenset()) & self.mine)
            ]
            if not fresh:
                return sorted(taken)
            taken.update(fresh)
            for key in fresh:
                for prefix in _ID_PREFIXES:
                    if key.startswith(prefix):
                        found = key[len(prefix) :].partition(":")[0]
                        # `upload:open:{email}` and `upload:starts:{email}` are counters.
                        if found not in ("open", "starts"):
                            self.mine.add(found)

    # ---- taking it out ---------------------------------------------------------------

    def _try(self, what: str, work: Callable[[], None]) -> None:
        """One part of the work. A failure is noted by name and the rest still runs."""
        try:
            work()
        except Exception:
            logger.exception("account erase: %s failed", what)
            if what not in self.done.failed:
                self.done.failed.append(what)

    def _rank(self, key: str) -> int:
        if key in (f"bridge:user:{self.email}", f"term:terminals:{self.email}"):
            return len(_ID_PREFIXES) + 1
        for place, prefix in enumerate(_ID_PREFIXES, 1):
            if key.startswith(prefix) and ":" not in key[len(prefix) :]:
                return place
        return 0

    def _delete(self, key: str) -> None:
        if key.startswith("bridge:att:"):
            # A file on a message: what every account holds together gets its bytes back.
            give_back_held(self.directory.store, key, time.time())
        self.raw.delete(key)
        self.done.removed += 1

    def _files_of(self, rows: Iterable[str]) -> None:
        for raw in rows:
            row = _record(_plain(raw))
            if isinstance(row, dict) and row.get("id"):
                self.drop_parts(row)

    def _files(self, keys: list[str]) -> None:
        """Files held for them and files they are part-way through sending, wherever the
        pieces are kept (Blob or this store)."""
        here = self.directory.store_for(self.email)
        with _acting_as(self.email):
            self._files_of(here.hgetall("drops:index").values())
            self._files_of(
                raw
                for key in keys
                if self._in_their_store(key)
                and key[len(self.prefix) :].startswith("drops:upload:")
                and key.count(":") == self.prefix.count(":") + 2
                and (raw := self.raw.get(key))
            )
        for key in keys:
            if key.startswith("upload:") and key.count(":") == 1:
                row = _record(self.raw.get(key) or "")
                if isinstance(row, dict) and row.get("email") == self.email:
                    path = row.get("blob_path")
                    if isinstance(path, str) and path:
                        self.drop_blob(path)

    def _from_shared_lists(self, keys: list[str]) -> None:
        """Rows about them in lists that other people's records share."""
        for key in keys:
            if key.startswith("bridge:user:"):
                for link_id in self.raw.hgetall(key):
                    if link_id in self.mine:
                        self.raw.hdel(key, link_id)
                        self.done.mentions += 1
            elif key.startswith("bridge:inbox:"):
                for row in self.raw.lrange(key, 0, -1):
                    if set(row.split("|")) & self.mine:
                        self.done.mentions += int(self.raw.lrem(key, row))

    def _other_people(self, keys: list[str]) -> None:
        """What the other people's own records say about them. `owner` is whose store."""
        owners: dict[str, list[str]] = {}
        for key in keys:
            if key.startswith("u:"):
                owner, _, name = key[2:].partition(":")
                if owner != self.email:
                    owners.setdefault(owner, []).append(name)
            elif not self.is_admin and not key.startswith(SHARED_PREFIXES):
                owners.setdefault("", []).append(key)
        for owner, names in owners.items():
            self._try("other people’s lists", partial(self._one_other, owner, names))

    def _one_other(self, owner: str, names: list[str]) -> None:
        prefix = tenant_prefix(owner) if owner else ""
        person = owner or self.directory.admin_email or ""
        requests: set[str] = set()
        for name in names:
            key = prefix + name
            if _segments(name) & self.mine:
                # "Has read this before", hourly marks and counts, all named after them.
                self._delete(key)
            elif name.startswith("peerreq:"):
                row = _record(_plain(self.raw.get(key) or ""))
                if isinstance(row, dict) and row.get("requester") == self.email:
                    requests.add(name.partition(":")[2])
                    self._delete(key)
            elif name.startswith(("drops:upload:", "drops:outgoing:")):
                raw = self.raw.get(key) or ""
                row = _record(raw)
                if raw == self.email:
                    self._delete(key)
                elif isinstance(row, dict) and row.get("from") == self.email:
                    with _acting_as(person):
                        self.drop_parts(row)
                    self.raw.hdel(prefix + "drops:pending", str(row.get("id")))
                    self._delete(key)
        self.raw.hdel(prefix + "drops:off", self.email)
        # "Open files from them without asking" must not pass to the address's next holder.
        self.raw.hdel(prefix + "drops:trusted", self.email)
        for drop_id, raw in self.raw.hgetall(prefix + "drops:index").items():
            row = _record(_plain(raw))
            if isinstance(row, dict) and row.get("from") == self.email:
                if not row.get("saved_file_id"):
                    with _acting_as(person):
                        self.drop_parts(row)
                self.raw.hdel(prefix + "drops:index", drop_id)
                self.done.mentions += 1
        for name, by in (("first_reads", "guest"), ("peer_requests:sent", "o")):
            for raw in self.raw.lrange(prefix + name, 0, -1):
                row = _record(raw)
                if isinstance(row, dict) and row.get(by) == self.email:
                    self.done.mentions += int(self.raw.lrem(prefix + name, raw))
        for name in ("peer_requests:index", "peer_requests:pending"):
            for request_id in requests:
                self.raw.lrem(prefix + name, request_id)
        # Signed entries, so this goes through the store that signs.
        shares = Allowlist(self.directory.store_for(person), EXTERNAL_ALLOWLIST_KEY)
        self.done.mentions += len(shares.forget_person(self.email))

    def run(self) -> ErasedRecords:
        keys = self.raw.scan_keys("")
        self._own_ids()
        shared = self._shared_keys(keys)
        self._try(HELD_FILES, lambda: self._files(keys))
        self._try("shared lists", lambda: self._from_shared_lists(keys))
        self._other_people(keys)

        def records() -> None:
            # A record that leads to others goes after them, and the lists of ids last. It
            # stops at the first failure, so what is left can still be found next time.
            for key in [*filter(self._in_their_store, keys), *sorted(shared, key=self._rank)]:
                # Which Google account the address is goes last of all (erase_records):
                # while it is there, another account with this address cannot sign in.
                if key != account_id_key(self.email):
                    self._delete(key)
            for grant_id in list(self.raw.hgetall("oauth:grants")):
                if grant_id in self.mine:
                    self.raw.hdel("oauth:grants", grant_id)

        self._try("stored records", records)
        return self.done


def _acting_as(email: str) -> Any:
    from .external import acting_as

    return acting_as(email)


def erase_records(
    directory: TenantDirectory,
    email: str,
    *,
    drop_parts: Callable[[dict[str, Any]], None] = lambda _row: None,
    drop_blob: Callable[[str], None] = lambda _path: None,
) -> ErasedRecords:
    """Delete everything this store keeps about `email`. Twice: a request of theirs that
    was already running when their access ended may have written a last record.

    The address stays tied to its Google account until all of it is gone. If a step
    failed, the tie is kept, so nobody else can sign in to what is left and the same
    person, or the admin, can run this again."""

    def once() -> ErasedRecords:
        try:
            return _Records(directory, email, drop_parts, drop_blob).run()
        except Exception:
            logger.exception("account erase: the store could not be read")
            return ErasedRecords(failed=["stored records"])

    first = once()
    second = once()
    # Files that were not deleted are reported even though their records went with the
    # second pass: the pieces are encrypted and expire by themselves.
    kept = [name for name in first.failed if name == HELD_FILES]
    result = ErasedRecords(
        first.removed + second.removed,
        first.mentions + second.mentions,
        failed=list(dict.fromkeys([*kept, *second.failed])),
    )
    if result.complete:
        try:
            directory.reset_account_id(email)
            directory.store.hdel(USERS_INDEX, email)
        except Exception:
            logger.exception("account erase: the address was not untied")
            result.failed.append("address")
        try:
            # Until that moment the account could still sign in.
            result.late_sessions = directory.end_sessions(email)
        except Exception:
            logger.exception("account erase: ending late sessions failed")
            result.failed.append(LATE_SESSIONS)
    return result


# ---- what lives outside the store ---------------------------------------------------------


@dataclass
class Ended:
    """What each step did, and which steps failed (none of them stops the others)."""

    done: dict[str, str] = field(default_factory=dict)
    failed: list[str] = field(default_factory=list)

    @property
    def unconfirmed(self) -> list[str]:
        """Services whose sign-in was deleted here, but which did not confirm that they
        ended it on their side."""
        return [name for name, how in self.done.items() if how == "unconfirmed"]


def end_connections(ctx: "DashboardContext", email: str, *, sessions: bool = True) -> Ended:
    """End every way in, and every sign-in to another service, for `email`. Each token is
    deleted here whatever the service then answers."""
    result = Ended()

    def step(name: str, work: Callable[[], Any]) -> None:
        try:
            result.done[name] = str(work())
        except Exception:
            logger.exception("ending an account's access: the %s step failed", name)
            result.failed.append(name)

    def end_apps() -> int:
        if ctx.mcp_oauth is None:
            return 0
        ended, not_ended = ctx.mcp_oauth.revoke_all(email)
        if not_ended:
            raise RuntimeError("some connections were not ended")
        return ended

    def end_terminals() -> int:
        if ctx.terminal is None:
            return 0
        terminals = ctx.terminal.terminals
        return sum(1 for t in terminals.for_person(email) if terminals.revoke(email, t.id))

    def end_drive() -> str:
        token = ctx.disconnect_drive()
        ctx.forget_drive(email)
        if not token:
            return "none"
        if ctx.oauth is None:
            return "unconfirmed"
        return "revoked" if ctx.oauth.revoke(token) else "unconfirmed"

    def end_notion() -> str:
        if ctx.notion is None:
            return "off"
        record = ctx.notion_record()
        ctx.vault.clear_notion()
        ctx.notion.clear()
        if not record:
            return "none"
        confirmed = True
        for key in ("t", "r"):
            if record.get(key):
                confirmed = ctx.notion.oauth.revoke(record[key]) and confirmed
        return "revoked" if confirmed else "unconfirmed"

    def end_onedrive() -> str:
        if ctx.onedrive is None:
            return "off"
        had = ctx.onedrive_record() is not None
        ctx.vault.clear_onedrive()
        ctx.onedrive.clear()
        # Microsoft offers no revoke call; the tokens are deleted here.
        return "cleared" if had else "none"

    def end_twitter() -> str:
        if ctx.twitter is None:
            return "off"
        record = ctx.twitter_record()
        ctx.vault.clear_twitter()
        # The list belongs to that X account, like the token.
        ctx.twitter.clear()
        if not record:
            return "none"
        if ctx.twitter.oauth is None:
            return "cleared"
        confirmed = True
        for key, hint in (("t", "access_token"), ("r", "refresh_token")):
            if record.get(key):
                confirmed = ctx.twitter.oauth.revoke(record[key], hint) and confirmed
        return "revoked" if confirmed else "unconfirmed"

    def end_gmail() -> str:
        if ctx.gmail is None:
            return "off"
        record = ctx.gmail_record()
        ctx.vault.clear_gmail()
        # The list belongs to that mailbox, like the token.
        ctx.gmail.clear()
        if not record:
            return "none"
        if ctx.gmail.oauth is None:
            return "cleared"
        # One revoke ends the whole grant at Google.
        token = record.get("r") or record.get("t") or ""
        return "revoked" if ctx.gmail.oauth.revoke(token) else "unconfirmed"

    def end_link() -> str:
        # Cancels what is open, deletes the tokens and ends the grant at Link.
        return str(ctx.link.disconnect()) if ctx.link is not None else "off"

    # As the person whose account it is: their vault, lists and Drive client.
    as_them = current_actor.set(email)
    try:
        if sessions:
            step("sessions", lambda: ctx.directory.end_sessions(email))
        step("apps", end_apps)
        step("terminals", end_terminals)
        step("drive", end_drive)
        step("notion", end_notion)
        step("onedrive", end_onedrive)
        step("twitter", end_twitter)
        step("gmail", end_gmail)
        step("link", end_link)
    finally:
        current_actor.reset(as_them)
    return result


def erase_account(ctx: "DashboardContext", email: str) -> tuple[Ended, ErasedRecords]:
    """End everything `email` has connected, then delete everything stored for them."""
    ended = end_connections(ctx, email)

    def drop_parts(row: dict[str, Any]) -> None:
        if ctx.drops is not None:
            ctx.drops._drop_parts(row)

    def drop_blob(path: str) -> None:
        blob = ctx.drops.blob if ctx.drops is not None else None
        if blob is not None:
            blob.api.delete([path])

    erased = erase_records(ctx.directory, email, drop_parts=drop_parts, drop_blob=drop_blob)
    if erased.late_sessions and "sessions" in ended.done:
        ended.done["sessions"] = str(int(ended.done["sessions"]) + erased.late_sessions)
    # This instance's own memory of what they allowed. Others forget within
    # ALLOWLIST_CACHE_TTL, and every way in is already closed.
    as_them = current_actor.set(email)
    try:
        ctx.on_allowlist_change()
        ctx.on_ext_change()
        ctx.forget_drive(email)
    finally:
        current_actor.reset(as_them)
    ctx._owner_clients.pop(email, None)
    ctx._owner_roots.pop(email, None)
    return ended, erased

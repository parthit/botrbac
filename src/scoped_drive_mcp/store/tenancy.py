"""Opening each person's store, the users index and dashboard sessions."""

import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from typing import Any, cast

from .keys import (
    USERS_INDEX,
)
from .protocol import (
    KeyValueStore,
    WholeStore,
    utc_now,
)
from .records import (
    TokenVault,
)
from .wrappers import (
    SIGNED_MARK,
    ActorStore,
    PrefixedStore,
    SignedStore,
    _looks_signed,
    tenant_prefix,
    usable_email,
)

# One logger name for the whole package, the one `store.py` logged under.
logger = logging.getLogger("scoped_drive_mcp.store")


# An address belongs to the Google account that first signed in with it. Google's own
# account id (`sub`) never changes and is never given to another account, while an
# address can be (a Workspace address handed to a new person, a domain that changes
# hands). The record is signed like the others that decide access, and holds a hash of
# the id: comparing is all it is for.
ACCOUNT_ID_KEY = "acct:sub:"
# The store's set-if-absent takes an expiry in every backend, so the claim is made with
# this one and then written again without (see bind_account_id).
_FOR_GOOD = 10 * 365 * 24 * 3600
_ACCOUNT_ID = re.compile(r"^[A-Za-z0-9._-]{1,255}$")

# What `bind_account_id` answers.
ACCOUNT_BOUND = "bound"  # no id was stored for this address: this one is now
ACCOUNT_SAME = "same"  # the stored id is this one
ACCOUNT_CHANGED = "changed"  # another Google account holds this address now
ACCOUNT_UNREADABLE = "unreadable"  # a record is there but cannot be trusted
ACCOUNT_NO_ID = "no_id"  # Google did not say which account this is
ACCOUNT_NO_SIGNING = "no_signing"  # this store cannot verify records, so none is kept


def _account_id_key(email: str) -> str:
    # tenant_prefix refuses an address that could break out of its own key.
    tenant_prefix(email)
    return ACCOUNT_ID_KEY + email


def _account_id_digest(sub: str) -> str:
    return hashlib.sha256(("google:" + sub).encode()).hexdigest()


# What a stored binding is, as `_stored_account_id` reads it.
_NONE = "none"  # nothing stored
_OK = "ok"  # verified: this is the bound account
_UNREADABLE = "unreadable"  # there, but cannot be trusted: refuse sign-in
_EARLIER_KEY = "earlier_key"  # signed under an earlier ENCRYPTION_KEY: bind again


def _split_binding(value: str) -> tuple[str | None, str]:
    """(the id of the key that signed it, the digest). Bindings from before the key id
    was recorded hold the digest alone."""
    kid, sep, digest = value.rpartition(":")
    return (kid, digest) if sep else (None, value)


_SESSION_PREFIX = "session:"
# Dashboard sessions one address may have open at once.
MAX_SESSIONS = 50


def _session_key(sid: str) -> str:
    return _SESSION_PREFIX + hashlib.sha256(sid.encode()).hexdigest()


def _sessions_index(email: str) -> str:
    tenant_prefix(email)  # refuses an address that could break out of its own key
    return "sessions:of:" + email


class TenantDirectory:
    """Opens one person's store without changing `current_actor`.

    The admin uses the legacy keys. Everyone else uses `u:{email}:` on the already
    prefixed store. `users:index` records when each address first signed in.
    """

    def __init__(self, store: KeyValueStore, admin_email: str | None, encryption_key: str | None):
        self.store = store
        self.admin_email = admin_email
        self.encryption_key = encryption_key

    def store_for(self, email: str | None) -> KeyValueStore:
        if email is None or email == self.admin_email:
            return self.store
        return PrefixedStore(self.store, tenant_prefix(email))

    def vault_for(self, email: str | None) -> TokenVault:
        return TokenVault(
            self.store_for(email), self.encryption_key, expected=lambda: email or self.admin_email
        )

    # Dashboard sessions. The cookie carries a random id; the id has to be here too, so
    # signing out ends the session and it cannot outlive `ttl` by being re-signed.
    def open_session(self, email: str, ttl: int) -> str:
        sid = secrets.token_urlsafe(32)
        key = _session_key(sid)
        self.store.set(key, email, ex=ttl)
        self._index_session(email, key, ttl)
        return sid

    def session_alive(self, sid: Any, email: str) -> bool:
        if not isinstance(sid, str) or not sid:
            return False
        return self.store.get(_session_key(sid)) == email

    def signed_in(self, sid: Any, email: str) -> bool:
        """`session_alive` and `is_known_user` together, in one round trip: every
        dashboard page asks both before it does anything else."""
        if not isinstance(sid, str) or not sid:
            return False
        session, known = self.store.read_many([(_session_key(sid), None), (USERS_INDEX, email)])
        if session != email:
            return False
        return known is not None or self.has_owner_refresh(email)

    def close_session(self, sid: Any) -> None:
        if isinstance(sid, str) and sid:
            key = _session_key(sid)
            email = self.store.get(key)
            self.store.delete(key)
            if isinstance(email, str) and usable_email(email):
                self.store.hdel(_sessions_index(email), key)

    # Each address's open sessions, so they can all be ended at once (an admin reset).
    # Kept at sign-in and trimmed at sign-out, so loading a page costs nothing extra.
    def _index_session(self, email: str, key: str, ttl: int) -> None:
        index = _sessions_index(email)
        now = time.time()
        live: list[tuple[float, str]] = []
        for other, expires in self.store.hgetall(index).items():
            try:
                until = float(expires)
            except ValueError:
                until = 0.0
            if until <= now:
                self.store.hdel(index, other)
            else:
                live.append((until, other))
        # Bounded: past the limit the sessions that end soonest are ended now, so the
        # index never holds fewer sessions than are open.
        live.sort()
        for _until, other in live[: max(0, len(live) - (MAX_SESSIONS - 1))]:
            self.store.delete(other)
            self.store.hdel(index, other)
        self.store.hset(index, key, str(now + ttl))

    def end_sessions(self, email: str) -> int:
        """End every dashboard session this address has open. Returns how many were
        listed. A session opened before sessions were listed is not among them and
        lasts until it expires."""
        index = _sessions_index(email)
        keys = [key for key in self.store.hgetall(index) if key.startswith(_SESSION_PREFIX)]
        for key in keys:
            self.store.delete(key)
            self.store.hdel(index, key)
        return len(keys)

    def actor_store(self) -> ActorStore:
        return ActorStore(self.store, self.admin_email)

    # ---- which Google account an address is ----------------------------------------

    def _signing_store(self) -> SignedStore | None:
        """The store, when it can check signatures. The binding is only ever read and
        written through one: without it a record anyone wrote would count."""
        return self.store if isinstance(self.store, SignedStore) else None

    def _stored_account_id(self, email: str) -> tuple[str | None, str]:
        """(the stored digest, what the record is: _NONE, _OK, _UNREADABLE, _EARLIER_KEY)."""
        key = _account_id_key(email)
        store = self._signing_store()
        if store is None:
            # Nothing here can be verified, so nothing here is a binding.
            return None, _UNREADABLE if self.store.get(key) is not None else _NONE
        raw = store.inner.get(key)
        if raw is None:
            return None, _NONE
        # Every binding was written signed: there are none from before signing, so an
        # unsigned one is refused even while REQUIRE_SIGNED_RECORDS=0 lets older kinds
        # of record through. A record that is there but does not verify is not the same
        # as no record: taking it for one would let the next account to sign in bind.
        if not _looks_signed(raw):
            return None, _UNREADABLE
        value = store.get(key)
        if value is not None:
            return _split_binding(str(value))[1], _OK
        # It fails its signature. A binding names the key that signed it: if that is not
        # this key, ENCRYPTION_KEY was changed since (incident-response.md), and every
        # binding fails the same way. Refusing them all would lock everyone out, the
        # admin included, with no way back in. So it counts as no binding and the next
        # sign-in binds again, as after a reset. Someone who can write to the store
        # gains nothing by forging that: they could already delete the record.
        unchecked = str(raw)[len(SIGNED_MARK) :].partition(".")[2]
        kid, _digest = _split_binding(unchecked)
        if kid is not None and kid != store.key_id():
            return None, _EARLIER_KEY
        if kid is None and email == self.admin_email:
            # From before the key id was recorded, so which key signed it is unknown.
            # The admin's address is set by the deployment, and the admin is the one who
            # can reset everyone else's (/admin), so theirs binds again rather than lock
            # the site out after a key change.
            return None, _EARLIER_KEY
        return None, _UNREADABLE

    def bind_account_id(self, email: str, sub: object) -> str:
        """Check a sign-in's Google account id against the one this address is bound to,
        binding it when there is none. `email` is already lower-cased and usable."""
        if not isinstance(sub, str) or not _ACCOUNT_ID.fullmatch(sub):
            return ACCOUNT_NO_ID
        if self._signing_store() is None:
            # No ENCRYPTION_KEY, so no signing key: refuse rather than keep (or trust) a
            # record that cannot be checked. The dashboard does not run without the key,
            # so this is a backstop, not a configuration anyone signs in under.
            return ACCOUNT_NO_SIGNING
        store = self._signing_store()
        assert store is not None
        key = _account_id_key(email)
        digest = _account_id_digest(sub)
        value = f"{store.key_id()}:{digest}"
        stored, state = self._stored_account_id(email)
        if state == _UNREADABLE:
            return ACCOUNT_UNREADABLE
        if state == _EARLIER_KEY:
            # ENCRYPTION_KEY changed: this sign-in binds the address again, as the first
            # one after a reset would. Only if the record is still the one just read, so
            # a sign-in that rebound it a moment ago is compared with, not overwritten.
            raw = store.inner.get(key)
            logger.warning("account binding signed with an earlier key; binding again")
            if raw is not None and store.replace_raw(key, raw, value):
                return ACCOUNT_BOUND
            stored, state = self._stored_account_id(email)
            if state != _OK or stored is None:
                return ACCOUNT_UNREADABLE
        if stored is None:
            if self.store.set_if_absent(key, value, ex=_FOR_GOOD):
                # The claim had to carry an expiry (the store's set-if-absent takes one).
                # The winner writes the same value again without one, so the binding
                # does not lapse. Should this second write fail, the binding still holds
                # for _FOR_GOOD; after that the next sign-in with the address would bind.
                self.store.set(key, value)
                return ACCOUNT_BOUND
            # Two first sign-ins at once: the other one won, so compare with what it wrote.
            stored, state = self._stored_account_id(email)
            if state != _OK or stored is None:
                return ACCOUNT_UNREADABLE
        if not hmac.compare_digest(stored.encode(), digest.encode()):
            return ACCOUNT_CHANGED
        self._record_key_id(key, value)
        return ACCOUNT_SAME

    def _record_key_id(self, key: str, value: str) -> None:
        """A binding from before the key id was recorded gets it now, so a later change
        of ENCRYPTION_KEY is recognised for this address too. Best effort: if it fails,
        the binding is still verified and still holds."""
        store = self._signing_store()
        if store is None:
            return
        current = store.get(key)
        if current is None or current == value:
            return
        try:
            store.replace(key, current, value)
        except Exception:
            logger.warning("account binding key id not recorded", exc_info=True)

    def account_id_bound(self, email: str) -> bool:
        """Tied to an account, or holding a record that refuses sign-in. One signed under
        an earlier key is not: the next sign-in binds it again."""
        return self._stored_account_id(email)[1] in (_OK, _UNREADABLE)

    def reset_account_id(self, email: str) -> bool:
        """Forget which Google account an address is, so the next sign-in with it binds
        again. For the admin only: whoever signs in next gets that person's account."""
        had = self.account_id_bound(email)
        self.store.delete(_account_id_key(email))
        return had

    # ---- deleting an account -------------------------------------------------------

    def _whole(self) -> WholeStore:
        return cast(WholeStore, self.store)

    def _keys_of(self, email: str) -> list[str]:
        """Every key that names this address: `u:{email}:...`, and the shared ones such as
        `term:activity:{email}` or `bridge:inbox:{email}#{grant}`. The address must be a
        whole part of the key, so ann@example.com never matches ann@example.com.au or
        joann@example.com."""
        named = re.compile(rf"(?:^|:){re.escape(email)}(?=$|[:#])")
        return [key for key in self._whole().keys_containing(email) if named.search(key)]

    def erase(self, email: str) -> int:
        """Delete everything stored under this address, then the sign-in itself. Returns
        how many records went. The admin is refused: their records have no address in
        their keys, and the server cannot run without them.

        The person's data goes first. If that fails they are still signed in and can try
        again; the records that let them in are only removed once the rest is gone."""
        tenant_prefix(email)  # refuses an address that could break out of its own key
        if email == self.admin_email:
            raise ValueError("the admin account cannot be erased")
        sign_in = {_account_id_key(email), _sessions_index(email)}
        data = [key for key in self._keys_of(email) if key not in sign_in]
        # Which account each open access request belongs to: the address is in the value.
        store = self._whole()
        owners = store.keys_containing("reqowner:")
        whose = self.store.read_many([(key, None) for key in owners]) if owners else []
        data += [key for key, who in zip(owners, whose, strict=True) if who == email]
        store.delete_many(data)
        # Now what lets them in: off the list of people first, so no request gets in while
        # the rest goes. Again every key, because a call that was already running when
        # their assistants were disconnected may have written a last row.
        self.store.hdel(USERS_INDEX, email)
        try:
            sessions = self.store.hgetall(_sessions_index(email))
            rest = self._keys_of(email)
            rest += [key for key in sessions if key.startswith(_SESSION_PREFIX)]
            store.delete_many(rest)
        except Exception:
            # Back on the list: their session still works, so they can try again.
            self.remember_user(email)
            raise
        return len(data) + len(rest)

    def has_owner_refresh(self, email: str) -> bool:
        """Any stored Drive sign-in, including an old one that is no longer used."""
        vault = self.vault_for(email)
        record = vault.owner() or vault.legacy_owner()
        return bool(record and record.get("t"))

    def is_known_user(self, email: str) -> bool:
        """Signed in at least once (step 1), or has a stored connection from before."""
        return self.store.hget(USERS_INDEX, email) is not None or self.has_owner_refresh(email)

    def remember_user(self, email: str) -> None:
        if self.store.hget(USERS_INDEX, email) is None:
            self.store.hset(USERS_INDEX, email, json.dumps({"created_at": utc_now()}))

    def created_at(self, email: str) -> str | None:
        raw = self.store.hget(USERS_INDEX, email)
        if not raw:
            return None
        try:
            value = json.loads(raw).get("created_at")
        except ValueError:
            return None
        return str(value) if value else None

    def stored_bot_email(self, email: str) -> str | None:
        record = self.vault_for(email).bot()
        if not record or not record.get("t"):
            return None
        bot = record.get("email")
        return str(bot) if bot else None

    def known_users(self) -> list[str]:
        found = set(self.store.hgetall(USERS_INDEX))
        if self.admin_email and self.has_owner_refresh(self.admin_email):
            found.add(self.admin_email)
        return sorted(found, key=lambda email: (self.created_at(email) or "", email))

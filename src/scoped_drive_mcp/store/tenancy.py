"""Opening each person's store, the users index and dashboard sessions."""

import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from typing import Any

from .backends import (
    KeyValueStore,
    utc_now,
)
from .keys import (
    USERS_INDEX,
)
from .records import (
    TokenVault,
)
from .wrappers import (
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

    def _stored_account_id(self, email: str) -> tuple[str | None, bool]:
        """(the stored digest, whether a record is there that cannot be trusted)."""
        key = _account_id_key(email)
        store = self._signing_store()
        if store is None:
            # Nothing here can be verified, so nothing here is a binding.
            return None, self.store.get(key) is not None
        raw = store.inner.get(key)
        if raw is None:
            return None, False
        # Every binding was written signed: there are none from before signing, so an
        # unsigned one is refused even while REQUIRE_SIGNED_RECORDS=0 lets older kinds
        # of record through. A record that is there but does not verify is not the same
        # as no record: taking it for one would let the next account to sign in bind.
        if not _looks_signed(raw):
            return None, True
        value = store.get(key)
        return (None, True) if value is None else (str(value), False)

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
        digest = _account_id_digest(sub)
        stored, unreadable = self._stored_account_id(email)
        if unreadable:
            return ACCOUNT_UNREADABLE
        outcome = ACCOUNT_SAME
        if stored is None:
            if self.store.set_if_absent(_account_id_key(email), digest, ex=_FOR_GOOD):
                # The claim had to carry an expiry (the store's set-if-absent takes one).
                # The winner writes the same value again without one, so the binding
                # does not lapse. Should this second write fail, the binding still holds
                # for _FOR_GOOD; after that the next sign-in with the address would bind.
                self.store.set(_account_id_key(email), digest)
                return ACCOUNT_BOUND
            # Two first sign-ins at once: the other one won, so compare with what it wrote.
            stored, unreadable = self._stored_account_id(email)
            if unreadable or stored is None:
                return ACCOUNT_UNREADABLE
        if not hmac.compare_digest(stored.encode(), digest.encode()):
            outcome = ACCOUNT_CHANGED
        return outcome

    def account_id_bound(self, email: str) -> bool:
        stored, unreadable = self._stored_account_id(email)
        return stored is not None or unreadable

    def reset_account_id(self, email: str) -> bool:
        """Forget which Google account an address is, so the next sign-in with it binds
        again. For the admin only: whoever signs in next gets that person's account."""
        had = self.account_id_bound(email)
        self.store.delete(_account_id_key(email))
        return had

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

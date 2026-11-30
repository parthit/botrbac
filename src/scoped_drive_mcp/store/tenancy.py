"""Opening each person's store, the users index and dashboard sessions."""

import hashlib
import hmac
import json
import logging
import re
import secrets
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
    tenant_prefix,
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


def _account_id_key(email: str) -> str:
    # tenant_prefix refuses an address that could break out of its own key.
    tenant_prefix(email)
    return ACCOUNT_ID_KEY + email


def _account_id_digest(sub: str) -> str:
    return hashlib.sha256(("google:" + sub).encode()).hexdigest()


def _session_key(sid: str) -> str:
    return "session:" + hashlib.sha256(sid.encode()).hexdigest()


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
        self.store.set(_session_key(sid), email, ex=ttl)
        return sid

    def session_alive(self, sid: Any, email: str) -> bool:
        if not isinstance(sid, str) or not sid:
            return False
        return self.store.get(_session_key(sid)) == email

    def close_session(self, sid: Any) -> None:
        if isinstance(sid, str) and sid:
            self.store.delete(_session_key(sid))

    # ---- which Google account an address is ----------------------------------------

    def _stored_account_id(self, email: str) -> tuple[str | None, bool]:
        """(the stored digest, whether a record is there that could not be read)."""
        key = _account_id_key(email)
        value = self.store.get(key)
        if value is not None:
            return str(value), False
        # A signing store answers None for a record whose signature fails (or that has
        # none while signatures are required). That is not the same as no record: taking
        # it for one would let the next account to sign in bind itself.
        inner = getattr(self.store, "inner", None) if isinstance(self.store, SignedStore) else None
        return None, inner is not None and inner.get(key) is not None

    def bind_account_id(self, email: str, sub: object) -> str:
        """Check a sign-in's Google account id against the one this address is bound to,
        binding it when there is none. `email` is already lower-cased and usable."""
        if not isinstance(sub, str) or not _ACCOUNT_ID.fullmatch(sub):
            return ACCOUNT_NO_ID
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

    def actor_store(self) -> ActorStore:
        return ActorStore(self.store, self.admin_email)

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

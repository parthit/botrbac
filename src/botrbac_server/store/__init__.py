"""Persistent state: the allowlist, access requests' storage, encrypted OAuth tokens and the
activity log.

Everything sits behind the small `KeyValueStore` protocol so tests (and local development
without Redis) can use `MemoryStore`. In production `RedisStore` talks to Upstash Redis over
its REST API, and `PostgresStore` talks to Neon when `DATABASE_URL` or `POSTGRES_URL` is set.
All keys are prefixed with `sdm:`. The admin keeps the original key names. Every other person
is stored under `u:{email}:` on that same prefixed store.

The code is split by layer: `protocol`, `memory`, `redis` and `backends` (the protocol and
the three stores; Postgres is the one in `backends`), `keys` (key names and limits),
`wrappers` (prefixed, signed and per-person views), `records` (allowlist, token vault,
activity) and `tenancy` (each person's store and sessions). Choosing the store and the
one-off Redis-to-Postgres copy live here. Import from `store`, not from the parts.
"""

import logging
from typing import Any

from ..jsontext import json_object
from .backends import PostgresStore
from .keys import (
    ACCESS_EDIT,
    ACCESS_READ,
    ACTIVITY_CHANGES_KEY,
    ACTIVITY_KEY,
    ACTIVITY_MAX,
    AGENT_ROLES_KEY,
    ALLOWLIST_KEY,
    AUDIENCE_LINKED,
    BOT_TOKEN_KEY,
    EXTERNAL_ALLOWLIST_KEY,
    GMAIL_ALLOWLIST_KEY,
    GMAIL_EPOCH_KEY,
    GMAIL_TOKEN_KEY,
    GOOGLE_CALENDAR_ALLOWLIST_KEY,
    GOOGLE_CALENDAR_EPOCH_KEY,
    GOOGLE_CALENDAR_TOKEN_KEY,
    KEY_PREFIX,
    NOTION_ALLOWLIST_KEY,
    NOTION_EPOCH_KEY,
    NOTION_TOKEN_KEY,
    ONEDRIVE_ALLOWLIST_KEY,
    ONEDRIVE_EPOCH_KEY,
    ONEDRIVE_TOKEN_KEY,
    OUTLOOK_ALLOWLIST_KEY,
    OUTLOOK_CALENDAR_ALLOWLIST_KEY,
    OUTLOOK_CALENDAR_TOKEN_KEY,
    OUTLOOK_TOKEN_KEY,
    OWNER_ENDED_KEY,
    OWNER_TOKEN_KEY,
    REDIS_IMPORT_FLAG,
    REDIS_IMPORT_LOCK,
    REDIS_IMPORT_LOCK_TTL,
    TWITTER_ACTIONS_KEY,
    TWITTER_ALLOWLIST_KEY,
    TWITTER_EPOCH_KEY,
    TWITTER_TOKEN_KEY,
    USERS_INDEX,
)
from .memory import MemoryStore
from .protocol import (
    KeyValueStore,
    log_rows,
    parse_inbox_token,
    read_many,
    utc_now,
)
from .records import (
    ALL_ASSISTANTS,
    KEPT_OUT_FIELD,
    NEVER_ENDS,
    ActivityLog,
    AllowEntry,
    Allowlist,
    FirstReads,
    HiddenFiles,
    KeptOutEntry,
    TokenVault,
)
from .redis import (
    RedisStore,
)
from .tenancy import (
    ACCOUNT_BOUND,
    ACCOUNT_CHANGED,
    ACCOUNT_NO_ID,
    ACCOUNT_NO_SIGNING,
    ACCOUNT_SAME,
    ACCOUNT_UNREADABLE,
    TenantDirectory,
    account_id_key,
)
from .wrappers import (
    SIGNED_MARK,
    UNSIGNED_CONTENT_UNTIL,
    ActorStore,
    KeyRing,
    PrefixedStore,
    SignedStore,
    previous_keys,
    purpose_fernet,
    sign_existing_records,
    signing_key,
    signs,
    tenant_prefix,
    usable_email,
)

__all__ = [
    "ACCESS_EDIT",
    "ACCESS_READ",
    "ACCOUNT_BOUND",
    "ACCOUNT_CHANGED",
    "ACCOUNT_NO_ID",
    "ACCOUNT_NO_SIGNING",
    "ACCOUNT_SAME",
    "ACCOUNT_UNREADABLE",
    "ACTIVITY_CHANGES_KEY",
    "ACTIVITY_KEY",
    "ACTIVITY_MAX",
    "AGENT_ROLES_KEY",
    "ALLOWLIST_KEY",
    "AUDIENCE_LINKED",
    "ActivityLog",
    "ActorStore",
    "ALL_ASSISTANTS",
    "NEVER_ENDS",
    "AllowEntry",
    "Allowlist",
    "BOT_TOKEN_KEY",
    "EXTERNAL_ALLOWLIST_KEY",
    "FirstReads",
    "GMAIL_ALLOWLIST_KEY",
    "GMAIL_EPOCH_KEY",
    "GMAIL_TOKEN_KEY",
    "GOOGLE_CALENDAR_ALLOWLIST_KEY",
    "GOOGLE_CALENDAR_EPOCH_KEY",
    "GOOGLE_CALENDAR_TOKEN_KEY",
    "OUTLOOK_ALLOWLIST_KEY",
    "OUTLOOK_CALENDAR_ALLOWLIST_KEY",
    "OUTLOOK_CALENDAR_TOKEN_KEY",
    "OUTLOOK_TOKEN_KEY",
    "HiddenFiles",
    "KEPT_OUT_FIELD",
    "KEY_PREFIX",
    "KeptOutEntry",
    "KeyRing",
    "KeyValueStore",
    "MemoryStore",
    "NOTION_ALLOWLIST_KEY",
    "NOTION_EPOCH_KEY",
    "NOTION_TOKEN_KEY",
    "ONEDRIVE_ALLOWLIST_KEY",
    "ONEDRIVE_EPOCH_KEY",
    "ONEDRIVE_TOKEN_KEY",
    "OWNER_ENDED_KEY",
    "OWNER_TOKEN_KEY",
    "PostgresStore",
    "PrefixedStore",
    "REDIS_IMPORT_FLAG",
    "REDIS_IMPORT_LOCK",
    "REDIS_IMPORT_LOCK_TTL",
    "REDIS_IMPORT_STARTED",
    "REDIS_MOVED_MARKER",
    "RedisStore",
    "SIGNED_MARK",
    "SignedStore",
    "StoreImportError",
    "TWITTER_ACTIONS_KEY",
    "TWITTER_ALLOWLIST_KEY",
    "TWITTER_EPOCH_KEY",
    "TWITTER_TOKEN_KEY",
    "TenantDirectory",
    "TokenVault",
    "UNSIGNED_CONTENT_UNTIL",
    "USERS_INDEX",
    "account_id_key",
    "build_store",
    "import_admin_keys",
    "log_rows",
    "parse_inbox_token",
    "previous_keys",
    "purpose_fernet",
    "read_many",
    "sign_existing_records",
    "signing_key",
    "signs",
    "tenant_prefix",
    "usable_email",
    "utc_now",
]

# One logger name for the whole package, which log searches use.
logger = logging.getLogger("botrbac_server.store")


def _copy_string(source: KeyValueStore, dest: KeyValueStore, key: str) -> None:
    value = source.get(key)
    if value is not None:
        dest.set(key, value)


def _copy_hash(source: KeyValueStore, dest: KeyValueStore, key: str) -> None:
    for name, value in source.hgetall(key).items():
        dest.hset(key, name, value)


def _copy_list(source: KeyValueStore, dest: KeyValueStore, key: str) -> None:
    """Replace `key` with the source list in one step.

    Pushing one item at a time lets two copies interleave and duplicate the list.
    """
    dest.replace_list(key, source.lrange(key, 0, -1))


class StoreImportError(RuntimeError):
    """The admin store was not copied, so Postgres must not be served."""


# Written into Redis (the source) once the copy has finished. A Postgres writer cannot
# remove it, so deleting the flag in Postgres does not bring the old Redis records back.
REDIS_MOVED_MARKER = "sdm:meta:moved_to_postgres"
# On Postgres while a copy is under way, so a copy that failed part-way is finished on the
# next start instead of being taken for "Postgres already has the admin's records".
REDIS_IMPORT_STARTED = "sdm:meta:redis_admin_import_started"


def _dest_has_admin_records(dest: KeyValueStore) -> bool:
    """Whether Postgres already holds any of the records the copy would write."""
    for key in (ALLOWLIST_KEY, EXTERNAL_ALLOWLIST_KEY, USERS_INDEX):
        if dest.hgetall(KEY_PREFIX + key):
            return True
    for key in (OWNER_TOKEN_KEY, BOT_TOKEN_KEY):
        if dest.get(KEY_PREFIX + key) is not None:
            return True
    for key in (ACTIVITY_KEY, ACTIVITY_CHANGES_KEY, "requests:index"):
        if dest.lrange(KEY_PREFIX + key, 0, 0):
            return True
    return False


def _mark_source_moved(source: KeyValueStore) -> None:
    """Record in Redis that its admin records now live in Postgres. Best effort: a Redis
    that refuses the write leaves the Postgres flag as the only guard."""
    try:
        if source.get(REDIS_MOVED_MARKER) is None:
            source.set(REDIS_MOVED_MARKER, utc_now())
    except Exception as exc:
        logger.warning(
            "could not mark the Redis store as moved to Postgres (%s)", type(exc).__name__
        )


def import_admin_keys(source: KeyValueStore, dest: KeyValueStore) -> None:
    """Copy the admin's Redis records into Postgres once.

    Only the legacy admin keys move: allowlist, encrypted tokens, requests and activity.
    OAuth grants and other people's prefixes are left where they are. A flag on the
    destination stops a second copy. The flag is written only after the copy finishes.
    A lock so two serverless instances cannot both copy the activity list and the
    request index. The loser raises `StoreImportError` and must not be served as the
    live store. Lists are replaced in one step so a retry cannot splice duplicates in.

    The flag is an unsigned row, so it is not the only guard: someone who can write to
    Postgres but has no ENCRYPTION_KEY could delete it, and a second copy would put back
    allowlist entries and sign-ins the admin removed since the move. So the copy also
    (1) marks Redis itself once it is done, and never runs while that mark is there, and
    (2) never runs into a Postgres that already holds any admin record, unless the mark
    of a copy that failed part-way is there.
    """
    if dest.get(REDIS_IMPORT_FLAG):
        _mark_source_moved(source)
        return
    if source.get(REDIS_MOVED_MARKER) is not None:
        logger.warning(
            "the Redis store was already copied to Postgres and the Postgres flag is "
            "missing; not copying again. Remove the Redis variables."
        )
        dest.set(REDIS_IMPORT_FLAG, utc_now())
        return
    claim = getattr(dest, "set_if_absent", None)
    if claim is None or not claim(REDIS_IMPORT_LOCK, utc_now(), REDIS_IMPORT_LOCK_TTL):
        raise StoreImportError("admin store copy is already running")
    try:
        if dest.get(REDIS_IMPORT_FLAG):
            return
        if dest.get(REDIS_IMPORT_STARTED) is None and _dest_has_admin_records(dest):
            logger.warning(
                "Postgres already holds the admin's records; not copying them from Redis. "
                "Remove the Redis variables."
            )
            dest.set(REDIS_IMPORT_FLAG, utc_now())
            _mark_source_moved(source)
            return
        dest.set(REDIS_IMPORT_STARTED, utc_now())
        _copy_hash(source, dest, KEY_PREFIX + ALLOWLIST_KEY)
        _copy_hash(source, dest, KEY_PREFIX + EXTERNAL_ALLOWLIST_KEY)
        _copy_string(source, dest, KEY_PREFIX + OWNER_TOKEN_KEY)
        _copy_string(source, dest, KEY_PREFIX + BOT_TOKEN_KEY)
        _copy_list(source, dest, KEY_PREFIX + ACTIVITY_KEY)
        _copy_list(source, dest, KEY_PREFIX + ACTIVITY_CHANGES_KEY)
        index_key = KEY_PREFIX + "requests:index"
        _copy_list(source, dest, index_key)
        for rid in dest.lrange(index_key, 0, -1):
            raw = source.get(f"{KEY_PREFIX}req:{rid}")
            if raw is None:
                continue
            dest.set(f"{KEY_PREFIX}req:{rid}", raw)
            try:
                file_id = json_object(raw).get("file_id")
            except ValueError:
                file_id = None
            if isinstance(file_id, str) and file_id:
                _copy_string(source, dest, f"{KEY_PREFIX}req:pending:{file_id}")
        _scan_request_keys(source, dest)
        dest.set(REDIS_IMPORT_FLAG, utc_now())
        dest.delete(REDIS_IMPORT_STARTED)
        _mark_source_moved(source)
    finally:
        try:
            dest.delete(REDIS_IMPORT_LOCK)
        except Exception as exc:
            # The driver message can contain the connection URL.
            logger.warning(
                "releasing the Redis-to-Postgres import lock failed (%s)",
                type(exc).__name__,
            )


def _scan_request_keys(source: KeyValueStore, dest: KeyValueStore) -> None:
    """Copy any `sdm:req:*` key Redis can scan, including ones missing from the index."""
    client = getattr(source, "_redis", None)
    scan = getattr(client, "scan", None)
    if scan is None:
        return
    cursor: int | str = 0
    while True:
        cursor, keys = scan(cursor, match=f"{KEY_PREFIX}req:*", count=200)
        for key in keys or []:
            full = str(key)
            _copy_string(source, dest, full)
        if cursor in (0, "0"):
            return


def build_store(settings: Any) -> PrefixedStore:
    if settings.postgres_configured:
        inner: KeyValueStore = PostgresStore(settings.postgres_url)
        if settings.redis_configured:
            redis = RedisStore(
                settings.redis_rest_url, settings.redis_rest_token.get_secret_value().strip()
            )
            logger.warning(
                "both Postgres and Redis are configured: Postgres is the store, and the "
                "admin's Redis records are copied into it once. Once that copy is done, "
                "remove the Redis variables (UPSTASH_REDIS_REST_* / KV_REST_API_*)."
            )
            try:
                import_admin_keys(redis, inner)
            except StoreImportError:
                raise
            except Exception as exc:
                # The exception text from the driver can contain the connection URL.
                logger.warning(
                    "copying the admin store from Redis to Postgres failed (%s)",
                    type(exc).__name__,
                )
                raise StoreImportError("admin store was not copied from Redis") from None
        return PrefixedStore(inner)
    if settings.redis_configured:
        inner = RedisStore(
            settings.redis_rest_url, settings.redis_rest_token.get_secret_value().strip()
        )
    else:
        inner = MemoryStore()
    return PrefixedStore(inner)

"""The Postgres backend: `PostgresStore`, with the SQL it runs and its settings.

The protocol is in `protocol.py`, the in-memory store in `memory.py` and Upstash Redis
in `redis.py`.
"""

import contextlib
import ipaddress
import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Any

from .protocol import (
    Budget,
    HashValue,
    NewRow,
    Once,
    OverNote,
    Read,
)

# One logger name for the whole package, which log searches use.
logger = logging.getLogger("botrbac_server.store")


# A fixed window, like Redis and MemoryStore: the expiry is set when the counter starts
# (a new row, an expired one, or one that did not hold a number) and kept on later hits,
# so steady traffic cannot keep pushing the window out.
_PG_INCR_SQL = """
INSERT INTO sdm_kv (key, value, expires_at)
VALUES (%(key)s, GREATEST(%(by)s::bigint, 0)::text, NOW() + (%(ex)s * INTERVAL '1 second'))
ON CONFLICT (key) DO UPDATE
SET value = (
    CASE
        WHEN sdm_kv.expires_at IS NOT NULL AND sdm_kv.expires_at <= NOW()
            THEN GREATEST(%(by)s::bigint, 0)
        WHEN sdm_kv.value ~ '^[0-9]+$'
            THEN GREATEST(sdm_kv.value::bigint + %(by)s::bigint, 0)
        ELSE GREATEST(%(by)s::bigint, 0)
    END
)::text,
expires_at = (
    CASE
        WHEN sdm_kv.expires_at IS NOT NULL AND sdm_kv.expires_at <= NOW()
            THEN EXCLUDED.expires_at
        WHEN sdm_kv.value ~ '^[0-9]+$' THEN sdm_kv.expires_at
        ELSE EXCLUDED.expires_at
    END
)
RETURNING value
"""


# `read_many` as one statement: each (key, field) pair in order, from the strings when
# the field is NULL and from the hashes when it is not. An expired string reads as missing.
_PG_READ_MANY_SQL = """
SELECT COALESCE(k.value, h.value)
FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY AS r(key, field, ord)
LEFT JOIN sdm_kv k
    ON r.field IS NULL AND k.key = r.key
    AND (k.expires_at IS NULL OR k.expires_at > NOW())
LEFT JOIN sdm_hash h
    ON r.field IS NOT NULL AND h.key = r.key AND h.field = r.field
ORDER BY r.ord
"""

# `log_row` as one statement. Each step is a CTE that reads the one before it:
#   first    the once key is claimed (a new row, or one that had expired); with no once
#            key it is simply one row.
#   counts   every budget counter goes up by one, as in _PG_INCR_SQL, only if `first`.
#   verdict  how many counters are past their limit, and how many just passed it.
#   pushed   the row, or the "over" note, goes onto its list.
#   trimmed  that list keeps its newest rows. The statement cannot see the row it just
#            added, so it keeps one fewer of the others. Two of these at the same moment
#            cannot see each other's row either, so the list can be one over until the
#            next row trims it.
_PG_LOG_ROW_SQL = """
WITH budgets AS (
    SELECT * FROM unnest(%(counters)s::text[], %(lifetimes)s::int[], %(limits)s::bigint[])
        AS b(key, ex, lim)
),
first AS (
    {first}
),
counts AS (
    INSERT INTO sdm_kv (key, value, expires_at)
    SELECT b.key, '1', NOW() + (b.ex * INTERVAL '1 second')
    FROM budgets b
    WHERE EXISTS (SELECT 1 FROM first)
    ON CONFLICT (key) DO UPDATE
    SET value = (
        CASE
            WHEN sdm_kv.expires_at IS NOT NULL AND sdm_kv.expires_at <= NOW() THEN 1
            WHEN sdm_kv.value ~ '^[0-9]+$' THEN sdm_kv.value::bigint + 1
            ELSE 1
        END
    )::text,
    expires_at = (
        CASE
            WHEN sdm_kv.expires_at IS NOT NULL AND sdm_kv.expires_at <= NOW()
                THEN EXCLUDED.expires_at
            WHEN sdm_kv.value ~ '^[0-9]+$' THEN sdm_kv.expires_at
            ELSE EXCLUDED.expires_at
        END
    )
    RETURNING key, value::bigint AS n
),
verdict AS (
    SELECT
        EXISTS (SELECT 1 FROM first) AS first,
        (SELECT count(*) FROM counts c JOIN budgets b USING (key) WHERE c.n > b.lim) AS over,
        (SELECT count(*) FROM counts c JOIN budgets b USING (key) WHERE c.n = b.lim + 1)
            AS just_over
),
new AS MATERIALIZED (
    SELECT %(key)s::text AS key, %(value)s::text AS value FROM verdict WHERE first AND over = 0
    UNION ALL
    SELECT %(over_key)s, %(over_value)s FROM verdict
    WHERE first AND over = 1 AND just_over = 1 AND %(over_key)s::text IS NOT NULL
),
locked AS MATERIALIZED (
    SELECT key, value, pg_advisory_xact_lock(%(lock)s, hashtext(key)) FROM new
),
pushed AS (
    INSERT INTO sdm_list (key, value)
    SELECT key, value FROM locked
    RETURNING key
),
trimmed AS (
    DELETE FROM sdm_list l USING pushed p
    WHERE l.key = p.key AND l.pos NOT IN (
        SELECT pos FROM sdm_list WHERE key = p.key
        ORDER BY pos DESC LIMIT %(keep)s
    )
)
SELECT first, over, just_over, (SELECT count(*) FROM pushed) FROM verdict
"""
_PG_LOG_ROW_ALWAYS = "SELECT 1"
# As set_if_absent: a row only for a key that was missing or had expired.
_PG_LOG_ROW_ONCE = """
    INSERT INTO sdm_kv (key, value, expires_at)
    VALUES (%(once)s, '1', NOW() + (%(once_ex)s * INTERVAL '1 second'))
    ON CONFLICT (key) DO UPDATE
    SET value = EXCLUDED.value, expires_at = EXCLUDED.expires_at
    WHERE sdm_kv.expires_at IS NOT NULL AND sdm_kv.expires_at <= NOW()
    RETURNING 1
"""

# `log_rows` as one statement: the once keys are claimed as in set_if_absent, the rows whose
# key was new go onto their lists in the order given (`pos` counts up in that order), and
# `also` is set. A row on two lists comes twice in `lists`.
_PG_LOG_ROWS_SQL = """
WITH claimed AS (
    INSERT INTO sdm_kv (key, value, expires_at)
    SELECT s.key, s.mark, NOW() + (%(ex)s * INTERVAL '1 second')
    FROM unnest(%(once)s::text[], %(marks)s::text[]) AS s(key, mark)
    ON CONFLICT (key) DO UPDATE
    SET value = EXCLUDED.value, expires_at = EXCLUDED.expires_at
    WHERE sdm_kv.expires_at IS NOT NULL AND sdm_kv.expires_at <= NOW()
    RETURNING key
),
new AS MATERIALIZED (
    SELECT r.list, r.value, r.ord
    FROM unnest(%(lists)s::text[], %(row_once)s::text[], %(values)s::text[])
        WITH ORDINALITY AS r(list, once, value, ord)
    JOIN claimed c ON c.key = r.once
),
locked AS MATERIALIZED (
    SELECT pg_advisory_xact_lock(%(lock)s, l.id)
    FROM (SELECT DISTINCT hashtext(list) AS id FROM new ORDER BY 1 OFFSET 0) l
),
pushed AS (
    INSERT INTO sdm_list (key, value)
    SELECT n.list, n.value FROM new n
    WHERE (SELECT count(*) FROM locked) > 0
    ORDER BY n.ord
),
also AS (
    INSERT INTO sdm_hash (key, field, value)
    SELECT %(hash)s, %(field)s, %(value)s WHERE %(hash)s::text IS NOT NULL
    ON CONFLICT (key, field) DO UPDATE SET value = EXCLUDED.value
)
SELECT key FROM claimed
"""


def _close_quietly(conn: Any) -> None:
    with contextlib.suppress(Exception):  # noqa: BLE001 - already unusable
        conn.close()


# An idle Postgres connection is reused only this soon after its last statement. A
# serverless instance is frozen between requests and the pooler closes idle sockets, so
# an older one is replaced instead of trusted.
PG_IDLE_SECONDS = 10.0
# Idle connections kept. A dashboard page makes up to eight reads side by side (the nav
# badges and the page's own, pages/common.py `warm`), and each needs a connection: with
# fewer kept than that, every page would open new ones (TCP, TLS and sign-in each time)
# and close them again when it was done.
PG_POOL_SIZE = 8
# Expired rows are only removed when their own key is read again, so keys that are
# written once (rate-limit windows, idempotency marks, abandoned upload pieces) need a
# sweep. An instance runs a small one (PG_SWEEP_INLINE rows) at most this often, inside
# whichever request comes next; the daily cron runs full batches until none are left.
PG_SWEEP_EVERY = 3600.0
# Advisory lock key that makes instances create the schema one at a time. Any fixed
# 64-bit number works; this one spells "sdm_ddl" in ASCII.
PG_SCHEMA_LOCK = 0x73646D5F64646C
# The first half of the lock a list is added to under ("sdml"); the second is its key's hash.
# A row gets its number when it is written and is there for others once its transaction ends.
# Without the lock a later number can be seen first, and somebody who reads "what came after
# this row" (events/log.py) would never see the one that was slower. Always the last lock a
# statement takes, and several in order, so no two wait for each other.
PG_LIST_LOCK = 0x73646D6C
PG_SWEEP_BATCH = 5000
PG_SWEEP_INLINE = 500

# The tables and indexes, in the order they are created.
_PG_SCHEMA = {
    "sdm_kv": """
        CREATE TABLE IF NOT EXISTS sdm_kv (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            expires_at TIMESTAMPTZ
        )
    """,
    "sdm_hash": """
        CREATE TABLE IF NOT EXISTS sdm_hash (
            key TEXT NOT NULL,
            field TEXT NOT NULL,
            value TEXT NOT NULL,
            PRIMARY KEY (key, field)
        )
    """,
    "sdm_list": """
        CREATE TABLE IF NOT EXISTS sdm_list (
            pos BIGSERIAL PRIMARY KEY,
            key TEXT NOT NULL,
            value TEXT NOT NULL
        )
    """,
    "sdm_list_key_pos": """
        CREATE INDEX IF NOT EXISTS sdm_list_key_pos ON sdm_list (key, pos DESC)
    """,
    # For sweep_expired: only rows that can expire are indexed.
    "sdm_kv_expires": """
        CREATE INDEX IF NOT EXISTS sdm_kv_expires ON sdm_kv (expires_at)
        WHERE expires_at IS NOT NULL
    """,
}
_PG_MISSING_SQL = "SELECT name FROM unnest(%s::text[]) AS n(name) WHERE to_regclass(name) IS NULL"


def _is_local_host(host: str) -> bool:
    """A Unix socket (a path, or an abstract one starting with @) or a loopback address."""
    if not host or host.startswith(("/", "@")) or host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _default_sslmode(url: str) -> dict[str, Any]:
    """`{"sslmode": "require"}` when `url` names no sslmode and reaches another computer.

    libpq's own default, `prefer`, falls back to plain text when the server (or anyone in
    the path) says it has no TLS, so the password and every record would cross the
    network in the clear. A URL that names an sslmode, or a PGSSLMODE in the environment,
    is left alone, and so is a Unix socket or loopback address, where TLS adds nothing.
    """
    if os.environ.get("PGSSLMODE"):
        return {}
    try:
        from psycopg.conninfo import conninfo_to_dict

        params = conninfo_to_dict(url)
    except Exception:  # noqa: BLE001 - see below
        # psycopg reports a URL it cannot read when it connects; its text is not repeated
        # here because it can contain the password.
        return {}
    if params.get("sslmode"):
        return {}
    # hostaddr wins over host when libpq connects; with neither, PGHOST(ADDR) or a socket.
    where = (
        params.get("hostaddr")
        or params.get("host")
        or os.environ.get("PGHOSTADDR")
        or os.environ.get("PGHOST")
        or ""
    )
    hosts = str(where).split(",")
    if all(_is_local_host(host.strip()) for host in hosts):
        return {}
    return {"sslmode": "require"}


class PostgresStore:
    """Postgres as a key-value store.

    A few connections are kept per instance and reused while they are fresh, so the ten
    or so store calls one request makes share one TCP + TLS + auth handshake instead of
    paying for it each time. Nothing is retried: a statement that fails is reported, as
    before, and its connection is dropped.
    """

    kind = "postgres"

    def __init__(self, url: str):
        self._url = url
        self._ssl = _default_sslmode(url)
        self._ready = False
        # When creating the tables last got no answer (time.monotonic).
        self._schema_silent_at = float("-inf")
        self._lock = threading.Lock()
        self._idle: list[tuple[Any, float]] = []  # (connection, last used), newest last
        self._idle_lock = threading.Lock()
        # The first sweep comes a minute into an instance's life, then every PG_SWEEP_EVERY.
        self._swept_at = time.monotonic() - PG_SWEEP_EVERY + 60

    def __repr__(self) -> str:
        return "PostgresStore(kind='postgres')"

    def _connect(self) -> Any:
        from .pg_connection import Connection

        # Neon’s pooled URL is PgBouncer in transaction mode, which rejects
        # psycopg’s automatic prepared statements.
        conn = Connection.connect(
            self._url, autocommit=True, connect_timeout=5, prepare_threshold=None, **self._ssl
        )
        try:
            self._ensure(conn)
        except BaseException:
            conn.close()
            raise
        return conn

    def _ensure(self, conn: Any) -> None:
        from .pg_connection import NoAnswerError

        if self._ready:
            return
        asked = time.monotonic()
        with self._lock:
            if self._schema_silent_at >= asked:
                # Whoever held the lock waited the full time for an answer and got none.
                # Waiting that long again, one request after another, would keep the last
                # one for minutes.
                raise NoAnswerError("the database did not answer a request just before this one")
            if self._ready:
                # Another thread may have finished while this one waited for the lock.
                return  # type: ignore[unreachable]
            try:
                self._create_schema(conn)
            except NoAnswerError:
                self._schema_silent_at = time.monotonic()
                raise
            self._ready = True

    @staticmethod
    def _create_schema(conn: Any) -> None:
        """The tables and indexes, each created only if missing.

        Looks first: CREATE INDEX IF NOT EXISTS locks its table against writes even when
        the index is there. Every new instance did that to two tables in one transaction,
        and a write that uses both at that moment ended in a deadlock.

        CREATE ... IF NOT EXISTS is not safe when two sessions run it at the same moment:
        one of them fails with a unique violation on the catalog. A transaction-level
        advisory lock makes instances that start together take turns. One transaction for
        each, so that none holds the locks of two tables."""
        names = list(_PG_SCHEMA)
        found = conn.execute(_PG_MISSING_SQL, (names,)).fetchall()
        missing = {row[0] for row in found}
        for name in names:
            if name in missing:
                with conn.transaction():
                    conn.execute("SELECT pg_advisory_xact_lock(%s)", (PG_SCHEMA_LOCK,))
                    conn.execute(_PG_SCHEMA[name])

    def _checkout(self) -> tuple[Any, bool]:
        """A connection, and whether it is one that was used before."""
        stale: list[Any] = []
        conn = None
        now = time.monotonic()
        with self._idle_lock:
            while self._idle and conn is None:
                candidate, used = self._idle.pop()
                if now - used <= PG_IDLE_SECONDS and not candidate.closed:
                    conn = candidate
                else:
                    stale.append(candidate)
            if conn is not None:
                # Everything left is older than the one just taken.
                stale.extend(c for c, used in self._idle if now - used > PG_IDLE_SECONDS)
                self._idle = [(c, used) for c, used in self._idle if now - used <= PG_IDLE_SECONDS]
        for old in stale:
            _close_quietly(old)
        return (conn, True) if conn is not None else (self._connect(), False)

    def _checkin(self, conn: Any) -> None:
        if not conn.closed and not conn.broken:
            with self._idle_lock:
                if len(self._idle) < PG_POOL_SIZE:
                    self._idle.append((conn, time.monotonic()))
                    return
        _close_quietly(conn)

    def _run(self, fn: Callable[[Any], Any]) -> Any:
        conn, _ = self._checkout()
        return self._finish(conn, fn)

    def _read(self, fn: Callable[[Any], Any]) -> Any:
        """`_run` for a call that only reads. A pooler may close an idle connection
        sooner than PG_IDLE_SECONDS; a read that finds its reused connection dead is
        sent once more on a new one. Writes are never resent: a statement whose answer
        was lost may still have run."""
        import psycopg

        conn, reused = self._checkout()
        if not reused:
            return self._finish(conn, fn)
        try:
            return self._finish(conn, fn)
        except psycopg.OperationalError:
            return self._finish(self._connect(), fn)

    def _finish(self, conn: Any, fn: Callable[[Any], Any]) -> Any:
        try:
            result = fn(conn)
        except BaseException:
            # The statement may have failed half-way: never hand this connection on.
            _close_quietly(conn)
            raise
        self._checkin(conn)
        self._maybe_sweep()
        return result

    def close(self) -> None:
        """Close the idle connections (tests, and a clean shutdown off serverless)."""
        with self._idle_lock:
            idle, self._idle = self._idle, []
        for conn, _ in idle:
            _close_quietly(conn)

    def sweep_expired(self, batch: int = PG_SWEEP_BATCH) -> int:
        """Delete up to `batch` expired rows; returns how many went. A row that someone else
        is changing is left for the next time: waiting for it could end in a deadlock.
        ARRAY, so that the rows are picked once: Postgres may run a plain IN again and again."""

        def sweep(conn: Any) -> int:
            done = conn.execute(
                """
                DELETE FROM sdm_kv WHERE key = ANY(ARRAY(
                    SELECT key FROM sdm_kv
                    WHERE expires_at IS NOT NULL AND expires_at <= NOW()
                    LIMIT %s
                    FOR UPDATE SKIP LOCKED
                ))
                AND expires_at IS NOT NULL AND expires_at <= NOW()
                """,
                (batch,),
            )
            return max(int(done.rowcount or 0), 0)

        self._swept_at = time.monotonic()
        conn, _ = self._checkout()
        try:
            removed = sweep(conn)
        except BaseException:
            _close_quietly(conn)
            raise
        self._checkin(conn)
        return int(removed)

    def sweep_all(self, max_batches: int = 20) -> int:
        """Sweep in batches until nothing expired is left (or `max_batches`, so one run
        stays short). For the scheduled clean-up."""
        removed = 0
        for _ in range(max_batches):
            batch = self.sweep_expired()
            removed += batch
            if batch < PG_SWEEP_BATCH:
                break
        return removed

    def _maybe_sweep(self) -> None:
        if time.monotonic() - self._swept_at < PG_SWEEP_EVERY:
            return
        with self._lock:
            if time.monotonic() - self._swept_at < PG_SWEEP_EVERY:
                return
            self._swept_at = time.monotonic()
        try:
            # Inside someone's request: a small batch. The daily cron takes the rest.
            self.sweep_expired(batch=PG_SWEEP_INLINE)
        except Exception:  # noqa: BLE001 - housekeeping must not fail the caller's request
            logger.warning("could not delete expired Postgres rows", exc_info=True)

    def get(self, key: str) -> str | None:
        def read(conn: Any) -> str | None:
            # An expired row reads as missing; sweep_expired removes it later.
            found = conn.execute(
                """
                SELECT value FROM sdm_kv
                WHERE key = %s AND (expires_at IS NULL OR expires_at > NOW())
                """,
                (key,),
            ).fetchone()
            return None if found is None else str(found[0])

        return self._read(read)

    def getdel(self, key: str) -> str | None:
        def take(conn: Any) -> str | None:
            conn.execute(
                """
                DELETE FROM sdm_kv
                WHERE key = %s AND expires_at IS NOT NULL AND expires_at <= NOW()
                """,
                (key,),
            )
            row = conn.execute(
                """
                DELETE FROM sdm_kv
                WHERE key = %s AND (expires_at IS NULL OR expires_at > NOW())
                RETURNING value
                """,
                (key,),
            ).fetchone()
            return None if row is None else str(row[0])

        return self._run(take)

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        def write(conn: Any) -> None:
            if ex:
                conn.execute(
                    """
                    INSERT INTO sdm_kv (key, value, expires_at)
                    VALUES (%s, %s, NOW() + (%s * INTERVAL '1 second'))
                    ON CONFLICT (key) DO UPDATE
                    SET value = EXCLUDED.value, expires_at = EXCLUDED.expires_at
                    """,
                    (key, value, ex),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO sdm_kv (key, value, expires_at)
                    VALUES (%s, %s, NULL)
                    ON CONFLICT (key) DO UPDATE
                    SET value = EXCLUDED.value, expires_at = NULL
                    """,
                    (key, value),
                )

        self._run(write)

    def delete(self, key: str) -> None:
        def wipe(conn: Any) -> None:
            conn.execute("DELETE FROM sdm_kv WHERE key = %s", (key,))
            conn.execute("DELETE FROM sdm_hash WHERE key = %s", (key,))
            conn.execute("DELETE FROM sdm_list WHERE key = %s", (key,))

        self._run(wipe)

    def hset(self, key: str, field: str, value: str) -> None:
        def write(conn: Any) -> None:
            conn.execute(
                """
                INSERT INTO sdm_hash (key, field, value) VALUES (%s, %s, %s)
                ON CONFLICT (key, field) DO UPDATE SET value = EXCLUDED.value
                """,
                (key, field, value),
            )

        self._run(write)

    def swap(self, key: str, old: str | None, new: str) -> bool:
        if old is None:
            return self.set_if_absent(key, new, None)

        def write(conn: Any) -> bool:
            row = conn.execute(
                """
                UPDATE sdm_kv SET value = %s
                WHERE key = %s AND value = %s AND (expires_at IS NULL OR expires_at > NOW())
                RETURNING 1
                """,
                (new, key, old),
            ).fetchone()
            return row is not None

        return bool(self._run(write))

    def hswap(self, key: str, field: str, old: str | None, new: str) -> bool:
        def create(conn: Any) -> bool:
            row = conn.execute(
                """
                INSERT INTO sdm_hash (key, field, value) VALUES (%s, %s, %s)
                ON CONFLICT (key, field) DO NOTHING
                RETURNING 1
                """,
                (key, field, new),
            ).fetchone()
            return row is not None

        if old is None:
            return bool(self._run(create))

        def write(conn: Any) -> bool:
            row = conn.execute(
                """
                UPDATE sdm_hash SET value = %s
                WHERE key = %s AND field = %s AND value = %s
                RETURNING 1
                """,
                (new, key, field, old),
            ).fetchone()
            return row is not None

        return bool(self._run(write))

    def hget(self, key: str, field: str) -> str | None:
        def read(conn: Any) -> str | None:
            row = conn.execute(
                "SELECT value FROM sdm_hash WHERE key = %s AND field = %s", (key, field)
            ).fetchone()
            return None if row is None else str(row[0])

        return self._read(read)

    def hgetall(self, key: str) -> dict[str, str]:
        def read(conn: Any) -> dict[str, str]:
            rows = conn.execute(
                "SELECT field, value FROM sdm_hash WHERE key = %s", (key,)
            ).fetchall()
            return {str(field): str(value) for field, value in rows}

        return self._read(read)

    def hdel(self, key: str, field: str) -> None:
        self._run(
            lambda conn: conn.execute(
                "DELETE FROM sdm_hash WHERE key = %s AND field = %s", (key, field)
            )
        )

    def lpush(self, key: str, value: str) -> None:
        self._run(
            lambda conn: conn.execute(
                "WITH locked AS MATERIALIZED (SELECT pg_advisory_xact_lock(%s, hashtext(%s))) "
                "INSERT INTO sdm_list (key, value) SELECT %s, %s FROM locked",
                (PG_LIST_LOCK, key, key, value),
            )
        )

    def ltrim(self, key: str, start: int, stop: int) -> None:
        def trim(conn: Any) -> None:
            if stop != -1 and stop < start:
                conn.execute("DELETE FROM sdm_list WHERE key = %s", (key,))
                return
            offset = max(start, 0)
            limit = 1_000_000 if stop == -1 else stop - offset + 1
            conn.execute(
                """
                DELETE FROM sdm_list WHERE key = %s AND pos NOT IN (
                    SELECT pos FROM sdm_list WHERE key = %s
                    ORDER BY pos DESC OFFSET %s LIMIT %s
                )
                """,
                (key, key, offset, limit),
            )

        self._run(trim)

    def lrange(self, key: str, start: int, stop: int) -> list[str]:
        def read(conn: Any) -> list[str]:
            if stop != -1 and stop < start:
                return []
            offset = max(start, 0)
            limit = 1_000_000 if stop == -1 else stop - offset + 1
            rows = conn.execute(
                """
                SELECT value FROM sdm_list WHERE key = %s
                ORDER BY pos DESC OFFSET %s LIMIT %s
                """,
                (key, offset, limit),
            ).fetchall()
            return [str(row[0]) for row in rows]

        return self._read(read)

    def lrem(self, key: str, value: str) -> int:
        def remove(conn: Any) -> int:
            result = conn.execute(
                "DELETE FROM sdm_list WHERE key = %s AND value = %s",
                (key, value),
            )
            return int(result.rowcount or 0)

        return int(self._run(remove))

    def lreplace(self, key: str, old: str, new: str) -> int:
        def swap(conn: Any) -> int:
            result = conn.execute(
                "UPDATE sdm_list SET value = %s WHERE key = %s AND value = %s",
                (new, key, old),
            )
            return int(result.rowcount or 0)

        return int(self._run(swap))

    def ldrop_expired(self, key: str, now: int) -> int:
        """Remove expired or malformed inbox rows. A row inserted concurrently stays."""

        def drop(conn: Any) -> int:
            malformed = conn.execute(
                """
                DELETE FROM sdm_list
                WHERE key = %s
                  AND value !~ '^[^|]+\\|[^|]+\\|[0-9]+\\|[0-9]+\\|[01]$'
                """,
                (key,),
            )
            expired = conn.execute(
                """
                DELETE FROM sdm_list
                WHERE key = %s
                  AND value ~ '^[^|]+\\|[^|]+\\|[0-9]+\\|[0-9]+\\|[01]$'
                  AND split_part(value, '|', 4)::bigint <= %s
                """,
                (key, now),
            )
            return int(malformed.rowcount or 0) + int(expired.rowcount or 0)

        return int(self._run(drop))

    def incr(self, key: str, ex: int, by: int = 1) -> int:
        """Add `by` in a single statement. An expired row starts again from zero."""

        def bump(conn: Any) -> int:
            row = conn.execute(_PG_INCR_SQL, {"key": key, "ex": ex, "by": by}).fetchone()
            return int(row[0])

        return int(self._run(bump))

    def set_if_absent(self, key: str, value: str, ex: int | None) -> bool:
        """Insert a row only when the key is missing. An expired row is cleared first.
        `ex` None: the new row does not expire."""

        def claim(conn: Any) -> bool:
            with conn.transaction():
                conn.execute(
                    """
                    DELETE FROM sdm_kv
                    WHERE key = %s AND expires_at IS NOT NULL AND expires_at <= NOW()
                    """,
                    (key,),
                )
                row = conn.execute(
                    """
                    INSERT INTO sdm_kv (key, value, expires_at)
                    VALUES (%s, %s, NOW() + (%s * INTERVAL '1 second'))
                    ON CONFLICT (key) DO NOTHING
                    RETURNING key
                    """,
                    (key, value, ex),
                ).fetchone()
                return row is not None

        return bool(self._run(claim))

    def replace_list(self, key: str, items: list[str]) -> None:
        """Delete and rewrite a list in one transaction. `items` is newest-first."""

        def write(conn: Any) -> None:
            with conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (PG_LIST_LOCK, key))
                conn.execute("DELETE FROM sdm_list WHERE key = %s", (key,))
                for item in reversed(items):
                    conn.execute(
                        "INSERT INTO sdm_list (key, value) VALUES (%s, %s)",
                        (key, item),
                    )

        self._run(write)

    def scan_keys(self, prefix: str, kind: str | None = None) -> list[str]:
        tables = {
            "string": "SELECT key FROM sdm_kv WHERE starts_with(key, %s) "
            "AND (expires_at IS NULL OR expires_at > NOW())",
            "hash": "SELECT DISTINCT key FROM sdm_hash WHERE starts_with(key, %s)",
            "list": "SELECT DISTINCT key FROM sdm_list WHERE starts_with(key, %s)",
        }
        wanted = [kind] if kind is not None else list(tables)

        def read(conn: Any) -> list[str]:
            found: dict[str, None] = {}
            for name in wanted:
                rows = conn.execute(tables[name], (prefix,)).fetchall()
                found.update(dict.fromkeys(str(row[0]) for row in rows))
            return list(found)

        return list(self._read(read))

    def read_many(self, reads: list[Read]) -> list[str | None]:
        if not reads:
            return []

        def read(conn: Any) -> list[str | None]:
            rows = conn.execute(
                _PG_READ_MANY_SQL, ([key for key, _ in reads], [field for _, field in reads])
            ).fetchall()
            return [None if row[0] is None else str(row[0]) for row in rows]

        return list(self._read(read))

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
        sql = _PG_LOG_ROW_SQL.format(first=_PG_LOG_ROW_ONCE if once else _PG_LOG_ROW_ALWAYS)
        params = {
            "lock": PG_LIST_LOCK,
            "key": key,
            "value": value,
            "keep": max(max_items - 1, 0),
            "once": once[0] if once else None,
            "once_ex": once[1] if once else None,
            "counters": [counter for counter, _, _ in budgets],
            "lifetimes": [ex for _, ex, _ in budgets],
            "limits": [limit for _, _, limit in budgets],
            "over_key": over[0] if over else None,
            "over_value": over[1] if over else None,
        }
        if not once:
            del params["once"], params["once_ex"]

        def write(conn: Any) -> str:
            first, passed, just_passed, pushed = conn.execute(sql, params).fetchone()
            if not first:
                return "repeat"
            if not passed:
                return "kept"
            return "noted" if pushed else "over"

        return str(self._run(write))

    def log_rows(self, rows: list[NewRow], ex: int, also: HashValue | None = None) -> list[bool]:
        on_lists = [(key, once, value) for once, _, lists, value in rows for key in lists]
        hash_key, field, hash_value = also or (None, None, None)
        params = {
            "lock": PG_LIST_LOCK,
            "ex": ex,
            "once": [row[0] for row in rows],
            "marks": [row[1] for row in rows],
            "lists": [key for key, _, _ in on_lists],
            "row_once": [once for _, once, _ in on_lists],
            "values": [value for _, _, value in on_lists],
            "hash": hash_key,
            "field": field,
            "value": hash_value,
        }

        def write(conn: Any) -> set[str]:
            return {str(row[0]) for row in conn.execute(_PG_LOG_ROWS_SQL, params).fetchall()}

        new = self._run(write)
        return [row[0] in new for row in rows]

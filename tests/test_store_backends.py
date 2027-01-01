"""One contract for every key-value backend: MemoryStore, PostgresStore and RedisStore.

Production runs on Postgres or Upstash Redis, while the rest of the suite runs on
MemoryStore. These tests pin the behaviour the app relies on, so the three cannot drift
apart: the hand-written SQL and the Lua scripts run against real servers.

Real servers are opt-in (CI starts them as services):
  TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/postgres
  TEST_REDIS_URL=redis://127.0.0.1:6379
Without them only MemoryStore runs. Upstash speaks REST, not the Redis protocol, so a
small RESP client stands in for the `upstash_redis.Redis` object inside RedisStore; the
scripts and commands RedisStore sends are unchanged.
"""

import os
import socket
import threading
import time
import uuid
from urllib.parse import urlparse

import pytest

from botrbac_server.store import MemoryStore, PostgresStore, RedisStore
from botrbac_server.store import backends as store_module
from tests.conftest import FakeClock

DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
REDIS_URL = os.environ.get("TEST_REDIS_URL")


class Resp:
    """Just enough of a Redis client, with the upstash_redis call shapes RedisStore uses."""

    def __init__(self, url: str) -> None:
        parsed = urlparse(url)
        self._sock = socket.create_connection((parsed.hostname, parsed.port or 6379), timeout=5)
        self._file = self._sock.makefile("rb")

    def _call(self, *args: object):
        out = [f"*{len(args)}\r\n".encode()]
        for arg in args:
            data = str(arg).encode()
            out.append(b"$%d\r\n%s\r\n" % (len(data), data))
        self._sock.sendall(b"".join(out))
        return self._read()

    def _read(self):
        line = self._file.readline()
        kind, rest = line[:1], line[1:-2]
        if kind == b"+":
            return rest.decode()
        if kind == b"-":
            raise RuntimeError(rest.decode())
        if kind == b":":
            return int(rest)
        if kind == b"$":
            if rest == b"-1":
                return None
            data = self._file.read(int(rest) + 2)[:-2]
            return data.decode()
        if kind == b"*":
            return None if rest == b"-1" else [self._read() for _ in range(int(rest))]
        raise RuntimeError(f"unexpected reply {line!r}")

    def __getattr__(self, name: str):
        return lambda *args: self._call(name.upper(), *args)

    def set(self, key, value, ex=None, nx=False):
        args = [key, value] + (["EX", ex] if ex else []) + (["NX"] if nx else [])
        return self._call("SET", *args)

    def delete(self, key):
        return self._call("DEL", key)

    def hgetall(self, key):
        flat = self._call("HGETALL", key)
        return dict(zip(flat[::2], flat[1::2], strict=True))

    def eval(self, script, keys, args):
        return self._call("EVAL", script, len(keys), *keys, *args)

    def scan(self, cursor, match, count, type=None):
        kind = ["TYPE", type] if type else []
        return self._call("SCAN", cursor, "MATCH", match, "COUNT", count, *kind)

    def close(self) -> None:
        self._file.close()
        self._sock.close()


class Backend:
    def __init__(self, store, wait) -> None:
        self.store = store
        self.wait = wait  # let `seconds` pass for expiry
        self.ns = f"t{uuid.uuid4().hex[:12]}:"  # keys never collide between tests

    def k(self, name: str) -> str:
        return self.ns + name


@pytest.fixture(scope="module")
def pg_store():
    if not DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set")
    return PostgresStore(DATABASE_URL)


@pytest.fixture(scope="module")
def redis_store():
    if not REDIS_URL:
        pytest.skip("TEST_REDIS_URL is not set")
    store = RedisStore.__new__(RedisStore)
    store._redis = Resp(REDIS_URL)
    yield store
    store._redis.close()


@pytest.fixture(params=["memory", "postgres", "redis"])
def b(request) -> Backend:
    if request.param == "memory":
        clock = FakeClock()
        return Backend(MemoryStore(clock=clock), clock.advance)
    store = request.getfixturevalue(f"{'pg' if request.param == 'postgres' else 'redis'}_store")
    return Backend(store, lambda seconds: time.sleep(seconds + 0.2))


def test_strings(b: Backend) -> None:
    s, key = b.store, b.k("s")
    assert s.get(key) is None and s.getdel(key) is None
    s.set(key, "one")
    s.set(key, "two")
    assert s.get(key) == "two"
    assert s.getdel(key) == "two" and s.get(key) is None
    s.set(key, "x")
    s.delete(key)
    assert s.get(key) is None


def test_compare_and_swap(b: Backend) -> None:
    s, key, h = b.store, b.k("cas"), b.k("h")
    assert s.swap(key, "a", "b") is False and s.get(key) is None
    s.set(key, "a")
    assert s.swap(key, "zzz", "b") is False and s.get(key) == "a"
    assert s.swap(key, "a", "b") is True and s.get(key) == "b"

    assert s.hswap(h, "f", "a", "b") is False and s.hget(h, "f") is None
    s.hset(h, "f", "a")
    assert s.hswap(h, "f", "zzz", "b") is False
    assert s.hswap(h, "f", "a", "b") is True and s.hget(h, "f") == "b"


def test_swap_from_nothing_only_makes_a_record_that_is_not_there(b: Backend) -> None:
    s, key, h = b.store, b.k("made"), b.k("made-h")
    assert s.swap(key, None, "a") is True and s.get(key) == "a"
    assert s.swap(key, None, "b") is False and s.get(key) == "a"
    assert s.hswap(h, "f", None, "a") is True and s.hget(h, "f") == "a"
    assert s.hswap(h, "f", None, "b") is False and s.hget(h, "f") == "a"
    assert s.hswap(h, "g", None, "b") is True and s.hgetall(h) == {"f": "a", "g": "b"}
    # In the place of one that has ended, and then it does not end.
    s.set(b.k("ended"), "old", ex=1)
    b.wait(1)
    assert s.swap(b.k("ended"), None, "new") is True
    b.wait(1)
    assert s.get(b.k("ended")) == "new"


def test_hashes(b: Backend) -> None:
    s, h = b.store, b.k("h")
    assert s.hgetall(h) == {} and s.hget(h, "a") is None
    s.hset(h, "a", "1")
    s.hset(h, "b", "2")
    s.hset(h, "a", "3")
    assert s.hgetall(h) == {"a": "3", "b": "2"}
    s.hdel(h, "a")
    s.hdel(h, "missing")
    assert s.hgetall(h) == {"b": "2"}
    s.delete(h)
    assert s.hgetall(h) == {}


def test_lists_are_newest_first(b: Backend) -> None:
    s, key = b.store, b.k("l")
    assert s.lrange(key, 0, -1) == []
    for value in ("a", "b", "c", "b", "d"):
        s.lpush(key, value)
    assert s.lrange(key, 0, -1) == ["d", "b", "c", "b", "a"]
    assert s.lrange(key, 1, 2) == ["b", "c"]
    assert s.lrange(key, 0, 99) == ["d", "b", "c", "b", "a"]
    assert s.lrange(key, 3, 1) == []

    assert s.lreplace(key, "b", "B") == 2 and s.lreplace(key, "nope", "x") == 0
    assert s.lrange(key, 0, -1) == ["d", "B", "c", "B", "a"]  # in place, order kept
    assert s.lrem(key, "B") == 2 and s.lrem(key, "nope") == 0
    assert s.lrange(key, 0, -1) == ["d", "c", "a"]

    s.ltrim(key, 0, 1)  # keep the newest two, as the capped activity lists do
    assert s.lrange(key, 0, -1) == ["d", "c"]
    s.ltrim(key, 0, 99)
    assert s.lrange(key, 0, -1) == ["d", "c"]
    s.lpush(key, "e")
    assert s.lrange(key, 0, 0) == ["e"]
    s.delete(key)
    assert s.lrange(key, 0, -1) == []


def test_replace_list(b: Backend) -> None:
    s, key = b.store, b.k("rl")
    s.lpush(key, "old")
    s.replace_list(key, ["new3", "new2", "new1"])  # newest-first, like lrange
    assert s.lrange(key, 0, -1) == ["new3", "new2", "new1"]
    s.lpush(key, "new4")
    assert s.lrange(key, 0, 0) == ["new4"]
    s.replace_list(key, [])
    assert s.lrange(key, 0, -1) == []


def test_drop_expired_inbox_rows(b: Backend) -> None:
    s, key, now = b.store, b.k("inbox"), 1_000_000
    rows = [
        f"m1|L1|1|{now + 60}|1",  # live
        f"m2|L1|1|{now}|0",  # expires exactly now: gone
        f"m3|L1|1|{now - 1}|1",  # expired
        "not-a-row",
        f"m4|L1|1|{now + 60}|2",  # bad unread flag
        f"m5|L1|x|{now + 60}|1",  # bad created time
        f"m6|L1|1|{now + 99}|0",  # live
    ]
    s.replace_list(key, rows)
    assert s.ldrop_expired(key, now) == 5
    assert s.lrange(key, 0, -1) == [rows[0], rows[6]]
    assert s.ldrop_expired(key, now) == 0
    assert s.ldrop_expired(b.k("missing"), now) == 0


def test_set_if_absent_claims_once(b: Backend) -> None:
    s, key = b.store, b.k("claim")
    assert s.set_if_absent(key, "first", ex=60) is True
    assert s.set_if_absent(key, "second", ex=60) is False
    assert s.get(key) == "first"
    # The longest TTL the app uses (ten years, mcp_oauth._FOR_GOOD) must be accepted.
    assert s.set_if_absent(b.k("forever"), "1", ex=10 * 365 * 24 * 3600) is True


def test_a_claim_written_again_without_an_expiry_does_not_lapse(b: Backend) -> None:
    """How a record that must never be replaced, and never lapse, is written
    (TenantDirectory.bind_account_id): claimed with an expiry, then set without one."""
    s, key = b.store, b.k("claim-kept")
    assert s.set_if_absent(key, "v", ex=1) is True
    s.set(key, "v")
    b.wait(1)
    assert s.get(key) == "v"
    assert s.set_if_absent(key, "other", ex=60) is False


def test_incr_counts(b: Backend) -> None:
    s, key = b.store, b.k("n")
    assert [s.incr(key, 60) for _ in range(3)] == [1, 2, 3]
    assert s.get(key) == "3"
    assert s.incr(b.k("other"), 60) == 1


def test_incr_by_an_amount_and_back(b: Backend) -> None:
    s, key = b.store, b.k("bytes")
    assert s.incr(key, 60, 500) == 500
    assert s.incr(key, 60, -200) == 300
    assert s.incr(key, 60) == 301
    assert s.incr(key, 60, -1000) == 0  # giving back too much never leaves credit
    assert s.incr(key, 60, 2) == 2
    assert s.incr(b.k("never-taken"), 60, -5) == 0


def test_a_counter_given_back_to_zero_keeps_its_window(b: Backend) -> None:
    s, key = b.store, b.k("back")
    assert s.incr(key, 1) == 1
    assert s.incr(key, 1, -1) == 0
    assert s.incr(key, 60) == 1
    b.wait(1)
    assert s.incr(key, 60, 3) == 3


def test_a_limit_holds_when_many_take_at_once(b: Backend) -> None:
    """25 at once, 20 allowed; a refused one gives its place back."""
    from concurrent.futures import ThreadPoolExecutor

    key = b.k("race")

    def take(_: int) -> bool:
        # The small Redis client here is one socket, so each caller gets its own.
        s = b.store
        if isinstance(s, RedisStore):
            s = RedisStore.__new__(RedisStore)
            s._redis = Resp(REDIS_URL)
        if s.incr(key, 60) <= 20:
            return True
        s.incr(key, 60, -1)
        return False

    with ThreadPoolExecutor(25) as pool:
        assert sum(pool.map(take, range(25))) == 20
    assert b.store.get(key) == "20"


def test_expiry(b: Backend) -> None:
    """Everything with a TTL, behind one wait so the real servers cost one second."""
    s = b.store
    s.set(b.k("ttl"), "v", ex=1)
    s.set(b.k("cleared"), "v", ex=1)
    s.set(b.k("cleared"), "v2")  # a plain set drops the earlier TTL
    s.set(b.k("swapped"), "a", ex=1)
    assert s.swap(b.k("swapped"), "a", "b") is True  # a swap keeps the TTL
    s.set(b.k("taken"), "v", ex=1)
    assert s.set_if_absent(b.k("claim"), "1", ex=1) is True
    assert s.incr(b.k("window"), 1) == 1
    assert s.incr(b.k("window"), 1) == 2  # later hits do not push the window out
    s.set(b.k("forever"), "v")

    b.wait(1)

    assert s.get(b.k("ttl")) is None
    assert s.getdel(b.k("taken")) is None
    assert s.get(b.k("cleared")) == "v2"
    assert s.get(b.k("swapped")) is None
    assert s.swap(b.k("swapped"), "b", "c") is False
    assert s.set_if_absent(b.k("claim"), "2", ex=60) is True and s.get(b.k("claim")) == "2"
    assert s.incr(b.k("window"), 60) == 1  # a fresh window starts again at one
    assert s.get(b.k("forever")) == "v"


# ---- several reads, and a checked list write, in one round trip ----


def test_read_many_matches_single_reads(b: Backend) -> None:
    s = b.store
    s.set(b.k("a"), "one")
    s.set(b.k("empty"), "")
    s.hset(b.k("h"), "f", "in hash")
    s.hset(b.k("h"), "", "empty field")
    reads = [
        (b.k("a"), None),
        (b.k("missing"), None),
        (b.k("h"), "f"),
        (b.k("h"), "no-such-field"),
        (b.k("missing"), "f"),
        (b.k("a"), None),  # the same key twice
        (b.k("empty"), None),
        (b.k("h"), ""),
    ]
    assert s.read_many(reads) == ["one", None, "in hash", None, None, "one", "", "empty field"]
    assert s.read_many(reads) == [
        s.get(key) if field is None else s.hget(key, field) for key, field in reads
    ]
    assert s.read_many([]) == []


def test_log_row_keeps_the_newest(b: Backend) -> None:
    s, key = b.store, b.k("log")
    assert [s.log_row(key, row, 3) for row in "abcde"] == ["kept"] * 5
    assert s.lrange(key, 0, -1) == ["e", "d", "c"]
    # A list that was already too long is cut down by the next row.
    for row in "fghi":
        s.lpush(key, row)
    assert s.log_row(key, "j", 3) == "kept"
    assert s.lrange(key, 0, -1) == ["j", "i", "h"]
    assert s.log_row(b.k("one"), "x", 1) == "kept" and s.log_row(b.k("one"), "y", 1) == "kept"
    assert s.lrange(b.k("one"), 0, -1) == ["y"]


def test_log_row_once(b: Backend) -> None:
    s, key, hour = b.store, b.k("log"), b.k("hour")
    once = (b.k("seen"), 60)
    assert s.log_row(key, "a", 10, once=once, budgets=((hour, 60, 5),)) == "kept"
    assert s.log_row(key, "b", 10, once=once, budgets=((hour, 60, 5),)) == "repeat"
    assert s.lrange(key, 0, -1) == ["a"]
    # A repeat costs nothing from the budget, and the once key is an ordinary claim.
    assert s.get(hour) == "1"
    assert s.set_if_absent(once[0], "1", ex=60) is False
    assert s.log_row(key, "c", 10, once=(b.k("other"), 60)) == "kept"
    assert s.lrange(key, 0, -1) == ["c", "a"]


def test_log_row_budgets(b: Backend) -> None:
    s, key, notes = b.store, b.k("log"), b.k("notes")
    hour, day = b.k("hour"), b.k("day")
    budgets = ((hour, 60, 2), (day, 60, 4))
    over = (notes, "ran out")

    def row(name: str, **extra) -> str:
        return s.log_row(key, name, 10, budgets=budgets, over=over, **extra)

    assert [row("a"), row("b")] == ["kept", "kept"]
    assert row("c") == "noted"  # the hour's budget has just run out: said once
    assert row("d") == "over"
    assert s.lrange(key, 0, -1) == ["b", "a"] and s.lrange(notes, 0, -1) == ["ran out"]
    assert (s.get(hour), s.get(day)) == ("4", "4")
    # The hour starts again, and the day's budget runs out in turn.
    s.delete(hour)
    assert row("e") == "noted"
    assert row("f") == "over"
    assert s.lrange(key, 0, -1) == ["b", "a"]
    assert s.lrange(notes, 0, -1) == ["ran out", "ran out"]

    # Two budgets that run out on the same row: both are past, so no note.
    both = ((b.k("x"), 60, 1), (b.k("y"), 60, 1))
    assert s.log_row(key, "g", 10, budgets=both, over=over) == "kept"
    assert s.log_row(key, "h", 10, budgets=both, over=over) == "over"
    assert len(s.lrange(notes, 0, -1)) == 2
    # No note asked for: the row is just dropped.
    alone = ((b.k("z"), 60, 1),)
    assert [s.log_row(key, r, 10, budgets=alone) for r in "ij"] == ["kept", "over"]
    assert s.lrange(key, 0, -1) == ["i", "g", "b", "a"]
    # The note's list is capped like any other.
    assert s.log_row(key, "k", 1, budgets=((b.k("w"), 60, 0),), over=over) == "noted"
    assert s.lrange(notes, 0, -1) == ["ran out"]


def test_log_row_expiry(b: Backend) -> None:
    s, key, hour = b.store, b.k("log"), b.k("hour")
    once, budgets = (b.k("seen"), 1), ((hour, 1, 1),)
    assert s.log_row(key, "a", 10, once=once, budgets=budgets) == "kept"
    assert s.log_row(key, "b", 10, once=once, budgets=budgets) == "repeat"
    assert s.log_row(key, "c", 10, budgets=budgets) == "over"

    b.wait(1)

    # The once key is free again and the counter starts a new window.
    assert s.log_row(key, "d", 10, once=once, budgets=budgets) == "kept"
    assert s.get(hour) == "1"
    assert s.lrange(key, 0, -1) == ["d", "a"]


def test_log_row_under_concurrency(b: Backend) -> None:
    """The once key is claimed by exactly one of several callers at the same moment."""
    if isinstance(b.store, RedisStore):
        pytest.skip("the test's RESP stand-in is one socket; Redis runs a script alone anyway")
    from concurrent.futures import ThreadPoolExecutor

    s, key = b.store, b.k("log")
    once = (b.k("seen"), 60)
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda n: s.log_row(key, f"r{n}", 50, once=once), range(8)))
    assert sorted(results) == ["kept"] + ["repeat"] * 7
    assert len(s.lrange(key, 0, -1)) == 1


def test_log_rows(b: Backend) -> None:
    s, log, denies, marks = b.store, b.k("log"), b.k("denies"), b.k("chain")
    rows = [
        (b.k("id1"), "h1", (log,), "one"),
        (b.k("id2"), "h2", (log, denies), "two"),
        (b.k("link"), "h1:h0", (), ""),  # only sets its key
    ]
    assert s.log_rows(rows, 60, (marks, "t1", "2")) == [True, True, True]
    assert s.lrange(log, 0, -1) == ["two", "one"] and s.lrange(denies, 0, -1) == ["two"]
    assert s.get(b.k("id2")) == "h2" and s.get(b.k("link")) == "h1:h0"
    assert s.hget(marks, "t1") == "2"

    # Sent again with one more, which is all that goes in. The first mark stays.
    again = [(b.k("id2"), "changed", (log, denies), "two again"), (b.k("id3"), "h3", (log,), "3")]
    assert s.log_rows(again, 60) == [False, True]
    assert s.lrange(log, 0, -1) == ["3", "two", "one"] and s.lrange(denies, 0, -1) == ["two"]
    assert s.get(b.k("id2")) == "h2" and s.hget(marks, "t1") == "2"

    assert s.log_rows([], 60, (marks, "t1", "3")) == [] and s.hget(marks, "t1") == "3"
    assert s.log_rows([], 60) == []


def test_log_rows_keeps_the_order_of_a_full_batch(b: Backend) -> None:
    rows = [(b.k(f"id{n}"), "1", (b.k("log"),), f"rów {n}") for n in range(500)]
    assert all(b.store.log_rows(rows, 60))
    assert b.store.lrange(b.k("log"), 0, -1) == [f"rów {n}" for n in reversed(range(500))]


def test_log_rows_takes_an_id_that_expired(b: Backend) -> None:
    row = (b.k("id"), "1", (b.k("log"),), "row")
    assert b.store.log_rows([row], 1) == [True] and b.store.log_rows([row], 1) == [False]
    b.wait(1)
    assert b.store.log_rows([row], 60) == [True]
    assert b.store.lrange(b.k("log"), 0, -1) == ["row", "row"]


def test_log_rows_under_concurrency(b: Backend) -> None:
    """A batch sent several times at the same moment is stored once."""
    if isinstance(b.store, RedisStore):
        pytest.skip("the test's RESP stand-in is one socket; Redis runs a script alone anyway")
    from concurrent.futures import ThreadPoolExecutor

    rows = [(b.k(f"id{n}"), "1", (b.k("log"),), f"r{n}") for n in range(20)]
    with ThreadPoolExecutor(4) as pool:
        won = list(pool.map(lambda _: b.store.log_rows(rows, 60), range(4)))
    assert [sum(answers) for answers in zip(*won, strict=True)] == [1] * 20
    assert sorted(b.store.lrange(b.k("log"), 0, -1)) == sorted(row[3] for row in rows)


# ---- Postgres only: connections are reused, and expired rows are swept ----


def test_postgres_reuses_a_fresh_connection(pg_store, monkeypatch) -> None:
    from botrbac_server.store.pg_connection import Connection

    opened: list[object] = []
    real = Connection.connect

    def counting(*args, **kwargs):
        conn = real(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(Connection, "connect", counting)
    pg_store.close()
    key = f"t{uuid.uuid4().hex[:12]}:reuse"
    for n in range(10):
        pg_store.set(key, str(n))
        assert pg_store.get(key) == str(n)
    pg_store.incr(key + ":n", 60)
    assert len(opened) == 1

    # One left idle for too long is replaced, not trusted.
    monkeypatch.setattr(store_module, "PG_IDLE_SECONDS", -1.0)
    assert pg_store.get(key) == "9"
    assert len(opened) == 2 and opened[0].closed


def test_postgres_resends_a_read_whose_pooled_connection_died(pg_store) -> None:
    """A pooler can close an idle connection sooner than we stop trusting it."""
    import psycopg

    key = f"t{uuid.uuid4().hex[:12]}:dead"
    pg_store.close()
    pg_store.set(key, "v")
    # Kill the pooled connection the way a pooler does: from the server's side.
    ((conn, _),) = pg_store._idle
    pid = conn.info.backend_pid
    with psycopg.connect(DATABASE_URL, autocommit=True) as other:
        other.execute("SELECT pg_terminate_backend(%s)", (pid,))
    time.sleep(0.2)
    assert pg_store.get(key) == "v"

    # A write is not resent: its answer being lost does not mean it did not run.
    ((conn, _),) = pg_store._idle
    with psycopg.connect(DATABASE_URL, autocommit=True) as other:
        other.execute("SELECT pg_terminate_backend(%s)", (conn.info.backend_pid,))
    time.sleep(0.2)
    with pytest.raises(psycopg.OperationalError):
        pg_store.set(key, "again")
    assert pg_store.get(key) == "v"


def test_postgres_drops_a_connection_after_a_failed_statement(pg_store, monkeypatch) -> None:
    import psycopg

    pg_store.close()
    with pytest.raises(psycopg.Error):
        pg_store._run(lambda conn: conn.execute("SELECT * FROM no_such_table_here"))
    assert pg_store._idle == []
    key = f"t{uuid.uuid4().hex[:12]}:after"
    pg_store.set(key, "ok")
    assert pg_store.get(key) == "ok"


def test_postgres_sweeps_expired_rows_nobody_reads_again(pg_store) -> None:
    ns = f"t{uuid.uuid4().hex[:12]}:"
    for n in range(5):
        pg_store.set(f"{ns}gone{n}", "x", ex=1)
    pg_store.set(f"{ns}kept", "x", ex=600)
    pg_store.set(f"{ns}forever", "x")

    def rows() -> int:
        return pg_store._run(
            lambda conn: conn.execute(
                "SELECT COUNT(*) FROM sdm_kv WHERE key LIKE %s", (ns + "%",)
            ).fetchone()[0]
        )

    assert rows() == 7
    time.sleep(1.3)
    # Reading does not delete (one statement per read); the sweep does, in batches.
    assert pg_store.get(f"{ns}gone0") is None and rows() == 7
    # Another test process may sweep the same table: what counts is that they go.
    until = time.monotonic() + 10
    assert pg_store.sweep_expired(batch=2) <= 2
    while rows() > 2 and time.monotonic() < until:
        pg_store.sweep_all()
    assert rows() == 2
    assert pg_store.get(f"{ns}kept") == "x" and pg_store.get(f"{ns}forever") == "x"


def test_a_sweep_takes_no_more_than_its_batch_however_postgres_plans_it(pg_store) -> None:
    """The rows to take are picked once. Picked again for each row, every pick finds others."""
    ns = f"t{uuid.uuid4().hex[:12]}:"
    for n in range(8):
        pg_store.set(f"{ns}gone{n}", "x", ex=1)
    time.sleep(1.3)
    ways = ("hashjoin", "mergejoin", "hashagg", "sort", "material", "indexscan", "bitmapscan")
    # The next call uses this same idle connection.
    for way in ways:
        pg_store._run(lambda conn, way=way: conn.execute(f"SET enable_{way} = off"))
    assert pg_store.sweep_expired(batch=2) <= 2


def test_a_sweep_leaves_a_row_someone_is_changing_instead_of_waiting(pg_store) -> None:
    """Two that wait for each other's rows end in a deadlock, and one of them may be a
    person's request."""
    ns = f"t{uuid.uuid4().hex[:12]}:"
    pg_store.set(f"{ns}busy", "x", ex=1)
    time.sleep(1.3)
    psycopg = pytest.importorskip("psycopg")
    with psycopg.connect(DATABASE_URL) as other:
        assert other.execute("DELETE FROM sdm_kv WHERE key = %s", (f"{ns}busy",)).rowcount == 1
        done = threading.Event()
        sweep = threading.Thread(target=lambda: (pg_store.sweep_all(), done.set()))
        sweep.start()
        came_back = done.wait(5)
        other.rollback()
        sweep.join(10)
    assert came_back


@pytest.fixture
def pg_schema():
    """The address of an empty schema of its own, dropped afterwards."""
    if not DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set")
    import psycopg

    schema = f"own_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(DATABASE_URL, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
    sep = "&" if "?" in DATABASE_URL else "?"
    yield f"{DATABASE_URL}{sep}options=-csearch_path%3D{schema}"
    with psycopg.connect(DATABASE_URL, autocommit=True) as admin:
        admin.execute(f"DROP SCHEMA {schema} CASCADE")


def test_a_postgres_instance_can_start_while_another_is_writing(pg_schema) -> None:
    """Making sure the tables exist takes no lock a write has to wait for. It did, on two
    tables, and a write that uses both then ended in a deadlock."""
    import psycopg

    PostgresStore(pg_schema).set("k", "v")
    with psycopg.connect(pg_schema) as writer:  # a transaction left open
        writer.execute("UPDATE sdm_kv SET value = value")
        writer.execute("INSERT INTO sdm_list (key, value) VALUES ('l', 'v')")
        hurried = PostgresStore(f"{pg_schema}%20-clock_timeout%3D2000")
        assert hurried.get("k") == "v"
        hurried.close()


def test_a_postgres_instance_adds_only_what_is_missing(pg_schema) -> None:
    """A database from before an index existed, or a first start that stopped half-way."""
    import psycopg

    PostgresStore(pg_schema).set("k", "v")
    with psycopg.connect(pg_schema, autocommit=True) as admin:
        admin.execute("DROP INDEX sdm_kv_expires")
        admin.execute("DROP TABLE sdm_list")
        store = PostgresStore(pg_schema)
        store.lpush("l", "one")
        assert store.get("k") == "v" and store.lrange("l", 0, -1) == ["one"]
        for name in ("sdm_kv_expires", "sdm_list_key_pos"):
            assert admin.execute("SELECT to_regclass(%s)", (name,)).fetchone()[0] == name
        store.close()


def test_postgres_instances_starting_together_on_an_empty_database() -> None:
    """Several instances (or test workers) that start at the same moment on a database
    with no tables yet all get a working store. Without the schema lock, CREATE TABLE
    IF NOT EXISTS raced and all but one failed with a unique violation."""
    if not DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set")
    import threading

    import psycopg

    schema = f"race_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(DATABASE_URL, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
    sep = "&" if "?" in DATABASE_URL else "?"
    url = f"{DATABASE_URL}{sep}options=-csearch_path%3D{schema}"
    try:
        n = 8
        barrier = threading.Barrier(n)
        errors: list[BaseException] = []

        def start(i: int) -> None:
            barrier.wait()
            try:
                PostgresStore(url).set(f"k{i}", "v")
            except BaseException as exc:  # noqa: BLE001 - collected and asserted below
                errors.append(exc)

        threads = [threading.Thread(target=start, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        assert PostgresStore(url).get("k0") == "v"
    finally:
        with psycopg.connect(DATABASE_URL, autocommit=True) as admin:
            admin.execute(f"DROP SCHEMA {schema} CASCADE")

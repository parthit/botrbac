"""The Upstash Redis backend: `RedisStore` and the Lua scripts that make its
read-then-write operations one atomic step on the server."""

from typing import Any

import httpx

from .protocol import Budget, HashValue, NewRow, Once, OverNote, Read

# How long one command may take. A store that stops answering fails the request that
# asked, and leaves the instance free for the next one.
UPSTASH_TIMEOUT = httpx.Timeout(5.0, connect=3.0)

_REPLACE_LIST_SCRIPT = """
redis.call('DEL', KEYS[1])
for i = #ARGV, 1, -1 do
    redis.call('LPUSH', KEYS[1], ARGV[i])
end
return #ARGV
"""

_INCR_SCRIPT = """
local had = redis.call('EXISTS', KEYS[1])
local n = redis.call('INCRBY', KEYS[1], ARGV[2])
if n < 0 then
    redis.call('SET', KEYS[1], 0, 'KEEPTTL')
    n = 0
end
if had == 0 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return n
"""

_LDROP_EXPIRED_SCRIPT = """
local now = tonumber(ARGV[1])
local removed = 0
for _, value in ipairs(redis.call('LRANGE', KEYS[1], 0, -1)) do
    local expires = string.match(value, '^[^|]+|[^|]+|[0-9]+|([0-9]+)|[01]$')
    if (not expires) or (tonumber(expires) <= now) then
        redis.call('LREM', KEYS[1], 0, value)
        removed = removed + 1
    end
end
return removed
"""

_SWAP_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    redis.call('SET', KEYS[1], ARGV[2], 'KEEPTTL')
    return 1
end
return 0
"""

_HSWAP_SCRIPT = """
if redis.call('HGET', KEYS[1], ARGV[1]) == ARGV[2] then
    redis.call('HSET', KEYS[1], ARGV[1], ARGV[3])
    return 1
end
return 0
"""

_LREPLACE_SCRIPT = """
local replaced = 0
local index = 0
while true do
    local value = redis.call('LINDEX', KEYS[1], index)
    if not value then
        break
    end
    if value == ARGV[1] then
        redis.call('LSET', KEYS[1], index, ARGV[2])
        replaced = replaced + 1
    end
    index = index + 1
end
return replaced
"""


# One round trip for several reads. KEYS are the keys; ARGV holds, per key, "h" and the
# hash field, or "s" and "" for a plain string. A missing value comes back as nil
# (`false` here, so the reply keeps its length).
_READ_MANY_SCRIPT = """
local out = {}
for i = 1, #KEYS do
    local value
    if ARGV[2 * i - 1] == 'h' then
        value = redis.call('HGET', KEYS[i], ARGV[2 * i])
    else
        value = redis.call('GET', KEYS[i])
    end
    out[i] = value or false
end
return out
"""

# `log_row` in one step. KEYS: the list, the once key, the list for the "over" note, then
# one counter per budget. ARGV: the row, how many rows a list keeps, the once key's
# lifetime (0: no once key), whether there is an "over" note, the note, then lifetime and
# limit per budget. The keys that are not used repeat the list's key.
_LOG_ROW_SCRIPT = """
local function push(key, value)
    redis.call('LPUSH', key, value)
    redis.call('LTRIM', key, 0, tonumber(ARGV[2]) - 1)
end
if tonumber(ARGV[3]) > 0 then
    if not redis.call('SET', KEYS[2], '1', 'NX', 'EX', ARGV[3]) then
        return 'repeat'
    end
end
local over = 0
local just_over = 0
for i = 4, #KEYS do
    local at = 6 + (i - 4) * 2
    local limit = tonumber(ARGV[at + 1])
    local n = redis.call('INCR', KEYS[i])
    if tonumber(n) == 1 then
        redis.call('EXPIRE', KEYS[i], ARGV[at])
    end
    if n > limit then
        over = over + 1
    end
    if n == limit + 1 then
        just_over = just_over + 1
    end
end
if over == 0 then
    push(KEYS[1], ARGV[1])
    return 'kept'
end
if over == 1 and just_over == 1 and ARGV[4] == '1' then
    push(KEYS[3], ARGV[5])
    return 'noted'
end
return 'over'
"""

# `log_rows` in one step. KEYS: the hash for `also`, the lists, then one once key per row.
# ARGV: how many lists, the lifetime, whether there is an `also`, its field and value, then
# per row what to keep under its once key, the numbers of its lists ("1,2") and the row.
_LOG_ROWS_SCRIPT = """
local first = 1 + tonumber(ARGV[1])
local new = {}
for i = 1, #KEYS - first do
    local at = 5 + (i - 1) * 3
    if redis.call('SET', KEYS[first + i], ARGV[at + 1], 'NX', 'EX', ARGV[2]) then
        for list in string.gmatch(ARGV[at + 2], '%d+') do
            redis.call('LPUSH', KEYS[1 + tonumber(list)], ARGV[at + 3])
        end
        new[i] = 1
    else
        new[i] = 0
    end
end
if ARGV[3] == '1' then
    redis.call('HSET', KEYS[1], ARGV[4], ARGV[5])
end
return new
"""


class RedisStore:
    """Upstash Redis over its REST API (`upstash-redis`)."""

    kind = "redis"

    def __init__(self, url: str, token: str):
        from upstash_redis import Redis

        # No retries: the client retries after any error, including a timeout after the
        # server already ran the command, and a second SET NX, GETDEL or EVAL then reports
        # the wrong outcome (a refresh token's "used" claim read as reuse, a counter
        # bumped twice). Better one failed request than a wrong answer.
        self._redis = Redis(url=url, token=token, allow_telemetry=False, rest_retries=0)
        # The client waits forever and has no setting for it: this is its own HTTP client.
        self._redis._http._client.timeout = UPSTASH_TIMEOUT

    def get(self, key: str) -> str | None:
        value = self._redis.get(key)
        return None if value is None else str(value)

    def getdel(self, key: str) -> str | None:
        value = self._redis.getdel(key)
        return None if value is None else str(value)

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        self._redis.set(key, value, ex=ex)

    def delete(self, key: str) -> None:
        self._redis.delete(key)

    def hset(self, key: str, field: str, value: str) -> None:
        self._redis.hset(key, field, value)

    def hget(self, key: str, field: str) -> str | None:
        value = self._redis.hget(key, field)
        return None if value is None else str(value)

    def hgetall(self, key: str) -> dict[str, str]:
        return {str(k): str(v) for k, v in (self._redis.hgetall(key) or {}).items()}

    def hdel(self, key: str, field: str) -> None:
        self._redis.hdel(key, field)

    def lpush(self, key: str, value: str) -> None:
        self._redis.lpush(key, value)

    def ltrim(self, key: str, start: int, stop: int) -> None:
        self._redis.ltrim(key, start, stop)

    def lrange(self, key: str, start: int, stop: int) -> list[str]:
        return [str(v) for v in self._redis.lrange(key, start, stop) or []]

    def lrem(self, key: str, value: str) -> int:
        removed = self._redis.lrem(key, 0, value)
        return int(removed or 0)

    def swap(self, key: str, old: str | None, new: str) -> bool:
        if old is None:
            made: object = self._redis.set(key, new, nx=True)  # as in set_if_absent
            return made is True or made == "OK"
        return bool(self._redis.eval(_SWAP_SCRIPT, keys=[key], args=[old, new]))

    def hswap(self, key: str, field: str, old: str | None, new: str) -> bool:
        if old is None:
            return bool(self._redis.hsetnx(key, field, new))
        return bool(self._redis.eval(_HSWAP_SCRIPT, keys=[key], args=[field, old, new]))

    def lreplace(self, key: str, old: str, new: str) -> int:
        value = self._redis.eval(_LREPLACE_SCRIPT, keys=[key], args=[old, new])
        return int(value or 0)

    def ldrop_expired(self, key: str, now: int) -> int:
        """Remove expired or malformed inbox rows inside one script. New pushes stay."""
        value = self._redis.eval(_LDROP_EXPIRED_SCRIPT, keys=[key], args=[now])  # type: ignore[list-item]
        return int(value or 0)

    def incr(self, key: str, ex: int, by: int = 1) -> int:
        """INCRBY and, on the first hit, EXPIRE. One script so the TTL cannot be skipped."""
        value = self._redis.eval(_INCR_SCRIPT, keys=[key], args=[ex, by])  # type: ignore[list-item]
        return int(value)

    def set_if_absent(self, key: str, value: str, ex: int) -> bool:
        """SET NX with a TTL. True only when this caller created the key."""
        # redis-py says True here, Upstash's client "OK"; the stub knows only the first.
        result: object = self._redis.set(key, value, nx=True, ex=ex)
        return result is True or result == "OK"

    def replace_list(self, key: str, items: list[str]) -> None:
        """Replace a list in one Redis script so two copies cannot interleave item by item."""
        self._redis.eval(_REPLACE_LIST_SCRIPT, keys=[key], args=list(items))

    def scan_keys(self, prefix: str, kind: str | None = None) -> list[str]:
        # Characters that mean something in a Redis pattern stand for themselves.
        pattern = "".join("\\" + ch if ch in "*?[]\\" else ch for ch in prefix) + "*"
        found: dict[str, None] = {}  # SCAN may name a key twice
        cursor: int | str = 0
        while True:
            cursor, keys = self._redis.scan(int(cursor), match=pattern, count=1000, type=kind)
            found.update(dict.fromkeys(str(key) for key in keys or []))
            if str(cursor) == "0":
                return list(found)

    def read_many(self, reads: list[Read]) -> list[str | None]:
        if not reads:
            return []
        args: list[str] = []
        for _, field in reads:
            args += ["s", ""] if field is None else ["h", field]
        values = self._redis.eval(_READ_MANY_SCRIPT, keys=[key for key, _ in reads], args=args)
        return [None if value is None else str(value) for value in values]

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
        keys = [key, once[0] if once else key, over[0] if over else key]
        args: list[Any] = [
            value,
            max_items,
            once[1] if once else 0,
            "1" if over else "0",
            over[1] if over else "",
        ]
        for counter, ex, limit in budgets:
            keys.append(counter)
            args += [ex, limit]
        return str(self._redis.eval(_LOG_ROW_SCRIPT, keys=keys, args=args))

    def log_rows(self, rows: list[NewRow], ex: int, also: HashValue | None = None) -> list[bool]:
        lists = list(dict.fromkeys(key for row in rows for key in row[2]))
        # The first key is unused without `also`; any of the others will do.
        spare = lists[0] if lists else rows[0][0] if rows else ""
        keys = [also[0] if also else spare, *lists, *(row[0] for row in rows)]
        args: list[Any] = [len(lists), ex, "1" if also else "0", *(also[1:] if also else ("", ""))]
        for _, mark, on, value in rows:
            args += [mark, ",".join(str(lists.index(key) + 1) for key in on), value]
        return [bool(n) for n in self._redis.eval(_LOG_ROWS_SCRIPT, keys=keys, args=args)]

"""How many store round trips one `/mcp` request costs.

Each store call is a network round trip in production (an HTTPS request to Upstash, a
statement to Postgres), and an assistant makes many tool calls in a row. These pin the
count per request, not timings. `read_many` and `log_row` are one round trip each on
the real stores, so they count as one here.
"""

import json
import logging
import threading
import time

import pytest

from botrbac_server import access as access_module
from botrbac_server.access import AccessRequests
from botrbac_server.auth import current_actor
from botrbac_server.store import (
    ACTIVITY_CHANGES_KEY,
    ACTIVITY_KEY,
    ActivityLog,
    MemoryStore,
    PrefixedStore,
    SignedStore,
)
from botrbac_server.store.records import APP_ROWS_PER_HOUR
from tests.conftest import OWNER_EMAIL, make_settings
from tests.dash import client, login, post
from tests.mail import cross_pair
from tests.test_mcp_oauth import INIT, LIST, bearer, call_tool, connect
from tests.test_protocol_eras import modern
from tests.wire_record import Wire, opening

_SINGLE = (
    "get",
    "getdel",
    "set",
    "delete",
    "hset",
    "hget",
    "hgetall",
    "hdel",
    "lpush",
    "ltrim",
    "lrange",
    "lrem",
    "lreplace",
    "ldrop_expired",
    "incr",
    "set_if_absent",
    "swap",
    "hswap",
    "replace_list",
)
_BATCHED = ("read_many", "log_row", "log_rows")


class TripCounter(MemoryStore):
    """A MemoryStore that writes down each round trip a real store would make."""

    def __init__(self) -> None:
        super().__init__()
        self.trips: list[str] = []
        self._local = threading.local()

    def _counted(self, name: str, batched: bool, *args, **kwargs):
        inside = getattr(self._local, "inside", False)
        if not inside:
            self.trips.append(f"{name} {args[0] if not batched else ''}".strip())
        if not batched:
            return getattr(MemoryStore, name)(self, *args, **kwargs)
        # MemoryStore builds the batched calls out of its single ones.
        self._local.inside = True
        try:
            return getattr(MemoryStore, name)(self, *args, **kwargs)
        finally:
            self._local.inside = inside


def _wrap(name: str, batched: bool):
    def method(self, *args, **kwargs):
        return self._counted(name, batched, *args, **kwargs)

    method.__name__ = name
    return method


for _name in _SINGLE:
    setattr(TripCounter, _name, _wrap(_name, False))
for _name in _BATCHED:
    setattr(TripCounter, _name, _wrap(_name, True))


@pytest.fixture
def memstore() -> TripCounter:
    return TripCounter()


@pytest.fixture
def p2_settings():
    # The allowlist cache as deployed (a few seconds), not switched off as elsewhere.
    return make_settings(root_folder_id=None)


@pytest.fixture
def connected(p2_app, memstore):
    """A signed-in owner with one folder allowed and one app connected: (client, token)."""
    c = client(p2_app)
    assert login(c).status_code == 303
    post(c, "/grant", file_id="proj")
    _, tokens = connect(c)
    # The last use is noted, and the request counter has a new key, once a minute: everything
    # a test compares has to fall in the same one, its first request included.
    if (left := 60 - time.time() % 60) < 3:
        time.sleep(left + 0.1)
    return c, tokens["access_token"]


@pytest.fixture(autouse=True)
def _one_minute():
    """A test's calls fall in one minute: the next one has a new request counter, and writes
    down again that the assistant was used."""
    if (left := 60 - time.time() % 60) < 5:
        time.sleep(left + 0.1)


def _trips(memstore: TripCounter, run) -> list[str]:
    memstore.trips.clear()
    run()
    return list(memstore.trips)


def test_checking_a_bearer_is_three_round_trips(connected, memstore) -> None:
    c, token = connected
    assert c.post("/mcp", json=INIT, headers=bearer(token)).status_code == 200  # notes the use
    trips = _trips(memstore, lambda: c.post("/mcp", json=LIST, headers=bearer(token)))
    # The token, then the grant with its role, name and switches, then the Drive sign-in;
    # and one each for the app's and the person's rate limit. Then what this person has set
    # up, for the list (tool_listing.py): their pairings, and with none, the files sent to them.
    assert [t.split()[0] for t in trips[:5]] == ["get", "read_many", "get", "incr", "incr"], trips
    assert [t.split()[0] for t in trips[5:]] == ["hgetall", "hgetall"], trips
    # `initialize` reads the same; no other request reads any of it.
    ping = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
    trips = _trips(memstore, lambda: c.post("/mcp", json=ping, headers=bearer(token)))
    assert [t.split()[0] for t in trips] == ["get", "read_many", "get", "incr", "incr"], trips


def test_the_2026_protocol_costs_no_more_round_trips(connected, memstore, p2_app) -> None:
    c, token = connected
    assert c.post("/mcp", json=INIT, headers=bearer(token)).status_code == 200
    wire = Wire(p2_app)
    read = {"name": "read_file", "arguments": {"file_id": "proj-notes"}}
    for old, new, params in (
        ("initialize", "server/discover", None),
        ("tools/list", "tools/list", None),
        ("tools/call", "tools/call", read),
    ):
        asked = opening("2025-11-25") if old == "initialize" else params
        for _ in range(2):  # the first time, to fill what is kept between calls
            before = _trips(memstore, lambda o=old, p=asked: wire.rpc(o, p, token))
            after = _trips(memstore, lambda n=new, p=params: modern(wire, n, p, token))
        assert [t.split()[0] for t in after] == [t.split()[0] for t in before], new


def test_the_list_costs_the_same_however_many_pairings(connected, memstore, p2_app) -> None:
    c, token = connected
    assert c.post("/mcp", json=INIT, headers=bearer(token)).status_code == 200
    seen = []
    for count in (1, 4):
        for n in range(count):
            cross_pair(p2_app.state.mailbox, b=f"friend{count}{n}@example.com")
        trips = _trips(memstore, lambda: c.post("/mcp", json=LIST, headers=bearer(token)))
        seen.append([t.split()[0] for t in trips[5:]])
    # The person's list of pairings, then every pairing's records together.
    assert seen == [["hgetall", "read_many"]] * 2, seen


def test_a_tool_call_is_a_handful_of_round_trips(connected, memstore) -> None:
    c, token = connected
    assert c.post("/mcp", json=INIT, headers=bearer(token)).status_code == 200
    first = _trips(memstore, lambda: call_tool(c, token, "read_file", file_id="proj-notes"))
    # Five as for any request, the allowlist, one for the Activity row, one look at the
    # app's own inbox for `unread_mail`, and one counter for the admin's Operations numbers
    # (metrics.py), written after the answer was sent.
    assert len(first) <= 9, first
    assert first[-3] == "log_row" and first[-1].startswith("incr sdm:metrics:")
    assert first[-2].startswith("lrange sdm:bridge:inbox:")
    assert sum("bridge:" in trip for trip in first) == 1, first
    # A repeat within the hour is folded into the row above: still one round trip.
    again = _trips(memstore, lambda: call_tool(c, token, "read_file", file_id="proj-notes"))
    assert len(again) <= 9, again
    assert again.count("log_row") == 1


@pytest.mark.parametrize(
    ("name", "reads"),
    [
        ("access.approved", ["lrange"]),
        ("mail.received", ["lrange"]),
        ("plan.finished", ["lrange"]),
        # What can fall due first looks at one list of what waits.
        ("plan.your_turn", ["hgetall", "lrange"]),
        ("task.available", ["hgetall", "lrange"]),
        ("clock.due", ["hgetall", "lrange"]),
        ("file.changed", ["hgetall", "lrange"]),
    ],
)
def test_an_empty_poll_for_events_is_one_read_of_the_log(
    connected, memstore, p2_app, name, reads
) -> None:
    from tests.test_events import ask, ok

    c, token = connected
    oauth = p2_app.state.dashboard.mcp_oauth
    [grant] = oauth.list_grants(OWNER_EMAIL)
    on = {"tasks": True, "tasks_claim": True, "alarms": True}
    assert oauth.set_features(grant.id, OWNER_EMAIL, on)
    first = ok(ask(c, "events/poll", token, name=name))
    ping = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
    letting_in = _trips(memstore, lambda: c.post("/mcp", json=ping, headers=bearer(token)))
    trips = _trips(
        memstore, lambda: ok(ask(c, "events/poll", token, name=name, cursor=first["cursor"]))
    )
    assert trips[: len(letting_in)] == letting_in
    assert [t.split()[0] for t in trips[len(letting_in) :]] == reads, trips


def test_a_refused_bearer_is_one_read(connected, memstore) -> None:
    c, _ = connected
    trips = _trips(memstore, lambda: c.post("/mcp", json=LIST, headers=bearer("x" * 43)))
    assert [t.split()[0] for t in trips if not t.startswith("incr")] == ["get", "log_row"], trips


# ---- the two batched calls keep what the single ones guaranteed ---------------


def _signed(require: bool = True) -> tuple[MemoryStore, SignedStore]:
    raw = MemoryStore()
    return raw, SignedStore(PrefixedStore(raw), b"k" * 32, require=require)


def test_read_many_checks_signatures_like_single_reads() -> None:
    raw, store = _signed()
    store.set("oauth:role:g1", "editor")
    store.hset("oauth:grants", "g1", '{"id":"g1"}')
    store.set("plain", "value")
    reads = [("oauth:role:g1", None), ("oauth:grants", "g1"), ("plain", None), ("gone", None)]
    assert store.read_many(reads) == ["editor", '{"id":"g1"}', "value", None]

    # Written by someone who can reach the store but has no signing key: refused.
    raw.set("sdm:oauth:role:g1", "admin")
    raw.hset("sdm:oauth:grants", "g1", '{"id":"g1","email":"eve@example.com"}')
    assert store.read_many(reads) == [None, None, "value", None]
    assert store.read_many(reads) == [
        store.get("oauth:role:g1"),
        store.hget("oauth:grants", "g1"),
        store.get("plain"),
        store.get("gone"),
    ]

    # A signed record copied to another key or field is refused too.
    _, other = _signed()
    other.set("oauth:role:g2", "admin")
    other.set("oauth:role:g1", "viewer")
    other.inner.inner.set("sdm:oauth:role:g1", other.inner.inner.get("sdm:oauth:role:g2"))
    assert other.read_many([("oauth:role:g1", None)]) == [None]


def test_log_row_never_writes_a_signed_record() -> None:
    _, store = _signed()
    for bad in (
        {"key": "oauth:grants"},
        {"key": "activity", "once": ("oauth:seen:g1", 60)},
        {"key": "activity", "budgets": (("oauth:role:g1", 60, 5),)},
        {"key": "activity", "over": ("u:eve@example.com:allowlist", "row")},
    ):
        key = bad.pop("key")
        with pytest.raises(ValueError, match="signed"):
            store.log_row(key, "row", 10, **bad)
    assert store.log_row("activity", "row", 10) == "kept"


def _call(n: int, **extra) -> dict:
    return {
        "ts": f"2026-01-01T00:00:{n % 60:02d}",
        "event": "tool_call",
        "token_name": "oauth:Grok",
        "app": "app-1",
        "tool": "read_file",
        "file_id": f"file-{n}",
        "decision": "allow",
        "reason": "ok",
        **extra,
    }


def test_activity_rows_fold_and_run_out_as_before() -> None:
    store = TripCounter()
    log = ActivityLog(store)
    log(_call(1))
    log(_call(1))  # the same call again within the hour
    assert len(store.lrange(ACTIVITY_KEY, 0, -1)) == 1
    for n in range(2, APP_ROWS_PER_HOUR + 5):
        log(_call(n))
    assert len(store.lrange(ACTIVITY_KEY, 0, -1)) == APP_ROWS_PER_HOUR
    # Said once, on the list reads cannot push anything out of.
    notes = [json.loads(row) for row in store.lrange(ACTIVITY_CHANGES_KEY, 0, -1)]
    assert [note["action"] for note in notes] == ["activity_limited"]
    assert notes[0]["app"] == "app-1" and notes[0]["reason"] == "too_many_calls"
    # A change is kept whatever the budget says.
    log(_call(999, tool="update_file_content", kind="change"))
    assert len(store.lrange(ACTIVITY_CHANGES_KEY, 0, -1)) == 2

    store.trips.clear()
    log(_call(1000))
    log(_call(1001, tool="rename_file", kind="change"))
    log({"ts": "t", "event": "auth", "decision": "deny", "reason": "invalid_token"})
    assert store.trips == ["log_row"] * 3


def test_activity_row_survives_a_failed_check(caplog) -> None:
    class ChecksDown(MemoryStore):
        def set_if_absent(self, key: str, value: str, ex: int) -> bool:
            raise RuntimeError("store is down for this call")

    store = ChecksDown()
    log = ActivityLog(store)
    token = current_actor.set(OWNER_EMAIL)
    try:
        with caplog.at_level(logging.WARNING, logger="botrbac_server.store"):
            log(_call(1))
    finally:
        current_actor.reset(token)
    assert len(store.lrange(ACTIVITY_KEY, 0, -1)) == 1
    assert "keeping the row" in caplog.text


# ---- lists read in batches, not one key at a time -----------------------------


def test_listing_connections_reads_their_side_keys_together(connected, p2_app, memstore) -> None:
    c, _ = connected
    connect(c, name="Second App")
    oauth = p2_app.state.dashboard.mcp_oauth
    trips = _trips(memstore, lambda: oauth.list_grants(OWNER_EMAIL))
    # The grants, then every grant's label, last use, role and switches in one read.
    assert [t.split()[0] for t in trips] == ["hgetall", "read_many"], trips


def test_listed_connections_say_what_the_single_reads_say(connected, p2_app) -> None:
    c, _ = connected
    connect(c, name="Second App")
    oauth = p2_app.state.dashboard.mcp_oauth
    views = oauth.list_grants(OWNER_EMAIL)
    assert len(views) == 2
    first = views[0]
    assert oauth.set_label(first.id, OWNER_EMAIL, "My laptop") == "My laptop"
    assert oauth.set_features(first.id, OWNER_EMAIL, {name: False for name in first.features})
    views = oauth.list_grants(OWNER_EMAIL)
    assert [v.created_at for v in views] == sorted((v.created_at for v in views), reverse=True)
    for view in views:
        grant = oauth._grant(view.id)
        assert view.client_name == (oauth._label(view.id) or grant.client_name)
        assert view.renamed == (oauth._label(view.id) is not None)
        assert view.role == oauth.role_of(grant)
        assert not view.legacy_full
        assert view.features == oauth.features_of(view.id)
    renamed = next(v for v in views if v.id == first.id)
    assert renamed.client_name == "My laptop" and renamed.renamed
    assert not any(renamed.features.values())


def _requests() -> tuple[TripCounter, AccessRequests]:
    raw = TripCounter()
    return raw, AccessRequests(PrefixedStore(raw))


def test_counting_waiting_requests_is_one_read_for_all_of_them() -> None:
    raw, requests = _requests()
    made = [
        requests.create(tool="read_file", token_name="app", reason=None, file_id=f"file-{n}")[0]
        for n in range(5)
    ]
    assert requests.pending_count() == 5  # the first count also marks the list as ready
    trips = _trips(raw, requests.pending_count)
    assert [t.split()[0] for t in trips] == ["get", "lrange", "read_many"], trips
    # One that was decided or has expired is dropped from the list, as before.
    requests.decide(made[0], "denied")
    raw.delete(f"sdm:req:{made[1].id}")
    raw.lpush("sdm:requests:pending", made[0].id)
    assert requests.pending_count() == 3
    assert made[0].id not in raw.lrange("sdm:requests:pending", 0, -1)
    assert made[1].id not in raw.lrange("sdm:requests:pending", 0, -1)
    assert requests.pending_from("app") == 3
    assert requests.pending_from("other") == 0


def test_recent_requests_come_newest_first_in_batches(monkeypatch) -> None:
    raw, requests = _requests()
    monkeypatch.setattr(access_module, "READ_BATCH", 4)
    made = [
        requests.create(tool="read_file", token_name="app", reason=None, file_id=f"file-{n}")[0]
        for n in range(10)
    ]
    newest_first = [req.id for req in reversed(made)]
    raw.delete(f"sdm:req:{made[8].id}")  # expired: skipped, not shown
    raw.lpush("sdm:requests:index", "not a request id")
    newest_first.remove(made[8].id)
    trips = _trips(raw, lambda: requests.recent())
    assert [t.split()[0] for t in trips] == ["lrange", "read_many", "read_many", "read_many"]
    assert [req.id for req in requests.recent()] == newest_first
    assert [req.id for req in requests.recent(limit=3)] == newest_first[:3]
    # A short page stops reading once it is full.
    trips = _trips(raw, lambda: requests.recent(limit=2))
    assert [t.split()[0] for t in trips] == ["lrange", "read_many"], trips
    assert requests.get_many(["not a request id", made[0].id])["not a request id"] is None


def test_get_many_answers_in_the_order_asked() -> None:
    raw, requests = _requests()
    a, b = (
        requests.create(tool="read_file", token_name="app", reason=None, file_id=f"file-{n}")[0]
        for n in range(2)
    )
    raw.set(f"sdm:req:{b.id}", "not json")
    found = requests.get_many([a.id, "not a request id", b.id, a.id])
    # One entry per distinct id, in input order; an invalid or unreadable one is None.
    assert list(found) == [a.id, "not a request id", b.id]
    assert found[a.id] == requests.get(a.id)
    assert found["not a request id"] is None and requests.get("not a request id") is None
    assert found[b.id] is None and requests.get(b.id) is None


def test_the_waiting_list_drops_an_entry_that_is_not_a_request_id() -> None:
    # As before the batched read: `get` answers None for such an id (it does not raise),
    # and pending_count removes every entry `get` answers None for.
    raw, requests = _requests()
    made = requests.create(tool="read_file", token_name="app", reason=None, file_id="file-0")[0]
    raw.lpush("sdm:requests:pending", "not a request id")
    assert requests.pending_count() == 1
    assert raw.lrange("sdm:requests:pending", 0, -1) == [made.id]

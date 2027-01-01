"""One dashboard page reads each store key once, and starts its reads side by side.

`store/page_reads.py` remembers plain reads while a GET page of a signed-in person is
built, and nowhere else. These pin what it may and may not do, and how many round trips
the main pages now make.
"""

import fnmatch
import json
import re
import threading
import time
from pathlib import Path

import pytest

from botrbac_server.pages.common import warm
from botrbac_server.store import (
    ONEDRIVE_EPOCH_KEY,
    PrefixedStore,
    SignedStore,
    TokenVault,
    page_reads,
)
from botrbac_server.store.wrappers import tenant_prefix
from tests.conftest import ENCRYPTION_KEY, OWNER_EMAIL, make_settings
from tests.dash import client, csrf, login, post
from tests.test_mcp_oauth import INIT, LIST, bearer, call_tool, connect
from tests.test_round_trips import TripCounter

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def memstore() -> TripCounter:
    return TripCounter()


@pytest.fixture
def p2_settings():
    return make_settings(root_folder_id=None)


@pytest.fixture
def store(memstore) -> PrefixedStore:
    return PrefixedStore(memstore)


def _count(memstore: TripCounter, name: str | None = None) -> int:
    return sum(1 for trip in memstore.trips if name is None or trip.split()[0] == name)


# ---- what is remembered, and for how long -----------------------------------------


def test_outside_a_page_every_read_goes_to_the_store(store, memstore) -> None:
    store.set("k", "v")
    memstore.trips.clear()
    assert [store.get("k"), store.get("k")] == ["v", "v"]
    assert _count(memstore, "get") == 2
    assert not page_reads.active()


def test_inside_a_page_a_repeated_read_is_one_round_trip(store, memstore) -> None:
    store.set("k", "v")
    store.hset("h", "f", "1")
    store.lpush("l", "a")
    memstore.trips.clear()
    with page_reads.page_reads():
        assert page_reads.active()
        for _ in range(3):
            assert store.get("k") == "v"
            assert store.hget("h", "f") == "1"
            assert store.hgetall("h") == {"f": "1"}
            assert store.lrange("l", 0, -1) == ["a"]
            assert store.read_many([("k", None), ("h", "f")]) == ["v", "1"]
    assert len(memstore.trips) == 5
    # Afterwards nothing is remembered.
    assert store.get("k") == "v"
    assert len(memstore.trips) == 6


def test_a_different_range_or_field_is_a_different_read(store, memstore) -> None:
    for item in ("a", "b", "c"):
        store.lpush("l", item)
    store.hset("h", "f", "1")
    store.hset("h", "g", "2")
    with page_reads.page_reads():
        assert store.lrange("l", 0, 0) == ["c"]
        assert store.lrange("l", 0, -1) == ["c", "b", "a"]
        assert store.hget("h", "f") == "1"
        assert store.hget("h", "g") == "2"


def test_what_a_caller_does_to_an_answer_does_not_reach_the_next_caller(store) -> None:
    store.hset("h", "f", "1")
    store.lpush("l", "a")
    with page_reads.page_reads():
        store.hgetall("h")["planted"] = "x"
        store.lrange("l", 0, -1).append("planted")
        store.read_many([("h", "f")]).append("planted")
        assert store.hgetall("h") == {"f": "1"}
        assert store.lrange("l", 0, -1) == ["a"]
        assert store.read_many([("h", "f")]) == ["1"]


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s.set("k", "new"),
        lambda s: s.delete("k"),
        lambda s: s.getdel("k"),
        lambda s: s.swap("k", "v", "new"),
        lambda s: s.incr("k", 60),
    ],
)
def test_a_change_made_by_the_page_is_read_back(store, change) -> None:
    store.set("k", "v")
    store.set("other", "kept")
    with page_reads.page_reads():
        assert store.get("k") == "v"
        assert store.read_many([("k", None), ("other", None)]) == ["v", "kept"]
        change(store)
        fresh = PrefixedStore(store.inner).get("k")
        assert store.get("k") == fresh != "v"
        assert store.read_many([("k", None), ("other", None)]) == [fresh, "kept"]


def test_a_change_drops_only_the_key_it_names(store, memstore) -> None:
    store.set("k", "v")
    store.set("other", "kept")
    with page_reads.page_reads():
        store.get("k")
        store.get("other")
        memstore.trips.clear()
        store.set("k", "new")
        assert store.get("other") == "kept"
        assert _count(memstore, "get") == 0
        assert store.get("k") == "new"
        assert _count(memstore, "get") == 1


def test_an_activity_row_drops_everything(store, memstore) -> None:
    store.set("k", "v")
    with page_reads.page_reads():
        store.get("k")
        store.log_row("activity", "row", 10)
        memstore.trips.clear()
        store.get("k")
        assert _count(memstore, "get") == 1


def test_a_read_overtaken_by_a_change_is_not_kept(store, memstore) -> None:
    """A read on its way when the page changes the key returns what it saw, but the next
    read asks the store again."""
    store.set("k", "old")
    reading = threading.Event()
    go_on = threading.Event()
    real_get = memstore.get

    def slow_get(key: str):
        value = real_get(key)
        reading.set()
        go_on.wait(5)
        return value

    seen: list[str | None] = []
    with page_reads.page_reads():
        from contextvars import copy_context

        memstore.get = slow_get  # type: ignore[method-assign]
        reader = threading.Thread(
            target=copy_context().run, args=(lambda: seen.append(store.get("k")),)
        )
        reader.start()
        assert reading.wait(5)
        memstore.get = real_get  # type: ignore[method-assign]
        store.set("k", "new")
        go_on.set()
        reader.join(5)
        assert seen == ["old"]
        assert store.get("k") == "new"


def test_two_threads_asking_at_once_make_one_round_trip(store, memstore) -> None:
    store.set("k", "v")
    real_get = memstore.get
    started = threading.Event()

    def slow_get(key: str):
        started.set()
        time.sleep(0.05)
        return real_get(key)

    memstore.get = slow_get  # type: ignore[method-assign]
    memstore.trips.clear()
    answers: list[str | None] = []
    with page_reads.page_reads():
        from contextvars import copy_context

        threads = [
            threading.Thread(
                target=copy_context().run, args=(lambda: answers.append(store.get("k")),)
            )
            for _ in range(4)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
    assert answers == ["v"] * 4
    assert _count(memstore, "get") == 1


def test_a_failed_read_is_not_remembered_and_is_reported(store, memstore) -> None:
    store.set("k", "v")
    real_get = memstore.get
    calls = {"n": 0}

    def flaky(key: str):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("store unreachable")
        return real_get(key)

    memstore.get = flaky  # type: ignore[method-assign]
    with page_reads.page_reads():
        with pytest.raises(OSError):
            store.get("k")
        assert store.get("k") == "v"


def test_a_thread_that_outlives_the_page_reads_straight_through(store, memstore) -> None:
    from contextvars import copy_context

    store.set("k", "v")
    with page_reads.page_reads():
        store.get("k")
        held = copy_context()
    memstore.trips.clear()
    assert held.run(store.get, "k") == "v"
    assert held.run(store.get, "k") == "v"
    assert _count(memstore, "get") == 2
    assert not held.run(page_reads.active)


# ---- the checks above the store still run on every read ---------------------------


def test_signatures_are_checked_on_a_remembered_read(memstore) -> None:
    """What is remembered is what the store returned, so a record written without the
    signing key is refused each time it is read, not just the first."""
    signed = SignedStore(PrefixedStore(memstore), b"k" * 32, require=True)
    signed.hset("oauth:grants", "g1", '{"id":"g1"}')
    memstore.hset("sdm:oauth:grants", "g2", '{"id":"g2","email":"eve@example.com"}')
    with page_reads.page_reads():
        for _ in range(2):
            assert signed.hget("oauth:grants", "g1") == '{"id":"g1"}'
            assert signed.hget("oauth:grants", "g2") is None
            assert signed.hgetall("oauth:grants") == {"g1": '{"id":"g1"}'}


def test_one_persons_read_never_answers_for_anothers_key(memstore) -> None:
    root = PrefixedStore(memstore)
    eve = PrefixedStore(root, tenant_prefix("eve@example.com"))
    mallory = PrefixedStore(root, tenant_prefix("mallory@example.com"))
    eve.set("allowlist", "eve's")
    mallory.set("allowlist", "mallory's")
    root.set("allowlist", "admin's")
    with page_reads.page_reads():
        assert [s.get("allowlist") for s in (eve, mallory, root, eve)] == [
            "eve's",
            "mallory's",
            "admin's",
            "eve's",
        ]
        # A change through one person's view is seen through the store underneath.
        eve.set("allowlist", "changed")
        assert root.get(tenant_prefix("eve@example.com") + "allowlist") == "changed"
        assert eve.get("allowlist") == "changed"
        assert mallory.get("allowlist") == "mallory's"


# ---- `warm`: reads started together ----------------------------------------------


def test_warm_does_nothing_outside_a_page(store, memstore) -> None:
    store.set("k", "v")
    memstore.trips.clear()
    warm(lambda: store.get("k"), lambda: store.get("k"))
    assert memstore.trips == []


def test_warm_runs_reads_side_by_side_and_the_page_finds_them(store, memstore) -> None:
    for key in ("a", "b", "c", "d"):
        store.set(key, key.upper())
    real_get = memstore.get
    lock = threading.Lock()
    running = {"now": 0, "most": 0}

    def slow_get(key: str):
        with lock:
            running["now"] += 1
            running["most"] = max(running["most"], running["now"])
        time.sleep(0.05)
        with lock:
            running["now"] -= 1
        return real_get(key)

    memstore.get = slow_get  # type: ignore[method-assign]
    memstore.trips.clear()
    with page_reads.page_reads():
        warm(*(lambda key=key: store.get(key) for key in ("a", "b", "c", "d")))
        assert running["most"] >= 3
        assert [store.get(key) for key in ("a", "b", "c", "d")] == ["A", "B", "C", "D"]
    assert _count(memstore, "get") == 4


def test_a_read_that_fails_in_warm_is_left_for_the_page(store) -> None:
    store.set("k", "v")

    def broken() -> None:
        raise RuntimeError("no such service")

    with page_reads.page_reads():
        warm(broken, lambda: store.get("k"), broken)
        assert store.get("k") == "v"


# ---- the pages ---------------------------------------------------------------------


@pytest.fixture
def connected(p2_app, memstore):
    c = client(p2_app)
    assert login(c).status_code == 303
    post(c, "/grant", file_id="proj")
    _, tokens = connect(c)
    return c, tokens["access_token"]


# Round trips for one page of a person with one folder allowed and one app connected.
# Before page_reads: 16, 12, 17, 16, 10 and 15. One of them, on every page, is the
# account's rate limit, counted beside the others. /files reads whether the Vault holds
# anything beside the rest, to show its tab or fold it under Extras, and (two trips, also
# beside the rest) whether an assistant is connected, to say when connecting one comes next.
# The number beside Inbox counts blocked calls that wait for an answer: one read, beside the
# other counts.
# Every page also looks, beside its other counts, whether the person is in an organization
# or invited to one; /inbox reads that list and their news from organizations itself.
PAGE_TRIPS = {
    "/overview": 18,
    "/files": 15,
    "/connections": 15,
    "/activity": 16,
    "/sharing": 11,
    "/inbox": 16,
    "/tasks": 12,
    "/tasks?tab=alarms": 13,
    "/tasks?tab=events": 12,
    "/handoffs": 10,
    "/handoffs/new": 15,
}


@pytest.mark.parametrize("page", sorted(PAGE_TRIPS))
def test_a_page_makes_few_round_trips(connected, memstore, page) -> None:
    c, _ = connected
    assert c.get(page).status_code == 200
    memstore.trips.clear()
    assert c.get(page).status_code == 200
    assert len(memstore.trips) <= PAGE_TRIPS[page], memstore.trips
    # No plain read of one key twice.
    reads = [t for t in memstore.trips if t.split()[0] in ("get", "hgetall", "hget", "lrange")]
    assert len(reads) == len(set(reads)) or page == "/inbox", reads


def test_the_session_check_is_one_round_trip(connected, memstore) -> None:
    c, _ = connected
    memstore.trips.clear()
    assert c.get("/overview").status_code == 200
    assert memstore.trips[0].startswith("read_many")
    assert not any("session:" in trip for trip in memstore.trips[1:])


def test_signed_in_is_both_checks() -> None:
    from botrbac_server.store import MemoryStore, TenantDirectory

    directory = TenantDirectory(PrefixedStore(MemoryStore()), OWNER_EMAIL, None)
    sid = directory.open_session(OWNER_EMAIL, 100)
    # A session alone is not enough: the address must have signed in here before.
    assert not directory.signed_in(sid, OWNER_EMAIL)
    directory.remember_user(OWNER_EMAIL)
    assert directory.signed_in(sid, OWNER_EMAIL)
    assert not directory.signed_in(sid, "eve@example.com")
    assert not directory.signed_in("made-up", OWNER_EMAIL)
    assert not directory.signed_in(None, OWNER_EMAIL)
    directory.close_session(sid)
    assert not directory.signed_in(sid, OWNER_EMAIL)


def test_overview_starts_its_reads_side_by_side(connected, memstore) -> None:
    """With a store that takes 20 ms a call, Overview used to wait for about 15 calls in
    a row. Now most of them overlap."""
    c, _ = connected
    assert c.get("/overview").status_code == 200
    lock = threading.Lock()
    running = {"now": 0, "most": 0}
    real = TripCounter._counted

    def slow(self, name, batched, *args, **kwargs):
        inside = getattr(self._local, "inside", False)
        if not inside:
            with lock:
                running["now"] += 1
                running["most"] = max(running["most"], running["now"])
            time.sleep(0.02)
            with lock:
                running["now"] -= 1
        return real(self, name, batched, *args, **kwargs)

    TripCounter._counted = slow  # type: ignore[method-assign]
    try:
        assert c.get("/overview").status_code == 200
    finally:
        TripCounter._counted = real  # type: ignore[method-assign]
    assert running["most"] >= 3, running


def test_a_form_post_and_mcp_are_never_remembered(connected, memstore, monkeypatch) -> None:
    """Only GET pages of the dashboard. An assistant's call and a form post read the
    store every time, as before."""
    c, token = connected
    seen: list[bool] = []
    real = PrefixedStore.read_many

    def watching(self, reads):
        seen.append(page_reads.active())
        return real(self, reads)

    monkeypatch.setattr(PrefixedStore, "read_many", watching)
    token_field = csrf(c)
    seen.clear()
    assert c.post("/mcp", json=INIT, headers=bearer(token)).status_code == 200
    assert c.post("/mcp", json=LIST, headers=bearer(token)).status_code == 200
    call_tool(c, token, "read_file", file_id="proj-notes")
    assert len(seen) >= 3 and not any(seen), seen
    seen.clear()
    assert c.post("/revoke", data={"csrf": token_field, "file_id": "proj"}).status_code == 303
    assert seen and not any(seen), seen
    seen.clear()
    assert c.get("/overview").status_code == 200
    assert any(seen), seen


def test_a_page_shows_a_change_made_just_before_it(connected) -> None:
    """Nothing is carried from one request to the next."""
    c, _ = connected
    assert "Projects" in c.get("/files?tab=allowed").text
    post(c, "/revoke", file_id="proj")
    c.get("/files?tab=allowed")  # shows "Removed “Projects”" once
    assert "Projects" not in c.get("/files?tab=allowed").text


# ---- the deployment bundle ---------------------------------------------------------


def test_the_bundle_keeps_the_one_google_api_description_it_reads() -> None:
    """vercel.json leaves Google's description files for other APIs out of the function
    (about 100 MB). The Drive client builds from drive.v3.json, which must stay."""
    config = json.loads((ROOT / "vercel.json").read_text())
    excluded = config["functions"]["api/index.py"]["excludeFiles"].strip("{}").split(",")
    docs = [p for p in excluded if "discovery_cache" in p]
    assert docs
    folder = "x/site-packages/googleapiclient/discovery_cache/documents/"
    patterns = [p.rsplit("/", 1)[1] for p in docs]

    def left_out(name: str) -> bool:
        return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)

    assert not left_out("drive.v3.json")
    assert left_out("youtube.v3.json") and left_out("compute.v1.json")
    assert left_out("dataflow.v1b3.json") and left_out("dns.v1.json")
    assert all(p.startswith("**/googleapiclient/") for p in docs), folder
    source = (ROOT / "src/botrbac_server/drive_client.py").read_text()
    assert re.search(r'build\(\s*"drive",\s*"v3"', source)


def test_a_page_renewing_a_connection_sees_that_it_was_just_ended(memstore) -> None:
    vault = TokenVault(PrefixedStore(memstore), ENCRYPTION_KEY)
    vault.set_onedrive("old", "r1", OWNER_EMAIL, time.time() + 60)
    with page_reads.page_reads():
        epoch = vault.connection_epoch(ONEDRIVE_EPOCH_KEY)
        # Disconnected in another request, which this page has not seen.
        other = threading.Thread(
            target=TokenVault(PrefixedStore(memstore), ENCRYPTION_KEY).clear_onedrive
        )
        other.start()
        other.join()
        assert not vault.set_onedrive("new", "r2", OWNER_EMAIL, time.time() + 60, epoch=epoch)
    assert vault.onedrive() is None

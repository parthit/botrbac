"""Limits (limits.py): how much an assistant, or a person paired with, may still do.

The counting is tried on Memory, Postgres and Redis (see test_store_backends.py), because
"exactly 20 of 25" is a promise about what each store does with calls at the same moment.
"""

import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from botrbac_server import limits as limits_module
from botrbac_server import policy
from botrbac_server.auth import Principal, current_actor, current_principal
from botrbac_server.bridge.common import Assistant, as_assistant
from botrbac_server.config import Role
from botrbac_server.limits import (
    BYTES,
    CHANGES,
    MB,
    MESSAGES,
    READS,
    STOP,
    TIME,
    Limit,
    LimitError,
    Limits,
    Meter,
    Subject,
    about_to_write,
    metering,
    more_text,
    ran_out,
    size_of,
    text,
)
from botrbac_server.store import MemoryStore, PrefixedStore, RedisStore, SignedStore, signing_key
from tests.conftest import ENCRYPTION_KEY
from tests.test_store_backends import REDIS_URL, Resp, pg_store  # noqa: F401 (fixture)

DAY = 24 * 3600


class _PerThread:
    """A Redis connection for each thread: the test client's answers would mix otherwise."""

    def __init__(self) -> None:
        self._local = threading.local()

    def __getattr__(self, name: str):
        if not hasattr(self._local, "resp"):
            self._local.resp = Resp(REDIS_URL)
        return getattr(self._local.resp, name)


class Down:
    """A store of which some calls do not answer."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.down: set[str] = set()
        self.calls: list[str] = []

    def __getattr__(self, name: str):
        self.calls.append(name)
        if name in self.down:
            raise ConnectionError(name)
        return getattr(self.inner, name)


class World:
    def __init__(self, backend) -> None:
        self.backend = backend
        self.raw = PrefixedStore(backend)
        self.store = Down(SignedStore(self.raw, signing_key(ENCRYPTION_KEY)))
        self.now = 1_900_000_000.0
        self.asked: list[tuple[str, str]] = []
        self.email = f"{uuid.uuid4().hex[:12]}@example.com"
        self.book = Limits(
            self.store,
            "admin@example.com",
            clock=lambda: self.now,
            on_asked=lambda person, period: self.asked.append((person, period)),
        )
        self.app = self.subject("app", "grant-1")

    def subject(self, kind: str, one: str) -> Subject:
        return Subject(self.email, kind, one, marked=True)

    def at_once(self, n: int, call) -> list[str]:
        """`call` from `n` threads let go together: "ok", or the code it was refused with."""
        gate = threading.Barrier(n)

        def one(_: int) -> str:
            gate.wait()
            try:
                call()
            except LimitError as exc:
                return exc.code
            return "ok"

        with ThreadPoolExecutor(n) as pool:
            return list(pool.map(one, range(n)))

    def count(self, kind: str, subject: Subject | None = None) -> int:
        name = (subject or self.app).name
        every = self.book.read_all(self.email)
        return self.book.used(self.email, every)[name][kind]


@pytest.fixture(params=["memory", "postgres", "redis"])
def w(request) -> World:
    if request.param == "memory":
        return World(MemoryStore())
    if request.param == "postgres":
        return World(request.getfixturevalue("pg_store"))
    if not REDIS_URL:
        pytest.skip("TEST_REDIS_URL is not set")
    store = RedisStore.__new__(RedisStore)
    store._redis = _PerThread()
    return World(store)


@pytest.fixture(autouse=True)
def rows(monkeypatch) -> list[dict]:
    """The Activity rows limits.py writes."""
    seen: list[dict] = []
    monkeypatch.setattr(
        limits_module,
        "audit_owner",
        lambda action, decision="allow", **more: seen.append(
            {"action": action, "decision": decision, "actor": current_actor.get(), **more}
        ),
    )
    return seen


def code_of(call) -> str:
    with pytest.raises(LimitError) as refused:
        call()
    return refused.value.code


# ---- counting ------------------------------------------------------------------------


def test_20_of_25_reads_at_once_and_one_question(w: World, rows) -> None:
    w.book.set(w.app, reads=20)
    results = w.at_once(25, lambda: w.book.charge([w.app], READS))
    assert sorted(results) == ["limit_reached"] * 5 + ["ok"] * 20
    limit = w.book.read(w.app)
    assert limit is not None and limit.waiting and limit.out == (READS,)
    assert w.asked == [(w.email, limit.period)]
    hits = [r for r in rows if r["action"] == "limit_reached"]
    assert len(hits) == 1 and hits[0]["decision"] == "deny" and hits[0]["actor"] == w.email
    assert hits[0]["ran_out"] == "20 reads"
    # Later refusals neither ask again nor write again, and use nothing.
    assert code_of(lambda: w.book.charge([w.app], READS)) == "limit_reached"
    assert w.count(READS) == 20 and len(w.asked) == 1
    assert len([r for r in rows if r["action"] == "limit_reached"]) == 1


def test_the_last_one_is_not_taken_twice(w: World) -> None:
    w.book.set(w.app, reads=1)
    assert sorted(w.at_once(2, lambda: w.book.charge([w.app], READS))) == ["limit_reached", "ok"]


def test_allow_more_is_one_new_period_however_often_the_form_is_sent(w: World, rows) -> None:
    w.book.set(w.app, reads=2)
    for _ in range(2):
        w.book.charge([w.app], READS)
    assert code_of(lambda: w.book.charge([w.app], READS)) == "limit_reached"
    old = w.book.read(w.app)
    assert old is not None
    allowed = []
    w.at_once(6, lambda: allowed.append(w.book.allow_more(w.app, old.period)))
    assert len([x for x in allowed if x is not None]) == 1
    new = w.book.read(w.app)
    assert new is not None and new.period != old.period and new.reads == 2
    assert not new.waiting and not new.out
    # The same old form once more, now that some of the new allowance is used.
    w.book.charge([w.app], READS)
    assert w.book.allow_more(w.app, old.period) is None and w.book.stop(w.app, old.period) is None
    assert w.count(READS) == 1
    w.book.charge([w.app], READS)
    assert code_of(lambda: w.book.charge([w.app], READS)) == "limit_reached"
    assert len(w.asked) == 2
    assert [r["action"] for r in rows].count("limit_more") == 1


def test_a_call_that_read_the_old_record_counts_in_the_new_period(w: World) -> None:
    w.book.set(w.app, reads=1)
    held = w.book.look(w.app)
    w.book.charge([held], READS)
    assert code_of(lambda: w.book.charge([held], READS)) == "limit_reached"
    assert held is not None and held.limit is not None
    w.book.allow_more(w.app, held.limit.period)
    w.book.charge([held], READS)
    assert w.count(READS) == 1
    assert code_of(lambda: w.book.charge([held], READS)) == "limit_reached"
    # And one that read a wider limit does not get past a narrower one set since.
    w.book.set(w.app, reads=5)
    wide = w.book.look(w.app)
    w.book.set(w.app, reads=1)
    w.book.charge([wide], READS)
    assert code_of(lambda: w.book.charge([wide], READS)) == "limit_reached"


def test_stop_here_keeps_refusing_and_asks_nobody(w: World) -> None:
    w.book.set(w.app, reads=1, changes=1)
    w.book.charge([w.app], READS)
    assert code_of(lambda: w.book.charge([w.app], READS)) == "limit_reached"
    limit = w.book.read(w.app)
    assert limit is not None
    stopped = w.book.stop(w.app, limit.period)
    assert stopped is not None and not stopped.waiting
    with pytest.raises(LimitError) as refused:
        w.book.charge([w.app], READS)
    assert refused.value.payload()["asked"] is False
    assert "chose to stop" in refused.value.message
    w.book.charge([w.app], CHANGES)  # what is left of it still works
    assert code_of(lambda: w.book.charge([w.app], CHANGES)) == "limit_reached"
    now = w.book.read(w.app)
    assert now is not None and not now.waiting and len(w.asked) == 1
    # They may still change their mind.
    assert w.book.allow_more(w.app, limit.period) is not None
    w.book.charge([w.app], READS)


def test_stop_instead_of_ask_makes_no_question(w: World, rows) -> None:
    w.book.set(w.app, reads=1, at_limit=STOP)
    w.book.charge([w.app], READS)
    w.at_once(5, lambda: w.book.charge([w.app], READS))
    limit = w.book.read(w.app)
    assert limit is not None and not limit.waiting and w.asked == []
    assert [r["action"] for r in rows].count("limit_reached") == 1


def test_a_failed_action_gives_back_and_never_lets_a_21st_through(w: World) -> None:
    w.book.set(w.app, reads=20)
    turn = iter(range(40))

    def call() -> None:
        fails = next(turn) % 2 == 0
        try:
            with w.book.spend([w.app], READS):
                if fails:
                    raise OSError("the service said no")
        except OSError:
            raise LimitError("failed", "") from None

    done = w.at_once(8, call) + w.at_once(8, call)
    assert done.count("ok") == 8 and done.count("failed") == 8
    assert w.count(READS) == 8
    after = w.at_once(25, lambda: w.book.charge([w.app], READS))
    assert after.count("ok") == 12


def test_a_refund_counts_once_and_never_goes_below_zero(w: World) -> None:
    w.book.set(w.app, reads=2)
    charge = w.book.charge([w.app], READS)
    for _ in range(5):
        w.book.refund(charge)
    assert w.count(READS) == 0
    results = w.at_once(5, lambda: w.book.charge([w.app], READS))
    assert results.count("ok") == 2


def test_what_may_have_been_done_stays_counted(w: World) -> None:
    class Lost(Exception):
        maybe_done = True

    w.book.set(w.app, changes=2)
    with pytest.raises(ValueError), w.book.spend([w.app], CHANGES):
        try:
            raise Lost
        except Lost:
            raise ValueError("upstream") from None
    assert w.count(CHANGES) == 1


def test_bytes_over_the_limit_are_refused_whole(w: World) -> None:
    w.book.set(w.app, bytes=100)
    w.book.charge([w.app], BYTES, 60)
    with pytest.raises(LimitError) as refused:
        w.book.charge([w.app], BYTES, 41)
    assert refused.value.payload()["ran_out"] == BYTES
    assert w.count(BYTES) == 60
    w.book.charge([w.app], BYTES, 40)
    with pytest.raises(LimitError) as refused:
        w.book.charge([w.app], BYTES, 3 * MB)
    assert "needs 3 MB by itself" in refused.value.message


def test_after_the_end_everything_is_refused(w: World) -> None:
    w.book.set(w.app, reads=5, lasts=DAY)
    w.book.charge([w.app], TIME)
    w.now += DAY - 1
    w.book.charge([w.app], READS)
    w.now += 1
    for kind in (READS, CHANGES, MESSAGES, BYTES, TIME):
        with pytest.raises(LimitError) as refused:
            w.book.charge([w.app], kind)
        assert refused.value.payload()["ran_out"] == TIME
    limit = w.book.read(w.app)
    assert limit is not None and limit.waiting and limit.out == (TIME,) and len(w.asked) == 1
    assert more_text(limit) == "Allow 24 more hours"
    more = w.book.allow_more(w.app, limit.period)
    assert more is not None and more.ends_at == w.now + DAY
    w.book.charge([w.app], READS)


def test_allowing_more_reads_does_not_move_the_end(w: World) -> None:
    first = w.book.set(w.app, reads=1, lasts=DAY)
    w.book.charge([w.app], READS)
    assert code_of(lambda: w.book.charge([w.app], READS)) == "limit_reached"
    w.now += 3600
    more = w.book.allow_more(w.app, first.period)
    assert more is not None and more.ends_at == first.ends_at


def test_each_of_several_limits_must_allow_a_call(w: World) -> None:
    handoff, shared = w.subject("handoff", "h1"), w.subject("list", "l1")
    w.book.set(handoff, reads=3)
    w.book.set(shared, reads=1)
    both = [handoff, None, shared]
    w.book.charge(both, READS)
    assert code_of(lambda: w.book.charge(both, READS)) == "limit_reached"
    # The one that allowed it got its own back.
    assert w.count(READS, handoff) == 1
    assert w.book.read(handoff).waiting is False  # type: ignore[union-attr]


# ---- nothing falls open ----------------------------------------------------------------


@pytest.mark.parametrize("call", ["hget", "incr", "hreplace"])
def test_a_store_that_does_not_answer_refuses(w: World, call: str) -> None:
    w.book.set(w.app, reads=1)
    if call == "hreplace":
        w.book.charge([w.app], READS)  # the next one has to note that the limit is reached
    w.store.down = {call}
    assert code_of(lambda: w.book.charge([w.app], READS)) == "limit_unavailable"


def test_a_damaged_unsigned_or_missing_record_refuses(w: World) -> None:
    w.book.set(w.app, reads=20)
    key = w.book.key(w.email)
    signed = w.raw.hget(key, w.app.name)
    wide = signed.replace('"reads":20', '"reads":9999')
    assert wide != signed
    other = w.subject("app", "grant-2")
    w.book.set(other, reads=9999)
    for raw in (
        wide,  # changed under its signature
        wide[len("s1.") + 44 :],  # not signed at all
        w.raw.hget(key, other.name),  # another assistant's, properly signed
        "not a record",
        "",
    ):
        w.raw.hset(key, w.app.name, raw)
        assert code_of(lambda: w.book.charge([w.app], READS)) == "limit_unavailable", raw
        assert code_of(lambda: w.book.read(w.app)) == "limit_unavailable"
    w.raw.hdel(key, w.app.name)
    assert code_of(lambda: w.book.charge([w.app], READS)) == "limit_unavailable"
    # The person sets it again, and it works.
    w.book.set(w.app, reads=1)
    w.book.charge([w.app], READS)


@pytest.mark.parametrize(
    "change",
    [
        {"reads": "20"},
        {"reads": 0},
        {"reads": True},
        {"reads": 1.5},
        {"at_limit": "never"},
        {"period": ""},
        {"out": ["reads", "everything"]},
        {"waiting": "no"},
        {"more": 1},
    ],
)
def test_a_signed_record_that_makes_no_sense_refuses(w: World, change: dict) -> None:
    limit = w.book.set(w.app, reads=20)
    row = json.dumps({**json.loads(limit.to_json()), **change})
    w.store.hset(w.book.key(w.email), w.app.name, row)
    assert code_of(lambda: w.book.charge([w.app], READS)) == "limit_unavailable"
    with pytest.raises((ValueError, TypeError)):
        Limit.from_json(row)


# ---- only the person --------------------------------------------------------------------


def test_no_assistant_sets_allows_stops_or_clears(w: World) -> None:
    w.book.set(w.app, reads=1)
    w.book.charge([w.app], READS)
    assert code_of(lambda: w.book.charge([w.app], READS)) == "limit_reached"
    before = w.book.read(w.app)
    assert before is not None
    tries = [
        lambda: w.book.set(w.app, reads=9999),
        lambda: w.book.allow_more(w.app, before.period),
        lambda: w.book.stop(w.app, before.period),
        lambda: w.book.clear(w.app),
    ]
    for attempt in tries:
        token = current_principal.set(Principal("claude", Role.ADMIN, email=w.email))
        try:
            assert code_of(attempt) == "permission_denied"
        finally:
            current_principal.reset(token)
        with as_assistant(Assistant("grant-1", "Claude")):
            assert code_of(attempt) == "permission_denied"
        with as_assistant(None, tool=True):  # an API token
            assert code_of(attempt) == "permission_denied"
        actor = current_actor.set("someone.else@example.com")
        try:
            assert code_of(attempt) == "permission_denied"
        finally:
            current_actor.reset(actor)
    assert w.book.read(w.app) == before


def test_setting_the_same_limit_again_does_not_start_over(w: World) -> None:
    w.book.set(w.app, reads=3)
    w.book.charge([w.app], READS)
    same = w.book.set(w.app, reads=3)
    assert w.count(READS) == 1
    assert w.book.set(w.app, reads=4).period != same.period
    assert w.count(READS) == 0


def test_a_removed_limit_counts_nothing_and_stays_removed(w: World) -> None:
    held_before = None
    w.book.set(w.app, reads=1)
    held_before = w.book.look(w.app)
    w.book.clear(w.app)
    assert w.book.look(w.app) is None and w.book.read(w.app) is None
    for _ in range(3):
        w.book.charge([w.app], READS)
        w.book.charge([held_before], READS)
    # Its record says "none": without one, something removed it that was not the person.
    w.raw.hdel(w.book.key(w.email), w.app.name)
    assert code_of(lambda: w.book.charge([w.app], READS)) == "limit_unavailable"


def test_no_limit_costs_nothing() -> None:
    w = World(MemoryStore())
    never = Subject(w.email, "app", "grant-1")
    w.store.calls.clear()
    assert w.book.held(never, None) is None
    w.book.charge([None, None], READS)
    assert w.store.calls == []


@pytest.mark.parametrize(
    "bad",
    [
        {"reads": 0},
        {"reads": -1},
        {"changes": 1_000_001},
        {"messages": True},
        {"bytes": 1.5},
        {"lasts": 5},
        {"lasts": 400 * DAY},
        {"at_limit": "x"},
    ],
)
def test_a_limit_that_makes_no_sense_is_not_saved(bad: dict) -> None:
    w = World(MemoryStore())
    assert code_of(lambda: w.book.set(w.app, **{"reads": 1, **bad})) == "invalid_input"
    assert w.book.read_all(w.email) == {}


def test_a_limit_is_not_saved_when_its_mark_is_not() -> None:
    w = World(MemoryStore())
    w.book.marks["app"] = lambda subject: False
    assert code_of(lambda: w.book.set(w.app, reads=1)) == "retry"
    assert w.book.read_all(w.email) == {}


# ---- one call ------------------------------------------------------------------------


def test_a_call_counts_what_it_brought_once_and_the_rest_when_written() -> None:
    w = World(MemoryStore())
    w.book.set(w.app, changes=5, bytes=100)
    held = w.book.look(w.app)
    assert held is not None
    meter = Meter(held)
    meter.start(CHANGES, 30)
    with metering(meter):
        about_to_write(30)
        assert w.count(BYTES) == 30
        about_to_write(50)
        assert w.count(BYTES) == 80
        assert code_of(lambda: about_to_write(21)) == "limit_reached"
    meter.give_back()
    meter.give_back()
    assert w.count(BYTES) == 0 and w.count(CHANGES) == 0
    about_to_write(10**9)  # outside a counted call it does nothing


def test_every_text_of_an_answer_is_measured() -> None:
    assert size_of({"content": "éé", "n": 5, "rows": ["ab", {"x": "c"}]}) == 7
    assert size_of({"content_base64": "QUJD"}) == 3
    assert size_of(b"1234") == 4 and size_of(None) == 0


# ---- words ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("limit", "said", "more"),
    [
        (Limit(reads=20, out=(READS,)), "20 reads, then ask me.", "Allow 20 more"),
        (Limit(reads=1, out=(READS,)), "1 read, then ask me.", "Allow 1 more"),
        (
            Limit(reads=20, changes=5, at_limit=STOP, out=(READS, CHANGES)),
            "20 reads, 5 changes, then stop.",
            "Allow as much again",
        ),
        (Limit(bytes=10 * MB, out=(BYTES,)), "10 MB, then ask me.", "Allow 10 MB more"),
        (Limit(messages=200, lasts=DAY, out=(TIME,)), "200 messages, 24 hours, then ask me.", ""),
        (Limit(lasts=7 * DAY, out=(TIME,)), "7 days, then ask me.", "Allow 7 more days"),
    ],
)
def test_a_limit_in_words(limit: Limit, said: str, more: str) -> None:
    assert text(limit) == said
    if more:
        assert more_text(limit) == more


def test_what_ran_out_in_words() -> None:
    limit = Limit(reads=20, changes=1, bytes=MB, lasts=DAY)
    assert ran_out(limit) == ""
    out = Limit(reads=20, changes=1, bytes=MB, lasts=DAY, out=(READS, BYTES, TIME))
    assert ran_out(out) == "20 reads, 1 MB and the 24 hours"


# ---- what each tool counts as ----------------------------------------------------------


def test_every_tool_counts_as_exactly_one_thing() -> None:
    sets = [policy.READ_CALLS, policy.CHANGE_CALLS, policy.MESSAGE_CALLS, policy.FREE_CALLS]
    tools = policy.ALL_TOOLS | policy._OPT_IN_NAMES
    for tool in sorted(tools):
        named = sum(tool in s for s in sets)
        assert named == 1, f"{tool}: name it in one of the four sets in policy.py ({named} now)"
    assert frozenset().union(*sets) == tools, "a set names a tool that does not exist"


def test_a_call_with_a_saved_key_is_a_read_only_when_it_asks() -> None:
    assert policy.call_kind("keys_call", {"method": "get"}) == READS
    assert policy.call_kind("keys_call", {"method": "POST"}) == CHANGES
    assert policy.call_kind("keys_call", {}) == CHANGES
    assert policy.call_kind("list_folder") == TIME
    assert policy.call_kind("append_chunk") == TIME
    assert policy.call_kind("send_message") == MESSAGES


def test_nothing_that_changes_something_is_free_by_accident() -> None:
    """What `changes_something` names and still is free writes nothing to a service."""
    free = {t for t in policy.FREE_CALLS if policy.changes_something(t)}
    assert free == {
        "cancel_upload",
        "change_plan",
        "checkin",
        "checkout",
        "clear_webhook",
        "keys_save_endpoint",
        "keys_save_note",
        "onedrive_start_upload",
        "request_access",
        "request_link",
        "set_webhook",
        "start_plan",
        "start_upload",
        "update_step",
        # Work on the shared task list, alarms and watches.
        "add_task",
        "cancel_task",
        "claim_task",
        "finish_task",
        "release_task",
        "update_task",
        "delete_alarm",
        "set_alarm",
        "stop_watch",
        "watch_item",
    }

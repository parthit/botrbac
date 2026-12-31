"""What falls due (events/due.py): the parts, the tick, its route, and one message waking its
reader once."""

import threading
import time

import pytest
from starlette.testclient import TestClient

from botrbac_server.audit import app_tag
from botrbac_server.auth import current_actor
from botrbac_server.bridge import Mailbox, as_assistant
from botrbac_server.events import Due
from botrbac_server.events.due import LISTENING_FOR, PEOPLE_KEY, Runner
from botrbac_server.events.log import SEEN_KEY, Place
from botrbac_server.handoffs.records import new_id
from botrbac_server.serve import start_ticking
from botrbac_server.server import build_app
from botrbac_server.store import MemoryStore, PrefixedStore
from botrbac_server.store.keys import KEY_PREFIX
from botrbac_server.wake import WakeSettings
from tests.conftest import ENCRYPTION_KEY, EVE, OWNER_EMAIL, FakeClock, build_tree, make_settings
from tests.mail import READER, SENDER, self_pair
from tests.test_events_log import _stores
from tests.test_events_webhooks import World
from tests.test_store_backends import b, pg_store, redis_store  # noqa: F401

SECRET = "cron-secret-for-tests-0123456789"
MAIL = "mail.received"


class Bells(Due):
    """A made-up part: each person has bells that ring once, at a time."""

    events = frozenset({"clock.due"})

    def __init__(self, store) -> None:
        self.store = store
        self.at: dict[str, dict[str, float]] = {}
        self.rung: list[str] = []
        self.calls: list[tuple] = []
        self.actor: list[str | None] = []

    def run(self, email: str, now: float, *, grant: str | None, deadline: float) -> bool:
        self.calls.append((email, grant))
        self.actor.append(current_actor.get())
        for bell, at in self.at.get(email, {}).items():
            if at <= now and self.store.set_if_absent(f"rung:{bell}", "1", ex=600):
                self.rung.append(bell)
        return any(at > now for at in self.at.get(email, {}).values())


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def _runner(store, clock, known=lambda _email: True) -> tuple[Runner, Bells]:
    runner = Runner(store, known, clock)
    bells = Bells(store)
    runner.register(bells)
    return runner, bells


def test_the_tick_does_what_is_due_as_that_person_and_then_forgets_them(clock) -> None:
    store = MemoryStore(clock=clock)
    runner, bells = _runner(store, clock)
    bells.at = {EVE: {"now": 0.0, "later": clock() + 100}}
    runner.watch(EVE)
    assert runner.tick() == 1
    assert bells.rung == ["now"] and bells.actor == [EVE] and EVE in store.hgetall(PEOPLE_KEY)
    clock.advance(101)
    runner.tick()
    assert bells.rung == ["now", "later"] and store.hgetall(PEOPLE_KEY) == {}
    assert runner.tick() == 0


def test_a_poll_runs_the_part_its_event_needs_for_that_assistant(clock) -> None:
    runner, bells = _runner(MemoryStore(clock=clock), clock)
    runner.before_poll(EVE, MAIL, "grant-1")
    runner.before_poll(EVE, "clock.due", None)
    assert bells.calls == []
    runner.before_poll(EVE, "clock.due", "grant-1")
    assert bells.calls == [(EVE, "grant-1")]


def test_two_ticks_at_once_ring_each_bell_once(b) -> None:  # noqa: F811
    clock = FakeClock()
    both = threading.Barrier(3)
    made = [_runner(PrefixedStore(s, b.ns), clock) for s in _stores(b, 3)]
    for n in range(5):
        made[0][0].watch(f"p{n}@example.com")
    for _, bells in made:
        bells.at = {f"p{n}@example.com": {f"bell{n}": 0.0} for n in range(5)}

    def go(runner: Runner) -> None:
        both.wait()
        runner.tick()

    threads = [threading.Thread(target=go, args=(runner,)) for runner, _ in made]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(bell for _, bells in made for bell in bells.rung) == [
        f"bell{n}" for n in range(5)
    ]


def test_a_tick_that_ran_out_of_time_goes_on_where_it_stopped(clock) -> None:
    runner, bells = _runner(MemoryStore(clock=clock), clock)
    people = [f"p{n}@example.com" for n in range(6)]
    for person in people:
        bells.at[person] = {person: 1e12}
        runner.watch(person)
    slow = bells.run

    def run(*args, **how) -> bool:
        clock.advance(10)
        return slow(*args, **how)

    bells.run = run
    assert runner.tick(budget=30) == 3
    assert runner.tick(budget=30) == 3
    assert sorted(email for email, _ in bells.calls) == people


def test_one_part_that_fails_stops_neither_the_others_nor_the_next_person(clock) -> None:
    store = MemoryStore(clock=clock)
    runner = Runner(store, lambda _email: True, clock)

    class Broken(Due):
        events = frozenset({"clock.due"})

        def run(self, *_args, **_how) -> bool:
            raise RuntimeError("broken")

    runner.register(Broken())
    bells = Bells(store)
    bells.at = {EVE: {"e": 0.0}, OWNER_EMAIL: {"o": 0.0}}
    runner.register(bells)
    for email in bells.at:
        runner.watch(email)
    runner.tick()
    runner.before_poll(EVE, "clock.due", "g")
    assert sorted(bells.rung) == ["e", "o"]
    assert len(store.hgetall(PEOPLE_KEY)) == 2  # not known to be finished: looked at again


def test_someone_who_left_is_not_looked_after(clock) -> None:
    store = MemoryStore(clock=clock)
    runner, bells = _runner(store, clock, known=lambda email: email != EVE)
    runner.watch(EVE)
    runner.tick()
    assert bells.calls == [] and store.hgetall(PEOPLE_KEY) == {}


def test_what_is_stored_while_a_person_is_being_forgotten_is_not_lost(clock) -> None:
    store = MemoryStore(clock=clock)
    runner, bells = _runner(store, clock)
    runner.watch(EVE)
    forget = store.hdel

    def hdel(key: str, field: str) -> None:
        bells.at = {EVE: {"new": clock() + 5}}  # another server stores a bell and watches
        runner.watch(EVE)
        forget(key, field)

    store.hdel = hdel
    runner.tick()
    assert EVE in store.hgetall(PEOPLE_KEY)


# ---- the route ----


def _app(store=None, **settings):
    return build_app(make_settings(**settings), build_tree(), store=store or MemoryStore())


def test_the_tick_route_needs_the_secret() -> None:
    app = _app(cron_secret=SECRET)
    ran: list[int] = []
    bells = Bells(MemoryStore())
    bells.run = lambda *_a, **_k: ran.append(1) or False
    app.state.events.runner.register(bells)
    app.state.events.runner.known = lambda _email: True
    app.state.events.runner.watch(EVE)
    c = TestClient(app)
    for sent in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": SECRET}):
        answer = c.get("/internal/tick", headers=sent)
        assert answer.status_code == 401 and answer.json() == {"error": "unauthorized"}
    assert ran == []
    good = {"Authorization": f"Bearer {SECRET}"}
    assert c.post("/internal/tick", headers=good).status_code == 405
    answer = c.get("/internal/tick", headers=good)
    assert answer.status_code == 200 and answer.json() == {"status": "ok"}
    assert ran and EVE not in answer.text


@pytest.mark.parametrize("secret", [None, "", "short"])
def test_without_a_real_secret_there_is_no_tick_route(secret) -> None:
    c = TestClient(_app(cron_secret=secret))
    answer = c.get("/internal/tick", headers={"Authorization": f"Bearer {secret or ''}"})
    assert answer.status_code == 404


def test_the_daily_clean_up_runs_it_too() -> None:
    app = _app(cron_secret=SECRET)
    bells = Bells(MemoryStore())
    app.state.events.runner.register(bells)
    app.state.events.runner.known = lambda _email: True
    app.state.events.runner.watch(EVE)
    answer = TestClient(app).get("/internal/sweep", headers={"Authorization": f"Bearer {SECRET}"})
    assert answer.status_code == 200 and bells.calls


@pytest.mark.parametrize("events", [True, False])
def test_the_daily_clean_up_takes_old_handoffs_with_events_on_or_off(events) -> None:
    store = MemoryStore()
    app = _app(cron_secret=SECRET, events_enabled=events, store=store)
    left = f"handoff:talk:{new_id()}"
    store.lpush(f"{KEY_PREFIX}{left}", "what was said in a handoff that is gone")
    answer = TestClient(app).get("/internal/sweep", headers={"Authorization": f"Bearer {SECRET}"})
    assert answer.status_code == 200
    assert not [key for key in store.scan_keys("") if left in key]


def test_a_server_of_ones_own_ticks_by_itself_and_survives_a_bad_one() -> None:
    ran = threading.Semaphore(0)

    def tick() -> int:
        ran.release()
        raise RuntimeError("the store is down")

    stop = start_ticking(tick, every=0.01)
    try:
        assert all(ran.acquire(timeout=5) for _ in range(3))
    finally:
        stop.set()


# ---- one message wakes its reader once ----


class Mail(World):
    """The mailbox beside the events, and a wake-up saved for the reader."""

    def __init__(self) -> None:
        super().__init__()
        self.pings: list[str] = []
        self.ping_status = 200
        kek = b"0" * 32
        self.box = Mailbox(
            self.signed,
            clock=self.clock,
            encryption_key=ENCRYPTION_KEY,
            wake=WakeSettings(kek=kek, lookup=lambda _h: ["93.184.216.34"], poster=self.ping),
        )
        self.box.emit = self.events.emit
        self.events.share_wakes(self.box)
        self_pair(self.box)
        with as_assistant(READER):
            self.box.set_webhook(OWNER_EMAIL, "https://api2.cursor.sh/hook", sender_key="k" * 20)

    def ping(self, request: dict[str, str]) -> int:
        self.pings.append(request["body"])
        return self.ping_status

    def send(self, text: str = "hello", **more) -> dict:
        with as_assistant(SENDER):
            return self.box.send_message(OWNER_EMAIL, None, text, **more)

    def polled(self) -> None:
        self.events.log.note_listening(OWNER_EMAIL, app_tag(READER.grant_id), MAIL)

    def tick_after(self, seconds: float) -> None:
        self.clock.advance(seconds)
        self.events.runner.tick()


@pytest.fixture
def m() -> Mail:
    return Mail()


def test_nobody_listening_is_woken_as_before(m) -> None:
    assert m.send()["wake"]["status"] == "sent" and len(m.pings) == 1
    m.tick_after(LISTENING_FOR + 1)
    assert len(m.pings) == 1


def test_a_webhook_that_took_the_message_is_the_only_one_woken(m) -> None:
    m.subscribe(grant=READER.grant_id)
    sent = m.send()
    assert m.receiver.ids() == [sent["msg_id"]] and m.pings == []
    assert sent["wake"]["status"] == "sent"
    m.tick_after(LISTENING_FOR + 1)
    assert m.pings == [] and len(m.receiver.got) == 1


def test_a_webhook_that_failed_leaves_it_to_the_wake_up(m) -> None:
    m.subscribe(grant=READER.grant_id)
    m.receiver.status = 500
    assert m.send()["wake"]["status"] == "sent" and len(m.pings) == 1
    m.receiver.status = 200
    m.tick_after(LISTENING_FOR + 1)
    # Woken for it already: the event is not sent on top. The next one is.
    assert m.receiver.got == [] and len(m.pings) == 1
    assert m.receiver.ids() == [] and m.send("two")["msg_id"] in m.receiver.ids()
    assert len(m.pings) == 1


def test_one_that_polls_is_not_woken_as_long_as_it_comes_back(m) -> None:
    m.polled()
    m.clock.advance(60)
    sent = m.send()
    assert sent["wake"]["status"] == "listening" and "listening" in sent["wake"]["hint"]
    m.tick_after(100)
    assert m.pings == []
    m.polled()
    m.tick_after(LISTENING_FOR)
    assert m.pings == []
    assert not [f for f in m.signed.hgetall(SEEN_KEY) if f.startswith("held|")]


def test_one_that_stopped_polling_is_woken_after_all_and_once(m) -> None:
    m.polled()
    m.clock.advance(60)
    m.send()
    m.tick_after(LISTENING_FOR + 1)
    assert len(m.pings) == 1
    m.tick_after(LISTENING_FOR + 1)
    assert len(m.pings) == 1


def test_one_that_read_it_meanwhile_is_not_woken(m) -> None:
    m.polled()
    m.clock.advance(60)
    sent = m.send()
    with as_assistant(READER):
        m.box.mark_read(OWNER_EMAIL, [sent["msg_id"]])
    m.tick_after(LISTENING_FOR + 1)
    assert m.pings == []


def test_a_webhook_still_being_tried_holds_the_wake_up_back(m) -> None:
    """The post takes longer than the sender waits, and then fails."""
    from botrbac_server.events import webhooks

    m.subscribe(grant=READER.grant_id)
    release = threading.Event()
    m.receiver.before = lambda: release.wait(5) and None
    m.receiver.status = 500
    before, webhooks.SEND_WAIT = webhooks.SEND_WAIT, 0.05
    try:
        assert m.send()["wake"]["status"] == "pending"
    finally:
        webhooks.SEND_WAIT = before
    release.set()
    m.receiver.before = None
    for _ in range(200):
        if m.subs()[0]["last_error"]:
            break
        time.sleep(0.01)
    assert m.pings == []
    m.tick_after(LISTENING_FOR + 1)
    # Whichever goes first of the retry and the wake-up, only one of them wakes it.
    assert len(m.pings) + len(m.receiver.got) <= 1
    m.tick_after(LISTENING_FOR + 1)
    assert len(m.pings) + len(m.receiver.got) == 1


def test_a_low_message_wakes_nobody_either_way(m) -> None:
    m.subscribe(grant=READER.grant_id)
    assert m.send(priority="low")["wake"]["status"] == "skipped"
    assert m.receiver.got == [] and m.pings == []


# ---- a step handed over in a plan is one happening too ----

TURN, OVER = "plan.your_turn", "plan.finished"


class Plans(Mail):
    def listen(self, *names: str) -> None:
        for name in names:
            self.events.log.note_listening(OWNER_EMAIL, app_tag(READER.grant_id), name)

    def hand(self, *steps: dict) -> dict:
        """The sender starts a plan whose first step is the reader's."""
        with as_assistant(SENDER):
            return self.box.start_plan(OWNER_EMAIL, "A plan", list(steps) or [{"title": "One"}])

    def heard(self, name: str, began: str = "") -> list[str]:
        """What a poll of the reader finds after the event `began`."""
        place = Place(began, self.clock())
        tag = app_tag(READER.grant_id)
        return [row.id for row in self.events.log.read(OWNER_EMAIL, name, tag, place).events]

    def unread(self) -> list[str]:
        with as_assistant(READER):
            inbox = self.box.list_inbox(OWNER_EMAIL, unread_only=True)
        return [row["msg_id"] for row in inbox["messages"]]


@pytest.fixture
def p() -> Plans:
    return Plans()


def test_a_step_reaches_a_web_address_as_the_plans_event_only(p) -> None:
    for name in (MAIL, TURN):
        p.subscribe(name=name, grant=READER.grant_id)
    readable = []

    def read() -> None:
        with as_assistant(READER):
            readable.append(p.box.list_plans(OWNER_EMAIL)["plans"][0]["plan_id"])

    p.receiver.before = read
    plan = p.hand()
    # One post, about a plan that can be read by then, no wake-up, and the mail is there.
    assert p.receiver.ids() == [plan["plan_id"]] == readable and p.pings == []
    assert p.receiver.got[0]["name"] == TURN and plan["wake"]["status"] == "sent"
    assert p.unread() == [plan["msg_id"]]
    p.tick_after(LISTENING_FOR + 1)
    assert len(p.receiver.got) == 1 and p.pings == [] and p.heard(MAIL) == []


def test_a_step_reaches_one_that_polls_as_one_event(p) -> None:
    p.listen(MAIL, TURN)
    plan = p.hand()
    assert p.heard(TURN) == [plan["plan_id"]] and p.heard(MAIL) == [] and p.pings == []
    assert plan["wake"]["status"] == "listening" and p.unread() == [plan["msg_id"]]
    p.clock.advance(100)
    p.listen(TURN)
    p.tick_after(LISTENING_FOR)
    assert p.pings == []


def test_one_that_polled_for_its_turn_and_stopped_is_woken_once(p) -> None:
    p.listen(TURN)
    p.hand()
    p.clock.advance(100)
    p.listen(MAIL)  # not what it would have heard of it by
    for _ in range(2):
        p.tick_after(LISTENING_FOR + 1)
    assert len(p.pings) == 1


def test_one_that_listens_for_mail_only_hears_of_a_step_as_mail(p) -> None:
    p.subscribe(grant=READER.grant_id)
    plan = p.hand()
    assert p.receiver.ids() == [plan["msg_id"]] and p.pings == []
    assert p.heard(TURN) == []


def test_one_that_polls_for_mail_only_hears_of_a_step_as_mail(p) -> None:
    p.listen(MAIL)
    plan = p.hand()
    assert p.heard(MAIL) == [plan["msg_id"]] and p.heard(TURN) == [] and p.pings == []


def test_one_that_listens_for_nothing_gets_the_wake_up_for_a_step(p) -> None:
    assert p.hand()["wake"]["status"] == "sent"
    assert len(p.pings) == 1 and p.receiver.got == []


def test_a_plans_event_that_failed_leaves_it_to_the_wake_up(p) -> None:
    p.subscribe(name=TURN, grant=READER.grant_id)
    p.receiver.status = 500
    assert p.hand()["wake"]["status"] == "sent" and len(p.pings) == 1
    p.receiver.status = 200
    p.tick_after(LISTENING_FOR + 1)
    assert p.receiver.got == [] and len(p.pings) == 1


@pytest.mark.parametrize("names", [(MAIL,), (TURN,), (TURN, MAIL)])
def test_one_that_comes_back_later_finds_a_step_once_where_it_listened(p, names) -> None:
    """Its places from before are still good, whichever events they are for."""
    p.listen(*names)
    p.clock.advance(3600)
    plan = p.hand()
    found = [ident for name in names for ident in p.heard(name)]
    assert found == [plan["plan_id"] if TURN in names else plan["msg_id"]]


def test_one_whose_web_address_ran_out_finds_a_step_where_it_listened(p) -> None:
    p.subscribe(grant=READER.grant_id, ttl=60)
    p.clock.advance(3600)
    plan = p.hand()
    assert p.heard(MAIL) == [plan["msg_id"]] and p.heard(TURN) == []


def test_one_that_may_no_longer_read_plans_hears_of_a_step_as_mail(p) -> None:
    for name in (MAIL, TURN):
        p.subscribe(name=name, grant=READER.grant_id)
    p.tools.discard("get_plan")
    plan = p.hand()
    assert p.receiver.ids() == [plan["msg_id"]] and p.pings == []


def test_two_steps_handed_over_together_are_one_event(p) -> None:
    p.subscribe(name=TURN, grant=READER.grant_id)
    p.hand({"title": "One"}, {"title": "Two", "after": []})
    assert len(p.receiver.got) == 1


def test_a_finished_plan_is_told_once(p) -> None:
    for name in (MAIL, OVER):
        p.subscribe(name=name, grant=READER.grant_id)
    plan = p.hand({"title": "One", "owner": "me"})["plan_id"]
    p.receiver.got.clear()
    with as_assistant(SENDER):
        p.box.update_step(OWNER_EMAIL, plan, 1, "done", result="ok")
    assert [body["name"] for body in p.receiver.got] == [OVER] and p.pings == []


def test_who_polls_for_what_leaves_out_web_addresses_and_held_wake_ups(p) -> None:
    p.subscribe(name=TURN, grant=READER.grant_id)
    p.listen(MAIL)
    p.send()
    tag = app_tag(READER.grant_id)
    assert p.events.log.heard_from(OWNER_EMAIL) == [(tag, MAIL, p.clock())]

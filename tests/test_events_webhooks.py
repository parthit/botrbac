"""Event webhooks (events/webhooks.py): which addresses may be used, what is sent, and when
nothing is."""

import base64
import json
import threading
from dataclasses import replace

import pytest

from botrbac_server.audit import app_tag
from botrbac_server.auth import Principal, current_principal
from botrbac_server.config import Role
from botrbac_server.events import EVERYONE
from botrbac_server.events.feature import Events
from botrbac_server.events.log import KEEP, Place
from botrbac_server.events.webhooks import (
    BOTH_SECRETS_FOR,
    DENIED_FOR,
    MAX_PER_APP,
    MAX_TTL,
    RETRY_AFTER,
    SUBS_KEY,
    SubscribeError,
)
from botrbac_server.hours import Hours
from botrbac_server.store import (
    MemoryStore,
    PrefixedStore,
    SignedStore,
    TenantDirectory,
)
from tests.conftest import ENCRYPTION_KEY, EVE, OWNER_EMAIL, FakeClock
from tests.event_receiver import HOST, NEW_SECRET, SECRET, URL, Receiver, signed_with
from tests.test_events_log import _stores
from tests.test_store_backends import b, pg_store, redis_store  # noqa: F401

GRANT, OTHER = "grant-grok", "grant-claude"
MAIL = "mail.received"


class World:
    """One server's events, on made-up apps."""

    def __init__(self, store=None, clock=None, receiver=None) -> None:
        self.clock = clock or FakeClock()
        if clock is None:
            self.clock.now = 1_800_000_000.0
        self.store = store if store is not None else MemoryStore(clock=self.clock)
        self.signed = SignedStore(PrefixedStore(self.store), b"k" * 32, require=True)
        directory = TenantDirectory(self.signed, OWNER_EMAIL, ENCRYPTION_KEY)
        self.apps = {g: self.app(g) for g in (GRANT, OTHER)}
        self.tools = {"get_thread", "check_access_request", "get_plan"}
        self.events = Events(
            self.signed,
            directory.store_for,
            known=lambda _email: True,
            key=ENCRYPTION_KEY,
            clock=self.clock,
        )
        self.events.offered = self.tools.__contains__
        self.receiver = receiver or Receiver()
        self.hooks = self.events.use_webhooks(
            ENCRYPTION_KEY, self.receiver.settings(), self.apps.get, "https://bot.example"
        )

    @staticmethod
    def app(grant: str, email: str = OWNER_EMAIL) -> Principal:
        return Principal(
            token_name="oauth:x",
            role=Role.EDITOR,
            email=email,
            grant_id=grant,
            client_name=f"App {grant}",
        )

    def subscribe(self, url: str = URL, name: str = MAIL, grant: str = GRANT, **how) -> dict:
        secret = how.pop("secret", SECRET)
        return self.hooks.subscribe(self.apps[grant], name, url, secret, **how)

    def refused(self, **how) -> SubscribeError:
        with pytest.raises(SubscribeError) as refused:
            self.subscribe(**how)
        return refused.value

    def mail(self, ident: str, to: str = GRANT) -> None:
        self.events.emit(OWNER_EMAIL, MAIL, ident, to=to, once=ident)

    def subs(self) -> list[dict]:
        return self.hooks.subscriptions(OWNER_EMAIL)


@pytest.fixture
def w() -> World:
    return World()


# ---- what is sent ----


def test_an_event_is_posted_signed_with_ids_only(w) -> None:
    out = w.subscribe()
    assert out["truncated"] is False and out["id"].startswith("sub_")
    assert "deliveryStatus" not in out
    w.mail("msg_1")
    [body] = w.receiver.got
    assert set(body) == {"eventId", "name", "timestamp", "data", "cursor"}
    assert body["data"] == {"type": MAIL, "id": "msg_1", "at": body["timestamp"]}
    sent = w.receiver.sent[-1]
    assert sent["x-mcp-subscription-id"] == out["id"]
    assert sent["webhook-timestamp"] == str(int(w.clock()))
    assert sent["webhook-id"].startswith("msg_") and body["eventId"] not in sent["webhook-id"]
    # The cursor in it is the place after that event.
    tag = app_tag(GRANT)
    place = w.events.log.place(OWNER_EMAIL, tag, MAIL, "{}", body["cursor"])
    assert w.events.log.read(OWNER_EMAIL, MAIL, tag, place).events == []


def test_only_this_assistants_events_are_posted(w) -> None:
    w.subscribe()
    w.mail("theirs", to=OTHER)
    w.events.emit(OWNER_EMAIL, "plan.finished", "pln_1", to=GRANT, once="p")
    w.events.emit(EVE, MAIL, "eves", to=GRANT, once="e")
    assert w.receiver.got == []
    w.mail("everyones", to=EVERYONE)
    assert w.receiver.ids() == ["everyones"]


def test_the_secret_is_sealed_and_a_record_changed_in_the_store_sends_nothing(w) -> None:
    sub = w.subscribe()["id"]
    raw = w.store.hget(f"sdm:{SUBS_KEY}", sub)
    assert SECRET not in raw and SECRET.removeprefix("whsec_") not in raw
    moved = raw.replace(URL, "https://evil.example/hook")
    w.store.hset(f"sdm:{SUBS_KEY}", sub, moved)
    w.mail("msg_1")
    assert w.receiver.got == [] and w.subs() == []


def test_a_secret_opens_only_for_its_own_address(w) -> None:
    """Also for someone who could sign a record."""
    sub = w.subscribe()["id"]
    record = json.loads(w.signed.hget(SUBS_KEY, sub))
    w.signed.hset(SUBS_KEY, sub, json.dumps({**record, "url": "https://evil.example/hook"}))
    before = len(w.receiver.sent)
    w.mail("msg_1")
    assert len(w.receiver.sent) == before


# ---- where it may go ----


@pytest.mark.parametrize(
    "url",
    [
        "http://hooks.example.com/x",
        "https://hooks.example.com:8443/x",
        "https://user:pw@hooks.example.com/x",
        "https://hooks.example.com/x?key=1",
        "https://hooks.example.com/x#part",
        "https://93.184.216.34/x",
        "https://127.0.0.1/x",
        "https://[::1]/x",
        "https://169.254.169.254/latest/meta-data",
        "https://hooks.example.com:port/x",
        "https:///x",
        " https://hooks.example.com/x",
        "https://hooks.example.com/a b",
        "https://hooks.example.com/a\r\nX-Evil: 1",
        "https://hooks.example.com/" + "a" * 2100,
        "ftp://hooks.example.com/x",
        "https://localhost/x",
        "https://hooks_example.com/x",
        "",
    ],
)
def test_an_address_that_is_not_plain_https_is_refused_unasked(w, url) -> None:
    assert w.refused(url=url).why == "address"
    assert w.receiver.sent == [] and w.subs() == []


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "172.16.0.9",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",  # noqa: S104 - an address that is refused
        "::1",
        "fe80::1",
        "fc00::1",
        "::ffff:10.0.0.1",
        "64:ff9b::a00:1",
    ],
)
def test_a_name_that_leads_inside_is_refused_unasked(w, address) -> None:
    w.receiver.address = address
    assert w.refused().why == "address"
    # One address inside among public ones is enough.
    w.hooks.wake = replace(w.hooks.wake, lookup=lambda _host: ["93.184.216.34", address])
    assert w.refused().why == "address"
    assert w.receiver.sent == []


def test_a_name_that_leads_inside_later_gets_nothing(w) -> None:
    w.subscribe()
    before = len(w.receiver.sent)
    w.receiver.address = "169.254.169.254"
    w.mail("msg_1")
    assert len(w.receiver.sent) == before
    [sub] = w.subs()
    # It says no more than an address that does not answer.
    assert sub["last_error"] == "connection_refused" and not sub["working"]


def test_a_redirect_is_a_failure_and_not_followed(w) -> None:
    w.subscribe()
    w.receiver.status = 302
    before = len(w.receiver.sent)
    w.mail("msg_1")
    assert len(w.receiver.sent) == before + 1
    assert w.subs()[0]["last_error"] == "http_4xx"


def test_an_address_that_does_not_want_it_is_refused(w) -> None:
    w.receiver.echo = False
    refused = w.refused()
    assert (refused.why, refused.reason) == ("unreachable", "challenge_failed")
    for error, reason in (
        (TimeoutError(), "timeout"),
        (ConnectionRefusedError(), "connection_refused"),
    ):
        w.receiver.fail = error
        assert w.refused().reason == reason
    assert w.subs() == []


def test_the_check_is_made_once_for_an_address(w) -> None:
    w.subscribe()
    w.subscribe()
    w.subscribe(name="plan.finished")
    assert w.receiver.checks == 1
    w.subscribe(grant=OTHER)  # another assistant's yes is not this one's
    assert w.receiver.checks == 2


@pytest.mark.parametrize(
    "secret",
    ["", "hunter2", "whsec_", "whsec_!!!", "whsec_" + base64.b64encode(b"x" * 23).decode()]
    + ["whsec_" + base64.b64encode(b"x" * 65).decode(), SECRET.removeprefix("whsec_")],
)
def test_a_weak_secret_is_refused(w, secret) -> None:
    assert w.refused(secret=secret).why == "secret"
    assert w.receiver.sent == []


# ---- the person decides which hosts ----


def test_a_host_on_the_servers_list_is_used_at_once_and_a_second_one_waits(w) -> None:
    w.hooks.wake = w.receiver.settings(HOST, "second.example")
    w.subscribe()
    [note] = w.hooks.host_notes(OWNER_EMAIL)
    assert note["host"] == HOST and note["grant"] == GRANT
    refused = w.refused(url="https://second.example/x")
    assert refused.why == "host" and "/activity?tab=mailbox#wake-asks" in refused.text
    [ask] = w.hooks.host_asks(OWNER_EMAIL)
    assert ask["host"] == "second.example"
    # Ending the first one does not make the second the first.
    assert w.hooks.end(OWNER_EMAIL, w.subs()[0]["id"])
    assert w.refused(url="https://second.example/x").why == "host"
    # Nor does one assistant's host count for another.
    w.subscribe(url="https://second.example/x", grant=OTHER)


def test_any_other_host_waits_for_the_person_and_nothing_is_sent_to_it(w) -> None:
    w.hooks.wake = w.receiver.settings("api2.cursor.sh")
    # Its name is not even looked up: that would already tell someone something.
    looked_up: list[str] = []
    look = w.hooks.wake.lookup
    w.hooks.wake = replace(w.hooks.wake, lookup=lambda host: looked_up.append(host) or look(host))
    assert w.refused().why == "host"
    assert w.receiver.sent == [] and w.hooks.host_notes(OWNER_EMAIL) == [] == looked_up
    [ask] = w.hooks.host_asks(OWNER_EMAIL)
    assert w.refused().why == "host"
    assert w.hooks.host_asks(OWNER_EMAIL) == [ask]  # asking again is the same question
    assert w.hooks.decide_host(OWNER_EMAIL, GRANT, "made-up", True) is False
    assert w.hooks.decide_host(OWNER_EMAIL, OTHER, ask["id"], True) is False
    assert w.hooks.decide_host(EVE, GRANT, ask["id"], True) is False
    assert w.refused().why == "host"
    assert w.hooks.decide_host(OWNER_EMAIL, GRANT, ask["id"], True) is True
    assert w.hooks.host_asks(OWNER_EMAIL) == []
    w.subscribe()
    w.mail("msg_1")
    assert w.receiver.ids() == ["msg_1"]


def test_a_newer_question_is_not_answered_by_an_older_page(w) -> None:
    w.hooks.wake = w.receiver.settings("api2.cursor.sh")
    w.refused()
    [old] = w.hooks.host_asks(OWNER_EMAIL)
    w.refused(url="https://evil.example/x")
    assert w.hooks.decide_host(OWNER_EMAIL, GRANT, old["id"], True) is False
    assert w.refused(url="https://evil.example/x").why == "host"


def test_no_stays_no_for_a_day(w) -> None:
    w.hooks.wake = w.receiver.settings("api2.cursor.sh")
    w.refused()
    [ask] = w.hooks.host_asks(OWNER_EMAIL)
    assert w.hooks.decide_host(OWNER_EMAIL, GRANT, ask["id"], False)
    assert "said no" in w.refused().text and w.hooks.host_asks(OWNER_EMAIL) == []
    w.clock.advance(DENIED_FOR + 1)
    assert "must allow" in w.refused().text and len(w.hooks.host_asks(OWNER_EMAIL)) == 1


def test_an_assistant_cannot_answer_or_end_for_the_person(w) -> None:
    sub = w.subscribe()["id"]
    token = current_principal.set(w.apps[GRANT])
    try:
        with pytest.raises(PermissionError):
            w.hooks.decide_host(OWNER_EMAIL, GRANT, "x", True)
        with pytest.raises(PermissionError):
            w.hooks.end(OWNER_EMAIL, sub)
    finally:
        current_principal.reset(token)
    assert len(w.subs()) == 1


# ---- when it stops ----


def test_nothing_is_sent_once_the_access_is_gone(w) -> None:
    for lose in (
        lambda: w.apps.pop(GRANT),
        lambda: w.apps.update({GRANT: replace(w.app(GRANT), tools_off=frozenset({"get_thread"}))}),
        lambda: w.apps.update({GRANT: w.app(GRANT, EVE)}),
        lambda: w.tools.discard("get_thread"),
    ):
        w.apps[GRANT] = w.app(GRANT)
        w.tools.add("get_thread")
        w.subscribe()
        before = len(w.receiver.sent)
        lose()
        w.mail(f"msg_{before}")
        assert len(w.receiver.sent) == before
        assert w.subs() == []


def test_outside_its_hours_nothing_is_sent_and_nothing_is_lost(w) -> None:
    w.subscribe()
    closed = Hours(unreadable=True)
    w.apps[GRANT] = replace(w.app(GRANT), hours=closed)
    before = len(w.receiver.sent)
    w.mail("msg_1")
    assert len(w.receiver.sent) == before and len(w.subs()) == 1
    w.apps[GRANT] = w.app(GRANT)
    w.events.runner.tick()
    assert w.receiver.ids() == ["msg_1"]


def test_it_ends_when_it_is_not_asked_for_again(w) -> None:
    out = w.subscribe(ttl=3600)
    assert out["refreshBefore"] == "2027-01-15T09:00:00Z"
    w.clock.advance(3601)
    before = len(w.receiver.sent)
    w.mail("msg_1")
    assert len(w.receiver.sent) == before and w.subs() == []
    w.events.runner.tick()
    assert w.signed.hget(SUBS_KEY, out["id"]) is None
    assert w.signed.hgetall("events:people") == {}


def test_a_day_is_the_most_and_a_minute_the_least(w) -> None:
    assert w.subscribe()["refreshBefore"] == "2027-01-16T08:00:00Z"
    assert w.subscribe(ttl=10 * MAX_TTL)["refreshBefore"] == "2027-01-16T08:00:00Z"
    assert w.subscribe(ttl=0)["refreshBefore"] == "2027-01-15T08:01:00Z"


def test_ending_one_stops_it_and_only_its_owner_can(w) -> None:
    out = w.subscribe()
    assert w.hooks.unsubscribe(w.apps[OTHER], MAIL, URL, "{}") is False
    assert w.hooks.unsubscribe(w.app(GRANT, EVE), MAIL, URL, "{}") is False
    assert w.hooks.end(EVE, out["id"]) is False
    assert w.hooks.end(OWNER_EMAIL, f"hosts|{GRANT}") is False
    assert len(w.subs()) == 1
    assert w.hooks.unsubscribe(w.apps[GRANT], MAIL, URL, "{}") is True
    w.mail("msg_1")
    assert w.receiver.got == []


def test_disconnecting_an_app_takes_its_subscriptions_hosts_and_questions(w) -> None:
    w.subscribe()
    w.refused(url="https://second.example/x")
    w.subscribe(grant=OTHER)
    w.events.forget_app(OWNER_EMAIL, GRANT)
    assert [sub["grant"] for sub in w.subs()] == [OTHER]
    assert w.hooks.host_asks(OWNER_EMAIL) == []
    assert not any(GRANT in field for field in w.signed.hgetall(SUBS_KEY))


def test_there_is_a_most_for_each_assistant(w) -> None:
    for n in range(MAX_PER_APP):
        w.subscribe(url=f"https://{HOST}/{n}")
    assert w.refused().why == "full"
    w.subscribe(url=f"https://{HOST}/0")  # one it has may be asked for again
    w.subscribe(grant=OTHER)


# ---- when it fails ----


def test_a_failure_is_tried_again_later_with_the_same_message_id(w) -> None:
    w.subscribe()
    w.receiver.status = 503
    w.mail("msg_1")
    ids = {w.receiver.sent[-1]["webhook-id"]}
    before = len(w.receiver.sent)
    w.mail("msg_2")  # waits its turn: the address is not doing well
    w.events.runner.tick()
    assert len(w.receiver.sent) == before
    w.clock.advance(RETRY_AFTER[0] + 1)
    w.receiver.status = 200
    w.events.runner.tick()
    ids.add(w.receiver.sent[before]["webhook-id"])
    assert len(ids) == 1 and w.receiver.ids() == ["msg_1", "msg_2"]
    assert w.subs()[0]["working"] and w.subs()[0]["last_error"] is None


def test_after_five_failures_it_rests_until_asked_for_again(w) -> None:
    w.subscribe()
    w.receiver.status = 500
    w.mail("msg_1")
    for wait in RETRY_AFTER:
        w.clock.advance(wait + 1)
        w.events.runner.tick()
    tries = len(w.receiver.sent)
    assert tries == 1 + 5  # the check, and five tries
    w.clock.advance(7200)
    w.events.runner.tick()
    w.mail("msg_2")
    assert len(w.receiver.sent) == tries and w.subs()[0]["suspended"]
    w.receiver.status = 200
    status = w.subscribe()["deliveryStatus"]
    assert status["active"] is False and status["lastError"] == "http_5xx"
    assert status["failedSince"] == "2027-01-15T08:00:00Z" and status["lastDeliveryAt"] is None
    w.events.runner.tick()
    assert w.receiver.ids() == ["msg_1", "msg_2"]


@pytest.mark.parametrize("status", [410, 413])
def test_an_event_the_address_will_never_take_is_not_tried_again(w, status) -> None:
    w.subscribe()
    w.receiver.status = status
    w.mail("msg_1")
    w.receiver.status = 200
    w.mail("msg_2")
    assert w.receiver.ids() == ["msg_2"]


def test_a_crash_after_the_post_repeats_it_and_loses_nothing(w) -> None:
    w.subscribe()
    settle = w.hooks._settle
    w.hooks._settle = lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("the server died"))
    w.mail("msg_1")
    assert w.receiver.ids() == ["msg_1"]
    w.hooks._settle = settle
    w.mail("msg_2")
    assert w.receiver.ids() == ["msg_1"]  # still held by the server that died
    w.clock.advance(31)
    w.events.runner.tick()
    assert w.receiver.ids() == ["msg_1", "msg_1", "msg_2"]
    first, again = [r for r in w.receiver.sent if '"msg_1"' in r["body"]]
    assert first["webhook-id"] == again["webhook-id"]


def test_lost_events_are_said_to_be_lost(w) -> None:
    w.subscribe()
    w.receiver.status = 500
    w.mail("msg_1")
    for n in range(KEEP):
        w.mail(f"other{n}", to=OTHER)
    w.receiver.status = 200
    w.clock.advance(RETRY_AFTER[0] + 1)
    w.events.runner.tick()
    [gap] = w.receiver.got
    assert gap["type"] == "gap" and set(gap) == {"type", "cursor"}
    assert w.receiver.sent[-1]["webhook-id"].startswith("msg_gap_")
    w.mail("msg_2")
    assert w.receiver.ids() == ["msg_2"]


def test_a_quiet_assistant_keeps_its_place_in_a_busy_log(w) -> None:
    w.subscribe()
    for n in range(KEEP + 50):
        w.mail(f"other{n}", to=OTHER)
        if n % 300 == 0:
            w.events.runner.tick()
    w.mail("msg_1")
    assert w.receiver.got[-1].get("type") != "gap" and w.receiver.ids() == ["msg_1"]


# ---- asking again ----


def test_a_new_secret_signs_beside_the_old_one_for_a_while(w) -> None:
    w.subscribe()
    w.subscribe(secret=NEW_SECRET)
    w.mail("msg_1")
    sent = w.receiver.sent[-1]
    assert all(signed_with(s, sent, sent["body"]) for s in (SECRET, NEW_SECRET))
    w.clock.advance(BOTH_SECRETS_FOR + 1)
    w.receiver.secret = NEW_SECRET
    w.mail("msg_2")
    sent = w.receiver.sent[-1]
    assert signed_with(NEW_SECRET, sent, sent["body"])
    assert not signed_with(SECRET, sent, sent["body"])


def test_a_subscription_that_lapsed_starts_where_its_assistant_was(w) -> None:
    w.subscribe(ttl=60)
    w.mail("msg_1")
    cursor = w.receiver.got[0]["cursor"]
    w.clock.advance(61)
    w.mail("msg_2")
    place = w.events.log.place(OWNER_EMAIL, app_tag(GRANT), MAIL, "{}", cursor)
    out = w.subscribe(place=place)
    assert out["truncated"] is False
    w.events.runner.tick()
    assert w.receiver.ids() == ["msg_1", "msg_2"]
    # While it lives, the place it is asked for with changes nothing.
    w.subscribe(place=Place("", w.clock()))
    w.events.runner.tick()
    assert w.receiver.ids() == ["msg_1", "msg_2"]


def test_max_age_leaves_out_what_is_older_and_says_so(w) -> None:
    start = w.events.log.read(OWNER_EMAIL, MAIL, app_tag(GRANT), None)
    w.mail("old")
    w.clock.advance(600)
    w.mail("new")
    out = w.subscribe(place=Place(start.last, w.clock()), max_age=300)
    assert out["truncated"] is True
    w.events.runner.tick()
    assert w.receiver.ids() == ["new"]


# ---- several servers at once, on every store ----


def test_two_servers_send_an_event_once_and_all_of_them_in_order(b) -> None:  # noqa: F811
    receiver = Receiver()
    clock = FakeClock()
    clock.now = 1_800_000_000.0

    class Apart(PrefixedStore):
        """Each test's keys apart from the others', as `b.ns` does."""

    worlds = [World(Apart(s, b.ns), clock, receiver) for s in _stores(b, 3)]
    worlds[0].subscribe()
    together = threading.Barrier(3)
    slow = threading.Event()
    receiver.before = lambda: slow.wait(0.02) and None

    def go(world: World, n: int) -> None:
        together.wait()
        for i in range(4):
            world.mail(f"m{n}{i}")

    threads = [threading.Thread(target=go, args=(w, n)) for n, w in enumerate(worlds)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for world in worlds:
        world.events.runner.tick()
    assert sorted(receiver.ids()) == sorted(f"m{n}{i}" for n in range(3) for i in range(4))
    logged = worlds[0].events.log.read(OWNER_EMAIL, MAIL, app_tag(GRANT), Place("", clock()))
    assert receiver.ids() == [row.id for row in logged.events]

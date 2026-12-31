"""Red team: things that happen at the same moment, on the three stores. Each test here says
what must hold; see the report for the ones that did not."""

import json
import threading
import uuid

import psycopg
import pytest

from botrbac_server.auth import current_actor
from botrbac_server.events.log import EventLog, Place
from botrbac_server.store import PrefixedStore
from tests.conftest import EVE, OWNER_EMAIL
from tests.handoff_world import BESIDE, NOTES, Computer, World, cut, store  # noqa: F401
from tests.test_store_backends import DATABASE_URL, pg_store  # noqa: F401

ADA, HERS = "Ada Claude", "Eve Claude"


@pytest.fixture
def w(store, world, oauth) -> World:  # noqa: F811
    return World(world, store, oauth)


def _pairing(w: World, email: str, on: bool = True, **more) -> dict:
    token = current_actor.set(email)
    try:
        return w.book.free.set_pairing(email, w.link, on, **more)
    finally:
        current_actor.reset(token)


# ---- Run freely --------------------------------------------------------------------------


@pytest.mark.parametrize("off,other", [(OWNER_EMAIL, EVE), (EVE, OWNER_EMAIL)])
def test_one_side_cannot_turn_the_others_half_back_on(w: World, off: str, other: str) -> None:
    w.run_free()
    handoff_id = w.open()
    w.by(off, "set_free", handoff_id, False)
    assert w.by(off, "view", handoff_id)["mode"] == "ask"
    # Only the other person presses anything from here on.
    after = w.by(other, "set_free", handoff_id, True)
    assert after["mode"] == "ask", "the other side alone turned it on again"


def test_what_the_approval_page_says_about_running_freely_is_so(w: World) -> None:
    w.run_free()
    handoff_id = w.draft("read")
    w.by(OWNER_EMAIL, "change_draft", handoff_id, {"mode": "ask"})
    shown, _ = w.by(OWNER_EMAIL, "preview", handoff_id)
    w.send(handoff_id)
    w.accept(handoff_id)
    mode = w.by(OWNER_EMAIL, "view", handoff_id)["mode"]
    # handoff.html says "Between them: Ask me" where `wants_free` is false.
    assert shown["wants_free"] is (mode == "free"), f"it said Ask me, and runs {mode}"


def test_accept_by_itself_keeps_to_its_numbers_after_the_accept(w: World) -> None:
    _pairing(w, OWNER_EMAIL)
    numbers = {"reads": 5, "changes": 1, "hours": 1, "open": 1}
    _pairing(w, EVE, accept_with=w.eve.grants[HERS], limits=numbers)
    handoff_id = w.draft("read", limits={"reads": 5}, hours=1)
    w.send(handoff_id)
    assert w.state(handoff_id) == "accepted"
    # The sender alone, a moment later. An offer like this would have waited for Eve.
    w.by(OWNER_EMAIL, "extend", handoff_id, hours=700)
    w.by(OWNER_EMAIL, "add_items", handoff_id, [{"id": BESIDE, "may": "edit"}])
    record = w.book.book.get(handoff_id)
    hours = (record["ends_at"] - w.book.clock()) / 3600
    assert hours <= 1 and all(i["may"] == "read" for i in record["items"]), hours


# ---- the limit that was approved ---------------------------------------------------------


def test_the_limit_that_counts_is_the_one_approved(w: World, monkeypatch) -> None:
    handoff_id = w.draft("read", limits={"reads": 20})
    _, digest = w.by(OWNER_EMAIL, "preview", handoff_id)
    change = w.book.book.change

    def and_changed(record_id, edit):
        # The other tab saves the draft, just before the approval is written.
        monkeypatch.setattr(w.book.book, "change", change)
        w.by(OWNER_EMAIL, "change_draft", handoff_id, {"limits": {"reads": 1}})
        return change(record_id, edit)

    monkeypatch.setattr(w.book.book, "change", and_changed)
    assert w.no(OWNER_EMAIL, "approve", handoff_id, digest) == "changed"
    w.send(handoff_id)  # read again, with 1 read on the page
    w.accept(handoff_id)
    assert w.by(EVE, "view", handoff_id)["limits_text"].startswith("1 read,")
    w.eve.call(HERS, "read_handoff_file", handoff_id=handoff_id, file_id=NOTES)
    again = w.eve.raw(HERS, "read_handoff_file", handoff_id=handoff_id, file_id=NOTES)
    assert again["isError"], "a second read, where one was approved"


# ---- the last piece twice at once --------------------------------------------------------


def test_the_last_piece_twice_at_once_keeps_the_place_taken(w: World, monkeypatch) -> None:
    ada, eve = Computer(w, w.ada, "ada-pc"), Computer(w, w.eve, "eve-pc")
    _pairing(w, OWNER_EMAIL, send_without_asking=True)
    numbers = {"reads": 1, "changes": 1, "hours": 100, "open": 2}
    _pairing(w, EVE, accept_with=eve.id, limits=numbers)

    def create(twice: bool) -> str:
        body, text = ada.fields(EVE)
        handoff_id = str(ada.ask("create", **body)["id"])
        (piece,) = cut(text)
        part = {"id": handoff_id, "turn": 1, "direction": "out", "seq": 1, "data": piece}
        if not twice:
            ada.ask("part", **part)
            return handoff_id
        # Both requests have passed the check of the draft before either sends it.
        gate, whole = threading.Barrier(2), w.book.code._whole
        monkeypatch.setattr(w.book.code, "_whole", lambda r: (gate.wait(10), whole(r))[1])
        both = [threading.Thread(target=ada.send, args=("part",), kwargs=part) for _ in "ab"]
        for one in both:
            one.start()
        for one in both:
            one.join()
        monkeypatch.setattr(w.book.code, "_whole", whole)
        return handoff_id

    made = [create(twice=True), create(twice=False), create(twice=False)]
    states = [w.state(one) for one in made]
    assert states == ["accepted", "accepted", "offered"], "three are open where Eve allows two"


# ---- events ------------------------------------------------------------------------------


@pytest.mark.skipif(not DATABASE_URL, reason="needs Postgres")
def test_an_event_saved_a_moment_late_is_still_heard(pg_store) -> None:  # noqa: F811
    """Postgres numbers a row before it is there for others to see, so rows can become
    visible out of order. A listener that polls in between must still get both."""
    space = f"t{uuid.uuid4().hex[:12]}:"
    log = EventLog(lambda _email: PrefixedStore(pg_store, prefix=space), "k" * 44)
    who, name = "a@example.com", "mail.received"
    log.add(who, name, "msg_0", tag="*", once="0")
    start = log.read(who, name, "x", None)
    with psycopg.connect(DATABASE_URL) as slow:
        # The insert that `emit` makes, by a server that is a moment slower to finish.
        row = json.dumps(["e" * 32, name, "msg_late", "*", log.clock(), ""])
        slow.execute(
            "INSERT INTO sdm_list (key, value) VALUES (%s, %s)", (f"{space}events:log", row)
        )
        log.add(who, name, "msg_1", tag="*", once="1")
        one = log.read(who, name, "x", Place(start.last, log.clock()))
        slow.commit()
    two = log.read(who, name, "x", Place(one.last, log.clock()))
    heard = {r.id for r in [*one.events, *two.events]}
    assert two.truncated or heard == {"msg_1", "msg_late"}, heard

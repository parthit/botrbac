"""Red team: the tries to send a result back, and work that the sender's agent sends back by
itself, each against something at the same moment."""

import secrets
from functools import partial
from typing import Any

import pytest

from botrbac_cli.handoffs import bundle
from botrbac_server.handoffs.code import MAX_TRIES
from tests.conftest import EVE, OWNER_EMAIL
from tests.handoff_world import PATCH, Computer, World, store  # noqa: F401
from tests.test_handoff_code import _kept, _working
from tests.test_red_last import ANY, _together
from tests.test_store_backends import pg_store  # noqa: F401 (fixture)

TIMES = 4


@pytest.fixture
def w(store, world, oauth) -> World:  # noqa: F811
    made = World(world, store, oauth)
    made.laptop = Computer(made, made.ada, "laptop")
    made.eves = Computer(made, made.eve, "eves")
    return made


class Try:
    """One try of a computer to send a result back, in three pieces."""

    def __init__(self, pc: Any, handoff_id: str, note: str, turn: int = 1) -> None:
        self.pc, self.id, self.note, self.turn = pc, handoff_id, note, turn
        self.name = secrets.token_hex(16)
        self.back = bundle.Bundle(
            "a" * 40, "c" * 40, PATCH, title="Fix add", notes=note, over="b" * 40,
            claimed=("src/add.py",),
        )  # fmt: skip
        text = bundle.dump(self.back)
        third = len(text) // 3
        self.size = len(text)
        self.pieces = [text[:third], text[third : 2 * third], text[2 * third :]]

    def part(self, seq: int) -> Any:
        return self.pc.send(
            "part", id=self.id, turn=self.turn, direction="back", seq=seq,
            data=self.pieces[seq - 1], upload=self.name,
        )  # fmt: skip

    def done(self) -> Any:
        return self.pc.send(
            "return", id=self.id, turn=self.turn, parts=3, size=self.size, summary=self.note,
            claimed=["src/add.py"], patch_sha256=self.back.patch_sha256, upload=self.name,
        )  # fmt: skip

    def all(self) -> int:
        for seq in (1, 2, 3):
            r = self.part(seq)
            if r.status_code != 200:
                return int(r.status_code)
        return int(self.done().status_code)


def _whole(w: Any, handoff_id: str, turn: int = 1) -> str:
    """What the sender's computer gets."""
    ask = {"id": handoff_id, "turn": turn, "direction": "back"}
    text = "".join(w.laptop.ask("get_part", **ask, seq=n)["data"] for n in (1, 2, 3))
    return str(bundle.load(text, back=True).notes)


def _freely(w: Any, handoff_id: str) -> None:
    for email in (OWNER_EMAIL, EVE):
        w.by(email, "set_free", handoff_id, True, **ANY)


# ---- tries -------------------------------------------------------------------------------


def test_tries_at_once_are_never_mixed(w) -> None:
    for _ in range(TIMES):
        handoff_id = _working(w)
        _freely(w, handoff_id)
        tries = [Try(w.eves, handoff_id, f"Try {n}") for n in range(3)]
        out = _together(*(one.all for one in tries))
        assert all(isinstance(code, int) for code in out), out
        assert out.count(200) <= 1, out
        if 200 not in out:  # each stopped another: the next one goes
            tries.append(Try(w.eves, handoff_id, "Try 9"))
            assert tries[-1].all() == 200
            out.append(200)
        won = tries[out.index(200)]
        record = w.book._current(handoff_id)
        assert record["state"] == "returned" and record["result"]["summary"] == won.note
        assert _whole(w, handoff_id) == won.note
        # Nothing of the others is left.
        assert sorted(_kept(w, handoff_id)) == sorted(
            ["1.out.1", *(f"1.back.{n}.{won.name}" for n in (1, 2, 3))]
        )
        for one in tries:
            assert one.part(1).status_code == 409 and one.done().status_code == 409
        w.by(OWNER_EMAIL, "stop", handoff_id)
        assert _kept(w, handoff_id) == []


def test_a_try_replaced_in_the_middle_of_the_last_word(w, monkeypatch) -> None:
    handoff_id = _working(w)
    _freely(w, handoff_id)
    one, two = Try(w.eves, handoff_id, "The first"), Try(w.eves, handoff_id, "The second")
    for seq in (1, 2, 3):
        assert one.part(seq).status_code == 200
    returned, came = w.book._returned, []

    def late(*args: Any, **more: Any) -> Any:
        monkeypatch.setattr(w.book, "_returned", returned)
        came.extend(two.part(seq).status_code for seq in (1, 2))
        return returned(*args, **more)

    monkeypatch.setattr(w.book, "_returned", late)
    assert one.done().status_code == 409 and came == [200, 200]
    assert w.state(handoff_id) in ("accepted", "working")
    assert two.done().status_code == 400  # one piece is missing
    assert two.part(3).status_code == 200 and two.done().status_code == 200
    assert _whole(w, handoff_id) == "The second"


def test_a_late_piece_of_an_older_try(w) -> None:
    handoff_id = _working(w)
    one, two = Try(w.eves, handoff_id, "The first"), Try(w.eves, handoff_id, "The second")
    assert one.part(1).status_code == two.part(1).status_code == 200
    for seq in (1, 2, 3):
        assert one.part(seq).status_code == 409
    assert _kept(w, handoff_id).count(f"1.back.1.{one.name}") == 0
    assert two.part(2).status_code == two.part(3).status_code == 200
    assert two.done().status_code == 200


def test_the_cap_and_another_computer(w) -> None:
    handoff_id = _working(w)
    beside = Computer(w, w.eve, "other of Eve")
    assert Try(beside, handoff_id, "Not mine").part(1).status_code == 404
    assert Try(w.laptop, handoff_id, "The sender").part(1).status_code == 404
    last = Try(w.eves, handoff_id, "Last")
    assert last.part(1).status_code == 200

    def many(found: dict[str, Any]) -> None:
        over = found["uploads"]["1.back"]["over"]
        over.extend(secrets.token_hex(16) for _ in range(MAX_TRIES - 1 - len(over)))

    w.book.book.change(handoff_id, many)
    two = [Try(w.eves, handoff_id, f"Try {n}") for n in range(2)]
    out = [r.status_code for r in _together(*(partial(one.part, 1) for one in two))]
    assert sorted(out) == [200, 429], out
    won = two[out.index(200)]  # the last one that fits still goes through
    assert won.part(2).status_code == won.part(3).status_code == won.done().status_code == 200


def test_tries_against_stop(w) -> None:
    for _ in range(TIMES):
        handoff_id = _working(w)
        _freely(w, handoff_id)
        tries = [Try(w.eves, handoff_id, f"Try {n}") for n in range(2)]
        _together(*(one.all for one in tries), partial(w.by, OWNER_EMAIL, "stop", handoff_id))
        assert w.state(handoff_id) == "cancelled" and _kept(w, handoff_id) == []


# ---- sent back by the sender's agent -----------------------------------------------------


def _returned(w: Any, **more: Any) -> str:
    handoff_id = _working(w, **more)
    _freely(w, handoff_id)
    assert Try(w.eves, handoff_id, "Done").all() == 200 and w.state(handoff_id) == "returned"
    return handoff_id


def _again(w: Any, handoff_id: str, turn: int = 1) -> Any:
    note = f"Once more {secrets.token_hex(4)}"
    return w.laptop.send("again", id=handoff_id, turn=turn, note=note)


@pytest.mark.parametrize("against", ["again", "stop", "off", "their off", "accept"])
def test_again_against(w, against: str) -> None:
    for _ in range(3):
        handoff_id = _returned(w)
        what = {
            "again": partial(_again, w, handoff_id),
            "stop": partial(w.by, OWNER_EMAIL, "stop", handoff_id),
            "off": partial(w.by, OWNER_EMAIL, "set_free", handoff_id, False),
            "their off": partial(w.by, EVE, "set_free", handoff_id, False),
            "accept": partial(w.by, OWNER_EMAIL, "close", handoff_id),
        }[against]
        _together(partial(_again, w, handoff_id), what)
        record = w.book._current(handoff_id)
        notes = [r for r in w.book.talks.shown(handoff_id, "to", after=0) if r["kind"] == "again"]
        assert record["turn"] == 1 + len(record["again"]) == 1 + len(notes) <= 2
        if against == "stop":
            assert record["state"] == "cancelled" and _kept(w, handoff_id) == []
        elif against == "accept":
            assert (record["state"] == "closed") is (record["turn"] == 1)
        elif against == "again":
            assert record["state"] == "working" and record["turn"] == 2
        elif record["turn"] == 1:  # it waits for Ada, and nothing went
            assert record["state"] == "returned"
        if against in ("off", "their off"):
            if record["state"] == "working":
                w.by(OWNER_EMAIL, "stop", handoff_id)
                continue
            assert _again(w, handoff_id).status_code == 200
            assert w.book._current(handoff_id)["turn"] == 1
        if record["state"] not in ("closed", "cancelled"):
            w.by(OWNER_EMAIL, "stop", handoff_id)


def test_nothing_goes_back_while_it_is_paused(w, monkeypatch) -> None:
    handoff_id = _returned(w)
    send_back = w.book._send_back

    def late(*args: Any) -> Any:
        w.book.book.change(handoff_id, lambda r: r.update(paused="loop"))
        return send_back(*args)

    monkeypatch.setattr(w.book, "_send_back", late)
    assert _again(w, handoff_id).status_code >= 400
    monkeypatch.setattr(w.book, "_send_back", send_back)
    assert _again(w, handoff_id).status_code >= 400
    assert w.state(handoff_id) == "returned" and w.book._current(handoff_id)["turn"] == 1
    w.by(OWNER_EMAIL, "allow_more", handoff_id)
    assert _again(w, handoff_id).status_code == 200
    assert w.state(handoff_id) == "working"


def test_a_note_about_one_result_does_not_send_back_the_next(w) -> None:
    """Slow on its way: another note went first, and the work came back anew meanwhile."""
    handoff_id = _returned(w)
    held: list[Any] = []
    page, post = w.laptop.who.page, w.laptop.who.page.post
    page.post = lambda *a, **k: held.append((a, k))
    w.laptop.send("again", id=handoff_id, turn=1, note="About the first result")
    page.post = post
    assert _again(w, handoff_id).status_code == 200
    assert Try(w.eves, handoff_id, "Better", turn=2).all() == 200
    args, more = held[0]
    post(*args, **more)
    assert w.state(handoff_id) == "returned", "a result that nobody read was sent back"

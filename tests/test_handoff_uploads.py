"""A result that is sent back more than once, because an earlier try broke off: the pieces of one
try are never mixed with those of another, and what was checked is what the other side gets."""

import secrets
from functools import partial
from typing import Any

import httpx
import pytest

from botrbac_cli.handoffs import bundle, carry
from tests.conftest import EVE, OWNER_EMAIL
from tests.handoff_world import PATCH, Computer, World, store  # noqa: F401
from tests.test_handoff_bundle import other, project  # noqa: F401 (fixtures)
from tests.test_handoff_code import _kept, _working
from tests.test_handoff_commands import desks, handed_over  # noqa: F401 (fixture)
from tests.test_handoff_keys import laptop, site, stranger  # noqa: F401 (fixtures)
from tests.test_red_last import _together
from tests.test_store_backends import pg_store  # noqa: F401 (fixture)


@pytest.fixture
def w(store, world, oauth) -> World:  # noqa: F811
    made = World(world, store, oauth)
    made.laptop = Computer(made, made.ada, "laptop")
    made.desk = Computer(made, made.ada, "desk")
    made.eves = Computer(made, made.eve, "eves")
    return made


class Try:
    """One try to send a result back, in `count` pieces."""

    def __init__(self, w: Any, handoff_id: str, notes: str, count: int = 3, turn: int = 1) -> None:
        self.pc, self.name = w.eves, secrets.token_hex(16)
        self.back = bundle.Bundle(
            "a" * 40, "c" * 40, PATCH, title="Fix add", notes=notes, over="b" * 40
        )
        self.text = bundle.dump(self.back)
        size = -(-len(self.text) // count)
        self.pieces = [self.text[n * size : (n + 1) * size] for n in range(count)]
        self.about = {"id": handoff_id, "turn": turn, "upload": self.name}

    def part(self, seq: int) -> Any:
        data = self.pieces[seq - 1]
        return self.pc.send("part", **self.about, direction="back", seq=seq, data=data)

    def done(self) -> Any:
        said = {"summary": self.back.notes, "patch_sha256": self.back.patch_sha256}
        size = {"parts": len(self.pieces), "size": len(self.text)}
        return self.pc.send("return", **self.about, **size, **said)

    def all(self) -> Any:
        for seq in range(1, len(self.pieces) + 1):
            r = self.part(seq)
            if r.status_code != 200:
                return r
        return self.done()


def _got(w: Any, handoff_id: str) -> str:
    """What the sender's computer puts together."""
    parts = w.laptop.ask("show", id=handoff_id)["result"]["parts"]
    ask = {"id": handoff_id, "turn": 1, "direction": "back"}
    return "".join(w.laptop.ask("get_part", **ask, seq=n)["data"] for n in range(1, parts + 1))


def test_a_later_try_replaces_all_of_the_one_before(w) -> None:
    handoff_id = _working(w)
    one, two = Try(w, handoff_id, "First", 4), Try(w, handoff_id, "Second", 2)
    assert [one.part(n).status_code for n in (1, 2, 3)] == [200] * 3
    assert two.part(2).status_code == 409  # only a first piece starts another try
    assert [two.part(n).status_code for n in (1, 2, 2)] == [200] * 3
    # The first one comes late with the rest, starts again, and says that it is done.
    assert [one.part(n).status_code for n in (4, 1)] == [409, 409]
    assert one.done().status_code == 409
    assert len(_kept(w, handoff_id)) == 3  # what was handed over, and the two pieces
    assert two.done().status_code == 200
    w.by(EVE, "release_result", handoff_id)
    assert _got(w, handoff_id) == two.text
    w.by(OWNER_EMAIL, "stop", handoff_id)
    assert _kept(w, handoff_id) == []


def test_two_tries_at_once_leave_one_whole_one(w) -> None:
    for _ in range(4):
        handoff_id = _working(w)
        tries = [Try(w, handoff_id, f"Try {n}" + "x" * 900 * n, n + 2) for n in range(3)]
        out = _together(*(one.all for one in tries))
        good = [one for one, r in zip(tries, out, strict=True) if r.status_code == 200]
        assert len(good) == 1, [r.text for r in out]
        w.by(EVE, "release_result", handoff_id)
        assert _got(w, handoff_id) == good[0].text
        assert w.book._current(handoff_id)["result"]["summary"] == good[0].back.notes
        assert len(_kept(w, handoff_id)) == 1 + len(good[0].pieces)
        w.by(OWNER_EMAIL, "stop", handoff_id)
        assert _kept(w, handoff_id) == []


def test_done_against_a_newer_first_piece(w) -> None:
    for _ in range(4):
        handoff_id = _working(w)
        one, two = Try(w, handoff_id, "First"), Try(w, handoff_id, "Second")
        for n in (1, 2, 3):
            one.part(n)
        said, came = _together(one.done, partial(two.part, 1))
        assert sorted([said.status_code == 200, came.status_code == 200]) == [False, True]
        if came.status_code == 200:
            assert two.part(2).status_code == two.part(3).status_code == 200
            assert two.done().status_code == 200
        w.by(EVE, "release_result", handoff_id)
        assert _got(w, handoff_id) == (two if came.status_code == 200 else one).text
        w.by(OWNER_EMAIL, "stop", handoff_id)


def test_once_it_is_done_nothing_replaces_it(w) -> None:
    handoff_id = _working(w)
    one, two = Try(w, handoff_id, "First"), Try(w, handoff_id, "Second")
    assert one.all().status_code == 200
    assert two.part(1).status_code == 409 and two.done().status_code == 409
    w.by(EVE, "release_result", handoff_id)
    assert _got(w, handoff_id) == one.text
    # The next turn begins with nothing of it.
    w.by(OWNER_EMAIL, "send_back", handoff_id, "Once more", 1)
    assert _kept(w, handoff_id) == ["1.out.1"]
    assert Try(w, handoff_id, "Again", turn=2).all().status_code == 200


def test_the_size_counts_for_each_try_and_tries_are_counted(w, monkeypatch) -> None:
    handoff_id = _working(w)
    one, two = Try(w, handoff_id, "First", 2), Try(w, handoff_id, "Second", 2)
    monkeypatch.setattr(bundle, "MAX_BYTES", len(one.text) + 10)
    assert one.part(1).status_code == one.part(2).status_code == 200
    two.pieces[1] += "x" * 40
    assert two.part(1).status_code == 200  # the first one's pieces are not counted any more
    assert two.part(2).status_code == 400
    monkeypatch.setattr("botrbac_server.handoffs.code.MAX_TRIES", 1)
    assert Try(w, handoff_id, "Third").part(1).status_code == 429


def test_a_name_is_for_what_goes_back_and_looks_like_one(w) -> None:
    handoff_id = _working(w)
    part = {"id": handoff_id, "turn": 1, "direction": "back", "seq": 1, "data": "x"}
    for bad in ("x", "../1", "A" * 32, None, 5, ["a" * 32]):
        assert w.eves.no("part", **part, upload=bad) == "invalid_input"
    body, text = w.laptop.fields(EVE)
    new = w.laptop.ask("create", **body)["id"]
    out = {"id": new, "turn": 1, "direction": "out", "seq": 1, "data": text}
    assert w.laptop.no("part", **out, upload="a" * 32) == "invalid_input"
    assert w.desk.no("part", **{**part, "upload": "a" * 32}) == "not_found"


def test_a_first_sending_that_broke_off_can_be_made_again(desks, monkeypatch) -> None:  # noqa: F811
    """Each try writes a draft of its own, so there is nothing to replace."""
    web, ann, eve = desks
    real = carry.Api.handoff

    def cut(self: Any, action: str, **body: Any) -> Any:
        if action == "part":
            raise httpx.ConnectError("the line dropped")
        return real(self, action, **body)

    monkeypatch.setattr(carry.Api, "handoff", cut)
    assert ann("create", "--to", EVE, "--yes", "--to-computer", eve.id)[0] == 1
    monkeypatch.setattr(carry.Api, "handoff", real)
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    assert web.record(handoff_id)["bundle"]["ready"] is True

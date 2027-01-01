"""Red team, after the last round: the names of runs, work that goes back from the sandbox, and
the clean-up that walks the records, each against something at the same moment."""

import json
import os
import secrets
import threading
from functools import partial
from typing import Any

import httpx
import pytest

from botrbac_cli.handoffs import giveback
from botrbac_server.handoffs.records import NOT_ISOLATED
from tests.conftest import EVE, OWNER_EMAIL
from tests.handoff_world import Computer, World, store  # noqa: F401
from tests.test_handoff_bundle import other, project  # noqa: F401 (fixtures)
from tests.test_handoff_code import FULL, _isolated_there, _kept
from tests.test_handoff_commands import desks, handed_over, worked_on  # noqa: F401 (fixture)
from tests.test_handoff_inside import Inside, run  # noqa: F401 (fixture)
from tests.test_handoff_keys import laptop, site, stranger  # noqa: F401 (fixtures)
from tests.test_red_last import _together
from tests.test_store_backends import pg_store  # noqa: F401 (fixture)

TIMES = 5


@pytest.fixture
def w(store, world, oauth) -> World:  # noqa: F811
    made = World(world, store, oauth)
    made.laptop = Computer(made, made.ada, "laptop")
    made.eves = Computer(made, made.eve, "eves")
    return made


def _new() -> str:
    return secrets.token_hex(16)


def _report(w: Any, handoff_id: str, name: str, inside: bool = True, **more: Any) -> Any:
    return w.eves.send("where", id=handoff_id, isolated=inside, checks=FULL, run=name, **more)


def _said(w: Any, handoff_id: str, name: str) -> str:
    text = f"Hello {secrets.token_hex(4)}"
    more = {"run": name} if name else {}
    r = w.eves.send("message", id=handoff_id, kind="message", text=text, **more)
    return str(r.json().get("said") or r.json()["error"])


# ---- names of runs -----------------------------------------------------------------------


def test_a_report_sent_again_is_refused(w) -> None:
    handoff_id, one = _isolated_there(w), _new()
    held: list[Any] = []
    page, post = w.eves.who.page, w.eves.who.page.post
    page.post = lambda *a, **k: held.append((a, k)) or post(*a, **k)
    assert _report(w, handoff_id, one).json()["where"] == "isolated"
    page.post = post
    _report(w, handoff_id, one, False, over=True)
    args, more = held[0]
    assert post(*args, **more).status_code >= 400
    assert _report(w, handoff_id, one).status_code == 409
    assert w.eves.ask("show", id=handoff_id)["where"] == "not isolated"


def test_two_sandboxed_runs_at_once_leave_one(w) -> None:
    handoff_id = _isolated_there(w)
    for _ in range(TIMES):
        one, two = _new(), _new()
        _together(*(partial(_report, w, handoff_id, n, False) for n in (one, two)))
        _together(*(partial(_report, w, handoff_id, n) for n in (one, two)))
        for name in (one, two):
            _report(w, handoff_id, name)
        said = sorted(_said(w, handoff_id, n) for n in (one, two))
        assert said == ["permission_denied", "sent"], said
        assert _said(w, handoff_id, "") == _said(w, handoff_id, _new()) == "permission_denied"
        for name in (one, two):
            _report(w, handoff_id, name, False, over=True)
        assert _said(w, handoff_id, one) == _said(w, handoff_id, two) == "permission_denied"


def test_a_run_outside_against_the_one_inside(w) -> None:
    handoff_id = _isolated_there(w)
    for _ in range(TIMES):
        one, out = _new(), _new()
        assert _report(w, handoff_id, one).json()["where"] == "isolated"
        _together(
            partial(_report, w, handoff_id, one),
            partial(_report, w, handoff_id, out, False),
            partial(_said, w, handoff_id, one),
        )
        assert _report(w, handoff_id, one).status_code == 409
        assert _said(w, handoff_id, one) == "permission_denied"
        three = _new()  # in the sandbox, beside the one outside
        assert _report(w, handoff_id, three).json()["where"] == "not isolated"
        _report(w, handoff_id, out, False, over=True)
        assert _report(w, handoff_id, three).json()["where"] == "isolated"
        _report(w, handoff_id, three, False, over=True)


def test_a_run_outside_that_died_counts_for_two_minutes(w) -> None:
    handoff_id, out, one = _isolated_there(w), _new(), _new()
    _report(w, handoff_id, out, False)
    assert _report(w, handoff_id, one).json()["where"] == "not isolated"
    w.later(110)  # not 119: the real second before this call counts too
    assert _report(w, handoff_id, one).json()["where"] == "not isolated"
    w.later(10)
    assert _report(w, handoff_id, one).json()["where"] == "isolated"
    w.later(120)
    assert _said(w, handoff_id, one) == "permission_denied"


def test_more_runs_than_are_kept_are_never_isolated(w) -> None:
    handoff_id, one = _isolated_there(w), _new()
    _report(w, handoff_id, one)

    def full(found: dict[str, Any]) -> None:
        kept = found["where_runs"]
        while len(kept) < 100:
            kept[_new()] = {"signed": 0, "outside": 0, "over": True}

    w.book.book.change(handoff_id, full)
    out = _new()
    assert _report(w, handoff_id, out, False).json()["where"] == "not isolated"
    assert _report(w, handoff_id, one).status_code == 409
    assert _report(w, handoff_id, _new()).json()["where"] == "not isolated"
    assert _said(w, handoff_id, one) == "permission_denied"


# ---- returns, on three stores ------------------------------------------------------------


def _ready(w: Any, handoff_id: str, name: str) -> dict[str, Any]:
    """The pieces are there; what `return` says next."""
    said: list[dict[str, Any]] = []
    ask = w.eves.ask
    w.eves.ask = lambda action, **b: (
        said.append(b) or {} if action == "return" else ask(action, **b)
    )
    try:
        w.eves.give(handoff_id)
    finally:
        del w.eves.ask
    return {**said[0], "run": name}


@pytest.mark.parametrize("against", ["return", "stop", "over", "outside"])
def test_a_return_against(w, against: str) -> None:
    for _ in range(3):
        handoff_id, one = _isolated_there(w), _new()
        assert _report(w, handoff_id, one).json()["where"] == "isolated"
        back = partial(w.eves.send, "return", **_ready(w, handoff_id, one))
        what = {
            "return": back,
            "stop": partial(w.by, OWNER_EMAIL, "stop", handoff_id),
            "over": partial(_report, w, handoff_id, one, False, over=True),
            "outside": partial(_report, w, handoff_id, _new(), False),
        }[against]
        got, _ = _together(back, what)
        record = w.book._current(handoff_id)
        kinds = [r["kind"] for r in w.book.talks.shown(handoff_id, "from", after=0)]
        if against == "stop":
            assert record["state"] == "cancelled" and _kept(w, handoff_id) == []
        elif record["state"] == "returned":
            assert record["result"]["sent"] and kinds == ["result"]
        else:
            assert against in ("over", "outside") and record["state"] == "working"
            assert not record["result"]["sent"] and kinds == []
            w.by(EVE, "release_result", handoff_id)
            assert w.state(handoff_id) == "returned"
        if record["state"] != "cancelled":
            w.by(OWNER_EMAIL, "stop", handoff_id)


def test_the_person_hears_when_it_lapses_inside_the_return(w) -> None:
    """The two minutes end between the two writes of one return."""
    handoff_id, one = _isolated_there(w), _new()
    _report(w, handoff_id, one)
    said, hand_in = _ready(w, handoff_id, one), w.book._hand_in

    def late(*args: Any) -> Any:
        w.later(121)
        return hand_in(*args)

    w.book._hand_in, w.told[:] = late, []
    r = w.eves.send("return", **said)
    w.book._hand_in = hand_in
    record = w.book._current(handoff_id)
    assert record["state"] == "working" and not record["result"]["sent"], r.text
    assert (EVE, f"handoff:{handoff_id}") in w.told, "it waits for Eve, and nobody told her"


# ---- a return that broke off -------------------------------------------------------------


@pytest.mark.parametrize("how", [(), ("--not-sealed",)], ids=["sealed", "not sealed"])
def test_a_return_that_broke_off_can_be_made_again(desks, monkeypatch, how) -> None:  # noqa: F811
    """The line drops, or the program is closed, after the pieces and before the last word.
    The person goes on working and sends it again."""
    web, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, *(how or ("--to-computer", eve.id)))
    place = worked_on(eve, handoff_id, "--yes")
    real = giveback.carry.Api.handoff

    def cut(self: Any, action: str, **body: Any) -> Any:
        if action == "return":
            raise httpx.ConnectError("the line dropped")
        return real(self, action, **body)

    monkeypatch.setattr(giveback.carry.Api, "handoff", cut)
    assert eve("return", handoff_id, "--changed", "src/add.py")[0] == 1
    monkeypatch.setattr(giveback.carry.Api, "handoff", real)
    if how:  # one more change
        file = place / "src" / "add.py"
        file.write_text(file.read_text() + "\n# checked\n")
    code, said = eve("return", handoff_id, "--changed", "src/add.py")
    assert code == 0, said
    assert web.record(handoff_id)["result"] is not None


# ---- the clean-up ------------------------------------------------------------------------


def test_the_clean_up_against_work(w) -> None:
    handoff_id, one = _isolated_there(w), _new()
    _report(w, handoff_id, one)
    for _ in range(TIMES):
        made: list[str] = []

        def fresh(made: list[str] = made) -> None:
            new = w.draft(limits={"messages": 9})
            w.send(new)
            w.accept(new)
            made.append(new)

        out = _together(
            w.book.forget_old,
            w.book.forget_old,
            partial(_said, w, handoff_id, one),
            partial(_report, w, handoff_id, one),
            fresh,
        )
        assert out[:3] == [None, None, "sent"] and out[4] is None, out
        assert out[3].status_code == 200
        record = w.book._current(made[0])
        assert record["state"] == "accepted" and w.book._used(record) is not None
        assert w.book.limits.read(w.book._subject(record)).messages == 9
        assert made[0] in json.dumps(w.by(EVE, "list_for"))
        w.by(OWNER_EMAIL, "stop", made[0])
    assert w.book._current(handoff_id)["where"] != NOT_ISOLATED


# ---- files that change while they are packed ---------------------------------------------


def test_a_file_that_is_a_link_or_a_pipe_the_next_moment(tmp_path) -> None:
    top, over, seen = tmp_path / "top", threading.Event(), set()
    top.mkdir()
    (tmp_path / "far").write_text("outside")
    (top / "a").write_text("mine")
    (top / "link").symlink_to(tmp_path / "far")
    os.mkfifo(top / "pipe")

    def swap() -> None:
        while not over.is_set():
            for name in ("link", "pipe"):
                for one, two in (("a", "was"), (name, "a"), ("a", name), ("was", "a")):
                    os.rename(top / one, top / two)

    thread = threading.Thread(target=swap)
    thread.start()
    try:
        for n in range(2000):
            copy = tmp_path / f"copy-{n}"
            try:
                giveback.copy_files(top, copy, ["a"])
            except giveback.Stopped:
                seen.add("stopped")
            if (copy / "a").is_symlink():
                seen.add("link")
            elif (copy / "a").exists():
                seen.add((copy / "a").read_text())
    finally:
        over.set()
        thread.join()
    assert "mine" in seen and seen <= {"mine", "link", "stopped"}, seen

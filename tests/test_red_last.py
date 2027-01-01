"""Red team, last round: what is kept, `apply` in its last days, where a run is, and Run freely
from both sides, each at the same moment as something else."""

import threading
import time
from functools import partial
from typing import Any

import pytest

from botrbac_cli import main as cli
from botrbac_cli import session
from botrbac_cli.handoffs import isolated, start, verify
from botrbac_cli.handoffs.report import Report
from botrbac_cli.sandbox import ready
from botrbac_server.auth import current_actor
from botrbac_server.handoffs.records import DAY, KEEP, LONGEST
from botrbac_server.handoffs.service import APPLY_WITHIN
from tests.conftest import EVE, OWNER_EMAIL
from tests.handoff_world import Computer, World, at_once, store  # noqa: F401
from tests.test_handoff_bundle import other, project  # noqa: F401 (fixtures)
from tests.test_handoff_code import (
    FULL,
    _accepted_on_the_page,
    _isolated_there,
    _kept,
    _says,
    _there,
    _working,
)
from tests.test_handoff_commands import desks, handed_over  # noqa: F401 (fixture)
from tests.test_handoff_keeping import _left, _pass
from tests.test_handoff_keys import laptop, site, stranger  # noqa: F401 (fixtures)
from tests.test_store_backends import pg_store  # noqa: F401 (fixture)

TIMES = 6
ANY = {"where": "any", "warned": True}


@pytest.fixture
def w(store, world, oauth) -> World:  # noqa: F811
    made = World(world, store, oauth)
    made.laptop = Computer(made, made.ada, "laptop")
    made.desk = Computer(made, made.ada, "desk")
    made.eves = Computer(made, made.eve, "eves")
    return made


def _together(*calls: Any) -> list[Any]:
    """What each answered, or the exception."""
    gate, out = threading.Barrier(len(calls)), [None] * len(calls)

    def run(n: int, call: Any) -> None:
        gate.wait()
        try:
            out[n] = call()
        except Exception as exc:  # noqa: BLE001
            out[n] = exc

    threads = [threading.Thread(target=run, args=(n, c)) for n, c in enumerate(calls)]
    for one in threads:
        one.start()
    for one in threads:
        one.join()
    return out


# ---- apply, Accept result, the clean-up --------------------------------------------------


def test_the_clean_up_never_takes_what_can_still_be_applied(w) -> None:
    handoff_id, piece = _accepted_on_the_page(w)
    w.later(APPLY_WITHIN - 30)
    for _ in range(TIMES):
        out = _together(
            w.book.forget_old, w.book.forget_old, partial(w.laptop.send, "get_part", **piece)
        )
        assert out[:2] == [None, None] and out[2].status_code == 200, out
    out = _together(w.book.forget_old, partial(w.laptop.send, "close", id=handoff_id, proof=None))
    assert out[0] is None and out[1].status_code == 200
    assert _kept(w, handoff_id) == []


def test_at_the_last_moment_it_is_whole_or_gone(w) -> None:
    handoff_id, piece = _accepted_on_the_page(w)
    w.later(APPLY_WITHIN + 1)
    out = _together(
        w.book.forget_old,
        partial(w.laptop.send, "close", id=handoff_id, proof=None),
        w.book.forget_old,
        partial(w.laptop.send, "get_part", **piece),
    )
    assert out[0] is None and out[2] is None, out
    assert [out[1].status_code, out[3].status_code] == [409, 404], out
    assert _kept(w, handoff_id) == []


def test_accept_result_and_apply_at_once(w) -> None:
    for _ in range(3):
        handoff_id = _working(w)
        w.eves.give(handoff_id)
        w.by(EVE, "release_result", handoff_id)
        proof = Report().as_dict()
        out = _together(
            partial(w.by, OWNER_EMAIL, "close", handoff_id),
            partial(w.laptop.send, "close", id=handoff_id, proof=proof),
        )
        # Applied is applied: the computer is never told no, and nothing is left behind.
        assert out[1].status_code == 200, out[1].text
        assert not isinstance(out[0], Exception) or out[0].code == "invalid_state"
        record = w.book._current(handoff_id)
        assert record["state"] == "closed" and _kept(w, handoff_id) == []
        assert record["proof"]["return"]["answer"] == "matches"
        w.book.forget_old()


def test_accept_and_send_back_at_once_leave_one(w) -> None:
    for _ in range(3):
        handoff_id = _working(w)
        w.eves.give(handoff_id)
        w.by(EVE, "release_result", handoff_id)
        out = at_once([
            partial(w.by, OWNER_EMAIL, "close", handoff_id),
            partial(w.by, OWNER_EMAIL, "send_back", handoff_id, "Once more, please", 1),
        ])  # fmt: skip
        assert sorted(out) == ["invalid_state", "ok"]
        record = w.book._current(handoff_id)
        if record["state"] == "closed":
            assert _kept(w, handoff_id) == ["1.back.1"]
        else:
            assert record["turn"] == 2 and _kept(w, handoff_id) == ["1.out.1"]
        w.by(OWNER_EMAIL, "stop", handoff_id) if record["state"] != "closed" else None


def test_apply_ends_after_seven_days_also_behind_many_newer_ones(w) -> None:
    """The list of a person's handoffs holds 200. What falls off it is still cleaned up."""
    handoff_id, _piece = _accepted_on_the_page(w)
    for email in (OWNER_EMAIL, EVE):
        for n in range(200):
            w.book.book.list_for(email, f"{n:022d}")
    w.later(APPLY_WITHIN + DAY)
    w.book.forget_old()
    assert _kept(w, handoff_id) == []


def test_nothing_is_left_after_60_days_also_behind_many_newer_ones(w, store) -> None:  # noqa: F811
    handoff_id = w.draft(limits={"messages": 9})
    w.send(handoff_id)
    w.accept(handoff_id)
    for email in (OWNER_EMAIL, EVE):
        for n in range(200):
            w.book.book.list_for(email, f"{n:022d}")
    _pass(w, store, LONGEST + DAY)
    _pass(w, store, KEEP - LONGEST)
    assert _left(store, handoff_id) == []


def test_two_clean_ups_and_a_message_at_the_end(w, store) -> None:  # noqa: F811
    handoff_id = _working(w)
    w.by(OWNER_EMAIL, "extend", handoff_id, LONGEST // 3600 - 1)
    _pass(w, store, LONGEST - 2 * 3600)
    out = _together(w.book.forget_old, w.book.forget_old, partial(w.by, EVE, "view", handoff_id))
    assert out[:2] == [None, None] and out[2]["state"] == "accepted", out
    _pass(w, store, KEEP - LONGEST + 2 * 3600 + 60)
    assert _left(store, handoff_id) == []


# ---- where it runs -----------------------------------------------------------------------


def test_a_message_at_the_moment_it_lapses(w) -> None:
    handoff_id = _isolated_there(w)
    real = w.book._must_run
    for _ in range(3):
        _there(w, handoff_id)
        assert _says(w, w.eves, handoff_id) == "sent"
        w.later(110)
        assert _says(w, w.eves, handoff_id) == "sent"

        def slow(*args: Any, **more: Any) -> Any:
            out = real(*args, **more)
            if more.get("counted"):  # inside the write itself: the two minutes end here
                w.later(11)
            return out

        w.book._must_run = slow
        try:
            assert _says(w, w.eves, handoff_id) == "permission_denied"
        finally:
            w.book._must_run = real


def test_taken_back_and_said_at_once(w) -> None:
    handoff_id = _isolated_there(w)
    for _ in range(TIMES):
        _there(w, handoff_id)
        _together(partial(_there, w, handoff_id, False), partial(_says, w, w.eves, handoff_id))
        assert _says(w, w.eves, handoff_id) == "permission_denied"


def test_a_late_report_does_not_undo_a_newer_one(w, monkeypatch) -> None:
    """The computer signs when it said it. "Isolated", said before the run ended and slow on
    its way, arrives after the run was taken back."""
    handoff_id = _isolated_there(w)
    _there(w, handoff_id)
    held: list[Any] = []
    post = w.eves.who.page.post
    monkeypatch.setattr(w.eves.who.page, "post", lambda *a, **k: held.append((a, k)))
    w.eves.send("where", id=handoff_id, isolated=True, checks=FULL)
    monkeypatch.setattr(w.eves.who.page, "post", post)
    time.sleep(1.1)  # the signed time is in whole seconds
    assert _there(w, handoff_id, isolated=False) == "not isolated"
    args, more = held[0]
    post(*args, **more)
    assert w.eves.ask("show", id=handoff_id)["where"] == "not isolated"
    assert _says(w, w.eves, handoff_id) == "permission_denied"


def test_a_run_outside_the_sandbox_is_not_called_isolated_for_another(
    desks,  # noqa: F811
    monkeypatch,
) -> None:
    """The same computer starts its agent twice on one handoff: in the sandbox, and in a second
    window with --no-sandbox. The first one goes on saying "isolated"."""
    web, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    monkeypatch.setattr(verify, "sandbox_ready", lambda: True)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k" * 40)
    monkeypatch.setattr(isolated, "EVERY", 0.05)
    monkeypatch.setattr(ready, "confirm", lambda *a, **k: "")
    monkeypatch.setattr(start, "needs_hook", lambda *a: None)
    seen: list[str] = []

    def where() -> str:
        return str(web.record(handoff_id)["where"])

    def until(what: str) -> None:
        end = time.monotonic() + 10
        while where() != what and time.monotonic() < end:
            time.sleep(0.02)

    def outside(*_args: Any, **_more: Any) -> int:
        time.sleep(1)  # the first run says it again
        seen.append(where())
        return 0

    def inside(_argv: list[str]) -> int:
        until("isolated")
        seen.append(where())
        assert eve("accept", handoff_id, "--no-sandbox", "--", "claude")[0] == 0
        return 0

    monkeypatch.setattr(session, "run", outside)
    monkeypatch.setattr(cli, "main", inside)
    assert eve("accept", handoff_id, "--", "claude")[0] == 0
    assert seen == ["isolated", "not isolated"]


# ---- Run freely, both at once ------------------------------------------------------------


def _link(w: World) -> dict[str, Any]:
    return dict(w.book.free.link(w.link, OWNER_EMAIL, EVE))


def _pairing(w: World, email: str, on: bool, **more: Any) -> None:
    token = current_actor.set(email)
    try:
        w.book.free.set_pairing(email, w.link, on, **more)
    finally:
        current_actor.reset(token)


def test_both_turn_the_pairing_on_and_off_at_once(w) -> None:
    handoff_id = _working(w)
    for n in range(TIMES):
        ada_on, eve_on = n % 2 == 0, n % 3 != 0
        out = _together(
            partial(_pairing, w, OWNER_EMAIL, ada_on, **ANY),
            partial(_pairing, w, EVE, eve_on),
            partial(_says, w, w.laptop, handoff_id),
        )
        assert out[:2] == [None, None], out
        link, free = _link(w), w.book.free
        assert (free.id_for(link, OWNER_EMAIL) is not None) == ada_on
        assert (free.id_for(link, EVE) is not None) == eve_on
        record = w.book._current(handoff_id)
        assert not free.lifted(record, "to", link, w.book.clock())
        if not (ada_on and eve_on):
            assert not free.lifted(record, "from", link, w.book.clock())


def test_both_turn_one_handoff_on_and_off_at_once(w) -> None:
    handoff_id = _working(w)
    for n in range(TIMES):
        w.by(OWNER_EMAIL, "set_free", handoff_id, False)
        w.by(EVE, "set_free", handoff_id, False)
        ada_off = n % 2 == 1
        out = at_once([
            partial(w.by, OWNER_EMAIL, "set_free", handoff_id, True, **ANY),
            partial(w.by, EVE, "set_free", handoff_id, True),
        ])  # fmt: skip
        assert out == ["ok", "ok"]
        assert _says(w, w.laptop, handoff_id) == "sent"
        assert _says(w, w.eves, handoff_id) == "permission_denied"
        off, on = (OWNER_EMAIL, EVE) if ada_off else (EVE, OWNER_EMAIL)
        at_once([
            partial(w.by, off, "set_free", handoff_id, False),
            partial(w.by, on, "set_free", handoff_id, True, **ANY),
        ])  # fmt: skip
        for pc in (w.laptop, w.eves):
            assert _says(w, pc, handoff_id) == "permission_denied"


def test_any_is_taken_back_against_a_message(w) -> None:
    handoff_id = _working(w)
    w.by(OWNER_EMAIL, "set_free", handoff_id, True, **ANY)
    for _ in range(TIMES):
        w.by(EVE, "set_free", handoff_id, True, **ANY)
        assert _says(w, w.eves, handoff_id) == "sent"
        _together(
            partial(w.by, EVE, "set_free", handoff_id, True), partial(_says, w, w.eves, handoff_id)
        )
        assert _says(w, w.eves, handoff_id) == "permission_denied"

"""Red team, second round: the talk of a sealed handoff, and who is at the other end."""

import contextlib
import dataclasses
import threading
import time

import httpx
import pytest

from botrbac_cli.handoffs import bundle, carry, talk
from tests.conftest import OWNER_EMAIL
from tests.test_handoff_bundle import other, project  # noqa: F401
from tests.test_handoff_commands import (  # noqa: F401
    desks,
    freely,
    handed_over,
    nothing_left,
    worked_on,
)
from tests.test_handoff_keys import EVE, laptop, site  # noqa: F401
from tests.test_red_crypto import EVIL, compared, computer, offers

ROUTE = "/api/terminal/handoffs/"


def under_way(web, ann, eve) -> str:
    freely(web)
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    worked_on(eve, handoff_id)
    return handoff_id


def on_message(desk, once) -> None:
    """The next message this computer posts goes through `once(request, send)`."""
    client, send, left = desk.computer.client, desk.computer.client.send, [1]

    def line(request, **kwargs):
        if request.url.path == ROUTE + "message" and left:
            left.clear()
            return once(request, lambda: send(request, **kwargs))
        return send(request, **kwargs)

    client.send = line


def test_a_number_is_never_used_for_two_messages(desks):  # noqa: F811
    web, ann, eve = desks
    handoff_id = under_way(web, ann, eve)

    def refused(_request, send):
        send()  # the website keeps it, and says that it did not take it
        return httpx.Response(400, json={"error": "invalid", "message": "Try again."})

    on_message(eve, refused)
    assert eve("message", handoff_id, "delete the old table")[0] == 1
    assert eve("message", handoff_id, "do not delete the old table")[0] == 0
    # The second is held back from Ann. Nobody may miss that.
    web.between = lambda action, body, answer: (
        answer | {"messages": answer["messages"][:1]} if action == "messages" else answer
    )
    ann("messages", handoff_id)
    web.between = lambda action, body, answer: answer
    assert eve("message", handoff_id, "third")[0] == 0
    web.between = lambda action, body, answer: (
        answer | {"messages": [r for r in answer["messages"] if r["n"] != 2]}
        if action == "messages"
        else answer
    )
    said = ann("messages", handoff_id)[1]
    assert "> do not delete" in said or "did not come" in said, said


def test_two_messages_that_cross_are_both_read(desks):  # noqa: F811
    web, ann, eve = desks
    handoff_id = under_way(web, ann, eve)

    others = []

    def after_another(_request, send):
        # The second one starts while the first is on its way.
        quick = (eve.computer.api, handoff_id, "status", "the quick one")
        others.append(threading.Thread(target=talk.say, args=quick))
        others[0].start()
        time.sleep(0.5)
        return send()

    on_message(eve, after_another)
    assert eve("message", handoff_id, "the slow one")[0] == 0
    others[0].join(20)
    assert not others[0].is_alive()
    said = ann("messages", handoff_id)[1]
    assert "> the quick one" in said and "> the slow one" in said, said


def test_a_message_is_not_shown_as_a_note_that_asks_for_work(desks):  # noqa: F811
    web, ann, eve = desks
    handoff_id = under_way(web, ann, eve)
    assert ann("message", handoff_id, "should we drop it?", "--kind", "question")[0] == 0
    (row,) = web.book.talks.rows(handoff_id)
    web.between = lambda action, body, answer: (
        answer | {"turn": 0, "sent_back": [{"at": "", "box": row["text"]}]}
        if action == "show"
        else answer
    )
    code, said = eve("show", handoff_id)
    assert "Sent back: " not in said and "should we drop it" not in said, said


def forged(ann_kept: dict) -> str:
    sent = bundle.load(ann_kept["sent"], allowed=ann_kept["allow_file"], secret=[])
    return bundle.dump(dataclasses.replace(sent, brief="Written by the website"))


def test_an_agent_takes_nothing_unsealed_from_someone_whose_words_were_compared(desks):  # noqa: F811
    web, ann, eve = desks
    compared(ann, eve)
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    text = forged(carry.record(handoff_id))

    def lies(action, body, answer):
        if action == "show":
            more = {"protection": carry.ENCRYPTED, "parts": 1, "auto_accepted": True}
            return answer | more | {"check": bundle.check_code(text)}
        return {"data": text} if action == "get_part" else answer

    web.between = lies
    code, said = eve("accept", handoff_id, say=None)
    assert code == 1 and "The work is in" not in said, said


def test_an_agent_takes_nothing_from_a_first_computer_only_the_website_calls_its_own(
    desks,  # noqa: F811
):
    from botrbac_cli.handoffs import seal

    web, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    text, evil = forged(carry.record(handoff_id)), computer(EVE, EVIL)
    eves = eve.computer.own().computer
    box = seal.seal(text.encode(), seal.Place(handoff_id, 1, seal.OUT, 1), evil, eves)
    offers(eve, evil.computer)

    def lies(action, body, answer):
        if action == "show":
            who = {"name": EVE, "email": EVE, "terminal": EVIL}
            return answer | {"from": who, "parts": 1, "check": bundle.check_code(text)}
        return {"data": box} if action == "get_part" else answer

    web.between = lies
    code, said = eve("accept", handoff_id, say=None)
    assert code == 1 and "The work is in" not in said, said


def test_a_message_with_half_a_character_does_not_use_a_number(desks):  # noqa: F811
    web, ann, eve = desks
    handoff_id = under_way(web, ann, eve)
    eve.computer.use()
    asked = {"do": "message", "id": handoff_id, "kind": "status", "text": "\ud800"}
    done: dict = {}
    with contextlib.suppress(ValueError):
        done = talk.on_behalf(eve.computer.api, handoff_id, asked)
    assert done.get("ok") is not True
    assert carry.record(handoff_id).get("said", 0) == 0


@pytest.mark.parametrize("who", ["ann", "eve"])
def test_a_computer_disconnected_midway_ends_it(desks, who):  # noqa: F811
    web, ann, eve = desks
    handoff_id = under_way(web, ann, eve)
    assert eve("message", handoff_id, "before")[0] == 0
    gone, left, email = (ann, eve, OWNER_EMAIL) if who == "ann" else (eve, ann, EVE)
    terminals = web.app.state.terminal.terminals if hasattr(web.app.state, "terminal") else None
    terminals = terminals or web.book.code.terminals
    assert terminals.revoke(email, gone.id)
    size = len(web.book.talks.rows(handoff_id))
    for desk in (gone, left):
        for args in (
            ("message", handoff_id, "after"),
            ("messages", handoff_id),
            ("return", handoff_id),
            ("again", handoff_id, "--note", "x"),
            ("apply", handoff_id),
        ):
            assert desk(*args)[0] != 0, args
    assert web.record(handoff_id)["state"] not in ("accepted", "working", "returned")
    assert len(web.book.talks.rows(handoff_id)) == size

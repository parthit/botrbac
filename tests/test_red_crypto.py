"""Red team: a hostile website between two computers that compared their words. What it may
still not do: read what is sealed, pass off a box of its own, or bring in another key."""

import json

import httpx
import pytest

from botrbac_cli import identity
from botrbac_cli.handoffs import carry, known, seal
from botrbac_cli.handoffs.seal import BACK, Computer, Own, Place
from tests.conftest import OWNER_EMAIL
from tests.test_handoff_bundle import other, project  # noqa: F401
from tests.test_handoff_commands import (  # noqa: F401
    FINISHED,
    desks,
    handed_over,
    nothing_left,
    sent_back,
    worked_on,
)
from tests.test_handoff_keys import EVE, laptop, site  # noqa: F401

EVIL = "t_" + "e" * 16


def computer(email: str, computer_id: str) -> Own:
    sealing, signing = seal.X25519PrivateKey.generate(), seal.Ed25519PrivateKey.generate()
    text = identity.public_text
    return Own(Computer(email, computer_id, text(sealing), text(signing)), sealing, signing)


def offers(desk, evil: Computer) -> None:
    """From now on the website answers with this key when it is asked for that computer."""
    client = desk.computer.client
    send = client.send

    def hostile(request, **kwargs):
        response = send(request, **kwargs)
        asked = request.url.path == identity.SEALING_KEYS_PATH
        if not asked or json.loads(request.read()).get("terminal_id") != evil.id:
            return response
        row = {"email": evil.email, "id": evil.id, "name": "pc", "seal_key": evil.seal_key}
        return httpx.Response(200, json={"computers": [{**row, "sign_key": evil.sign_key}]})

    client.send = hostile


def compared(ann, eve) -> None:
    """Both people compared all twelve words and accepted."""
    a, e = ann.computer.own().computer, eve.computer.own().computer
    ann.computer.use()
    known.accept(a, e)
    eve.computer.use()
    known.accept(e, a)


def test_the_result_is_sealed_only_to_the_computer_the_work_came_from(desks):  # noqa: F811
    web, ann, eve = desks
    compared(ann, eve)
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    worked_on(eve, handoff_id)
    evil, boxes = computer("nobody@example.com", EVIL), []
    offers(eve, evil.computer)

    def lies(action, body, answer):
        if action == "part":
            boxes.append(body)
        if action == "show":  # the address moves to the name, where the screen shows it as one
            return {**answer, "from": {"name": OWNER_EMAIL, "terminal": EVIL}}
        return answer

    web.between = lies
    code, said = eve("return", handoff_id)
    sender = eve.computer.own().computer
    read = [seal.open_sealed(b["data"], Place(handoff_id, 1, BACK, b["seq"]), evil, sender)
            for b in boxes]  # fmt: skip
    assert code == 1 and not read, f"the website read {b''.join(read)[:60]!r} after:\n{said}"


def test_only_a_box_of_the_computer_it_went_to_is_applied(desks, project):  # noqa: F811
    web, ann, eve = desks
    compared(ann, eve)
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    worked_on(eve, handoff_id)
    sent_back(web, eve, handoff_id)
    evil, place = computer("nobody@example.com", EVIL), Place(handoff_id, 1, BACK, 1)
    (box,) = [p for p in web.pieces(handoff_id)][1:]
    text = seal.open_sealed(box, place, ann.computer.own(), eve.computer.own().computer)
    forged = seal.seal(text, place, evil, ann.computer.own().computer)
    offers(ann, evil.computer)

    def lies(action, body, answer):
        if action == "show":
            return {**answer, "to": {"name": EVE, "terminal": EVIL}}
        return {"data": forged} if action == "get_part" else answer

    web.between = lies
    code, said = ann("apply", handoff_id)
    assert code == 1, f"a box by {evil.computer.email} was applied as from Eve:\n{said[:300]}"


@pytest.mark.parametrize("was_compared", [True, False])
def test_a_known_computer_with_another_key_and_another_address_stops(
    was_compared, tmp_path, monkeypatch
):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "home"))
    me, laptop_ = computer(OWNER_EMAIL, "t_" + "1" * 16), computer(OWNER_EMAIL, "t_" + "2" * 16)
    known.check(me.computer, laptop_.computer)
    if was_compared:
        known.accept(me.computer, laptop_.computer)
    swapped = computer("nobody@example.com", laptop_.computer.id)
    with pytest.raises(known.KeyStopped):
        known.check(me.computer, swapped.computer)


def test_closing_a_sealed_handoff_names_no_file_to_the_website(desks):  # noqa: F811
    web, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    worked_on(eve, handoff_id)
    sent_back(web, eve, handoff_id, "--changed", "src/other_secret_name.py")
    sent = []
    web.between = lambda action, body, answer: (sent.append((action, body)), answer)[1]
    code, said = ann("apply", handoff_id)
    assert code == 0, said
    (body,) = [json.dumps(b) for action, b in sent if action == "close"]
    kept = json.dumps(web.record(handoff_id)["proof"])
    assert web.record(handoff_id)["sealed"] is True
    assert "src/" not in body and "src/" not in kept, body
    assert carry.SEALED in said

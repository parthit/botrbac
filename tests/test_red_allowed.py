"""Red team, third round: work that comes in with nobody there, and words with half characters."""

import json
import time

import pytest

from botrbac_cli.handoffs import bundle, carry, known, seal
from botrbac_cli.handoffs.seal import Place
from botrbac_cli.protect import refusal
from tests.conftest import OWNER_EMAIL
from tests.test_handoff_bundle import other, project  # noqa: F401
from tests.test_handoff_commands import desks, handed_over, nothing_left, worked_on  # noqa: F401
from tests.test_handoff_keys import EVE, laptop, site  # noqa: F401
from tests.test_red_crypto import EVIL, compared, computer, offers
from tests.test_red_fixes import forged, under_way


@pytest.mark.parametrize("lie", ["unsealed", "other_computer", "swapped_key", "other_owner"])
def test_an_allowed_computer_lets_nothing_else_in(desks, lie):  # noqa: F811
    web, ann, eve = desks
    compared(ann, eve)
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    text = forged(carry.record(handoff_id))
    anns = ann.computer.own().computer
    eve.computer.use()
    known.let(anns, True)
    eves = eve.computer.own().computer
    email = EVE if lie == "other_owner" else OWNER_EMAIL
    evil = computer(email, EVIL if lie == "other_computer" else ann.id)
    box = seal.seal(text.encode(), Place(handoff_id, 1, seal.OUT, 1), evil, eves)
    offers(eve, evil.computer)

    def lies(action, body, answer):
        if action == "show":
            more = {"auto_accepted": True, "parts": 1, "check": bundle.check_code(text)}
            if lie == "unsealed":
                more["protection"] = carry.ENCRYPTED
            who = {"name": email, "email": email, "terminal": evil.computer.id}
            return answer | more | {"from": who}
        return {"data": text if lie == "unsealed" else box} if action == "get_part" else answer

    web.between = lies
    code, said = eve("accept", handoff_id, say=None)
    assert code == 1 and "The work is in" not in said, said


def test_a_box_can_be_used_by_no_other_handoff_of_an_allowed_computer(desks):  # noqa: F811
    """The first handoff, genuine, answered for a second one."""
    web, ann, eve = desks
    compared(ann, eve)
    first = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    second = handed_over(ann, "--to", EVE, "--to-computer", eve.id, "--title", "Second")
    anns = ann.computer.own().computer
    eve.computer.use()
    known.let(anns, True)
    box = web.pieces(first)[0]
    web.between = lambda action, body, answer: (
        {"data": box}
        if action == "get_part"
        else answer | ({"auto_accepted": True} if action == "show" else {})
    )
    assert eve("accept", second, say=None)[0] == 1


@pytest.mark.parametrize("command", ["create", "return", "again"])
def test_a_note_with_half_a_character_is_refused_and_not_a_crash(desks, command):  # noqa: F811
    web, ann, eve = desks
    note = "caf\udce9"  # what an argument in another encoding becomes
    if command == "create":
        code, said = ann("create", "--to", EVE, "--to-computer", eve.id, "--note", note)
    else:
        handoff_id = under_way(web, ann, eve)
        if command == "again":
            assert eve("return", handoff_id, "--note", "done")[0] == 0
        desk = eve if command == "return" else ann
        code, said = desk(command, handoff_id, "--note", note)
    assert code in (0, 1) and "Traceback" not in said
    assert json.dumps(said)


def test_a_long_note_does_not_hold_the_hook_up() -> None:
    """An agent's hook that takes too long is given up on, and the call goes ahead."""
    line = 'botrbac handoff again 0 --note="$' + "00$" * 26
    start = time.monotonic()
    assert refusal("Bash", {"command": line})
    assert time.monotonic() - start < 5


@pytest.mark.parametrize(
    "command",
    [
        """python3 -c "import pty; pty.spawn(['botrbac','handoff','keys','allow','x'])\"""",
        'script -qc "botrbac handoff keys allow x" /dev/null',
        "botrbac handoff again ho_1 --note a; botrbac handoff keys allow x",
    ],
)
def test_allowing_a_computer_is_refused_with_a_terminal_of_its_own_too(command: str) -> None:
    assert refusal("Bash", {"command": command})

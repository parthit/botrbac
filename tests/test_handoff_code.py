"""Handoffs of code between computers, over the signed routes: what they do, and what they
refuse. The two people, their assistants and the stores are those of test_handoffs.py."""

import contextlib
import itertools
import json
import secrets
import threading

import pytest

from botrbac_cli.handoffs import bundle, seal
from botrbac_cli.handoffs.report import Difference, Report
from botrbac_server.auth import current_actor
from botrbac_server.handoffs.code import SEALED_FIELDS
from botrbac_server.handoffs.records import MAX_TITLE, HandoffError
from botrbac_server.humanize import describe
from botrbac_server.terminal.handoffs import ACTIONS
from tests.conftest import EVE, OWNER_EMAIL
from tests.handoff_world import PATCH, SECRET, Computer, World, at_once, cut, store  # noqa: F401
from tests.test_events import ask
from tests.test_external_sharing import _pair
from tests.test_multi_user import CAROL
from tests.test_store_backends import pg_store  # noqa: F401 (fixture)

HOUR = 3600


@pytest.fixture
def w(store, world, oauth):  # noqa: F811
    """Two people, with a computer each and a second one of the owner's."""
    made = World(world, store, oauth)
    made.laptop = Computer(made, made.ada, "laptop")
    made.desk = Computer(made, made.ada, "desk")
    made.eves = Computer(made, made.eve, "eve-pc")
    return made


def _send(w, handoff_id: str, **more) -> dict:
    _, digest = w.by(OWNER_EMAIL, "preview", handoff_id)
    return w.by(OWNER_EMAIL, "approve", handoff_id, digest, **more)


def _working(w) -> str:
    """One that Eve's computer took."""
    handoff_id = w.laptop.create(EVE)
    _send(w, handoff_id)
    w.eves.ask("accept", id=handoff_id, turn=1)
    return handoff_id


def _other() -> bundle.Bundle:
    return bundle.Bundle("a" * 40, "f" * 40, PATCH, title="Another", brief="")


def _rule(w, email: str, on: bool, **more) -> None:

    more = {"where": "any", "warned": True, **more}

    token = current_actor.set(email)
    try:
        w.book.free.set_pairing(email, w.link, on, **more)
    finally:
        current_actor.reset(token)


def test_between_two_own_computers_and_back(w) -> None:
    ends = int(w.book.clock()) + 2 * HOUR
    handoff_id = w.laptop.create("desk", ends_at=ends)
    seen = w.desk.ask("show", id=handoff_id)
    assert (seen["state"], seen["yours"], seen["title"]) == ("offered", "received", "Fix add")
    assert seen["protection"] == "Encrypted: our server can open it" and seen["ends_at"] == ends
    assert seen["from"]["terminal"] == w.laptop.id and seen["to"]["terminal"] == w.desk.id
    # It can be read, and checked, before it is taken.
    text = w.desk.ask("get_part", id=handoff_id, turn=1, direction="out", seq=1)["data"]
    assert bundle.check_code(text) == seen["check"] and bundle.load(text).patch == PATCH
    assert w.desk.ask("accept", id=handoff_id, turn=1)["state"] == "accepted"
    assert w.desk.give(handoff_id)["state"] == "returned"
    back = w.laptop.ask("show", id=handoff_id)
    assert back["result"]["summary"] == "Done." and back["result"]["changed"] == ["src/add.py"]
    assert back["result"]["code"] == [{"path": "src/add.py", "change": "changed"}]
    got = w.laptop.ask("get_part", id=handoff_id, turn=1, direction="back", seq=1)["data"]
    assert bundle.load(got, back=True).notes == "Done."
    # Back once more: the next turn counts its pieces from 1 again.
    assert w.laptop.ask("again", id=handoff_id, turn=1, note="And a test")["turn"] == 2
    ask = {"id": handoff_id, "seq": 1}
    assert w.laptop.no("get_part", **ask, turn=1, direction="back") == "invalid_state"
    assert w.desk.ask("get_part", **ask, turn=2, direction="out")["data"] == text
    assert w.desk.give(handoff_id, turn=2, notes="With a test.")["state"] == "returned"
    closed = w.laptop.ask("close", id=handoff_id, proof=Report().as_dict())
    assert closed["state"] == "closed" and closed["proof"]["return"]["answer"] == "matches"
    assert w.desk.no("get_part", **ask, turn=2, direction="out") == "invalid_state"
    for place in ("1.out.1", "1.back.1", "2.back.1"):
        assert w.store.get(f"handoff:part:{handoff_id}:{place}") is None
    said = w.laptop.ask("messages", id=handoff_id, after=0)
    assert [row["kind"] for row in said["messages"]] == ["result", "again", "result"]


def _accepted_on_the_page(w) -> tuple[str, dict]:
    handoff_id = _working(w)
    w.eves.give(handoff_id)
    w.by(EVE, "release_result", handoff_id)
    shown = w.by(OWNER_EMAIL, "close", handoff_id)
    assert shown["state"] == "closed" and shown["apply_until"]
    return handoff_id, {"id": handoff_id, "turn": 1, "direction": "back", "seq": 1}


def _kept(w, handoff_id: str) -> list[str]:
    return [k.rpartition(":")[2] for k in w.store.scan_keys(f"handoff:part:{handoff_id}:")]


def test_what_a_person_accepts_on_the_page_can_still_be_applied(w) -> None:
    handoff_id, piece = _accepted_on_the_page(w)
    assert _kept(w, handoff_id) == ["1.back.1"]
    seen = w.laptop.ask("show", id=handoff_id)
    assert seen["result"]["parts"] == 1 and seen["apply_until"]
    got = w.laptop.ask("get_part", **piece)["data"]
    assert bundle.load(got, back=True).notes == "Done."
    # Nobody else gets it, nor anything else of it.
    assert w.eves.no("get_part", **piece) == "not_found"
    assert w.desk.no("get_part", **piece) == "not_found"
    assert w.eves.no("get_part", **{**piece, "direction": "out"}) == "invalid_state"
    assert "apply_until" not in w.eves.ask("show", id=handoff_id)
    before = [len(w.rows(OWNER_EMAIL)), len(w.rows(EVE)), len(w.told)]
    assert w.eves.no("close", id=handoff_id, proof=None) == "not_found"
    closed = w.laptop.ask("close", id=handoff_id, proof=Report().as_dict())
    assert closed["state"] == "closed" and closed["proof"]["return"]["answer"] == "matches"
    assert "apply_until" not in closed and _kept(w, handoff_id) == []
    assert before == [len(w.rows(OWNER_EMAIL)), len(w.rows(EVE)), len(w.told)]
    assert w.laptop.no("get_part", **piece) == "not_found"
    assert w.laptop.no("close", id=handoff_id, proof=None) == "invalid_state"


def test_it_can_be_applied_for_seven_days(w) -> None:
    handoff_id, piece = _accepted_on_the_page(w)
    w.later(7 * 24 * HOUR - 60)
    w.book.forget_old()
    assert w.laptop.ask("get_part", **piece)["data"]
    w.later(61)
    assert w.laptop.no("get_part", **piece) == "not_found"
    assert w.laptop.no("close", id=handoff_id, proof=None) == "invalid_state"
    assert _kept(w, handoff_id)
    w.book.forget_old()
    assert _kept(w, handoff_id) == []


@pytest.mark.parametrize("who", [OWNER_EMAIL, EVE])
def test_a_stopped_result_is_not_kept(w, who: str) -> None:
    handoff_id = _working(w)
    w.eves.give(handoff_id)
    w.by(EVE, "release_result", handoff_id)
    w.by(who, "stop", handoff_id)
    piece = {"id": handoff_id, "turn": 1, "direction": "back", "seq": 1}
    assert w.laptop.no("get_part", **piece) == "not_found" and _kept(w, handoff_id) == []


def test_a_check_that_cannot_be_read_is_not_a_match(w) -> None:
    handoff_id = w.laptop.create("desk")
    w.desk.ask("accept", id=handoff_id, turn=1)
    w.desk.give(handoff_id)
    assert w.laptop.no("close", id=handoff_id, proof="matches") == "invalid_input"
    closed = w.laptop.ask("close", id=handoff_id, proof={"answer": "matches"})
    assert closed["proof"]["return"]["answer"] == "unknown"


def test_to_another_person_it_waits_for_a_tap(w) -> None:
    body, text = w.laptop.fields(EVE)
    made = w.laptop.ask("create", **body)
    handoff_id = made["id"]
    assert made["state"] == "draft" and made["approve_url"].endswith(f"/handoffs/{handoff_id}")
    # Not there for the person, and not to be sent, before all of it is.
    assert w.by(OWNER_EMAIL, "drafts") == []
    _, early = w.by(OWNER_EMAIL, "preview", handoff_id)
    assert w.no(OWNER_EMAIL, "approve", handoff_id, early) == "invalid_state"
    last = w.laptop.upload(handoff_id, 1, "out", cut(text))
    assert last["state"] == "draft" and last["approve_url"] == made["approve_url"]
    assert [d["id"] for d in w.by(OWNER_EMAIL, "drafts")] == [handoff_id]
    assert w.no(OWNER_EMAIL, "approve", handoff_id, early) == "changed"
    # Eve's computer sees nothing of it yet.
    assert w.eves.ask("list")["handoffs"] == []
    for action, more in (
        ("show", {}),
        ("get_part", {"turn": 1, "direction": "out", "seq": 1}),
        ("accept", {"turn": 1}),
        ("stop", {}),
    ):
        assert w.eves.no(action, id=handoff_id, **more) == "not_found"
    _send(w, handoff_id)
    assert [h["id"] for h in w.eves.ask("list")["handoffs"]] == [handoff_id]
    assert w.eves.ask("get_part", id=handoff_id, turn=1, direction="out", seq=1)["data"] == text
    assert w.eves.no("accept", id=handoff_id, turn=2) == "invalid_state"
    assert w.eves.ask("accept", id=handoff_id, turn=1)["auto_accepted"] is False
    # The result waits for Eve, and says so only to her side.
    shown = w.eves.give(handoff_id)
    assert shown["state"] == "working" and shown["result_waits"] and shown["approve_url"]
    before = w.laptop.ask("show", id=handoff_id)
    assert not {"result", "result_waits", "approve_url"} & set(before)
    assert w.laptop.no("get_part", id=handoff_id, turn=1, direction="back", seq=1) == "not_found"
    w.by(EVE, "release_result", handoff_id)
    assert w.laptop.ask("show", id=handoff_id)["result"]["summary"] == "Done."
    # So does a note that goes back with it: it leaves this side.
    held = w.laptop.ask("again", id=handoff_id, turn=1, note="One more thing")
    assert held["state"] == "returned" and held["approve_url"]
    assert "One more thing" not in json.dumps(w.eves.ask("show", id=handoff_id))
    waiting = w.by(OWNER_EMAIL, "view", handoff_id)["held"]
    assert [(one["kind"], one["what"]) for one in waiting] == [("again", "note")]
    w.by(OWNER_EMAIL, "send_held", handoff_id, waiting[0]["id"])
    assert w.eves.ask("show", id=handoff_id)["turn"] == 2


def test_one_whose_pieces_never_all_come_goes_away(w) -> None:
    body, text = w.laptop.fields("desk", parts=2)
    half = len(text) // 2
    handoff_id = w.laptop.ask("create", **body)["id"]
    w.laptop.ask("part", id=handoff_id, turn=1, direction="out", seq=1, data=text[:half])
    # Not offered and not readable, even to the person's own other computer.
    assert w.desk.no("show", id=handoff_id) == "not_found"
    w.later(HOUR + 1)
    w.book.run(OWNER_EMAIL, w.book.clock(), grant=None, deadline=w.book.clock() + 60)
    assert w.book.book.get(handoff_id)["state"] == "cancelled"
    assert w.store.get(f"handoff:part:{handoff_id}:1.out.1") is None


@pytest.mark.parametrize(
    "extra",
    [
        {"mode": "free"},
        {"approve": True},
        {"allow_files": ["config.txt"]},
        {"backups": ["x@example.com"]},
        {"state": "offered"},
        {"items": [{"id": "proj-notes", "may": "read"}]},
        {"send_without_asking": True},
    ],
)
def test_a_request_cannot_ask_for_what_a_person_decides(w, extra) -> None:
    body, _ = w.laptop.fields(EVE)
    assert w.laptop.no("create", **body, **extra) == "invalid_input"
    handoff_id = w.laptop.create(EVE)
    for action in set(ACTIONS) - {"create"}:
        assert w.laptop.no(action, id=handoff_id, **extra) == "invalid_input"
    assert w.state(handoff_id) == "draft"


def test_no_action_is_a_persons_decision(w) -> None:
    handoff_id = w.laptop.create(EVE)
    for action in ("approve", "set_free", "extend", "allow_more", "add_items", "release_result"):
        assert w.laptop.send(action, id=handoff_id).status_code == 404
    assert w.state(handoff_id) == "draft"


def test_what_is_in_it_must_be_what_was_said(w) -> None:
    honest, text = w.laptop.fields(EVE)
    lies = {
        "title": "Something harmless",
        "brief": "Other words",
        "files": [{"path": "README.md", "change": "changed"}],
        "base": "d" * 40,
        "patch_sha256": "e" * 64,
        "check": "0000-0000-0000",
    }
    part = {"turn": 1, "direction": "out", "seq": 1}
    for name, lie in lies.items():
        handoff_id = w.laptop.ask("create", **honest | {name: lie})["id"]
        assert w.laptop.no("part", id=handoff_id, **part, data=text) == "invalid_input", name
        _, digest = w.by(OWNER_EMAIL, "preview", handoff_id)
        assert w.no(OWNER_EMAIL, "approve", handoff_id, digest) == "invalid_state"
        assert w.laptop.ask("stop", id=handoff_id)["state"] == "cancelled"
    # Not a bundle at all, and one with a file that can never travel.
    for bad in ("{}", "x" * len(text), text.replace("src/add.py", ".git/hook1")):
        handoff_id = w.laptop.ask("create", **honest | {"size": len(bad)})["id"]
        assert w.laptop.no("part", id=handoff_id, **part, data=bad) == "invalid_input"


def test_what_comes_back_must_be_what_was_said(w) -> None:
    handoff_id = _working(w)
    back = bundle.Bundle("a" * 40, "c" * 40, PATCH, notes="Done.", over="b" * 40)
    text = bundle.dump(back)
    w.eves.upload(handoff_id, 1, "back", cut(text))
    said = {
        "id": handoff_id, "turn": 1, "parts": 1, "size": len(text), "summary": "Done.",
        "patch_sha256": back.patch_sha256,
    }  # fmt: skip
    for lie in (
        {"summary": "Nothing"},
        {"patch_sha256": "e" * 64},
        {"claimed": []},  # they did not say, which is not "nothing"
        {"claimed": ["src/add.py"]},
        {"size": len(text) - 1},
        {"parts": 2},
    ):
        assert w.eves.no("return", **said | lie) == "invalid_input", lie
    assert w.eves.no("return", **said | {"turn": 2}) == "invalid_state"
    assert w.eves.ask("return", **said, claimed=None)["result_waits"]
    assert w.by(EVE, "view", handoff_id)["result_draft"]["changed"] is None
    assert w.eves.no("return", **said) == "invalid_state"  # once


def test_pieces_are_counted_and_written_once(w) -> None:
    body, text = w.laptop.fields(EVE)
    handoff_id = w.laptop.ask("create", **body | {"parts": 2})["id"]
    part = {"id": handoff_id, "turn": 1, "direction": "out"}
    half = len(text) // 2
    for wrong, code in (
        ({"seq": 3}, "invalid_input"),
        ({"seq": 0}, "invalid_input"),
        ({"seq": 1, "turn": 2}, "invalid_state"),
        ({"seq": 1, "direction": "back"}, "not_found"),
        ({"seq": 1, "direction": "file"}, "invalid_input"),
        ({"seq": 1, "data": "café"}, "invalid_input"),
        ({"seq": 1, "data": ""}, "invalid_input"),
        ({"seq": 1, "data": "x" * (len(text) + 1)}, "invalid_input"),
        ({"seq": 1, "data": "x" * (360 * 1024 + 1)}, "invalid_input"),
        ({"seq": 1, "data": seal.PREFIX + "x"}, "invalid_input"),
    ):
        # The sender may not send "back" at all, whatever else is right.
        assert w.laptop.no("part", **{"data": "x"} | part | wrong) == code, wrong
    assert w.eves.no("part", **part, seq=1, data="x") == "not_found"
    assert w.desk.no("part", **part, seq=1, data="x") == "not_found"
    assert w.laptop.ask("part", **part, seq=1, data=text[:half]) == {"ok": True}
    assert w.laptop.ask("part", **part, seq=1, data=text[:half]) == {"ok": True}  # said again
    assert w.laptop.no("part", **part, seq=1, data="y" * half) == "invalid_state"
    assert w.laptop.ask("part", **part, seq=2, data=text[half:])["state"] == "draft"
    _send(w, handoff_id)
    assert w.laptop.no("part", **part, seq=2, data=text[half:]) == "invalid_state"


def test_a_piece_that_was_changed_or_moved_is_not_a_piece(w) -> None:
    one, other = w.laptop.create("desk"), w.laptop.create("desk", _other())
    key = "handoff:part:{}:1.out.1".format
    mine, theirs = w.store.get(key(one)), w.store.get(key(other))
    ask = {"id": one, "turn": 1, "direction": "out"}
    assert w.desk.ask("get_part", **ask, seq=1)
    middle = len(mine) // 2
    changed = mine[:middle] + ("A" if mine[middle] != "A" else "B") + mine[middle + 1 :]
    for wrong in (theirs, changed, '{"data": "plain"}', "{}"):
        w.store.set(key(one), wrong)
        assert w.desk.no("get_part", **ask, seq=1) == "not_found"
    # Nor can one be put in another place of the same handoff.
    w.store.set(f"handoff:part:{one}:1.out.2", mine)
    assert w.desk.no("get_part", **ask, seq=2) == "not_found"


def test_a_secret_in_a_file_goes_only_when_the_person_names_the_file(w) -> None:
    _rule(w, OWNER_EMAIL, False, send_without_asking=True)
    leak = bundle.Untracked("config.txt", "100644", f"key = {SECRET}\n".encode())
    named = bundle.Untracked(".env", "100644", b"A=1\n")
    made = bundle.Bundle("a" * 40, "b" * 40, PATCH, (leak, named), title="Leaky")
    handoff_id = w.laptop.create(EVE, made)
    assert w.state(handoff_id) == "draft"  # although it may otherwise go without asking
    found = w.by(OWNER_EMAIL, "view", handoff_id)["found"]
    assert {one["where"] for one in found} == {"config.txt", ".env"}
    assert SECRET not in json.dumps(found) and all(one["file"] for one in found)
    assert w.eves.ask("list")["handoffs"] == []
    _, digest = w.by(OWNER_EMAIL, "preview", handoff_id)
    for names in ([], ["config.txt"], [".env"], ["CONFIG.TXT", ".env"], ["*"], [""]):
        refused = w.no(OWNER_EMAIL, "approve", handoff_id, digest, allow_files=names)
        assert refused == "held_secret", names
    _send(w, handoff_id, allow_files=["config.txt", ".env"])
    assert w.state(handoff_id) == "offered"
    assert "found" not in w.eves.ask("show", id=handoff_id)
    texts = [describe(row).text for row in w.rows(OWNER_EMAIL)]
    assert any("with 2 files that look like" in text for text in texts), texts[:5]
    assert not any("config.txt" in str(row) for row in w.rows(OWNER_EMAIL))
    one = w.laptop.create(EVE, bundle.Bundle("a" * 40, "b" * 40, PATCH, (named,), title="One"))
    _send(w, one, allow_files=[".env"])
    texts = [describe(row).text for row in w.rows(OWNER_EMAIL)]
    assert any("with 1 file that looks like it holds" in text for text in texts), texts[:5]


def test_a_secret_in_the_words_has_to_come_out(w) -> None:
    # A file that is called like the text does not let the text through.
    odd = bundle.Untracked("the brief", "100644", b"nothing\n")
    made = bundle.Bundle("a" * 40, "b" * 40, PATCH, (odd,), title="T", brief=f"Use {SECRET}")
    handoff_id = w.laptop.create(EVE, made)
    _, digest = w.by(OWNER_EMAIL, "preview", handoff_id)
    names = ["the brief", "brief", "src/add.py"]
    assert w.no(OWNER_EMAIL, "approve", handoff_id, digest, allow_files=names) == "held_secret"


def test_a_secret_in_what_comes_back_waits_for_that_person(w) -> None:
    w.run_free()
    handoff_id = _working(w)
    shown = w.eves.give(handoff_id, notes=f"The key is {SECRET}")
    assert shown["state"] == "working" and shown["result_waits"]
    seen = w.laptop.ask("show", id=handoff_id)
    assert "result_waits" not in seen and SECRET not in json.dumps(seen)
    assert w.by(EVE, "view", handoff_id)["result_draft"]["found"]
    # Dropped, the work goes on, and the pieces of that try are gone.
    w.by(EVE, "drop_result", handoff_id)
    assert w.store.get(f"handoff:part:{handoff_id}:1.back.1") is None
    assert w.eves.give(handoff_id)["state"] == "returned"


def test_send_without_asking_is_one_persons_rule_for_one_receiver(w) -> None:
    _rule(w, OWNER_EMAIL, False, send_without_asking=True)
    body, text = w.laptop.fields(EVE)
    made = w.laptop.ask("create", **body)
    assert "approve_url" not in made
    assert w.laptop.upload(made["id"], 1, "out", cut(text)) == {"ok": True, "state": "offered"}
    assert [h["id"] for h in w.eves.ask("list")["handoffs"]] == [made["id"]]
    texts = [describe(row).text for row in w.rows(OWNER_EMAIL)]
    assert any("without asking, as you allowed" in text for text in texts), texts[:5]
    # Not the other way round, not to somebody else, and not once it is off again.
    assert w.state(w.eves.create(OWNER_EMAIL)) == "draft"
    assert w.state(w.laptop.create(CAROL)) == "draft"
    _rule(w, OWNER_EMAIL, False)
    assert w.state(w.laptop.create(EVE)) == "draft"
    # Run freely is about work that is under way: new files still need a tap.
    w.run_free()
    assert w.state(w.laptop.create(EVE)) == "draft"


def test_the_one_receiver_for_when_an_agent_ran_out(w) -> None:
    assert w.laptop.ask("list")["auto"] is None
    _rule(w, OWNER_EMAIL, False, send_without_asking=True)
    assert w.laptop.ask("list")["auto"] is None
    _rule(w, OWNER_EMAIL, False, send_without_asking=True, send_when_out=True)
    assert w.laptop.ask("list")["auto"] == {"to": EVE, "name": EVE}
    assert w.eves.ask("list")["auto"] is None
    with pytest.raises(HandoffError):
        _rule(w, OWNER_EMAIL, False, send_when_out=True)


def test_other_computers_and_people_find_nothing(w) -> None:
    handoff_id = w.laptop.create("desk")
    asks = {
        "show": {},
        "get_part": {"turn": 1, "direction": "out", "seq": 1},
        "accept": {"turn": 1},
        "decline": {},
        "stop": {},
        "message": {"kind": "status", "text": "hi"},
        "messages": {"after": 0},
        "return": {"turn": 1, "parts": 1, "size": 1},
        "again": {"turn": 1, "note": "x"},
        "close": {"proof": {}},
        "where": {"isolated": True, "checks": {}},
    }
    third = Computer(w, w.ada, "third")  # the same person's, and not the one it is for
    for stranger, (action, more) in itertools.product((w.eves, third), asks.items()):
        real = stranger.send(action, id=handoff_id, **more)
        made_up = stranger.send(action, id="ho_" + "x" * 22, **more)
        assert real.status_code == made_up.status_code == 404, action
        assert real.text == made_up.text
    # The one it is for cannot do what is the sender's, nor the sender what is its.
    assert w.desk.no("close", id=handoff_id, proof={}) == "not_found"
    assert w.desk.no("again", id=handoff_id, turn=1, note="x") == "not_found"
    assert w.laptop.no("accept", id=handoff_id, turn=1) == "not_found"
    assert w.laptop.no("return", id=handoff_id, turn=1, parts=1, size=1) == "not_found"
    # A handoff of files is not there for a computer, nor this for an assistant.
    assert w.laptop.no("show", id=w.draft()) == "not_found"
    refused = w.ada.refused("Ada Claude", "get_handoff", handoff_id=handoff_id)
    assert refused["error"] == "not_found"


def test_a_request_that_is_not_signed_by_that_computer_does_nothing(w) -> None:
    handoff_id = w.laptop.create("desk")
    headers = {"Authorization": f"Bearer {w.desk.token}"}
    r = w.ada.page.post(
        "/api/terminal/handoffs/accept", json={"id": handoff_id, "turn": 1}, headers=headers
    )
    assert r.status_code == 401
    w.eves.token = w.desk.token
    assert w.eves.send("accept", id=handoff_id, turn=1).status_code == 401
    assert w.state(handoff_id) == "offered"


@pytest.mark.parametrize("ending", ["stop", "stop_there", "revoke", "revoke_there", "time", "pair"])
def test_the_next_request_after_an_end_is_refused(w, ending) -> None:

    handoff_id = _working(w)
    ask = {"id": handoff_id, "turn": 1, "direction": "out", "seq": 1}
    assert w.eves.ask("get_part", **ask)["data"]
    terminals = w.app.state.terminal.terminals
    if ending == "stop":
        w.laptop.ask("stop", id=handoff_id)
    elif ending == "stop_there":
        w.eves.ask("stop", id=handoff_id)
    elif ending == "revoke":
        assert terminals.revoke(OWNER_EMAIL, w.laptop.id)
    elif ending == "revoke_there":
        assert terminals.revoke(EVE, w.eves.id)
    elif ending == "time":
        w.later(4 * 24 * HOUR)
    else:
        token = current_actor.set(EVE)
        try:
            w.app.state.dashboard.mailbox.revoke(EVE, w.link)
        finally:
            current_actor.reset(token)
    refused = w.eves.send("get_part", **ask)
    assert refused.status_code == (401 if ending == "revoke_there" else 409)
    assert w.state(handoff_id) in ("cancelled", "expired")
    assert w.store.get(f"handoff:part:{handoff_id}:1.out.1") is None


def test_after_the_return_it_is_closed_to_the_other_computer(w) -> None:
    handoff_id = w.laptop.create("desk")
    w.desk.ask("accept", id=handoff_id, turn=1)
    w.desk.give(handoff_id)
    piece = {"id": handoff_id, "turn": 1}
    assert w.desk.no("get_part", **piece, direction="out", seq=1) == "invalid_state"
    assert w.desk.no("part", **piece, direction="back", seq=2, data="x") == "invalid_state"
    assert w.desk.no("where", id=handoff_id, isolated=True, checks={}) == "invalid_state"


def test_two_computers_accept_at_once(w) -> None:
    second = Computer(w, w.eve, "eve-two")
    handoff_id = w.laptop.create(EVE)
    _send(w, handoff_id)
    mine = [w.book.code._agent(one.id) for one in (w.eves, second)]
    results = at_once([lambda me=me: w.book.code.accept(me, handoff_id, 1) for me in mine])
    assert results.count("ok") == 1, results
    seen = [one.send("show", id=handoff_id).status_code for one in (w.eves, second)]
    assert sorted(seen) == [200, 404]


def test_it_is_isolated_only_when_every_check_held(w) -> None:
    handoff_id = _working(w)
    full = {"sandbox": True, "role": True, "network_limited": True}

    def place(isolated: bool, checks: dict) -> str:
        return w.eves.ask("where", id=handoff_id, isolated=isolated, checks=checks)["where"]

    assert w.laptop.ask("show", id=handoff_id)["where"] == "not isolated"
    assert place(False, full) == "not isolated"
    assert place(True, {}) == "not isolated"
    assert place(True, full | {"sandbox": "yes"}) == "not isolated"
    assert place(True, full) == "isolated"
    assert w.laptop.ask("show", id=handoff_id)["where"] == "isolated"
    assert w.laptop.no("where", id=handoff_id, isolated=True, checks=full) == "not_found"
    # Another turn is another start.
    w.eves.give(handoff_id)
    w.by(EVE, "release_result", handoff_id)
    w.by(OWNER_EMAIL, "send_back", handoff_id, "again please", 1)
    assert w.eves.ask("show", id=handoff_id)["where"] == "not isolated"


FULL = {"sandbox": True, "role": True, "network_limited": True}
WAITS = "Waits for you: it does not run isolated."


def _there(w, handoff_id: str, isolated: bool = True, checks: dict | None = None) -> str:
    said = {"id": handoff_id, "isolated": isolated, "checks": FULL if checks is None else checks}
    return str(w.eves.ask("where", **said)["where"])


def _says(w, pc, handoff_id: str) -> str:
    """How a free message of this computer ends: "sent", or the refusal."""
    r = pc.send("message", id=handoff_id, kind="message", text=f"Hello {secrets.token_hex(4)}")
    return str(r.json().get("said") or r.json()["error"])


def _isolated_there(w) -> str:
    """Both run freely: Ada's side anywhere, Eve's only isolated, which is what she gets
    when her form says nothing about it."""
    _rule(w, OWNER_EMAIL, True)
    token = current_actor.set(EVE)
    try:
        w.book.free.set_pairing(EVE, w.link, True)
    finally:
        current_actor.reset(token)
    return _working(w)


def test_one_side_any_the_other_isolated(w) -> None:
    handoff_id = _isolated_there(w)
    # Ada's side goes on by itself. Eve's asks, and says why, on the page and in Terminal.
    assert _says(w, w.laptop, handoff_id) == "sent"
    assert _says(w, w.eves, handoff_id) == "permission_denied"
    for seen in (w.by(EVE, "view", handoff_id), w.eves.ask("show", id=handoff_id)):
        assert (seen["mode"], seen["free"]["note"]) == ("ask", WAITS)
        assert (seen["free"]["where"], seen["free"]["on"]) == ("isolated", True)
    assert w.by(OWNER_EMAIL, "view", handoff_id)["free"]["note"] == ""
    assert _there(w, handoff_id) == "isolated"
    assert _says(w, w.eves, handoff_id) == "sent"
    seen = w.eves.ask("show", id=handoff_id)
    assert (seen["mode"], seen["free"]["note"]) == ("free", "")
    assert w.eves.give(handoff_id)["state"] == "returned"


@pytest.mark.parametrize("lost", ["check", "said so", "silence", "clock back"])
def test_a_run_that_stops_being_isolated_asks_again(w, lost: str) -> None:
    handoff_id = _isolated_there(w)
    _there(w, handoff_id)
    assert _says(w, w.eves, handoff_id) == "sent"
    if lost == "check":
        assert _there(w, handoff_id, checks=FULL | {"network_limited": False}) == "not isolated"
    elif lost == "said so":
        assert _there(w, handoff_id, isolated=False) == "not isolated"
    else:
        w.later(120 if lost == "silence" else -5)
    assert _says(w, w.eves, handoff_id) == "permission_denied"
    assert w.eves.ask("show", id=handoff_id)["where"] == "not isolated"
    # The result waits for Eve.
    assert w.eves.give(handoff_id)["state"] == "working"
    assert w.by(EVE, "view", handoff_id)["free"]["note"] == WAITS


def test_isolated_lasts_while_it_is_said_again_and_is_one_row(w) -> None:
    handoff_id = _isolated_there(w)
    for _ in range(6):
        assert _there(w, handoff_id) == "isolated"
        w.later(100)
    assert _says(w, w.eves, handoff_id) == "sent"

    def rows() -> int:
        return len([r for r in w.rows(EVE) if r.get("action") == "handoff_where"])

    assert rows() == 1
    w.later(121)
    assert w.eves.ask("show", id=handoff_id)["where"] == "not isolated" and rows() == 1
    assert _there(w, handoff_id) == "isolated" and rows() == 2
    # What is back, or over, runs nowhere, whatever was said last.
    w.eves.give(handoff_id)
    assert w.laptop.ask("show", id=handoff_id)["where"] == "not isolated"
    assert w.eves.no("where", id=handoff_id, isolated=False, checks=FULL) == "invalid_state"


ONE, TWO, THREE = "1" * 32, "2" * 32, "3" * 32


def _run(w, handoff_id: str, run: str, isolated: bool = True, **more) -> str:
    """What a run says of itself, and where the website says that it runs."""
    said = {"id": handoff_id, "isolated": isolated, "checks": FULL, "run": run, **more}
    r = w.eves.send("where", **said)
    return str(r.json()["where"] if r.status_code == 200 else r.json()["error"])


def _run_says(w, handoff_id: str, run: str = "") -> str:
    text = f"Hello {secrets.token_hex(4)}"
    more = {"run": run} if run else {}
    r = w.eves.send("message", id=handoff_id, kind="message", text=text, **more)
    return str(r.json().get("said") or r.json()["error"])


def test_only_the_isolated_run_itself_goes_without_a_person(w) -> None:
    handoff_id = _isolated_there(w)
    assert _run(w, handoff_id, ONE) == "isolated"
    assert _run_says(w, handoff_id, ONE) == "sent"
    for other in ("", TWO):  # an agent beside it on the same computer
        assert _run_says(w, handoff_id, other) == "permission_denied"
        named = {"run": other} if other else {}
        assert w.eves.ask("show", id=handoff_id, **named)["mode"] == "ask"
    assert w.eves.ask("show", id=handoff_id, run=ONE)["mode"] == "free"
    # The person's page shows what the isolated run may do, so it does not say that it waits.
    assert w.by(EVE, "view", handoff_id)["free"]["note"] == ""
    for bad in ("x", "1" * 31, "A" * 32, 5, None, ["1" * 32]):
        assert w.eves.no("message", id=handoff_id, kind="message", text="x", run=bad) == (
            "invalid_input"
        )
    # A result from beside it waits for Eve.
    assert w.eves.give(handoff_id)["state"] == "working"


def test_a_run_that_is_not_isolated_ends_the_label_of_another(w) -> None:
    handoff_id = _isolated_there(w)
    _run(w, handoff_id, ONE)
    assert _run(w, handoff_id, TWO, isolated=False) == "not isolated"
    assert _run_says(w, handoff_id, ONE) == "permission_denied"
    # The older one cannot take it back, now or when the other is over.
    assert _run(w, handoff_id, ONE) == "invalid_state"
    # A newer one has to wait for the end of the one outside, or for its silence.
    assert _run(w, handoff_id, THREE) == "not isolated"
    assert _run(w, handoff_id, TWO, isolated=False) == "not isolated"
    assert _run(w, handoff_id, TWO, isolated=False, over=True) == "not isolated"
    assert _run(w, handoff_id, ONE) == "invalid_state"
    assert _run(w, handoff_id, THREE) == "isolated"
    assert _run_says(w, handoff_id, THREE) == "sent"
    assert _run(w, handoff_id, THREE, isolated=False, over=True) == "not isolated"
    assert _run(w, handoff_id, THREE) == "invalid_state"
    assert _run_says(w, handoff_id, THREE) == "permission_denied"


def test_a_run_outside_that_is_silent_counts_for_two_minutes(w) -> None:
    handoff_id = _isolated_there(w)
    w.later(0)  # the clock stands still from here
    _run(w, handoff_id, ONE, isolated=False)
    w.later(119)
    assert _run(w, handoff_id, TWO) == "not isolated"
    w.later(1)
    assert _run(w, handoff_id, TWO) == "isolated"
    assert _run(w, handoff_id, ONE, isolated=False) == "invalid_state"


def test_what_was_signed_earlier_does_not_undo_what_is_newer(w) -> None:
    handoff_id = _isolated_there(w)
    code, me = w.book.code, w.book.code._agent(w.eves.id)

    def signed(at: int, run: str, isolated: bool, **more) -> str:
        said = {"id": handoff_id, "isolated": isolated, "checks": FULL, "run": run, **more}
        return str(code.where(me, said, at)["where"])

    assert signed(10, ONE, True) == "isolated"
    assert signed(12, "", False) == "not isolated"
    assert signed(11, "", True) == "not isolated"
    assert signed(13, "", True) == "isolated"
    # One that starts outside always counts, however late it is heard of.
    assert signed(12, TWO, False) == "not isolated"
    assert signed(12, THREE, True) == "not isolated"


def test_a_named_run_is_still_isolated_in_the_next_round(w) -> None:
    handoff_id = _isolated_there(w)
    _run(w, handoff_id, ONE)
    w.eves.give(handoff_id, run=ONE)
    assert w.book._current(handoff_id)["state"] == "returned"
    assert _run(w, handoff_id, ONE) == "not isolated"  # nobody works now, but it goes on
    w.later(100)
    _run(w, handoff_id, ONE)
    w.by(OWNER_EMAIL, "send_back", handoff_id, "Once more, please", 1)
    assert _run_says(w, handoff_id, ONE) == "sent"
    w.by(OWNER_EMAIL, "stop", handoff_id)
    assert _run(w, handoff_id, ONE) == "invalid_state"
    assert _run_says(w, handoff_id, ONE) == "invalid_state"


def test_too_many_runs_and_none_is_isolated(w, monkeypatch) -> None:
    monkeypatch.setattr("botrbac_server.handoffs.code.MAX_RUNS", 3)
    handoff_id = _isolated_there(w)
    for n in "456":
        assert _run(w, handoff_id, n * 32) == "isolated"
    assert _run(w, handoff_id, ONE) == "not isolated"
    assert _run(w, handoff_id, "6" * 32) == "invalid_state"
    assert _run_says(w, handoff_id, "6" * 32) == "permission_denied"


def test_the_sending_side_is_asked_unless_it_chose_any(w) -> None:
    handoff_id = _isolated_there(w)
    w.by(OWNER_EMAIL, "set_free", handoff_id, True)
    _there(w, handoff_id)
    assert _says(w, w.laptop, handoff_id) == "permission_denied"
    assert w.laptop.ask("show", id=handoff_id)["free"]["note"] == WAITS
    assert _says(w, w.eves, handoff_id) == "sent"
    w.eves.give(handoff_id)
    # Sending it back waits for Ada as well.
    assert w.laptop.ask("again", id=handoff_id, turn=1, note="Once more")["state"] == "returned"
    assert len(w.by(OWNER_EMAIL, "view", handoff_id)["held"]) == 1


def _back_freely(w, eves: str = "any") -> str:
    """Both run freely, Ada's side anywhere, and Eve's result is there."""
    _rule(w, OWNER_EMAIL, True)
    _rule(w, EVE, eves != "off")
    handoff_id = _working(w)
    w.eves.give(handoff_id)
    if eves == "off":
        w.by(EVE, "release_result", handoff_id)
    return handoff_id


def test_going_back_the_same_way_again_and_again_pauses_it(w) -> None:
    """What goes back counts as a message, also for the check that they do not go in circles."""
    handoff_id = _back_freely(w)
    for turn in (2, 3):
        note = "Shorter!" if turn == 2 else "shorter"
        assert w.laptop.ask("again", id=handoff_id, turn=turn - 1, note=note)["turn"] == turn
        w.eves.give(handoff_id, turn=turn)
    assert w.laptop.no("again", id=handoff_id, turn=3, note="Shorter") == "handoff_paused"
    record = w.book._current(handoff_id)
    assert (record["state"], record["paused"], record["turn"]) == ("returned", "loop", 3)
    assert w.laptop.no("again", id=handoff_id, turn=3, note="Something new") == "handoff_paused"
    w.by(OWNER_EMAIL, "allow_more", handoff_id)
    assert w.laptop.ask("again", id=handoff_id, turn=3, note="Shorter")["turn"] == 4
    said = w.laptop.ask("messages", id=handoff_id, after=0)["messages"]
    assert [row["kind"] for row in said].count("again") == 3


def test_going_back_uses_up_the_messages(w) -> None:
    handoff_id = _back_freely(w)
    w.laptop.ask("again", id=handoff_id, turn=1, note="Shorter")
    subject = w.book._subject(w.book._current(handoff_id))
    limit = w.book.limits.read(subject)
    used = w.book.limits.used(subject.email, {subject.name: limit})[subject.name]
    assert used["messages"] == 1


@pytest.mark.parametrize("change", ["stop", "pause", "off"])
def test_nothing_goes_back_behind_a_stop(w, monkeypatch, change: str) -> None:
    """The person's click lands after the first look, before the note is kept."""
    handoff_id, metered = _back_freely(w), w.book._metered

    def click() -> None:
        if change == "stop":
            w.by(OWNER_EMAIL, "stop", handoff_id)
        elif change == "off":
            _rule(w, EVE, False)
        else:
            w.book.book.change(handoff_id, lambda found: found.update(paused="loop"))

    def late(record, kind, inline, fn):
        return metered(record, kind, inline, lambda: (click(), fn())[1])

    monkeypatch.setattr(w.book, "_metered", late)
    refused = {"stop": "invalid_state", "pause": "handoff_paused", "off": "permission_denied"}
    assert w.laptop.no("again", id=handoff_id, turn=1, note="Shorter") == refused[change]
    record = w.book._current(handoff_id)
    assert record["turn"] == 1 and record["again"] == []


@pytest.mark.parametrize("turn", [None, 0, 2, "1", True, 1.0])
@pytest.mark.parametrize("eves", ["any", "off"])
def test_a_note_says_which_result_it_is_about(w, turn, eves: str) -> None:
    handoff_id = _back_freely(w, eves)
    more = {} if turn is None else {"turn": turn}
    assert w.laptop.no("again", id=handoff_id, note="Shorter", **more) == "invalid_state"
    record = w.book._current(handoff_id)
    assert (record["turn"], record["held"]) == (1, [])


def test_a_note_that_waited_does_not_send_back_a_newer_result(w) -> None:
    handoff_id = _back_freely(w, eves="off")
    w.laptop.ask("again", id=handoff_id, turn=1, note="About the first")
    (old,) = w.by(OWNER_EMAIL, "view", handoff_id)["held"]
    w.by(OWNER_EMAIL, "send_back", handoff_id, "From the page", 1)
    w.eves.give(handoff_id, turn=2)
    w.by(EVE, "release_result", handoff_id)
    assert w.no(OWNER_EMAIL, "send_held", handoff_id, old["id"]) == "invalid_state"
    assert w.no(OWNER_EMAIL, "send_back", handoff_id, "A page left open", 1) == "invalid_state"
    record = w.book._current(handoff_id)
    assert (record["state"], record["turn"], len(record["held"])) == ("returned", 2, 1)


def test_a_note_that_is_stale_does_not_hide_a_new_one(w) -> None:
    handoff_id = _back_freely(w)
    w.laptop.ask("again", id=handoff_id, turn=1, note=f"Use {SECRET}")
    w.laptop.ask("again", id=handoff_id, turn=1, note="Without it")
    w.eves.give(handoff_id, turn=2)
    w.laptop.ask("again", id=handoff_id, turn=2, note=f"Use {SECRET}")
    assert [one["turn"] for one in w.book._current(handoff_id)["held"]] == [1, 2]


def test_with_one_side_on_it_goes_back_only_with_a_tap(w) -> None:
    handoff_id = _back_freely(w, eves="off")
    answer = w.laptop.ask("again", id=handoff_id, turn=1, note="Shorter")
    assert (answer["state"], answer["turn"]) == ("returned", 1) and answer["approve_url"]


# ---- sealed ------------------------------------------------------------------------------


def _key(asks: Computer, other: Computer) -> seal.Computer:
    row = asks.ask("keys", terminal_id=other.id)["computers"][0]
    return seal.Computer(row["email"], row["id"], row["seal_key"], row["sign_key"])


def _sealed(w, sender: Computer, receiver: Computer, to: str) -> tuple[str, dict]:
    """As the command line does it: the draft first, then the key, then the boxes."""
    made = bundle.Bundle("a" * 40, "b" * 40, PATCH, title="Quartz plan", brief="Secretly")
    text = bundle.dump(made)
    size = len(seal.PREFIX) + 4 * ((32 + 12 + 64 + len(text) + 16 + 2) // 3)
    out = sender.ask(
        "create", to=to, to_terminal=receiver.id, kind="code", sealed=True, parts=1, size=size,
        check=bundle.check_code(text),
    )  # fmt: skip
    place = seal.Place(out["id"], 1, seal.OUT, 1)
    box = seal.seal(text.encode(), place, sender.own(), _key(sender, receiver))
    assert len(box) == size
    last = sender.ask("part", id=out["id"], turn=1, direction="out", seq=1, data=box)
    return out["id"], last


def test_a_sealed_one_is_a_box_that_only_the_other_computer_opens(w) -> None:
    handoff_id, last = _sealed(w, w.laptop, w.desk, "desk")
    assert last["state"] == "offered"
    seen = w.desk.ask("show", id=handoff_id)
    assert seen["protection"] == "Sealed: only their computer can open it"
    assert (seen["title"], seen["brief"]) == ("Sealed handoff", "")
    assert not {"files", "base", "patch_sha256"} & set(seen)
    box = w.desk.ask("get_part", id=handoff_id, turn=1, direction="out", seq=1)["data"]
    place = seal.Place(handoff_id, 1, seal.OUT, 1)
    assert b"Quartz plan" in seal.open_sealed(box, place, w.desk.own(), _key(w.desk, w.laptop))
    # Nothing the server holds says it, opened or not.
    record = json.dumps(w.book.book.get(handoff_id))
    assert "Quartz" not in record and "src/add.py" not in record


def test_to_another_person_a_sealed_one_waits_too(w) -> None:
    handoff_id, last = _sealed(w, w.laptop, w.eves, EVE)
    assert last["state"] == "draft" and last["approve_url"]
    shown, digest = w.by(OWNER_EMAIL, "preview", handoff_id)
    assert shown["to"]["terminal"] == w.eves.id and shown["check"] and shown["size"]
    assert w.no(OWNER_EMAIL, "change_draft", handoff_id, {"to": CAROL}) == "invalid_input"
    assert w.no(OWNER_EMAIL, "change_draft", handoff_id, {"backups": [CAROL]}) == "invalid_input"
    w.by(OWNER_EMAIL, "approve", handoff_id, digest)
    second = Computer(w, w.eve, "eve-two")
    assert second.no("accept", id=handoff_id, turn=1) == "not_found"
    assert w.no(EVE, "accept", handoff_id, 1, second.id) == "invalid_input"
    assert w.eves.ask("accept", id=handoff_id, turn=1)["state"] == "accepted"
    # A message nobody here can read goes only while both let it run freely.
    said = {"id": handoff_id, "kind": "status"}
    box = seal.PREFIX + "QUJD"
    assert w.eves.no("message", **said, box=box) == "permission_denied"
    assert w.eves.no("message", **said, text="plain") == "invalid_input"
    for email in (OWNER_EMAIL, EVE):
        w.by(email, "set_free", handoff_id, True, where="any", warned=True)
    w.eves.ask("message", **said, box=box)
    rows = w.laptop.ask("messages", id=handoff_id, after=0)["messages"]
    assert rows[0]["box"] == box and "text" not in rows[0]
    # Where the person said that nobody has to ask them, it goes.
    _rule(w, OWNER_EMAIL, True, send_without_asking=True)
    assert _sealed(w, w.laptop, w.eves, EVE)[1]["state"] == "offered"


def test_what_is_sealed_is_not_said_outside(w) -> None:
    body, _ = w.laptop.fields("desk")
    outside = {k: body.pop(k) for k in ("title", "brief", "files", "base", "patch_sha256")}
    body |= {"sealed": True, "to_terminal": w.desk.id}
    for name, value in outside.items():
        assert w.laptop.no("create", **body, **{name: value}) == "invalid_input"
    assert w.laptop.no("create", **body | {"to": EVE, "to_terminal": None}) == "invalid_input"
    handoff_id = w.laptop.ask("create", **body)["id"]
    part = {"id": handoff_id, "turn": 1, "direction": "out", "seq": 1}
    assert w.laptop.no("part", **part, data="in the open") == "invalid_input"


NAMED = "quartz/plan.py"


def _everything_kept(w) -> str:
    """The record and all said about it, opened, and what each person's Activity says."""
    kept = [w.book.book.of(who) for who in (OWNER_EMAIL, EVE)]
    talk = [w.book.talks.shown(one["id"], side, after=0) for one in kept[0]
            for side in ("from", "to")]  # fmt: skip
    return json.dumps([kept, talk, w.rows(OWNER_EMAIL), w.rows(EVE)], default=str)


def _sealed_and_back(w) -> str:
    handoff_id, _ = _sealed(w, w.laptop, w.desk, "desk")
    w.desk.ask("accept", id=handoff_id, turn=1)
    box = seal.PREFIX + "QUJD"
    w.desk.ask("part", id=handoff_id, turn=1, direction="back", seq=1, data=box)
    w.desk.ask("return", id=handoff_id, turn=1, parts=1, size=len(box))
    return handoff_id


@pytest.mark.parametrize("answer", ["matches", "differs", "unknown"])
def test_the_check_of_a_sealed_one_is_only_its_answer(w, answer, caplog, capsys) -> None:
    """Also when a command line from before sends the whole report, which names files."""
    handoff_id = _sealed_and_back(w)
    report = Report.of(
        [Difference("changed_not_claimed", NAMED, NAMED, NAMED)] if answer == "differs" else [],
        [f"{NAMED}: not looked at."] if answer == "unknown" else [],
    )
    closed = w.laptop.ask("close", id=handoff_id, proof=report.as_dict() | {"note": NAMED})
    assert closed["proof"] == {"return": {"answer": answer}}
    page = w.ada.page.get(f"/handoffs/{handoff_id}").text
    title = {"matches": "Matches", "differs": "Doesn’t match", "unknown": "Couldn’t check"}
    assert title[answer] in page and "The details are on your computer." in page
    for text in (_everything_kept(w), page, caplog.text, "".join(capsys.readouterr())):
        assert "quartz" not in text


@pytest.mark.parametrize(
    "proof", [{"answer": "matches", "differences": [{"kind": "gone", "item": NAMED}]},
              {"answer": NAMED}, {"answer": ["matches"]}, {}, {"x": NAMED}],
)  # fmt: skip
def test_an_odd_check_of_a_sealed_one_never_matches(w, proof) -> None:
    handoff_id = _sealed_and_back(w)
    closed = w.laptop.ask("close", id=handoff_id, proof=proof)
    assert closed.get("proof", {}).get("return", {"answer": "unknown"})["answer"] != "matches"
    assert "quartz" not in _everything_kept(w)


def test_every_route_has_its_own_list_for_a_sealed_one(w) -> None:
    """A new route or field takes nothing for a sealed one before someone lists it."""
    inside = ("title", "brief", "files", "base", "summary", "claimed", "tests", "patch_sha256",
              "note", "text")  # fmt: skip
    assert set(SEALED_FIELDS) == set(ACTIONS)
    for action, fields in SEALED_FIELDS.items():
        assert fields <= ACTIONS[action][0] and not set(inside) & fields, action
    handoff_id = _sealed_and_back(w)
    for action in sorted(ACTIONS):
        about = {"sealed": True} if action == "create" else {"id": handoff_id}
        if action == "list":
            about = {}
        for name in inside:
            r = w.laptop.send(action, **about, **{name: NAMED})
            assert (r.status_code, r.json()["error"]) == (400, "invalid_input"), (action, name)
            assert "quartz" not in r.text
    assert "quartz" not in _everything_kept(w)


def test_a_note_back_for_a_sealed_one_is_sealed(w) -> None:
    handoff_id = _sealed_and_back(w)
    ask = {"id": handoff_id}
    for box in (NAMED, seal.PREFIX + NAMED + " it", seal.PREFIX, "", None, 5):
        assert w.laptop.no("again", **ask, turn=1, box=box) == "invalid_input"
    assert w.no(OWNER_EMAIL, "send_back", handoff_id, NAMED, 1) == "invalid_input"
    page = w.ada.page.get(f"/handoffs/{handoff_id}").text
    assert "What should change?" not in page and f"botrbac handoff again {handoff_id}" in page
    box = seal.PREFIX + "REVG"
    assert w.laptop.ask("again", **ask, turn=1, box=box)["turn"] == 2
    ((note),) = w.desk.ask("show", **ask)["sent_back"]
    assert note["box"] == box and "note" not in note
    page = w.ada.page.get(f"/handoffs/{handoff_id}").text
    assert box not in page and f"botrbac handoff messages {handoff_id}" in page
    # And one that is not sealed takes no box.
    plain = w.laptop.create("desk")
    w.desk.ask("accept", id=plain, turn=1)
    w.desk.give(plain)
    assert w.laptop.no("again", id=plain, turn=1, box=box) == "invalid_input"


def test_to_another_person_a_sealed_note_waits(w) -> None:
    handoff_id, _ = _sealed(w, w.laptop, w.eves, EVE)
    _send(w, handoff_id)
    w.eves.ask("accept", id=handoff_id, turn=1)
    box = seal.PREFIX + "QUJD"
    w.eves.ask("part", id=handoff_id, turn=1, direction="back", seq=1, data=box)
    w.eves.ask("return", id=handoff_id, turn=1, parts=1, size=len(box))
    w.by(EVE, "release_result", handoff_id)
    assert w.laptop.ask("again", id=handoff_id, turn=1, box=box)["approve_url"]
    page = w.ada.page.get(f"/handoffs/{handoff_id}").text
    assert box not in page and "Only the two computers can read this." in page
    (held,) = w.by(OWNER_EMAIL, "view", handoff_id)["held"]
    w.by(OWNER_EMAIL, "send_held", handoff_id, held["id"])
    assert w.eves.ask("show", id=handoff_id)["sent_back"][0]["box"] == box


def test_keys_are_for_the_two_ends_of_a_live_handoff(w) -> None:
    def keys(who: Computer, other: Computer) -> int:
        return who.send("keys", terminal_id=other.id).status_code

    assert keys(w.laptop, w.desk) == 200  # one person's own
    assert keys(w.laptop, w.eves) == keys(w.eves, w.laptop) == 404
    handoff_id, _ = _sealed(w, w.laptop, w.eves, EVE)
    # The draft names it, and tells its receiver nothing.
    assert (keys(w.laptop, w.eves), keys(w.eves, w.laptop)) == (200, 404)
    _send(w, handoff_id)
    assert (keys(w.laptop, w.eves), keys(w.eves, w.laptop)) == (200, 200)
    assert keys(w.desk, w.eves) == keys(w.eves, w.desk) == 404
    w.eves.ask("decline", id=handoff_id)
    assert keys(w.laptop, w.eves) == keys(w.eves, w.laptop) == 404


def test_a_computer_of_somebody_else_cannot_be_found_out(w) -> None:
    carols = Computer(w, w.third(), "carol-pc")
    body, _ = w.laptop.fields(EVE)
    said = [
        w.laptop.send("create", **body | {"to": to, "to_terminal": terminal}).text
        for to, terminal in (
            (EVE, "t_" + "0" * 16),  # not there
            (EVE, carols.id),  # another person's
            (CAROL, carols.id),  # right, and not paired
        )
    ]
    assert len(set(said)) == 1 and "invalid_input" in said[0]
    for to in (w.laptop.id, w.eves.id, "nowhere", OWNER_EMAIL, "", w.ada.grants["Ada Claude"]):
        assert w.laptop.no("create", **body | {"to": to}) == "invalid_input"


def test_code_that_one_computer_takes_by_itself(w) -> None:
    w.run_free()
    limits = {"reads": 1, "changes": 1, "hours": 72, "open": 1}
    _rule(w, EVE, True, accept_with=w.eves.id, limits=limits)
    first, second = w.laptop.create(EVE), w.laptop.create(EVE, _other())
    _send(w, first)
    _send(w, second)
    assert w.state(first) == "accepted" and w.state(second) == "offered"
    seen = w.eves.ask("show", id=first)
    assert seen["auto_accepted"] is True and seen["mode"] == "free"
    assert w.eves.give(first)["state"] == "returned"  # with no tap
    longer = w.laptop.create(EVE, _other(), ends_at=int(w.book.clock()) + 5 * 24 * HOUR)
    _send(w, longer)
    assert w.state(longer) == "offered"


def test_sizes_and_kinds_of_a_request(w) -> None:
    body, _ = w.laptop.fields("desk")
    for wrong in (
        {"title": "x" * (MAX_TITLE + 1)},
        {"parts": 16},
        {"parts": True},
        {"parts": 0},
        {"size": 6 * 1024 * 1024},
        {"sealed": "no"},
        {"kind": "files"},
        {"files": []},
        {"files": [{"path": "../up", "change": "added"}]},
        {"files": [{"path": "a\x1b[2J", "change": "added"}]},
        {"ends_at": 5},
        {"ends_at": int(w.book.clock()) + 31 * 24 * HOUR},
        {"limits": {"messages": 10**9}},
    ):
        assert w.laptop.no("create", **body | wrong) == "invalid_input", wrong
    assert w.laptop.ask("list")["handoffs"] == []


def test_a_draft_that_changed_receiver_is_not_sent_by_the_old_ones_rule(w: World) -> None:
    """Send without asking is on for Eve only. While the last piece is being read, the person
    changes the draft to somebody else, which needs a tap."""
    carol = w.third()
    _pair(w.app, OWNER_EMAIL, CAROL)
    _rule(w, OWNER_EMAIL, on=False, send_without_asking=True)
    laptop = Computer(w, w.ada, "Laptop")
    begin, seen = w.book.begin_limits, []

    def meanwhile(record) -> None:
        begin(record)
        if not seen:
            seen.append(record["id"])
            w.by(OWNER_EMAIL, "change_draft", record["id"], {"to": carol.email})

    w.book.begin_limits = meanwhile
    with contextlib.suppress(AssertionError):  # refusing is fine
        laptop.create(EVE)
    record = w.book.book.get(seen[0])
    assert record["to"]["email"] != CAROL or record["state"] == "draft"


def test_each_kind_of_token_works_only_where_it_belongs(w: World) -> None:
    laptop, desk = Computer(w, w.ada, "Laptop"), Computer(w, w.eve, "Desk")
    spare = Computer(w, w.eve, "Spare")
    handoff_id = laptop.create(EVE)
    piece = {"id": handoff_id, "turn": 1, "direction": "out", "seq": 1}
    assert desk.no("get_part", **piece) == "not_found"  # a draft is not there
    w.send(handoff_id)
    assert desk.ask("get_part", **piece)["data"]
    desk.ask("accept", id=handoff_id, turn=1)
    assert spare.no("get_part", **piece) == "not_found"
    assert spare.no("show", id=handoff_id) == "not_found"
    desk_said = ask(w.eve.page, "events/poll", desk.token, name="handoff.offered")
    assert "result" not in desk_said
    for sent in (w.eve.tokens["Eve Claude"], desk.token):
        r = w.eve.page.post(
            "/api/terminal/handoffs/show",
            json={"id": handoff_id},
            headers={"Authorization": f"Bearer {sent}"},
        )
        assert r.status_code in (400, 401, 403)
    # An assistant of the same person is not the computer, and the other way round.
    assert w.eve.refused("Eve Claude", "get_handoff", handoff_id=handoff_id)["error"] == "not_found"
    files = w.open("read")
    assert desk.no("show", id=files) == "not_found"
    # Taken off the account, the computer gets nothing on its next request.
    w.app.state.dashboard.terminal.terminals.revoke(EVE, desk.id)
    assert desk.send("get_part", **piece).status_code == 401
    assert w.state(handoff_id) == "cancelled"


def test_the_last_piece_twice_at_once_keeps_the_place_taken(w: World, monkeypatch) -> None:
    ada, eve = Computer(w, w.ada, "ada-pc"), Computer(w, w.eve, "eve-pc")
    _rule(w, OWNER_EMAIL, on=True, send_without_asking=True)
    numbers = {"reads": 1, "changes": 1, "hours": 100, "open": 2}
    _rule(w, EVE, on=True, accept_with=eve.id, limits=numbers)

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

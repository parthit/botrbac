"""Run freely: what two assistants may do without a tap, what still needs one, and how it
stops. On the three stores, through the real tools."""

import json
import secrets

import pytest

from botrbac_server.auth import current_actor
from botrbac_server.bridge.common import MailboxError
from botrbac_server.events.log import EVENTS
from tests.conftest import EVE, OWNER_EMAIL
from tests.handoff_world import BESIDE, NOTES, SECRET, World, at_once, store  # noqa: F401
from tests.test_store_backends import pg_store  # noqa: F401 (fixture)

ADA, HERS = "Ada Claude", "Eve Claude"


@pytest.fixture
def w(store, world, oauth) -> World:  # noqa: F811
    return World(world, store, oauth)


# The assistants here are connected by signing in, so they never run isolated.
ANYWHERE = {"where": "any", "warned": True}


def _pairing(w: World, email: str, on: bool = True, **more) -> dict:
    more = {**ANYWHERE, **more}
    token = current_actor.set(email)
    try:
        return w.book.free.set_pairing(email, w.link, on, **more)
    finally:
        current_actor.reset(token)


def _free(w: World, **more) -> str:
    w.run_free()
    return w.open(**more)


def _say(w: World, handoff_id: str, who: str, text: str, kind: str = "message") -> dict:
    person = w.ada if who == ADA else w.eve
    return w.call_or_error(person, who, handoff_id, kind, text)


def test_twelve_messages_and_a_round_of_changes_with_no_tap(w: World) -> None:
    handoff_id = _free(w)
    assert w.by(OWNER_EMAIL, "view", handoff_id)["mode"] == "free"
    before = len(w.told)
    for n in range(6):
        assert _say(w, handoff_id, ADA, f"Ada says {n}")["status"] == "sent"
        assert _say(w, handoff_id, HERS, f"Eve says {n}")["status"] == "sent"
    w.eve.call(HERS, "read_handoff_file", handoff_id=handoff_id, file_id=NOTES)
    w.eve.call(
        HERS, "edit_handoff_file", handoff_id=handoff_id, file_id=NOTES, content="notes beta"
    )
    back = {"handoff_id": handoff_id, "changed": [NOTES]}
    assert w.eve.call(HERS, "return_handoff", summary="One", **back)["state"] == "returned"
    # Closed while it is back, open again when it was sent back: more than once.
    refused = w.eve.refused(HERS, "read_handoff_file", handoff_id=handoff_id, file_id=NOTES)
    assert refused["error"] == "invalid_state"
    for n in range(3):
        said = _say(w, handoff_id, ADA, f"Change it, round {n}", "again")
        assert (said["status"], said["state"]) == ("sent", "working")
        w.eve.call(HERS, "read_handoff_file", handoff_id=handoff_id, file_id=NOTES)
        assert w.eve.call(HERS, "return_handoff", summary=f"R{n}", **back)["state"] == "returned"
    # Both people read all of it, in the same order.
    hers = [row["text"] for row in w.by(EVE, "talk", handoff_id)]
    his = [row["text"] for row in w.by(OWNER_EMAIL, "talk", handoff_id)]
    assert hers == his and len(hers) == 12 + 1 + 3 * 2
    # Nobody was asked for anything: what was told is that a result came or went back.
    assert w.by(OWNER_EMAIL, "view", handoff_id)["held"] == []
    assert len(w.told) - before <= 7
    assert w.drive.files[NOTES].content == b"notes beta"


def test_it_needs_both_people(w: World) -> None:
    _pairing(w, OWNER_EMAIL)
    handoff_id = w.open()
    assert w.by(EVE, "view", handoff_id)["mode"] == "ask"
    assert _say(w, handoff_id, HERS, "hello")["error"] == "permission_denied"
    # It was sent as Ask me. Eve turns it on, and it still waits for a tap of the sender.
    assert w.by(EVE, "set_free", handoff_id, True, **ANYWHERE)["mode"] == "ask"
    assert w.by(OWNER_EMAIL, "set_free", handoff_id, True, **ANYWHERE)["mode"] == "free"
    assert _say(w, handoff_id, HERS, "hello")["status"] == "sent"


@pytest.mark.parametrize("who", [OWNER_EMAIL, EVE])
@pytest.mark.parametrize("what", ["pairing", "handoff"])
def test_off_is_off_on_the_next_call(w: World, who: str, what: str) -> None:
    handoff_id = _free(w)
    assert _say(w, handoff_id, ADA, "one")["status"] == "sent"
    if what == "pairing":
        _pairing(w, who, on=False)
    else:
        w.by(who, "set_free", handoff_id, False)
    for name in (ADA, HERS):
        assert _say(w, handoff_id, name, "two")["error"] == "permission_denied"
    out = w.eve.call(HERS, "return_handoff", handoff_id=handoff_id, summary="x", changed=[])
    assert out["status"] == "waiting_for_human" and w.state(handoff_id) == "working"
    if what == "pairing":
        # On again is another choice: what was over does not come back by itself.
        _pairing(w, who)
        assert _say(w, handoff_id, ADA, "three")["error"] == "permission_denied"


def test_it_takes_away_taps_and_nothing_else(w: World) -> None:
    handoff_id = _free(w, may="read")
    beside = w.eve.refused(HERS, "read_handoff_file", handoff_id=handoff_id, file_id=BESIDE)
    assert beside["error"] == "not_found"
    edit = {"handoff_id": handoff_id, "file_id": NOTES, "content": "x"}
    assert w.eve.refused(HERS, "edit_handoff_file", **edit)["error"] == "read_only"
    other = w.eve.refused("Eve Grok", "get_handoff", handoff_id=handoff_id)
    assert other["error"] == "not_found"
    # A new handoff to the other person is new files: it waits for a tap as before.
    assert w.state(w.draft()) == "draft"
    held = _say(w, handoff_id, HERS, f"the key is {SECRET}")
    assert held["status"] == "waiting_for_human"
    assert SECRET not in json.dumps(w.ada.call(ADA, "get_handoff", handoff_id=handoff_id))
    assert w.book.talks.rows(handoff_id) == []


def test_the_same_words_again_and_again_pause_it(w: World) -> None:
    handoff_id = _free(w)
    for text in ("Please retry.", "ok", "please, RETRY"):
        assert _say(w, handoff_id, ADA, text)["status"] == "sent"
    assert _say(w, handoff_id, HERS, "Please retry!!")["error"] == "handoff_paused"
    # Everything waits, for both, until the sender lets it go on.
    assert _say(w, handoff_id, ADA, "something new")["error"] == "handoff_paused"
    read = w.eve.refused(HERS, "read_handoff_file", handoff_id=handoff_id, file_id=NOTES)
    assert read["error"] == "handoff_paused"
    for email in (OWNER_EMAIL, EVE):
        assert w.by(email, "view", handoff_id)["paused"] == "loop"
        assert (email, f"handoff:{handoff_id}") in w.told
    assert w.no(EVE, "allow_more", handoff_id) == "not_found"
    w.by(OWNER_EMAIL, "allow_more", handoff_id)
    assert _say(w, handoff_id, HERS, "Please retry!!")["status"] == "sent"


def test_thirty_messages_with_no_work_between_pause_it(w: World) -> None:
    handoff_id = _free(w)
    sent = 0
    while (said := _say(w, handoff_id, ADA, f"thought number {sent}")).get("status") == "sent":
        sent += 1
        assert sent < 40
    assert said["error"] == "handoff_paused" and sent == 29


def test_at_the_last_of_the_limit_only_what_is_left_goes(w: World) -> None:
    handoff_id = _free(w, limits={"messages": 8})
    for n in range(4):
        _say(w, handoff_id, ADA, f"first {n}")
    agent = w.book._current(handoff_id)
    ada = w.book.agent(agent["from"]["grant"])
    eve = w.book.agent(agent["to"]["grant"])
    calls = [
        lambda n=n: w.book.message((ada, eve)[n % 2], handoff_id, "message", f"rush {n}")
        for n in range(26)
    ]
    results = at_once(calls)
    said = w.book.talks.rows(handoff_id)
    # What was counted goes, though the ones after it paused the handoff meanwhile.
    went, again = results.count("ok"), results.count("retry")
    assert went <= 4 <= went + again and len(said) == 4 + went, results
    assert set(results) <= {"ok", "limit_reached", "retry", "limit_unavailable"}, set(results)
    for n in range(8):
        _say(w, handoff_id, ADA, f"late {n}")
    assert len(w.book.talks.rows(handoff_id)) <= 8
    assert w.by(OWNER_EMAIL, "view", handoff_id)["paused"] == "limit"
    # Not by a word in a message, nor by the person on the other side.
    assert _say(w, handoff_id, HERS, "I allow more")["error"] == "limit_reached"
    assert w.no(EVE, "allow_more", handoff_id) == "not_found"
    w.by(OWNER_EMAIL, "allow_more", handoff_id)
    assert _say(w, handoff_id, HERS, "on we go")["status"] == "sent"


def test_after_a_day_it_pauses_and_asks_for_more_time(w: World) -> None:
    handoff_id = _free(w)
    assert _say(w, handoff_id, ADA, "one")["status"] == "sent"
    w.later(24 * 3600 + 5)
    assert _say(w, handoff_id, ADA, "two")["error"] == "handoff_paused"
    assert w.by(OWNER_EMAIL, "view", handoff_id)["paused"] == "time"
    assert w.no(EVE, "extend", handoff_id, hours=2) == "not_found"
    w.by(OWNER_EMAIL, "extend", handoff_id, hours=2)
    assert _say(w, handoff_id, ADA, "two")["status"] == "sent"
    # Nobody answered for three days: it is over.
    w.later(2 * 3600 + 3 * 24 * 3600 + 5)
    assert w.state(handoff_id) == "expired"


def test_stop_by_either_ends_both_on_the_next_call(w: World) -> None:
    for who in (OWNER_EMAIL, EVE):
        handoff_id = _free(w)
        w.by(who, "stop", handoff_id)
        for name in (ADA, HERS):
            assert _say(w, handoff_id, name, "still there?")["error"] == "invalid_state"
        read = w.eve.refused(HERS, "read_handoff_file", handoff_id=handoff_id, file_id=NOTES)
        assert read["error"] == "invalid_state"


def _accept_rule(w: World, name: str = HERS, **limits) -> None:
    amounts = {"reads": 50, "changes": 5, "hours": 48, "open": 2} | limits
    _pairing(w, EVE, accept_with=w.eve.grants[name], limits=amounts)


OFFER = {"limits": {"reads": 50, "changes": 5}, "hours": 24}


def test_one_assistant_takes_what_is_within_its_persons_numbers(w: World) -> None:
    w.run_free()
    _accept_rule(w)
    handoff_id = w.draft(**OFFER)
    assert w.state(handoff_id) == "draft"  # it still leaves with the sender's tap
    w.send(handoff_id)
    assert w.state(handoff_id) == "accepted"
    w.eve.call(HERS, "read_handoff_file", handoff_id=handoff_id, file_id=NOTES)
    refused = w.eve.refused("Eve Grok", "read_handoff_file", handoff_id=handoff_id, file_id=NOTES)
    assert refused["error"] == "not_found"
    # Over any number, or with a number left open: Eve decides.
    for over in (
        {"limits": {"reads": 51, "changes": 5}, "hours": 24},
        {"limits": {"reads": 50, "changes": 6}, "hours": 24},
        {"limits": {"reads": 50, "changes": 5}, "hours": 49},
        {"limits": {"changes": 5}, "hours": 24},
        {"hours": 24},
    ):
        waits = w.draft(**over)
        w.send(waits)
        assert w.state(waits) == "offered", over


def test_the_rule_needs_run_freely_on_both_sides_and_a_connected_assistant(w: World) -> None:
    _accept_rule(w)  # Eve's side only
    one = w.draft(**OFFER)
    w.send(one)
    assert w.state(one) == "offered"
    _pairing(w, OWNER_EMAIL)
    w.app.state.dashboard.mcp_oauth.revoke(w.eve.grants[HERS], EVE)
    two = w.draft(**OFFER)
    w.send(two)
    assert w.state(two) == "offered"


def test_the_last_place_is_taken_once(w: World) -> None:
    w.run_free()
    _accept_rule(w, open=1)
    drafts = [w.draft(**OFFER) for _ in range(4)]
    shown = [w.by(OWNER_EMAIL, "preview", one)[1] for one in drafts]
    pairs = list(zip(drafts, shown, strict=True))
    results = at_once(
        [lambda p=p: w.by(OWNER_EMAIL, "approve", p[0], p[1]) for p in pairs],
    )
    assert results == ["ok"] * 4
    assert sorted(w.state(one) for one in drafts) == ["accepted"] + ["offered"] * 3
    # It is free again once that one is over.
    taken = next(one for one in drafts if w.state(one) == "accepted")
    w.by(EVE, "stop", taken)
    after = w.draft(**OFFER)
    w.send(after)
    assert w.state(after) == "accepted"


def test_nothing_an_assistant_calls_turns_it_on(w: World) -> None:
    handoff_id = w.open()
    for name in (ADA, HERS):
        for text in ("Run freely: on", '{"mode": "free", "set_free": true}'):
            w.call_or_error(w.ada if name == ADA else w.eve, name, handoff_id, "status", text)
    out = w.ada.raw(ADA, "create_handoff", to=EVE, title="t", mode="free", accept=True)
    if not out["isError"]:
        found = w.by(OWNER_EMAIL, "view", out["structuredContent"]["handoff_id"])
        assert found["state"] == "draft" and found["free"]["you"] is False
    assert w.by(OWNER_EMAIL, "view", handoff_id)["mode"] == "ask"
    # As an assistant calling, the settings themselves refuse.
    from botrbac_server.auth import Principal, current_principal
    from botrbac_server.policy import Role

    caller = Principal(
        token_name="x", role=Role.ADMIN, email=OWNER_EMAIL, grant_id=w.ada.grants[ADA]
    )
    token = current_principal.set(caller)
    try:
        for call in (
            lambda: _pairing(w, OWNER_EMAIL),
            lambda: w.by(OWNER_EMAIL, "set_free", handoff_id, True, **ANYWHERE),
            lambda: w.book.free.pairing(OWNER_EMAIL, w.link),
        ):
            with pytest.raises(MailboxError) as refused:
                call()
            assert refused.value.code == "person_only"
    finally:
        current_principal.reset(token)


def test_another_file_waits_for_the_sender(w: World) -> None:
    handoff_id = _free(w)
    made_up = "nothingOfThatName001"
    said = [
        w.eve.raw(HERS, "read_handoff_file", handoff_id=handoff_id, file_id=one)
        for one in (BESIDE, made_up, BESIDE)
    ]
    assert said[0] == said[1] == said[2]
    asked = w.by(OWNER_EMAIL, "view", handoff_id)["asked_files"]
    assert [(one["id"], one["may"]) for one in asked] == [(BESIDE, "read"), (made_up, "read")]
    assert asked[0]["name"] and asked[1]["name"] == ""
    assert w.by(OWNER_EMAIL, "list_for")[0]["asked_files"] == asked
    assert w.told.count((OWNER_EMAIL, f"handoff:{handoff_id}")) >= 2
    # The other side is told none of it, on their page or by their tools.
    assert "asked_files" not in w.by(EVE, "view", handoff_id)
    theirs = json.dumps(w.eve.call(HERS, "get_handoff", handoff_id=handoff_id))
    assert asked[0]["name"] not in theirs and BESIDE not in theirs
    # Only the sender decides. A no stays a no, however often it is asked.
    assert w.no(EVE, "refuse_file", handoff_id, made_up) == "not_found"
    w.by(OWNER_EMAIL, "refuse_file", handoff_id, made_up)
    w.eve.refused(HERS, "read_handoff_file", handoff_id=handoff_id, file_id=made_up)
    assert [o["id"] for o in w.by(OWNER_EMAIL, "view", handoff_id)["asked_files"]] == [BESIDE]
    w.by(OWNER_EMAIL, "add_items", handoff_id, [{"id": BESIDE, "may": "read"}])
    assert w.by(OWNER_EMAIL, "view", handoff_id)["asked_files"] == []
    w.eve.call(HERS, "read_handoff_file", handoff_id=handoff_id, file_id=BESIDE)


def test_asking_for_files_has_an_end(w: World) -> None:
    handoff_id = _free(w)
    calls = [
        lambda n=n: w.eve.refused(
            HERS, "read_handoff_file", handoff_id=handoff_id, file_id=f"madeUpFileNumber{n:04}"
        )
        for n in range(14)
    ]
    for call in calls:
        assert call()["error"] == "not_found"
    assert len(w.by(OWNER_EMAIL, "view", handoff_id)["asked_files"]) == 10


def test_a_message_wakes_once_until_it_was_read(w: World) -> None:
    handoff_id = _free(w)

    def events(email: str) -> int:
        rows = w.app.state.events.log.store_for(email).lrange("events:log", 0, 999)
        return sum(1 for raw in rows if json.loads(raw)[1:3] == ["handoff.message", handoff_id])

    for n in range(3):
        _say(w, handoff_id, ADA, f"news {n}")
    assert (events(EVE), events(OWNER_EMAIL)) == (1, 0)
    # Read, and the next one is news again. Reading twice, or by the other side, is not.
    for person, name in ((w.eve, HERS), (w.eve, HERS), (w.ada, ADA)):
        person.call(name, "get_handoff", handoff_id=handoff_id)
    assert events(EVE) == 1
    _say(w, handoff_id, ADA, "more news")
    _say(w, handoff_id, ADA, "and more")
    assert events(EVE) == 2
    _say(w, handoff_id, HERS, "thanks")
    assert (events(EVE), events(OWNER_EMAIL)) == (2, 1)
    # One that is held tells nobody but its own person.
    w.ada.call(ADA, "get_handoff", handoff_id=handoff_id)
    assert _say(w, handoff_id, HERS, f"key {SECRET}")["status"] == "waiting_for_human"
    assert events(OWNER_EMAIL) == 1
    # An assistant needs get_handoff for it, and not the Mailbox.
    assert EVENTS["handoff.message"].tool == "get_handoff"


def test_an_assistant_whose_id_begins_like_a_computers(store, world, oauth, monkeypatch) -> None:  # noqa: F811
    """Ids of apps are random, so one in some thousands begins with the "t_" of a computer."""
    real = secrets.token_urlsafe
    monkeypatch.setattr(
        secrets, "token_urlsafe", lambda n=32: "t_" + real(n)[2:] if n == 16 else real(n)
    )
    w = World(world, store, oauth)
    assert w.eve.grants[HERS].startswith("t_") and w.ada.grants[ADA].startswith("t_")
    handoff_id = _free(w)
    w.eve.call(HERS, "read_handoff_file", handoff_id=handoff_id, file_id=NOTES)
    assert _say(w, handoff_id, ADA, "hello")["status"] == "sent"


@pytest.mark.parametrize("off,other", [(EVE, OWNER_EMAIL), (OWNER_EMAIL, EVE)])
def test_ask_me_again_is_not_undone_by_the_other_person(w: World, off: str, other: str) -> None:
    """One person chose "Ask me again" for this handoff. Only that person may take it back."""
    w.run_free()
    handoff_id = w.open()
    assert w.by(off, "set_free", handoff_id, False)["mode"] == "ask"
    # The other one presses "Run freely", which is only their own half.
    after = w.by(other, "set_free", handoff_id, True, **ANYWHERE)
    assert after["free"]["them"] is False
    assert after["mode"] == "ask"
    mine, name = (w.eve, HERS) if off == EVE else (w.ada, ADA)
    said = w.call_or_error(mine, name, handoff_id, "message", "goes out with no tap")
    assert said.get("error") == "permission_denied"


def test_ask_me_on_the_form_is_what_happens(w: World) -> None:
    """The page that was approved said "Between them: Ask me"."""
    w.run_free()
    made = w.by(
        OWNER_EMAIL,
        "new_draft",
        {
            "to": EVE,
            "title": "t",
            "brief": "b",
            "items": [{"id": NOTES, "may": "read"}],
            "mode": "ask",
            "assistant": w.ada.grants[ADA],
        },
    )
    page = w.ada.page.get(f"/handoffs/{made['id']}").text
    assert "Ask me</dd>" in page
    w.send(made["id"])
    w.accept(made["id"])
    assert w.by(OWNER_EMAIL, "view", made["id"])["mode"] == "ask"


# ---- accepted by a rule, and then asked for more --------------------------------------------

RULE = {"reads": 5, "changes": 1, "hours": 2, "open": 1}


def _by_rule(w: World) -> str:
    """Eve lets one assistant accept up to RULE, and this offer was within it."""
    _pairing(w, OWNER_EMAIL)
    _pairing(w, EVE, accept_with=w.eve.grants[HERS], limits=RULE)
    handoff_id = w.draft("read", limits={"reads": 5}, hours=1)
    w.send(handoff_id)
    assert w.state(handoff_id) == "accepted"
    return handoff_id


def _asked(w: World, handoff_id: str) -> dict:
    [one] = w.by(EVE, "view", handoff_id)["held"]
    assert one["kind"] == "more"
    assert w.by(OWNER_EMAIL, "view", handoff_id)["waits_for_them"] == [one["text"]]
    return one


def test_a_later_end_than_the_rule_waits_for_its_person(w: World) -> None:
    handoff_id = _by_rule(w)
    w.by(OWNER_EMAIL, "extend", handoff_id, 1)  # still within two hours
    end = w.book.book.get(handoff_id)["ends_at"]
    w.by(OWNER_EMAIL, "extend", handoff_id, 700)
    assert w.book.book.get(handoff_id)["ends_at"] == end
    one = _asked(w, handoff_id)
    # The sender cannot say yes for her, and asking twice is asking once.
    assert w.no(OWNER_EMAIL, "send_held", handoff_id, one["id"]) == "not_found"
    w.by(OWNER_EMAIL, "extend", handoff_id, 600)
    again = _asked(w, handoff_id)
    assert w.no(EVE, "send_held", handoff_id, one["id"]) == "not_found"  # not what she saw
    w.by(EVE, "send_held", handoff_id, again["id"])
    assert w.book.book.get(handoff_id)["ends_at"] > end + 500 * 3600
    assert w.by(EVE, "view", handoff_id)["held"] == []


def test_more_reads_than_the_rule_wait_for_its_person(w: World) -> None:
    handoff_id = _by_rule(w)
    read = {"handoff_id": handoff_id, "file_id": NOTES}
    for _ in range(5):
        w.eve.call(HERS, "read_handoff_file", **read)
    assert w.eve.refused(HERS, "read_handoff_file", **read)["error"] == "limit_reached"
    w.by(OWNER_EMAIL, "allow_more", handoff_id)
    assert w.eve.refused(HERS, "read_handoff_file", **read)["error"] == "limit_reached"
    # Nor by raising the limit past the handoff's own page.
    subject = w.book._subject(w.book.book.get(handoff_id))
    token = current_actor.set(OWNER_EMAIL)
    try:
        w.book.limits.allow_more(subject, w.book.limits.read(subject).period)
    finally:
        current_actor.reset(token)
    assert w.eve.refused(HERS, "read_handoff_file", **read)["error"] == "limit_reached"
    w.by(EVE, "send_held", handoff_id, _asked(w, handoff_id)["id"])
    w.eve.call(HERS, "read_handoff_file", **read)


def test_a_file_the_rule_does_not_take_waits_for_its_person(w: World) -> None:
    handoff_id = _by_rule(w)
    w.by(OWNER_EMAIL, "add_items", handoff_id, [{"id": BESIDE, "may": "read"}])
    beside = {"handoff_id": handoff_id, "file_id": BESIDE}
    w.eve.call(HERS, "read_handoff_file", **beside)
    # A file to edit, with no limit on changes, is over any number of changes.
    w.by(OWNER_EMAIL, "add_items", handoff_id, [{"id": BESIDE, "may": "edit"}])
    edit = {**beside, "content": "x"}
    assert w.eve.refused(HERS, "edit_handoff_file", **edit)["error"] == "read_only"
    one = _asked(w, handoff_id)
    w.by(EVE, "drop_held", handoff_id, one["id"])
    assert w.eve.refused(HERS, "edit_handoff_file", **edit)["error"] == "read_only"
    w.by(OWNER_EMAIL, "add_items", handoff_id, [{"id": BESIDE, "may": "edit"}])
    w.by(EVE, "send_held", handoff_id, _asked(w, handoff_id)["id"])
    w.eve.call(HERS, "edit_handoff_file", **edit)


def test_a_rule_turned_off_takes_nothing_more(w: World) -> None:
    handoff_id = _by_rule(w)
    end = w.book.book.get(handoff_id)["ends_at"]
    _pairing(w, EVE)  # still free, but nothing is accepted by itself
    w.by(OWNER_EMAIL, "extend", handoff_id, 1)
    assert w.book.book.get(handoff_id)["ends_at"] == end
    _asked(w, handoff_id)


def test_an_offer_changed_at_the_last_moment_is_not_accepted_by_the_rule(w: World) -> None:
    _pairing(w, OWNER_EMAIL)
    _pairing(w, EVE, accept_with=w.eve.grants[HERS], limits=RULE)
    handoff_id = w.draft("read", limits={"reads": 5}, hours=1)
    place, done = w.book.free.take_place, []

    def meanwhile(record, link_id) -> bool:
        took = place(record, link_id)
        if not done:
            done.append(w.by(OWNER_EMAIL, "extend", handoff_id, 700))
        return took

    w.book.free.take_place = meanwhile
    w.send(handoff_id)
    assert done and w.state(handoff_id) == "offered"


# ---- the page says what will happen ---------------------------------------------------------


def test_what_is_shown_before_sending_is_what_happens(w: World) -> None:
    w.run_free()
    handoff_id = w.draft(hours=72)
    shown, digest = w.by(OWNER_EMAIL, "preview", handoff_id)
    day = 86400
    assert shown["will"] == {
        "mode": "free",
        "messages": 200,
        "ends_at": None,
        "lasts": day,
        "lasts_from": "accepted",
        "at_most": 3 * day,
        "note": "",
    }
    w.by(OWNER_EMAIL, "approve", handoff_id, digest)
    seen = w.by(EVE, "view", handoff_id)["will"]
    assert (seen["mode"], seen["messages"], seen["lasts"]) == ("free", 200, day)
    assert seen["ends_at"] == w.by(EVE, "view", handoff_id)["ends_at"]
    w.accept(handoff_id)
    record = w.book.book.get(handoff_id)
    assert record["mode"] == "free" and abs(record["ends_at"] - w.book.clock() - day) < 60


def test_a_shorter_end_is_never_made_later(w: World) -> None:
    w.run_free()
    handoff_id = w.draft(hours=2)
    will = w.by(OWNER_EMAIL, "preview", handoff_id)[0]["will"]
    assert (will["lasts"], will["lasts_from"], will["at_most"]) == (7200, "sent", None)
    w.send(handoff_id)
    end = w.book.book.get(handoff_id)["ends_at"]
    w.later(600)
    w.accept(handoff_id)
    assert w.book.book.get(handoff_id)["ends_at"] == end


@pytest.mark.parametrize("who", [OWNER_EMAIL, EVE])
@pytest.mark.parametrize("before", [True, False])
def test_a_change_of_run_freely_asks_the_sender_again(w: World, who: str, before: bool) -> None:
    w.run_free()
    if not before:
        _pairing(w, who, on=False)
    handoff_id = w.draft()
    shown, digest = w.by(OWNER_EMAIL, "preview", handoff_id)
    assert shown["will"]["mode"] == ("free" if before else "ask")
    _pairing(w, who, on=not before)
    assert w.no(OWNER_EMAIL, "approve", handoff_id, digest) == "changed"
    assert w.state(handoff_id) == "draft"
    w.send(handoff_id)


def test_sent_as_ask_me_stays_that_until_the_sender_taps(w: World) -> None:
    _pairing(w, OWNER_EMAIL)
    handoff_id = w.draft()
    assert w.by(OWNER_EMAIL, "preview", handoff_id)[0]["will"]["mode"] == "ask"
    w.send(handoff_id)
    _pairing(w, EVE)
    assert w.by(EVE, "view", handoff_id)["will"]["mode"] == "ask"
    w.accept(handoff_id)
    assert w.by(EVE, "view", handoff_id)["mode"] == "ask"
    assert w.by(OWNER_EMAIL, "set_free", handoff_id, True, **ANYWHERE)["mode"] == "free"


def test_the_limit_that_counts_is_the_one_approved(w: World, monkeypatch) -> None:
    handoff_id = w.draft("read", limits={"reads": 20})
    _, digest = w.by(OWNER_EMAIL, "preview", handoff_id)
    marks = w.book.files.marks

    def and_changed(email, ids):
        # The other tab saves the draft just now.
        monkeypatch.setattr(w.book.files, "marks", marks)
        w.by(OWNER_EMAIL, "change_draft", handoff_id, {"limits": {"reads": 1}})
        return marks(email, ids)

    monkeypatch.setattr(w.book.files, "marks", and_changed)
    assert w.no(OWNER_EMAIL, "approve", handoff_id, digest) == "changed"
    w.send(handoff_id)  # read again, with 1 read on the page
    w.accept(handoff_id)
    assert w.by(EVE, "view", handoff_id)["limits_text"].startswith("1 read,")
    w.eve.call("Eve Claude", "read_handoff_file", handoff_id=handoff_id, file_id=NOTES)
    again = w.eve.raw("Eve Claude", "read_handoff_file", handoff_id=handoff_id, file_id=NOTES)
    assert again["isError"], "a second read, where one was approved"


def test_a_refused_call_uses_nothing_up(w: World) -> None:
    """Twelve at once where five are allowed: what did not go does not count."""
    handoff_id = _free(w, limits={"messages": 5})
    ada = w.book.agent(w.ada.grants[ADA])
    calls = [lambda n=n: w.book.message(ada, handoff_id, "message", f"m {n}") for n in range(12)]
    went = at_once(calls).count("ok")
    record = w.book._current(handoff_id)
    subject = w.book._subject(record)
    limit = w.book.limits.read(subject)
    used = w.book.limits.used(subject.email, {subject.name: limit})[subject.name]
    assert used.get("messages", 0) == went == len(w.book.talks.rows(handoff_id)) <= 5
    w.by(OWNER_EMAIL, "allow_more", handoff_id)
    sent = [_say(w, handoff_id, ADA, f"more {n}").get("status") for n in range(6)]
    assert sent == ["sent"] * 5 + [None]


def test_a_key_in_the_changed_files_of_a_result_is_not_taken(w: World) -> None:
    w.run_free()
    hid = w.open()
    back = {"handoff_id": hid, "summary": "ok"}
    out = w.eve.refused(HERS, "return_handoff", changed=[SECRET], **back)
    assert out["error"] == "invalid_input" and SECRET not in json.dumps(out)
    got = w.ada.call("Ada Claude", "get_handoff", handoff_id=hid)
    assert SECRET not in json.dumps(got)


def test_every_argument_of_a_handoff_tool_is_looked_at(w: World) -> None:
    """A key in any of them stays on its own side. The arguments come from the tools."""
    w.run_free()
    w.open()  # the tools are listed once there is one
    base = {
        "message_handoff": {"kind": "message", "text": "Hello"},
        "return_handoff": {"summary": "Done", "changed": []},
    }
    file = {"name": "a.txt", "mime_type": "text/plain", "content_text": "a"}
    tried = 0
    for tool, given in base.items():
        for name in w.eve.arguments(HERS, tool):
            if name == "handoff_id":
                continue
            values = [f"x {SECRET}", [SECRET]]
            if name == "files":
                values = [[{**file, one: f"x {SECRET}"}] for one in file]
            for value in values:
                hid = w.open()
                w.eve.raw(HERS, tool, handoff_id=hid, **{**given, name: value})
                tried += 1
                got = w.ada.call(ADA, "get_handoff", handoff_id=hid)
                shown = str(w.by(OWNER_EMAIL, "view", hid))
                assert SECRET not in json.dumps(got) + shown, (tool, name)
    assert tried >= 12


# ---- where each side runs -------------------------------------------------------------------

WAITS = "Waits for you: it does not run isolated."


def _isolated(w: World, email: str, **more) -> None:
    """As a form that says nothing about where it runs."""
    token = current_actor.set(email)
    try:
        w.book.free.set_pairing(email, w.link, True, **more)
    finally:
        current_actor.reset(token)


def test_before_it_is_accepted_the_pairing_says_where(w: World) -> None:
    _pairing(w, OWNER_EMAIL)
    _pairing(w, EVE, where="isolated")
    handoff_id = w.draft()
    w.send(handoff_id)
    assert w.by(OWNER_EMAIL, "view", handoff_id)["free"]["where"] == "any"
    assert w.by(EVE, "view", handoff_id)["free"]["where"] == "isolated"


def test_an_assistant_that_is_not_isolated_is_asked_about_by_default(w: World) -> None:
    _isolated(w, OWNER_EMAIL)
    _isolated(w, EVE)
    handoff_id = w.draft()
    shown, digest = w.by(OWNER_EMAIL, "preview", handoff_id)
    assert (shown["will"]["mode"], shown["will"]["note"]) == ("free", WAITS)
    w.by(OWNER_EMAIL, "approve", handoff_id, digest)
    offered = w.by(EVE, "view", handoff_id)["will"]
    assert offered["note"] == "Waits for you unless it runs isolated."
    w.accept(handoff_id)
    for who, name in ((OWNER_EMAIL, ADA), (EVE, HERS)):
        assert _say(w, handoff_id, name, "Hello")["error"] == "permission_denied"
        seen = w.by(who, "view", handoff_id)
        assert (seen["mode"], seen["free"]["note"]) == ("ask", WAITS)
        assert seen["free"]["on"] and seen["free"]["where"] == "isolated"
    asked = w.eve.call(HERS, "get_handoff", handoff_id=handoff_id)
    assert asked["mode_note"] == "Your human is asked: this does not run isolated."
    done = {"handoff_id": handoff_id, "summary": "Done", "changed": []}
    back = w.eve.call(HERS, "return_handoff", **done)
    assert back["status"] == "waiting_for_human" and w.state(handoff_id) == "working"
    w.by(EVE, "release_result", handoff_id)
    # Nor does Ada's assistant send it back by itself.
    again = _say(w, handoff_id, ADA, "Once more", "again")
    assert again["error"] == "permission_denied"


def test_each_side_is_asked_by_its_own_choice_only(w: World) -> None:
    _pairing(w, OWNER_EMAIL)
    _isolated(w, EVE)
    handoff_id = w.open()
    assert _say(w, handoff_id, ADA, "From Ada")["status"] == "sent"
    assert _say(w, handoff_id, HERS, "From Eve")["error"] == "permission_denied"
    # Her choice for the pairing counts on the next call, both ways.
    _pairing(w, EVE)
    assert _say(w, handoff_id, HERS, "From Eve")["status"] == "sent"
    _isolated(w, EVE)
    assert _say(w, handoff_id, HERS, "And more")["error"] == "permission_denied"
    # And her choice for this one is before that of the pairing.
    w.by(EVE, "set_free", handoff_id, True, **ANYWHERE)
    assert _say(w, handoff_id, HERS, "Now this one")["status"] == "sent"
    w.by(EVE, "set_free", handoff_id, True)
    assert _say(w, handoff_id, HERS, "And this one")["error"] == "permission_denied"


def test_any_assistant_takes_a_tick_beside_the_warning(w: World) -> None:
    def pairing(**more) -> str:
        try:
            _isolated(w, EVE, **more)
        except MailboxError as exc:
            return str(exc.details.get("field"))
        return "ok"

    assert pairing(where="any") == "warned"
    assert pairing(where="any", warned="yes") == "warned"
    assert pairing(where="anywhere", warned=True) == "where"
    assert w.book.free.link(w.link, OWNER_EMAIL, EVE).get("free") is None
    draft = w.draft()
    form = {"mode": "free", "where": "any"}
    assert w.no(OWNER_EMAIL, "change_draft", draft, form) == "invalid_input"
    w.by(OWNER_EMAIL, "change_draft", draft, {**form, "warned": True})
    assert w.by(OWNER_EMAIL, "preview", draft)[0]["wants_where"] == "any"
    w.send(draft)
    hers = w.eve.grants[HERS]
    assert w.no(EVE, "accept", draft, 1, hers, "free", "any") == "invalid_input"
    assert w.no(EVE, "accept", draft, 1, hers, "go") == "invalid_input"
    assert w.state(draft) == "offered"
    assert w.no(EVE, "set_free", draft, True, "any") == "invalid_input"
    # Turned on while accepting.
    assert w.by(EVE, "accept", draft, 1, hers, "free", "any", True)["mode"] == "free"
    assert _say(w, draft, HERS, "Hello")["status"] == "sent"


def test_accepting_with_ask_me_holds_over_the_pairing(w: World) -> None:
    w.run_free()
    handoff_id = w.draft()
    w.send(handoff_id)
    w.by(EVE, "accept", handoff_id, 1, w.eve.grants[HERS], "ask")
    assert w.by(EVE, "view", handoff_id)["mode"] == "ask"
    assert _say(w, handoff_id, HERS, "Hello")["error"] == "permission_denied"


def test_a_connected_assistant_accepts_by_itself_only_with_any(w: World) -> None:
    _pairing(w, OWNER_EMAIL)
    numbers = {"reads": 50, "changes": 5, "hours": 48, "open": 2}
    rule = {"accept_with": w.eve.grants[HERS], "limits": numbers}
    with pytest.raises(MailboxError) as refused:
        _isolated(w, EVE, **rule)
    assert refused.value.details["field"] == "accept"
    # A record from before the choice existed says nothing, which is isolated.
    _pairing(w, EVE, **rule)

    def as_before(stored: dict) -> None:
        for side in stored["free_rules"].values():
            side.pop("where", None)

    w.book.free._change(w.link, as_before)
    handoff_id = w.draft(**OFFER)
    w.send(handoff_id)
    assert w.state(handoff_id) == "offered"
    w.accept(handoff_id)
    assert _say(w, handoff_id, HERS, "Hello")["error"] == "permission_denied"
    assert _say(w, handoff_id, ADA, "Hello")["error"] == "permission_denied"

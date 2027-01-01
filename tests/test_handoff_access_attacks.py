"""Attacks on the shared list's page, on where Run freely may run, on what stays to be applied
after Accept result, and on the events of an assistant with Handoffs off."""

import re
import secrets

import pytest

from botrbac_server.auth import current_actor
from botrbac_server.handoffs.records import HandoffError
from botrbac_server.handoffs.shared import IN_VAIN
from botrbac_server.store import MemoryStore
from tests.conftest import EVE, OWNER_EMAIL
from tests.dash import csrf, post
from tests.handoff_world import NOTES, SECRET, Computer
from tests.test_events import ask
from tests.test_external_sharing import _pair
from tests.test_handoff_shared import ADA, FOR_ADA, GROK, HERS, HERS2, PAYROLL, Shared
from tests.test_multi_user import CAROL
from tests.test_shared_list_page import HALF, act, at, both_on, read, save

FULL = {"sandbox": True, "role": True, "network_limited": True}
DAY = 86_400


@pytest.fixture
def w(world, oauth) -> Shared:
    return Shared(world, MemoryStore(), oauth)


def _state(w: Shared) -> str:
    return str(w.by_list(OWNER_EMAIL, "setup")["state"])


# ---- the page ----------------------------------------------------------------------------


def test_a_third_person_learns_nothing_from_an_id(w: Shared) -> None:
    both_on(w)
    w.add(NOTES, title="Quartz plan")
    carol = w.third()
    real, none = carol.page.get(at(w)), carol.page.get("/handoffs/list/lnk_" + "x" * 16)
    assert real.status_code == none.status_code == 404
    assert "Quartz" not in real.text and EVE not in real.text and OWNER_EMAIL not in real.text
    raw = w.store.get(w.lists.key(w.link))
    for action in ("stop", "more", "file_yes", "again", "end", "held_send", "cancel"):
        act(w, carol, action)
    post(carol.page, at(w), **HALF, folder="proj", action="find")
    for grant in (w.ada.grants[ADA], w.eve.grants[HERS]):
        assert post(carol.page, at(w), **HALF, folder="proj", **{f"with:{grant}": "on"}).is_error
    assert w.store.get(w.lists.key(w.link)) == raw


def test_a_person_of_another_pairing_cannot_use_its_ids_here(w: Shared) -> None:
    """Eve is on both lists. What waits on one is not settled through the other."""
    both_on(w)
    carol = w.third()
    carol.add("Carol Claude", "editor", "tasks", "tasks_create", "tasks_claim")
    second = _pair(w.app, OWNER_EMAIL, CAROL)
    asked = w.add(PAYROLL)["task_id"]
    w.add(NOTES, title="Use this", detail=f"key {SECRET}")
    held = re.search(r'value="held_drop">.*?name="id" value="([^"]+)"', read(w, w.ada), re.S)[1]
    first, w.link = w.link, second
    half = {**HALF, f"with:{carol.grants['Carol Claude']}": "on"}
    assert save(w, w.ada).status_code == 303
    w.drive.add("carol-folder", "C", "application/vnd.google-apps.folder", ["root"], owner=CAROL)
    r = post(carol.page, at(w), **{**half, "folder": "carol-folder"})
    assert r.status_code == 303 and _state(w) == "on"
    raw = w.store.get(w.lists.key(first))
    for who in (w.ada, carol):
        for action in ("file_yes", "file_no", "again", "end", "cancel"):
            act(w, who, action, task=asked)
        for action in ("held_send", "held_drop"):
            act(w, who, action, id=held)
    assert w.store.get(w.lists.key(first)) == raw
    w.link = first
    page = read(w, w.ada)
    assert "A task asks for a file" in page and "Not sent yet" in page


def test_no_token_and_a_token_of_someone_else(w: Shared) -> None:
    both_on(w)
    raw = w.store.get(w.lists.key(w.link))
    theirs = csrf(w.eve.page)
    grant = w.ada.grants[ADA]
    form = {**HALF, "folder": "proj", f"with:{grant}": "on", "tasks_open": "3"}
    for more in ({}, {"csrf": ""}, {"csrf": theirs}):
        assert w.ada.page.post(at(w), data={**form, **more}).status_code == 403
        assert w.ada.page.post(f"{at(w)}/act", data={"action": "stop", **more}).status_code == 403
    assert w.ada.page.get(f"{at(w)}/act?action=stop").status_code in (404, 405)
    assert w.store.get(w.lists.key(w.link)) == raw


def test_the_wrong_side_and_forged_fields(w: Shared) -> None:
    pc = Computer(w, w.ada, "laptop")
    mine = w.ada.grants[ADA]
    for bad in (
        {f"with:{pc.id}": "on"},
        {f"with:{w.eve.grants[HERS]}": "on"},
        {"with:": "on"},
        {"folder": FOR_ADA},
        {"folder": "../proj"},
        {"folder": "x' or '1'='1"},
        {"may": "owner"},
        {"tasks_a_day": "999999"},
        {"warned": "true"},
    ):
        assert save(w, w.ada, **bad).status_code == 400, bad
    assert _state(w) == "off"
    # Fields that this form does not have say nothing for the other side.
    more = {"side": "b", "email": EVE, "them": "on", "on": "on", "grants": w.eve.grants[HERS]}
    assert save(w, w.ada, **more).status_code == 303
    assert _state(w) == "waiting"
    assert w.by_list(OWNER_EMAIL, "setup")["you"]["grants"] == [mine]


def test_what_is_shown_before_both_are_on(w: Shared) -> None:
    assert save(w, w.ada, tasks_open="13", reads="77").status_code == 303
    seen = read(w, w.eve) + w.eve.page.get("/inbox").text + w.eve.page.get("/sharing").text
    for secret in ("Projects", '"proj"', w.ada.grants[ADA], ADA, "77", "13"):
        assert secret not in re.sub(r'(csrf|nonce)="[^"]*"', "", seen) or secret in ("77", "13")
    form = seen[seen.index('id="half"') :]
    assert 'value="77"' not in form and 'value="13"' not in form
    # And after it is over the name is not told any more.
    assert save(w, w.eve).status_code == 303
    assert "Projects" in read(w, w.eve)
    act(w, w.eve, "stop")
    assert "Projects" not in read(w, w.eve)


def test_buttons_of_another_wait_do_not_lift_this_one(w: Shared) -> None:
    both_on(w)
    asked = w.add(PAYROLL)["task_id"]
    for action in ("file_yes", "again", "file_no", "end"):
        act(w, w.eve, action, task=asked)
    assert w.eve.raw(HERS, "claim_task", task_id=asked)["isError"]
    # One that got nowhere belongs to the person whose assistant added it.
    task = w.add(NOTES, title="Round and round")["task_id"]
    for _ in range(IN_VAIN):
        claim = w.eve.call(HERS, "claim_task", task_id=task)["claim"]
        w.eve.call(HERS, "release_task", task_id=task, claim=claim)
    w.eve.raw(HERS, "claim_task", task_id=task)
    for action in ("file_yes", "again"):
        act(w, w.eve, action, task=task)
    assert w.eve.raw(HERS, "claim_task", task_id=task)["isError"]
    # An open or a finished one is not opened again by a form.
    done = w.add(NOTES, title="Done one")["task_id"]
    claim = w.take(done)
    w.eve.call(HERS, "finish_task", task_id=done, claim=claim, result="Did it", changed=[])
    for who in (w.ada, w.eve):
        for action in ("again", "file_yes", "cancel"):
            act(w, who, action, task=done)
    assert w.eve.raw(HERS, "claim_task", task_id=done)["isError"]
    assert w.no_read(done)["error"] in ("lease_lost", "not_found")


# ---- where it runs -----------------------------------------------------------------------


def _pairing(w: Shared, email: str, on: bool = True, **more) -> None:
    token = current_actor.set(email)
    try:
        w.book.free.set_pairing(email, w.link, on, **more)
    finally:
        current_actor.reset(token)


ANYWHERE = {"where": "any", "warned": True}


def _says(w: Shared, who, name: str, handoff_id: str) -> str:
    out = w.call_or_error(who, name, handoff_id, "message", f"Hi {secrets.token_hex(4)}")
    return str(out.get("error") or out["status"])


def test_the_default_never_lifts_a_tap_for_a_hosted_assistant(w: Shared) -> None:
    _pairing(w, OWNER_EMAIL, **ANYWHERE)
    _pairing(w, EVE)
    one = w.open("read")
    assert _says(w, w.ada, ADA, one) == "sent"
    assert _says(w, w.eve, HERS, one) == "permission_denied"
    w.eve.call(HERS, "message_handoff", handoff_id=one, kind="question", text="May I?")
    assert "May I?" not in str(w.ada.call(ADA, "get_handoff", handoff_id=one))
    for forged in ({"where": "any"}, {"isolated": True}, {"where": "isolated", "warned": True}):
        out = w.eve.raw(
            HERS, "message_handoff", handoff_id=one, kind="message", text="Forged", **forged
        )
        assert out["isError"] or out["structuredContent"].get("status") != "sent"
    # Her own computer cannot say it for the assistant, nor can the sender's.
    for who in (w.eve, w.ada):
        pc = Computer(w, who, "pc")
        assert pc.no("where", id=one, isolated=True, checks=FULL) == "not_found"
    w.eve.call(HERS, "return_handoff", handoff_id=one, summary="All done", changed=[])
    assert w.state(one) == "working"
    assert "All done" not in str(w.by(OWNER_EMAIL, "view", one))


def test_any_needs_its_tick_everywhere(w: Shared) -> None:
    one = w.draft("read")
    for where, warned in (("any", False), ("any", "on"), ("any", 1), ("ANY", True), (None, True)):
        with pytest.raises(HandoffError):
            _pairing(w, EVE, where=where, warned=warned)
        assert w.no(OWNER_EMAIL, "set_free", one, True, where, warned) == "invalid_input"
    w.send(one)
    base = f"/handoffs/{one}"
    grant = w.eve.grants[HERS]
    post(w.eve.page, f"{base}/accept", turn="1", grant=grant, mode="free", where="any")
    assert w.state(one) == "offered"
    # The other person's form does not choose for this side.
    _pairing(w, OWNER_EMAIL, **ANYWHERE)
    _pairing(w, EVE)
    w.accept(one)
    post(w.ada.page, f"{base}/free", where="any", warned="on")
    assert _says(w, w.eve, HERS, one) == "permission_denied"


def test_any_taken_back_counts_from_the_next_call(w: Shared) -> None:
    _pairing(w, OWNER_EMAIL, **ANYWHERE)
    _pairing(w, EVE, **ANYWHERE)
    one = w.open("read")
    assert _says(w, w.eve, HERS, one) == "sent"
    _pairing(w, EVE)
    assert _says(w, w.eve, HERS, one) == "permission_denied"


def test_a_hosted_one_is_not_accepted_by_itself_with_the_default(w: Shared) -> None:
    most = {"reads": 100, "changes": 100, "hours": 200, "open": 5}
    rule = {"accept_with": w.eve.grants[HERS], "limits": most}
    _pairing(w, OWNER_EMAIL, **ANYWHERE)
    with pytest.raises(HandoffError):
        _pairing(w, EVE, **rule)
    _pairing(w, EVE, **rule, **ANYWHERE)
    first = w.draft("read", limits={"reads": 5})
    w.send(first)
    assert w.state(first) == "accepted"  # so the second one waits for what changed
    _pairing(w, EVE)
    one = w.draft("read", limits={"reads": 5})
    w.send(one)
    assert w.state(one) == "offered"


@pytest.fixture
def pcs(w: Shared) -> Shared:
    w.laptop, w.desk = Computer(w, w.ada, "laptop"), Computer(w, w.ada, "desk")
    w.eves, w.eves2 = Computer(w, w.eve, "eve-pc"), Computer(w, w.eve, "eve-two")
    return w


def _taken(w: Shared) -> str:
    one = w.laptop.create(EVE)
    w.send(one)
    return one


def _pc_says(pc: Computer, one: str) -> str:
    r = pc.send("message", id=one, kind="message", text=f"Hello {secrets.token_hex(4)}").json()
    return str(r.get("said") or r["error"])


def test_only_the_computer_that_took_it_says_where_it_runs(pcs: Shared) -> None:
    w = pcs
    _pairing(w, OWNER_EMAIL, **ANYWHERE)
    _pairing(w, EVE)
    one = _taken(w)
    said = {"id": one, "isolated": True, "checks": FULL}
    # Nobody before it is taken, though each of her computers can look at it.
    for pc in (w.eves, w.eves2):
        assert pc.no("where", **said) == "invalid_state"
    w.eves.ask("accept", id=one, turn=1)
    for pc in (w.eves2, w.laptop, w.desk):
        assert pc.no("where", **said) == "not_found"
    assert w.eves.no("where", **said, where="any") == "invalid_input"
    for checks in ({}, {"sandbox": True}, dict.fromkeys(FULL, 1), dict.fromkeys(FULL, "true")):
        assert w.eves.ask("where", **{**said, "checks": checks})["where"] == "not isolated"
        assert _pc_says(w.eves, one) == "permission_denied"
    for isolated in (1, "true", None):
        assert w.eves.no("where", **{**said, "isolated": isolated}) == "invalid_input"
    w.later(0)  # the clock stands still from here: a slow computer adds nothing to the 119 seconds
    assert w.eves.ask("where", **said)["where"] == "isolated"
    assert _pc_says(w.eves, one) == "sent"
    w.later(119)
    assert _pc_says(w.eves, one) == "sent"
    w.later(1)
    assert _pc_says(w.eves, one) == "permission_denied"


def test_the_senders_isolated_side_always_asks(pcs: Shared) -> None:
    w = pcs
    _pairing(w, OWNER_EMAIL)
    _pairing(w, EVE, **ANYWHERE)
    one = _taken(w)
    w.eves.ask("accept", id=one, turn=1)
    w.eves.ask("where", id=one, isolated=True, checks=FULL)
    assert _pc_says(w.laptop, one) == "permission_denied"
    assert w.eves.give(one)["state"] == "returned"
    # Sending it back waits for her person.
    w.laptop.send("again", id=one, turn=1, note="More please")
    assert w.state(one) == "returned"


def test_isolated_ends_with_the_turn_and_with_the_handoff(pcs: Shared) -> None:
    w = pcs
    _pairing(w, OWNER_EMAIL, **ANYWHERE)
    _pairing(w, EVE)
    one = _taken(w)
    w.eves.ask("accept", id=one, turn=1)
    said = {"id": one, "isolated": True, "checks": FULL}
    w.eves.ask("where", **said)
    assert w.eves.give(one)["state"] == "returned"
    assert w.eves.no("where", **said) == "invalid_state"
    w.laptop.ask("again", id=one, turn=1, note="Once more")
    # At once, while the report of the turn before is still fresh.
    assert _pc_says(w.eves, one) == "permission_denied"
    assert w.eves.give(one, turn=2)["state"] == "working"
    # A result that waits is not let out by a report that comes later.
    w.eves.ask("where", **said)
    assert w.eves.send("return", id=one, turn=2, parts=1, size=1).status_code >= 400
    assert w.state(one) == "working"
    w.eves.ask("stop", id=one)
    assert w.eves.no("where", **said) == "invalid_state"
    assert _pc_says(w.eves, one) == "invalid_state"


# ---- what stays after Accept result ------------------------------------------------------


def _closed(w: Shared) -> tuple[str, dict]:
    one = _taken(w)
    w.eves.ask("accept", id=one, turn=1)
    w.eves.give(one)
    w.by(EVE, "release_result", one)
    w.by(OWNER_EMAIL, "close", one)
    return one, {"id": one, "turn": 1, "direction": "back", "seq": 1}


def test_an_accepted_result_is_only_for_the_computer_that_sent_it(pcs: Shared) -> None:
    w = pcs
    one, piece = _closed(w)
    carol = Computer(w, w.third(), "carol-pc")
    for pc in (w.desk, w.eves, w.eves2, carol):
        for way in ("back", "out", "file"):
            assert pc.send("get_part", **{**piece, "direction": way}).status_code >= 400
        assert pc.send("close", id=one, proof=None).status_code >= 400
        assert pc.send("again", id=one, turn=1, note="x").status_code >= 400
    for more in ({"direction": "out"}, {"turn": 2}, {"seq": 2}):
        assert w.laptop.send("get_part", **{**piece, **more}).status_code >= 400
    # It is over for everything else.
    assert w.laptop.send("again", id=one, turn=1, note="More").status_code >= 400
    data = w.laptop.ask("get_part", **piece)["data"]
    assert w.laptop.send("part", **piece, data=data).status_code >= 400
    assert w.eves.send("part", **piece, data=data).status_code >= 400
    assert w.eves.no("where", id=one, isolated=True, checks=FULL) == "invalid_state"
    w.later(7 * DAY - 5)
    assert w.laptop.ask("get_part", **piece)["data"] == data
    w.later(5)
    assert w.laptop.send("get_part", **piece).status_code >= 400
    assert w.laptop.send("close", id=one, proof=None).status_code >= 400


def test_a_result_that_was_stopped_or_sent_back_is_not_kept(pcs: Shared) -> None:
    w = pcs
    for how in ("stop", "send_back"):
        one = _taken(w)
        w.eves.ask("accept", id=one, turn=1)
        w.eves.give(one)
        w.by(EVE, "release_result", one)
        w.by(OWNER_EMAIL, how, one, *(["again please", 1] if how == "send_back" else []))
        piece = {"id": one, "turn": 1, "direction": "back", "seq": 1}
        assert w.laptop.send("get_part", **piece).status_code >= 400, how
        assert w.store.get(f"handoff:part:{one}:1.back.1") is None


def test_a_computer_that_was_removed_gets_nothing(pcs: Shared) -> None:
    w = pcs
    _one, piece = _closed(w)
    w.app.state.dashboard.terminal.terminals.revoke(OWNER_EMAIL, w.laptop.id)
    assert w.laptop.send("get_part", **piece).status_code == 401


# ---- events ------------------------------------------------------------------------------


def test_with_handoffs_off_no_handoff_event_is_named_or_heard(w: Shared) -> None:
    w.start({"grants": [w.ada.grants[ADA], w.ada.grants[GROK]]})
    c, token = w.eve.page, w.eve.tokens[HERS]

    def names() -> set[str]:
        return {e["name"] for e in ask(c, "events/list", token)["result"]["events"]}

    on = names()
    handoffs = {n for n in on if n.startswith("handoff.")}
    assert handoffs and "task.available" in on
    places = {n: ask(c, "events/poll", token, name=n)["result"]["cursor"] for n in on}
    one = w.open("read")
    task = w.add(NOTES)["task_id"]
    w.eve.switch(HERS, handoffs=False)
    assert names() == on - handoffs
    url = {"mode": "webhook", "url": "https://hooks.example.com/x", "secret": "whsec_" + "A" * 44}
    for n in handoffs:
        assert "error" in ask(c, "events/poll", token, name=n, cursor=places[n])
        assert "error" in ask(c, "events/subscribe", token, name=n, delivery=url)
    for n in on - handoffs:
        got = str(ask(c, "events/poll", token, name=n, cursor=places[n]))
        assert task not in got and one not in got, n
    # Another assistant of hers, with everything on but not on the list, hears of neither.
    other = w.eve.tokens[HERS2]
    for n in ("task.available", "task.finished", "handoff.offered"):
        got = str(ask(c, "events/poll", other, name=n))
        assert task not in got and one not in got, n


def test_with_handoffs_off_no_shared_task_is_told_as_finished_or_ending(w: Shared) -> None:
    w.start()
    names = ("task.available", "task.finished", "task.lease_ending")
    c, token = w.eve.page, w.eve.tokens[HERS]
    places = {n: ask(c, "events/poll", token, name=n)["result"]["cursor"] for n in names}
    hers = w.eve.call(HERS, "add_task", title="Hers", with_person=OWNER_EMAIL)["task_id"]
    claim = w.ada.call(ADA, "claim_task", task_id=hers)["claim"]
    held = w.add(NOTES)["task_id"]
    w.take(held)
    heard = str(ask(c, "events/poll", token, name="task.available", cursor=places[names[0]]))
    assert held in heard
    w.eve.switch(HERS, handoffs=False)
    w.ada.call(ADA, "finish_task", task_id=hers, claim=claim, result="Done", changed=[])
    for n in names:
        got = str(ask(c, "events/poll", token, name=n, cursor=places[n]))
        assert hers not in got and held not in got, n
    # Its tools do not reach the list either.
    assert w.eve.refused(HERS, "add_task", title="x", with_person=OWNER_EMAIL)
    assert held not in str(w.eve.raw(HERS, "find_tasks"))

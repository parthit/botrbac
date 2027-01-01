"""Red team (access): what one side or another assistant could still do that nobody allowed.
Each test states what should hold."""

import contextlib
import re

import pytest

from botrbac_server.auth import current_actor
from botrbac_server.pages.handoffs import ACTS
from botrbac_server.store import MemoryStore
from tests.conftest import EVE, OWNER_EMAIL
from tests.dash import client, post
from tests.handoff_world import BESIDE, NOTES, Computer, World, store  # noqa: F401
from tests.test_events import ask
from tests.test_external_sharing import _pair
from tests.test_multi_user import CAROL
from tests.test_store_backends import pg_store  # noqa: F401 (fixture)

ADA, HERS = "Ada Claude", "Eve Claude"


@pytest.fixture
def w(store, world, oauth) -> World:  # noqa: F811
    return World(world, store, oauth)


def _pairing(w: World, email: str, on: bool = True, **more) -> dict:
    token = current_actor.set(email)
    try:
        return w.book.free.set_pairing(
            email, w.link, on, **{"where": "any", "warned": True, **more}
        )
    finally:
        current_actor.reset(token)


# ---- findings ------------------------------------------------------------------------------


@pytest.mark.parametrize("off,other", [(EVE, OWNER_EMAIL), (OWNER_EMAIL, EVE)])
def test_ask_me_again_is_not_undone_by_the_other_person(w: World, off: str, other: str) -> None:
    """One person chose "Ask me again" for this handoff. Only that person may take it back."""
    w.run_free()
    handoff_id = w.open()
    assert w.by(off, "set_free", handoff_id, False)["mode"] == "ask"
    # The other one presses "Run freely", which is only their own half.
    after = w.by(other, "set_free", handoff_id, True)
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


def test_a_checked_out_file_is_not_changed_through_a_handoff(w: World) -> None:
    """docs/mailbox.md: while the hold lasts, every other assistant of yours is refused."""
    w.ada.switch("Ada Grok", handoffs=True)
    form = {"grant_id": w.ada.grants["Ada Grok"], "role": "editor"}
    assert post(w.ada.page, "/oauth/grants/role", **form).status_code == 303
    out = w.ada.call(
        ADA, "create_handoff", to="Ada Grok", title="t", brief="b",
        files=[{"id": NOTES, "may": "edit"}],
    )  # fmt: skip
    handoff_id = out["handoff_id"]
    w.ada.call("Ada Grok", "get_handoff", handoff_id=handoff_id)
    w.ada.call(ADA, "checkout", file_id=NOTES)
    plain = w.ada.refused("Ada Grok", "update_file_content", file_id=NOTES, content="x")
    assert plain["error"] == "checked_out"
    before = w.drive.files[NOTES].content
    w.ada.raw("Ada Grok", "edit_handoff_file", handoff_id=handoff_id, file_id=NOTES, content="x")
    assert w.drive.files[NOTES].content == before


def test_unpairing_ends_a_handoff_that_began_with_an_invite_link(w: World) -> None:
    """docs/handoffs.md, What ends it: "you were unpaired"."""
    carol = w.third()
    carol.add("Carol Claude", "editor")
    form = {"to": CAROL, "title": "t", "items": [{"id": NOTES, "may": "read"}]}
    made = w.by(OWNER_EMAIL, "new_draft", form)["id"]
    [link] = w.send(made)["invite_links"]
    assert w.by(CAROL, "use_invite", link["url"].rpartition("/")[2]) == made
    w.by(CAROL, "accept", made, 1, carol.grants["Carol Claude"])
    read = {"handoff_id": made, "file_id": NOTES}
    carol.call("Carol Claude", "read_handoff_file", **read)
    # They pair while it runs, and then the sender ends that.
    link_id = _pair(w.app, OWNER_EMAIL, CAROL)
    token = current_actor.set(OWNER_EMAIL)
    try:
        w.app.state.dashboard.mailbox.revoke(OWNER_EMAIL, link_id)
    finally:
        current_actor.reset(token)
    assert w.book.free.between(OWNER_EMAIL, CAROL) is None
    assert carol.raw("Carol Claude", "read_handoff_file", **read)["isError"]


def test_what_was_accepted_by_itself_stays_within_its_persons_numbers(w: World) -> None:
    """Eve lets one assistant accept up to 2 hours. The sender offers 1, then makes it 700."""
    _pairing(w, OWNER_EMAIL)
    numbers = {"reads": 5, "changes": 1, "hours": 2, "open": 1}
    _pairing(w, EVE, accept_with=w.eve.grants[HERS], limits=numbers)
    handoff_id = w.draft("read", limits={"reads": 5, "changes": 1}, hours=1)
    w.send(handoff_id)
    assert w.state(handoff_id) == "accepted"
    w.by(OWNER_EMAIL, "extend", handoff_id, 700)
    record = w.book.book.get(handoff_id)
    assert record["ends_at"] - w.book.clock() <= 2 * 3600 or record["paused"]


def test_a_draft_that_changed_receiver_is_not_sent_by_the_old_ones_rule(w: World) -> None:
    """Send without asking is on for Eve only. While the last piece is being read, the person
    changes the draft to somebody else, which needs a tap."""
    carol = w.third()
    _pair(w.app, OWNER_EMAIL, CAROL)
    _pairing(w, OWNER_EMAIL, on=False, send_without_asking=True)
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


# ---- held ----------------------------------------------------------------------------------


def test_level_and_switch_count_on_the_next_call(w: World) -> None:
    handoff_id = w.open()
    edit = {"handoff_id": handoff_id, "file_id": NOTES, "content": "y"}
    form = {"grant_id": w.eve.grants[HERS], "role": "viewer"}
    assert post(w.eve.page, "/oauth/grants/role", **form).status_code == 303
    assert w.eve.raw(HERS, "edit_handoff_file", **edit)["isError"]
    w.eve.switch(HERS, handoffs=False)
    assert w.eve.raw(HERS, "read_handoff_file", handoff_id=handoff_id, file_id=NOTES)["isError"]
    assert w.eve.raw(HERS, "get_handoff", handoff_id=handoff_id)["isError"]
    said = ask(w.eve.page, "events/poll", w.eve.tokens[HERS], name="handoff.offered")
    assert said["error"]["code"] == -32024


def test_the_drafter_that_lost_its_level_caps_the_receiver(w: World) -> None:
    handoff_id = w.open()
    form = {"grant_id": w.ada.grants[ADA], "role": "viewer"}
    assert post(w.ada.page, "/oauth/grants/role", **form).status_code == 303
    said = w.eve.refused(
        HERS, "edit_handoff_file", handoff_id=handoff_id, file_id=NOTES, content="y"
    )
    assert said["error"] == "read_only"


def test_a_picked_file_kept_out_later_closes(w: World) -> None:
    w.drive.add("loner", "loner.txt", "text/plain", ["root"], b"loner", owner=OWNER_EMAIL)
    made = w.by(
        OWNER_EMAIL, "new_draft",
        {"to": EVE, "title": "t", "items": [{"id": "loner", "may": "read"}], "mode": "ask"},
    )  # fmt: skip
    w.send(made["id"])
    w.accept(made["id"])
    read = {"handoff_id": made["id"], "file_id": "loner"}
    w.eve.call(HERS, "read_handoff_file", **read)
    assert w.eve.raw(HERS, "read_file", file_id="loner")["isError"]
    for tool, args in (
        ("read_shared_file", {"owner": OWNER_EMAIL, "file_id": "loner"}),
        ("download_shared_file", {"owner": OWNER_EMAIL, "file_id": "loner"}),
        ("get_metadata", {"file_id": "loner"}),
        ("export_file", {"file_id": "loner", "mime_type": "text/plain"}),
    ):
        assert w.eve.raw(HERS, tool, **args)["isError"], tool
    w.drive.files["loner"].trashed = True
    assert w.eve.refused(HERS, "read_handoff_file", **read)["error"] == "not_found"


def test_a_file_that_became_a_shortcut_or_folder_opens_nothing(w: World) -> None:
    handoff_id = w.open()
    for mime in ("application/vnd.google-apps.shortcut", "application/vnd.google-apps.folder"):
        w.drive.files[NOTES].mime_type = mime
        said = w.eve.refused(HERS, "read_handoff_file", handoff_id=handoff_id, file_id=NOTES)
        assert said["error"] == "not_found"


def test_the_sender_and_receiver_cannot_swap_places(w: World) -> None:
    """The sending assistant is no receiver, and the receiver may not act as the sender."""
    handoff_id = w.open()
    for tool, more in (
        ("read_handoff_file", {"file_id": NOTES}),
        ("edit_handoff_file", {"file_id": NOTES, "content": "z"}),
        ("return_handoff", {"summary": "s", "changed": []}),
    ):
        said = w.ada.refused(ADA, tool, handoff_id=handoff_id, **more)
        assert said["error"] == "not_found", tool
    for name, args in (
        ("add_items", ([{"id": BESIDE, "may": "read"}],)),
        ("extend", (5,)),
        ("allow_more", ()),
        ("close", ()),
        ("send_back", ("note", 1)),
        ("refuse_file", (BESIDE,)),
    ):
        assert w.no(EVE, name, handoff_id, *args) == "not_found", name
    unknown = w.eve.refused("Eve Grok", "get_handoff", handoff_id="ho_" + "a" * 22)
    other = w.eve.refused("Eve Grok", "get_handoff", handoff_id=handoff_id)
    assert unknown == other
    for page in ("", "/change", "/files"):
        mine = w.third().page.get(f"/handoffs/{handoff_id}{page}")
        none = w.third().page.get(f"/handoffs/ho_{'a' * 22}{page}")
        assert mine.status_code == none.status_code == 404


def test_a_named_role_address_reaches_no_handoff(w: World) -> None:
    handoff_id = w.open()
    w.drive.add("eves", "eves.txt", "text/plain", ["root"], b"hers", owner=EVE)
    post(w.eve.page, "/grant", file_id="eves")
    post(w.eve.page, "/roles/save", name="Narrow", level="editor", item=["eves"])
    token, role = w.eve.tokens[HERS], "/mcp/role/narrow"
    read = {"handoff_id": handoff_id, "file_id": NOTES}
    calls = (
        ("tools/call", {"name": "read_handoff_file", "arguments": read}),
        ("events/poll", {"name": "handoff.offered"}),
        ("events/list", {}),
    )
    for method, params in calls:
        assert ask(w.eve.page, method, token, path=role, **params)["error"] == "role_mismatch"


def test_cursors_and_rows_are_one_assistants_own(w: World) -> None:
    name = "handoff.offered"
    mine = ask(w.eve.page, "events/poll", w.eve.tokens[HERS], name=name)["result"]["cursor"]
    theirs = ask(w.eve.page, "events/poll", w.eve.tokens["Eve Grok"], name=name)["result"]["cursor"]
    handoff_id = w.open()
    other = ask(w.eve.page, "events/poll", w.eve.tokens["Eve Grok"], name=name, cursor=theirs)
    assert other["result"]["events"] == []
    stolen = ask(w.eve.page, "events/poll", w.eve.tokens["Eve Grok"], name=name, cursor=mine)
    assert stolen["error"]["code"] == -32602
    kind = ask(w.eve.page, "events/poll", w.eve.tokens[HERS], name="mail.received", cursor=mine)
    assert kind["error"]["code"] == -32602
    got = ask(w.eve.page, "events/poll", w.eve.tokens[HERS], name=name, cursor=mine)["result"]
    assert [e["data"]["id"] for e in got["events"]] == [handoff_id]


def test_tasks_alarms_and_watches_open_nothing_of_anyone_else(w: World) -> None:
    w.ada.switch(ADA, tasks=True, tasks_create=True, tasks_claim=True, alarms=True)
    w.eve.switch(HERS, tasks=True, tasks_create=True, tasks_claim=True, alarms=True)
    handoff_id = w.open()
    task = w.ada.call(ADA, "add_task", title="secret plan", files=[NOTES])["task_id"]
    alarm = w.ada.call(ADA, "set_alarm", note="ring", zone="UTC", every_minutes=60)["alarm_id"]
    watch = w.ada.call(ADA, "watch_item", service="drive", item=NOTES)["watch_id"]
    none = "x" * 6
    for tool, arg, one in (
        ("find_tasks", "task_id", task),
        ("claim_task", "task_id", task),
        ("cancel_task", "task_id", task),
        ("delete_alarm", "alarm_id", alarm),
        ("stop_watch", "watch_id", watch),
    ):
        there = w.eve.refused(HERS, tool, **{arg: one})
        assert there == w.eve.refused(HERS, tool, **{arg: one[:-6] + none}), tool
    # A handed file is open through the handoff and nowhere else.
    assert w.eve.raw(HERS, "watch_item", service="drive", item=NOTES)["isError"]
    mine = w.eve.call(HERS, "add_task", title="t", files=[NOTES])["task_id"]
    assert w.eve.call(HERS, "claim_task", task_id=mine)["access"][0]["allowed"] is False
    assert w.eve.raw(HERS, "read_file", file_id=NOTES)["isError"]
    assert w.eve.raw(HERS, "create_handoff", to="Eve Grok", title="t", brief="b")["isError"]
    w.eve.switch(HERS, handoffs_send=True)
    again = w.eve.raw(
        HERS, "create_handoff", to="Eve Grok", title="t", brief="b",
        files=[{"id": NOTES, "may": "read"}],
    )  # fmt: skip
    assert again["isError"], again
    assert w.state(handoff_id) == "accepted"


def test_a_claim_is_no_use_to_another_assistant_or_later(w: World) -> None:
    on = {"tasks": True, "tasks_create": True, "tasks_claim": True}
    w.ada.switch(ADA, **on)
    w.ada.switch("Ada Grok", **on)
    task = w.ada.call(ADA, "add_task", title="t")["task_id"]
    claim = w.ada.call(ADA, "claim_task", task_id=task)["claim"]
    end = {"task_id": task, "claim": claim, "result": "r"}
    assert w.ada.refused("Ada Grok", "finish_task", **end)["error"] == "lease_lost"
    assert "claim" not in w.ada.call("Ada Grok", "find_tasks", task_id=task)["task"]
    w.ada.switch(ADA, tasks_claim=False)
    assert w.ada.raw(ADA, "finish_task", **end)["isError"]
    w.ada.switch(ADA, tasks_claim=True)
    w.ada.call(ADA, "release_task", task_id=task, claim=claim)
    assert w.ada.refused(ADA, "finish_task", **end)["error"] == "lease_lost"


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
    for sent in (w.eve.tokens[HERS], desk.token):
        r = w.eve.page.post(
            "/api/terminal/handoffs/show",
            json={"id": handoff_id},
            headers={"Authorization": f"Bearer {sent}"},
        )
        assert r.status_code in (400, 401, 403)
    # An assistant of the same person is not the computer, and the other way round.
    assert w.eve.refused(HERS, "get_handoff", handoff_id=handoff_id)["error"] == "not_found"
    files = w.open("read")
    assert desk.no("show", id=files) == "not_found"
    # Taken off the account, the computer gets nothing on its next request.
    w.app.state.dashboard.terminal.terminals.revoke(EVE, desk.id)
    assert desk.send("get_part", **piece).status_code == 401
    assert w.state(handoff_id) == "cancelled"


# ---- records changed in the store ----------------------------------------------------------


def _everything(w: World) -> tuple[str, str]:
    """One of each new kind of record. The ids of a handoff under way and one by invite."""
    w.ada.switch(ADA, tasks=True, tasks_create=True, tasks_claim=True, alarms=True)
    handoff_id = w.open()
    w.run_free()
    w.ada.call(ADA, "add_task", title="t", files=[NOTES])
    w.ada.call(ADA, "set_alarm", note="r", zone="UTC", every_minutes=60)
    w.ada.call(ADA, "watch_item", service="drive", item=NOTES)
    subject = f"app:{w.ada.grants[ADA]}"
    form = {"subject": subject, "reads": "3", "then": "ask"}
    assert post(w.ada.page, "/limits/set", **form).status_code == 303
    draft = {"to": CAROL, "title": "t", "items": [{"id": NOTES, "may": "read"}]}
    invited = w.by(OWNER_EMAIL, "new_draft", draft)["id"]
    w.token = w.send(invited)["invite_links"][0]["url"].rpartition("/")[2]
    return handoff_id, invited


def _records(kept: MemoryStore, start: str) -> list[tuple[str, str | None, str]]:
    """Every signed text under a key: (key, field, text) as it is stored."""
    out: list[tuple[str, str | None, str]] = []
    for key, (_until, value) in kept._values.items():
        if key.startswith(f"sdm:{start}"):
            if isinstance(value, dict):
                out += [(key, field, raw) for field, raw in value.items()]
            else:
                out.append((key, None, value))
    return out


def _write(kept: MemoryStore, key: str, field: str | None, raw: str) -> None:
    until, value = kept._values[key]
    if field is None:
        kept._values[key] = (until, raw)
    else:
        value[field] = raw


@pytest.mark.parametrize("how", ["changed", "unsigned", "moved"])
def test_a_record_changed_in_the_store_gives_nothing(world, oauth, how: str) -> None:
    kept = MemoryStore()
    w = World(world, kept, oauth)
    handoff_id, invited = _everything(w)
    grant = w.ada.grants[ADA]
    for start in (
        "handoff:rec:",
        "handoff:invite:",
        "tasks:item:",
        "clocks",
        "monitors",
        "limits",
        "bridge:link:",
    ):
        rows = [r for r in _records(kept, start) if r[0] != "sdm:limits:any"]
        assert rows, start
        for key, field, raw in rows:
            assert raw.startswith("s1."), key
            _mac, body = raw.removeprefix("s1.").split(".", 1)
            if how == "changed":
                new = raw.replace('"', ' "', 1)
            elif how == "unsigned":
                new = body
            else:  # the record of another place, with its own good signature
                new = next(
                    r for k, _f, r in _records(kept, "") if str(r).startswith("s1.") and r != raw
                )
            _write(kept, key, field, new)
    read = {"handoff_id": handoff_id, "file_id": NOTES}
    assert w.eve.refused(HERS, "read_handoff_file", **read)["error"] == "not_found"
    assert w.by(CAROL, "use_invite", w.token) is None
    assert w.no(OWNER_EMAIL, "view", invited) == "not_found"
    context = w.app.state.dashboard
    assert context.clocks.overview(OWNER_EMAIL) == []
    assert context.monitors.overview(OWNER_EMAIL) == []
    assert context.tasks.overview(OWNER_EMAIL) == []
    assert w.book.free.between(OWNER_EMAIL, EVE) is None
    # A limit that cannot be read stops, it does not lift.
    assert w.ada.refused(ADA, "read_file", file_id=NOTES)["error"] == "limit_unavailable"
    assert grant


def test_a_limit_taken_out_of_the_store_does_not_lift(world, oauth) -> None:
    for gone in ("limits", "limits:any"):
        kept = MemoryStore()
        w = World(world, kept, oauth)
        _everything(w)
        del kept._values[f"sdm:{gone}"]
        said = [w.ada.raw(ADA, "read_file", file_id=NOTES)["isError"] for _ in range(4)]
        # Three were allowed. The page's mark counts for nothing here.
        assert said == ([True] * 4 if gone == "limits" else [False] * 3 + [True]), gone


# ---- every form ----------------------------------------------------------------------------


def _forms(w: World, one: str, task: str, alarm: str, watch: str) -> list[tuple[str, dict]]:
    app = f"app:{w.ada.grants[ADA]}"
    at = f"/handoffs/{one}"
    every = {"turn": "1", "hours": "9", "note": "x", "id": BESIDE, "may": "read", "text": "x"}
    return [
        *[
            (f"{at}/act", {**every, "action": action, "grant": w.eve.grants[HERS]})
            for action in ACTS
        ],
        ("/handoffs/new", {"action": "save", "title": "x", "email": EVE, "hours": "9"}),
        (f"{at}/send", {"digest": "0" * 64}),
        (f"{at}/change", {"action": "save", "title": "mine", "email": EVE}),
        (f"{at}/files", {"action": "add", f"file:{BESIDE}": "read"}),
        (f"/handoffs/with/{w.link}", {"free": "on", "send": "on"}),
        ("/tasks/cancel", {"task": task}),
        ("/tasks/lease", {"minutes": "7"}),
        ("/tasks/alarms", {"kind": "alarm", "id": alarm, "action": "delete"}),
        ("/tasks/alarms", {"kind": "watch", "id": watch, "action": "pause"}),
        ("/limits/set", {"subject": app, "reads": "999", "then": "ask"}),
        ("/limits/clear", {"subject": app}),
        ("/limits/more", {"subject": app, "period": "x"}),
        ("/limits/stop", {"subject": app, "period": "x"}),
        ("/events/action", {"action": "end", "id": "sub_x"}),
    ]  # fmt: skip


def test_no_form_works_for_another_account_or_without_its_token(world, oauth) -> None:
    kept = MemoryStore()
    w = World(world, kept, oauth)
    one, _invited = _everything(w)
    context = w.app.state.dashboard
    [task] = context.tasks.overview(OWNER_EMAIL)
    [alarm] = context.clocks.overview(OWNER_EMAIL)
    [watch] = context.monitors.overview(OWNER_EMAIL)
    carol = w.third()
    own = ("handoff:rec:", "tasks:item:", "clocks", "monitors", "limits", "bridge:link:")

    def now() -> list:
        return [_records(kept, start) for start in own]

    before = now()
    forms = _forms(w, one, task["task_id"], alarm["alarm_id"], watch["watch_id"])
    foreign = re.search(r'name="csrf" value="([^"]+)"', carol.page.get("/overview").text)
    assert foreign
    for path, form in forms:
        assert w.ada.page.post(path, data=form).status_code == 403, path
        stolen = w.ada.page.post(path, data={"csrf": foreign[1], **form})
        assert stolen.status_code == 403, path
        assert w.ada.page.get(path, params=form).status_code in (404, 405, 200), path
        if path != "/handoffs/new":  # which writes a draft of her own
            post(carol.page, path, **form)
        assert now() == before, (path, form)
        elsewhere = {"origin": "https://evil.example"}
        token = re.search(r'name="csrf" value="([^"]+)"', w.ada.page.get("/overview").text)
        assert token
        crossed = w.ada.page.post(path, data={"csrf": token[1], **form}, headers=elsewhere)
        assert crossed.status_code == 403, path
        assert now() == before, path


# ---- the invite link -----------------------------------------------------------------------


def test_a_mail_scanner_that_opens_the_link_uses_nothing_up(w: World) -> None:
    draft = {"to": CAROL, "title": "Quartz", "items": [{"id": NOTES, "may": "read"}]}
    one = w.by(OWNER_EMAIL, "new_draft", draft)["id"]
    path = "/handoff/i/" + w.send(one)["invite_links"][0]["url"].rpartition("/")[2]
    scanner = client(w.app)
    for _ in range(3):
        assert scanner.get(path).status_code == 303
        assert scanner.head(path).status_code in (303, 405)
        assert "Quartz" not in scanner.get("/handoff/i").text
        assert scanner.post("/handoff/i").status_code in (303, 401, 403)
    # Someone else who is signed in, with a good form token, does not use it up either.
    w.eve.page.get(path)
    assert post(w.eve.page, "/handoff/i").status_code == 404
    assert w.no(EVE, "view", one) == "not_found"
    carol = w.third()
    carol.page.get(path)
    opened = post(carol.page, "/handoff/i")
    assert opened.headers["location"] == f"/handoffs/{one}"
    again = w.third()
    again.page.get(path)
    assert post(again.page, "/handoff/i").status_code == 404
    late = w.by(OWNER_EMAIL, "new_draft", draft)["id"]
    token = w.send(late)["invite_links"][0]["url"].rpartition("/")[2]
    for near in (token[:-1], token + "A", token.swapcase(), "../" + token, token + "\x00"):
        assert w.by(CAROL, "use_invite", near) is None
    w.later(30 * 86400)
    assert w.by(CAROL, "use_invite", token) is None

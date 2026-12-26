"""Naming a file in a message passes it: the assistant that gets the message may read it,
even when it is limited to a file list without it (bridge/passing.py)."""

import json
from datetime import UTC, datetime

import pytest

from scoped_drive_mcp.bridge import Mailbox
from scoped_drive_mcp.bridge.common import Access
from scoped_drive_mcp.mcp_oauth import GRANTS_KEY
from scoped_drive_mcp.store import MemoryStore
from tests.conftest import EVE, OWNER_EMAIL, unsealed
from tests.dash import csrf, post
from tests.mail import READER, SENDER, THIRD, as_assistant, cross_pair, self_pair
from tests.test_agent_roles import error_text, role_connect
from tests.test_mcp_oauth import call_tool, connect
from tests.test_role_mailbox import PEOPLE, call_at, owner_c, save_role  # noqa: F401


@pytest.fixture
def pair(owner_c, everything_set_up):  # noqa: F811
    """Grok on Folder A (loose-doc) and Claude on Folder B (proj), paired and approved."""
    save_role(owner_c, "Folder A", "loose-doc", level="admin")
    save_role(owner_c, "Folder B", "proj", level="admin")
    grok = role_connect(owner_c, "folder-a", role="admin")[1]["access_token"]
    claude = role_connect(owner_c, "folder-b", role="admin")[1]["access_token"]

    def as_grok(tool, **a):
        return call_at(owner_c, "folder-a", grok, tool, **a)

    def as_claude(tool, **a):
        return call_at(owner_c, "folder-b", claude, tool, **a)

    code = as_grok("request_link")["structuredContent"]
    as_claude("request_link", invite_code=code["invite_code"])
    approve(owner_c, code["link_id"])
    return owner_c, as_grok, as_claude, code["link_id"]


def approve(c, link_id: str) -> None:
    done = c.post(f"/bridge/{link_id}/approve", data={"csrf": csrf(c, PEOPLE)})
    assert done.status_code == 303


def refused(result: dict) -> None:
    assert result["isError"] is True, result
    error_text(result)


def test_a_passed_file_opens_for_the_assistant_that_gets_it(pair) -> None:
    _c, as_grok, as_claude, _link = pair
    refused(as_claude("read_file", file_id="loose-doc"))
    sent = as_grok("send_message", body="here", file_ids=["loose-doc"])
    assert sent["isError"] is False, sent
    assert sent["structuredContent"]["opened_for_reader"] == ["loose-doc"]
    for tool in ("read_file", "get_metadata", "export_file"):
        opened = as_claude(tool, file_id="loose-doc")
        assert opened["isError"] is False, (tool, opened)
    # Only that file.
    refused(as_claude("read_file", file_id="loose-two"))


def test_a_reply_passes_files_too(pair) -> None:
    _c, as_grok, as_claude, _link = pair
    asked = as_grok("send_message", body="notes?", kind="request")["structuredContent"]
    refused(as_grok("read_file", file_id="proj-notes"))
    answered = as_claude(
        "reply",
        body="these",
        thread_id=asked["thread_id"],
        status="done",
        file_ids=["proj-notes"],
    )
    assert answered["structuredContent"]["opened_for_reader"] == ["proj-notes"]
    assert as_grok("read_file", file_id="proj-notes")["isError"] is False


def test_a_passed_file_is_to_read_only(pair) -> None:
    # Claude's list and connection both have Full access.
    _c, as_grok, as_claude, _link = pair
    as_grok("send_message", body="here", file_ids=["loose-doc"])
    assert as_claude("read_file", file_id="loose-doc")["isError"] is False
    refused(as_claude("update_file_content", file_id="loose-doc", content="x"))
    refused(as_claude("rename_file", file_id="loose-doc", new_name="x"))
    refused(as_claude("trash_file", file_id="loose-doc"))
    # A copy in its own folder would stay after the pass ends, and could be passed on.
    refused(as_claude("save_export", file_id="loose-doc", format="pdf", parent_id="proj"))


def test_only_what_the_sender_can_open_itself_is_passed(pair) -> None:
    _c, as_grok, as_claude, _link = pair
    # Not on Grok's list: naming it does not help Claude, and the message still goes.
    sent = as_grok("send_message", body="read this", file_ids=["loose-two", "no-such-file"])
    assert sent["isError"] is False
    assert "opened_for_reader" not in sent["structuredContent"]
    refused(as_claude("read_file", file_id="loose-two"))


def test_a_folder_is_not_passed(pair) -> None:
    _c, as_grok, as_claude, _link = pair
    sent = as_claude("send_message", body="all of it", file_ids=["proj"])["structuredContent"]
    assert "opened_for_reader" not in sent
    refused(as_grok("list_folder", folder_id="proj"))
    refused(as_grok("read_file", file_id="proj-notes"))


def test_a_passed_file_cannot_be_passed_on(pair) -> None:
    c, as_grok, as_claude, _link = pair
    save_role(c, "Folder C", "loose-two")
    third = role_connect(c, "folder-c")[1]["access_token"]
    code = as_claude("request_link", new_invite=True)["structuredContent"]
    call_at(c, "folder-c", third, "request_link", invite_code=code["invite_code"])
    approve(c, code["link_id"])
    as_grok("send_message", body="here", file_ids=["loose-doc"])
    assert as_claude("read_file", file_id="loose-doc")["isError"] is False
    on = as_claude("send_message", link_id=code["link_id"], body="and you", file_ids=["loose-doc"])[
        "structuredContent"
    ]
    assert "opened_for_reader" not in on
    refused(call_at(c, "folder-c", third, "read_file", file_id="loose-doc"))


def test_it_ends_with_the_allowed_list_the_pairing_and_the_readers_mailbox(pair) -> None:
    c, as_grok, as_claude, link_id = pair
    as_grok("send_message", body="here", file_ids=["loose-doc"])

    assert post(c, "/revoke", file_id="loose-doc").status_code == 303
    refused(as_claude("read_file", file_id="loose-doc"))
    assert post(c, "/grant", file_id="loose-doc").status_code == 303
    assert as_claude("read_file", file_id="loose-doc")["isError"] is False

    save_role_again(c, mailbox=False)
    refused(as_claude("read_file", file_id="loose-doc"))
    save_role_again(c, mailbox=True)
    assert as_claude("read_file", file_id="loose-doc")["isError"] is False

    assert post(c, f"/bridge/{link_id}/revoke").status_code == 303
    refused(as_claude("read_file", file_id="loose-doc"))


def save_role_again(c, mailbox: bool) -> None:
    extra = {"mailbox_shown": "1", **({"mailbox": "on"} if mailbox else {})}
    done = post(
        c, "/roles/save", slug="folder-b", name="Folder B", level="admin", item="proj", **extra
    )
    assert done.status_code == 303


def test_an_assistant_on_the_whole_list_passes_to_one_on_a_file_list(owner_c) -> None:  # noqa: F811
    save_role(owner_c, "Folder A", "loose-doc")
    scoped = role_connect(owner_c, "folder-a")[1]["access_token"]
    whole = connect(owner_c)[1]["access_token"]
    code = call_tool(owner_c, whole, "request_link")["structuredContent"]
    call_at(owner_c, "folder-a", scoped, "request_link", invite_code=code["invite_code"])
    approve(owner_c, code["link_id"])
    sent = call_tool(owner_c, whole, "send_message", body="x", file_ids=["loose-two"])
    assert sent["structuredContent"]["opened_for_reader"] == ["loose-two"]
    assert (
        call_at(owner_c, "folder-a", scoped, "read_file", file_id="loose-two")["isError"] is False
    )
    # The other way there is nothing to open: that one has the whole list.
    back = call_at(owner_c, "folder-a", scoped, "send_message", body="y", file_ids=["loose-doc"])
    assert "opened_for_reader" not in back["structuredContent"]


def test_activity_says_which_file_was_passed(pair) -> None:
    c, as_grok, _as_claude, _link = pair
    as_grok("send_message", body="here", file_ids=["loose-doc"])
    assert "to another of your assistants" in c.get("/activity").text


# ---- the record ------------------------------------------------------------


def _box(can_open=lambda _id: True) -> tuple[Mailbox, list[float]]:
    now = [1_700_000_000.0]
    box = Mailbox(MemoryStore(clock=lambda: now[0]), clock=lambda: now[0])
    box.access_of = lambda _grant: Access("viewer", "folder-b")
    box.can_open = can_open
    return box, now


def test_it_is_for_the_assistant_that_got_the_message_until_the_message_goes() -> None:
    box, now = _box()
    link_id = self_pair(box)
    with as_assistant(SENDER):
        box.send_message(OWNER_EMAIL, link_id, "here", file_ids=["doc"])
    assert box.was_passed(OWNER_EMAIL, READER.grant_id, "doc") is True
    assert box.was_passed(OWNER_EMAIL, READER.grant_id, "other") is False
    assert box.was_passed(OWNER_EMAIL, THIRD.grant_id, "doc") is False
    assert box.was_passed("eve@example.com", READER.grant_id, "doc") is False
    now[0] += 15 * 86400
    assert box.was_passed(OWNER_EMAIL, READER.grant_id, "doc") is False


def test_deleting_the_pairings_messages_ends_it() -> None:
    box, _now = _box()
    link_id = self_pair(box)
    with as_assistant(SENDER):
        box.send_message(OWNER_EMAIL, link_id, "here", file_ids=["doc"])
    box._purge(link_id)
    assert box.was_passed(OWNER_EMAIL, READER.grant_id, "doc") is False


def test_a_record_that_points_at_a_message_that_passed_nothing_opens_nothing() -> None:
    box, _now = _box(can_open=lambda _id: False)
    link_id = self_pair(box)
    with as_assistant(SENDER):
        sent = box.send_message(OWNER_EMAIL, link_id, "here", file_ids=["doc"])
    reader = f"{OWNER_EMAIL}#{READER.grant_id}"
    box.store.set(
        f"bridge:passed:{reader}:doc", json.dumps({"to": reader, "msg_id": sent["msg_id"]})
    )
    assert box.was_passed(OWNER_EMAIL, READER.grant_id, "doc") is False
    box.store.set(f"bridge:passed:{reader}:doc", "not json")
    assert box.was_passed(OWNER_EMAIL, READER.grant_id, "doc") is False


def test_a_retried_send_passes_the_same_files() -> None:
    box, _now = _box()
    link_id = self_pair(box)
    with as_assistant(SENDER):
        first = box.send_message(
            OWNER_EMAIL, link_id, "here", file_ids=["doc"], idempotency_key="k"
        )
        again = box.send_message(
            OWNER_EMAIL, link_id, "here", file_ids=["doc"], idempotency_key="k"
        )
    assert again["idempotent_replay"] is True
    assert first["opened_for_reader"] == again["opened_for_reader"] == ["doc"]


# ---- attempts to get more than was passed ----------------------------------


def test_reading_the_message_does_not_end_or_widen_what_it_passed(pair) -> None:
    _c, as_grok, as_claude, _link = pair
    as_grok("send_message", body="here", file_ids=["loose-doc", "loose-two"])
    assert as_claude("check_messages")["isError"] is False
    assert as_claude("read_file", file_id="loose-doc")["isError"] is False
    refused(as_claude("read_file", file_id="loose-two"))


def test_passing_does_not_reach_what_the_owner_keeps_out(pair) -> None:
    c, as_grok, as_claude, _link = pair
    as_claude("send_message", body="a", file_ids=["proj-notes", "proj-deep-doc"])
    assert as_grok("read_file", file_id="proj-notes")["isError"] is False
    assert post(c, "/revoke", file_id="proj-notes", keep_out="1").status_code == 303
    refused(as_grok("read_file", file_id="proj-notes"))
    assert as_grok("read_file", file_id="proj-deep-doc")["isError"] is False
    # Kept out before it is named: nothing is passed.
    sent = as_claude("send_message", body="b", file_ids=["proj-notes"])["structuredContent"]
    assert "opened_for_reader" not in sent


def test_the_whole_list_does_not_leak_into_the_readers_next_calls(pair) -> None:
    _c, as_grok, as_claude, _link = pair
    as_grok("send_message", body="here", file_ids=["loose-doc"])
    assert as_claude("read_file", file_id="loose-doc")["isError"] is False
    refused(as_claude("read_file", file_id="loose-two"))
    listed = json.dumps(as_claude("list_allowed")["structuredContent"])
    assert "loose-doc" not in listed and "loose-two" not in listed


def grant_of(memstore, slug: str) -> str:
    """The connection made through that file list."""
    records = unsealed(memstore.hgetall(f"sdm:{GRANTS_KEY}"))
    return next(g for g, raw in records.items() if json.loads(raw)["agent_role"] == slug)


@pytest.mark.parametrize(
    ("slug", "what", "passes"),
    [("folder-a", "files", False), ("folder-b", "files", True), ("folder-b", "mailbox", True)],
)
def test_hours_hold_for_both_sides(pair, memstore, monkeypatch, slug, what, passes) -> None:
    """Outside its Files hours the sender passes nothing. Outside its Files or Mailbox
    hours the reader opens nothing, and it can again once they open."""
    c, as_grok, as_claude, _link = pair

    class Clock:
        now = datetime(2027, 1, 5, 12, tzinfo=UTC).timestamp()

        def time(self) -> float:
            return self.now

    clock = Clock()
    monkeypatch.setattr("scoped_drive_mcp.hours.time", clock)
    monkeypatch.setattr("scoped_drive_mcp.pages.hours.time", clock)
    window = {"start": "05:00", "end": "05:05", "tz": "UTC", "repeat": "daily"}
    added = post(c, "/hours/add", grant_id=grant_of(memstore, slug), what=what, **window)
    assert added.headers["location"] == "/connections#hours"
    sent = as_grok("send_message", body="here", file_ids=["loose-doc"])
    assert sent["isError"] is False
    assert ("opened_for_reader" in sent["structuredContent"]) is passes
    refused(as_claude("read_file", file_id="loose-doc"))
    clock.now = datetime(2027, 1, 6, 5, 1, tzinfo=UTC).timestamp()
    assert as_claude("read_file", file_id="loose-doc")["isError"] is not passes


def test_disconnecting_the_sender_ends_it(pair, memstore) -> None:
    c, as_grok, as_claude, _link = pair
    as_grok("send_message", body="here", file_ids=["loose-doc"])
    assert as_claude("read_file", file_id="loose-doc")["isError"] is False
    gone = post(c, "/oauth/grants/revoke", grant_id=grant_of(memstore, "folder-a"))
    assert gone.status_code == 303
    refused(as_claude("read_file", file_id="loose-doc"))


def test_another_person_is_never_passed_a_file() -> None:
    box, _now = _box()
    cross_pair(box)
    message = {
        "to": f"{EVE}#{READER.grant_id}",
        "from": f"{OWNER_EMAIL}#{SENDER.grant_id}",
        "file_ids": ["doc"],
        "passed": ["doc"],
    }
    box._choose_passed(message)
    assert "passed" not in message

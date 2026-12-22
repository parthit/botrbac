"""get_thread: one conversation in both directions, so an assistant woken in a new session
can see what it asked before it reads the answer."""

import json

import pytest

from scoped_drive_mcp.bridge import (
    MAX_BODY_BYTES,
    PAGE_BODY_BYTES,
    UNTRUSTED_START,
    Mailbox,
    MailboxError,
    as_assistant,
)
from scoped_drive_mcp.store import MemoryStore
from scoped_drive_mcp.tools.instructions import WATCH_MAIL
from tests.conftest import EVE, OWNER_EMAIL
from tests.dash import client, csrf, login
from tests.fences import plain
from tests.mail import READER, SENDER, THIRD, cross_pair, legacy_peer_mail, self_pair
from tests.test_external_sharing import _error
from tests.test_multi_user import _app, _grok, _mcp, as_actor

GROK, CLAUDE, CURSOR = SENDER, READER, THIRD


class Clock:
    def __init__(self, step: float = 1) -> None:
        self.now = 1_700_000_000.0
        self.step = step

    def __call__(self) -> float:
        # By default every reading moves on a second.
        self.now += self.step
        return self.now


def _box(clock: Clock | None = None) -> Mailbox:
    clock = clock or Clock()
    return Mailbox(MemoryStore(clock=clock), base_url="https://drive-test.example.com", clock=clock)


def _conversation(box: Mailbox) -> tuple[str, dict, dict]:
    link_id = self_pair(box)
    with as_assistant(GROK):
        asked = box.send_message(OWNER_EMAIL, link_id, "what does the Q3 plan say?")
    with as_assistant(CLAUDE):
        answered = box.reply(OWNER_EMAIL, "Q3: ship billing", msg_id=asked["msg_id"])
    return link_id, asked, answered


def test_a_thread_shows_both_directions_oldest_first() -> None:
    box = _box()
    link_id, asked, answered = _conversation(box)
    with as_assistant(GROK):
        thread = box.get_thread(OWNER_EMAIL, thread_id=asked["thread_id"])
    assert thread["link_id"] == link_id
    assert thread["link_status"] == "active"
    assert thread["with_assistant"] == "Claude"
    assert thread["content_trust"] == "untrusted_peer"
    assert thread["next_cursor"] is None
    first, second = thread["messages"]
    assert (first["msg_id"], first["direction"]) == (asked["msg_id"], "sent")
    assert (second["msg_id"], second["direction"]) == (answered["msg_id"], "received")
    assert second["from_assistant"] == "Claude"
    # Every body is wrapped as untrusted, even the caller's own.
    assert all(plain(m["body"]).startswith(UNTRUSTED_START) for m in thread["messages"])
    assert "Q3 plan" in first["body"] and "ship billing" in second["body"]

    # The other side sees the same conversation the other way round.
    with as_assistant(CLAUDE):
        theirs = box.get_thread(OWNER_EMAIL, msg_id=answered["msg_id"])
    assert [m["direction"] for m in theirs["messages"]] == ["received", "sent"]
    assert theirs["with_assistant"] == "Grok"


def test_a_sent_message_shows_when_it_was_read_and_reading_marks_nothing() -> None:
    box = _box()
    link_id = self_pair(box)
    with as_assistant(GROK):
        asked = box.send_message(OWNER_EMAIL, link_id, "what does the Q3 plan say?")
    with as_assistant(CLAUDE):
        box.get_thread(OWNER_EMAIL, msg_id=asked["msg_id"])
        # Reading the thread did not mark Grok's question read.
        assert box.check_messages(OWNER_EMAIL)["unread_count"] == 1
    with as_assistant(GROK):
        assert box.get_thread(OWNER_EMAIL, msg_id=asked["msg_id"])["messages"][0]["read_at"] is None
    with as_assistant(CLAUDE):
        assert box.mark_read(OWNER_EMAIL, [asked["msg_id"]])["marked"] == 1
    with as_assistant(GROK):
        after = box.get_thread(OWNER_EMAIL, msg_id=asked["msg_id"])["messages"]
    assert after[0]["read_at"] is not None


def test_a_long_thread_pages_back_from_the_latest() -> None:
    box = _box()
    link_id = self_pair(box)
    with as_assistant(GROK):
        first = box.send_message(OWNER_EMAIL, link_id, "message 0")
        for n in range(1, 5):
            box.send_message(OWNER_EMAIL, link_id, f"message {n}", thread_id=first["thread_id"])
        latest = box.get_thread(OWNER_EMAIL, thread_id=first["thread_id"], limit=2)
        assert ["message 3" in m["body"] for m in latest["messages"]] == [True, False]
        assert "message 4" in latest["messages"][1]["body"]
        older = box.get_thread(
            OWNER_EMAIL, thread_id=first["thread_id"], limit=2, cursor=latest["next_cursor"]
        )
        assert ["message 1" in m["body"] for m in older["messages"]] == [True, False]
        oldest = box.get_thread(
            OWNER_EMAIL, thread_id=first["thread_id"], limit=2, cursor=older["next_cursor"]
        )
        assert len(oldest["messages"]) == 1 and "message 0" in oldest["messages"][0]["body"]
        assert oldest["next_cursor"] is None
        with pytest.raises(MailboxError) as exc:
            box.get_thread(OWNER_EMAIL, thread_id=first["thread_id"], cursor="msg_nope")
        assert exc.value.code == "invalid_cursor"


def test_another_assistant_of_the_same_person_cannot_read_the_thread() -> None:
    box = _box()
    _, asked, _ = _conversation(box)
    with as_assistant(CURSOR):
        for kwargs in ({"msg_id": asked["msg_id"]}, {"thread_id": asked["thread_id"]}):
            with pytest.raises(MailboxError) as exc:
                box.get_thread(OWNER_EMAIL, **kwargs)
            assert exc.value.code == "not_found"


def test_a_thread_stays_readable_after_the_pairing_is_turned_off() -> None:
    box = _box()
    link_id, asked, _ = _conversation(box)
    box.revoke(OWNER_EMAIL, link_id)
    with as_assistant(GROK):
        thread = box.get_thread(OWNER_EMAIL, thread_id=asked["thread_id"])
    assert thread["link_status"] == "revoked"
    assert len(thread["messages"]) == 2


def test_old_mail_between_two_people_is_never_shown_as_a_thread() -> None:
    box = _box()
    link_id = cross_pair(box)
    old = legacy_peer_mail(box, link_id, EVE, OWNER_EMAIL, "hello from before")
    with pytest.raises(MailboxError) as exc:
        box.get_thread(OWNER_EMAIL, msg_id=old)
    assert exc.value.code == "not_found"


def test_get_thread_needs_a_thread_or_a_message() -> None:
    box = _box()
    _, asked, _ = _conversation(box)
    with as_assistant(GROK):
        with pytest.raises(MailboxError) as exc:
            box.get_thread(OWNER_EMAIL)
        assert exc.value.code == "invalid_input"
        with pytest.raises(MailboxError) as exc:
            box.get_thread(OWNER_EMAIL, msg_id=asked["msg_id"], thread_id="thr_other")
        assert exc.value.code == "thread_mismatch"
        with pytest.raises(MailboxError) as exc:
            box.get_thread(OWNER_EMAIL, thread_id="not a thread!")
        assert exc.value.code == "not_found"


def test_the_watch_routine_marks_what_it_summarized_and_can_read_the_thread() -> None:
    # Without mark_read a scheduled check summarizes the same mail every 15 minutes.
    assert "mark_read" in WATCH_MAIL
    assert "If unread_count is 0, stop." in WATCH_MAIL
    # It marks mail read, so it must have read the whole body first, not a 140-character
    # preview: the rest would never reach the human.
    assert "check_messages with full set to true" in WATCH_MAIL
    assert "whole body" in WATCH_MAIL
    # A thread_id can repeat across pairings; a msg_id always names one conversation.
    assert "get_thread with its msg_id" in WATCH_MAIL


def test_messages_sent_in_the_same_second_keep_their_order() -> None:
    # created_at has whole seconds, and msg_ids are random: the order must come from
    # delivery, not from sorting on those.
    box = _box(Clock(step=0))
    link_id = self_pair(box)
    with as_assistant(GROK):
        asked = box.send_message(OWNER_EMAIL, link_id, "question")
    sent = [asked["msg_id"]]
    for n in range(8):
        speaker = CLAUDE if n % 2 == 0 else GROK
        with as_assistant(speaker):
            sent.append(box.reply(OWNER_EMAIL, f"turn {n}", msg_id=sent[-1])["msg_id"])
    with as_assistant(GROK):
        thread = box.get_thread(OWNER_EMAIL, msg_id=asked["msg_id"], limit=50)
    assert [m["msg_id"] for m in thread["messages"]] == sent


def test_a_cursor_still_works_after_its_message_expires() -> None:
    clock = Clock()
    box = _box(clock)
    link_id = self_pair(box)
    with as_assistant(GROK):
        first = box.send_message(OWNER_EMAIL, link_id, "old 0")
        thread_id = first["thread_id"]
        box.send_message(OWNER_EMAIL, link_id, "old 1", thread_id=thread_id)
        clock.now += 10 * 24 * 3600
        box.send_message(OWNER_EMAIL, link_id, "new", thread_id=thread_id)
        page = box.get_thread(OWNER_EMAIL, thread_id=thread_id, limit=2)
        assert ["old 1" in m["body"] for m in page["messages"]] == [True, False]
        cursor = page["next_cursor"]
        assert cursor == page["messages"][0]["msg_id"]
        # The cursor's own message (and everything older) expires before the next call.
        clock.now += 5 * 24 * 3600
        older = box.get_thread(OWNER_EMAIL, msg_id=page["messages"][1]["msg_id"], cursor=cursor)
    assert older["messages"] == [] and older["next_cursor"] is None


def test_get_thread_by_msg_id_when_two_pairings_reuse_a_thread_id() -> None:
    box = _box()
    with_claude = self_pair(box, GROK, CLAUDE)
    with_cursor = self_pair(box, GROK, CURSOR)
    with as_assistant(GROK):
        to_claude = box.send_message(OWNER_EMAIL, with_claude, "for claude", thread_id="q3")
        box.send_message(OWNER_EMAIL, with_cursor, "for cursor", thread_id="q3")
        with pytest.raises(MailboxError) as exc:
            box.get_thread(OWNER_EMAIL, thread_id="q3")
        assert exc.value.code == "thread_mismatch"
        thread = box.get_thread(OWNER_EMAIL, msg_id=to_claude["msg_id"])
    assert thread["link_id"] == with_claude
    assert [("for claude" in m["body"]) for m in thread["messages"]] == [True]


def test_a_reply_is_still_sent_when_marking_the_question_read_fails(monkeypatch) -> None:
    box = _box()
    link_id = self_pair(box)
    with as_assistant(GROK):
        asked = box.send_message(OWNER_EMAIL, link_id, "question")

    def broken(*args, **kwargs):
        raise RuntimeError("store timed out")

    monkeypatch.setattr(box, "mark_read", broken)
    with as_assistant(CLAUDE):
        answered = box.reply(OWNER_EMAIL, "answer", msg_id=asked["msg_id"])
    assert answered["marked_read"] is False
    monkeypatch.undo()
    with as_assistant(GROK):
        inbox = box.check_messages(OWNER_EMAIL)
    assert inbox["unread_count"] == 1
    assert inbox["latest_preview"][0]["msg_id"] == answered["msg_id"]
    with as_assistant(CLAUDE):
        # The question simply stays unread.
        assert box.check_messages(OWNER_EMAIL)["unread_count"] == 1


def test_get_thread_through_the_mcp_tools(world, memstore, oauth) -> None:
    app = _app(world, memstore, oauth)
    owner = client(app)
    assert login(owner).status_code == 303
    grok, claude = _grok(owner, "Grok Ada"), _grok(owner, "Claude Ada")
    created = _mcp(owner, grok, "request_link")["structuredContent"]
    _mcp(owner, claude, "request_link", invite_code=created["invite_code"])
    link_id = created["link_id"]
    people = "/sharing?tab=people"
    done = owner.post(f"/bridge/{link_id}/approve", data={"csrf": csrf(owner, people)})
    assert done.status_code == 303

    sent = _mcp(owner, grok, "send_message", link_id=link_id, body="what is on the roadmap?")
    msg_id = sent["structuredContent"]["msg_id"]
    assert _mcp(owner, claude, "reply", msg_id=msg_id, body="Q1: billing")["isError"] is False
    result = _mcp(owner, grok, "get_thread", msg_id=msg_id)
    assert result["isError"] is False, result
    thread = result["structuredContent"]
    assert [m["direction"] for m in thread["messages"]] == ["sent", "received"]
    assert thread["with_assistant"] == "Claude Ada"
    missing = _mcp(owner, grok, "get_thread")
    assert _error(missing)["error"] == "invalid_input"

    # Each mailbox call's Activity row names the message, thread and pairing it was about.
    with as_actor(OWNER_EMAIL):
        rows = [r for r in app.state.dashboard.activity.recent() if r.get("event") == "tool_call"]
    by_tool = {r["tool"]: r for r in rows if r.get("decision") == "allow"}
    assert by_tool["send_message"]["link_id"] == link_id
    assert by_tool["reply"]["msg_id"] == msg_id
    assert by_tool["get_thread"]["msg_id"] == msg_id
    thread_id = sent["structuredContent"]["thread_id"]
    _mcp(owner, grok, "get_thread", thread_id=thread_id)
    with as_actor(OWNER_EMAIL):
        rows = app.state.dashboard.activity.recent()
    assert any(r.get("tool") == "get_thread" and r.get("thread_id") == thread_id for r in rows)


def test_check_messages_can_return_whole_bodies() -> None:
    box = _box()
    link_id = self_pair(box)
    long_body = "start " + "x" * 300 + " end"
    with as_assistant(GROK):
        box.send_message(OWNER_EMAIL, link_id, long_body)
    with as_assistant(CLAUDE):
        short = box.check_messages(OWNER_EMAIL)["latest_preview"][0]
        assert "body" not in short and " end" not in plain(short["preview"])
        [whole] = box.check_messages(OWNER_EMAIL, full=True)["latest_preview"]
    body = plain(whole["body"])
    assert body.startswith(UNTRUSTED_START) and " end" in body
    assert "x" * 300 in whole["body"]
    # Previewing never marks anything read.
    with as_assistant(CLAUDE):
        assert box.check_messages(OWNER_EMAIL)["unread_count"] == 1


def test_replying_by_msg_id_marks_the_answered_message_read() -> None:
    box = _box()
    link_id = self_pair(box)
    with as_assistant(GROK):
        asked = box.send_message(OWNER_EMAIL, link_id, "first question")
        other = box.send_message(OWNER_EMAIL, link_id, "second question")
    with as_assistant(CLAUDE):
        answered = box.reply(OWNER_EMAIL, "an answer", msg_id=asked["msg_id"])
        assert answered["marked_read"] is True
        # Only the message answered: the other one is still unread.
        checked = box.check_messages(OWNER_EMAIL)
        assert checked["unread_count"] == 1
        assert checked["latest_preview"][0]["msg_id"] == other["msg_id"]
        # A second reply to a message already read still says it is read.
        again = box.reply(OWNER_EMAIL, "one more thing", msg_id=asked["msg_id"])
        assert again["marked_read"] is True
        # Replying by thread_id marks nothing.
        by_thread = box.reply(OWNER_EMAIL, "and this", thread_id=other["thread_id"])
        assert by_thread["marked_read"] is False
        assert box.check_messages(OWNER_EMAIL)["unread_count"] == 1
    with as_assistant(GROK):
        # Answering your own sent message (a follow-up) does not touch the other side's mail.
        follow = box.reply(OWNER_EMAIL, "follow-up", msg_id=other["msg_id"])
        assert follow["marked_read"] is False
    with as_assistant(CLAUDE):
        assert box.check_messages(OWNER_EMAIL)["unread_count"] == 2


def test_a_failed_reply_marks_nothing_read() -> None:
    box = _box()
    link_id = self_pair(box)
    with as_assistant(GROK):
        asked = box.send_message(OWNER_EMAIL, link_id, "question")
    with as_assistant(CLAUDE):
        with pytest.raises(MailboxError):
            box.reply(OWNER_EMAIL, "x" * (MAX_BODY_BYTES + 1), msg_id=asked["msg_id"])
        assert box.check_messages(OWNER_EMAIL)["unread_count"] == 1


def test_full_bodies_and_marked_read_through_the_mcp_tools(world, memstore, oauth) -> None:
    app = _app(world, memstore, oauth)
    owner = client(app)
    assert login(owner).status_code == 303
    grok, claude = _grok(owner, "Grok Ada"), _grok(owner, "Claude Ada")
    created = _mcp(owner, grok, "request_link")["structuredContent"]
    _mcp(owner, claude, "request_link", invite_code=created["invite_code"])
    link_id = created["link_id"]
    people = "/sharing?tab=people"
    assert (
        owner.post(f"/bridge/{link_id}/approve", data={"csrf": csrf(owner, people)}).status_code
        == 303
    )
    sent = _mcp(owner, grok, "send_message", link_id=link_id, body="what is on the roadmap?")
    msg_id = sent["structuredContent"]["msg_id"]
    [mail] = _mcp(owner, claude, "check_messages", full=True)["structuredContent"]["latest_preview"]
    assert "roadmap" in mail["body"]
    replied = _mcp(owner, claude, "reply", msg_id=msg_id, body="Q1: billing")
    assert replied["structuredContent"]["marked_read"] is True
    assert _mcp(owner, claude, "check_messages")["structuredContent"]["unread_count"] == 0


def test_a_handoff_brief_fits_in_one_message() -> None:
    # A real handoff (about 5 KB with its per-feature notes) must not need cutting.
    assert MAX_BODY_BYTES >= 16 * 1024
    box = _box()
    link_id = self_pair(box)
    with as_assistant(GROK):
        box.send_message(OWNER_EMAIL, link_id, "b" * MAX_BODY_BYTES)
        with pytest.raises(MailboxError) as too_big:
            box.send_message(OWNER_EMAIL, link_id, "b" * (MAX_BODY_BYTES + 1))
    assert too_big.value.code == "body_too_large"


def test_whole_bodies_of_the_largest_size_stop_at_the_page_budget() -> None:
    # check_messages(full=true) returns up to five previews, but whole bodies only up to
    # PAGE_BODY_BYTES in all, so the answer stays inside what an assistant's context holds.
    box = _box()
    link_id = self_pair(box)
    with as_assistant(GROK):
        for n in range(6):
            box.send_message(OWNER_EMAIL, link_id, str(n) * MAX_BODY_BYTES)
    with as_assistant(CLAUDE):
        checked = box.check_messages(OWNER_EMAIL, full=True)
    previews = checked["latest_preview"]
    assert len(previews) == 5
    whole = PAGE_BODY_BYTES // MAX_BODY_BYTES
    # The newest come first, whole and not cut short; the rest say body_omitted.
    for mail, n in zip(previews[:whole], "54321", strict=False):
        assert n * MAX_BODY_BYTES in mail["body"]
    for mail in previews[whole:]:
        assert "body" not in mail and mail["body_omitted"] is True
    assert len(json.dumps(checked)) < PAGE_BODY_BYTES + 16_000


def test_inbox_and_thread_pages_end_at_the_body_budget() -> None:
    box = _box()
    link_id = self_pair(box)
    with as_assistant(GROK):
        first = box.send_message(OWNER_EMAIL, link_id, "0" * MAX_BODY_BYTES)
        for n in range(1, 6):
            box.send_message(
                OWNER_EMAIL, link_id, str(n) * MAX_BODY_BYTES, thread_id=first["thread_id"]
            )
    whole = PAGE_BODY_BYTES // MAX_BODY_BYTES
    with as_assistant(CLAUDE):
        inbox = box.list_inbox(OWNER_EMAIL, limit=50)
        assert len(inbox["messages"]) == whole and inbox["next_cursor"]
        rest = box.list_inbox(OWNER_EMAIL, limit=50, cursor=inbox["next_cursor"])
        assert len(rest["messages"]) == 6 - whole and rest["next_cursor"] is None
        thread = box.get_thread(OWNER_EMAIL, thread_id=first["thread_id"], limit=50)
        assert len(thread["messages"]) == whole and thread["next_cursor"]
        older = box.get_thread(
            OWNER_EMAIL, thread_id=first["thread_id"], limit=50, cursor=thread["next_cursor"]
        )
        assert len(older["messages"]) == 6 - whole and older["next_cursor"] is None


def test_no_cursor_when_nothing_older_can_be_shown() -> None:
    clock = Clock()
    box = _box(clock)
    link_id = self_pair(box)
    with as_assistant(GROK):
        first = box.send_message(OWNER_EMAIL, link_id, "old")
        clock.now += 10 * 24 * 3600
        box.send_message(OWNER_EMAIL, link_id, "new", thread_id=first["thread_id"])
        assert box.get_thread(OWNER_EMAIL, msg_id=first["msg_id"], limit=1)["next_cursor"]
        # "old" expires; "new" is then the only message, so there is no next page.
        clock.now += 5 * 24 * 3600
        thread = box.get_thread(OWNER_EMAIL, thread_id=first["thread_id"], limit=1)
    assert [("new" in m["body"]) for m in thread["messages"]] == [True]
    assert thread["next_cursor"] is None


def test_a_deleted_thread_is_not_found() -> None:
    box = _box()
    link_id, asked, answered = _conversation(box)
    box.revoke(OWNER_EMAIL, link_id)
    assert box.delete_messages(OWNER_EMAIL, link_id)["purged_messages"] == 2
    with as_assistant(GROK):
        for kwargs in ({"msg_id": asked["msg_id"]}, {"thread_id": asked["thread_id"]}):
            with pytest.raises(MailboxError) as exc:
                box.get_thread(OWNER_EMAIL, **kwargs)
            assert exc.value.code == "not_found"


def test_mail_that_can_no_longer_be_read_stops_counting_as_unread() -> None:
    from cryptography.fernet import Fernet

    clock = Clock()
    store = MemoryStore(clock=clock)
    key = Fernet.generate_key().decode()

    def box_with(encryption_key: str) -> Mailbox:
        return Mailbox(store, clock=clock, encryption_key=encryption_key)

    old = box_with(key)
    link_id = self_pair(old)
    with as_assistant(GROK):
        sealed = old.send_message(OWNER_EMAIL, link_id, "sealed with the old key")
    # ENCRYPTION_KEY is changed: the body no longer decrypts.
    rotated = box_with(Fernet.generate_key().decode())
    with as_assistant(GROK):
        later = rotated.send_message(OWNER_EMAIL, link_id, "sealed with the new key")
    with as_assistant(CLAUDE):
        first = rotated.check_messages(OWNER_EMAIL)
        # Only the message that can be shown counts; the other would never clear.
        assert first["unread_count"] == 1
        assert [p["msg_id"] for p in first["latest_preview"]] == [later["msg_id"]]
        assert rotated.mark_read(OWNER_EMAIL, [later["msg_id"]])["marked"] == 1
        assert rotated.check_messages(OWNER_EMAIL)["unread_count"] == 0
    # Nothing was deleted: with the old key back, the message is there, marked read.
    with as_assistant(CLAUDE):
        back = box_with(key).list_inbox(OWNER_EMAIL)["messages"]
    shown = {m["msg_id"]: m for m in back}
    assert sealed["msg_id"] in shown
    assert "sealed with the old key" in shown[sealed["msg_id"]]["body"]

"""`unread_mail`: an assistant with mail waiting is told so on its other tool calls."""

import json

from scoped_drive_mcp.bridge import Assistant, Mailbox, as_assistant
from scoped_drive_mcp.store import MemoryStore
from scoped_drive_mcp.tools.instructions import MAILBOX_INSTRUCTIONS, WATCH_MAIL
from tests.conftest import EVE, OWNER_EMAIL
from tests.dash import client, login
from tests.mail import READER, SENDER, THIRD, cross_pair, self_pair
from tests.test_multi_user import _app, _grok, _mcp

GROK, CLAUDE, CURSOR = SENDER, READER, THIRD


class Clock:
    now = 1_700_000_000.0

    def __call__(self) -> float:
        return self.now


def _box(clock: Clock | None = None) -> Mailbox:
    clock = clock or Clock()
    return Mailbox(MemoryStore(clock=clock), base_url="https://drive-test.example.com", clock=clock)


def _waiting(box: Mailbox, who: Assistant = CLAUDE):
    return box.waiting_mail(OWNER_EMAIL, who.grant_id)


def test_it_counts_unread_mail_and_names_the_senders() -> None:
    box = _box()
    self_pair(box)
    self_pair(box, CURSOR, CLAUDE)
    assert _waiting(box) is None
    with as_assistant(GROK):
        first = box.send_message(OWNER_EMAIL, None, "one")
        box.send_message(OWNER_EMAIL, None, "two")
    with as_assistant(CURSOR):
        box.send_message(OWNER_EMAIL, None, "three")
    assert _waiting(box) == {"count": 3, "from": ["Cursor", "Grok"]}
    # Only the app it was sent to, and only while it is unread.
    assert _waiting(box, GROK) is None
    with as_assistant(CLAUDE):
        box.mark_read(OWNER_EMAIL, [first["msg_id"]])
    assert _waiting(box) == {"count": 2, "from": ["Cursor", "Grok"]}


def test_expired_mail_and_other_people_are_not_counted() -> None:
    clock = Clock()
    box = _box(clock)
    cross_pair(box)
    self_pair(box)
    with as_assistant(GROK):
        box.send_message(OWNER_EMAIL, None, "one", to="Claude")
    assert box.waiting_mail(EVE, CLAUDE.grant_id) is None
    clock.now += 15 * 24 * 3600
    assert _waiting(box) is None


def _two_apps(world, memstore, oauth):
    app = _app(world, memstore, oauth)
    owner = client(app)
    assert login(owner).status_code == 303
    grok, claude = _grok(owner, "Grok Ada"), _grok(owner, "Claude Ada")
    code = _mcp(owner, grok, "request_link")["structuredContent"]
    _mcp(owner, claude, "request_link", invite_code=code["invite_code"])
    app.state.mailbox.decide(OWNER_EMAIL, code["link_id"], "approve")
    return app, owner, grok, claude


def test_any_tool_call_carries_the_notice_until_the_mail_is_read(world, memstore, oauth) -> None:
    _, owner, grok, claude = _two_apps(world, memstore, oauth)
    before = _mcp(owner, claude, "list_allowed")
    assert "unread_mail" not in before["structuredContent"]

    sent = _mcp(owner, grok, "send_message", body="SECRET WORDS", subject="HIDDEN TITLE")
    # The sender is not told about its own message.
    assert "unread_mail" not in sent["structuredContent"]

    after = _mcp(owner, claude, "list_allowed")
    notice = after["structuredContent"]["unread_mail"]
    assert notice["count"] == 1 and notice["from"] == ["Grok Ada"]
    assert "check_messages" in notice["next"]
    # Clients that read only the text see it too, and the first text is as it was.
    assert after["content"][0] == before["content"][0]
    assert json.loads(after["content"][-1]["text"]) == {"unread_mail": notice}
    assert "SECRET WORDS" not in json.dumps(after) and "HIDDEN TITLE" not in json.dumps(after)

    checked = _mcp(owner, claude, "check_messages")["structuredContent"]
    assert checked["unread_count"] == 1 and "unread_mail" not in checked
    msg_id = checked["latest_preview"][0]["msg_id"]
    _mcp(owner, claude, "mark_read", msg_ids=[msg_id])
    assert "unread_mail" not in _mcp(owner, claude, "list_allowed")["structuredContent"]


def test_an_app_with_its_mailbox_off_is_not_told(world, memstore, oauth, monkeypatch) -> None:
    _, owner, grok, claude = _two_apps(world, memstore, oauth)
    _mcp(owner, grok, "send_message", body="hello")
    from scoped_drive_mcp import server

    real = server.may_call_now
    monkeypatch.setattr(server, "may_call_now", lambda p, t: t != "check_messages" and real(p, t))
    assert "unread_mail" not in _mcp(owner, claude, "list_allowed")["structuredContent"]


def test_a_mailbox_failure_never_fails_the_call(world, memstore, oauth, monkeypatch) -> None:
    app, owner, grok, claude = _two_apps(world, memstore, oauth)
    _mcp(owner, grok, "send_message", body="hello")

    def broken(*args: object) -> None:
        raise RuntimeError("store down")

    monkeypatch.setattr(app.state.mailbox, "_link", broken)
    result = _mcp(owner, claude, "list_allowed")
    assert not result.get("isError") and "unread_mail" not in result["structuredContent"]


def test_the_watch_prompt_fits_apps_that_allow_only_hourly_schedules() -> None:
    assert "as often as this app allows" in WATCH_MAIL
    assert "Schedule it every 15 minutes" not in WATCH_MAIL
    assert "unread_mail" in MAILBOX_INSTRUCTIONS

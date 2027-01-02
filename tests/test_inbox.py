"""The Inbox: one list of what waits for the person, with read marks kept on the server."""

import json

import pytest

from botrbac_server.access import AccessRequest
from botrbac_server.humanize import human_size
from botrbac_server.inbox import (
    FORCED_UNREAD,
    READ_KEY,
    ReadMarks,
    drop_items,
    gather,
    mail_items,
    pairing_items,
    request_items,
)
from botrbac_server.store import MemoryStore
from tests.conftest import OWNER_EMAIL
from tests.dash import client, csrf, login, mcp_call, post
from tests.test_external_sharing import _error
from tests.test_multi_user import _app, _grok, _mcp


def _request(rid: str, status: str = "pending", **extra) -> AccessRequest:
    fields = {
        "id": rid,
        "file_id": "f1",
        "file_name": "notes.txt",
        "description": None,
        "tool": "read_file",
        "token_name": "viewer-tok",
        "reason": None,
        "status": status,
        "created_at": "2026-12-01T10:00:00+00:00",
    }
    return AccessRequest(**{**fields, **extra})


def _conversation(cid: str, last_at: str, body: str = "hello") -> dict:
    return {
        "id": cid,
        "last_at": last_at,
        "people": ["Grok", "Claude"],
        "messages": [{"from": "Grok", "to": "Claude", "body": body, "created_at": last_at}],
    }


# ---- read marks -------------------------------------------------------------------


def test_a_waiting_request_stays_unread_until_it_is_decided() -> None:
    store = MemoryStore()
    items = request_items([_request("r1")], {})
    marks = ReadMarks(store)
    marks.apply(items, marks.load())
    assert items[0].unread and items[0].waiting
    marks.mark_read(items, "request:r1")
    assert items[0].unread
    assert marks.mark_all_read(items) == 1
    assert items[0].unread
    # Decided, it is history: not unread, and nothing is kept for it.
    decided = request_items([_request("r1", status="approved")], {})
    marks.apply(decided, marks.load())
    assert not decided[0].unread and decided[0].status == "Approved"


def test_a_conversation_is_unread_again_when_a_message_arrives() -> None:
    store = MemoryStore()
    marks = ReadMarks(store)
    items = mail_items([_conversation("c1", "2026-12-01T10:00:00+00:00")])
    marks.apply(items, marks.load())
    assert items[0].unread and not items[0].waiting
    marks.mark_read(items, "mail:c1")
    assert not items[0].unread
    newer = mail_items([_conversation("c1", "2026-12-01T11:00:00+00:00")])
    marks.apply(newer, marks.load())
    assert newer[0].unread


def test_mark_unread_and_marks_for_items_that_are_gone() -> None:
    store = MemoryStore()
    marks = ReadMarks(store)
    items = request_items([_request("old", status="denied")], {}) + drop_items(
        [{"id": "d1", "from": "eve@example.com", "name": "a.csv", "at": "2026-12-01T09:00:00Z"}],
        human_size,
    )
    marks.apply(items, marks.load())
    assert [i.unread for i in items] == [False, True]
    marks.mark_unread(items, "request:old")
    marks.mark_read(items, "drop:d1")
    assert marks.load() == {"request:old": FORCED_UNREAD, "drop:d1": "2026-12-01T09:00:00Z"}
    assert [i.unread for i in items] == [True, False]
    # An unknown key is not stored, and marks for items no longer listed are dropped.
    marks.mark_unread(items[:1], "request:nope")
    assert json.loads(store.get(READ_KEY)) == {"request:old": FORCED_UNREAD}


def test_items_come_newest_first_and_only_pairings_waiting_on_you() -> None:
    links = [
        {
            "link_id": "a",
            "status": "pending_approval",
            "you_approved": False,
            "you": "me@x.com",
            "peer_email": "eve@x.com",
            "created_at": "2026-12-03T00:00:00Z",
            "manage_url": "/p",
        },
        {
            "link_id": "b",
            "status": "pending_approval",
            "you_approved": True,
            "you": "me@x.com",
            "peer_email": "bob@x.com",
            "created_at": "2026-12-04T00:00:00Z",
        },
        {
            "link_id": "c",
            "status": "active",
            "you": "me@x.com",
            "peer_email": "z@x.com",
            "created_at": "2026-12-04T00:00:00Z",
        },
    ]
    items = gather(
        request_items([_request("r1")], {}),
        pairing_items(links),
        mail_items([_conversation("c1", "2026-12-02T00:00:00+00:00")]),
    )
    assert [i.key for i in items] == ["pairing:a", "mail:c1", "request:r1"]
    assert items[0].title == "Pair with eve@x.com" and items[0].href == "/p"


def test_one_click_approve_only_for_a_drive_file_that_was_found() -> None:
    found, unnamed, onedrive = request_items(
        [
            _request("a"),
            _request("b", file_id=None, file_name=None, description="the memo"),
            _request("c", source="onedrive"),
        ],
        {},
    )
    assert found.request is not None
    assert unnamed.request is None
    assert unnamed.title.endswith(" asks for a file it describes as “the memo”")
    assert ("The assistant says it is", "the memo (Google Drive)") in unnamed.facts
    assert ("Item", "notes.txt (Google Drive)") in found.facts
    assert onedrive.request is None and "OneDrive" in onedrive.kind_label


# ---- the page --------------------------------------------------------------------


@pytest.fixture
def c(p2_app):
    c = client(p2_app)
    login(c)
    return c


def test_inbox_lists_a_request_and_approving_returns_to_it(c, p2_app) -> None:
    filed = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]
    rid = filed["request_id"]
    page = c.get("/inbox").text
    assert 'aria-label="1 waiting"' in page
    assert "asks for “payroll.txt”" in page and f"item=request%3A{rid}" in page
    opened = c.get(f"/inbox?item=request:{rid}").text
    assert f'action="/requests/{rid}/approve"' in opened and 'name="next" value="/inbox"' in opened
    assert "Stays in Unread until you decide." in opened
    done = post(c, f"/requests/{rid}/approve", next="/inbox")
    assert done.status_code == 303 and done.headers["location"] == "/inbox"
    after = c.get("/inbox").text
    assert "You’re all caught up." in after and 'aria-label="1 waiting"' not in after
    history = c.get("/inbox?show=all").text
    assert "asked for “payroll.txt”" in history and '<span class="pill ok">Approved' in history


def test_a_folder_request_has_no_one_click_approve(c, p2_app) -> None:
    """Audit 2026-12-11: the one-click Approve said "only this one item, not the folder it
    is in" for a request that was itself a folder, and approving it allowed everything in
    the folder. A folder now goes to the Requests page, and the Inbox says it is one."""
    rid = mcp_call(c, "list_folder", folder_id="priv")["structuredContent"]["request_id"]
    opened = c.get(f"/inbox?item=request:{rid}").text
    assert f'action="/requests/{rid}/approve"' not in opened
    assert "only this one item" not in opened
    assert "<dt>Type</dt><dd>Folder</dd>" in opened
    assert f'href="/requests/{rid}"' in opened
    # A single file keeps its one click, and says what it is.
    rid = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]["request_id"]
    opened = c.get(f"/inbox?item=request:{rid}").text
    assert f'action="/requests/{rid}/approve"' in opened
    assert "This allows only this one item, not the folder it is in." in opened
    assert "<dt>Type</dt><dd>Text</dd>" in opened


def test_the_requests_page_has_no_one_click_approve_for_a_folder(c, p2_app) -> None:
    """Red team 2026-12-17: the Inbox's half of the 2026-12-11 fix never reached the
    Requests page, whose row still offered one-click Approve on a folder with "This allows
    only this one item". Both pages now share AccessRequest.one_click."""
    folder = mcp_call(c, "list_folder", folder_id="priv")["structuredContent"]["request_id"]
    file = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]["request_id"]
    page = c.get("/requests").text
    assert f'action="/requests/{folder}/approve"' not in page
    assert f'href="/requests/{folder}"' in page
    assert f'action="/requests/{file}/approve"' in page
    assert page.count("This allows only this one item, not the folder it is in.") == 1


def test_one_click_approve_by_the_type_the_request_recorded() -> None:
    """Audit 2026-12-11: folders and shortcuts get no one click. A request filed before
    the type was kept still gets one, without claiming it is only one item."""
    folder, shortcut, file, older = request_items(
        [
            _request("a", mime_type="application/vnd.google-apps.folder"),
            _request("b", mime_type="application/vnd.google-apps.shortcut"),
            _request("c", mime_type="text/plain"),
            _request("d"),
        ],
        {},
    )
    assert folder.request is None and ("Type", "Folder") in folder.facts
    assert shortcut.request is None
    assert file.request is not None and "only this one item" in file.request.one_click_confirm(
        file.who
    )
    asked = older.request.one_click_confirm(older.who) if older.request else ""
    assert older.request is not None and "only this one item" not in asked
    assert "If it is a folder, everything in it is allowed too" in asked
    assert not any(label == "Type" for label, _ in older.facts)


def test_an_assistants_words_are_shown_as_text_never_as_markup_or_links(c) -> None:
    reason = 'Open <a href="https://evil.example">this</a> <script>alert(1)</script> now'
    filed = mcp_call(c, "request_access", description="the memo", reason=reason)
    rid = filed["structuredContent"]["request_id"]
    page = c.get(f"/inbox?item=request:{rid}").text
    assert "In the assistant’s words (not checked by Bot RBAC)" in page
    assert "<script>alert(1)" not in page and 'href="https://evil.example"' not in page
    assert "&lt;script&gt;" in page


def test_mark_all_read_keeps_what_waits_and_says_so(c) -> None:
    mcp_call(c, "read_file", file_id="priv-secret")
    token = csrf(c, "/inbox")
    done = c.post("/inbox/mark", data={"csrf": token, "action": "all"})
    assert done.status_code == 303 and done.headers["location"] == "/inbox"
    assert "Marked read. 1 still waiting for your decision." in c.get("/inbox").text
    # A form without the page's token changes nothing.
    assert c.post("/inbox/mark", data={"action": "all"}).status_code == 403


def test_an_unknown_item_and_signed_out(c, p2_app) -> None:
    assert "That item is no longer here." in c.get("/inbox?item=request:nope").text
    signed_out = client(p2_app).get("/inbox")
    assert signed_out.status_code == 303 and signed_out.headers["location"].startswith("/login")


def test_own_assistants_pairing_then_mail_in_the_inbox(world, memstore, oauth) -> None:
    app = _app(world, memstore, oauth)
    owner = client(app)
    assert login(owner).status_code == 303
    grok, claude = _grok(owner, "Grok Ada"), _grok(owner, "Claude Ada")
    created = _mcp(owner, grok, "request_link")["structuredContent"]
    _mcp(owner, claude, "request_link", invite_code=created["invite_code"])
    link_id = created["link_id"]
    page = owner.get("/inbox").text
    assert "Pair two of your assistants" in page and 'aria-label="1 waiting"' in page
    approved = owner.post(
        f"/bridge/{link_id}/approve", data={"csrf": csrf(owner, "/inbox"), "next": "/inbox"}
    )
    assert approved.status_code == 303
    sent = _mcp(owner, grok, "send_message", link_id=link_id, body="see https://x.example/a")
    assert sent["isError"] is False, _error(sent)

    page = owner.get("/inbox").text
    assert "1 message between Grok Ada and Claude Ada" in page
    key = next(i.key for i in _items(app) if i.kind == "mail")
    opened = owner.get(f"/inbox?item={key}").text
    assert "Latest message, from Grok Ada (plain text)" in opened
    assert 'href="https://x.example/a"' not in opened
    assert "You’re all caught up." in owner.get("/inbox").text  # opening it read it
    # Reading it in the Inbox marks nothing read for the assistant.
    assert _mcp(owner, claude, "check_messages")["structuredContent"]["unread_count"] == 1
    owner.post("/inbox/mark", data={"csrf": csrf(owner, "/inbox"), "action": "unread", "item": key})
    assert "1 message between Grok Ada and Claude Ada" in owner.get("/inbox").text


def _items(app):
    from botrbac_server.auth import current_actor
    from botrbac_server.pages.settings import group_conversations

    reset = current_actor.set(OWNER_EMAIL)
    try:
        convos = group_conversations(app.state.mailbox.owner_messages(OWNER_EMAIL))
    finally:
        current_actor.reset(reset)
    return mail_items(convos)


def test_mark_unread_on_a_waiting_request_does_not_outlive_the_decision() -> None:
    store = MemoryStore()
    marks = ReadMarks(store)
    waiting = request_items([_request("r1")], {})
    marks.mark_unread(waiting, "request:r1")
    assert marks.load() == {}
    decided = request_items([_request("r1", status="denied")], {})
    marks.apply(decided, marks.load())
    assert not decided[0].unread


def test_opening_an_item_reuses_the_marks_already_loaded() -> None:
    store = MemoryStore()
    marks = ReadMarks(store)
    items = mail_items([_conversation("c1", "2026-12-01T10:00:00+00:00")])
    loaded = marks.load()
    reads: list[str] = []
    original = store.get

    def spy(key: str) -> str | None:
        reads.append(key)
        return original(key)

    store.get = spy  # type: ignore[method-assign]
    marks.mark_read(items, "mail:c1", loaded)
    assert reads == [] and not items[0].unread
    assert loaded == {}  # the caller's copy is left as it was


def test_a_refused_file_the_assistant_described_is_labelled_as_its_words() -> None:
    # A refused read (Google gave no name) that the assistant then described.
    (item,) = request_items([_request("r1", file_name=None, description="Q3 budget")], {})
    assert item.title.endswith("asks for a file it describes as “Q3 budget”")
    assert ("The assistant says it is", "Q3 budget (Google Drive)") in item.facts
    assert all(label != "Item" for label, _ in item.facts)
    assert item.request is None  # no one-click approve for a file only described


# ---- several requests at once, and looking again ------------------------------------


def _ask(c, what: str) -> str:
    filed = mcp_call(c, "request_access", description=what, reason="for a test")
    return filed["structuredContent"]["request_id"]


def _status(c, rid: str) -> str:
    return mcp_call(c, "check_access_request", request_id=rid)["structuredContent"]["status"]


def test_tick_boxes_only_with_several_requests_waiting(c) -> None:
    one = _ask(c, "memo one")
    for page in ("/inbox", "/requests"):
        assert "batch-requests" not in c.get(page).text
    two = _ask(c, "memo two")
    for page in ("/inbox", "/requests"):
        text = c.get(page).text
        assert 'action="/requests/deny"' in text
        for rid in (one, two):
            assert f'name="request" value="{rid}" form="batch-requests"' in text


def test_ticked_requests_are_denied_and_the_others_still_wait(c) -> None:
    one, two, three = (_ask(c, f"memo {n}") for n in ("one", "two", "three"))
    done = post(c, "/requests/deny", request=[one, two], next="/inbox")
    assert done.status_code == 303 and done.headers["location"] == "/inbox"
    page = c.get("/inbox").text
    assert "2 requests denied." in page and 'aria-label="1 waiting"' in page
    assert [_status(c, r) for r in (one, two, three)] == ["denied", "denied", "pending"]


def test_denying_several_never_undoes_a_decision(c) -> None:
    """A request approved in another tab, and one that is gone, are skipped."""
    rid = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]["request_id"]
    waiting = _ask(c, "memo one")
    assert post(c, f"/requests/{rid}/approve").status_code == 303
    c.get("/inbox")
    done = post(c, "/requests/deny", request=[rid, waiting, "nope"], next="/requests")
    assert done.headers["location"] == "/requests"
    assert "1 request denied. 2 already decided or expired." in c.get("/requests").text
    assert _status(c, rid) == "approved" and _status(c, waiting) == "denied"
    assert not mcp_call(c, "read_file", file_id="priv-secret").get("isError")


def test_denying_several_refuses_without_token_ticks_or_a_safe_return(c, p2_app) -> None:
    rid = _ask(c, "memo one")
    assert c.post("/requests/deny", data={"request": rid}).status_code == 403
    signed_out = client(p2_app).post("/requests/deny", data={"request": rid})
    assert signed_out.status_code == 403
    away = post(c, "/requests/deny", next="https://evil.example")
    assert away.headers["location"] == "/inbox"
    assert "Tick at least one request first." in c.get("/inbox").text
    post(c, "/requests/deny", request=[f"r{n}" for n in range(101)])
    assert "Choose at most 100 requests at a time." in c.get("/inbox").text
    assert _status(c, rid) == "pending"


def test_a_page_that_only_looks_again_reads_nothing(world, memstore, oauth) -> None:
    """ui.js fetches the Inbox in the background with `peek`. A wake-up note or a message
    that came in meanwhile must not count as read because its conversation is open."""
    items = [_conversation("c1", "2026-12-01T10:00:00+00:00")]
    app = _app(world, memstore, oauth)
    owner = client(app)
    assert login(owner).status_code == 303
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("botrbac_server.pages.inbox.group_conversations", lambda _messages: items)
        key = mail_items(items)[0].key
        assert 'class="inbox-row unread"' in owner.get("/inbox").text
        assert 'class="inbox-row unread"' in owner.get(f"/inbox?item={key}&peek=1").text
        assert 'class="inbox-row unread"' in owner.get("/inbox").text
        owner.get(f"/inbox?item={key}")
        assert 'class="inbox-row unread"' not in owner.get("/inbox").text


def test_denying_several_says_when_one_is_open_some_other_way(c) -> None:
    rid = mcp_call(c, "read_file", file_id="priv-secret")["structuredContent"]["request_id"]
    other = _ask(c, "memo one")
    assert post(c, "/grant", file_id="priv-secret").status_code == 303
    c.get("/inbox")
    post(c, "/requests/deny", request=[rid, other])
    page = c.get("/inbox").text
    assert "Assistants can still open some of these: “payroll.txt” on your Allowed list." in page

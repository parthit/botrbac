"""A named role whose owner turned on "message your other assistants": two assistants,
each limited to its own role's files, exchange mail and nothing else crosses."""

import json
from dataclasses import replace

import pytest

from botrbac_server.agent_roles import AgentRole, AgentRoles
from botrbac_server.auth import Principal
from botrbac_server.bridge import Mailbox, MailboxError, as_assistant
from botrbac_server.config import Role
from botrbac_server.policy import (
    AGENT_ROLE_MAIL_TOOLS,
    AGENT_ROLE_TOOLS,
    ATTACHMENT_READ_TOOLS,
    LIST_ONLY_TOOLS,
    PermissionDeniedError,
    check_permission,
    may_call,
)
from botrbac_server.store import MemoryStore, PrefixedStore
from tests.conftest import EVE, OWNER_EMAIL, offered
from tests.dash import client, csrf, login, post
from tests.mail import READER, SENDER, THIRD, cross_pair, legacy_peer_mail, self_pair
from tests.test_agent_roles import (
    ROLE_RESOURCE,
    error_text,
    role_call,
    role_connect,
    role_tools,
)
from tests.test_mcp_oauth import GROK as GROK_URI
from tests.test_mcp_oauth import LIST, auth_params, bearer, call_tool, connect, register

PEOPLE = "/sharing?tab=people"
GROK, CLAUDE = replace(SENDER, scoped=True), replace(READER, scoped=True)


@pytest.fixture
def owner_c(p2_app):
    c = client(p2_app)
    assert login(c).status_code == 303
    for file_id in ("proj", "loose-doc", "loose-two"):
        assert post(c, "/grant", file_id=file_id).status_code == 303
    return c


def save_role(c, name: str, *items: str, mailbox: bool = True, level: str = "viewer"):
    extra = {"mailbox_shown": "1", **({"mailbox": "on"} if mailbox else {})}
    done = post(c, "/roles/save", name=name, level=level, item=list(items), **extra)
    assert done.status_code == 303
    return done


def tools_at(c, slug: str, token: str) -> set[str]:
    listed = c.post(f"/mcp/role/{slug}", json=LIST, headers=bearer(token))
    assert listed.status_code == 200, listed.text
    return offered(listed.json()["result"]["tools"])


def call_at(c, slug: str, token: str, tool: str, **arguments) -> dict:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    r = c.post(f"/mcp/role/{slug}", json=body, headers=bearer(token))
    assert r.status_code == 200, r.text
    return r.json()["result"]


def _box() -> Mailbox:
    store = MemoryStore(clock=lambda: 1_700_000_000.0)
    return Mailbox(store, base_url="https://drive-test.example.com", clock=store._clock)


# ---- the pieces ------------------------------------------------------------


def test_the_switch_is_off_unless_the_record_says_true() -> None:
    roles = AgentRoles(PrefixedStore(MemoryStore()))
    assert roles.save("Quiet", "viewer", ["a"], {"a"}).mailbox is False
    assert roles.save("Chatty", "viewer", ["a"], {"a"}, mailbox=True).mailbox is True
    assert roles.get("chatty").mailbox is True
    # Saving again without it turns it off.
    assert roles.save("Chatty", "viewer", ["a"], {"a"}, slug="chatty").mailbox is False
    for odd in ("yes", 1, "true", None):
        raw = json.dumps({"slug": "x", "level": "viewer", "items": ["a"], "mailbox": odd})
        assert AgentRole.from_json(raw).mailbox is False


def test_the_tool_check_adds_only_the_mailbox() -> None:
    plain = Principal(token_name="app", role=Role.ADMIN, agent_role="r", grant_id="g")
    mail = replace(plain, role_mailbox=True)
    # Opening attachments also needs the role's own attachments:read (test_attachments.py).
    for tool in AGENT_ROLE_MAIL_TOOLS - ATTACHMENT_READ_TOOLS:
        assert may_call(plain, tool) is False and may_call(mail, tool) is True
        with pytest.raises(PermissionDeniedError) as exc:
            check_permission(plain, tool)
        assert "message their other assistants" in str(exc.value)
    for tool in AGENT_ROLE_TOOLS:
        assert may_call(mail, tool) is True
    # Nothing else comes with it.
    for tool in (
        "request_access",
        "list_shared_with_me",
        "send_file",
        "list_drops",
        "notion_search",
    ):
        assert may_call(mail, tool) is False, tool
    # The app's own Mailbox switch still counts.
    assert may_call(replace(mail, tools_off=AGENT_ROLE_MAIL_TOOLS), "send_message") is False


def test_a_scoped_assistant_pairs_only_with_its_own_persons_assistants() -> None:
    box = _box()
    # Another person's invite is answered like a code that does not exist.
    theirs = box.request_link(EVE, new_invite=True)
    with as_assistant(GROK), pytest.raises(MailboxError) as exc:
        box.request_link(OWNER_EMAIL, theirs["invite_code"])
    assert exc.value.code == "invite_not_found"
    assert box._peer(theirs["link_id"]) is None
    # Its own invite cannot be joined by another person.
    with as_assistant(GROK):
        mine = box.request_link(OWNER_EMAIL)
        assert "own assistants" in mine["next_step"]
        assert box.request_link(OWNER_EMAIL)["link_id"] == mine["link_id"]
    with pytest.raises(MailboxError) as exc:
        box.request_link(EVE, mine["invite_code"])
    assert exc.value.code == "invite_not_found"
    assert box._peer(mine["link_id"]) is None
    # Another of the person's assistants can, scoped or not.
    with as_assistant(CLAUDE):
        joined = box.request_link(OWNER_EMAIL, mine["invite_code"])
    assert joined["same_account"] is True and joined["status"] == "pending_approval"


def test_a_scoped_assistant_sees_only_its_own_pairings_and_mail() -> None:
    box = _box()
    with_eve = cross_pair(box)
    others = self_pair(box, READER, THIRD)
    mine = self_pair(box, GROK, READER)
    account_mail = legacy_peer_mail(box, with_eve, EVE, OWNER_EMAIL, "old account mail")
    with as_assistant(READER):
        box.send_message(OWNER_EMAIL, mine, "what does folder A say?")
    with as_assistant(GROK):
        listed = box.list_links(OWNER_EMAIL)["links"]
        assert [link["link_id"] for link in listed] == [mine]
        assert EVE not in json.dumps(listed)
        for hidden in (with_eve, others):
            with pytest.raises(MailboxError) as exc:
                box.send_message(OWNER_EMAIL, hidden, "hi")
            assert exc.value.code == "not_found"
            with pytest.raises(MailboxError):
                box.list_inbox(OWNER_EMAIL, link_id=hidden)
        inbox = box.list_inbox(OWNER_EMAIL)["messages"]
        assert len(inbox) == 1 and "folder A" in inbox[0]["body"]
        with pytest.raises(MailboxError):
            box.reply(OWNER_EMAIL, "x", msg_id=account_mail)
        assert box.mark_read(OWNER_EMAIL, [account_mail])["marked"] == 0
        assert box.reply(OWNER_EMAIL, "A says 42", msg_id=inbox[0]["msg_id"])["msg_id"]
    with as_assistant(READER):
        assert box.check_messages(OWNER_EMAIL)["unread_count"] == 1


# ---- through the server ----------------------------------------------------


def test_two_roles_message_each_other_and_keep_their_own_files(owner_c, everything_set_up) -> None:
    save_role(owner_c, "Folder A", "loose-doc")
    save_role(owner_c, "Folder B", "proj")
    _c, grok = role_connect(owner_c, "folder-a", role="admin")
    _c, claude = role_connect(owner_c, "folder-b", role="admin")
    grok, claude = grok["access_token"], claude["access_token"]

    names = tools_at(owner_c, "folder-a", grok)
    assert AGENT_ROLE_MAIL_TOOLS - ATTACHMENT_READ_TOOLS <= names
    assert not names & ATTACHMENT_READ_TOOLS  # attachments stay off until the owner allows
    assert not names & {"request_access", "list_shared_with_me", "send_file", "list_drops"}

    created = call_at(owner_c, "folder-a", grok, "request_link")["structuredContent"]
    joined = call_at(
        owner_c, "folder-b", claude, "request_link", invite_code=created["invite_code"]
    )
    assert joined["structuredContent"]["same_account"] is True
    link_id = created["link_id"]
    # Nothing moves until the person approves the pair.
    early = call_at(owner_c, "folder-a", grok, "send_message", link_id=link_id, body="x")
    assert early["structuredContent"]["error"] == "link_pending"
    done = owner_c.post(f"/bridge/{link_id}/approve", data={"csrf": csrf(owner_c, PEOPLE)})
    assert done.status_code == 303

    asked = call_at(
        owner_c, "folder-a", grok, "send_message", link_id=link_id, body="what do the notes say?"
    )
    assert asked["isError"] is False, asked
    inbox = call_at(owner_c, "folder-b", claude, "list_inbox")["structuredContent"]["messages"]
    assert len(inbox) == 1 and "what do the notes say?" in inbox[0]["body"]
    # Claude answers from its own folder; Grok cannot open that file itself.
    notes = call_at(owner_c, "folder-b", claude, "read_file", file_id="proj-notes")
    assert notes["isError"] is False
    answered = call_at(
        owner_c, "folder-b", claude, "reply", body="they say: ship it", msg_id=inbox[0]["msg_id"]
    )
    assert answered["isError"] is False, answered
    got = call_at(owner_c, "folder-a", grok, "list_inbox")["structuredContent"]["messages"]
    assert "ship it" in got[0]["body"]
    error_text(call_at(owner_c, "folder-a", grok, "read_file", file_id="proj-notes"))
    error_text(call_at(owner_c, "folder-b", claude, "read_file", file_id="loose-doc"))
    assert call_at(owner_c, "folder-a", grok, "read_file", file_id="loose-doc")["isError"] is False


def test_a_role_assistant_can_message_one_on_plain_mcp(owner_c) -> None:
    save_role(owner_c, "Folder A", "loose-doc")
    _c, scoped = role_connect(owner_c, "folder-a")
    _c, whole = connect(owner_c)
    created = call_tool(owner_c, whole["access_token"], "request_link")["structuredContent"]
    joined = call_at(
        owner_c,
        "folder-a",
        scoped["access_token"],
        "request_link",
        invite_code=created["invite_code"],
    )
    assert joined["structuredContent"]["same_account"] is True


def test_the_mailbox_stays_off_for_a_role_until_its_owner_turns_it_on(owner_c) -> None:
    save_role(owner_c, "Quiet", "loose-doc", mailbox=False)
    assert "No mailbox" in owner_c.get("/connections").text
    assert 'id="audience-mail-note"' not in owner_c.get("/files?tab=allowed").text
    _c, tokens = role_connect(owner_c, "quiet")
    token = tokens["access_token"]
    assert tools_at(owner_c, "quiet", token) == set(AGENT_ROLE_TOOLS) - LIST_ONLY_TOOLS - {
        "save_export",
        "start_upload",
        "append_chunk",
        "finish_upload",
        "cancel_upload",
        "create_folder",
        "create_doc",
        "upload_file",
        "update_file_content",
        "rename_file",
        "trash_file",
    }
    refused = call_at(owner_c, "quiet", token, "check_messages")
    assert "message their other assistants" in error_text(refused)
    # Turning it on reaches the connection on its next call; turning it off again too.
    post(
        owner_c,
        "/roles/save",
        slug="quiet",
        name="Quiet",
        level="viewer",
        item=["loose-doc"],
        mailbox="on",
        mailbox_shown="1",
    )
    assert "Can message your other assistants" in owner_c.get("/connections").text
    assert 'id="audience-mail-note"' in owner_c.get("/files?tab=allowed").text
    assert call_at(owner_c, "quiet", token, "check_messages")["isError"] is False
    # A form that never showed the box leaves the switch as it was.
    post(owner_c, "/roles/save", slug="quiet", name="Quiet", level="viewer", item=["loose-doc"])
    assert call_at(owner_c, "quiet", token, "check_messages")["isError"] is False
    post(
        owner_c,
        "/roles/save",
        slug="quiet",
        name="Quiet",
        level="viewer",
        item=["loose-doc"],
        mailbox_shown="1",
    )
    error_text(call_at(owner_c, "quiet", token, "check_messages"))


def test_an_api_token_on_a_mailbox_role_gets_no_mailbox(owner_c) -> None:
    # A mailbox address is a connected app; a pre-shared token is not one.
    save_role(owner_c, "Folder A", "loose-doc", level="admin")
    assert role_tools(owner_c, "folder-a") == set(AGENT_ROLE_TOOLS) - LIST_ONLY_TOOLS
    refused = role_call(owner_c, "folder-a", "check_messages")
    assert "not available through a named role" in error_text(refused)


def test_the_consent_page_says_the_role_can_message(owner_c) -> None:
    save_role(owner_c, "Folder A", "loose-doc")
    save_role(owner_c, "Quiet", "loose-doc", mailbox=False)
    client_id = register(owner_c, GROK_URI).json()["client_id"]
    _v, params = auth_params(client_id, GROK_URI, resource=ROLE_RESOURCE + "folder-a")
    assert 'id="consent-role-mailbox"' in owner_c.get("/oauth/authorize", params=params).text
    _v, params = auth_params(client_id, GROK_URI, resource=ROLE_RESOURCE + "quiet")
    assert 'id="consent-role-mailbox"' not in owner_c.get("/oauth/authorize", params=params).text

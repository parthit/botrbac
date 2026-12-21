"""A pairing card says who started or joined it, and an assistant never sees an invite code
its human or another assistant made (bridge/pairing.py)."""

import json

import pytest

from scoped_drive_mcp.audit import app_tag
from scoped_drive_mcp.bridge import MailboxError, as_assistant
from scoped_drive_mcp.rendering import started_text
from tests.conftest import EVE, OWNER_EMAIL
from tests.dash import client, login, mcp_call, post
from tests.mail import READER, SENDER
from tests.test_multi_user import _app, _grok, _mcp
from tests.test_wake import _wake_box


@pytest.fixture
def two(world, memstore, oauth):
    app = _app(world, memstore, oauth)
    owner, eve = client(app), client(app)
    login(owner)
    login(eve, "eve-code")
    return app, owner, eve


def _card(c, link_id: str) -> str:
    page = c.get("/sharing?tab=people").text
    return page.split(f'id="link-{link_id}"', 1)[1].split('<div class="card"', 1)[0]


def test_a_join_by_an_assistant_is_marked_on_the_card_and_in_the_inbox(two) -> None:
    app, owner, eve = two
    code = app.state.mailbox.request_link(EVE)["invite_code"]
    token = _grok(owner, "Grok Ada")
    joined = _mcp(owner, token, "request_link", invite_code=code)["structuredContent"]
    card = _card(owner, joined["link_id"])
    assert "Joined by your assistant “Grok Ada”" in card and "not by you" in card
    assert "You did not join this on the dashboard" in card and 'class="warn"' in card
    inbox = owner.get("/inbox?item=pairing:" + joined["link_id"]).text
    assert "Joined by your assistant “Grok Ada”" in inbox
    # Which assistants the other person has is not Eve's to see.
    assert "Grok Ada" not in eve.get("/sharing?tab=people").text
    assert "Grok Ada" not in json.dumps(app.state.mailbox.list_links(EVE))
    assert "Started by you on the dashboard" in _card(eve, joined["link_id"])


def test_a_join_on_the_dashboard_says_by_you(two) -> None:
    app, owner, _eve = two
    made = app.state.mailbox.request_link(EVE)
    post(owner, "/bridge/join", invite_code=made["invite_code"])
    card = _card(owner, made["link_id"])
    assert "Joined by you on the dashboard" in card
    assert "You did not" not in card


def test_the_joining_app_is_kept_with_its_tag_and_only_once() -> None:
    box = _wake_box([])
    made = box.request_link(EVE)
    with as_assistant(SENDER):
        box.request_link(OWNER_EMAIL, made["invite_code"])
    box.request_link(OWNER_EMAIL, made["invite_code"])  # the human, afterwards
    link = box._link(made["link_id"])
    assert link["joined_by"]["how"] == "assistant"
    assert link["joined_by"]["app"] == app_tag(SENDER.grant_id)
    assert link["made_by"]["how"] == "dashboard"


def test_a_pairing_from_before_says_it_is_not_recorded() -> None:
    box = _wake_box([])
    made = box.request_link(EVE)
    box.request_link(OWNER_EMAIL, made["invite_code"])
    key = f"bridge:link:{made['link_id']}"
    link = json.loads(box.store.get(key))
    link.pop("joined_by"), link.pop("made_by")
    box.store.set(key, json.dumps(link))
    [seen] = box.list_links(OWNER_EMAIL)["links"]
    assert started_text(seen["started_by"]) == "Not recorded"
    assert box.decide(OWNER_EMAIL, made["link_id"], "approve")["status"] == "pending_approval"


def test_an_assistant_never_gets_a_code_it_did_not_make(two) -> None:
    app, owner, _eve = two
    post(owner, "/bridge/invite")
    code = app.state.mailbox.list_links(OWNER_EMAIL)["links"][0]["invite_code"]
    first, second = _grok(owner, "Grok Ada"), _grok(owner, "Grok Two")
    mine = _mcp(owner, first, "request_link")["structuredContent"]
    assert mine["invite_code"] != code and mine["reused"] is False
    # Its own is still handed back on a second call.
    assert _mcp(owner, first, "request_link")["structuredContent"]["reused"] is True
    for token in (first, second):
        listed = json.dumps(_mcp(owner, token, "list_links")["structuredContent"])
        assert code not in listed
        assert (mine["invite_code"] in listed) is (token == first)
    # An API token has no assistant of its own; it is not the human either.
    assert code not in json.dumps(mcp_call(owner, "list_links"))
    assert code not in json.dumps(mcp_call(owner, "request_link", role="editor"))
    assert code in owner.get("/sharing?tab=people").text


def test_two_own_assistants_show_both_origins_before_approval(two) -> None:
    app, owner, _eve = two
    first, second = _grok(owner, "Grok Ada"), _grok(owner, "Claude Ada")
    code = _mcp(owner, first, "request_link")["structuredContent"]["invite_code"]
    _mcp(owner, second, "request_link", invite_code=code)
    page = owner.get("/activity?tab=mailbox").text
    assert "Started by your assistant “Grok Ada”" in page
    assert "Joined by your assistant “Claude Ada”" in page


def test_a_wrong_code_still_tells_nothing() -> None:
    box = _wake_box([])
    with as_assistant(READER), pytest.raises(MailboxError) as wrong:
        box.request_link(OWNER_EMAIL, "AAAAAAAAAA")
    assert wrong.value.code == "invite_not_found"

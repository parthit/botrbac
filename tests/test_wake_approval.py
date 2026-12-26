"""An assistant may set its first wake-up itself, and its human is told. Pointing one
somewhere else waits for the human (bridge/webhooks.py)."""

import json

import pytest

from scoped_drive_mcp.bridge import MailboxError, as_assistant
from scoped_drive_mcp.bridge.webhooks import HOOK_ASK, HOOK_ASK_TTL
from scoped_drive_mcp.wake import open_record
from tests.conftest import OWNER_EMAIL
from tests.dash import client, login, post
from tests.mail import READER, SENDER
from tests.test_multi_user import _app, _grok, _mcp
from tests.test_wake import HOOK, KEK, _settings, _wake_box

GROK, CLAUDE = SENDER, READER
OTHER = "https://api.anthropic.com/v1/claude_code/routines/trig_01ABCdef/fire"


def _set(box, url=HOOK + "one", key="key-1111", who=GROK, **kw):
    with as_assistant(who):
        return box.set_webhook(OWNER_EMAIL, url, sender_key=key, **kw)


def _url(box, who=GROK):
    return box.get_webhook(OWNER_EMAIL, who.grant_id).get("url")


def test_the_first_wakeup_works_at_once_and_the_human_is_told() -> None:
    box = _wake_box([])
    out = _set(box)
    assert out["configured"] is True and "pending_approval" not in out
    [note] = box.webhook_notes(OWNER_EMAIL)
    assert (note["what"], note["host"], note["label"]) == ("set", "api2.cursor.sh", "Grok")
    assert "/automations" not in json.dumps(note)  # the path can be a secret
    assert box.needs_approval_counts(OWNER_EMAIL) == (0, 0)


def test_another_target_waits_for_the_human_and_the_old_one_stays() -> None:
    box = _wake_box([])
    _set(box)
    out = _set(box, OTHER, "key-2222", auth_scheme="claude_routine")
    assert out["pending_approval"] is True and out["pending_host"] == "api.anthropic.com"
    assert out["approval_url"].endswith("/activity?tab=mailbox#wake-asks")
    assert _url(box) == HOOK + "one"
    # Another path on the same host is another target: a relay host serves many people.
    _set(box, HOOK + "two", "key-3333")
    [ask] = box.webhook_asks(OWNER_EMAIL)
    assert ask["url"] == HOOK + "two" and ask["now_url"] == HOOK + "one"
    assert box.needs_approval_counts(OWNER_EMAIL) == (0, 1)
    done = box.decide_webhook(OWNER_EMAIL, GROK.grant_id, ask["id"], True)
    assert done["url"] == HOOK + "two" and box.webhook_asks(OWNER_EMAIL) == []
    slot = f"{OWNER_EMAIL}#{GROK.grant_id}"
    assert open_record(box._hook(slot), KEK, slot) == "key-3333"


def test_declining_and_an_old_page_change_nothing() -> None:
    box = _wake_box([])
    _set(box)
    _set(box, HOOK + "two", "key-2222")
    [old] = box.webhook_asks(OWNER_EMAIL)
    _set(box, HOOK + "evil", "key-3333")
    with pytest.raises(MailboxError):
        box.decide_webhook(OWNER_EMAIL, GROK.grant_id, old["id"], True)
    assert _url(box) == HOOK + "one"
    [ask] = box.webhook_asks(OWNER_EMAIL)
    box.decide_webhook(OWNER_EMAIL, GROK.grant_id, ask["id"], False)
    assert _url(box) == HOOK + "one" and box.webhook_asks(OWNER_EMAIL) == []


def test_removing_it_first_is_no_way_around() -> None:
    box = _wake_box([])
    _set(box)
    with as_assistant(GROK):
        box.clear_webhook(OWNER_EMAIL)
        box.clear_webhook(OWNER_EMAIL)
    [note] = box.webhook_notes(OWNER_EMAIL)
    assert note["what"] == "cleared" and note["host"] == "api2.cursor.sh"
    out = _set(box, HOOK + "two", "key-2222")
    assert out["pending_approval"] is True and out["configured"] is False
    # The one it had before may come back.
    assert _set(box)["configured"] is True


def test_what_does_not_change_the_target_needs_no_yes() -> None:
    box = _wake_box([])
    _set(box)
    assert "pending_approval" not in _set(box, key="key-9999")  # a new key, same place
    assert "pending_approval" not in _set(box, key=None, enabled=False)
    [note] = box.webhook_notes(OWNER_EMAIL)
    assert note["what"] == "paused"
    # Another assistant's first wake-up is its own.
    assert "pending_approval" not in _set(box, HOOK + "claude", who=CLAUDE)


def test_an_unanswered_request_ends_and_a_disconnected_app_leaves_none() -> None:
    now = [1_700_000_000.0]
    box = _wake_box([])
    box._clock = lambda: now[0]  # type: ignore[attr-defined]
    _set(box)
    _set(box, HOOK + "two", "key-2222")
    key = f"bridge:user:{OWNER_EMAIL}"
    raw = json.loads(box.store.hget(key, HOOK_ASK + GROK.grant_id))
    old = {**raw, "at": "2023-01-01T00:00:00+00:00"}
    assert HOOK_ASK_TTL == 7 * 24 * 3600
    box.store.hset(key, HOOK_ASK + GROK.grant_id, json.dumps(old))
    assert box.webhook_asks(OWNER_EMAIL) == []
    _set(box, HOOK + "two", "key-2222")
    box.end_assistant_links(OWNER_EMAIL, GROK.grant_id)
    assert box.webhook_asks(OWNER_EMAIL) == [] and box.webhook_notes(OWNER_EMAIL) == []
    assert box.list_links(OWNER_EMAIL)["links"] == []


def test_the_dashboard_shows_and_decides_it(world, memstore, oauth) -> None:
    app = _app(world, memstore, oauth)
    app.state.mailbox.wake = _settings([])
    owner = client(app)
    login(owner)
    token = _grok(owner, "Grok Ada")
    first = _mcp(owner, token, "set_webhook", url=HOOK + "one", sender_key="key-1111")
    assert first["isError"] is False, first
    assert "Grok Ada set a wake-up: api2.cursor.sh" in owner.get("/inbox").text
    second = _mcp(owner, token, "set_webhook", url=HOOK + "two", sender_key="key-2222")
    told = second["structuredContent"]
    assert told["pending_approval"] is True and "url" not in told
    assert "Grok Ada wants a new wake-up address" in owner.get("/inbox").text
    page = owner.get("/activity?tab=mailbox").text
    card = page.split('id="wake-asks"', 1)[1].split("</section>", 1)[0]
    assert HOOK + "one" in card and HOOK + "two" in card and "not by you" in card
    assert "key-2222" not in page
    ask = card.split('name="ask" value="', 1)[1].split('"', 1)[0]
    grant = card.split('name="app" value="', 1)[1].split('"', 1)[0]
    form = {"app": grant, "ask": ask, "action": "approve"}
    assert owner.post("/bridge/webhook", data=form).status_code == 403  # no CSRF token
    assert app.state.mailbox.get_webhook(OWNER_EMAIL, grant)["url"] == HOOK + "one"
    post(owner, "/bridge/webhook", next="/activity?tab=mailbox", **form)
    assert app.state.mailbox.get_webhook(OWNER_EMAIL, grant)["url"] == HOOK + "two"
    assert "wake-asks" not in owner.get("/activity?tab=mailbox").text

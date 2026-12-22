"""Settings › Delete account: everything stored for a person goes, and nothing else."""

import json

import pytest

from scoped_drive_mcp.store import (
    AllowEntry,
    MemoryStore,
    SignedStore,
    TenantDirectory,
    signing_key,
)
from scoped_drive_mcp.store.wrappers import PrefixedStore
from tests.conftest import EVE, OWNER_EMAIL
from tests.dash import client, csrf, login, post
from tests.test_account_id import _full_app, _mcp_status, _signed_in
from tests.test_multi_user import CAROL, _grok, as_actor

PAGE = "/settings/delete-account"


def _left(memstore, text: str) -> list[str]:
    """Where `text` still appears, in a key or in any stored value."""
    return [
        key for key, (_exp, value) in memstore._values.items() if text in key or text in repr(value)
    ]


def _delete(c, typed: str):
    return c.post(PAGE, data={"csrf": csrf(c, PAGE), "confirm": typed})


def _pair(box, a: str, b: str) -> str:
    made = box.request_link(a, new_invite=True)
    box.request_link(b, made["invite_code"])
    box.decide(a, made["link_id"], "approve")
    box.decide(b, made["link_id"], "approve")
    return made["link_id"]


@pytest.fixture
def full(world, memstore, oauth):
    app, _notion = _full_app(world, memstore, oauth)
    eve = client(app)
    login(eve, "eve-code")
    return app, eve


def test_nothing_about_the_person_is_left(full, memstore, oauth) -> None:
    from tests.terminal_helpers import bearer, connect_terminal

    app, eve = full
    ctx = app.state.dashboard
    admin, carol = client(app), client(app)
    login(admin)
    login(carol, "carol-code")
    token = _grok(eve, "Eve's Grok")
    _grok(eve, "Eve's other app")
    terminal = connect_terminal(eve)
    admin_token = _grok(admin, "Admin's Grok")

    with as_actor(EVE):
        ctx.item_vault.add("Router", "home wifi", text="hunter2-secret")
        ctx.twitter.allowlist.add(AllowEntry("user:7", "Bob", "twitter/user", None))
    vault = ctx.directory.vault_for(EVE)
    vault.set_notion("notion-access-9", "notion-refresh-9", EVE, "ws-1", "Acme HQ")
    vault.set_onedrive("ms-access", "ms-refresh", EVE, 4102444800.0, "drive-1", EVE)

    box = ctx.mailbox
    with_admin = _pair(box, EVE, OWNER_EMAIL)
    # A file the admin sent her, still held.
    ctx.drops.send(OWNER_EMAIL, EVE, "plan.txt", "text/plain", "held-file-text")
    with as_actor(EVE):
        assert len(ctx.drops.received(None)) == 1
    old = _pair(box, CAROL, EVE)
    box.revoke(EVE, old)
    box.dismiss(EVE, old)  # off Eve's own list, but its record still names her
    others = _pair(box, OWNER_EMAIL, CAROL)
    # Shared Terminal and mailbox records that name her in the key.
    ctx.store.lpush(f"term:activity:{EVE}", "{}")
    ctx.store.set(f"term:seen:{EVE}:e1", "1")
    ctx.store.hset(f"bridge:hookapps:{EVE}", "g1", "1")
    ctx.store.set(f"bridge:hook:{EVE}#g1", "{}")
    # An access request: it says whose it is outside her own records.
    ctx.store.set("reqowner:abc", EVE)
    ctx.store.set("reqowner:def", OWNER_EMAIL)
    assert len(_left(memstore, EVE)) > 15

    done = _delete(eve, f" {EVE.upper()} ")
    assert done.status_code == 303 and done.headers["location"] == "/login?deleted=1"
    assert "Your account was deleted" in eve.get(done.headers["location"]).text

    # Only the admin's own Activity still names her: it says they sent her a file.
    assert _left(memstore, EVE) == ["sdm:activity:changes"]
    with as_actor(OWNER_EMAIL):
        named = [r for r in ctx.activity.recent() if EVE in json.dumps(r)]
    assert named and {r.get("tool") for r in named} == {"send_file"}
    for link_id in (with_admin, old):
        assert not [k for k in memstore._values if link_id in k]
    assert not _signed_in(eve)
    assert _mcp_status(eve, token) == 401
    assert eve.get("/api/terminal/policy", headers=bearer(terminal)).status_code == 401
    assert f"rt-{EVE}" in oauth.revoked

    # Nobody else lost anything.
    assert _signed_in(admin) and _signed_in(carol)
    assert _mcp_status(admin, admin_token) == 200
    assert ctx.directory.has_owner_refresh(OWNER_EMAIL)
    assert ctx.store.get("reqowner:def") == OWNER_EMAIL
    assert [x["link_id"] for x in box.list_links(CAROL)["links"]] == [others]
    assert box.active_peers(OWNER_EMAIL) == [CAROL]

    # The operator sees that it happened, not who.
    with as_actor(OWNER_EMAIL):
        (row,) = [r for r in ctx.activity.recent() if r.get("action") == "account_deleted"]
    assert (row["apps"], row["pairings"], row["files"]) == ("2", "2", "1")
    assert row["failed"] == "-"
    assert EVE not in json.dumps(row)

    # Signing in again starts empty.
    login(eve, "eve-code")
    assert _signed_in(eve) and ctx.mcp_oauth.list_grants(EVE) == []


def test_it_needs_the_address_a_csrf_token_and_a_session(full, memstore) -> None:
    app, eve = full
    before = dict(memstore._values)
    assert _delete(eve, "eve@example.co").headers["location"] == PAGE
    assert "Nothing was deleted" in eve.get(PAGE).text
    assert eve.post(PAGE, data={"confirm": EVE}).status_code == 403
    assert client(app).post(PAGE, data={"confirm": EVE}).status_code == 403
    assert client(app).get(PAGE).headers["location"].startswith("/login")
    assert _signed_in(eve) and before.keys() <= memstore._values.keys()


def test_the_admin_cannot_delete_the_server_account(full, memstore) -> None:
    app, _eve = full
    admin = client(app)
    login(admin)
    assert admin.get(PAGE).headers["location"] == "/settings"
    assert PAGE not in admin.get("/settings").text
    assert post(admin, PAGE, confirm=OWNER_EMAIL).headers["location"] == "/settings"
    assert _signed_in(admin) and app.state.dashboard.directory.has_owner_refresh(OWNER_EMAIL)
    with pytest.raises(ValueError):
        app.state.dashboard.directory.erase(OWNER_EMAIL)


@pytest.mark.parametrize("breaks", ["pairings", "records"])
def test_a_failed_step_keeps_the_person_signed_in_to_try_again(
    full, memstore, monkeypatch, breaks
) -> None:
    app, eve = full
    ctx = app.state.dashboard
    raw = type(memstore)

    def fail(*_a, **_k):
        raise RuntimeError("store down")

    if breaks == "pairings":
        monkeypatch.setattr(ctx.mailbox, "erase_person", fail)
    else:
        monkeypatch.setattr(raw, "delete_many", fail)
    assert _delete(eve, EVE).headers["location"] == PAGE
    page = eve.get(PAGE)
    assert page.status_code == 200 and "not fully deleted" in page.text and breaks in page.text
    monkeypatch.undo()
    assert _delete(eve, EVE).headers["location"] == "/login?deleted=1"
    assert _left(memstore, EVE) == []


def test_an_unconfirmed_revoke_is_said(full, oauth, memstore) -> None:
    _app, eve = full
    oauth.revoke_fails = True
    done = _delete(eve, EVE)
    assert done.headers["location"] == "/login?deleted=1&unconfirmed=1"
    assert "didn’t confirm" in eve.get(done.headers["location"]).text
    assert _left(memstore, EVE) == []


def test_an_unconfirmed_revoke_is_still_said_after_a_retry(full, oauth, monkeypatch) -> None:
    app, eve = full
    oauth.revoke_fails = True

    def fail(*_a, **_k):
        raise RuntimeError("store down")

    with monkeypatch.context() as broken:
        broken.setattr(app.state.dashboard.mailbox, "erase_person", fail)
        assert _delete(eve, EVE).headers["location"] == PAGE
    assert _delete(eve, EVE).headers["location"] == "/login?deleted=1&unconfirmed=1"


def test_a_failure_at_the_very_end_can_be_tried_again(full, memstore, monkeypatch) -> None:
    """The person's data is gone and the records that let them in are being removed."""
    _app, eve = full
    real, calls = MemoryStore.delete_many, []

    def second_fails(self, keys):
        calls.append(keys)
        if len(calls) == 2:
            raise RuntimeError("store down")
        real(self, keys)

    with monkeypatch.context() as broken:
        broken.setattr(MemoryStore, "delete_many", second_fails)
        assert _delete(eve, EVE).headers["location"] == PAGE
    assert len(calls) == 2
    assert "not fully deleted" in eve.get(PAGE).text
    assert _delete(eve, EVE).headers["location"] == "/login?deleted=1"
    assert _left(memstore, EVE) == [] and not _signed_in(eve)


def test_addresses_that_contain_hers_are_left_alone() -> None:
    raw = MemoryStore()
    store = SignedStore(PrefixedStore(raw), signing_key("k" * 44), require=True)
    directory = TenantDirectory(store, OWNER_EMAIL, None)
    near = [f"{EVE}.au", f"x{EVE}", f"x|{EVE}", f"x.{EVE}", f"x#{EVE}"]
    for who in [EVE, *near]:
        directory.remember_user(who)
        directory.open_session(who, 3600)
        directory.store_for(who).set("activity", "x")
        store.set(f"term:seen:{who}:1", "1")
        store.set(f"bridge:hook:{who}#g", "1")
    directory.erase(EVE)
    assert set(directory.known_users()) == set(near)
    for who in near:
        assert directory.store_for(who).get("activity") == "x"
        assert store.get(f"term:seen:{who}:1") and store.get(f"bridge:hook:{who}#g")
        assert directory.end_sessions(who) == 1
    assert not [k for k in raw._values if f":{EVE}:" in k or k.endswith(f":{EVE}")]
    assert store.get(f"term:seen:{EVE}:1") is None

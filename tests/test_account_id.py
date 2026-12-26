"""An address belongs to the Google account that first signed in with it (its `sub`)."""

import pytest

from scoped_drive_mcp.server import build_app
from scoped_drive_mcp.store import (
    ACCOUNT_BOUND,
    ACCOUNT_CHANGED,
    ACCOUNT_NO_ID,
    ACCOUNT_NO_SIGNING,
    ACCOUNT_SAME,
    ACCOUNT_UNREADABLE,
    KEY_PREFIX,
    AllowEntry,
    MemoryStore,
    SignedStore,
    TenantDirectory,
    signing_key,
)
from scoped_drive_mcp.store.wrappers import PrefixedStore, signs
from tests.conftest import EVE, OWNER_EMAIL, make_settings
from tests.dash import client, connect_drive, csrf, login, sign_in
from tests.test_multi_user import _app, as_actor

OTHER_SUB = "109999999999999999999"


def _key(email: str) -> str:
    return f"{KEY_PREFIX}acct:sub:{email}"


def _signed_in(c) -> bool:
    return c.get("/connections").status_code == 200


def _login_rows(app) -> list[tuple[str, str, str]]:
    with as_actor(OWNER_EMAIL):
        rows = app.state.dashboard.activity.recent()
    return [
        (r["action"], r["decision"], r.get("reason", "")) for r in rows if r["action"] == "login"
    ]


# ---- the directory ------------------------------------------------------------------


def _directory(require: bool = True) -> tuple[TenantDirectory, MemoryStore]:
    raw = MemoryStore()
    store = SignedStore(PrefixedStore(raw), signing_key("k" * 44), require=require)
    return TenantDirectory(store, OWNER_EMAIL, None), raw


def test_the_first_id_binds_and_only_that_id_matches_afterwards() -> None:
    directory, _raw = _directory()
    assert not directory.account_id_bound(EVE)
    assert directory.bind_account_id(EVE, "111") == ACCOUNT_BOUND
    assert directory.account_id_bound(EVE)
    assert directory.bind_account_id(EVE, "111") == ACCOUNT_SAME
    assert directory.bind_account_id(EVE, "112") == ACCOUNT_CHANGED
    # The refused one did not replace the binding.
    assert directory.bind_account_id(EVE, "111") == ACCOUNT_SAME
    # One address's binding says nothing about another's.
    assert directory.bind_account_id(OWNER_EMAIL, "112") == ACCOUNT_BOUND


@pytest.mark.parametrize("sub", [None, "", 123, "has space", "a" * 256, "a:b", "\n1"])
def test_an_answer_without_a_usable_id_binds_nothing(sub) -> None:
    directory, raw = _directory()
    assert directory.bind_account_id(EVE, sub) == ACCOUNT_NO_ID
    assert raw.get(_key(EVE)) is None


def test_the_binding_is_signed_and_does_not_hold_the_id() -> None:
    directory, raw = _directory()
    directory.bind_account_id(EVE, "1234567890")
    stored = raw.get(_key(EVE))
    assert signs(f"acct:sub:{EVE}")
    assert stored.startswith("s1.")
    assert "1234567890" not in stored


def test_a_binding_copied_to_another_address_is_not_accepted() -> None:
    directory, raw = _directory()
    directory.bind_account_id(EVE, "111")
    raw.set(_key("mallory@example.com"), raw.get(_key(EVE)))
    assert directory.bind_account_id("mallory@example.com", "111") == ACCOUNT_UNREADABLE


@pytest.mark.parametrize("planted", ["not-signed", "s1." + "A" * 43 + ".forged"])
def test_a_record_that_cannot_be_trusted_refuses_instead_of_binding_again(planted) -> None:
    directory, raw = _directory()
    directory.bind_account_id(EVE, "111")
    raw.set(_key(EVE), planted)
    assert directory.bind_account_id(EVE, "111") == ACCOUNT_UNREADABLE
    assert directory.bind_account_id(EVE, "999") == ACCOUNT_UNREADABLE
    assert raw.get(_key(EVE)) == planted
    assert directory.account_id_bound(EVE)


def test_a_binding_does_not_lapse() -> None:
    from tests.conftest import FakeClock

    clock = FakeClock()
    raw = MemoryStore(clock=clock)
    store = SignedStore(PrefixedStore(raw), signing_key("k" * 44), require=True)
    directory = TenantDirectory(store, OWNER_EMAIL, None)
    assert directory.bind_account_id(EVE, "111") == ACCOUNT_BOUND
    clock.advance(50 * 365 * 24 * 3600)
    assert directory.bind_account_id(EVE, "222") == ACCOUNT_CHANGED
    assert directory.bind_account_id(EVE, "111") == ACCOUNT_SAME


def test_reset_lets_the_next_account_bind() -> None:
    directory, _raw = _directory()
    assert directory.reset_account_id(EVE) is False
    directory.bind_account_id(EVE, "111")
    assert directory.reset_account_id(EVE) is True
    assert directory.bind_account_id(EVE, "222") == ACCOUNT_BOUND
    assert directory.bind_account_id(EVE, "111") == ACCOUNT_CHANGED


def test_an_address_that_could_leave_its_own_key_is_refused() -> None:
    directory, _raw = _directory()
    with pytest.raises(ValueError):
        directory.bind_account_id("a@b:acct:sub:eve@example.com", "111")


# ---- sign-in ------------------------------------------------------------------------


def test_first_sign_in_binds_and_the_same_account_keeps_signing_in(p2_app, oauth, memstore) -> None:
    assert memstore.get(_key(OWNER_EMAIL)) is None
    first = client(p2_app)
    assert login(first).status_code == 303 and _signed_in(first)
    bound = memstore.get(_key(OWNER_EMAIL))
    assert bound is not None
    again = client(p2_app)
    assert login(again).status_code == 303 and _signed_in(again)
    assert memstore.get(_key(OWNER_EMAIL)) == bound


def test_an_account_from_before_the_upgrade_is_bound_at_its_next_sign_in(
    p2_app, oauth, memstore
) -> None:
    c = client(p2_app)
    login(c)
    # As it was before bindings existed: the person is known, nothing is bound.
    memstore.delete(_key(OWNER_EMAIL))
    assert p2_app.state.dashboard.directory.is_known_user(OWNER_EMAIL)
    assert login(client(p2_app)).status_code == 303
    assert memstore.get(_key(OWNER_EMAIL)) is not None


def test_a_different_google_account_with_the_same_address_is_refused(
    p2_app, oauth, memstore
) -> None:
    login(client(p2_app))
    bound = memstore.get(_key(OWNER_EMAIL))
    oauth.subs["owner-code"] = OTHER_SUB
    oauth.revoked.clear()
    c = client(p2_app)
    refused = sign_in(c)
    assert refused.status_code == 403
    assert "different Google account" in refused.text
    assert "whoever runs this site" in refused.text
    assert OTHER_SUB not in refused.text
    assert not _signed_in(c)
    # The token Google just issued to that account is ended, and the binding is as it was.
    assert oauth.revoked == ["at:owner-code"]
    assert memstore.get(_key(OWNER_EMAIL)) == bound
    # The account the address is bound to still signs in.
    del oauth.subs["owner-code"]
    back = client(p2_app)
    assert login(back).status_code == 303 and _signed_in(back)


def test_the_refusal_is_on_the_admins_activity_without_the_id(world, memstore, oauth) -> None:
    app = _app(world, memstore, oauth)
    login(client(app), "eve-code")
    oauth.subs["eve-code"] = OTHER_SUB
    for _ in range(3):
        assert sign_in(client(app), "eve-code").status_code == 403
    assert ("login", "deny", "account_changed") in _login_rows(app)
    with as_actor(OWNER_EMAIL):
        rows = app.state.dashboard.activity.recent()
    assert OTHER_SUB not in repr(rows)
    assert EVE not in repr(rows)


def test_the_address_is_compared_whatever_its_case(p2_app, oauth, memstore) -> None:
    login(client(p2_app))
    shouted = OWNER_EMAIL.upper()
    # The same Google account, its address written in capitals: the same person.
    oauth.accounts["shout-code"] = (shouted, True)
    oauth.subs["shout-code"] = p2_app.state.dashboard.oauth.userinfo("at:owner-code")["sub"]
    same = client(p2_app)
    assert sign_in(same, "shout-code").status_code == 303 and _signed_in(same)
    assert memstore.get(_key(shouted)) is None
    # Another account using capitals does not get a binding of its own.
    oauth.subs["shout-code"] = OTHER_SUB
    other = client(p2_app)
    assert sign_in(other, "shout-code").status_code == 403
    assert not _signed_in(other)


def test_a_sign_in_with_no_account_id_is_refused_and_binds_nothing(p2_app, oauth, memstore) -> None:
    oauth.subs["owner-code"] = None
    c = client(p2_app)
    refused = sign_in(c)
    assert refused.status_code == 403
    assert "did not say which account" in refused.text
    assert not _signed_in(c)
    assert memstore.get(_key(OWNER_EMAIL)) is None
    assert oauth.revoked == ["at:owner-code"]


def test_connecting_drive_checks_the_account_too(p2_app, oauth, memstore) -> None:
    """Step 2 asks Google again. Another account with the same address must not get its
    Drive sign-in stored for the person who is signed in."""
    c = client(p2_app)
    assert sign_in(c).status_code == 303
    oauth.subs["owner-code"] = OTHER_SUB
    oauth.revoked.clear()
    refused = connect_drive(c)
    assert refused.status_code == 403
    assert "different Google account" in refused.text
    assert oauth.revoked == [f"rt-{OWNER_EMAIL}"]
    directory = p2_app.state.dashboard.directory
    assert not directory.has_owner_refresh(OWNER_EMAIL)


def test_an_address_that_may_not_sign_in_is_never_bound(world, memstore, oauth) -> None:
    def drive_for(token: str):
        return world.as_user(token.removeprefix("rt-"))

    def app_with(allowed: str):
        return build_app(
            make_settings(
                root_folder_id=None, google_oauth_refresh_token=None, allowed_emails=allowed
            ),
            store=memstore,
            owner_drive_factory=drive_for,
            oauth=oauth,
            bot_drive_factory=drive_for,
        )

    closed = app_with("someone@example.com")
    assert sign_in(client(closed), "eve-code").status_code == 403
    assert memstore.get(_key(EVE)) is None
    # Let in later, the address binds at that sign-in, and stays bound when let out again.
    opened = app_with(EVE)
    assert sign_in(client(opened), "eve-code").status_code == 303
    bound = memstore.get(_key(EVE))
    assert bound is not None
    assert sign_in(client(closed), "eve-code").status_code == 403
    assert memstore.get(_key(EVE)) == bound
    # OWNER_EMAIL is always let in, and is bound like anyone else.
    assert sign_in(client(closed)).status_code == 303
    oauth.subs["owner-code"] = OTHER_SUB
    assert sign_in(client(closed)).status_code == 403


def test_a_refused_account_reaches_nothing_that_goes_by_the_session(p2_app, oauth) -> None:
    """Approving an assistant, a terminal or a pairing all go by the dashboard session,
    so an account that cannot sign in cannot do any of them."""
    login(client(p2_app))
    oauth.subs["owner-code"] = OTHER_SUB
    c = client(p2_app)
    assert sign_in(c).status_code == 403
    for page in ("/sharing", "/device?code=BCDF-GHJK", "/terminal", "/requests", "/admin"):
        answer = c.get(page)
        assert answer.status_code in (303, 404), page
        if answer.status_code == 303:
            assert answer.headers["location"].startswith("/login"), page
    assert c.post("/device/approve", data={"code": "BCDF-GHJK"}).status_code == 403


def test_a_tampered_binding_refuses_sign_in(p2_app, oauth, memstore) -> None:
    login(client(p2_app))
    memstore.set(_key(OWNER_EMAIL), "planted")
    c = client(p2_app)
    assert sign_in(c).status_code == 403
    assert not _signed_in(c)
    assert memstore.get(_key(OWNER_EMAIL)) == "planted"


# ---- the admin's reset --------------------------------------------------------------


def test_admin_resets_an_address_and_the_next_account_binds(world, memstore, oauth) -> None:
    app = _app(world, memstore, oauth)
    admin = client(app)
    login(admin)
    login(client(app), "eve-code")
    oauth.subs["eve-code"] = OTHER_SUB
    assert sign_in(client(app), "eve-code").status_code == 403

    page = admin.get("/admin").text
    assert 'id="account-ids"' in page and 'action="/admin/reset-account"' in page
    assert 'id="unbound-accounts"' not in page
    token = csrf(admin, "/admin")
    done = admin.post(
        "/admin/reset-account", data={"csrf": token, "email": EVE.upper(), "confirm": "yes"}
    )
    assert done.status_code == 303
    assert memstore.get(_key(EVE)) is None
    eve = client(app)
    assert sign_in(eve, "eve-code").status_code == 303 and _signed_in(eve)
    # ... and the account the address belonged to before is now the one refused.
    del oauth.subs["eve-code"]
    assert sign_in(client(app), "eve-code").status_code == 403
    with as_actor(OWNER_EMAIL):
        rows = app.state.dashboard.activity.recent()
    assert any(r["action"] == "reset_account_id" for r in rows)
    assert EVE not in repr([r for r in rows if r.get("action") == "reset_account_id"])


def test_reset_needs_the_admin_a_csrf_token_and_the_confirmation(world, memstore, oauth) -> None:
    app = _app(world, memstore, oauth)
    admin, eve = client(app), client(app)
    login(admin)
    login(eve, "eve-code")
    bound = memstore.get(_key(OWNER_EMAIL))
    assert bound is not None

    # Someone who is not the admin.
    token = csrf(eve, "/connections")
    answer = eve.post(
        "/admin/reset-account", data={"csrf": token, "email": OWNER_EMAIL, "confirm": "yes"}
    )
    assert answer.status_code == 404
    # The admin, without a token.
    assert (
        admin.post(
            "/admin/reset-account", data={"email": OWNER_EMAIL, "confirm": "yes"}
        ).status_code
        == 403
    )
    # The admin, without the confirmation.
    token = csrf(admin, "/admin")
    assert (
        admin.post("/admin/reset-account", data={"csrf": token, "email": OWNER_EMAIL}).status_code
        == 303
    )
    # Signed out.
    assert (
        client(app)
        .post("/admin/reset-account", data={"email": OWNER_EMAIL, "confirm": "yes"})
        .status_code
        == 403
    )
    assert memstore.get(_key(OWNER_EMAIL)) == bound
    # An address nobody signed in with.
    token = csrf(admin, "/admin")
    admin.post(
        "/admin/reset-account",
        data={"csrf": token, "email": "nobody@example.com", "confirm": "yes"},
    )
    assert "No one with that address" in admin.get("/admin").text


def test_admin_sees_which_addresses_are_not_tied_yet(world, memstore, oauth) -> None:
    app = _app(world, memstore, oauth)
    admin = client(app)
    login(admin)
    login(client(app), "eve-code")
    # As for someone who has not signed in since the upgrade.
    memstore.delete(_key(EVE))
    page = admin.get("/admin").text
    listed = page[page.index('id="unbound-accounts"') :].split("</p>")[0]
    assert EVE in listed and OWNER_EMAIL not in listed
    login(client(app), "eve-code")
    assert 'id="unbound-accounts"' not in admin.get("/admin").text


# ---- the store has to be one that verifies signatures ---------------------------------


def test_a_store_that_cannot_verify_signatures_binds_and_trusts_nothing() -> None:
    raw = MemoryStore()
    directory = TenantDirectory(PrefixedStore(raw), OWNER_EMAIL, None)
    assert directory.bind_account_id(EVE, "111") == ACCOUNT_NO_SIGNING
    assert raw.get(_key(EVE)) is None
    # A record someone put there is not a binding either, whatever it says.
    signed, signed_raw = _directory()
    signed.bind_account_id(EVE, "111")
    for planted in ("anything", signed_raw.get(_key(EVE))):
        raw.set(_key(EVE), planted)
        assert directory.bind_account_id(EVE, "111") == ACCOUNT_NO_SIGNING
        assert raw.get(_key(EVE)) == planted


@pytest.mark.parametrize("require", [True, False])
def test_an_unsigned_or_stripped_binding_is_refused_whatever_the_signing_setting(require) -> None:
    """REQUIRE_SIGNED_RECORDS=0 lets records from before signing through. A binding is
    never one of those, so one without a signature is refused there too."""
    import hashlib

    directory, raw = _directory(require=require)
    directory.bind_account_id(EVE, "111")
    signed = raw.get(_key(EVE))
    stripped = signed.split(".", 2)[2]  # the value with its signature taken off
    mallory = hashlib.sha256(b"google:999").hexdigest()  # a digest written straight in
    for planted in (stripped, mallory, ""):
        raw.set(_key(EVE), planted)
        assert directory.bind_account_id(EVE, "111") == ACCOUNT_UNREADABLE
        assert directory.bind_account_id(EVE, "999") == ACCOUNT_UNREADABLE
        assert raw.get(_key(EVE)) == planted
    raw.set(_key(EVE), signed)
    assert directory.bind_account_id(EVE, "111") == ACCOUNT_SAME


def test_sign_in_is_refused_when_the_site_cannot_verify_records(p2_app, oauth, memstore) -> None:
    directory = p2_app.state.dashboard.directory
    assert isinstance(directory.store, SignedStore)  # what build_app always hands it
    directory.store = directory.store.inner
    c = client(p2_app)
    refused = sign_in(c)
    assert refused.status_code == 403
    assert "not set up to check Google accounts" in refused.text
    assert memstore.get(_key(OWNER_EMAIL)) is None


def test_the_app_hands_the_directory_a_signing_store(p2_app) -> None:
    assert isinstance(p2_app.state.dashboard.directory.store, SignedStore)


def test_a_failed_revocation_is_logged_and_the_sign_in_still_refused(
    p2_app, oauth, memstore, caplog
) -> None:
    login(client(p2_app))
    oauth.subs["owner-code"] = OTHER_SUB
    oauth.revoke_fails = True
    c = client(p2_app)
    with caplog.at_level("WARNING"):
        refused = sign_in(c)
    assert refused.status_code == 403 and not _signed_in(c)
    assert "did not confirm the token was revoked" in caplog.text
    assert "account_changed" in caplog.text
    # Neither the token nor the account id is in the log.
    assert "at:owner-code" not in caplog.text and OTHER_SUB not in caplog.text
    # When Google does confirm, nothing is logged about it.
    caplog.clear()
    oauth.revoke_fails = False
    with caplog.at_level("WARNING"):
        assert sign_in(client(p2_app)).status_code == 403
    assert "did not confirm" not in caplog.text


# ---- what a reset cleans up -----------------------------------------------------------


def _full_app(world, memstore, oauth):
    """Everything a person can connect: assistants, terminals, Drive, Notion, OneDrive."""
    from tests.test_multi_user import _accounts, _extend
    from tests.test_notion import FakeNotion, FakeNotionOAuth
    from tests.test_onedrive import FakeOneDrive, FakeOneDriveOAuth
    from tests.test_twitter import FakeTwitter, FakeTwitterOAuth

    _accounts(oauth)
    _extend(world)

    def drive_for(token: str):
        return world.as_user(token.removeprefix("rt-"))

    notion, onedrive, x = FakeNotion(), FakeOneDrive(), FakeTwitter()
    notion_oauth = FakeNotionOAuth()
    notion_oauth.world = notion
    app = build_app(
        make_settings(root_folder_id=None, google_oauth_refresh_token=None, allowlist_cache_ttl=0),
        store=memstore,
        owner_drive_factory=drive_for,
        oauth=oauth,
        bot_drive_factory=drive_for,
        notion_api_factory=notion.factory,
        notion_oauth=notion_oauth,
        onedrive_api_factory=onedrive.factory,
        onedrive_oauth=FakeOneDriveOAuth(onedrive),
        twitter_api_factory=x.factory,
        twitter_oauth=FakeTwitterOAuth(x),
    )
    return app, notion_oauth


def _reset(admin, email: str):
    token = csrf(admin, "/admin")
    done = admin.post(
        "/admin/reset-account", data={"csrf": token, "email": email, "confirm": "yes"}
    )
    assert done.status_code == 303
    return admin.get("/admin").text


def _mcp_status(c, token: str) -> int:
    from tests.dash import MCP_HEADERS

    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    return c.post(
        "/mcp", json=body, headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"}
    ).status_code


def test_reset_signs_the_address_out_and_disconnects_everything(world, memstore, oauth) -> None:
    from tests.terminal_helpers import connect_terminal
    from tests.test_multi_user import _grok

    app, notion_oauth = _full_app(world, memstore, oauth)
    ctx = app.state.dashboard
    admin, eve, eve_phone = client(app), client(app), client(app)
    login(admin)
    login(eve, "eve-code")
    login(eve_phone, "eve-code")
    app_token = _grok(eve, "Eve's Grok")
    terminal = connect_terminal(eve)
    vault = ctx.directory.vault_for(EVE)
    vault.set_notion("notion-access-9", "notion-refresh-9", EVE, "ws-1", "Acme HQ")
    vault.set_onedrive("ms-access", "ms-refresh", EVE, 4102444800.0, "drive-1", EVE)
    vault.set_twitter("x-access-9", "x-refresh-9", EVE, 4102444800.0, "42", "eve")
    with as_actor(EVE):
        ctx.twitter.allowlist.add(AllowEntry("user:7", "Bob", "twitter/user", None))
        assert ctx.twitter.allowlist.entries()
    admin_app = _grok(admin, "Admin's Grok")

    assert _signed_in(eve) and _signed_in(eve_phone)
    assert _mcp_status(eve, app_token) == 200
    bearer = {"Authorization": f"Bearer {terminal['access_token']}"}
    assert eve.get("/api/terminal/policy", headers=bearer).status_code == 200
    assert ctx.directory.has_owner_refresh(EVE)
    assert vault.notion() and vault.onedrive()
    oauth.revoked.clear()

    page = _reset(admin, EVE)
    assert "no longer tied to a Google account" in page

    # (a) Every session that address had open is over: no dashboard page loads.
    for browser in (eve, eve_phone):
        answer = browser.get("/connections")
        assert answer.status_code == 303 and answer.headers["location"].startswith("/login")
    # (b) Its assistants are disconnected.
    assert _mcp_status(eve, app_token) == 401
    assert ctx.mcp_oauth.list_grants(EVE) == []
    # (c) Its terminals are disconnected, and cannot refresh.
    assert eve.get("/api/terminal/policy", headers=bearer).status_code == 401
    assert app.state.terminal.terminals.for_person(EVE) == []
    refresh = eve.post(
        "/api/terminal/token",
        data={"grant_type": "refresh_token", "refresh_token": terminal["refresh_token"]},
    )
    assert refresh.status_code == 400
    # (d) Its Drive sign-in is removed here and revoked at Google.
    assert not ctx.directory.has_owner_refresh(EVE)
    assert f"rt-{EVE}" in oauth.revoked
    # (e) Its Notion and OneDrive connections are removed; Notion's tokens are revoked.
    assert vault.notion() is None and vault.onedrive() is None
    # (f) Its X connection and X list are removed, and both X tokens revoked.
    assert vault.twitter() is None
    with as_actor(EVE):
        assert ctx.twitter.allowlist.entries() == {}
    assert ctx.twitter.oauth.revoked == [
        ("x-access-9", "access_token"),
        ("x-refresh-9", "refresh_token"),
    ]
    assert notion_oauth.revoked == ["notion-access-9", "notion-refresh-9"]
    # The binding is gone, so the address can be tied again.
    assert memstore.get(_key(EVE)) is None

    # Nobody else is touched.
    assert _signed_in(admin)
    assert _mcp_status(admin, admin_app) == 200
    assert ctx.directory.has_owner_refresh(OWNER_EMAIL)
    assert memstore.get(_key(OWNER_EMAIL)) is not None

    # One audit row, with counts and no address or token.
    with as_actor(OWNER_EMAIL):
        rows = [r for r in ctx.activity.recent() if r.get("action") == "reset_account_id"]
    assert len(rows) == 1
    row = rows[0]
    assert (row["sessions"], row["apps"], row["terminals"]) == ("2", "1", "1")
    assert (row["drive"], row["notion"], row["onedrive"]) == ("revoked", "revoked", "cleared")
    assert row["twitter"] == "revoked"
    assert "x-access" not in repr(row)
    assert row["failed"] == "-"
    assert EVE not in repr(row) and "rt-" not in repr(row) and "notion-access" not in repr(row)


def test_the_new_account_starts_signed_out_and_unconnected(world, memstore, oauth) -> None:
    app, _notion_oauth = _full_app(world, memstore, oauth)
    admin, eve = client(app), client(app)
    login(admin)
    login(eve, "eve-code")
    _reset(admin, EVE)
    oauth.subs["eve-code"] = OTHER_SUB
    newcomer = client(app)
    first = sign_in(newcomer, "eve-code")
    # Signed in, and sent to connect Drive: none is stored for the address any more.
    assert first.status_code == 303 and first.headers["location"].startswith("/connect")


def test_one_failing_step_stops_neither_the_others_nor_the_reset(
    world, memstore, oauth, monkeypatch
) -> None:
    from tests.test_multi_user import _grok

    app, _notion_oauth = _full_app(world, memstore, oauth)
    ctx = app.state.dashboard
    admin, eve = client(app), client(app)
    login(admin)
    login(eve, "eve-code")
    _grok(eve, "Eve's Grok")

    def broken(_email):
        raise RuntimeError("store is down")

    monkeypatch.setattr(ctx.directory, "end_sessions", broken)
    monkeypatch.setattr(ctx.mcp_oauth, "revoke_all", lambda _email: (0, 1))
    oauth.revoke_fails = True
    page = _reset(admin, EVE)
    assert "these steps failed" in page and "sessions" in page and "apps" in page
    assert "did not confirm" in page
    # The steps after the failures still ran, and the address was still reset.
    assert not ctx.directory.has_owner_refresh(EVE)
    assert memstore.get(_key(EVE)) is None
    # Erasing the records ends the connection whatever that step did.
    assert ctx.mcp_oauth.store.hgetall("oauth:grants") == {}
    with as_actor(OWNER_EMAIL):
        (row,) = [r for r in ctx.activity.recent() if r.get("action") == "reset_account_id"]
    assert row["failed"] == "sessions,apps" and row["drive"] == "unconfirmed"


# ---- the list of an address's sessions --------------------------------------------------


def test_signing_out_takes_the_session_off_the_list() -> None:
    directory, raw = _directory()
    directory.remember_user(EVE)
    first = directory.open_session(EVE, 3600)
    second = directory.open_session(EVE, 3600)
    directory.close_session(first)
    assert not directory.signed_in(first, EVE) and directory.signed_in(second, EVE)
    assert directory.end_sessions(EVE) == 1
    assert not directory.signed_in(second, EVE)
    assert raw.hgetall(f"{KEY_PREFIX}sessions:of:{EVE}") == {}


def test_ending_one_addresss_sessions_leaves_the_others() -> None:
    directory, _raw = _directory()
    directory.remember_user(EVE)
    directory.remember_user(OWNER_EMAIL)
    eve = directory.open_session(EVE, 3600)
    owner = directory.open_session(OWNER_EMAIL, 3600)
    assert directory.end_sessions(EVE) == 1
    assert not directory.signed_in(eve, EVE)
    assert directory.signed_in(owner, OWNER_EMAIL)


def test_the_session_list_is_bounded_and_drops_expired_entries(monkeypatch) -> None:
    from scoped_drive_mcp.store import tenancy

    directory, raw = _directory()
    directory.remember_user(EVE)
    index = f"{KEY_PREFIX}sessions:of:{EVE}"
    monkeypatch.setattr(tenancy, "MAX_SESSIONS", 3)
    now = [1000.0]
    monkeypatch.setattr(tenancy.time, "time", lambda: now[0])
    sids = []
    for _ in range(5):
        now[0] += 1
        sids.append(directory.open_session(EVE, 3600))
    # Never more listed than the limit, and a session dropped from the list is ended:
    # the list always covers every session that is open.
    assert len(raw.hgetall(index)) == 3
    assert [directory.signed_in(s, EVE) for s in sids] == [False, False, True, True, True]
    # An entry whose session has run out is cleared at the next sign-in.
    now[0] += 4000
    directory.open_session(EVE, 3600)
    assert len(raw.hgetall(index)) == 1


def test_a_session_opened_while_a_reset_runs_is_ended_too(
    world, memstore, oauth, monkeypatch
) -> None:
    """Until the address is untied, the earlier account can still sign in."""
    app, _notion_oauth = _full_app(world, memstore, oauth)
    ctx = app.state.dashboard
    admin, eve, late = client(app), client(app), client(app)
    login(admin)
    login(eve, "eve-code")
    real = ctx.directory.reset_account_id

    def sign_in_just_before(email):
        assert sign_in(late, "eve-code").status_code == 303
        return real(email)

    monkeypatch.setattr(ctx.directory, "reset_account_id", sign_in_just_before)
    page = _reset(admin, EVE)
    assert "Its signed-in sessions were ended" in page
    for browser in (eve, late):
        assert browser.get("/connections").headers["location"].startswith("/login")
    with as_actor(OWNER_EMAIL):
        (row,) = [r for r in ctx.activity.recent() if r.get("action") == "reset_account_id"]
    assert row["sessions"] == "2"


def test_several_unconfirmed_services_read_as_a_plural(world, memstore, oauth, monkeypatch) -> None:
    app, notion_oauth = _full_app(world, memstore, oauth)
    admin = client(app)
    login(admin)
    login(client(app), "eve-code")
    app.state.dashboard.directory.vault_for(EVE).set_notion("na", "nr", EVE, "ws-1", "Acme HQ")
    oauth.revoke_fails = True
    monkeypatch.setattr(notion_oauth, "revoke", lambda _token: False)
    page = _reset(admin, EVE)
    assert "drive, notion were removed here" in page


# ---- after ENCRYPTION_KEY changes ------------------------------------------------------


def _with_key(raw: MemoryStore, key: str) -> TenantDirectory:
    store = SignedStore(PrefixedStore(raw), signing_key(key), require=True)
    return TenantDirectory(store, OWNER_EMAIL, None)


def test_a_binding_from_an_earlier_key_binds_again_instead_of_locking_the_address_out() -> None:
    raw = MemoryStore()
    before = _with_key(raw, "k" * 44)
    assert before.bind_account_id(EVE, "111") == ACCOUNT_BOUND
    after = _with_key(raw, "n" * 44)
    # Under the new key the old binding cannot be checked. It is not a binding any more
    # (as after a reset): the next sign-in binds, and from then on only that account.
    assert not after.account_id_bound(EVE)
    assert after.bind_account_id(EVE, "111") == ACCOUNT_BOUND
    assert after.account_id_bound(EVE)
    assert after.bind_account_id(EVE, "111") == ACCOUNT_SAME
    assert after.bind_account_id(EVE, "222") == ACCOUNT_CHANGED


def test_a_binding_tampered_with_under_the_current_key_still_refuses() -> None:
    directory, raw = _directory()
    directory.bind_account_id(EVE, "111")
    stored = raw.get(_key(EVE))
    # Same key id, signature changed: tampering, not a key change.
    mac_end = len("s1.") + 43
    forged = "s1." + "A" * 43 + stored[mac_end:]
    raw.set(_key(EVE), forged)
    assert directory.bind_account_id(EVE, "222") == ACCOUNT_UNREADABLE
    assert raw.get(_key(EVE)) == forged


def test_a_binding_from_before_the_key_id_is_kept_and_gets_the_id() -> None:
    raw = MemoryStore()
    directory = _with_key(raw, "k" * 44)
    store = directory.store
    # As written before this version: the digest alone.
    from scoped_drive_mcp.store.tenancy import _account_id_digest

    store.set(f"acct:sub:{EVE}", _account_id_digest("111"))
    assert directory.bind_account_id(EVE, "222") == ACCOUNT_CHANGED
    assert directory.bind_account_id(EVE, "111") == ACCOUNT_SAME
    assert store.get(f"acct:sub:{EVE}") == f"{store.key_id()}:{_account_id_digest('111')}"
    # Now a key change is recognised for it too.
    assert _with_key(raw, "n" * 44).bind_account_id(EVE, "111") == ACCOUNT_BOUND


def test_an_old_style_binding_after_a_key_change_frees_only_the_admin() -> None:
    raw = MemoryStore()
    old = _with_key(raw, "k" * 44)
    from scoped_drive_mcp.store.tenancy import _account_id_digest

    for email in (EVE, OWNER_EMAIL):
        old.store.set(f"acct:sub:{email}", _account_id_digest("111"))
    new = _with_key(raw, "n" * 44)
    # Which key signed it is unknown, so it could be tampering: refused for everyone but
    # the admin, who can sign in and reset the others on /admin.
    assert new.bind_account_id(EVE, "111") == ACCOUNT_UNREADABLE
    assert new.bind_account_id(OWNER_EMAIL, "111") == ACCOUNT_BOUND
    assert new.reset_account_id(EVE) is True
    assert new.bind_account_id(EVE, "111") == ACCOUNT_BOUND


def test_people_can_sign_in_after_the_key_is_changed(world, memstore, oauth) -> None:
    def app_with(key: str):
        settings = make_settings(root_folder_id=None, allowlist_cache_ttl=0, encryption_key=key)
        return build_app(settings, world.as_user(OWNER_EMAIL), store=memstore, oauth=oauth)

    from cryptography.fernet import Fernet

    first = app_with(Fernet.generate_key().decode())
    assert login(client(first)).status_code == 303
    rotated = app_with(Fernet.generate_key().decode())
    c = client(rotated)
    assert login(c).status_code == 303 and _signed_in(c)
    # And it is bound again, to the same account only.
    oauth.subs["owner-code"] = OTHER_SUB
    assert sign_in(client(rotated)).status_code == 403

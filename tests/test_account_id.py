"""An address belongs to the Google account that first signed in with it (its `sub`)."""

import pytest

from scoped_drive_mcp.server import build_app
from scoped_drive_mcp.store import (
    ACCOUNT_BOUND,
    ACCOUNT_CHANGED,
    ACCOUNT_NO_ID,
    ACCOUNT_SAME,
    ACCOUNT_UNREADABLE,
    KEY_PREFIX,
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
    return c.get("/settings").status_code == 200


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
    assert EVE not in repr([r for r in rows if r["action"] == "reset_account_id"])


def test_reset_needs_the_admin_a_csrf_token_and_the_confirmation(world, memstore, oauth) -> None:
    app = _app(world, memstore, oauth)
    admin, eve = client(app), client(app)
    login(admin)
    login(eve, "eve-code")
    bound = memstore.get(_key(OWNER_EMAIL))
    assert bound is not None

    # Someone who is not the admin.
    token = csrf(eve, "/settings")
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

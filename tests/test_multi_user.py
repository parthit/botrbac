"""Two people: Grok Bot for one cannot read the other's files."""

import json
from collections.abc import Iterator
from contextlib import contextmanager

from scoped_drive_mcp.auth import current_actor
from scoped_drive_mcp.drive_client import FOLDER_MIME
from scoped_drive_mcp.scope import ScopeGuard
from scoped_drive_mcp.server import build_app
from scoped_drive_mcp.store import KEY_PREFIX
from tests.conftest import EVE, OWNER_EMAIL, make_settings, unsealed
from tests.dash import MCP_HEADERS, client, login, post
from tests.fake_drive import FakeDrive
from tests.test_mcp_oauth import GROK, auth_params, code_from, exchange, posted_redirect, register

CAROL = "carol@example.com"
EVE_DOC = "eve-doc"
EVE_DOC_NAME = "Eve private memo"


def _accounts(oauth) -> None:
    oauth.accounts["carol-code"] = (CAROL, True)


def _extend(world: FakeDrive) -> None:
    world.roots[CAROL] = "carol-root"
    world.add("carol-root", "My Drive", FOLDER_MIME, [], owner=CAROL)
    world.add(EVE_DOC, EVE_DOC_NAME, "text/plain", ["eve-root"], b"eve only text", owner=EVE)


@contextmanager
def as_actor(email: str | None) -> Iterator[None]:
    """Run the block as `email` (the signed-in person a request acts for)."""
    token = current_actor.set(email)
    try:
        yield
    finally:
        current_actor.reset(token)


def _app(world, memstore, oauth, root_folder_id: str | None = None, **extra):
    _accounts(oauth)
    _extend(world)

    def drive_for(token: str) -> FakeDrive:
        return world.as_user(token.removeprefix("rt-"))

    app = build_app(
        make_settings(
            root_folder_id=root_folder_id,
            google_oauth_refresh_token=None,
            allowlist_cache_ttl=0,
        ),
        store=memstore,
        owner_drive_factory=drive_for,
        oauth=oauth,
        bot_drive_factory=drive_for,
        **extra,
    )
    return app


def _mcp(c, token: str, tool: str, **arguments) -> dict:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {token}"}
    response = c.post("/mcp", json=body, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["result"]


def _grok(c, name: str) -> str:
    created = register(c, GROK, name=name)
    assert created.status_code == 201, created.text
    client_id = created.json()["client_id"]
    verifier, params = auth_params(client_id, GROK)
    page = c.get("/oauth/authorize", params=params)
    assert page.status_code == 200, page.text
    decided = post(c, "/oauth/authorize", decision="allow")
    target = posted_redirect(c, decided)
    token = exchange(c, client_id, code_from(target), verifier, GROK)
    assert token.status_code == 200, token.text
    return token.json()["access_token"]


def test_each_grok_bot_sees_only_that_users_files(world, memstore, oauth) -> None:
    app = _app(world, memstore, oauth)
    admin = client(app)
    eve = client(app)
    assert login(admin).status_code == 303
    assert login(eve, "eve-code").status_code == 303
    assert post(admin, "/grant", file_id="loose-doc").status_code == 303
    assert post(eve, "/grant", file_id=EVE_DOC).status_code == 303
    assert world.files["loose-doc"].permissions == []
    assert world.files[EVE_DOC].permissions == []

    admin_token = _grok(admin, "Grok Ada")
    eve_token = _grok(eve, "Grok Eve")

    admin_read = _mcp(admin, admin_token, "read_file", file_id="loose-doc")
    assert admin_read["isError"] is False
    assert admin_read["structuredContent"]["content"] == "memo beta"
    admin_denied = _mcp(admin, admin_token, "read_file", file_id=EVE_DOC)
    assert admin_denied["isError"] is True
    # Eve's file is not in the admin's Drive. Under drive.file that looks the same as an
    # unpicked file, so a request is filed, but it carries nothing of Eve's.
    assert admin_denied["structuredContent"]["error"] == "access_required"
    assert admin_denied["structuredContent"]["file_id"] == EVE_DOC
    assert "eve only text" not in json.dumps(admin_denied)

    eve_read = _mcp(eve, eve_token, "read_file", file_id=EVE_DOC)
    assert eve_read["isError"] is False
    assert eve_read["structuredContent"]["content"] == "eve only text"
    eve_denied = _mcp(eve, eve_token, "read_file", file_id="loose-doc")
    assert eve_denied["isError"] is True
    assert eve_denied["structuredContent"]["error"] == "access_required"
    assert eve_denied["structuredContent"]["file_id"] == "loose-doc"
    assert "memo beta" not in json.dumps(eve_denied)

    allow = unsealed(memstore.hgetall(KEY_PREFIX + "allowlist"))
    eve_allow = unsealed(memstore.hgetall(KEY_PREFIX + f"u:{EVE}:allowlist"))
    assert "loose-doc" in allow and EVE_DOC not in allow
    assert EVE_DOC in eve_allow and "loose-doc" not in eve_allow
    assert json.loads(allow["loose-doc"])["shared_with"] is None
    assert json.loads(eve_allow[EVE_DOC])["shared_with"] is None

    admin.get("/overview")  # drop the grant flash before the directory page
    page = admin.get("/admin")
    assert page.status_code == 200
    text = page.text
    assert OWNER_EMAIL in text and EVE in text
    assert "Grok Ada" in text and "Grok Eve" in text
    assert "connected" in text
    for secret in ("loose-doc", EVE_DOC, "Loose memo", EVE_DOC_NAME, "proj-notes"):
        assert secret not in text
    assert eve.get("/admin").status_code == 404
    assert 'href="/admin"' in admin.get("/overview").text
    assert 'href="/admin"' not in eve.get("/overview").text


def test_each_person_uses_their_own_sign_in(world, memstore, oauth) -> None:
    app = _app(world, memstore, oauth)
    eve = client(app)
    carol = client(app)
    assert login(eve, "eve-code").status_code == 303
    assert login(carol, "carol-code").status_code == 303
    assert post(eve, "/grant", file_id=EVE_DOC).status_code == 303
    assert world.files[EVE_DOC].permissions == []
    assert app.state.dashboard.directory.stored_bot_email(EVE) is None
    assert app.state.dashboard.directory.stored_bot_email(CAROL) is None
    eve_token = _grok(eve, "Grok Eve")
    carol_token = _grok(carol, "Grok Carol")
    assert _mcp(eve, eve_token, "read_file", file_id=EVE_DOC)["isError"] is False
    denied = _mcp(carol, carol_token, "read_file", file_id=EVE_DOC)
    assert denied["structuredContent"]["error"] == "access_required"
    assert "eve only text" not in json.dumps(denied)


def test_root_folder_id_is_only_the_admins(world, memstore, oauth) -> None:
    drive = FakeDrive()
    drive.add("admin-root", "Admin root", FOLDER_MIME, [])
    drive.add("admin-child", "Admin note", "text/plain", ["admin-root"], b"admin")
    drive.add("eve-folder", "Eve folder", FOLDER_MIME, [])
    drive.add("eve-child", "Eve note", "text/plain", ["eve-folder"], b"eve")

    def allow() -> dict[str, str]:
        return {"eve-folder": FOLDER_MIME} if current_actor.get() == EVE else {}

    guard = ScopeGuard(
        drive, "admin-root", allowlist=allow, allowlist_ttl=0, admin_email=OWNER_EMAIL
    )
    for admin in (OWNER_EMAIL, None):  # no actor means the admin (stdio, scripts)
        with as_actor(admin):
            assert guard.is_in_scope("admin-child")
            assert guard.default_parent() == "admin-root"
            assert "admin-root" in guard.allowed()
    with as_actor(EVE):
        assert not guard.is_in_scope("admin-child")
        assert guard.is_in_scope("eve-child")
        assert guard.default_parent() == "eve-folder"
        assert "admin-root" not in guard.allowed()

    app = _app(world, memstore, oauth, root_folder_id="admin-root")
    admin_page, eve_page = client(app), client(app)
    assert login(admin_page).status_code == 303
    assert login(eve_page, "eve-code").status_code == 303
    assert "admin-root" in admin_page.get("/files?tab=allowed").text
    assert "admin-root" in admin_page.get("/settings").text
    assert "admin-root" not in eve_page.get("/files?tab=allowed").text
    assert "admin-root" not in eve_page.get("/").text


def test_scope_cache_is_partitioned_by_actor() -> None:
    allowed = {"a@example.com": "a-file", "b@example.com": "b-file", None: "shared-file"}
    guard = ScopeGuard(
        FakeDrive(),
        None,
        allowlist=lambda: {allowed[current_actor.get()]: "text/plain"},
        allowlist_ttl=60,
    )
    for actor, file_id in allowed.items():
        with as_actor(actor):
            assert set(guard.allowed()) == {file_id}


def test_admin_revokes_every_old_full_drive_connection(world, memstore, oauth) -> None:
    """Old full-Drive tokens are never used; the admin can delete and revoke all of them."""
    app = _app(world, memstore, oauth)
    admin, eve = client(app), client(app)
    assert login(admin).status_code == 303
    assert login(eve, "eve-code").status_code == 303
    directory = app.state.dashboard.directory
    full = "openid email https://www.googleapis.com/auth/drive"
    directory.vault_for(EVE).set_owner("rt-eve-old", EVE, full)
    app.state.dashboard.forget_drive(EVE)

    page = admin.get("/admin").text
    assert "Old full-Drive connection stored" in page and "Revoke old connections" in page
    # Nobody but the admin can run it.
    assert post(eve, "/admin/revoke-legacy-drive").status_code == 404
    assert directory.vault_for(EVE).legacy_owner() is not None

    oauth.revoked.clear()
    assert post(admin, "/admin/revoke-legacy-drive").status_code == 303
    assert oauth.revoked == ["rt-eve-old"]
    assert directory.vault_for(EVE).legacy_owner() is None
    # The admin's own current per-file connection is untouched.
    assert directory.vault_for(OWNER_EMAIL).owner() is not None
    assert "None stored" in admin.get("/admin").text


def test_admin_revoke_keeps_tokens_google_did_not_confirm(world, memstore, oauth) -> None:
    app = _app(world, memstore, oauth)
    admin = client(app)
    assert login(admin).status_code == 303
    directory = app.state.dashboard.directory
    full = "openid email https://www.googleapis.com/auth/drive"
    directory.vault_for(EVE).set_owner("rt-eve-old", EVE, full)
    directory.vault_for(CAROL).set_owner("rt-carol-old", CAROL, full)
    directory.remember_user(EVE)
    directory.remember_user(CAROL)
    oauth.revoke_fails = True
    r = post(admin, "/admin/revoke-legacy-drive")
    assert r.status_code == 303
    # Both attempted (one failure does not stop the rest), neither deleted.
    assert {"rt-eve-old", "rt-carol-old"} <= set(oauth.revoked)
    assert directory.vault_for(EVE).legacy_owner() is not None
    assert directory.vault_for(CAROL).legacy_owner() is not None
    assert "didn’t confirm 2" in admin.get("/admin").text
    oauth.revoke_fails = False
    post(admin, "/admin/revoke-legacy-drive")
    assert directory.vault_for(EVE).legacy_owner() is None
    assert directory.vault_for(CAROL).legacy_owner() is None


def test_another_persons_sign_in_is_not_written_to_the_admins_activity(
    world, memstore, oauth
) -> None:
    """Otherwise anyone with a Google account could fill the admin's Activity (it keeps
    500 rows) with their own sign-ins and push the real record out."""
    app = _app(world, memstore, oauth)
    admin = client(app)
    assert login(admin).status_code == 303
    log = app.state.dashboard.activity
    with as_actor(OWNER_EMAIL):
        before = log.recent()
    for _ in range(3):
        assert login(client(app), "eve-code").status_code == 303
    with as_actor(OWNER_EMAIL):
        assert log.recent() == before
    with as_actor(EVE):
        assert [r["action"] for r in log.recent()].count("login") == 3


def test_refused_sign_ins_are_kept_once_an_hour(world, memstore, oauth) -> None:
    oauth.accounts["mallory-code"] = ("mallory@example.com", False)  # address not verified
    app = _app(world, memstore, oauth)
    for _ in range(5):
        login(client(app), "mallory-code")
    with as_actor(OWNER_EMAIL):
        rows = app.state.dashboard.activity.recent()
    assert [(r["action"], r["decision"]) for r in rows] == [("login", "deny")]


def test_rate_limit_keys_keep_similar_addresses_apart() -> None:
    from scoped_drive_mcp.ratelimit import _key

    assert _key("x", "a+b@corp.example", 60, 0) != _key("x", "ab@corp.example", 60, 0)
    assert _key("x", "o'brien@corp.example", 60, 0) != _key("x", "obrien@corp.example", 60, 0)
    # No key holds an address, so deleting an account does not reset its limits.
    assert "corp.example" not in _key("x", "ab@corp.example", 60, 0)
    assert _key("x", "g:abc", 60, 0) == "rl:x:g:abc:0"
    assert _key("x", "a" * 200, 60, 0) != _key("x", "a" * 201, 60, 0)

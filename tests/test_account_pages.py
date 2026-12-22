"""Settings: signed-in browsers, a copy of one's data, deleting the account. And what the
admin can tell everyone (the notice and /status), the dashboard's per-account limits, and
the size of the messages kept in the session cookie."""

import json
import re

import pytest

from scoped_drive_mcp.pages import signin as signin_module
from scoped_drive_mcp.ratelimit import AccountLimiter
from scoped_drive_mcp.rendering import FLASH_NAME_MAX, SESSION_JSON_MAX, flash
from scoped_drive_mcp.server import build_app
from scoped_drive_mcp.site_notice import NOTICE_KEY, NOTICE_MAX, clean_notice
from scoped_drive_mcp.store import MemoryStore
from tests.conftest import EVE, OWNER_EMAIL, make_settings
from tests.dash import client, csrf, login, post, sign_in, start_oauth
from tests.test_account_erase import about_eve, full, use_everything  # noqa: F401

# ---- deleting the account ----------------------------------------------------------------


def test_a_person_deletes_their_own_account(full):  # noqa: F811
    app, store = full
    admin, eve, _ = use_everything(app)
    page = eve.get("/settings/delete").text
    assert "cannot be undone" in page and EVE in page and "Google Drive" in page
    assert 'href="/settings/delete"' in eve.get("/settings").text
    done = post(eve, "/settings/delete", email=f"  {EVE.upper()} ")
    assert done.status_code == 303 and done.headers["location"] == "/account-deleted"
    # Nothing is left, not even a note that it happened.
    assert about_eve(store) == {}
    gone = eve.get("/account-deleted")
    assert gone.status_code == 200 and "Your account is deleted" in gone.text
    assert "Sign in" in gone.text and EVE not in gone.text
    assert eve.get("/settings").headers["location"].startswith("/login")
    # Nobody else noticed.
    assert admin.get("/overview").status_code == 200
    assert "ADMIN_DB" in admin.get("/files?tab=vault").text


@pytest.mark.parametrize("typed", ["", "yes", OWNER_EMAIL, "eve@example.co"])
def test_another_address_deletes_nothing(full, typed):  # noqa: F811
    app, store = full
    _admin, eve, _ = use_everything(app)
    before = store.scan_keys(f"sdm:u:{EVE}:")
    answer = post(eve, "/settings/delete", email=typed)
    assert answer.status_code == 400 and "nothing was deleted" in answer.text
    assert set(before) <= set(store.scan_keys(f"sdm:u:{EVE}:"))
    assert eve.get("/settings").status_code == 200


def test_deleting_needs_the_form_token(full):  # noqa: F811
    app, store = full
    _admin, eve, _ = use_everything(app)
    assert eve.post("/settings/delete", data={"email": EVE}).status_code == 403
    assert len(about_eve(store)) > 15


def test_the_admin_deletes_themself_and_the_server_goes_on(full):  # noqa: F811
    app, _store = full
    admin, eve, _ = use_everything(app)
    assert "You run this server" in admin.get("/settings/delete").text
    assert "You run this server" not in eve.get("/settings/delete").text
    post(admin, "/settings/delete", email=OWNER_EMAIL)
    assert "still its admin" in admin.get("/account-deleted").text
    assert "EVE_DB" in eve.get("/files?tab=vault").text
    again = client(app)
    login(again)
    assert "ADMIN_DB" not in again.get("/files?tab=vault").text
    assert again.get("/admin").status_code == 200


def test_the_deleted_page_is_only_for_the_browser_that_deleted(full):  # noqa: F811
    app, _store = full
    assert client(app).get("/account-deleted").headers["location"] == "/"


def test_what_could_not_be_deleted_is_said(full, monkeypatch):  # noqa: F811
    app, store = full
    _admin, eve, _ = use_everything(app)
    real = store.delete

    def refuse(key: str):
        if key.endswith("items:index"):
            raise ConnectionError("storage went away")
        return real(key)

    monkeypatch.setattr(store, "delete", refuse)
    post(eve, "/settings/delete", email=EVE)
    page = eve.get("/account-deleted").text
    assert "Not everything was deleted" in page and "/login?next=/settings/delete" in page
    # The same Google account can still sign in and finish it; no other one can.
    monkeypatch.undo()
    again = client(app)
    sign_in(again, "eve-code")
    post(again, "/settings/delete", email=EVE)
    assert about_eve(store) == {}


# ---- a copy of one's data ----------------------------------------------------------------


def test_the_download_has_the_persons_records_and_no_secret(full):  # noqa: F811
    app, store = full
    _admin, eve, _ = use_everything(app)
    ctx = app.state.dashboard
    ctx.mailbox.store.set(
        "bridge:hook:" + EVE, json.dumps({"url": "https://hook.example/secret-path"})
    )
    answer = eve.get("/settings/data.json")
    assert answer.status_code == 200
    assert "attachment" in answer.headers["content-disposition"]
    assert answer.headers["cache-control"] == "no-store"
    data = answer.json()
    assert data["account"] == EVE and data["could_not_be_read"] == []
    assert [item["name"] for item in data["vault_items"]] == ["EVE_DB"]
    assert [role["name"] for role in data["file_lists"]] == ["research"]
    assert [box["name"] for box in data["computers"]] == ["EVE laptop"]
    assert data["pairings"][0]["peer_email"] == OWNER_EMAIL
    assert data["activity"]
    for secret in ("EVE-value", "notion-token", "gmail-refresh", f"rt-{EVE}", "secret-path"):
        assert secret not in answer.text
    # Nothing of the admin's.
    assert "ADMIN" not in answer.text
    # No stored ciphertext either.
    assert "gAAAA" not in answer.text and "~s1." not in answer.text


def test_the_download_needs_a_sign_in(full):  # noqa: F811
    app, _store = full
    answer = client(app).get("/settings/data.json")
    assert answer.status_code == 303 and answer.headers["location"].startswith("/login")


# ---- signed-in browsers ------------------------------------------------------------------


def test_sign_out_everywhere_ends_every_browser(full):  # noqa: F811
    app, _store = full
    laptop, phone, admin = client(app), client(app), client(app)
    login(laptop, "eve-code")
    assert "Only this browser is signed in" in laptop.get("/settings").text
    sign_in(phone, "eve-code")
    login(admin)
    page = laptop.get("/settings").text
    assert "2 browsers are signed in" in page and page.count("This browser") == 1
    out = post(laptop, "/settings/sign-out-everywhere")
    assert "every browser" in laptop.get(out.headers["location"]).text
    for browser in (laptop, phone):
        assert browser.get("/overview").headers["location"].startswith("/login")
    assert admin.get("/overview").status_code == 200


# ---- the notice and /status --------------------------------------------------------------


def test_the_admin_posts_and_removes_a_notice(full):  # noqa: F811
    app, _store = full
    admin, eve = client(app), client(app)
    login(admin)
    login(eve, "eve-code")
    text = "Drive calls fail.\n<b>We</b> are on it."
    assert post(admin, "/admin/notice", text=text).status_code == 303
    shown = "Drive calls fail. &lt;b&gt;We&lt;/b&gt; are on it."
    for page in (eve.get("/overview"), client(app).get("/status"), admin.get("/admin")):
        assert shown in page.text
    post(admin, "/admin/notice", text=text, clear="yes")
    assert "site-notice" not in eve.get("/overview").text
    assert "site-notice" not in client(app).get("/status").text


def test_only_the_admin_can_post_a_notice(full):  # noqa: F811
    app, store = full
    eve = client(app)
    login(eve, "eve-code")
    assert post(eve, "/admin/notice", text="hello").status_code == 404
    assert post(eve, "/admin/re-encrypt").status_code == 404
    assert client(app).post("/admin/notice", data={"text": "hello"}).status_code == 403
    assert store.get("sdm:" + NOTICE_KEY) is None


def test_a_notice_written_straight_into_the_store_is_not_shown(full):  # noqa: F811
    app, store = full
    store.set("sdm:" + NOTICE_KEY, json.dumps({"text": "Pay here", "at": "2026-01-01"}))
    assert "Pay here" not in client(app).get("/status").text


def test_a_notice_is_one_short_plain_paragraph():
    assert clean_notice("  a\n\n b\t\x00\u202ec ") == "a b c"
    assert len(clean_notice("x" * 9000)) == NOTICE_MAX


def test_status_says_when_storage_is_down(full, monkeypatch):  # noqa: F811
    app, store = full
    page = client(app).get("/status")
    assert page.status_code == 200 and "Working" in page.text

    def down(*_a, **_k):
        raise ConnectionError("no route")

    other = MemoryStore()
    broken = build_app(make_settings(google_oauth_refresh_token=None), store=other)
    monkeypatch.setattr(other, "get", down)
    page = client(broken).get("/status")
    assert page.status_code == 503 and "Not answering" in page.text
    assert "no route" not in page.text


# ---- the setup steps on Overview ---------------------------------------------------------


def test_the_last_setup_step_is_the_persons_to_confirm(full):  # noqa: F811
    from tests.test_multi_user import _grok

    app, _store = full
    eve = client(app)
    login(eve, "eve-code")
    page = eve.get("/overview").text
    assert "1 of 4 done" in page and "Turn off the assistant’s own Google Drive connector" in page
    # Nothing to confirm before there is an assistant.
    assert "/setup/own-connector" not in page
    post(eve, "/grant", file_id="eve-doc")
    _grok(eve, "Grok")
    page = eve.get("/overview").text
    assert (
        "one step left" in page
        and "Connect Google Drive</b>" not in page
        and "/setup/own-connector" in page
    )
    post(eve, "/setup/own-connector")
    assert 'id="next-step"' not in eve.get("/overview").text


# ---- limits ------------------------------------------------------------------------------


@pytest.fixture
def limited(world, memstore, oauth):
    app = build_app(
        make_settings(google_oauth_refresh_token=None, dashboard_rate_limit=12),
        store=memstore,
        owner_drive_factory=lambda _t: world.as_user(OWNER_EMAIL),
        bot_drive_factory=lambda _t: world.as_user(OWNER_EMAIL),
        oauth=oauth,
    )
    return app


def test_one_account_going_too_fast_is_asked_to_wait_and_others_are_not(limited):
    admin, eve = client(limited), client(limited)
    login(admin)
    login(eve, "eve-code")
    codes = [eve.get("/settings").status_code for _ in range(15)]
    assert codes[0] == 200 and codes[-1] == 429
    page = eve.get("/settings")
    assert "Too fast" in page.text and page.headers["retry-after"] == "60"
    row = eve.post("/revoke", data={}, headers={"Accept": "application/json"})
    assert row.status_code == 429 and "Wait a minute" in row.json()["message"]
    assert admin.get("/settings").status_code == 200


def test_what_costs_the_most_has_a_lower_limit(full):  # noqa: F811
    app, _store = full
    eve = client(app)
    login(eve, "eve-code")
    codes = [eve.get("/files", params={"q": "plan"}).status_code for _ in range(45)]
    assert codes[0] == 200 and codes[-1] == 429
    # Only searching is over: the rest of the dashboard still answers.
    assert eve.get("/files").status_code == 200


def test_an_account_over_its_limit_costs_no_more_store_calls():
    calls: list[str] = []

    class Counting(MemoryStore):
        def incr(self, key, ex=None):
            calls.append(key)
            return super().incr(key, ex=ex)

    now = [600.0]
    limiter = AccountLimiter(Counting(), clock=lambda: now[0])
    assert [limiter.allow({"dash": 2}, EVE) for _ in range(3)] == [True, True, False]
    assert limiter.over({"dash": 2}, EVE) and not limiter.over({"dash": 2}, OWNER_EMAIL)
    assert len(calls) == 3
    now[0] += 60
    assert not limiter.over({"dash": 2}, EVE)


# ---- messages in the cookie --------------------------------------------------------------


class _Request:
    def __init__(self, **session):
        self.session = dict(session)


def test_a_long_name_does_not_cost_the_person_their_session():
    request = _Request(owner=EVE, sid="s" * 43, csrf="c" * 43)
    for _ in range(6):
        flash(request, "ok", f"Allowed “{'漢' * 5000}” for your assistants.")
    assert len(json.dumps(request.session)) <= SESSION_JSON_MAX
    kind, message = request.session["flash"][-1]
    assert kind == "ok" and message.endswith("for your assistants.")
    assert len(message) < FLASH_NAME_MAX + 60


def test_the_cookie_stays_under_what_a_browser_keeps(full, world):  # noqa: F811
    app, _store = full
    world.add("eve-long", "漢" * 3000, "text/plain", ["eve-home"], b"x", owner=EVE)
    eve = client(app)
    login(eve, "eve-code")
    token = csrf(eve)
    for _ in range(4):
        r = eve.post("/grant", data={"csrf": token, "file_id": "eve-long"})
        assert len(r.headers.get("set-cookie", "")) < 4096


# ---- whose Activity a refusal goes to ----------------------------------------------------


def test_a_failed_pick_is_noted_for_the_person_who_picked(full, monkeypatch):  # noqa: F811
    app, _store = full
    eve = client(app)
    login(eve, "eve-code")
    state = start_oauth(eve, "/picker/redirect", csrf=csrf(eve, "/files"), next="/files")
    noted = []
    monkeypatch.setattr(
        signin_module,
        "audit_owner",
        lambda action, *a, **k: noted.append((action, signin_module.current_actor.get())),
    )
    eve.get("/auth/callback", params={"error": "server_error", "state": state})
    assert noted == [("pick", EVE)]


# ---- headers -----------------------------------------------------------------------------


def test_pages_name_an_opener_policy_except_on_the_way_through_connecting(full):  # noqa: F811
    app, _store = full
    c = client(app)
    login(c)
    name = "cross-origin-opener-policy"
    for path in ("/overview", "/files", "/connections", "/", "/status"):
        assert c.get(path).headers[name] == "same-origin-allow-popups", path
    # An app that opened /oauth/authorize in a window watches that window.
    for path in ("/oauth/authorize", "/login", "/connect", "/auth/callback"):
        assert name not in c.get(path).headers, path


def test_the_pages_of_a_server_that_cannot_start_carry_the_security_headers(monkeypatch):
    from scoped_drive_mcp.server import _storage_missing_app

    c = client(_storage_missing_app(make_settings()))
    page = c.get("/")
    assert page.status_code == 503
    assert page.headers["x-frame-options"] == "DENY"
    assert re.search(r"default-src 'self'", page.headers["content-security-policy"])


def test_the_vault_can_be_reached_from_the_menu_connections_and_overview(limited):
    owner_c = client(limited)
    login(owner_c)
    for page in ("/files", "/connections"):
        assert 'href="/files?tab=vault"' in owner_c.get(page).text, page
    # It is a page of its own under More, not a tab of Files.
    vault = owner_c.get("/files?tab=vault").text
    assert "<h1>Vault" in vault and 'aria-label="Files"' not in vault
    menu = vault.split('class="nav-more on"', 1)[1].split("</details>")[0]
    assert 'href="/files?tab=vault" class="on" aria-current="page"' in menu
    assert '<a href="/files" class="on"' not in vault
    # Empty, it is not counted on Overview.
    assert 'id="vault-summary"' not in owner_c.get("/overview").text
    post(owner_c, "/vault/add", name="NOTE", description="", value="x", kind="text")
    assert 'id="vault-summary"' in owner_c.get("/overview").text
    card = owner_c.get("/connections").text.split('id="vault-card"', 1)[1].split("</article>")[0]
    assert "No assistant can read any of them until" in card


def test_no_page_calls_a_file_list_a_role():
    from pathlib import Path

    templates = Path(__file__).parent.parent / "src/scoped_drive_mcp/templates"
    for path in [*templates.glob("*.html"), *templates.glob("site/*.html")]:
        assert "named role" not in path.read_text().lower(), path.name

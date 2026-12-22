"""Usability fixes from the 2026-12-07 audit ("Open: usability") and U3 to U6 and U22 of the
2026-12-03 audit.

- The nav's Inbox number and the Inbox page's Unread count are told apart on the page.
- A Files row shared through a folder says so on its Paired people line.
- The Files tabs wrap on a phone; the phone menu opens without JavaScript.
- The signed-out page after a form links to sign-in; /admin sends a signed-out admin there.
- The CSRF refusal says whether the web address or the page's token was wrong.
- The Inbox points to Settings to turn notifications on.
- /health names its 503 reason; Redis errors name both variable names; CRON_SECRET in setup.
- APP_BASE_URL is written the way browsers send Origin.
- Each assistant connection says when it ends.
"""

import datetime as dt
import logging
import re
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from scoped_drive_mcp.config import Settings, setting_name
from scoped_drive_mcp.dashboard import TEMPLATES_DIR
from scoped_drive_mcp.mcp_oauth import REFRESH_TTL
from scoped_drive_mcp.server import build_app
from tests import dash
from tests.conftest import BASE_URL, EVE, OWNER_EMAIL, make_settings
from tests.test_external_sharing import _pair, people  # noqa: F401 - fixture
from tests.test_multi_user import _grok
from tests.test_webpush import PUSH_SETTINGS, Browser, _subscribe

ROOT = Path(__file__).resolve().parent.parent
CSS = (TEMPLATES_DIR / "app.css").read_text()


def _owner(p2_app):
    c = dash.client(p2_app)
    dash.login(c)
    return c


def _ask_for_a_file(c, world) -> None:
    """An assistant is refused a file: one request waits for the owner's decision."""
    world.add("odd-one", "notes.txt", "text/plain", ["priv"], b"x", owner=OWNER_EMAIL)
    refused = dash.mcp_call(c, "read_file", file_id="odd-one")["structuredContent"]
    assert refused["error"] == "access_required"


# ---- 1. the nav's Inbox number and the page's Unread count --------------------------------


def test_inbox_says_what_the_menu_number_counts(p2_app, world) -> None:
    owner = _owner(p2_app)
    quiet = owner.get("/inbox").text
    assert "for your decision" not in quiet
    _ask_for_a_file(owner, world)
    page = owner.get("/inbox").text
    item = r'<a href="/inbox"[^>]*>(?:<svg.*?</svg>)?Inbox <span class="count"([^>]*)>(\d+)</span>'
    nav = re.search(item, page)
    assert nav, "no Inbox number in the menu"
    assert 'aria-label="1 waiting" title="1 waiting for your decision"' in nav.group(1)
    assert 'aria-label="1 unread"' in page
    # Unread and the menu number agree here, so the page doesn't need to explain them. When
    # they differ (messages and files are unread too) the sentence says which is which.
    assert "that is the number beside Inbox in the menu" not in page


# ---- 2. Files: shared through a parent folder ------------------------------------------------


def test_paired_people_line_says_shared_via_folder(people) -> None:  # noqa: F811
    app, owner, _eve, _token = people
    _pair(app, OWNER_EMAIL, EVE)
    assert dash.post(owner, "/sharing/add", file_id="proj").status_code == 303
    inside = owner.get("/files?folder=proj").text
    row = r'<div class="act-line"><span class="act-who">Paired people</span>(.*?)</div>'
    lines = re.findall(row, inside, re.S)
    assert lines
    # Shared through the folder: Stop sharing is on offer, and keeps the item out of it.
    via = '<input type="hidden" name="keep_out" value="1">'
    for line in lines:
        # Share on offer, or Stop sharing: never the label with nothing shown.
        assert 'action="/sharing/add"' in line or via in line, line
        if via in line:
            assert 'action="/sharing/remove"' in line and "“Projects” stays shared" in line
    assert sum(via in line for line in lines) >= 2  # proj-sub, proj-notes
    assert inside.count("Shared via folder “Projects”") >= 2  # the pill still says why


# ---- 3 and 5. phones: the Files tabs and the menu without JavaScript --------------------------


def test_files_tabs_wrap_on_a_phone() -> None:
    phone = CSS[CSS.index("Phones: every tab stays in view") :]
    rule = phone[: phone.index("}\n}") + 3]
    assert "@media (max-width: 720px)" in rule
    assert "flex-wrap: wrap" in rule and "overflow-x: visible" in rule


def test_phone_menu_opens_without_javascript(p2_app) -> None:
    page = _owner(p2_app).get("/overview").text
    assert '<a class="btn nav-menu-link" href="#site-nav">Menu</a>' in page
    assert '<a href="#main">Close menu</a>' in page
    assert "html:not(.js) #site-nav:target { display: flex; }" in CSS
    assert "html:not(.js) .nav-toggle { display: none; }" in CSS
    ui = (TEMPLATES_DIR / "ui.js").read_text()
    assert 'document.documentElement.classList.add("js")' in ui[:400]


# ---- 4. signed out after a form --------------------------------------------------------------


def test_signed_out_after_a_form_offers_sign_in(p2_app) -> None:
    owner = _owner(p2_app)
    token = dash.csrf(owner, "/files")
    p2_app.state.dashboard.directory.end_sessions(OWNER_EMAIL)
    r = owner.post(
        "/grant",
        data={"csrf": token, "file_id": "proj"},
        headers={"Referer": f"{BASE_URL}/files?folder=proj"},
    )
    assert r.status_code == 403 and "You are signed out" in r.text
    assert 'href="/login?next=%2Ffiles%3Ffolder%3Dproj">Sign in</a>' in r.text
    # A Referer from another site is not followed back.
    r = owner.post(
        "/grant", data={"csrf": token, "file_id": "proj"}, headers={"Referer": "https://x.test/a"}
    )
    assert 'href="/login?next=%2F">Sign in</a>' in r.text


# ---- 6. the Inbox mentions notifications -----------------------------------------------------


@pytest.mark.parametrize(
    "p2_settings",
    [make_settings(root_folder_id=None, allowlist_cache_ttl=0, **PUSH_SETTINGS)],
    ids=["push"],
)
def test_inbox_points_to_notifications_until_a_browser_has_them(p2_app) -> None:
    owner = _owner(p2_app)
    hint = 'href="/settings#push">Turn on notifications in Settings</a>'
    assert hint in owner.get("/inbox").text
    assert _subscribe(owner, Browser()).status_code == 200
    assert hint not in owner.get("/inbox").text


def test_no_notification_hint_where_the_server_has_none(p2_app) -> None:
    assert "Turn on notifications" not in _owner(p2_app).get("/inbox").text


# ---- 7. /admin signed out ----------------------------------------------------------------------


def test_admin_signed_out_goes_to_sign_in_others_get_404(world, memstore, oauth) -> None:
    from tests.test_multi_user import _app

    app = _app(world, memstore, oauth)
    stranger = dash.client(app)
    r = stranger.get("/admin")
    assert r.status_code == 303 and r.headers["location"] == "/login?next=%2Fadmin"
    eve = dash.client(app)
    assert dash.login(eve, "eve-code").status_code == 303
    assert eve.get("/admin").status_code == 404
    admin = dash.client(app)
    dash.login(admin)
    assert admin.get("/admin").status_code == 200


# ---- 8. CSRF: wrong address or a stale page ----------------------------------------------------


def test_csrf_refusal_says_which_check_failed(p2_app, world) -> None:
    owner = _owner(p2_app)
    token = dash.csrf(owner)
    other = owner.post(
        "/grant",
        data={"csrf": token, "file_id": "proj"},
        headers={"Origin": "https://evil.example.com"},
    )
    assert other.status_code == 403
    assert "different web address" in other.text and BASE_URL in other.text
    assert "page is out of date" not in other.text
    stale = owner.post("/grant", data={"csrf": "old", "file_id": "proj"})
    assert stale.status_code == 403 and "page is out of date" in stale.text
    assert world.files["proj"].permissions == []


# ---- 9 to 12. self-hosting ----------------------------------------------------------------------


def test_redis_errors_name_both_variable_names(monkeypatch) -> None:
    assert setting_name("redis_rest_url") == "KV_REST_API_URL / UPSTASH_REDIS_REST_URL"
    assert setting_name("api_tokens") == "API_TOKENS"
    with pytest.raises(ValidationError, match="KV_REST_API_URL / UPSTASH_REDIS_REST_URL"):
        Settings(redis_rest_url="http://not-https.example")
    missing = make_settings(redis_rest_url=None, redis_rest_token=None).missing_settings()
    assert "KV_REST_API_URL / UPSTASH_REDIS_REST_URL" in missing


def test_misconfigured_log_names_both_redis_variables(monkeypatch, caplog) -> None:
    monkeypatch.setenv("KV_REST_API_URL", "http://not-https.example")
    with caplog.at_level(logging.ERROR):
        build_app()
    assert "KV_REST_API_URL / UPSTASH_REDIS_REST_URL" in caplog.text


def test_vercel_without_cron_secret_says_so(monkeypatch, caplog, world) -> None:
    monkeypatch.setenv("VERCEL", "1")
    settings = make_settings(
        root_folder_id=None,
        redis_rest_url="https://example.upstash.io",
        redis_rest_token="t" * 24,
    )
    with caplog.at_level(logging.WARNING):
        build_app(settings, world.as_user(OWNER_EMAIL))
    assert "CRON_SECRET is not set" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        build_app(
            make_settings(
                root_folder_id=None,
                redis_rest_url="https://example.upstash.io",
                redis_rest_token="t" * 24,
                cron_secret="c" * 32,
            ),
            world.as_user(OWNER_EMAIL),
        )
    assert "CRON_SECRET is not set" not in caplog.text


def test_agent_setup_sets_cron_secret() -> None:
    setup = (ROOT / "docs" / "agent-setup.md").read_text()
    assert "make_secrets.py --cron --write-env .env" in setup
    assert "`CRON_SECRET`" in setup.split("### E.")[1].split("### F.")[0]
    for reason in ('"misconfigured"', '"storage_missing"'):
        assert reason in setup
        assert reason in (ROOT / "docs" / "self-hosting.md").read_text()


def test_make_secrets_cron_flag(tmp_path, capsys) -> None:
    from tests.test_make_secrets import _env, _load

    env = tmp_path / ".env"
    _load().main(["--cron", "--write-env", str(env)])
    secret = _env(env)["CRON_SECRET"]
    assert len(secret) == 64 and secret not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        ("https://Bot.Example.COM", "https://bot.example.com"),
        ("https://bot.example.com:443/", "https://bot.example.com"),
        ("HTTPS://bot.example.com:8443", "https://bot.example.com:8443"),
        ("http://LOCALHOST:80", "http://localhost"),
        ("http://localhost:8000", "http://localhost:8000"),
    ],
)
def test_app_base_url_is_written_as_browsers_send_origin(given: str, kept: str) -> None:
    assert make_settings(app_base_url=given).app_base_url == kept


def test_app_base_url_still_refuses_plain_http_elsewhere() -> None:
    with pytest.raises(ValidationError):
        make_settings(app_base_url="HTTP://bot.example.com:80")


def test_mixed_case_base_url_still_lets_forms_through(world, memstore, oauth) -> None:
    app = build_app(
        make_settings(
            root_folder_id=None,
            allowlist_cache_ttl=0,
            app_base_url="https://Drive-Test.Example.COM:443",
        ),
        world.as_user(OWNER_EMAIL),
        store=memstore,
        oauth=oauth,
        owner_drive_factory=lambda _token: world.as_user(OWNER_EMAIL),
    )
    c = dash.client(app)
    dash.login(c)
    token = dash.csrf(c)
    r = c.post("/logout", data={"csrf": token}, headers={"Origin": BASE_URL})
    assert r.status_code == 303


# ---- 13. when an assistant connection ends ------------------------------------------------------


def test_each_connection_says_when_it_ends(world, memstore, oauth) -> None:
    from tests.test_multi_user import _app

    app = _app(world, memstore, oauth)
    owner = dash.client(app)
    dash.login(owner)
    before = time.time()
    _grok(owner, "Grok Ada")
    (grant,) = app.state.dashboard.mcp_oauth.list_grants(OWNER_EMAIL)
    assert before + REFRESH_TTL - 5 <= grant.ends_at <= time.time() + REFRESH_TTL + 5
    page = owner.get("/connections").text
    day = dt.datetime.fromtimestamp(grant.ends_at, dt.UTC)
    assert "ends on <time datetime=" in page
    assert f"{day:%b} {day.day}, {day.year}</time>" in page
    assert "ends 30 days after you approve it" in page

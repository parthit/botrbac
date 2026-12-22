"""The design review pass: one menu item for decisions (Inbox, with Requests inside it), assistant
cards that save as you change them, Connections sections as tabs, a 404 that says where to go, Help
and Settings in view in the header, icons, and an "On this page" list on long guides."""

import re

import pytest

from tests.dash import client, login, mcp_call, post
from tests.test_mcp_oauth import connect


@pytest.fixture
def owner_c(p2_app):
    c = client(p2_app)
    assert login(c).status_code == 303
    return c


def _grant(app):
    grants = app.state.dashboard.mcp_oauth.list_grants("owner@example.com")
    assert len(grants) == 1
    return grants[0]


# ---- navigation -----------------------------------------------------------------------


def test_requests_live_under_inbox_in_the_menu(owner_c) -> None:
    page = owner_c.get("/requests").text
    menu = page.split('<nav id="site-nav"', 1)[1].split("</nav>", 1)[0]
    assert 'href="/requests"' not in menu
    # On Requests the menu marks Inbox, and the page's filter marks Requests.
    on = r'<a href="/inbox" class="on" aria-current="page"><svg[^>]*>.*?</svg>Inbox'
    assert re.search(on, menu)
    assert '<a href="/requests" aria-current="page">Requests</a>' in page
    inbox = owner_c.get("/inbox").text
    assert '<a href="/requests">Requests</a>' in inbox


# ---- Connections ------------------------------------------------------------------------


def test_assistant_card_has_one_save_for_level_and_extras(owner_c, p2_app) -> None:
    connect(owner_c)
    gid = _grant(p2_app).id
    page = owner_c.get("/connections").text
    card = page.split(f'id="app-{gid}"', 1)[1].split("</article>", 1)[0]
    assert card.count('type="submit">Save changes') == 1
    assert 'action="/oauth/grants/role"' not in card
    form = card.split('<form class="role-form"', 1)[1].split("</form>", 1)[0]
    assert 'action="/oauth/grants/features"' in form
    assert 'name="role"' in form and 'name="feature_mailbox"' in form
    # The sections are tabs once ui.js runs; every section is still in the page.
    assert "data-hash-tabs" in page and "data-hash-tabs-nav" in page
    for section in ("services", "assistants"):
        assert f'<section id="{section}">' in page


def test_one_save_changes_the_level_and_the_extras(owner_c, p2_app) -> None:
    connect(owner_c)
    gid = _grant(p2_app).id
    r = post(
        owner_c,
        "/oauth/grants/features",
        grant_id=gid,
        role="editor",
        features_shown="mailbox,shared",
        feature_shared="on",
    )
    assert r.status_code == 303
    assert _grant(p2_app).role == "editor"
    features = p2_app.state.dashboard.mcp_oauth.features_of(gid)
    assert features["shared"] is True and features["mailbox"] is False


def test_one_save_refuses_an_unknown_level_and_changes_nothing(owner_c, p2_app) -> None:
    connect(owner_c)
    grant = _grant(p2_app)
    before = p2_app.state.dashboard.mcp_oauth.features_of(grant.id)
    r = post(
        owner_c,
        "/oauth/grants/features",
        grant_id=grant.id,
        role="owner",
        features_shown="mailbox,shared",
    )
    assert r.status_code == 303
    assert _grant(p2_app).role == grant.role
    assert p2_app.state.dashboard.mcp_oauth.features_of(grant.id) == before


def test_one_save_cannot_change_someone_elses_assistant(owner_c, p2_app) -> None:
    connect(owner_c)
    grant = _grant(p2_app)
    eve = client(p2_app)
    assert login(eve, "eve-code").status_code == 303
    r = post(eve, "/oauth/grants/features", grant_id=grant.id, role="admin", features_shown="")
    assert r.status_code == 303
    assert _grant(p2_app).role == grant.role


# ---- Settings and the 404 ---------------------------------------------------------------


def test_settings_shows_the_account(owner_c) -> None:
    page = owner_c.get("/settings").text
    assert 'id="account"' in page and "Signed in as <b>owner@example.com</b>" in page
    assert 'action="/logout"' in page.split('id="account"', 1)[1]


def test_page_not_found_says_why_and_where_to_go(owner_c, p2_app) -> None:
    signed_in = owner_c.get("/no-such-page")
    assert signed_in.status_code == 404
    assert "The link may be old" in signed_in.text
    links = signed_in.text.split('class="error-links"', 1)[1]
    for href in ("/inbox", "/files", "/connections"):
        assert f'href="{href}"' in links
    public = client(p2_app).get("/no-such-page")
    assert public.status_code == 404
    links = public.text.split('class="error-links"', 1)[1]
    assert 'href="/docs"' in links and 'href="/inbox"' not in links


# ---- guides -----------------------------------------------------------------------------


def test_long_guides_list_their_sections(p2_app) -> None:
    c = client(p2_app)
    page = c.get("/docs/how-it-works").text
    toc = page.split('<nav class="guide-toc"', 1)[1].split("</nav>", 1)[0]
    body = page.split('<div class="guide-body">', 1)[1].split('<nav class="guide-pager"', 1)[0]
    ids = re.findall(r'<h2 id="([^"]+)"', body)
    assert ids and re.findall(r'href="#([^"]+)"', toc) == ids
    # The FAQ has its own list of questions: no second one.
    assert c.get("/faq").text.count('class="guide-toc"') == 1


def _features_lines(out: str) -> list[str]:
    return [line for line in out.splitlines() if '"action":"oauth_features"' in line]


def test_card_saves_answer_json_and_log_only_real_changes(owner_c, p2_app, capsys) -> None:
    """ui.js saves an assistant card on each change and shows the answer as a toast."""
    connect(owner_c)
    gid = _grant(p2_app).id
    token = owner_c.get("/connections").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    def save(**fields):
        return owner_c.post(
            "/oauth/grants/features",
            data={"csrf": token, "grant_id": gid, "features_shown": "mailbox,shared", **fields},
            headers={"Accept": "application/json"},
        ).json()

    capsys.readouterr()
    level = save(role="editor")
    assert level["ok"] and "is now Read and edit" in level["message"]
    assert _grant(p2_app).role == "editor"
    # Same level and boxes again: saved, but neither the level nor the extras are re-logged.
    capsys.readouterr()
    same = save(role="editor")
    assert same["ok"] and "is now" not in same["message"]
    assert _features_lines(capsys.readouterr().out) == []
    # A box changes: one line in the log.
    ticked = save(role="editor", feature_shared="on")
    assert ticked["ok"] and len(_features_lines(capsys.readouterr().out)) == 1
    refused = save(role="owner")
    assert not refused["ok"] and _grant(p2_app).role == "editor"


def test_assistant_card_keeps_a_save_button_without_javascript(owner_c, p2_app) -> None:
    connect(owner_c)
    gid = _grant(p2_app).id
    page = owner_c.get("/connections").text
    card = page.split(f'id="app-{gid}"', 1)[1].split("</article>", 1)[0]
    assert 'type="submit">Save changes' in card
    # Said once, above the cards, and only when the script that does it runs.
    assert page.count('autosave-note" hidden') == 1 and "autosave-note" not in card


def test_assistant_card_saves_one_change_at_a_time() -> None:
    """A change made while a save is on its way waits for it, so a refused save can't roll
    the card back past the newer change."""
    from pathlib import Path

    js = Path("src/scoped_drive_mcp/templates/ui.js").read_text()
    block = js.split("An assistant's card saves itself", 1)[1].split("})();", 1)[0]
    assert "if (busy) { again = true; return; }" in block
    assert "if (again) { again = false; save(); }" in block
    assert 'el.tagName === "SELECT" && params.has(el.name)' in block


# ---- icons and the header's right-hand side ----------------------------------------------


def test_menu_items_have_icons_and_help_and_settings_stay_in_view(owner_c) -> None:
    page = owner_c.get("/overview").text
    nav = page.split('id="site-nav"')[1].split("</nav>")[0]
    top = nav.split('class="nav-end"')[0]
    for name in ("Overview", "Inbox", "Files", "Connections", "Sharing", "Activity"):
        # Each item's icon is decorative and sits before the name that labels the link.
        icon = r'<svg class="icon"[^>]*aria-hidden="true"[^>]*>.*?</svg>'
        assert re.search(icon + "(?:<span>)?" + name, top), name
    end = nav.split('class="nav-end"')[1].split('<details class="account')[0]
    assert '<span class="nav-icon-label">Help</span>' in end
    assert '<span class="nav-icon-label">Settings</span>' in end
    # Five core pages; the parts only some people use share one menu.
    core, more = top.split('<details class="nav-more', 1)
    assert core.count('<a href="/') == 5
    assert 'href="/sharing"' in more and 'href="/connections"' not in more


def test_overview_cards_and_empty_states_have_icons(owner_c) -> None:
    # Nothing to count yet: no tiles, only what to do next.
    assert 'class="stat-label"' not in owner_c.get("/overview").text
    post(owner_c, "/grant", file_id="proj")
    page = owner_c.get("/overview").text
    assert page.count('<span class="stat-label"><svg class="icon"') >= 3
    empty = owner_c.get("/files?q=nothing-is-called-this").text
    assert '<span class="empty-icon" aria-hidden="true"><svg class="icon"' in empty


# ---- one request layout -----------------------------------------------------------------


def _facts(html: str) -> list[str]:
    block = html.split('<dl class="inbox-facts">', 1)[1].split("</dl>", 1)[0]
    return re.findall(r"<dt>([^<]+)</dt>", block)


def test_a_request_looks_the_same_in_inbox_requests_and_its_page(owner_c) -> None:
    filed = mcp_call(owner_c, "read_file", file_id="priv-secret")["structuredContent"]
    rid = filed["request_id"]
    item = owner_c.get(f"/inbox?item=request:{rid}").text
    page = owner_c.get(f"/requests/{rid}").text
    listing = owner_c.get("/requests").text
    # The same facts in the same order, and the same status pill, in the panel and on the page.
    assert _facts(item) == _facts(page) == ["Assistant", "Item", "Type", "Asked to", "Asked"]
    pill = '<span class="pill pending"><span aria-hidden="true">●</span> Waiting for you</span>'
    assert pill in item and pill in page
    # The same three buttons, with the same confirm, in the panel and in the table row.
    for html, back in ((item, "/inbox"), (listing, "/requests")):
        row = html.split(f'action="/requests/{rid}/approve"', 1)[1].split("</div>", 1)[0]
        assert f'name="next" value="{back}"' in row
        assert 'class="primary" type="submit">Approve' in row
        assert 'class="danger" type="submit">Deny' in row
        assert f'<a class="btn" href="/requests/{rid}">More choices' in row
        assert "This allows only this one item, not the folder it is in." in html


def test_the_assistants_reason_is_set_apart_the_same_way_everywhere(owner_c) -> None:
    filed = mcp_call(owner_c, "request_access", description="the memo", reason="For the board")
    rid = filed["structuredContent"]["request_id"]
    label = "In the assistant’s words (not checked by Bot RBAC)"
    for url in (f"/inbox?item=request:{rid}", f"/requests/{rid}"):
        html = owner_c.get(url).text
        quote = html.split('<blockquote class="inbox-quote"', 1)[1].split("</blockquote>", 1)[0]
        assert label in quote and "“For the board”" in quote, url
    assert label in owner_c.get("/requests").text


# ---- phones -----------------------------------------------------------------------------


def test_phone_targets_are_44px_and_row_boxes_have_a_wider_hit_area() -> None:
    from scoped_drive_mcp.dashboard import TEMPLATES_DIR

    css = (TEMPLATES_DIR / "app.css").read_text()
    phone = css.split("every control a thumb can hit is at least 44px", 1)[1].split("\n}\n", 1)[0]
    for rule in (
        ".req-table .row-decide button",
        ".file-actions button",
        ".chip { min-height: 44px; }",
        "details > summary { min-height: 44px; }",
        ".batch-hit",
    ):
        assert rule in phone, rule
    assert "label.choice input { width: 24px; height: 24px;" in css
    batch = (TEMPLATES_DIR / "_batch.html").read_text()
    assert '<label class="batch-hit"><input type="checkbox" class="batch-check"' in batch

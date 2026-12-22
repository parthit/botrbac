"""Deciding a request from the Requests list, the consent page's bare header, starting and
joining a pairing from Sharing › People, and the Settings nav label."""

import json
import re

import pytest

from scoped_drive_mcp.bridge.common import LINK_REQUESTS_PER_HOUR
from scoped_drive_mcp.pages.settings import INVITE_CODE_MAX, MAX_OPEN_INVITES
from tests.conftest import EVE, OWNER_EMAIL
from tests.dash import client, csrf, login, mcp_call, post
from tests.test_mcp_oauth import auth_params, register
from tests.test_multi_user import CAROL, GROK, _app

PEOPLE = "/sharing?tab=people"
CODE = re.compile(r"join with code <code>([A-Z0-9]{10})</code>")


@pytest.fixture
def app(world, memstore, oauth):
    return _app(world, memstore, oauth)


@pytest.fixture
def owner(app):
    c = client(app)
    assert login(c).status_code == 303
    return c


@pytest.fixture
def eve(app):
    c = client(app)
    assert login(c, "eve-code").status_code == 303
    return c


def _payload(result: dict) -> dict:
    text = result["content"][0]["text"]
    return json.loads(text[text.index("{") :])


def _refused_read(c, file_id: str) -> str:
    """An assistant tries a file that is not allowed; the id of the request that files."""
    result = mcp_call(c, "read_file", file_id=file_id)
    assert result["isError"] is True
    return _payload(result)["request_id"]


def _row(page: str, rid: str) -> str:
    """The table row for one request."""
    return next(r for r in page.split("<tr>") if f"/requests/{rid}" in r)


# ---- Requests: approve or deny from the list -----------------------------------------------


def test_list_row_for_a_known_file_has_approve_deny_and_review(owner) -> None:
    rid = _refused_read(owner, "loose-two")
    row = _row(owner.get("/requests").text, rid)
    # Who, what and why are in the row the buttons sit in.
    assert "Second memo" in row and "viewer token" in row
    assert f'action="/requests/{rid}/approve"' in row
    assert f'action="/requests/{rid}/deny"' in row
    assert row.count('name="next" value="/requests"') == 2
    # Both ask first, naming the item and the assistant. Approve looks as it does in the Inbox
    # (solid), but nothing is focused or pre-chosen: it still opens the confirm step.
    assert 'data-confirm="Allow “Second memo” for' in row
    assert "only this one item, not the folder it is in" in row
    assert 'data-confirm="Deny ' in row
    assert row.count('class="primary"') == 1 and 'class="danger" type="submit">Deny' in row
    assert "autofocus" not in row
    # The wider choice (its folder) stays one click away, named as in the Inbox.
    assert f'<a class="btn" href="/requests/{rid}">More choices' in row
    # No folder can be chosen from the list: the form carries no target.
    assert "target_id" not in row


def test_request_without_a_known_file_keeps_the_review_link_only(owner) -> None:
    result = mcp_call(owner, "request_access", description="the Q3 memo", reason="summary")
    rid = result["structuredContent"]["request_id"]
    row = _row(owner.get("/requests").text, rid)
    assert f'<a class="btn primary" href="/requests/{rid}">Review' in row
    assert "/approve" not in row and "/deny" not in row


def test_approve_from_the_list_allows_that_file_only_and_returns_to_the_list(owner) -> None:
    rid = _refused_read(owner, "priv-other")
    done = post(owner, f"/requests/{rid}/approve", next="/requests")
    assert done.status_code == 303 and done.headers["location"] == "/requests"
    page = owner.get("/requests").text
    assert "Approved: “other.txt” is on your Allowed list. Ask the assistant to try again" in page
    assert "/approve" not in _row(page, rid)
    assert mcp_call(owner, "read_file", file_id="priv-other").get("isError") is not True
    # Its folder and the file next to it are still closed.
    assert mcp_call(owner, "read_file", file_id="priv-secret")["isError"] is True
    assert "You approved" in owner.get("/activity").text


def test_deny_from_the_list_returns_to_the_list(owner) -> None:
    rid = _refused_read(owner, "priv-other")
    done = post(owner, f"/requests/{rid}/deny", next="/requests")
    assert done.status_code == 303 and done.headers["location"] == "/requests"
    assert "Request denied." in owner.get("/requests").text
    assert mcp_call(owner, "read_file", file_id="priv-other")["isError"] is True


def test_list_decision_needs_the_csrf_token(owner) -> None:
    rid = _refused_read(owner, "priv-other")
    for action in ("approve", "deny"):
        refused = owner.post(f"/requests/{rid}/{action}", data={"next": "/requests"})
        assert refused.status_code == 403
        wrong = owner.post(f"/requests/{rid}/{action}", data={"csrf": "x", "next": "/requests"})
        assert wrong.status_code == 403
    assert f'action="/requests/{rid}/approve"' in owner.get("/requests").text
    assert mcp_call(owner, "read_file", file_id="priv-other")["isError"] is True


def test_another_account_cannot_decide_from_the_list(owner, eve) -> None:
    rid = _refused_read(owner, "priv-other")
    assert f"/requests/{rid}" not in eve.get("/requests").text
    for action in ("approve", "deny"):
        refused = post(eve, f"/requests/{rid}/{action}", next="/requests")
        assert refused.status_code == 403
        assert "different account" in refused.text
    assert f'action="/requests/{rid}/approve"' in owner.get("/requests").text


def test_signed_out_decision_is_refused(app, owner) -> None:
    rid = _refused_read(owner, "priv-other")
    stranger = client(app)
    r = stranger.post(f"/requests/{rid}/approve", data={"next": "/requests"})
    assert r.status_code in (303, 403)
    if r.status_code == 303:
        assert r.headers["location"].startswith("/login")
    assert mcp_call(owner, "read_file", file_id="priv-other")["isError"] is True


def test_next_is_only_ever_the_list_or_the_request_page(owner) -> None:
    rid = _refused_read(owner, "priv-other")
    done = post(owner, f"/requests/{rid}/deny", next="https://evil.example/")
    assert done.headers["location"] == f"/requests/{rid}"


def test_a_decision_that_fails_lands_on_the_request_page(owner) -> None:
    rid = _refused_read(owner, "priv-other")
    assert post(owner, f"/requests/{rid}/deny", next="/requests").status_code == 303
    again = post(owner, f"/requests/{rid}/approve", next="/requests")
    assert again.headers["location"] == f"/requests/{rid}"
    assert "already denied" in owner.get(f"/requests/{rid}").text


# ---- Consent page ---------------------------------------------------------------------------


def _consent(c):
    created = register(c, GROK, name="Grok Bot")
    assert created.status_code == 201
    _verifier, params = auth_params(created.json()["client_id"], GROK)
    return c.get("/oauth/authorize", params=params)


def test_consent_page_has_no_dashboard_menu_and_no_leftover_messages(owner) -> None:
    # A message from an earlier page is waiting in the session.
    assert post(owner, "/grant", file_id="loose-doc").status_code == 303
    page = _consent(owner)
    assert page.status_code == 200
    header = page.text.split("</header>")[0]
    assert 'id="site-nav"' not in header and "nav-toggle" not in header
    assert 'href="/files"' not in header and "Sign out" not in header
    assert 'class="brand"' in header
    assert page.text.count("Loose memo") == 1 and 'class="flash ok' not in page.text
    # What is on the list is named, so the person knows what they are opening.
    assert "The one item on <b>your Allowed list</b> (Loose memo)" in page.text
    # Everything the decision needs is still on the page.
    assert f"Signed in as <b>{OWNER_EMAIL}</b>" in page.text
    assert "Use a different account" in page.text
    assert 'name="decision" value="allow"' in page.text
    assert 'name="decision" value="deny"' in page.text
    assert 'name="csrf"' in page.text and "Skip to content" in page.text
    # The message was kept for the next ordinary page, not thrown away.
    assert "Loose memo" in owner.get("/files").text


def test_consent_can_still_be_answered(owner) -> None:
    assert _consent(owner).status_code == 200
    denied = post(owner, "/oauth/authorize", decision="deny")
    assert denied.status_code in (200, 303)
    assert "Choose Allow or Deny" not in denied.text


# ---- Settings nav label ---------------------------------------------------------------------


def test_settings_nav_label_heading_and_current_page_agree(owner) -> None:
    # Connections is a top-level page; Settings is an icon button beside Help, before the
    # account menu.
    page = owner.get("/connections").text
    nav = page.split('id="site-nav"')[1].split("</nav>")[0]
    menu = nav.split('class="account-menu"')[1]
    end = nav.split('class="nav-end"')[1].split('<details class="account')[0]
    on = r'<a href="/connections" class="on" aria-current="page"><svg[^>]*>.*?</svg>Connections</a>'
    assert re.search(on, nav)
    assert 'href="/settings" title="Settings" >' in end
    assert '<span class="nav-icon-label">Settings</span>' in end
    assert 'href="/docs" title="Guides and help"' in end and 'href="/settings' not in menu
    assert '<details class="account">' in nav
    assert "<h1>Connections</h1>" in page and "<title>Connections · Bot RBAC</title>" in page
    settings = owner.get("/settings").text
    snav = settings.split('id="site-nav"')[1].split("</nav>")[0]
    assert 'href="/settings" title="Settings" class="on" aria-current="page"' in snav
    assert "<h1>Settings</h1>" in settings and 'href="/connections"' in settings
    assert 'id="assistants"' not in settings and 'id="services"' not in settings


# ---- Sharing › People: invite and join from the dashboard -----------------------------------


def _invite(c) -> str:
    done = post(c, "/bridge/invite")
    assert done.status_code == 303 and done.headers["location"] == PEOPLE
    page = c.get(PEOPLE).text
    return CODE.findall(page)[0]


def test_people_page_offers_invite_and_join(owner) -> None:
    page = owner.get(PEOPLE).text
    assert 'action="/bridge/invite"' in page and 'action="/bridge/join"' in page
    assert '<label for="invite-code">Have a code?</label>' in page
    assert 'id="invite-code" name="invite_code"' in page
    assert f'maxlength="{INVITE_CODE_MAX}"' in page


def test_invite_and_join_from_the_dashboard_still_need_both_approvals(app, owner, eve) -> None:
    box = app.state.mailbox
    code = _invite(owner)
    [link] = box.list_links(OWNER_EMAIL)["links"]
    assert link["status"] == "awaiting_peer" and link["invite_code"] == code
    assert "invite_expires_at" in link
    assert "You made a pairing invite." in owner.get("/activity").text

    joined = post(eve, "/bridge/join", invite_code=f"  {code.lower()} ")
    assert joined.status_code == 303 and joined.headers["location"] == PEOPLE
    eve_page = eve.get(PEOPLE).text
    assert f"Joined. Check that {OWNER_EMAIL} is the account you expect" in eve_page
    assert "Needs your approval" in eve_page
    assert "You joined a pairing with an invite code." in eve.get("/activity").text
    # Joining approves nothing, on either side.
    assert box.list_links(EVE)["links"][0]["status"] == "pending_approval"
    assert box.list_links(EVE)["links"][0]["you_approved"] is False
    assert not box.is_linked(OWNER_EMAIL, EVE)

    link_id = link["link_id"]
    one = owner.post(f"/bridge/{link_id}/approve", data={"csrf": csrf(owner, PEOPLE), "peer": EVE})
    assert one.status_code == 303
    assert not box.is_linked(OWNER_EMAIL, EVE)
    two = eve.post(
        f"/bridge/{link_id}/approve", data={"csrf": csrf(eve, PEOPLE), "peer": OWNER_EMAIL}
    )
    assert two.status_code == 303
    assert box.is_linked(OWNER_EMAIL, EVE)


def test_invite_and_join_need_the_csrf_token_and_a_signed_in_person(app, owner, eve) -> None:
    box = app.state.mailbox
    assert owner.post("/bridge/invite", data={}).status_code == 403
    assert owner.post("/bridge/invite", data={"csrf": "nope"}).status_code == 403
    assert box.list_links(OWNER_EMAIL)["links"] == []
    code = _invite(owner)
    assert eve.post("/bridge/join", data={"invite_code": code}).status_code == 403
    assert box.list_links(EVE)["links"] == []
    stranger = client(app)
    for path in ("/bridge/invite", "/bridge/join"):
        r = stranger.post(path, data={"invite_code": code})
        assert r.status_code in (303, 403)
        if r.status_code == 303:
            assert r.headers["location"].startswith("/login")
    assert box.list_links(OWNER_EMAIL)["links"][0]["status"] == "awaiting_peer"


def test_a_code_someone_else_already_used_is_refused(app, owner, eve, oauth) -> None:
    box = app.state.mailbox
    code = _invite(owner)
    assert post(eve, "/bridge/join", invite_code=code).status_code == 303
    carol = client(app)
    assert login(carol, "carol-code").status_code == 303
    assert post(carol, "/bridge/join", invite_code=code).status_code == 303
    assert "already used by another person" in carol.get(PEOPLE).text
    assert box.list_links(CAROL)["links"] == []
    assert box.list_links(EVE)["links"][0]["peer_email"] == OWNER_EMAIL
    assert "Refused: pairing join." in carol.get("/activity").text


def test_wrong_codes_are_limited_like_the_assistant_tool(app, owner, eve) -> None:
    box = app.state.mailbox
    code = _invite(owner)
    assert post(eve, "/bridge/join", invite_code="ZZZZZZZZZZ").status_code == 303
    assert "That invite code does not exist." in eve.get(PEOPLE).text
    for _ in range(LINK_REQUESTS_PER_HOUR):
        post(eve, "/bridge/join", invite_code="ZZZZZZZZZZ")
    assert "Too many pairing attempts this hour." in eve.get(PEOPLE).text
    # Past the limit even the right code is refused, as it is over MCP.
    assert post(eve, "/bridge/join", invite_code=code).status_code == 303
    assert "Too many pairing attempts this hour." in eve.get(PEOPLE).text
    assert box.list_links(EVE)["links"] == []


def test_empty_or_oversized_code_is_refused_before_any_lookup(app, eve) -> None:
    for bad in ("", "   ", "A" * (INVITE_CODE_MAX + 1)):
        assert post(eve, "/bridge/join", invite_code=bad).status_code == 303
        assert "Enter the invite code you were given." in eve.get(PEOPLE).text
    assert app.state.mailbox.list_links(EVE)["links"] == []


def test_entering_your_own_code_pairs_nothing(app, owner) -> None:
    box = app.state.mailbox
    code = _invite(owner)
    assert post(owner, "/bridge/join", invite_code=code).status_code == 303
    assert "That is your own invite." in owner.get(PEOPLE).text
    [link] = box.list_links(OWNER_EMAIL)["links"]
    assert link["status"] == "awaiting_peer" and link["peer_email"] is None


def test_open_invites_are_capped(app, owner) -> None:
    box = app.state.mailbox
    codes = {_invite(owner) for _ in range(MAX_OPEN_INVITES)}
    assert len(box.list_links(OWNER_EMAIL)["links"]) == MAX_OPEN_INVITES
    assert post(owner, "/bridge/invite").status_code == 303
    page = owner.get(PEOPLE).text
    assert f"You already have {MAX_OPEN_INVITES} invites waiting." in page
    assert len(box.list_links(OWNER_EMAIL)["links"]) == MAX_OPEN_INVITES
    assert codes <= set(CODE.findall(page))


def test_a_cancelled_dashboard_invite_stops_working(app, owner, eve) -> None:
    box = app.state.mailbox
    code = _invite(owner)
    link_id = box.list_links(OWNER_EMAIL)["links"][0]["link_id"]
    assert post(owner, f"/bridge/{link_id}/cancel").status_code == 303
    assert post(eve, "/bridge/join", invite_code=code).status_code == 303
    assert box.list_links(EVE)["links"] == []


def _edit_link(box, link_id: str, **changes) -> None:
    """Change a stored pairing record in place, as time passing or a role would have."""
    key = f"bridge:link:{link_id}"
    link = json.loads(box.store.get(key))
    link.update(changes)
    box.store.set(key, json.dumps(link))


def test_expired_invites_do_not_count_towards_the_cap(app, owner) -> None:
    box = app.state.mailbox
    for _ in range(MAX_OPEN_INVITES):
        _invite(owner)
    for link in box.list_links(OWNER_EMAIL)["links"]:
        _edit_link(box, link["link_id"], invite_expires_at="2020-01-01T00:00:00+00:00")
    assert {link["status"] for link in box.list_links(OWNER_EMAIL)["links"]} == {"expired"}
    # Three stale invites on the page, and a new one can still be made.
    assert post(owner, "/bridge/invite").status_code == 303
    page = owner.get(PEOPLE).text
    assert "invites waiting" not in page
    live = [x for x in box.list_links(OWNER_EMAIL)["links"] if x["status"] == "awaiting_peer"]
    assert len(live) == 1 and live[0]["invite_code"] in page


def test_invites_an_assistant_made_do_not_count_towards_the_cap(app, owner) -> None:
    from scoped_drive_mcp.bridge import Assistant, as_assistant

    box = app.state.mailbox
    # Codes the person's assistants made, one through a named role (only their own
    # assistants can join that one). The person may not know they exist.
    for n in range(MAX_OPEN_INVITES):
        with as_assistant(Assistant(f"grant-{n}", f"Bot {n}", scoped=n == 0)):
            box.request_link(OWNER_EMAIL, new_invite=True)
    assert box.dashboard_invites_waiting(OWNER_EMAIL) == 0
    for _ in range(MAX_OPEN_INVITES):
        assert post(owner, "/bridge/invite").status_code == 303
        assert "invites waiting" not in owner.get(PEOPLE).text
    # The dashboard's own codes are still capped.
    assert box.dashboard_invites_waiting(OWNER_EMAIL) == MAX_OPEN_INVITES
    assert post(owner, "/bridge/invite").status_code == 303
    assert f"You already have {MAX_OPEN_INVITES} invites waiting." in owner.get(PEOPLE).text


def test_real_codes_fit_the_field(app, owner) -> None:
    assert len(_invite(owner)) <= INVITE_CODE_MAX


def test_invite_card_says_the_other_person_can_enter_the_code_only_when_they_can(
    app, owner
) -> None:
    box = app.state.mailbox
    hint = "They can also enter the code themselves"
    _invite(owner)
    [link] = box.list_links(OWNER_EMAIL)["links"]
    assert link["peer_can_join"] is True
    assert hint in owner.get(PEOPLE).text
    # An invite made through one of this person's roles: their own assistants only.
    _edit_link(box, link["link_id"], own_only=True)
    [link] = box.list_links(OWNER_EMAIL)["links"]
    assert link["peer_can_join"] is False
    # It is listed with the person's own assistant pairings, not on Sharing.
    assert link["invite_code"] not in owner.get(PEOPLE).text
    page = owner.get("/activity?tab=mailbox").text
    assert hint not in page and link["invite_code"] in page


def test_an_approval_badge_is_on_the_page_that_lists_its_card(app, owner, eve) -> None:
    box = app.state.mailbox
    code = _invite(owner)
    post(eve, "/bridge/join", invite_code=code)
    [link] = box.list_links(OWNER_EMAIL)["links"]
    assert box.needs_approval_counts(OWNER_EMAIL) == (1, 0)
    # Marked own-only (as an invite made through a role is): the card moves to
    # Activity › Mailbox, and so does its badge.
    _edit_link(box, link["link_id"], own_only=True)
    assert box.needs_approval_counts(OWNER_EMAIL) == (0, 1)
    assert link["link_id"] in owner.get("/activity?tab=mailbox").text
    assert link["link_id"] not in owner.get(PEOPLE).text

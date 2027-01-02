"""Pre-launch UX fixes: per-app switches for the Mailbox and Shared with me, the owner's
Mailbox page, the public 404, Overview's next steps, and the home page's share tags."""

import re
from datetime import UTC, datetime, timedelta

import pytest

from botrbac_server.policy import ATTACHMENT_READ_TOOLS, FEATURE_TOOLS, VIEWER_TOOLS
from tests.dash import client, csrf, login, post
from tests.mail import READER, SENDER, self_pair
from tests.test_mcp_oauth import GROK, call_tool, connect, tool_names

# Files on messages have switches of their own, off until ticked (test_attachments.py).
MAILBOX = FEATURE_TOOLS["mailbox"] - ATTACHMENT_READ_TOOLS
# Read only is the default level, so only its share of each part is listed.
SHARED = FEATURE_TOOLS["shared"] & VIEWER_TOOLS


@pytest.fixture
def owner_c(p2_app):
    c = client(p2_app)
    assert login(c).status_code == 303
    return c


def _grant_id(app) -> str:
    grants = app.state.dashboard.mcp_oauth.list_grants("owner@example.com")
    assert len(grants) == 1
    return grants[0].id


# ---- switches on the consent page ---------------------------------------------------


def test_messaging_and_shared_start_unticked(owner_c) -> None:
    from tests.test_mcp_oauth import auth_params, register

    connect(owner_c)  # messaging is offered once there is another assistant to message
    client_id = register(owner_c, GROK).json()["client_id"]
    _verifier, params = auth_params(client_id, GROK)
    page = owner_c.get("/oauth/authorize", params=params).text
    assert 'id="consent-features"' in page
    shown = "mailbox,shared,vault,vault_save,tasks,tasks_create,tasks_claim,alarms"
    shown += ",handoffs,handoffs_send"
    assert f'name="features_shown" value="{shown}"' in page
    # Least access by default: messaging other assistants is a choice the person makes, and
    # no one shares yet, so Shared with me is off too.
    assert 'name="feature_mailbox" value="on" checked' not in page
    assert 'name="feature_mailbox" value="on"' in page
    assert "Message your other assistants" in page
    assert 'name="feature_shared" value="on" checked' not in page


def test_unticked_parts_are_neither_listed_nor_callable(owner_c, p2_app, everything_set_up) -> None:
    _client, token = connect(owner_c, features_shown="mailbox,shared")
    names = tool_names(owner_c, token["access_token"])
    assert not names & MAILBOX
    assert not names & SHARED
    assert "list_folder" in names
    result = call_tool(owner_c, token["access_token"], "check_messages")
    assert result.get("isError") is True

    # Ticked on in Settings, the next call may use them.
    gid = _grant_id(p2_app)
    r = post(
        owner_c,
        "/oauth/grants/features",
        grant_id=gid,
        features_shown="mailbox,shared",
        feature_mailbox="on",
        feature_shared="on",
    )
    assert r.status_code == 303
    names = tool_names(owner_c, token["access_token"])
    assert MAILBOX <= names
    assert call_tool(owner_c, token["access_token"], "check_messages").get("isError") is not True


def test_ticked_parts_stay_on(owner_c, everything_set_up) -> None:
    _client, token = connect(
        owner_c, features_shown="mailbox,shared", feature_mailbox="on", feature_shared="on"
    )
    names = tool_names(owner_c, token["access_token"])
    assert MAILBOX <= names and SHARED <= names


def test_a_consent_page_from_before_the_switches_leaves_everything_on(
    owner_c, everything_set_up
) -> None:
    # No features_shown: the page did not offer the boxes, so nothing is switched off.
    _client, token = connect(owner_c)
    names = tool_names(owner_c, token["access_token"])
    assert MAILBOX <= names and SHARED <= names


def test_a_damaged_switch_record_turns_the_parts_off(owner_c, p2_app, memstore) -> None:
    _client, token = connect(owner_c)
    gid = _grant_id(p2_app)
    p2_app.state.dashboard.mcp_oauth.store.set(f"oauth:features:{gid}", "not json")
    names = tool_names(owner_c, token["access_token"])
    assert not names & MAILBOX


def test_switches_belong_to_their_owner(owner_c, p2_app) -> None:
    connect(owner_c)
    gid = _grant_id(p2_app)
    assert p2_app.state.dashboard.mcp_oauth.set_features(gid, "eve@example.com", {}) is False
    assert p2_app.state.dashboard.mcp_oauth.features_of(gid) == {
        "mailbox": True,
        "shared": True,
        "x": True,
        "x_write": False,
        "gmail": False,
        "gmail_drafts": False,
        "google_calendar": False,
        "google_calendar_events": False,
        "outlook": False,
        "outlook_drafts": False,
        "outlook_calendar": False,
        "outlook_calendar_events": False,
        "keys": False,
        "vault": False,
        "vault_save": False,
        "attachments_send": False,
        "attachments_read": False,
        "teamwork": True,
        "teamwork_ticked": False,
        "tasks": False,
        "tasks_create": False,
        "tasks_claim": False,
        "alarms": False,
        "handoffs": False,
        "handoffs_send": False,
    }


def test_settings_says_what_each_assistant_can_open(owner_c, p2_app) -> None:
    connect(owner_c)
    post(owner_c, "/grant", file_id="proj")
    page = owner_c.get("/connections").text
    assert "Can open <b>1 allowed item</b>" in page
    # One form per card: the switches ride along with the role, saved on each change.
    assert 'name="features_shown"' in page and 'action="/oauth/grants/features"' in page


# ---- the owner's Mailbox ------------------------------------------------------------


def test_mailbox_page_shows_messages_escaped_and_marks_nothing_read(owner_c, p2_app) -> None:
    from botrbac_server.bridge import as_assistant

    box = p2_app.state.mailbox
    link = self_pair(box)
    with as_assistant(SENDER):
        box.send_message("owner@example.com", link, "<b>Q3 notes</b> are in Projects")
    page = owner_c.get("/activity?tab=mailbox").text
    assert "&lt;b&gt;Q3 notes&lt;/b&gt; are in Projects" in page
    assert "<b>Q3 notes</b>" not in page
    assert "Grok" in page and "Claude" in page
    assert "Unread by Claude" in page
    with as_assistant(READER):
        assert box.check_messages("owner@example.com")["unread_count"] == 1


def test_mailbox_page_groups_messages_by_conversation(owner_c, p2_app) -> None:
    from botrbac_server.bridge import as_assistant

    box = p2_app.state.mailbox
    link = self_pair(box)
    with as_assistant(SENDER):
        first = box.send_message("owner@example.com", link, "Where are the Q3 notes?")
        box.send_message("owner@example.com", link, "Separate topic: lunch?")
    with as_assistant(READER):
        box.reply("owner@example.com", "In Projects.", msg_id=first["msg_id"])
    with as_assistant(SENDER):
        box.reply("owner@example.com", "Thanks.", msg_id=first["msg_id"])
    page = owner_c.get("/activity?tab=mailbox").text
    assert page.count('class="card convo"') == 2
    # The Q3 conversation was answered last, so it comes first, and reads oldest first.
    q3 = page.index("Where are the Q3 notes?")
    assert q3 < page.index("In Projects.") < page.index("Thanks.")
    assert page.index("Thanks.") < page.index("Separate topic: lunch?")
    assert re.search(r"·\s*3 messages\s*·", page) and re.search(r"·\s*1 message\s*·", page)
    assert "Grok and Claude" in page


def test_group_conversations_orders_and_counts() -> None:
    from botrbac_server.pages.settings import group_conversations

    def msg(i: str, thread: str | None, read: bool = False, body: str = "hi") -> dict:
        return {
            "msg_id": i,
            "link_id": "L",
            "thread_id": thread,
            "from": "A",
            "to": "B",
            "body": body,
            "created_at": f"2026-12-03T10:00:00.00000{i}+00:00",
            "read_at": "x" if read else None,
            "link_status": "active",
        }

    # Out of order on purpose: the inbox index only keeps whole seconds.
    shuffled = [msg("2", "t1", read=True, body="x" * 200), msg("4", "t1"), msg("3", None)]
    groups = group_conversations(shuffled)
    assert [len(g["messages"]) for g in groups] == [2, 1]
    assert [m["msg_id"] for m in groups[0]["messages"]] == ["2", "4"]
    assert groups[0]["unread"] == 1 and groups[0]["last_at"].endswith("4+00:00")
    assert groups[0]["preview"].endswith("…") and len(groups[0]["preview"]) <= 121
    assert groups[0]["people"] == ["A", "B"]


def test_group_conversations_tolerates_missing_fields() -> None:
    from botrbac_server.pages.settings import group_conversations

    bare = {"msg_id": "m1", "from": "A", "to": "B", "body": "hi"}
    naive = {**bare, "msg_id": "m2", "created_at": "2026-12-03T10:00:00"}
    groups = group_conversations([bare, naive])
    # No thread_id: each message is its own conversation. No created_at: sorts as oldest.
    assert [g["messages"][0]["msg_id"] for g in groups] == ["m2", "m1"]
    assert groups[1]["last_at"] is None and groups[0]["unread"] == 1


def test_mailbox_page_empty_state(owner_c) -> None:
    page = owner_c.get("/activity?tab=mailbox").text
    assert 'id="mail-empty"' in page and "No messages" in page


def test_sent_mail_is_not_labelled_allowed_in_activity(owner_c, p2_app) -> None:
    from botrbac_server.humanize import _MAIL_BADGES

    assert _MAIL_BADGES["send_message"].label == "Sent"
    assert _MAIL_BADGES["request_link"].label == "Pairing"


# ---- pages ---------------------------------------------------------------------------


def test_unknown_address_signed_out_is_a_404_not_a_sign_in(p2_app) -> None:
    c = client(p2_app)
    r = c.get("/no-such-page")
    assert r.status_code == 404
    assert "Page not found" in r.text
    # A real page still asks to sign in.
    assert c.get("/files").status_code == 303


def test_unknown_address_signed_in_is_a_404(owner_c) -> None:
    r = owner_c.get("/no-such-page")
    assert r.status_code == 404 and "Page not found" in r.text


def test_overview_checklist_and_pending_banner(owner_c, p2_app) -> None:
    page = owner_c.get("/overview").text
    assert 'id="next-step"' in page and "Finish setting up" in page
    assert 'id="pending-banner"' not in page
    _client, token = connect(owner_c)
    # The assistant asks for a file that is not allowed: a request waits for the owner.
    result = call_tool(owner_c, token["access_token"], "read_file", file_id="priv-secret")
    assert result.get("isError") is True
    page = owner_c.get("/overview").text
    assert 'id="pending-banner"' in page and 'href="/inbox">Review</a>' in page


def test_home_page_has_share_tags(p2_app) -> None:
    page = client(p2_app).get("/").text
    assert '<meta name="description"' in page
    assert '<meta property="og:title"' in page
    assert 'property="og:url" content="https://drive-test.example.com/"' in page
    assert "Claude, ChatGPT, Grok or Cursor" in page
    # One statement about what Bot RBAC can see, not two that disagree.
    assert "visible to this server" not in page


def test_contact_email_shows_only_when_set(world, memstore, oauth) -> None:
    from tests.test_mcp_oauth import _app

    plain = client(_app(world, memstore, oauth)).get("/").text
    assert "mailto:" not in plain
    app = _app(world, memstore, oauth, contact_email="help@example.com")
    page = client(app).get("/").text
    assert 'href="mailto:help@example.com"' in page


def test_security_txt_says_where_to_report_a_problem(world, memstore, oauth) -> None:
    from tests.test_mcp_oauth import _app

    def fetch(**settings) -> tuple[int, dict[str, list[str]]]:
        r = client(_app(world, memstore, oauth, **settings)).get("/.well-known/security.txt")
        assert r.headers["content-type"].startswith("text/plain")
        fields: dict[str, list[str]] = {}
        for line in r.text.splitlines():
            name, _, value = line.partition(": ")
            fields.setdefault(name, []).append(value)
        return r.status_code, fields

    status, fields = fetch(contact_email="help@example.com")
    assert status == 200
    assert fields["Contact"] == [
        "https://github.com/parthit/botrbac/security/advisories/new",
        "mailto:help@example.com",
    ]
    base = "https://drive-test.example.com"
    assert fields["Canonical"] == [f"{base}/.well-known/security.txt"]
    left = datetime.fromisoformat(fields["Expires"][0]) - datetime.now(UTC)
    assert timedelta(days=30) < left < timedelta(days=365)
    # A copy whose code is elsewhere never sends its reports to this project.
    elsewhere = {"source_repo_url": "https://git.example.org/team/botrbac"}
    assert fetch(contact_email="help@example.com", **elsewhere)[1]["Contact"] == [
        "mailto:help@example.com"
    ]
    assert fetch(**elsewhere)[0] == 404


def test_contact_email_must_be_one_address() -> None:
    from pydantic import ValidationError

    from tests.conftest import make_settings

    with pytest.raises(ValidationError):
        make_settings(contact_email="a@b.com, c@d.com")


def test_the_menu_stays_while_connecting_drive(p2_app) -> None:
    from tests.dash import sign_in

    c = client(p2_app)
    sign_in(c)
    connect_page = c.get("/connect").text
    for place in ("/overview", "/files", "/connections", "/activity"):
        assert f'href="{place}"' in connect_page.split("</nav>")[0], place
    assert login(c).status_code in (200, 303)
    page = c.get("/overview").text
    nav = page.split('id="site-nav"')[1].split("</nav>")[0]
    assert 'href="/settings"' in nav.split('class="nav-end"')[1]
    assert csrf(c, "/overview")


def test_check_permission_refuses_a_switched_off_part() -> None:
    from botrbac_server.auth import Principal
    from botrbac_server.config import Role
    from botrbac_server.policy import (
        PermissionDeniedError,
        check_permission,
        may_call,
        tools_off,
    )

    off = tools_off({"mailbox": False, "shared": True})
    p = Principal(token_name="app", role=Role.VIEWER, grant_id="g" * 16, tools_off=off)
    assert not may_call(p, "check_messages")
    with pytest.raises(PermissionDeniedError):
        check_permission(p, "check_messages")
    assert may_call(p, "list_shared_with_me") and may_call(p, "read_file")
    assert tools_off(None) == frozenset() and tools_off({}) == frozenset()


def test_settings_form_leaves_a_part_it_did_not_show_alone(owner_c, p2_app) -> None:
    connect(owner_c)
    gid = _grant_id(p2_app)
    oauth = p2_app.state.dashboard.mcp_oauth
    # The form only showed the Mailbox (as on a server without Shared with me) and it
    # was unticked: the Mailbox goes off, Shared with me keeps its saved value.
    r = post(owner_c, "/oauth/grants/features", grant_id=gid, features_shown="mailbox")
    assert r.status_code == 303
    assert oauth.features_of(gid) == {
        "mailbox": False,
        "shared": True,
        "x": True,
        "x_write": False,
        "gmail": False,
        "gmail_drafts": False,
        "google_calendar": False,
        "google_calendar_events": False,
        "outlook": False,
        "outlook_drafts": False,
        "outlook_calendar": False,
        "outlook_calendar_events": False,
        "keys": False,
        "vault": False,
        "vault_save": False,
        "attachments_send": False,
        "attachments_read": False,
        "teamwork": True,
        "teamwork_ticked": False,
        "tasks": False,
        "tasks_create": False,
        "tasks_claim": False,
        "alarms": False,
        "handoffs": False,
        "handoffs_send": False,
    }
    # A form that showed nothing changes nothing.
    post(owner_c, "/oauth/grants/features", grant_id=gid)
    assert oauth.features_of(gid) == {
        "mailbox": False,
        "shared": True,
        "x": True,
        "x_write": False,
        "gmail": False,
        "gmail_drafts": False,
        "google_calendar": False,
        "google_calendar_events": False,
        "outlook": False,
        "outlook_drafts": False,
        "outlook_calendar": False,
        "outlook_calendar_events": False,
        "keys": False,
        "vault": False,
        "vault_save": False,
        "attachments_send": False,
        "attachments_read": False,
        "teamwork": True,
        "teamwork_ticked": False,
        "tasks": False,
        "tasks_create": False,
        "tasks_claim": False,
        "alarms": False,
        "handoffs": False,
        "handoffs_send": False,
    }
    # The Settings form says which parts it shows.
    parts = "mailbox,shared,vault,vault_save,attachments_send,attachments_read,teamwork"
    parts += ",tasks,tasks_create,tasks_claim,alarms,handoffs,handoffs_send"
    shown = f'name="features_shown" value="{parts}"'
    assert shown in owner_c.get("/connections").text


def test_mailbox_is_a_page_under_more_and_old_address_redirects(owner_c) -> None:
    old = owner_c.get("/sharing?tab=mailbox", follow_redirects=False)
    assert old.status_code == 308 and old.headers["location"] == "/activity?tab=mailbox"
    page = owner_c.get("/activity?tab=mailbox").text
    assert "<h1>Mailbox" in page and "<title>Mailbox" in page
    assert 'href="/activity?tab=mailbox" class="on" aria-current="page"' in page
    log = owner_c.get("/activity").text
    assert "<h1>Activity</h1>" in log and '<a href="/activity" class="on"' in log
    assert '<a href="/activity" class="on"' not in page
    sharing = owner_c.get("/sharing").text
    assert 'href="/sharing?tab=mailbox"' not in sharing


def test_one_settings_link_in_the_header(owner_c) -> None:
    header = owner_c.get("/files").text.split("<main")[0]
    assert header.count('href="/settings') == 1

"""Follow-ups to the design review: Activity by day, a Files filter, every service named on
Connections, a guided first share on Sharing, and shorter notes on assistant cards."""

from pathlib import Path

import pytest

from tests.dash import client, login, post
from tests.test_mcp_oauth import connect

UI_JS = Path("src/scoped_drive_mcp/templates/ui.js").read_text()


@pytest.fixture
def owner_c(p2_app):
    c = client(p2_app)
    assert login(c).status_code == 303
    return c


def _block(start: str) -> str:
    return UI_JS.split(start, 1)[1].split("\n  }\n", 1)[0]


# ---- Activity ------------------------------------------------------------------------------


def test_activity_gets_a_heading_per_local_day() -> None:
    """ui.js adds Today / Yesterday / a date above each day's rows, in the reader's time zone,
    and an earlier day's rows show only their time. Without it the list stays flat."""
    block = _block("function activityDays()")
    assert '"Today"' in block and '"Yesterday"' in block
    assert 'document.createElement("h2")' in block
    assert "timeOnly.format(d)" in block
    assert "activityDays();" in UI_JS


def test_activity_page_still_lists_rows_with_their_full_date(owner_c) -> None:
    post(owner_c, "/grant", file_id="proj")
    page = owner_c.get("/activity").text
    assert '<ol class="activity">' in page and "activity-day" not in page
    assert "<time datetime=" in page.split('<ol class="activity">', 1)[1]


# ---- Files -----------------------------------------------------------------------------------


def test_files_has_an_allowed_filter_that_needs_javascript(owner_c) -> None:
    post(owner_c, "/grant", file_id="proj")
    page = owner_c.get("/files").text
    bar = page.split("data-file-filter hidden", 1)[1].split("</div>", 1)[0]
    for show, label in (("all", "All"), ("on", "Assistants can open"), ("off", "Can’t open")):
        assert f'data-show="{show}"' in bar and f">{label} <" in bar
    assert 'aria-pressed="true"' in bar
    # An item allowed through its folder counts as allowed; a live search sets it up again.
    block = _block("function fileFilter(root)")
    assert 'row.hasAttribute("data-covered")' in block
    # Allow and Remove flip data-access in place; the counts follow at once.
    assert 'attributeFilter: ["data-access"]' in block
    # Set up once per list, so a live search never stacks watchers.
    assert 'list.hasAttribute("data-filter-init")' in block
    assert "window.__fileFilter(el)" in UI_JS


# ---- Connections ----------------------------------------------------------------------------


def test_services_the_server_does_not_offer_are_named(owner_c) -> None:
    page = owner_c.get("/connections").text
    services = page.split('<section id="services">', 1)[1].split("</section>", 1)[0]
    assert "More services" not in services
    assert 'id="unoffered-notion"' in services and 'id="unoffered-onedrive"' in services
    # It has no card of its own with a Connect button.
    assert 'id="connection-notion"' not in services
    unoffered = services.split('id="unoffered"', 1)[1].split("</article>", 1)[0]
    assert "Not on this server" in unoffered
    notion = unoffered.split('id="unoffered-notion"', 1)[1].split("</li>", 1)[0]
    assert 'href="/docs/notion-ai-assistant-access"' in notion
    # No connect button on a service this server can't connect.
    assert "<form" not in unoffered


def test_a_service_the_server_offers_has_no_unoffered_card(p2_app, owner_c) -> None:
    ctx = p2_app.state.dashboard
    offered = {c.key for c in ctx.unoffered_connections()}
    assert "google_drive" not in offered
    page = owner_c.get("/connections").text
    assert page.count('id="connection-google_drive"') == 1


# ---- Sharing -------------------------------------------------------------------------------


def test_pairings_shows_the_first_share_steps_until_done(owner_c) -> None:
    page = owner_c.get("/sharing?tab=people").text
    steps = page.split('id="first-share"', 1)[1].split("</section>", 1)[0]
    assert "Pair with the person." in steps
    # Share only shows on Files once paired, so the step says so.
    assert "Once you’re paired, a <b>Share</b> button appears" in steps
    assert "They ask their assistant." in steps
    assert 'class="done"' not in steps
    # Sharing something ticks off step 2; the guide stays until there is a pairing too.
    post(owner_c, "/sharing/add", file_id="proj")
    page = owner_c.get("/sharing?tab=people").text
    steps = page.split('id="first-share"', 1)[1].split("</section>", 1)[0]
    assert steps.count('class="done"') == 1 and "Something is shared." in steps


# ---- assistant cards -----------------------------------------------------------------------


def test_assistant_card_notes_are_short(owner_c, p2_app) -> None:
    connect(owner_c)
    gid = p2_app.state.dashboard.mcp_oauth.list_grants("owner@example.com")[0].id
    page = owner_c.get("/connections").text
    card = page.split(f'id="app-{gid}"', 1)[1].split("</article>", 1)[0]
    assert "your whole Allowed list" not in card
    assert "Nothing has to be entered again" not in card
    assert "Usually you don’t need this" not in card
    assert ">View</a>" in card

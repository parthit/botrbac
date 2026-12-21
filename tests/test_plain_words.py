"""Sentences on the dashboard that must match what the server does, and markup that must
never be shown as text."""

import re

import pytest

from scoped_drive_mcp.pages.common import for_owner
from scoped_drive_mcp.policy import PayloadToolError
from scoped_drive_mcp.rendering import started_text
from tests.dash import client, login, post
from tests.test_mcp_oauth import GROK, auth_params, register

NOW = "2026-12-21T12:00:00Z"


@pytest.fixture
def owner_c(p2_app):
    c = client(p2_app)
    login(c)
    return c


def test_allowing_an_assistant_says_when_there_is_nothing_to_open(owner_c) -> None:
    created = register(owner_c, GROK, name="Grok Bot")
    _verifier, params = auth_params(created.json()["client_id"], GROK)
    assert 'id="consent-empty"' in owner_c.get("/oauth/authorize", params=params).text
    post(owner_c, "/grant", file_id="proj")
    assert 'id="consent-empty"' not in owner_c.get("/oauth/authorize", params=params).text


def test_how_a_pairing_began_is_markup_with_a_name_that_cannot_add_any() -> None:
    by = {"how": "dashboard", "at": NOW}
    assert str(started_text(by)).startswith("Started by you on the dashboard, <time")
    hostile = {"how": "assistant", "label": "<img src=x onerror=alert(1)>", "at": NOW}
    text = str(started_text(hostile))
    assert "<time" in text and "<img" not in text


def test_an_invite_shows_its_time_and_no_raw_html(owner_c) -> None:
    post(owner_c, "/bridge/invite")
    page = owner_c.get("/sharing?tab=people").text
    assert "Started by you on the dashboard" in page
    assert "&lt;time" not in page


def test_an_item_on_a_file_list_still_says_who_else_reaches_it(owner_c) -> None:
    post(owner_c, "/grant", file_id="proj")
    post(owner_c, "/roles/save", name="Planning", level="viewer", item="proj", new="1")
    page = owner_c.get("/files?tab=allowed").text
    cell = re.search(r"data-audience>(.*?)</td>", page, re.S).group(1)
    assert "Assistants without a file list, and" in cell and "Planning" in cell


def test_a_reconnect_message_speaks_to_its_reader() -> None:
    said = "X no longer accepts this connection. Ask your human to choose Connect X again."
    exc = PayloadToolError({"error": "twitter_reconnect", "message": said})
    assert for_owner(exc, "") == ("X no longer accepts this connection. Choose Connect X again.")

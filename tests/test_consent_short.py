"""The consent page asks only about extras that could do something today, and one it leaves
out is off, not on by its old default."""

import re

from botrbac_server.policy import FEATURES
from tests.dash import client, login
from tests.test_mcp_oauth import GROK, auth_params, connect, register


def _page(c) -> str:
    client_id = register(c, GROK).json()["client_id"]
    return c.get("/oauth/authorize", params=auth_params(client_id, GROK)[1]).text


def _boxes(page: str) -> set[str]:
    return set(re.findall(r'type="checkbox" name="feature_([a-z_]+)"', page))


def test_a_first_assistant_is_not_asked_about_what_is_not_there(p2_app) -> None:
    c = client(p2_app)
    assert login(c).status_code == 303
    page = _page(c)
    assert _boxes(page) <= {"alarms"}
    assert 'id="consent-more"' in page


def test_an_extra_the_page_left_out_is_off(p2_app) -> None:
    c = client(p2_app)
    assert login(c).status_code == 303
    page = _page(c)
    shown = re.search(r'name="features_shown" value="([^"]*)"', page)
    assert shown is not None
    connect(c, GROK, features_shown=shown.group(1))
    grant = p2_app.state.dashboard.mcp_oauth.list_grants("owner@example.com")[0]
    offered = set(shown.group(1).split(","))
    assert {"mailbox", "shared"} <= offered <= set(FEATURES)
    assert not any(grant.features[name] for name in offered)


def test_a_second_assistant_is_asked_about_working_with_the_first(p2_app) -> None:
    c = client(p2_app)
    assert login(c).status_code == 303
    connect(c, GROK)
    assert "mailbox" in _boxes(_page(c))

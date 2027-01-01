"""What the decision screens show before their buttons: labelled rows on a service's card,
and the optional switches on the consent page."""

from botrbac_server.connections import CONNECTIONS, GMAIL, twitter_connection
from tests.dash import client, login
from tests.test_mcp_oauth import GROK, auth_params, register


def test_every_card_says_what_the_provider_opens_and_what_assistants_get() -> None:
    cards = [*CONNECTIONS.values(), twitter_connection(True, False), twitter_connection(True, True)]
    for conn in cards:
        labels = [label for label, _ in conn.facts]
        assert labels[0].endswith("gives Bot RBAC"), conn.key
        assert "Your assistants get" in labels, conn.key
        assert all(text.endswith(".") for _, text in conn.facts), conn.key


def test_a_provider_that_opens_the_whole_account_says_so_in_its_first_row() -> None:
    # Microsoft, X, Gmail and Outlook cannot narrow their grant: Bot RBAC's list is the only limit.
    for key in ("onedrive", "twitter", "gmail", "outlook", "outlook_calendar"):
        assert "can’t limit" in CONNECTIONS[key].facts[0][1], key
    assert "Advanced" in GMAIL.warning and "hasn’t verified" in GMAIL.warning


def test_optional_switches_are_shown_and_start_unticked(p2_app) -> None:
    owner_c = client(p2_app)
    assert login(owner_c).status_code == 303
    client_id = register(owner_c, GROK).json()["client_id"]
    _verifier, params = auth_params(client_id, GROK)
    page = owner_c.get("/oauth/authorize", params=params).text
    assert "<details" not in page.split('name="decision" value="allow"')[0].split('name="role"')[1]
    switches = page.split('id="consent-features"', 1)[1].split("</fieldset>", 1)[0]
    assert 'type="checkbox"' in switches and " checked" not in switches
    assert "The connection ends after 30 days" in page


def test_a_request_says_who_gets_the_item_and_how_to_take_it_back() -> None:
    from pathlib import Path

    import botrbac_server

    page = (Path(botrbac_server.__file__).parent / "templates" / "request.html").read_text()
    block = page[
        page.index('id="approve-outcome"') : page.index("</dl>", page.index("approve-outcome"))
    ]
    assert "Every assistant you connected" in block and "file list" in block
    assert 'href="/files?tab=allowed"' in block

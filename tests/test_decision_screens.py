"""What the decision screens show before their buttons: labelled rows on a service's card,
and the optional switches on the consent page."""

from scoped_drive_mcp.connections import CONNECTIONS, GMAIL, twitter_connection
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
    # Microsoft, X and Gmail cannot narrow their grant, so Bot RBAC's list is the only limit.
    for key in ("onedrive", "twitter", "gmail"):
        assert "can't limit" in CONNECTIONS[key].facts[0][1], key
    assert "Advanced" in GMAIL.warning and "hasn’t verified" in GMAIL.warning


def test_optional_switches_start_closed_while_all_are_unticked(p2_app) -> None:
    owner_c = client(p2_app)
    assert login(owner_c).status_code == 303
    client_id = register(owner_c, GROK).json()["client_id"]
    _verifier, params = auth_params(client_id, GROK)
    page = owner_c.get("/oauth/authorize", params=params).text
    assert '<details class="disclosure-form consent-more" id="consent-more">' in page
    assert "The connection ends after 30 days" in page

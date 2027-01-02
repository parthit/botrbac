"""Taking an assistant's access away is the first thing on its card, not the last."""

from tests.dash import client, login
from tests.test_mcp_oauth import connect


def test_disconnect_comes_before_the_switches(p2_app) -> None:
    owner_c = client(p2_app)
    assert login(owner_c).status_code == 303
    connect(owner_c)
    card = owner_c.get("/connections").text.split('<article class="card" id="app-', 1)[1]
    card = card.split("</article>", 1)[0]
    assert card.count('action="/oauth/grants/revoke"') == 1
    assert card.index('action="/oauth/grants/revoke"') < card.index('name="role"')

"""The Vault from a computer: an agent behind `botrbac gateway` lists and reads the items
its owner chose that computer for, and nothing else (docs/vault.md)."""

import asyncio
import json

import pytest

from botrbac_cli import identity, policy, state
from botrbac_cli.api import Api
from botrbac_cli.gateway import Gateway
from botrbac_cli.main import main
from botrbac_cli.queue import AuditQueue
from botrbac_server.item_vault import terminal_reader
from tests import dash
from tests.conftest import BASE_URL, OWNER_EMAIL
from tests.terminal_helpers import bearer, connect_terminal, http_client, terminal_app
from tests.test_terminal_cli import botrbac_home, logged_in  # noqa: F401 - fixtures

SECRET = "sk_live_TERMINAL_SECRET_42"


def _add_item(browser, name="DEPLOY_KEY") -> str:
    r = browser.post(
        "/vault/add",
        data={"csrf": dash.csrf(browser), "name": name, "description": "For CI", "value": SECRET},
    )
    assert r.status_code == 303, r.text
    vault = browser.app.state.dashboard.item_vault
    from botrbac_server.auth import current_actor

    token = current_actor.set(OWNER_EMAIL)
    try:
        return next(i.id for i in vault.items() if i.name == name)
    finally:
        current_actor.reset(token)


def _choose(browser, item_id: str, *readers: str) -> None:
    r = browser.post(
        f"/vault/{item_id}/readers",
        data={"csrf": dash.csrf(browser), "who": "chosen", "reader": list(readers)},
    )
    assert r.status_code == 303, r.text


def _full_access(app, monkeypatch) -> str:
    """Give the logged-in computer the No limits role, and fetch it."""
    terminal_id = state.read_json("credentials.json")["terminal_id"]
    feature = app.state.dashboard.terminal
    assert feature.terminals.update(OWNER_EMAIL, terminal_id, role_id="full") is not None
    assert main(["sync"]) == 0
    return terminal_id


@pytest.mark.anyio
async def test_an_agent_on_a_computer_reads_what_the_computer_was_chosen_for(
    logged_in,  # noqa: F811
    monkeypatch,
) -> None:
    app, browser, _ = logged_in
    item_id = await asyncio.to_thread(_add_item, browser)
    api = Api(BASE_URL, client=http_client(app))
    queue = AuditQueue()
    gateway = Gateway(policy.Enforcer(), queue, agent="claude-code", api=api)

    # Look only, the role a new computer has, carries neither tool.
    assert [t.name for t in gateway.visible_tools()] == ["botrbac__ask_permission"]
    blocked = await gateway.call("botrbac__vault_read", {"item_id": item_id, "reason": "ci"})
    assert blocked.is_error and "Blocked by Bot RBAC" in blocked.content[0].text

    terminal_id = await asyncio.to_thread(_full_access, app, monkeypatch)
    gateway = Gateway(policy.Enforcer(), queue, agent="claude-code", api=api)
    assert [t.name for t in gateway.visible_tools()] == [
        "botrbac__vault_list",
        "botrbac__vault_read",
        "botrbac__ask_permission",
    ]
    # The role allows the tools; the item still does not name this computer.
    listed = await gateway.call("botrbac__vault_list", {})
    assert listed.structured_content["items"] == []
    waits = await gateway.call("botrbac__vault_read", {"item_id": item_id, "reason": "ci"})
    assert waits.is_error and waits.structured_content["error"] == "vault_item_unavailable"

    page = browser.get("/files?tab=vault").text
    assert "(computer)" in page
    _choose(browser, item_id, terminal_reader(terminal_id))
    assert "(computer)" in browser.get("/files?tab=vault").text.split("Readable only by", 1)[1][:80]

    listed = await gateway.call("botrbac__vault_list", {})
    assert [i["name"] for i in listed.structured_content["items"]] == ["DEPLOY_KEY"]
    assert SECRET not in json.dumps(listed.structured_content)
    got = await gateway.call("botrbac__vault_read", {"item_id": item_id, "reason": "deploy"})
    assert not got.is_error and got.structured_content["value"] == SECRET
    no_reason = await gateway.call("botrbac__vault_read", {"item_id": item_id, "reason": ""})
    assert no_reason.is_error and no_reason.structured_content["error"] == "invalid_input"

    # What is written down: who and why, never the value.
    rows = queue.pending()
    assert {r["tool"] for r in rows} == {"botrbac/vault_list", "botrbac/vault_read"}
    assert SECRET not in json.dumps(rows)
    page = browser.get("/files?tab=vault").text
    assert "claude-code on" in page and "deploy" in page and SECRET not in page
    activity = browser.get("/activity").text
    assert "read DEPLOY_KEY from your Vault" in activity and SECRET not in activity


def test_the_vault_answers_only_the_computers_own_key(world, memstore, oauth) -> None:
    app = terminal_app(world, memstore, oauth)
    browser = dash.client(app)
    dash.login(browser)
    issued = connect_terminal(browser, role_id="full")
    item_id = _add_item(browser)
    _choose(browser, item_id, terminal_reader(issued["terminal_id"]))
    body = json.dumps({"item_id": item_id, "reason": "copied token"}).encode()
    headers = {**bearer(issued), "content-type": "application/json"}

    # A computer with no signing key, or a request that is not signed: nothing.
    r = browser.post(identity.VAULT_READ_PATH, content=body, headers=headers)
    assert r.status_code == 401 and SECRET not in r.text
    r = browser.post(identity.VAULT_LIST_PATH, content=b"{}", headers=headers)
    assert r.status_code == 401
    # No token at all.
    assert browser.post(identity.VAULT_READ_PATH, content=body).status_code == 401


@pytest.mark.parametrize("role", ["none", "read-only"])
def test_the_role_holds_for_an_agent_that_goes_around_the_gateway(
    logged_in,  # noqa: F811
    monkeypatch,
    role,
) -> None:
    """An agent on the computer can sign a request itself. The website checks the role too,
    so "No tools" pauses the Vault for that computer whatever runs on it."""
    app, browser, _ = logged_in
    item_id = _add_item(browser)
    terminal_id = _full_access(app, monkeypatch)
    _choose(browser, item_id, terminal_reader(terminal_id))
    api = Api(BASE_URL, client=http_client(app))
    assert api.vault_read(item_id, "deploy")["value"] == SECRET
    feature = app.state.dashboard.terminal
    assert feature.terminals.update(OWNER_EMAIL, terminal_id, role_id=role) is not None
    assert api.vault_list()["items"] == []
    said = api.vault_read(item_id, "deploy")
    assert said["error"] == "vault_item_unavailable" and SECRET not in json.dumps(said)
    assert "role doesn’t allow the Vault" in browser.get("/files?tab=vault").text


@pytest.mark.parametrize("what", ["role", "disconnected"])
def test_a_computer_is_looked_up_again_before_a_value_leaves(
    logged_in,  # noqa: F811
    monkeypatch,
    what,
) -> None:
    app, browser, _ = logged_in
    item_id = _add_item(browser)
    terminal_id = _full_access(app, monkeypatch)
    _choose(browser, item_id, terminal_reader(terminal_id))
    feature, vault = app.state.dashboard.terminal, app.state.dashboard.item_vault
    opened = vault._open

    def slow(item):
        value = opened(item)
        if what == "role":
            feature.terminals.update(OWNER_EMAIL, terminal_id, role_id="none")
        else:
            feature.terminals.revoke(OWNER_EMAIL, terminal_id)
        return value

    monkeypatch.setattr(vault, "_open", slow)
    said = Api(BASE_URL, client=http_client(app)).vault_read(item_id, "deploy")
    assert SECRET not in json.dumps(said) and said["error"]

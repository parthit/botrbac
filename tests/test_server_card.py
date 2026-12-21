"""The Server Card and AI Catalog: what a directory reads without signing in (SEP-2127)."""

import json
import re
from pathlib import Path

from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS

import botrbac_cli
from scoped_drive_mcp.server import build_app
from scoped_drive_mcp.server_card import CARD_SCHEMA, CARD_TYPE, CATALOG_TYPE, server_card
from tests.conftest import BASE_URL, OWNER_EMAIL, make_settings
from tests.dash import client

REPO = Path(__file__).resolve().parents[1]
CARD = "/mcp/server-card"
CATALOG = "/.well-known/ai-catalog.json"


def test_the_card_says_who_this_is_and_where_to_connect(p2_app) -> None:
    r = client(p2_app).get(CARD, headers={"accept": CARD_TYPE})
    assert r.status_code == 200
    assert r.headers["content-type"] == CARD_TYPE
    card = r.json()
    assert card["$schema"] == CARD_SCHEMA
    assert re.fullmatch(r"[a-zA-Z0-9.-]+/[a-zA-Z0-9._-]+", card["name"])
    assert card["version"] == botrbac_cli.__version__
    assert 1 <= len(card["description"]) <= 100 and len(card["title"]) <= 100
    assert card["websiteUrl"] == BASE_URL
    assert card["icons"][0]["src"] == f"{BASE_URL}/icons/icon-512.png"
    assert card["remotes"] == [
        {
            "type": "streamable-http",
            "url": f"{BASE_URL}/mcp",
            "supportedProtocolVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
        }
    ]
    # Only the fields the schema names: no tools, and nothing about any account.
    assert set(card) == {
        "$schema",
        "name",
        "version",
        "description",
        "title",
        "websiteUrl",
        "repository",
        "icons",
        "remotes",
    }


def test_the_card_agrees_with_the_registry_entry() -> None:
    """server.json (the MCP Registry) and the card describe one server: change both."""
    entry = json.loads((REPO / "server.json").read_text())
    card = server_card("https://botrbac.com")
    for field in ("name", "title", "description", "version", "websiteUrl", "repository", "icons"):
        assert card[field] == entry[field], field
    assert [(r["type"], r["url"]) for r in card["remotes"]] == [
        (r["type"], r["url"]) for r in entry["remotes"]
    ]


def test_the_catalog_points_at_the_card(p2_app) -> None:
    r = client(p2_app).get(CATALOG)
    assert r.status_code == 200 and r.headers["content-type"] == CATALOG_TYPE
    host = BASE_URL.split("://", 1)[1].split(":")[0]
    assert r.json() == {
        "specVersion": "1.0",
        "entries": [
            {
                "identifier": f"urn:air:{host}:mcp:botrbac",
                "type": CARD_TYPE,
                "url": f"{BASE_URL}{CARD}",
            }
        ],
    }


def test_both_are_cacheable_and_readable_from_a_browser(p2_app) -> None:
    c = client(p2_app)
    for path in (CARD, CATALOG):
        r = c.get(path)
        assert r.headers["cache-control"] == "public, max-age=3600"
        assert r.headers["access-control-allow-origin"] == "*"
        assert r.headers["access-control-expose-headers"] == "ETag"
        etag = r.headers["etag"]
        again = c.get(path, headers={"if-none-match": etag})
        assert again.status_code == 304 and again.content == b""
        assert c.get(path, headers={"if-none-match": '"other"'}).status_code == 200
        preflight = c.options(path)
        assert preflight.status_code == 204
        assert preflight.headers["access-control-allow-headers"] == "Content-Type, If-None-Match"


def test_reading_the_card_opens_nothing_else(p2_app) -> None:
    """The card is public; the endpoint beside it still refuses a caller with no key."""
    c = client(p2_app)
    assert c.get(CARD).status_code == 200
    assert c.post("/mcp", json={}).status_code == 401
    assert c.get("/mcp").status_code == 401
    assert c.post(CARD, json={}).status_code == 405
    assert c.get("/mcp/server-card/x").status_code in (401, 404)
    assert "set-cookie" not in c.get(CARD).headers


def test_a_copy_with_no_address_serves_no_card(world, memstore, oauth) -> None:
    settings = make_settings(root_folder_id=None, allowlist_cache_ttl=0, app_base_url=None)
    app = build_app(settings, world.as_user(OWNER_EMAIL), store=memstore, oauth=oauth)
    c = client(app)
    assert c.get(CATALOG).status_code != 200
    assert c.get(CARD).status_code != 200

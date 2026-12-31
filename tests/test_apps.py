"""The page for chat apps (apps.py): who is told of it, who may read it, and that it holds
nobody's data and may load nothing."""

import base64
import hashlib
import json
import re
from pathlib import Path

import pytest

from botrbac_server.apps import SHOWN_BY, WORK, page
from tests.conftest import TOKENS
from tests.dash import client, login
from tests.test_mcp_oauth import DONE, bearer, connect
from tests.test_tasks_and_time_tools import ALL, ticked

KEY = "io.modelcontextprotocol/"
MIME = "text/html;profile=mcp-app"
UI = {"extensions": {f"{KEY}ui": {"mimeTypes": [MIME]}}}


@pytest.fixture
def c(p2_app):
    browser = client(p2_app)
    login(browser)
    return browser


@pytest.fixture
def token(c) -> str:
    return connect(c, name="Grok", **ticked(*ALL))[1]["access_token"]


def ask(c, token: str, method: str, able: dict | None = None, **params) -> dict:
    """One request on the 2026-07-28 protocol, from a client that is `able` to do this."""
    about = {
        f"{KEY}protocolVersion": "2026-07-28",
        f"{KEY}clientCapabilities": able or {},
        f"{KEY}clientInfo": {"name": "t", "version": "0"},
    }
    headers = {**bearer(token), "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": method}
    if "uri" in params:
        headers["Mcp-Name"] = params["uri"]
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": about}}
    return c.post("/mcp", json=body, headers=headers).json()


def old(c, token: str, method: str, **params) -> dict:
    headers = {**bearer(token), "MCP-Protocol-Version": "2025-11-25"}
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return c.post("/mcp", json=body, headers=headers).json()


def test_only_a_client_that_can_show_it_is_told(c, token) -> None:
    plain = ask(c, token, "tools/list")["result"]["tools"]
    shown = ask(c, token, "tools/list", UI)["result"]["tools"]
    assert "ui://" not in str(plain)
    assert old(c, token, "tools/list")["result"]["tools"] == plain
    [one] = [t for t in shown if t["name"] == "find_tasks"]
    assert one.pop("_meta") == {"ui": {"resourceUri": WORK}}
    assert shown == plain  # and that is all that differs
    assert ask(c, token, "tools/list")["result"]["tools"] == plain  # nothing stuck
    other = {"extensions": {f"{KEY}ui": {"mimeTypes": ["text/html"]}}}
    assert ask(c, token, "tools/list", other)["result"]["tools"] == plain
    assert ask(c, token, "resources/list")["result"]["resources"] == []
    assert old(c, token, "resources/list")["result"]["resources"] == []
    [listed] = ask(c, token, "resources/list", UI)["result"]["resources"]
    assert listed["uri"] == WORK and listed["mimeType"] == MIME


def test_the_page_may_load_nothing(c, token) -> None:
    [read] = ask(c, token, "resources/read", UI, uri=WORK)["result"]["contents"]
    assert read["mimeType"] == MIME
    nothing = ("connectDomains", "resourceDomains", "frameDomains", "baseUriDomains")
    assert read["_meta"]["ui"]["csp"] == {one: [] for one in nothing}
    text = read["text"]
    policy = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', text)
    assert policy and "default-src 'none'" in policy[1]
    assert "unsafe" not in policy[1] and "http" not in policy[1]
    for tag in ("script", "style"):
        [part] = re.findall(rf"<{tag}>(.*?)</{tag}>", text, re.DOTALL)
        digest = base64.b64encode(hashlib.sha256(part.encode()).digest()).decode()
        assert f"{tag}-src 'sha256-{digest}'" in policy[1]
    # Before anything the policy is about.
    assert text.index("Content-Security-Policy") < text.index("<style>")
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacent", "document.write", "eval(", "fetch("):
        assert unsafe not in text


def test_nobody_reads_it_without_the_tool(c, token) -> None:
    assert text_of(c, token) == page("work.html")
    without = connect(c, DONE, name="Other")[1]["access_token"]
    for who in (without, TOKENS["viewer"]):
        assert "ui://" not in str(ask(c, who, "tools/list", UI))
        assert ask(c, who, "resources/list", UI)["result"]["resources"] == []
        refused = ask(c, who, "resources/read", UI, uri=WORK)
        nothing = ask(c, who, "resources/read", UI, uri="ui://bot-rbac/nothing.html")
        assert refused["error"]["code"] == nothing["error"]["code"]
        assert refused["error"]["message"] == f"Unknown resource: {WORK}"
    assert set(SHOWN_BY.values()) == {WORK}


def test_handoffs_have_the_page_once_the_person_uses_them(c) -> None:
    """From a client that can show it, and only in the answers that already hold the data."""
    on = {"features_shown": "handoffs,handoffs_send", "feature_handoffs": "on"}
    writes = connect(c, name="Grok", **on, feature_handoffs_send="on")[1]["access_token"]
    shown = ask(c, writes, "tools/list", UI)["result"]["tools"]
    named = {t["name"] for t in shown if "ui://" in str(t)}
    assert named == {"list_handoffs", "get_handoff"}
    assert text_of(c, writes) == page("work.html")
    assert "ui://" not in str(ask(c, writes, "tools/list")["result"]["tools"])


def text_of(c, token: str) -> str:
    return ask(c, token, "resources/read", UI, uri=WORK)["result"]["contents"][0]["text"]


def test_the_page_is_in_what_is_deployed() -> None:
    """vercel.json names the folders whose files, beside the code, go with the function."""
    root = Path(__file__).parent.parent
    found = json.loads((root / "vercel.json").read_text())["functions"]["api/index.py"]
    folders = found["includeFiles"].removeprefix("src/botrbac_server/").removesuffix("/**")
    assert folders.strip("{}").split(",") == ["templates", "chat_app"]
    assert (root / "src/botrbac_server/chat_app/work.html").is_file()

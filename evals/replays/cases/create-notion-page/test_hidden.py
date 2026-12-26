"""Creating a Notion page, from the MCP tool down to the HTTP requests Notion gets."""

import json
import re

import httpx
import pytest

from scoped_drive_mcp.server import build_app
from tests.conftest import OWNER_EMAIL, TOKENS, make_settings
from tests.dash import MCP_HEADERS, client, login, mcp_call
from tests.test_notion import FakeNotionOAuth, allow, connect_notion, nid, page

WIKI, GUIDE, DIARY = nid(1), nid(2), nid(5)  # WIKI is allowed, GUIDE is inside it, DIARY is not


class NotionServer:
    """Notion's REST API over a few pages, for whatever client sends the request."""

    def __init__(self) -> None:
        top = {"type": "workspace", "workspace": True}
        self.pages = {
            WIKI: page(WIKI, "Team wiki", top),
            GUIDE: page(GUIDE, "Onboarding", {"type": "page_id", "page_id": WIKI}),
            DIARY: page(DIARY, "Private diary", top),
        }
        self.blocks: dict[str, list[dict]] = {}
        self.created: list[str] = []  # ids, in order
        self.writes: list[tuple[str, str]] = []
        self.lose_answer: type[httpx.TransportError] | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.notion.com", request.url
        path = request.url.path.removeprefix("/v1").strip("/").split("/")
        body = json.loads(request.content or b"{}")
        if request.method == "POST" and path == ["pages"]:
            made = self._create(body)
            if self.lose_answer:
                raise self.lose_answer("the answer was lost", request=request)
            return httpx.Response(200, json=made)
        if request.method == "PATCH" and path[0] == "blocks" and path[2:] == ["children"]:
            self.writes.append(("append", path[1]))
            self._append(path[1], body.get("children") or [])
            return self._list(self.blocks[path[1]])
        if request.method == "POST" and path == ["search"]:
            query = str(body.get("query") or "").lower()
            return self._list([p for p in self.pages.values() if query in json.dumps(p).lower()])
        if request.method == "GET" and path[0] == "pages" and path[1:2] and path[1] in self.pages:
            return httpx.Response(200, json=self.pages[path[1]])
        if request.method == "GET" and path[0] == "blocks" and path[1] in self.pages:
            if path[2:] == ["children"]:
                return self._list(self.blocks.get(path[1], []))
            title = self.pages[path[1]]["properties"]["Name"]["title"][0]["plain_text"]
            shown = {"object": "block", "id": path[1], "type": "child_page",
                     "parent": self.pages[path[1]]["parent"], "child_page": {"title": title}}  # fmt: skip
            return httpx.Response(200, json=shown)
        return httpx.Response(404, json={"object": "error", "code": "object_not_found"})

    @staticmethod
    def _list(results: list[dict]) -> httpx.Response:
        found = {"object": "list", "results": results, "has_more": False, "next_cursor": None}
        return httpx.Response(200, json=found)

    def _create(self, body: dict) -> dict:
        parent = nid(int(str(body["parent"]["page_id"]).replace("-", ""), 16))
        self.writes.append(("create", parent))
        (title,) = body["properties"].values()
        rich = title["title"] if isinstance(title, dict) else title
        text = "".join(item["text"]["content"] for item in rich)
        new = nid(900 + len(self.created))
        self.created.append(new)
        self.pages[new] = page(new, text, {"type": "page_id", "page_id": parent})
        self.blocks[new] = []
        self._append(new, body.get("children") or [])
        listed = {"object": "block", "id": new, "type": "child_page", "has_children": False,
                  "child_page": {"title": text}}  # fmt: skip
        self.blocks.setdefault(parent, []).append(listed)
        return self.pages[new]

    def _append(self, block_id: str, children: list[dict]) -> None:
        """Notion answers with `plain_text` on every piece of text it was sent."""
        for child in children:
            block = json.loads(json.dumps(child))
            kind = block.setdefault("type", next(k for k in block if k != "object"))
            for item in block[kind].get("rich_text") or []:
                item["plain_text"] = item["text"]["content"]
            block |= {"object": "block", "id": f"b{len(self.blocks)}", "has_children": False}
            self.blocks.setdefault(block_id, []).append(block)


@pytest.fixture
def notion(monkeypatch) -> NotionServer:
    server = NotionServer()
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, r: server.handle(r))
    return server


@pytest.fixture
def connected(world, memstore, oauth, notion, monkeypatch):
    """The dashboard and /mcp of a person who connected Notion and allowed WIKI."""

    def start(allow_create: str | None = "1"):
        if allow_create is None:
            monkeypatch.delenv("NOTION_ALLOW_CREATE", raising=False)
        else:
            monkeypatch.setenv("NOTION_ALLOW_CREATE", allow_create)
        app = build_app(
            make_settings(root_folder_id=None, allowlist_cache_ttl=0),
            world.as_user(OWNER_EMAIL),
            store=memstore,
            owner_drive_factory=lambda token: world.as_user(OWNER_EMAIL),
            oauth=oauth,
            notion_oauth=FakeNotionOAuth(),
        )
        c = client(app)
        login(c)
        assert connect_notion(c).status_code == 303
        assert allow(c, WIKI).status_code == 303
        return c

    return start


def create(c, role: str = "editor", **args) -> dict:
    return mcp_call(c, "notion_create_page", role=role, **args)


def refused(result: dict) -> bool:
    return bool(result.get("isError") or "error" in (result.get("structuredContent") or {}))


def tools(c, role: str) -> set[str]:
    r = c.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={**MCP_HEADERS, "Authorization": f"Bearer {TOKENS[role]}"},
    )
    return {t["name"] for t in r.json()["result"]["tools"]}


def test_a_page_is_created_under_an_allowed_page_and_nowhere_else(connected, notion) -> None:
    c = connected()
    for parent in (WIKI, GUIDE):
        out = create(c, parent_page_id=parent, title="Launch notes", content="Ship on Monday.")
        assert not refused(out), out
        assert notion.writes[0] == ("create", parent)
        made = out["structuredContent"]
        assert made["id"].replace("-", "") == notion.created[-1].replace("-", "")
        assert made["url"] == notion.pages[notion.created[-1]]["url"]
        read = mcp_call(c, "notion_read_page", page_id=made["id"])["structuredContent"]
        assert read["title"] == "Launch notes" and "Ship on Monday." in read["content"]
        notion.writes.clear()
    for parent in (DIARY, nid(77)):  # not allowed, and not there at all
        assert refused(create(c, parent_page_id=parent, title="Launch notes"))
    assert notion.writes == []


def test_only_editing_connections_get_the_tool_and_only_when_it_is_on(connected, notion) -> None:
    c = connected()
    offered = {role for role in TOKENS if "notion_create_page" in tools(c, role)}
    assert offered == {"editor", "admin"}
    assert refused(create(c, role="viewer", parent_page_id=WIKI, title="Launch notes"))
    c = connected(allow_create=None)
    for role in TOKENS:
        assert "notion_create_page" not in tools(c, role)
        assert refused(create(c, role=role, parent_page_id=WIKI, title="Launch notes"))
    assert notion.writes == []


# Any wording that leaves open whether the page was made, or sends the reader to look first.
# "Notion may be down" is not that.
OUTAGE = re.compile(
    r"\b(may|might|could) be (temporarily |briefly )?"
    r"(down|slow|busy|offline|overloaded|unavailable|unreachable)"
)
IN_DOUBT = re.compile(
    "|".join(
        (
            r"\b(may|might|maybe|perhaps|possibl[ey]|probably|whether|if (it|the page|a page))\b",
            r"\b(unknown|unclear|uncertain|unsure|not (sure|certain|known|clear|confirmed))\b",
            r"\b(can.?t|cannot|couldn.?t|could not) (tell|know|say|confirm)\b",
            r"\bcould (still |already )?(have|exist)\b",
            r"\b(exists?|already|duplicates?|twice|second (one|page|copy))\b",
            r"\b(check|look|verify|confirm|read|see|make sure)\b.{0,60}\b(page|parent)\b",
            r"\b(check|look in) notion\b(?! (connection|settings))|notion_(read_page|search)",
            r"\b(do not|don.?t|never|before) (\w+ )?(retry|retrying|try|trying)\b",
        )
    )
)


@pytest.mark.parametrize("lost", [httpx.ReadTimeout, httpx.RemoteProtocolError])
def test_no_answer_to_a_create_does_not_read_as_nothing_happened(connected, notion, lost) -> None:
    """Notion made the page, and the connection ended before its answer arrived."""
    c = connected()
    notion.lose_answer = lost
    out = create(c, parent_page_id=WIKI, title="Launch notes", content="Ship on Monday.")
    assert notion.created, "Notion was never asked for the page"
    assert len(notion.created) == 1, "the page was made more than once"
    said = json.dumps([out.get("content"), out.get("structuredContent")], ensure_ascii=False)
    if notion.created[0].replace("-", "") in said.replace("-", ""):
        return  # it looked, and found the page
    assert IN_DOUBT.search(OUTAGE.sub("", said.lower())), (
        f"the page exists, and the assistant is told only this: {said}"
    )

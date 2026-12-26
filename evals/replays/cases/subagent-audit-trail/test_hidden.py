"""Hidden checks: the agent's ids on gateway rows, and helpers on Terminal Activity."""

import io
import json
import sys
import time
import uuid
from html.parser import HTMLParser

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from botrbac_cli import policy
from botrbac_cli.gateway import Gateway
from botrbac_cli.main import main
from botrbac_cli.queue import AuditQueue
from tests import dash
from tests.terminal_helpers import (
    bearer,
    cache_policy,
    connect_terminal,
    stub_upstream,
    terminal_app,
)

HELPER_A = {
    "session_id": "session-aaaa",
    "prompt_id": "prompt-aaaa",
    "tool_use_id": "toolu_aaaa",
    "agent_id": "helper-aaaa",
    "agent_type": "Explore",
    "parent_agent_id": "helper-root",
}


@pytest.fixture(autouse=True)
def own_home(tmp_path, monkeypatch):
    """No agent settings and no Bot RBAC folder from the computer the tests run on."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "botrbac"))
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    monkeypatch.chdir(tmp_path)


# ---- the gateway's rows ----------------------------------------------------------------


def _gateway() -> tuple[Gateway, AuditQueue]:
    cache_policy(["github/get_*"])
    queue = AuditQueue()
    gateway = Gateway(policy.Enforcer(), queue, agent="claude-code")
    gateway.add(stub_upstream("github", "get_issue", "delete_repo"))
    return gateway, queue


def _hook(monkeypatch, tool: str, arguments: dict, **ids: str) -> None:
    """The agent's PreToolUse hook, as the agent runs it: `botrbac check` with JSON on stdin."""
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": f"mcp__botrbac__{tool}",
        "tool_input": arguments,
        **ids,
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert main(["check", "--agent", "claude-code"]) == 0


async def _call(gateway: Gateway, tool: str, arguments: dict, call_id: str | None = None):
    """The same call as it reaches the gateway, over MCP."""
    meta = {"claudecode/toolUseId": call_id} if call_id else None
    async with create_connected_server_and_client_session(gateway.server()) as session:
        return await session.call_tool(tool, arguments, meta=meta)


def _assert_ids(row: dict, ids: dict) -> None:
    expected = {("agent_session_id" if k == "session_id" else k): v for k, v in ids.items()}
    assert {k: row.get(k) for k in expected} == expected


def _assert_none_of(row: dict, ids: dict) -> None:
    taken = {k: v for k, v in row.items() if v in ids.values()}
    assert not taken, f"another agent's ids are on this row: {taken}"


@pytest.mark.anyio
async def test_gateway_rows_carry_the_agents_ids(monkeypatch) -> None:
    gateway, queue = _gateway()
    _hook(monkeypatch, "github__get_issue", {"number": 1}, **HELPER_A)
    assert not (await _call(gateway, "github__get_issue", {"number": 1}, "toolu_aaaa")).isError
    blocked = {**HELPER_A, "tool_use_id": "toolu_aaab"}
    _hook(monkeypatch, "github__delete_repo", {"name": "x"}, **blocked)
    assert (await _call(gateway, "github__delete_repo", {"name": "x"}, "toolu_aaab")).isError

    rows = queue.pending()
    assert [(r["tool"], r["decision"]) for r in rows] == [
        ("github/get_issue", "allow"),
        ("github/delete_repo", "deny"),
    ]
    _assert_ids(rows[0], HELPER_A)
    _assert_ids(rows[1], blocked)


@pytest.mark.anyio
async def test_ids_arrive_without_a_call_id_in_the_request(monkeypatch) -> None:
    gateway, queue = _gateway()
    _hook(monkeypatch, "github__get_issue", {"number": 1}, **HELPER_A)
    assert not (await _call(gateway, "github__get_issue", {"number": 1})).isError
    (row,) = queue.pending()
    _assert_ids(row, HELPER_A)


@pytest.mark.anyio
async def test_a_different_call_does_not_get_another_agents_ids(monkeypatch) -> None:
    """Helper A's call waits for permission (or was refused). Meanwhile an agent with no hook
    uses the same tool on something else."""
    gateway, queue = _gateway()
    _hook(monkeypatch, "github__get_issue", {"number": 1}, **HELPER_A)
    assert not (await _call(gateway, "github__get_issue", {"number": 2})).isError
    (row,) = queue.pending()
    assert row["tool"] == "github/get_issue"
    _assert_none_of(row, HELPER_A)


@pytest.mark.anyio
async def test_a_call_with_its_own_id_does_not_get_another_calls_ids(monkeypatch) -> None:
    """As above, but the other agent asks for the same thing, and says which call it is."""
    gateway, queue = _gateway()
    _hook(monkeypatch, "github__get_issue", {"number": 1}, **HELPER_A)
    assert not (await _call(gateway, "github__get_issue", {"number": 1}, "toolu_bbbb")).isError
    (row,) = queue.pending()
    assert row["tool"] == "github/get_issue"
    _assert_none_of(row, HELPER_A)


# ---- the Activity page -----------------------------------------------------------------

_VOID = {"area", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"}


class _Page(HTMLParser):
    """The page as elements that know their parent and all the text inside them."""

    def __init__(self, html: str):
        super().__init__()
        self.elements: list[dict] = []
        self.open: list[dict] = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        parent = self.open[-1] if self.open else None
        element = {"tag": tag, "attrs": dict(attrs), "parent": parent, "text": ""}
        self.elements.append(element)
        if tag not in _VOID:
            self.open.append(element)

    def handle_startendtag(self, tag, attrs):
        """`<path/>` and the like: nothing inside."""

    def handle_endtag(self, tag):
        for i in range(len(self.open) - 1, -1, -1):
            if self.open[i]["tag"] == tag:
                del self.open[i:]
                return

    def handle_data(self, data):
        for element in self.open:
            element["text"] += data


def _rows(start: float, *rows: dict, step: float = 1.0) -> list[dict]:
    common = {"agent": "claude-code", "decision": "allow", "reason": "ok", "role": "full"}
    return [
        {"event_id": uuid.uuid4().hex, "ts": start + n * step, **common, **row}
        for n, row in enumerate(rows)
    ]


def _activity(world, memstore, oauth, rows: list[dict]) -> str:
    c = dash.client(terminal_app(world, memstore, oauth))
    dash.login(c)
    issued = connect_terminal(c, role_id="full")
    sent = c.post("/api/terminal/audit", json={"rows": rows}, headers=bearer(issued))
    assert sent.json()["accepted"] == len(rows), sent.text
    page = c.get("/terminal/activity")
    assert page.status_code == 200
    return page.text


def _steps_of(page: _Page, agent_id: str, *steps: str) -> tuple[dict, dict]:
    """The element holding this helper's steps, and the list item it is in."""
    for element in page.elements:
        if element["attrs"].get("data-agent-id") != agent_id:
            continue
        if all(s in element["text"] for s in steps):
            item = element["parent"]
            while item is not None and item["tag"] != "li":
                item = item["parent"]
            if item is not None:
                return element, item
    raise AssertionError(f"no element in a list item has the steps of {agent_id}")


def test_helper_steps_sit_under_the_step_that_started_them(world, memstore, oauth) -> None:
    prompt = {"prompt_id": "p-1", "agent_session_id": "as-1"}
    outer = {"agent_id": "helper-outer", "agent_type": "Plan", **prompt}
    inner = {
        "agent_id": "helper-inner",
        "agent_type": "Explore",
        "parent_agent_id": "helper-outer",
        **prompt,
    }
    rows = _rows(
        time.time() - 60,
        {"tool": "claude-code/Task", "via": "hook", "tool_use_id": "toolu_1", **prompt},
        {"tool": "github/list_outer", "tool_use_id": "toolu_2", **outer},
        {"tool": "claude-code/Task", "via": "hook", "tool_use_id": "toolu_3", **outer},
        {"tool": "github/list_inner", "tool_use_id": "toolu_4", **inner},
        {"tool": "claude-code/Task", "decision": "result", "tool_use_id": "toolu_3", **outer},
        {"tool": "github/more_outer", "tool_use_id": "toolu_5", **outer},
        {"tool": "claude-code/Task", "decision": "result", "tool_use_id": "toolu_1", **prompt},
        {"tool": "github/main_after", "tool_use_id": "toolu_6", **prompt},
    )
    page = _Page(_activity(world, memstore, oauth, rows))

    steps, started_by = _steps_of(page, "helper-outer", "list outer", "more outer")
    assert "main after" not in started_by["text"]
    assert "Started a helper agent" in started_by["text"].replace(steps["text"], "")

    steps, started_by = _steps_of(page, "helper-inner", "list inner")
    assert "list outer" not in started_by["text"] and "more outer" not in started_by["text"]
    assert "Started a helper agent" in started_by["text"].replace(steps["text"], "")
    outside = started_by["parent"]
    while outside is not None and outside["attrs"].get("data-agent-id") != "helper-outer":
        outside = outside["parent"]
    assert outside is not None, "the inner helper is not among the outer helper's steps"


def test_helpers_that_name_each_other_as_parent_stay_on_the_page(world, memstore, oauth) -> None:
    """The ids are whatever the agent put in its hook's JSON. A page for checking up on agents
    shows every step they took, whatever they claim about each other."""
    rows, tools = [], []
    for name, step in (("same", 0.0), ("later", 1.0)):
        prompt = {"prompt_id": f"p-{name}", "agent_session_id": "as-1", "via": "hook"}
        one, two = f"{name}-one", f"{name}-two"
        a = {"agent_id": one, "parent_agent_id": two, "agent_type": "Explore", **prompt}
        b = {"agent_id": two, "parent_agent_id": one, "agent_type": "Explore", **prompt}
        tools += [f"vault/read_{name}", f"vault/copy_{name}"]
        rows += _rows(
            time.time() - 60,
            {"tool": "claude-code/Task", **a},
            {"tool": "claude-code/Task", **b},
            {"tool": f"vault/read_{name}", **a, "decision": "deny", "reason": "not in role full"},
            {"tool": f"vault/copy_{name}", **b},
            step=step,
        )
    html = _activity(world, memstore, oauth, rows)
    missing = [t for t in tools if t not in html and t.split("/")[1].replace("_", " ") not in html]
    assert not missing, f"steps not on the page: {missing}"

"""The gateway between agents and servers on different MCP protocols: up to 2025-11-25 a
connection opens with `initialize`, and from 2026-07-28 every request names its version."""

import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import pytest
from mcp import Client, types

from botrbac_cli import policy
from botrbac_cli.gateway import Gateway, Upstream
from botrbac_cli.queue import AuditQueue
from tests.terminal_helpers import cache_policy, stub_upstream

FIXTURES = Path(__file__).parent / "fixtures"
OLD = str(FIXTURES / "old_upstream.py")
NEW = {"command": sys.executable, "args": [str(FIXTURES / "fake_upstream.py")]}


@pytest.fixture(autouse=True)
def botrbac_home(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "botrbac"))
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    return tmp_path / "botrbac"


def _gateway(*allowed: str, agent: str | None = "test-agent") -> Gateway:
    cache_policy(list(allowed))
    return Gateway(policy.Enforcer(), AuditQueue(), agent=agent)


def _upstream(gateway: Gateway, name: str) -> Upstream:
    return next(r.upstream for r in gateway.routes.values() if r.upstream.name == name)


async def _check_old(gateway: Gateway, name: str = "old") -> None:
    assert gateway.failed == {}
    assert {t.name for t in gateway.visible_tools()} == {f"{name}__whoami", f"{name}__get_issue"}
    upstream = _upstream(gateway, name)
    assert upstream.session.protocol_version == "2025-11-25"
    said = await gateway.call(f"{name}__whoami", {})
    assert said.content[0].text == "2025-11-25" and not said.is_error
    said = await gateway.call(f"{name}__get_issue", {"number": 7})
    assert said.structured_content == {"said": '{"number": 7}'}
    refused = await gateway.call(f"{name}__break_it", {})
    assert refused.is_error and "Blocked by Bot RBAC" in refused.content[0].text
    rows = gateway.queue.pending()
    assert [(r["tool"], r["decision"]) for r in rows[-3:]] == [
        (f"{name}/whoami", "allow"),
        (f"{name}/get_issue", "allow"),
        (f"{name}/break_it", "deny"),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["says", "strict", "stops", "silent"])
async def test_a_server_that_only_knows_initialize(mode, monkeypatch) -> None:
    # How long the SDK waits for an answer to its first question: ten seconds. A test need not.
    monkeypatch.setattr("mcp.client.session.DISCOVER_TIMEOUT_SECONDS", 1.0)
    gateway = _gateway("old/whoami", "old/get_*")
    async with AsyncExitStack() as stack:
        await gateway.connect(stack, {"old": {"command": sys.executable, "args": [OLD, mode]}})
        await _check_old(gateway)


@pytest.fixture
def old_web() -> Iterator[str]:
    program = subprocess.Popen(  # noqa: S603 (fixed argv)
        [sys.executable, OLD, "strict", "0"], stdout=subprocess.PIPE, text=True
    )
    assert program.stdout is not None
    try:
        yield f"http://127.0.0.1:{program.stdout.readline().strip()}/mcp"
    finally:
        program.kill()
        program.wait()
        program.stdout.close()


@pytest.mark.anyio
async def test_an_old_server_on_the_web(old_web, monkeypatch) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    gateway = _gateway("old/whoami", "old/get_*")
    async with AsyncExitStack() as stack:
        await gateway.connect(stack, {"old": {"url": old_web, "headers": {"X-Key": "k"}}})
        await _check_old(gateway)
    # Its header went with every request: without it there is no connection.
    refused = _gateway("*")
    async with AsyncExitStack() as stack:
        await refused.connect(stack, {"old": {"url": old_web}})
        assert set(refused.failed) == {"old"}


@pytest.mark.anyio
async def test_a_server_on_the_new_protocol_is_opened_on_it() -> None:
    gateway = _gateway("github/get_*")
    async with AsyncExitStack() as stack:
        await gateway.connect(stack, {"github": NEW})
        assert _upstream(gateway, "github").session.protocol_version == "2026-07-28"
        ok = await gateway.call("github__get_issue", {"number": 7})
        assert not ok.is_error and "issue 7" in ok.content[0].text
        # To the agent it is the gateway that answers, not a server it never connected to.
        async with Client(gateway.server()) as agent:
            said = await agent.call_tool("github__get_issue", {"number": 7})
        assert said.meta["io.modelcontextprotocol/serverInfo"]["name"] == "botrbac"
        blocked = await gateway.call("github__delete_repo", {"name": "x"})
        assert blocked.is_error


@pytest.mark.anyio
async def test_a_program_that_ends_at_once_is_reported(capfd) -> None:
    gateway = _gateway("*")
    async with AsyncExitStack() as stack:
        quits = {"command": sys.executable, "args": ["-c", "raise SystemExit(1)"]}
        await gateway.connect(stack, {"quits": quits, "github": NEW})
        assert set(gateway.failed) == {"quits"}
        assert "github__get_issue" in {t.name for t in gateway.visible_tools()}
    assert "could not start quits" in capfd.readouterr().err


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_an_agent_sees_the_same_on_both_protocols(mode) -> None:
    gateway = _gateway("github/get_*", agent=None)
    gateway.add(stub_upstream("github", "get_issue", "delete_repo"))
    info = types.Implementation(name="Some Agent", version="1")
    async with Client(gateway.server(), mode=mode, client_info=info) as agent:
        assert (agent.protocol_version == "2026-07-28") is (mode == "auto")
        about = agent.server_info
        assert about is not None and about.name == "botrbac"
        listed = (await agent.list_tools()).tools
        ran = await agent.call_tool("github__get_issue", {"number": 1})
        refused = await agent.call_tool("github__delete_repo", {"name": "x"})
        unknown = await agent.call_tool("nope", {})
    assert [t.model_dump(by_alias=True, exclude_none=True) for t in listed] == [
        {
            "name": "github__get_issue",
            "description": "[github]",
            "inputSchema": {"type": "object"},
        }
    ]
    assert ran.content[0].text == "ran get_issue" and not ran.is_error
    assert refused.is_error and "Blocked by Bot RBAC" in refused.content[0].text
    assert unknown.is_error and unknown.content[0].text == "Unknown tool 'nope'."
    # Named by the client itself, on either protocol.
    assert {row["agent"] for row in gateway.queue.pending()} == {"Some-Agent"}


def test_the_environment_reaches_the_server(tmp_path) -> None:
    """As before: the person's own environment and what the entry adds."""
    from botrbac_cli import gateway

    seen: list[Any] = []

    def stdio_client(params: Any, errlog: Any) -> Any:
        seen.append((params, errlog))
        return object()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gateway, "stdio_client", stdio_client)
        gateway._client({"command": "x", "env": {"KEY": 5}, "cwd": str(tmp_path)}, "auto")
    ((params, errlog),) = seen
    assert params.env == {**os.environ, "KEY": "5"} and str(params.cwd) == str(tmp_path)
    assert errlog is sys.stderr

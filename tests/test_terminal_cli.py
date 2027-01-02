"""The botrbac CLI: login, the policy cache, the gateway, the audit queue and sync."""

import asyncio
import json
import os
import sys
import threading
import time
from contextlib import AsyncExitStack
from pathlib import Path

import httpx
import pytest
from mcp import Client, types
from mcp.client.stdio import StdioServerParameters, stdio_client

from botrbac_cli import policy, state
from botrbac_cli.api import Api, ApiError, NotLoggedIn
from botrbac_cli.check import check
from botrbac_cli.gateway import Gateway
from botrbac_cli.main import build_parser, main
from botrbac_cli.queue import AuditQueue
from botrbac_cli.sync import sync
from tests import dash
from tests.conftest import BASE_URL, OWNER_EMAIL
from tests.terminal_helpers import (
    FakeApi,
    StubSession,
    cache_policy,
    cli_api,
    http_client,
    log_in_offline,
    stub_upstream,
    terminal_app,
)

FAKE = str(Path(__file__).parent / "fixtures" / "fake_upstream.py")
UPSTREAM = {"github": {"command": sys.executable, "args": [FAKE]}}
# How an agent opens: with `initialize`, or with the 2026-07-28 protocol.
BOTH_ERAS = ("legacy", "auto")


@pytest.fixture(autouse=True)
def botrbac_home(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "botrbac"))
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    return tmp_path / "botrbac"


def _queue(*tools: str) -> AuditQueue:
    queue = AuditQueue()
    for tool in tools:
        queue.add(decision="allow", tool=tool)
    return queue


def _hook(tool: str) -> str:
    return json.dumps({"tool_name": tool, "tool_input": {}})


# ---- the whole journey ---------------------------------------------------------------


@pytest.fixture
def logged_in(world, memstore, oauth, monkeypatch, capsys):
    """Runs `botrbac login` against the app; the person approves the code on the website
    (as Look only) while the command waits. Returns (app, browser, online switch)."""
    from botrbac_cli import main as cli

    app = terminal_app(world, memstore, oauth)
    browser = dash.client(app)
    dash.login(browser)
    online = {"on": True}
    client = http_client(app, online)
    monkeypatch.setattr(cli, "Api", lambda server=None: Api(server, client=client))
    sleeps = []
    me, real_sleep = threading.get_ident(), time.sleep

    def approve_on_second_wait(_seconds):
        # cli.time is time itself, so a thread another test left behind sleeps here too.
        if threading.get_ident() != me:
            real_sleep(_seconds)
            return
        sleeps.append(_seconds)
        if len(sleeps) == 2:  # the first poll saw "pending"; now the person approves
            code = capsys.readouterr().out.split("Code: ", 1)[1].split()[0]
            token = dash.csrf(browser, f"/device?code={code}")
            r = browser.post(
                "/device/approve", data={"csrf": token, "code": code, "role_id": "read-only"}
            )
            assert r.status_code == 303

    monkeypatch.setattr(cli.time, "sleep", approve_on_second_wait)
    assert main(["login", "--server", BASE_URL]) == 0
    assert capsys.readouterr().out.strip().endswith(f"Logged in as {OWNER_EMAIL}, role Look only")
    assert state.read_json("credentials.json")["policy_key"]  # signed policies from now on
    return app, browser, online


@pytest.mark.parametrize("mode", BOTH_ERAS)
def test_terminal_journey_end_to_end(logged_in, capsys, mode) -> None:
    """What a person does: `botrbac login`, approve the code on the website, then the
    agent's hook and the gateway allow what the role allows and block the rest, and
    `botrbac sync` puts every decision on the website."""
    app, browser, _ = logged_in

    # The hook: Claude Code's own tools.
    assert check("claude-code", _hook("Read"), None, False)[0]
    allowed, reason = check("claude-code", _hook("Write"), None, False)
    assert not allowed and "Look only" in reason

    # The gateway, as an MCP client sees it.
    gw = Gateway(policy.Enforcer(), AuditQueue())
    upstream = stub_upstream("github", "get_issue", "delete_repo")
    gw.add(upstream)

    async def agent_session():
        info = types.Implementation(name="Claude Code", version="1")
        async with Client(gw.server(), mode=mode, client_info=info) as session:
            listed = await session.list_tools()
            ok = await session.call_tool("github__get_issue", {"number": 1})
            denied = await session.call_tool("github__delete_repo", {"name": "x"})
            return [t.name for t in listed.tools], ok, denied

    names, ok, denied = asyncio.run(agent_session())
    assert names == ["github__get_issue"]
    assert not ok.is_error and denied.is_error and "Blocked by Bot RBAC" in denied.content[0].text
    assert upstream.session.calls == [("get_issue", {"number": 1})]

    assert main(["sync"]) == 0
    assert "Sent 4 rows. 0 waiting." in capsys.readouterr().out
    rows = app.state.terminal.activity.recent(OWNER_EMAIL)
    assert sorted((r["tool"], r["decision"], r["agent"]) for r in rows) == [
        ("claude-code/Read", "allow", "claude-code"),
        ("claude-code/Write", "deny", "claude-code"),
        ("github/delete_repo", "deny", "Claude-Code"),  # named from the MCP client
        ("github/get_issue", "allow", "Claude-Code"),
    ]
    assert "github/delete_repo" in browser.get("/terminal/activity?blocked=1").text
    assert "get_issue" in browser.get("/terminal/roles/new").text  # tools seen, offered

    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert f"Account:  {OWNER_EMAIL}" in out and "Role:     Look only" in out
    assert "online" in out and "Waiting:  0 audit rows" in out
    assert main(["status", "--json"]) == 0
    # The last line: the in-process server's own log lines share this stdout.
    status = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert status["logged_in"] is True and status["account"] == OWNER_EMAIL
    assert status["role"] == "Look only" and status["online"] is True
    assert status["waiting"] == 0 and isinstance(status["patterns"], list)
    assert main(["log"]) == 0
    log = capsys.readouterr().out
    assert "deny    claude-code/Write" in log and "not sent yet" not in log

    assert main(["logout"]) == 0
    assert state.read_json("credentials.json") is None and policy.load_cached() is None
    assert main(["status"]) == 1
    capsys.readouterr()
    assert main(["status", "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == {"logged_in": False, "fix": "botrbac login"}
    assert not check("claude-code", _hook("Read"), None, False)[0]  # no policy: fail closed


def test_offline_refresh_and_disconnect_end_to_end(logged_in) -> None:
    app, browser, online = logged_in
    api = cli_api(app, online)
    enforcer = policy.Enforcer()
    queue = AuditQueue()
    assert enforcer.decide("github/get_issue").allowed
    assert not enforcer.decide("github/create_issue").allowed

    # Offline: rows wait, the cached policy still applies.
    online["on"] = False
    for tool in ("github/get_issue", "github/list_issues"):
        queue.add(decision="allow", tool=tool, agent="claude-code", role="Look only")
    result = sync(api, queue)
    assert result["waiting"] == 2 and "error" in result
    assert enforcer.decide("github/get_issue").allowed
    assert main(["sync"]) == 1  # the command says so too

    # Past the grace period with no contact: everything is blocked.
    late = policy.Enforcer(clock=lambda: time.time() + 8 * 86400)
    assert not late.decide("github/get_issue").allowed

    # Back online: the queue drains once, and a resend is not stored twice.
    online["on"] = True
    pending = queue.pending()
    assert sync(api, queue) == {"sent": 2, "waiting": 0, "policy": True}
    again = api.send_audit({"rows": pending})
    assert again["duplicates"] == 2
    rows = app.state.terminal.activity.recent(OWNER_EMAIL)
    assert sorted(r["tool"] for r in rows) == ["github/get_issue", "github/list_issues"]
    (terminal,) = app.state.terminal.terminals.for_person(OWNER_EMAIL)
    assert terminal.queued == 0 and terminal.last_seen > 0

    # The access token is refreshed when it expires.
    creds = state.read_json("credentials.json")
    creds["expires_at"] = 0
    state.write_json("credentials.json", creds)
    assert api.policy()["role"]["id"] == "read-only"
    assert state.read_json("credentials.json")["access_token"] != creds["access_token"]
    assert oct((state.home() / "credentials.json").stat().st_mode & 0o777) == "0o600"

    # Another gateway refreshed first (its refresh token is now spent): use its tokens.
    stale = state.read_json("credentials.json")
    other = Api(BASE_URL, client=api.client)
    state.write_json("credentials.json", {**stale, "expires_at": 0})
    assert other.policy()["role"]["id"] == "read-only"  # other process refreshes
    rotated = state.read_json("credentials.json")
    assert rotated["refresh_token"] != stale["refresh_token"]
    assert api._token(force_refresh=True)  # picks up a fresh token, not "disconnected"

    # Disconnected on the website while the access token is still unexpired: the server
    # answers 401, the refresh is refused, and the CLI says it was disconnected.
    browser.post(
        f"/terminal/t/{terminal.id}/revoke", data={"csrf": dash.csrf(browser, "/terminal")}
    )
    assert policy.refresh(api) is None
    with pytest.raises(NotLoggedIn, match="disconnected on the website"):
        api.policy()


def test_refresh_uses_what_another_process_just_got(monkeypatch) -> None:
    """Process A read the old credentials; B refreshed and saved new ones while A waited
    for the lock. A must use B's tokens, not spend the old refresh token."""
    import httpx

    from botrbac_cli import api as api_module

    old = {"refresh_token": "brt_rt_old", "access_token": "a-old", "expires_at": 0}
    new = {"refresh_token": "brt_rt_new", "access_token": "a-new", "expires_at": time.time() + 600}
    reads = iter([old, new])
    monkeypatch.setattr(api_module, "_creds", lambda: next(reads))

    def no_network(request):
        raise AssertionError("must not refresh again")

    client = Api(
        "https://x.example", client=httpx.Client(transport=httpx.MockTransport(no_network))
    )
    assert client._token() == "a-new"


# ---- the policy cache ----------------------------------------------------------------


def test_enforcer_fails_closed(monkeypatch) -> None:
    enforcer = policy.Enforcer()
    assert not enforcer.decide("github/get_issue").allowed  # no policy yet
    cache_policy(["github/get_*"])
    assert enforcer.decide("github/get_issue").allowed
    denied = enforcer.decide("github/delete_repo")
    assert not denied.allowed and "Test role" in denied.reason
    cache_policy(["*"], offline_days=2, age=3 * 86400)
    stale = enforcer.decide("github/get_issue")
    assert not stale.allowed and "offline" in stale.reason
    cache_policy(["*"], age=-3600)  # fetched an hour "in the future"
    moved_back = enforcer.decide("github/get_issue")
    assert not moved_back.allowed and "clock" in moved_back.reason
    cache_policy(["*"])
    monkeypatch.setenv(policy.SESSION_ENV, "missing-session")
    assert not policy.Enforcer().decide("github/get_issue").allowed


# ---- the gateway ---------------------------------------------------------------------


@pytest.mark.anyio
async def test_gateway_filters_and_blocks() -> None:
    cache_policy(["github/get_*", "github/create_issue"])
    queue = AuditQueue()
    gateway = Gateway(policy.Enforcer(), queue, agent="test-agent")
    async with AsyncExitStack() as stack:
        await gateway.connect(stack, {**UPSTREAM, "broken": {"command": "/nonexistent/x"}})
        assert "broken" in gateway.failed
        names = [t.name for t in gateway.visible_tools()]
        assert names == ["github__create_issue", "github__get_issue"]

        ok = await gateway.call("github__get_issue", {"number": 7})
        assert not ok.is_error and "issue 7" in ok.content[0].text
        blocked = await gateway.call("github__delete_repo", {"name": "x"})
        assert blocked.is_error and "Blocked by Bot RBAC" in blocked.content[0].text
        unknown = await gateway.call("nope__x", {})
        assert unknown.is_error

    rows = queue.pending()
    assert [(r["tool"], r["decision"]) for r in rows] == [
        ("github/get_issue", "allow"),
        ("github/delete_repo", "deny"),
        ("unknown/nope__x", "deny"),
    ]
    assert all(r["agent"] == "test-agent" and "number" not in r for r in rows)
    seen = state.read_json("state.json")["tools"]
    assert "github/delete_repo" in seen  # reported so the website can offer it


SUBAGENT_IDS = {
    "session_id": "sess-1",
    "prompt_id": "prompt-1",
    "agent_id": "agent-child-1",
    "agent_type": "Explore",
    "parent_agent_id": "agent-root",
}


def _gateway_hook(exposed: str, arguments: dict, **ids: str) -> str:
    return json.dumps(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": f"mcp__botrbac__{exposed}",
            "tool_input": arguments,
            "transcript_path": "/home/me/.claude/projects/x.jsonl",
            **SUBAGENT_IDS,
            **ids,
        }
    )


@pytest.mark.anyio
async def test_gateway_rows_carry_the_hooks_agent_ids(botrbac_home) -> None:
    """A subagent's MCP call through the gateway: the hook allows it and writes no row
    of its own, and the gateway's one row has the agent's ids from the hook."""
    cache_policy(["github/get_*"])
    queue = AuditQueue()
    gateway = Gateway(policy.Enforcer(), queue, agent="claude-code")
    gateway.add(stub_upstream("github", "get_issue", "delete_repo"))

    hook = _gateway_hook("github__get_issue", {"number": 7}, tool_use_id="toolu_1")
    assert check("claude-code", hook, None, False) == (True, "checked by the gateway")
    hook = _gateway_hook("github__delete_repo", {"name": "x"}, tool_use_id="toolu_2")
    assert check("claude-code", hook, None, False)[0]
    assert queue.pending() == []  # the gateway's row is the record of the decision
    assert (os.stat(botrbac_home / "handoff.db").st_mode & 0o777) == 0o600

    assert not (await gateway.call("github__get_issue", {"number": 7})).is_error
    assert (await gateway.call("github__delete_repo", {"name": "x"})).is_error
    rows = queue.pending()
    assert [(r["tool"], r["decision"], r["via"]) for r in rows] == [
        ("github/get_issue", "allow", "gateway"),
        ("github/delete_repo", "deny", "gateway"),
    ]
    for row, call_id in zip(rows, ("toolu_1", "toolu_2"), strict=True):
        assert row["agent_session_id"] == "sess-1"
        assert row["prompt_id"] == "prompt-1"
        assert row["agent_id"] == "agent-child-1"
        assert row["agent_type"] == "Explore"
        assert row["parent_agent_id"] == "agent-root"
        assert row["tool_use_id"] == call_id
        assert "transcript_path" not in row and "session_id" not in row

    # Taken once: a later call with nothing left by a hook is logged as before.
    assert not (await gateway.call("github__get_issue", {"number": 7})).is_error
    assert "agent_id" not in queue.pending()[-1]

    # Another agent's ids are never put on a call they don't match.
    hook = _gateway_hook("github__get_issue", {"number": 8}, agent_id="someone-else")
    assert check("claude-code", hook, None, False)[0]
    assert not (await gateway.call("github__get_issue", {"number": 9})).is_error
    assert "agent_id" not in queue.pending()[-1]
    assert not (await gateway.call("github__get_issue", {"number": 8})).is_error
    assert queue.pending()[-1]["agent_id"] == "someone-else"


@pytest.mark.anyio
@pytest.mark.parametrize("mode", BOTH_ERAS)
async def test_gateway_pairs_hook_ids_by_call_id_then_arguments(mode) -> None:
    cache_policy(["github/get_*"])
    queue = AuditQueue()
    gateway = Gateway(policy.Enforcer(), queue, agent="claude-code")
    gateway.add(stub_upstream("github", "get_issue"))
    # Two subagents call the same tool at once.
    for n, who in ((1, "agent-a"), (2, "agent-b")):
        hook = _gateway_hook("github__get_issue", {"number": n}, agent_id=who, tool_use_id=f"t{n}")
        assert check("claude-code", hook, None, False)[0]
    await gateway.call("github__get_issue", {"number": 2})  # same arguments as agent-b's
    assert queue.pending()[-1]["agent_id"] == "agent-b"

    for n, who in ((3, "agent-c"), (3, "agent-d")):
        hook = _gateway_hook("github__get_issue", {"number": n}, agent_id=who, tool_use_id=who)
        assert check("claude-code", hook, None, False)[0]

    async def agent_session():
        async with Client(gateway.server(), mode=mode) as session:
            # The client names its call: that wins over the arguments.
            return await session.call_tool(
                "github__get_issue", {"number": 3}, meta={"claudecode/toolUseId": "agent-d"}
            )

    assert not (await agent_session()).is_error
    assert queue.pending()[-1]["agent_id"] == "agent-d"

    # Same arguments, different call ids: a call never takes another call's entry.
    from botrbac_cli import handoff

    hook = _gateway_hook("github__get_issue", {"number": 4}, agent_id="agent-e", tool_use_id="e")
    assert check("claude-code", hook, None, False)[0]
    assert handoff.take("github__get_issue", {"number": 4}, tool_use_id="f") == {}
    assert (
        handoff.take("github__get_issue", {"number": 4}, tool_use_id="e")["agent_id"] == "agent-e"
    )


@pytest.mark.anyio
async def test_gateway_ignores_stale_or_bad_hook_ids(monkeypatch) -> None:
    from botrbac_cli import handoff

    cache_policy(["github/get_*"])
    queue = AuditQueue()
    gateway = Gateway(policy.Enforcer(), queue, agent="claude-code")
    gateway.add(stub_upstream("github", "get_issue"))
    hook = _gateway_hook("github__get_issue", {"number": 1}, agent_id="bad id!")
    assert check("claude-code", hook, None, False)[0]
    now = time.time()
    monkeypatch.setattr(handoff.time, "time", lambda: now + handoff.TTL + 1)
    assert not (await gateway.call("github__get_issue", {"number": 1})).is_error
    row = queue.pending()[-1]
    assert row["decision"] == "allow" and "agent_session_id" not in row


@pytest.mark.anyio
async def test_gateway_syncs_in_the_background(monkeypatch) -> None:
    """The running gateway sends its own rows: sync runs in a worker thread while the
    event loop keeps adding rows to the same queue (a SQLite connection that refused
    other threads once made every background sync fail, silently)."""
    monkeypatch.setattr("botrbac_cli.gateway.SYNC_EVERY", 0.01)
    cache_policy(["github/*"])
    api = FakeApi()
    queue = AuditQueue()
    gateway = Gateway(policy.Enforcer(), queue, agent="test-agent", api=api)
    gateway.add(stub_upstream("github", "get_issue"))
    syncer = asyncio.create_task(gateway.keep_synced())
    try:
        for n in range(20):
            await gateway.call("github__get_issue", {"number": n})
            await asyncio.sleep(0)
        for _ in range(200):
            if queue.waiting() == 0:
                break
            await asyncio.sleep(0.01)
    finally:
        syncer.cancel()
    sent = [row["event_id"] for body in api.bodies for row in body["rows"]]
    assert queue.waiting() == 0 and len(sent) == len(set(sent)) == 20


@pytest.mark.anyio
@pytest.mark.parametrize("mode", BOTH_ERAS)
async def test_gateway_over_stdio(botrbac_home, mode) -> None:
    """The real `botrbac gateway` process, as an agent starts it."""
    log_in_offline()
    cache_policy(["github/get_*"])
    state.write_json("config.json", {"servers": UPSTREAM})
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "botrbac_cli", "gateway", "--agent", "stdio-test"],
        env={**os.environ, "BOTRBAC_HOME": str(botrbac_home)},
    )
    async with Client(params, mode=mode) as session:
        assert (session.protocol_version == "2026-07-28") is (mode == "auto")
        tools = await session.list_tools()
        assert [t.name for t in tools.tools] == ["github__get_issue"]
        result = await session.call_tool("github__get_issue", {"number": 3})
        assert "issue 3" in result.content[0].text
        denied = await session.call_tool("github__delete_repo", {"name": "x"})
        assert denied.is_error
    assert AuditQueue().waiting() == 2


@pytest.mark.anyio
async def test_gateway_starts_and_says_why_when_its_list_is_damaged(botrbac_home, tmp_path):
    """The agent's log names the file and the fix; the gateway itself stays up."""
    log_in_offline()
    cache_policy(["github/get_*", "botrbac/vault_list"])
    (botrbac_home / "config.json").write_text('{"servers": ')
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "botrbac_cli", "gateway", "--agent", "stdio-test"],
        env={**os.environ, "BOTRBAC_HOME": str(botrbac_home)},
    )
    log = tmp_path / "agent.log"
    with log.open("w") as errlog:
        async with Client(stdio_client(params, errlog=errlog), mode="legacy") as session:
            tools = await session.list_tools()
    assert [t.name for t in tools.tools] == ["botrbac__vault_list"]
    assert "config.json" in log.read_text() and "Traceback" not in log.read_text()


@pytest.mark.anyio
async def test_one_bad_entry_does_not_stop_the_other_servers(botrbac_home, tmp_path) -> None:
    log_in_offline()
    cache_policy(["github/get_*"])
    bad = {"empty": None, "args": {"command": "npx", "args": "x"}}
    state.write_json("config.json", {"servers": {**bad, **UPSTREAM}})
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "botrbac_cli", "gateway", "--agent", "stdio-test"],
        env={**os.environ, "BOTRBAC_HOME": str(botrbac_home)},
    )
    log = tmp_path / "agent.log"
    with log.open("w") as errlog:
        async with Client(stdio_client(params, errlog=errlog), mode="legacy") as session:
            tools = await session.list_tools()
    assert [t.name for t in tools.tools] == ["github__get_issue"]
    said = log.read_text()
    assert "its server 'empty' is not an object" in said
    assert "the args of its server 'args' are not a list" in said
    # A command that would write the list back still refuses it.
    assert main(["servers", "add", "new", "--", "npx"]) == 1


def test_name_clashes_keep_the_first_tool(capsys) -> None:
    cache_policy(["*"])
    gateway = Gateway(policy.Enforcer(), AuditQueue())
    gateway.add(stub_upstream("srv", "a b", "a_b"))
    assert gateway.routes["srv__a_b"].tool.name == "a b"
    assert "clashes" in capsys.readouterr().err


@pytest.mark.anyio
async def test_a_failing_upstream_is_an_error_not_a_crash() -> None:
    cache_policy(["*"])
    queue = AuditQueue()
    gateway = Gateway(policy.Enforcer(), queue, agent="t")
    gateway.add(stub_upstream("github", "get_issue", session=StubSession(fail=TimeoutError())))
    result = await gateway.call("github__get_issue", {})
    assert result.is_error and "github failed: TimeoutError" in result.content[0].text
    (row,) = queue.pending()
    assert row["decision"] == "error" and row["reason"] == "TimeoutError"


# ---- the audit queue and sync --------------------------------------------------------


def test_queue_round_trip(botrbac_home) -> None:
    queue = AuditQueue()
    a = queue.add(decision="allow", tool="github/get_issue")
    queue.add(decision="deny", tool="github/delete_repo")
    assert queue.waiting() == 2
    queue.mark_sent([a["event_id"]])
    assert queue.waiting() == 1
    assert [r["tool"] for r in queue.pending()] == ["github/delete_repo"]
    assert (botrbac_home / "audit.db").exists()


def test_policy_is_fetched_even_when_upload_fails() -> None:
    def down(body):
        raise RuntimeError("500")

    result = sync(FakeApi(down), _queue("github/get_issue"))
    assert result["waiting"] == 1 and result["policy"] is True
    assert policy.load_cached()["policy"]["role"]["id"] == "r"


def test_one_bad_row_does_not_cost_the_good_ones(capsys) -> None:
    stored = []

    def refuse_bad(body):
        if "tools" in body or any(r["tool"] == "bad/row" for r in body["rows"]):
            raise ApiError(400, "invalid_request")
        stored.extend(r["tool"] for r in body["rows"])

    state.note_seen(tools=["github/get_issue"])
    queue = _queue("github/a", "bad/row", "github/b", "github/c")
    result = sync(FakeApi(refuse_bad), queue)
    assert sorted(stored) == ["github/a", "github/b", "github/c"]
    assert result["rejected"] == 1 and result["waiting"] == 0
    assert queue.rejected() == 1
    assert "refused 1 audit row" in capsys.readouterr().err
    assert [r["status"] for r in queue.recent() if r["tool"] == "bad/row"] == ["rejected"]
    assert "tools" not in (state.read_json("state.json") or {})  # refused report: dropped
    assert queue.requeue_rejected() == 1 and queue.waiting() == 1


@pytest.mark.parametrize("status", [400, 422, 503])
def test_a_server_refusing_everything_keeps_the_rows(status) -> None:
    """Permanent refusals of every row look like a bad deploy, not bad rows; temporary
    errors are offline. Either way nothing is set aside."""

    def refuse(body):
        raise ApiError(status, "x")

    queue = _queue("github/a", "github/b")
    result = sync(FakeApi(refuse), queue)
    assert result["waiting"] == 2 and "error" in result and queue.rejected() == 0


def test_a_server_refusing_everything_costs_few_requests() -> None:
    def refuse(body):
        raise ApiError(422, "x")

    api = FakeApi(refuse)
    queue = _queue(*(f"github/t{i}" for i in range(300)))
    result = sync(api, queue)
    assert len(api.bodies) <= 25 and result["waiting"] == 300 and queue.rejected() == 0


def test_refused_empty_report_does_not_loop() -> None:
    def refuse(body):
        raise ApiError(400, "invalid_request")

    state.note_seen(tools=["github/get_issue"])
    api = FakeApi(refuse)
    assert sync(api, AuditQueue())["waiting"] == 0  # nothing queued, only the tool report
    assert len(api.bodies) == 2


@pytest.mark.parametrize(
    ("bad", "syncs"),
    [
        ({10, 200, 390, 480}, 10),  # scattered: every sync makes progress
        (set(range(25)), 40),  # a run at the head does not wedge the queue
    ],
)
def test_bad_rows_never_wedge_the_queue(bad, syncs) -> None:
    bad_tools = {f"github/t{i}" for i in bad}
    stored = []

    def refuse_bad(body):
        if any(r["tool"] in bad_tools for r in body["rows"]):
            raise ApiError(422, "x")
        stored.extend(r["tool"] for r in body["rows"])

    queue = _queue(*(f"github/t{i}" for i in range(500)))
    waiting = [queue.waiting()]
    for _ in range(syncs):
        sync(FakeApi(refuse_bad), queue)
        waiting.append(queue.waiting())
        if not waiting[-1]:
            break
    assert waiting[-1] == 0
    assert all(b < a for a, b in zip(waiting, waiting[1:], strict=False))  # always progress
    assert queue.rejected() == len(bad) and len(stored) == 500 - len(bad)


def test_too_large_keeps_the_tool_report() -> None:
    def small_only(body):
        if len(body["rows"]) > 2:
            raise ApiError(413, "too_large")

    state.note_seen(tools=["github/get_issue"])
    queue = _queue(*(f"github/t{i}" for i in range(4)))
    api = FakeApi(small_only)
    sync(api, queue)
    accepted = [b for b in api.bodies if len(b["rows"]) <= 2]
    assert queue.waiting() == 0 and sum("tools" in b for b in accepted) == 1
    assert "tools" in (state.read_json("state.json") or {})


# ---- other commands ------------------------------------------------------------------


def test_servers_command(capsys) -> None:
    assert main(["servers", "add", "My GitHub", "--", "npx", "-y", "server-github"]) == 0
    assert main(["servers", "add", "remote", "--url", "https://mcp.example.com/mcp"]) == 0
    assert main(["servers", "add", "cmd", "--", "x"]) == 2  # reserved for cmd/ patterns
    servers = state.read_json("config.json")["servers"]
    assert servers["my-github"] == {"command": "npx", "args": ["-y", "server-github"]}
    assert servers["remote"] == {"url": "https://mcp.example.com/mcp"}
    assert "cmd" not in servers
    main(["servers", "remove", "remote"])
    main(["servers", "list"])
    assert "my-github" in capsys.readouterr().out
    assert main(["status"]) == 1  # not logged in


def test_doctor_names_the_fix_when_not_logged_in(capsys) -> None:
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "✗ not logged in" in out and "fix: botrbac login" in out
    # No login: syncing would not help, so it is not offered.
    assert "fix: botrbac sync" not in out


def test_login_refuses_a_server_that_is_not_https() -> None:
    """A sign-in sent over plain http could be read on the way."""
    from botrbac_cli.main import _safe_server

    assert _safe_server("https://botrbac.com")
    assert _safe_server("http://localhost:8000") and _safe_server("http://127.0.0.1:8000")
    assert not _safe_server("http://botrbac.com")
    assert not _safe_server("http://localhost.evil.example")
    assert not _safe_server("ftp://botrbac.com") and not _safe_server("botrbac.com")


# ---- what the commands say, and their exit codes -------------------------------------


def _use(monkeypatch, api) -> None:
    from botrbac_cli import main as cli

    monkeypatch.setattr(cli, "Api", lambda server=None: api)


def _answers(monkeypatch, handler) -> None:
    """Every request the CLI makes is answered by `handler`."""
    from botrbac_cli import main as cli

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(cli, "Api", lambda server=None: Api(server, client=client))


def test_sync_tells_offline_from_a_website_that_will_not_take_the_rows(monkeypatch, capsys):
    _queue("a", "b")

    def offline(_body):
        raise httpx.ConnectError("no route to host")

    _use(monkeypatch, FakeApi(offline))
    assert main(["sync"]) == 1
    assert capsys.readouterr().err == "Offline: 2 rows waiting (no route to host)\n"

    def refused(_body):
        raise ApiError(429, "row_budget_exceeded")

    _use(monkeypatch, FakeApi(refused))
    assert main(["sync"]) == 1
    err = capsys.readouterr().err
    assert err == "Not sent: 2 rows waiting (429 row_budget_exceeded)\n"


def test_sync_says_when_the_role_could_not_be_fetched(monkeypatch, capsys) -> None:
    api = FakeApi()
    monkeypatch.setattr(api, "policy", lambda: (_ for _ in ()).throw(ApiError(500, "error")))
    _use(monkeypatch, api)
    _queue("a")
    assert main(["sync"]) == 1
    out, err = capsys.readouterr()
    assert "Sent 1 row. 0 waiting." in out
    assert "could not be fetched: every tool is blocked" in err
    cache_policy(["*"])
    assert main(["sync"]) == 1
    assert "the one saved here still applies" in capsys.readouterr().err


def test_status_without_a_saved_role_says_every_tool_is_blocked(monkeypatch, capsys) -> None:
    log_in_offline()
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Policy:   none saved, so every tool is blocked. Run: botrbac sync" in out
    assert "?" not in out and "min old" not in out
    assert main(["status", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["policy_age_seconds"] is None and report["fix"] == "botrbac sync"
    assert "no role is saved" in policy.Enforcer().decide("claude-code/Read").reason


def test_roles_json_is_json_when_there_is_nothing_to_list(capsys) -> None:
    assert main(["roles", "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == {
        "error": "not_logged_in",
        "fix": "botrbac login",
    }
    log_in_offline()
    assert main(["roles", "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "no_policy", "fix": "botrbac sync"}
    assert main(["roles"]) == 1
    out, err = capsys.readouterr()
    assert not out and "Run: botrbac sync" in err


@pytest.mark.parametrize("bad", ["0", "-3", "many"])
def test_log_wants_one_or_more_rows(bad, capsys) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["log", "-n", bad])
    assert stopped.value.code == 2
    assert "is not a whole number of 1 or more" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("given", "wanted"),
    [
        ("botrbac.com", "https://botrbac.com"),
        ("rbac.example.org:8443", "https://rbac.example.org:8443"),
        ("localhost:8000", "http://localhost:8000"),
    ],
)
def test_login_names_the_whole_address(given, wanted, capsys) -> None:
    assert main(["login", "--server", given]) == 1
    out, err = capsys.readouterr()
    assert not out and f"botrbac login --server {wanted}" in err


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, text="<html>Sign in to Hotel WiFi</html>"),
        httpx.Response(200, json=["not", "an", "object"]),
        httpx.Response(200, json={"hello": "another website"}),
    ],
    ids=["html", "a list", "another site"],
)
def test_login_to_something_that_is_not_the_website(answer, monkeypatch, capsys) -> None:
    _answers(monkeypatch, lambda _request: answer)
    assert main(["login", "--server", "https://wrong.example"]) == 1
    out, err = capsys.readouterr()
    assert not out
    assert err.startswith("https://wrong.example answered, but not as a Bot RBAC website.")


def test_an_error_without_a_code_is_said_in_words(monkeypatch, capsys) -> None:
    _answers(monkeypatch, lambda _request: httpx.Response(501, text="<html>nginx</html>"))
    assert main(["login", "--server", "https://wrong.example"]) == 1
    assert capsys.readouterr().err == "The server refused that: 501 Not Implemented\n"
    _answers(monkeypatch, lambda _request: httpx.Response(500, json=["oops"]))
    assert main(["login", "--server", "https://wrong.example"]) == 1
    assert "500 Internal Server Error" in capsys.readouterr().err


def test_ctrl_c_and_an_unusable_folder_end_without_a_traceback(monkeypatch, tmp_path, capsys):
    from botrbac_cli import main as cli

    def interrupted(*_args):
        raise KeyboardInterrupt

    log_in_offline()
    monkeypatch.setattr(cli.policy, "refresh", interrupted)
    assert main(["status"]) == 130
    assert capsys.readouterr().err == "\n"
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "file" / "botrbac"))
    assert main(["log"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("botrbac: ") and "Not a directory" in err and len(err.splitlines()) == 1


def test_verify_does_not_call_a_refusal_unreachable(monkeypatch, capsys) -> None:
    log_in_offline()
    api = FakeApi()
    refuse = ApiError(503, "Service Unavailable")
    api.checkpoint = lambda: (_ for _ in ()).throw(refuse)  # type: ignore[attr-defined]
    _use(monkeypatch, api)
    main(["verify"])
    out = capsys.readouterr().out
    assert "gave no checkpoint (503 Service Unavailable)" in out and "reach" not in out


# ---- MCP servers behind the gateway --------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "code", "said"),
    [
        (["add", "--", "npx"], 2, "botrbac servers add NAME"),
        (["remove"], 2, "botrbac servers remove NAME"),
        (["remove", "nothing"], 1, "No server called nothing"),
        (["add", "x"], 2, "Give --url URL or a command after --"),
        (["add", "x", "--url", "example.com/mcp"], 2, "is not a web address"),
        (["add", "x", "--url", "file:///etc/passwd"], 2, "is not a web address"),
        (["add", "x", "--url", "https://a.test/mcp", "--", "npx"], 2, "not both"),
        (["add", "git", "--url", "https://a.test/mcp"], 1, "already a server called git"),
    ],
)
def test_servers_refuses_what_it_cannot_do(argv, code, said, capsys) -> None:
    kept = {"servers": {"git": {"command": "npx", "args": ["gh"], "env": {"TOKEN": "t"}}}}
    state.write_json("config.json", kept)
    assert main(["servers", *argv]) == code
    out, err = capsys.readouterr()
    assert not out and said in err
    assert state.read_json("config.json") == kept


def test_servers_add_twice_changes_nothing(capsys) -> None:
    for said in ("Added git", "Already set up: git"):
        assert main(["servers", "add", "git", "--", "npx", "-y", "gh"]) == 0
        assert said in capsys.readouterr().out


@pytest.mark.parametrize(
    "text",
    [
        '{"servers": {"github": {"command": "npx"}',
        "[]",
        '{"servers": ["github"]}',
        '{"servers": {"github": "npx"}}',
        '{"servers": {"github": {"command": "npx", "args": "gh"}}}',
    ],
)
@pytest.mark.parametrize(
    "argv",
    [
        ["servers", "add", "new", "--", "npx"],
        ["servers", "remove", "github"],
        ["servers", "list"],
        ["wrap", "claude-code", "--file", "mcp.json"],
        ["doctor"],
    ],
)
def test_a_damaged_config_is_named_and_never_written_over(
    botrbac_home, monkeypatch, tmp_path, text, argv, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("mcp.json").write_text('{"mcpServers": {"a": {"command": "npx"}}}', encoding="utf-8")
    config = state.home() / "config.json"
    config.write_text(text)
    assert main(argv) == 1
    err = capsys.readouterr().err
    assert "config.json" in err and "add them again with botrbac servers add" in err
    assert config.read_text() == text
    assert "botrbac" not in Path("mcp.json").read_text(encoding="utf-8")


@pytest.mark.anyio
async def test_a_call_that_ran_is_answered_even_if_it_cannot_be_recorded(monkeypatch, capsys):
    cache_policy(["github/get_issue"])
    queue = AuditQueue()
    gateway = Gateway(policy.Enforcer(), queue)
    session = StubSession()
    gateway.add(stub_upstream("github", "get_issue", session=session))

    def full(**_row):
        raise OSError(28, "No space left on device")

    async with Client(gateway.server(), mode="legacy") as client:
        monkeypatch.setattr(queue, "add", full)
        answer = await client.call_tool("github__get_issue", {})
    assert not answer.is_error and answer.content[0].text == "ran get_issue"
    assert "could not record this call: [Errno 28] No space left" in capsys.readouterr().err


# ---- state.json, shared by the hook, the gateway and the commands --------------------


def test_two_updates_of_state_json_keep_both_changes(monkeypatch) -> None:
    """A gateway notes a tool while `botrbac sync` saves the newest role's mark: neither
    may write back a copy read before the other's change."""
    read = state.read_json
    monkeypatch.setattr(
        state, "read_json", lambda *a: (read(*a), time.sleep(0.02))[0]
    )  # a wide window between reading and writing
    threads = [
        threading.Thread(target=state.note_seen, kwargs={"tools": [f"s/tool-{n}"]})
        for n in range(8)
    ]
    threads += [
        threading.Thread(
            target=state.update_json,
            args=("state.json", lambda data: data.update(policy_issued_at=5)),
        )
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    data = read("state.json")
    assert data["policy_issued_at"] == 5
    assert data["tools"] == [f"s/tool-{n}" for n in range(8)]


def test_an_update_inside_an_update_joins_it() -> None:
    def change(data) -> None:
        data["a"] = 1
        state.note_seen(tools=["github/get_issue"])  # would wait for its own lock for ever

    thread = threading.Thread(target=state.update_json, args=("state.json", change), daemon=True)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert state.read_json("state.json") == {"a": 1, "tools": ["github/get_issue"]}


def test_a_damaged_state_file_is_not_written_over() -> None:
    path = state.home() / "state.json"
    path.write_text("{oops")
    state.note_seen(tools=["github/get_issue"])
    assert path.read_text() == "{oops"


def test_every_option_has_help_text() -> None:
    import argparse

    def missing(parser, name: str) -> list[str]:
        found = []
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                listed = {a.dest for a in action._choices_actions}
                for sub, child in action.choices.items():
                    if sub in listed:  # the sandbox's own parts are left out of the list
                        found += missing(child, f"{name} {sub}")
            elif not action.help and not action.choices:
                found.append(f"{name} {action.option_strings or action.dest}")
        return found

    assert missing(build_parser(), "botrbac") == []

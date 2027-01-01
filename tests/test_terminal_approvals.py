"""Blocked calls the person is asked about: "just this time", "add to role" or no
(docs/terminal.md#asking-you-when-something-is-blocked)."""

import asyncio
import json
import re
import time

import pytest
from mcp import Client, types

from botrbac_cli import approvals, identity, policy, state
from botrbac_cli.api import Api
from botrbac_cli.check import check
from botrbac_cli.gateway import Gateway
from botrbac_cli.main import main
from botrbac_cli.queue import AuditQueue
from botrbac_server.terminal.approvals import CommandRequest, missing
from botrbac_server.terminal.roles import BUILTIN, Role
from tests import dash
from tests.conftest import BASE_URL, OWNER_EMAIL
from tests.terminal_helpers import bearer, cache_policy, connect_terminal, http_client
from tests.test_terminal_cli import botrbac_home, logged_in  # noqa: F401 - fixtures

CURL = "curl https://example.com"


def bash(command: str = CURL, cwd: str = "/work", **more) -> str:
    tool_input = {"command": command, **more}
    return json.dumps({"tool_name": "Bash", "tool_input": tool_input, "cwd": cwd})


def run(call: str) -> tuple[bool, str]:
    return check("claude-code", call, None, False)


def request_id(message: str) -> str:
    found = re.search(r"request_id (p_[0-9a-f]{24})", message)
    assert found, message
    return found.group(1)


@pytest.fixture
def setup(logged_in):  # noqa: F811
    """A computer on Look only with its gateway running: (feature, browser, gateway)."""
    app, browser, _ = logged_in
    gateway = Gateway(
        policy.Enforcer(), AuditQueue(), "claude-code", Api(BASE_URL, client=http_client(app))
    )
    return app.state.dashboard.terminal, browser, gateway


def ask(
    gateway: Gateway, wanted: str, *answers, mode: str = "legacy"
) -> tuple[types.CallToolResult, list]:
    """Call ask_permission as an agent whose program shows forms. Each of `answers` is what
    the person does with one question: a choice, or "decline" or "cancel". No answers: a
    program that cannot ask. `mode` is how the agent speaks MCP (mcp.Client)."""
    seen: list = []
    left = list(answers)

    async def person(_context, params):
        seen.append(params)
        said = left.pop(0)
        if said in ("decline", "cancel"):
            return types.ElicitResult(action=said)
        return types.ElicitResult(action="accept", content={"answer": said} if said else None)

    async def session():
        async with Client(
            gateway.server(),
            elicitation_callback=person if answers else None,
            mode=mode,
            cache=None,
        ) as client:
            return await client.call_tool("botrbac__ask_permission", {"request_id": wanted})

    return asyncio.run(session()), seen


def terminal_id() -> str:
    return state.read_json("credentials.json")["terminal_id"]


def use_role(feature, name: str, patterns: list[str]) -> Role:
    role = feature.roles.save(OWNER_EMAIL, None, name, patterns)
    assert feature.terminals.update(OWNER_EMAIL, terminal_id(), role_id=role.id)
    assert main(["sync"]) == 0
    return role


def decide(browser, wanted: str, action: str, **form):
    page = f"/terminal/requests/{wanted}"
    html = browser.get(page).text
    mark = re.search(r'name="mark" value="([^"]*)"', html)
    data = {"csrf": dash.csrf(browser, page), "mark": mark.group(1) if mark else "", **form}
    r = browser.post(f"{page}/{action}", data=data)
    assert r.status_code == 303, r.text
    return browser.get(page).text


# ---- just this time ------------------------------------------------------------------


def test_just_this_time_allows_that_call_once(setup) -> None:
    feature, browser, gateway = setup
    allowed, message = run(bash())
    assert not allowed and "is not in role 'Look only'" in message
    wanted = request_id(message)

    result, questions = ask(gateway, wanted, "once")
    assert not result.is_error and "just this time" in result.content[0].text
    text = questions[0].message
    assert CURL in text and "Look only" in text and "/work" in text
    titles = [c["title"] for c in questions[0].requested_schema["properties"]["answer"]["oneOf"]]
    assert titles[0] == "Just this time" and titles[-1] == "No"
    assert "copy of Look only" in titles[1]

    # Another call, another folder, another way to run it: still blocked.
    assert not run(bash("curl https://evil.example"))[0]
    assert not run(bash(cwd="/elsewhere"))[0]
    assert not run(bash(dangerouslyDisableSandbox=True))[0]
    # That call, however its description is worded, once.
    assert run(bash(description="fetch the page"))[0]
    assert not run(bash())[0]
    assert "allowed once" not in run(bash())[1]
    assert feature.terminals.get(terminal_id()).role_id == "read-only"  # the role is as it was

    rows = [r for r in AuditQueue().recent() if r["tool"] == "claude-code/Bash"]
    assert [r["reason"] for r in rows if r["decision"] == "allow"] == ["ok: approved once"]
    assert "You allowed one blocked call on" in browser.get("/activity").text


def test_an_approval_cannot_be_used_twice_or_collected_again(setup) -> None:
    feature, _browser, gateway = setup
    wanted = request_id(run(bash())[1])
    ask(gateway, wanted, "once")
    kept = state.read_json(approvals.FILE)
    request, grant = kept["requests"][wanted], kept["grants"][wanted]["grant"]
    assert grant["signature"]
    assert run(bash())[0]
    # The website's answer is the same if asked again, but this computer has used it.
    assert approvals.accept(request, grant) == "it was already used"
    assert not run(bash())[0]


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"digest": "0" * 64}, "not signed"),
        ({"terminal": "t_other"}, "not signed"),
        ({"expires_at": time.time() + 9e6}, "not signed"),
        ({"signature": ""}, "not signed"),
        ({"kind": "policy"}, "not a grant"),
    ],
)
def test_an_approval_written_by_hand_is_refused(setup, change, why) -> None:
    _feature, _browser, gateway = setup
    wanted = request_id(run(bash())[1])
    ask(gateway, wanted, "once")
    kept = state.read_json(approvals.FILE)
    grant = {**kept["grants"][wanted]["grant"], **change}
    request = kept["requests"][wanted]
    assert why in approvals.accept(request, grant)
    # Written straight into the file: the hook checks it again.
    kept["grants"] = {wanted: {"until": time.time() + 600, "grant": grant}}
    state.write_json(approvals.FILE, kept)
    assert not run(bash())[0]


def test_an_approval_runs_out(setup, monkeypatch) -> None:
    _feature, _browser, gateway = setup
    ask(gateway, request_id(run(bash())[1]), "once")
    now = time.time()
    monkeypatch.setattr(approvals.time, "time", lambda: now + 11 * 60)
    call = json.loads(bash())["tool_input"]
    assert not approvals.use(approvals.digest("claude-code/Bash", call, "/work"))


# ---- no ------------------------------------------------------------------------------


@pytest.mark.parametrize("said", ["no", "decline"])
def test_no_is_final_for_that_call(setup, said) -> None:
    _feature, browser, gateway = setup
    wanted = request_id(run(bash())[1])
    result, _ = ask(gateway, wanted, said)
    assert result.is_error and "said no" in result.content[0].text
    allowed, message = run(bash())
    assert not allowed and "said no" in message and "request_id" not in message
    # Not asked again, whatever the agent does with the id.
    result, questions = ask(gateway, wanted, "once")
    assert result.is_error and questions == []
    assert "Denied" in browser.get(f"/terminal/requests/{wanted}").text


# ---- add to role ---------------------------------------------------------------------


def test_adding_to_a_built_in_role_makes_a_copy_for_this_computer(setup) -> None:
    feature, browser, gateway = setup
    other = connect_terminal(browser, role_id="read-only", name="desktop")
    wanted = request_id(run(bash())[1])

    result, _ = ask(gateway, wanted, "role")
    said = result.content[0].text
    assert f"{BASE_URL}/terminal/requests/{wanted}" in said and "confirm" in said
    # The answer in the terminal changed nothing yet.
    assert feature.terminals.get(terminal_id()).role_id == "read-only"
    assert not run(bash())[0]

    page = browser.get(f"/terminal/requests/{wanted}").text
    assert "was chosen in the terminal" in page and "stays as it is" in page
    assert "Added to the role" in decide(browser, wanted, "role")

    mine = feature.terminals.get(terminal_id())
    role = feature.roles.get(OWNER_EMAIL, mine.role_id)
    assert role.name == f"Look only ({mine.name})" and not role.builtin
    # Never the shell alone: that would allow every command.
    assert role.patterns == [*BUILTIN["read-only"].patterns, "claude-code/Bash", "cmd/curl"]
    assert feature.terminals.get(other["terminal_id"]).role_id == "read-only"

    result, _ = ask(gateway, wanted, "once")
    assert not result.is_error and "Added to the role" in result.content[0].text
    assert run(bash())[0] and run(bash("curl https://other.example"))[0]
    allowed, message = run(bash("rm -rf /tmp/x"))
    assert not allowed and "running cmd/rm" in message


def test_adding_to_a_custom_role_changes_that_role(setup) -> None:
    feature, browser, gateway = setup
    role = use_role(feature, "Coding", ["claude-code/Bash", "cmd/git"])
    desktop = connect_terminal(browser, role_id=role.id, name="desktop")
    wanted = request_id(run(bash("git status && curl https://example.com"))[1])
    result, questions = ask(gateway, wanted, "role")
    assert "also used by desktop" in questions[0].message
    assert "Add to role would add: cmd/curl" in questions[0].message
    assert "desktop" in browser.get(f"/terminal/requests/{wanted}").text
    decide(browser, wanted, "role")
    now = feature.roles.get(OWNER_EMAIL, role.id)
    assert (now.name, now.patterns) == ("Coding", ["claude-code/Bash", "cmd/git", "cmd/curl"])
    assert feature.terminals.get(desktop["terminal_id"]).role_id == role.id
    assert len(feature.roles.all(OWNER_EMAIL)) == len(BUILTIN) + 1


def test_the_click_does_only_what_the_page_showed(setup) -> None:
    """The role changed after the page was opened: nothing happens until it is read again."""
    feature, browser, gateway = setup
    role = use_role(feature, "Coding", ["claude-code/Bash", "cmd/git"])
    wanted = request_id(run(bash())[1])
    ask(gateway, wanted, "cancel")
    page = browser.get(f"/terminal/requests/{wanted}").text
    mark = re.search(r'name="mark" value="([^"]*)"', page).group(1)
    feature.terminals.update(OWNER_EMAIL, terminal_id(), role_id="read-only")
    after = decide(browser, wanted, "role", mark=mark)
    assert "The role changed since you opened this" in after and "Waiting for you" in after
    assert feature.roles.get(OWNER_EMAIL, role.id).patterns == ["claude-code/Bash", "cmd/git"]


def test_a_full_role_says_so_and_the_request_stays_open(setup) -> None:
    feature, browser, gateway = setup
    full = ["claude-code/Bash", *(f"cmd/tool{n}" for n in range(199))]
    use_role(feature, "Coding", full)
    wanted = request_id(run(bash())[1])
    ask(gateway, wanted, "cancel")
    after = decide(browser, wanted, "role")
    assert "at most 200 patterns" in after and "Waiting for you" in after
    assert "Allowed once" in decide(browser, wanted, "once")


def test_only_the_website_can_change_the_role(setup) -> None:
    """A program on the computer can sign requests with its key. "role" is a wish there."""
    feature, _browser, gateway = setup
    wanted = request_id(run(bash())[1])
    ask(gateway, wanted, "cancel")
    said = gateway.api.answer_permission(wanted, "role")
    assert said["status"] == "pending" and said["wants_role"] is True and "grant" not in said
    assert feature.terminals.get(terminal_id()).role_id == "read-only"
    assert len(feature.roles.all(OWNER_EMAIL)) == len(BUILTIN)


ASKED = {"id": "p_1", "terminal_id": "t_1", "terminal": "Mac", "digest": "", "created_at": 0.0}


@pytest.mark.parametrize(
    ("patterns", "tool", "programs", "add", "refused"),
    [
        # A shell is added only together with what the command runs.
        ([], "claude-code/Bash", ["curl", "jq"], ["claude-code/Bash", "cmd/curl", "cmd/jq"], False),
        (["cmd/curl"], "claude-code/Bash", ["curl"], ["claude-code/Bash"], False),
        (["cmd/git"], "claude-code/Bash", [], ["claude-code/Bash"], False),
        ([], "claude-code/Bash", [], [], True),
        # A name that would be read as a wider pattern, or as none.
        ([], "claude-code/Bash", ["cu*"], [], True),
        ([], "claude-code/Bash", ["a b"], [], True),
        # Any other tool is one name.
        ([], "claude-code/Write", [], ["claude-code/Write"], False),
        (["*"], "claude-code/Write", [], [], False),
    ],
)
def test_what_a_role_gains(patterns, tool, programs, add, refused) -> None:
    asked = CommandRequest(**ASKED, tool=tool, programs=programs, shell=tool.endswith("Bash"))
    plan = missing(Role("r_1", "Mine", patterns), asked)
    assert plan.add == add and bool(plan.refused) == refused


def test_the_page_warns_about_a_program_that_runs_anything(setup) -> None:
    _feature, browser, gateway = setup
    wanted = request_id(run(bash("python3 build.py"))[1])
    ask(gateway, wanted, "cancel")
    page = browser.get(f"/terminal/requests/{wanted}").text
    assert "<b>python3</b> runs any code it is given" in page


# ---- answering on the website ----------------------------------------------------------


def test_an_agent_that_cannot_ask_gets_a_link_and_the_inbox_has_it(setup) -> None:
    _feature, browser, gateway = setup
    told: list = []
    _feature.notify = lambda person, item: told.append((person, item))
    wanted = request_id(run(bash())[1])
    result, _ = ask(gateway, wanted)
    assert f"{BASE_URL}/terminal/requests/{wanted}" in result.content[0].text
    ask(gateway, wanted)
    assert told == [(OWNER_EMAIL, f"command:{wanted}")]  # once

    inbox = browser.get(f"/inbox?item=command:{wanted}").text
    assert "Claude Code on" in inbox and "to run curl" in inbox and "Waiting for you" in inbox
    page = browser.get(f"/terminal/requests/{wanted}").text
    assert CURL not in page and "shown in the terminal only" in page  # not recorded
    decide(browser, wanted, "once")
    assert "Allowed once" in browser.get("/inbox?show=all").text
    assert not run(bash())[0]  # until the computer collects it
    result, _ = ask(gateway, wanted)
    assert "just this time" in result.content[0].text and run(bash())[0]


def test_an_agent_on_the_newer_protocol_gets_a_link_and_the_person_is_told(setup) -> None:
    """From 2026-07-28 an agent cannot be sent a question while its call runs: it must not
    be counted as one that asks in the terminal, or nobody would be told."""
    feature, _browser, gateway = setup
    told: list = []
    feature.notify = lambda person, item: told.append((person, item))
    wanted = request_id(run(bash())[1])
    result, questions = ask(gateway, wanted, "once", mode="2026-07-28")
    assert f"{BASE_URL}/terminal/requests/{wanted}" in result.content[0].text
    assert questions == [] and told == [(OWNER_EMAIL, f"command:{wanted}")]
    assert not run(bash())[0]


def test_the_call_is_shown_on_the_site_only_when_commands_are_recorded(setup) -> None:
    feature, browser, gateway = setup
    feature.activity.set_records_commands(OWNER_EMAIL, True)
    assert main(["sync"]) == 0
    wanted = request_id(run(bash())[1])
    ask(gateway, wanted, "cancel")
    raw = feature.store.hget(f"term:requests:{OWNER_EMAIL}", wanted)
    assert "example.com" not in raw
    assert CURL in browser.get(f"/terminal/requests/{wanted}").text


def test_a_request_has_one_answer(setup) -> None:
    feature, browser, gateway = setup
    wanted = request_id(run(bash())[1])
    ask(gateway, wanted, "no")
    page = f"/terminal/requests/{wanted}"
    r = browser.post(f"{page}/once", data={"csrf": dash.csrf(browser)})
    assert r.status_code == 303 and "already answered" in browser.get(page).text
    assert feature.requests.get(OWNER_EMAIL, wanted).answer == "no"


def test_a_request_expires(setup) -> None:
    feature, browser, gateway = setup
    wanted = request_id(run(bash())[1])
    ask(gateway, wanted, "cancel")
    feature.requests.clock = lambda: time.time() + 25 * 3600
    page = browser.get(f"/terminal/requests/{wanted}").text
    assert "Expired" in page and "Just this time" not in page
    assert feature.requests.waiting(OWNER_EMAIL) == []
    assert "has expired" in ask(gateway, wanted, "once")[0].content[0].text


def test_the_page_needs_the_person_and_their_form(setup) -> None:
    feature, browser, gateway = setup
    wanted = request_id(run(bash())[1])
    ask(gateway, wanted, "cancel")
    page = f"/terminal/requests/{wanted}"
    stranger = dash.client(browser.app)
    assert stranger.get(page).status_code in (302, 303)
    assert stranger.post(f"{page}/once", data={}).status_code in (302, 303, 400, 403)
    assert browser.post(f"{page}/role", data={"mark": "x"}).status_code in (400, 403)
    assert feature.requests.get(OWNER_EMAIL, wanted).answer == ""
    assert browser.get("/terminal/requests/p_nope").status_code == 404


def test_the_website_takes_requests_only_signed_and_from_their_own_computer(setup) -> None:
    feature, browser, gateway = setup
    wanted = request_id(run(bash())[1])
    ask(gateway, wanted, "cancel")
    other = connect_terminal(browser, role_id="full", name="desktop")
    body = json.dumps({"id": wanted, "answer": "once"}).encode()
    headers = {**bearer(other), "content-type": "application/json"}
    for path in (identity.REQUEST_PATH, identity.ANSWER_PATH):
        assert browser.post(path, content=body, headers=headers).status_code == 401
        assert browser.post(path, content=body).status_code == 401
    desktop = feature.terminals.get(other["terminal_id"])
    with pytest.raises(ValueError, match="invalid_request"):
        feature.terminal_answer(desktop, {"id": wanted, "answer": "once"})
    with pytest.raises(ValueError, match="invalid_request"):
        mine = feature.requests.get(OWNER_EMAIL, wanted)
        feature.requests.ask(
            desktop,
            {"id": wanted, "digest": mine.digest, "tool": mine.tool, "agent": "x", "programs": []},
        )


def test_an_agent_cannot_flood_the_inbox(setup) -> None:
    feature, _browser, gateway = setup
    for n in range(20):
        ask(gateway, request_id(run(bash(f"curl https://example.com/{n}"))[1]), "cancel")
    result, questions = ask(gateway, request_id(run(bash())[1]), "once")
    assert result.is_error and "too many requests" in result.content[0].text and not questions
    assert feature.requests.waiting_count(OWNER_EMAIL) == 20


# ---- what never asks -------------------------------------------------------------------


@pytest.fixture
def offered(botrbac_home):  # noqa: F811
    state.note_routes([approvals.EXPOSED])


@pytest.mark.parametrize(
    "call",
    [
        bash("curl $(cat list)"),  # botrbac cannot read it
        bash("echo {} > ~/.claude/settings.json"),  # a protected file
    ],
)
def test_blocks_no_answer_should_lift(offered, call) -> None:
    cache_policy(["*/read*"], name="Mine")
    allowed, message = run(call)
    assert not allowed and "request_id" not in message
    assert state.read_json(approvals.FILE) is None


def test_a_paused_computer_never_asks(offered) -> None:
    cache_policy([], name="No tools", role_id="none")
    assert "request_id" not in run(bash())[1]


def test_a_narrower_run_never_asks(offered, monkeypatch) -> None:
    cache_policy(["claude-code/Read"], name="Mine")
    state.write_json(
        "sessions/abc.json",
        {"id": "abc", "chain": [["claude-code/Read"]], "role_names": ["R"], "role_name": "R"},
    )
    monkeypatch.setenv(policy.SESSION_ENV, "abc")
    assert "request_id" not in run(bash())[1]
    state.write_json(
        "sessions/abc.json", {"id": "abc", "chain": [["*"]], "role_names": ["R"], "role_name": "R"}
    )
    assert "request_id" in run(bash())[1]


def test_without_a_gateway_the_old_advice_stands(botrbac_home) -> None:  # noqa: F811
    cache_policy(["*/read*"], name="Mine")
    message = run(bash())[1]
    assert "request_id" not in message and "ask them to add claude-code/Bash" in message


def test_hidden_characters_are_written_out_and_long_calls_say_so() -> None:
    shown = approvals.shown({"text": "curl a\u202eb\x1b[2K\nrm x", "size": 20})
    assert "\\u202e" in shown and "\\x1b" in shown and "\n  rm x" in shown
    long = approvals.shown({"text": "x" * 4000, "size": 9000})
    assert "7500 more characters not shown" in long

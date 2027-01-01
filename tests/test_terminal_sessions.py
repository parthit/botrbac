"""Terminal: --role sessions, shell-init, wrap and doctor, the session page."""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

from botrbac_cli import child, policy, session, state
from botrbac_cli.coverage import AgentConfig, backup_file, unguarded, wrap
from botrbac_cli.main import main
from botrbac_cli.queue import AuditQueue
from tests import dash
from tests.conftest import OWNER_EMAIL
from tests.terminal_helpers import (
    bearer,
    cache_policy,
    connect_terminal,
    log_in_offline,
    terminal_app,
)

CLI = [sys.executable, "-m", "botrbac_cli"]
BASH = shutil.which("bash")
ZSH = shutil.which("zsh")
ROLES = [
    {"id": "reviewer", "name": "Reviewer", "patterns": ["github/get_*", "fs/*"]},
    {"id": "reader", "name": "Reader", "patterns": ["github/get_issue"]},
    {"id": "full", "name": "No limits", "patterns": ["*"]},
]


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "botrbac"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _cache(revoked=()):
    cache_policy(["github/*", "fs/*"], name="Dev", role_id="dev", roles=ROLES, revoked=revoked)


def _allowed(tool: str) -> bool:
    return policy.Enforcer().decide(tool).allowed


def test_sessions_only_narrow(monkeypatch) -> None:
    _cache()
    outer = session.start("reviewer", "/usr/bin/claude")
    monkeypatch.setenv(policy.SESSION_ENV, outer["id"])
    assert _allowed("github/get_issue") and _allowed("fs/read_file")
    assert not _allowed("github/create_issue")

    wider = session.start("No limits", "codex")  # asking for more changes nothing
    monkeypatch.setenv(policy.SESSION_ENV, wider["id"])
    assert wider["parent"] == outer["id"] and wider["lineage"] == [outer["id"], wider["id"]]
    assert not _allowed("github/create_issue") and _allowed("fs/read_file")

    inner = session.start("reader", "codex")
    monkeypatch.setenv(policy.SESSION_ENV, inner["id"])
    assert _allowed("github/get_issue") and not _allowed("fs/read_file")

    rows = [r for r in AuditQueue().pending() if r["decision"] == "session"]
    assert [r["role"] for r in rows] == ["Reviewer", "No limits", "Reader"]
    assert rows[0]["program"] == "claude" and "parent_session_id" not in rows[0]
    assert rows[2]["parent_session_id"] == wider["id"]

    # Revoking the outer session ends everything started under it.
    _cache(revoked=[outer["id"]])
    decision = policy.Enforcer().decide("github/get_issue")
    assert not decision.allowed and "revoked" in decision.reason


@pytest.mark.parametrize(
    "damage", ["{}", "[]", "", '{"chain": []}', '{"id": "other", "chain": [["*"]]}']
)
def test_a_damaged_session_file_blocks_instead_of_widening(home, monkeypatch, damage) -> None:
    _cache()
    started = session.start("reviewer", "true")
    monkeypatch.setenv(policy.SESSION_ENV, started["id"])
    (state.home() / "sessions" / f"{started['id']}.json").write_text(damage)
    assert policy.Enforcer().decide("Read").reason == "unknown session"
    assert not _allowed("Read")


def test_session_errors(monkeypatch) -> None:
    with pytest.raises(session.SessionError):
        session.start("reviewer", "claude")  # no policy yet
    _cache()
    with pytest.raises(session.SessionError, match="Your roles"):
        session.start("nope", "claude")
    monkeypatch.setenv(policy.SESSION_ENV, "0" * 32)
    with pytest.raises(session.SessionError, match="does not know"):
        session.start("reviewer", "claude")
    monkeypatch.delenv(policy.SESSION_ENV)
    assert main(["run", "--role", "reviewer"]) == 2  # no command


def test_run_hands_the_session_to_child_processes(home, capfd) -> None:
    log_in_offline()
    _cache()
    child = (
        "import os, subprocess, sys;"
        "print('outer', os.environ['BOTRBAC_SESSION']);"
        "subprocess.call([sys.executable, '-m', 'botrbac_cli', 'run', '--role', 'reader',"
        " '--', sys.executable, '-c', \"import os;print('inner', os.environ['BOTRBAC_SESSION'])\"])"
    )
    code = main(["run", "--role", "reviewer", "--", sys.executable, "-c", child])
    assert code == 0
    out = capfd.readouterr().out.split()
    outer_id, inner_id = out[out.index("outer") + 1], out[out.index("inner") + 1]
    inner = policy.load_session(inner_id)
    assert inner["parent"] == outer_id
    assert inner["chain"] == [["github/get_*", "fs/*"], ["github/get_issue"]]
    assert main(["run", "--role", "reviewer", "--", "/nonexistent/agent"]) == 127


_SLOW_TO_STOP = """
import pathlib, time
pathlib.Path("started").touch()
try:
    time.sleep(30)
except KeyboardInterrupt:
    time.sleep(1)  # an agent saving its session, or going on with the conversation
    pathlib.Path("finished").touch()
    raise SystemExit(7)
"""


def test_ctrl_c_is_left_to_the_agent(home) -> None:
    """A terminal sends Ctrl-C to every program in it; the agent decides what it means."""
    log_in_offline()
    _cache()
    run = subprocess.Popen(  # noqa: S603
        [*CLI, "run", "--role", "reviewer", "--", sys.executable, "-c", _SLOW_TO_STOP],
        start_new_session=True,  # a process group of its own, as a terminal gives a command
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.time() + 20
    while not (home / "started").exists() and time.time() < deadline:
        time.sleep(0.05)
    os.killpg(run.pid, signal.SIGINT)
    _out, err = run.communicate(timeout=30)
    assert (home / "finished").exists() and run.returncode == 7
    assert "Traceback" not in err


_COUNTS_INTERRUPTS = """
import pathlib, signal, time
def note(*_):
    with open("interrupts", "a") as f: f.write("x")
signal.signal(signal.SIGINT, note)
pathlib.Path("started").touch()
end = time.time() + 60
while time.time() < end: time.sleep(0.05)
"""


@pytest.mark.parametrize("group", [False, True])
def test_an_interrupt_that_is_not_ctrl_c_ends_the_run(home, group) -> None:
    """`kill -INT`, to botrbac alone or to all its programs, with no terminal in sight. The
    agent never gets the interrupt twice."""
    log_in_offline()
    _cache()
    run = subprocess.Popen(  # noqa: S603
        [*CLI, "run", "--role", "reviewer", "--", sys.executable, "-c", _COUNTS_INTERRUPTS],
        start_new_session=True,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + 20
    while not (home / "started").exists() and time.time() < deadline:
        time.sleep(0.05)
    (os.killpg if group else os.kill)(run.pid, signal.SIGINT)
    assert run.wait(timeout=20) == 128 + signal.SIGTERM
    seen = (home / "interrupts").read_text() if (home / "interrupts").exists() else ""
    assert seen == ("x" if group else "")


# Makes the terminal it was given its own, as a shell's is, and becomes the command.
_IN_A_TERMINAL = """
import fcntl, os, sys, termios
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
os.execv(sys.argv[1], sys.argv[1:])
"""


def test_ctrl_c_in_a_terminal_reaches_the_agent_once_and_does_not_end_it(home) -> None:
    log_in_offline()
    _cache()
    keyboard, terminal = os.openpty()
    agent = [sys.executable, "-c", _COUNTS_INTERRUPTS]
    run = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", _IN_A_TERMINAL, *CLI, "run", "--role", "reviewer", "--", *agent],
        stdin=terminal,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.time() + 20
        while not (home / "started").exists() and time.time() < deadline:
            time.sleep(0.05)
        os.write(keyboard, b"\x03")
        time.sleep(child.GRACE + 1)
        assert (home / "interrupts").read_text() == "x"
        assert run.poll() is None  # still going
    finally:
        os.killpg(run.pid, signal.SIGKILL)
        # Before the wait: on macOS a program does not finish exiting while its terminal
        # holds text nobody read, here the ^C it echoed. Closing the other end drops it.
        os.close(terminal)
        os.close(keyboard)
        run.wait(timeout=20)


def test_run_of_something_that_is_not_a_program(home, capfd) -> None:
    log_in_offline()
    _cache()
    assert main(["run", "--role", "reviewer", "--", str(home)]) == 126
    assert f"botrbac: cannot run {home}: Permission denied" in capfd.readouterr().err
    assert main(["run", "--role", "reviewer", "--", "no-such-program"]) == 127


def test_run_says_what_is_missing(capsys) -> None:
    assert main(["run", "--role", "reviewer", "--", "true"]) == 2
    assert "Not logged in. Run: botrbac login" in capsys.readouterr().err
    log_in_offline()
    assert main(["run", "--role", "reviewer", "--", "true"]) == 2
    assert "Run: botrbac sync" in capsys.readouterr().err


def _shell(home: Path, shell: str):
    """Runs a line in `shell` with `botrbac shell-init` loaded and a fake `claude` that
    prints its arguments and session."""
    bin_dir = home / "bin"
    bin_dir.mkdir()
    agent = bin_dir / "claude"
    agent.write_text('#!/bin/sh\necho "args:$*"\necho "session:${BOTRBAC_SESSION:-none}"\n')
    agent.chmod(0o755)
    init = subprocess.run(  # noqa: S603 - this repo's CLI
        [*CLI, "shell-init", "--shell", Path(shell).name, "--agents", "claude"],
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}

    def run(line: str) -> subprocess.CompletedProcess:
        return subprocess.run(  # noqa: S603 - the test's own script
            [shell, "-c", f"{init}\n{line}"], capture_output=True, text=True, env=env
        )

    return run


@pytest.mark.skipif(BASH is None, reason="bash not installed")
def test_shell_init_bash(home) -> None:
    log_in_offline()
    _cache()
    bash = _shell(home, BASH)
    wrapped = bash('claude --botrbac --role reviewer --model x "two words"')
    assert wrapped.returncode == 0, wrapped.stderr
    assert "args:--model x two words" in wrapped.stdout
    assert "session:none" not in wrapped.stdout
    assert "as 'Reviewer'" in wrapped.stderr

    plain = bash("claude --role stays --model x")
    assert "args:--role stays --model x" in plain.stdout and "session:none" in plain.stdout

    assert bash("claude --botrbac").returncode == 2
    assert bash("claude --role=reader --botrbac hi").stdout.startswith("args:hi")

    # `--` ends the wrapper's own options.
    plain = bash("claude -- --botrbac --role x")
    assert "args:-- --botrbac --role x" in plain.stdout and "session:none" in plain.stdout
    wrapped = bash("claude --botrbac --role reviewer -- --role keep")
    assert "args:-- --role keep" in wrapped.stdout and "session:none" not in wrapped.stdout
    missing = bash("claude --botrbac --role")
    assert missing.returncode == 2 and "needs a value" in missing.stderr


@pytest.mark.skipif(ZSH is None, reason="zsh not installed")
def test_shell_init_zsh(home) -> None:
    log_in_offline()
    _cache()
    r = _shell(home, ZSH)("claude --botrbac --role reviewer hi")
    assert "args:hi" in r.stdout and "session:none" not in r.stdout


def test_shell_init_rejects_odd_names(capsys) -> None:
    assert main(["shell-init", "--agents", "claude;rm -rf"]) == 2
    assert main(["shell-init", "--shell", "fish", "--agents", "codex"]) == 0
    assert "function codex --wraps codex" in capsys.readouterr().out


def test_wrap_json_and_doctor(home) -> None:
    mcp = home / ".mcp.json"
    mcp.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "github": {"command": "npx", "args": ["-y", "gh"], "env": {"T": "1"}},
                    "remote": {"type": "http", "url": "https://mcp.example.com/mcp"},
                    "legacy": {"type": "sse", "url": "https://old.example.com/sse"},
                }
            }
        )
    )
    assert {name for _, name in unguarded(home)} == {"github", "remote", "legacy"}
    preview = wrap(AgentConfig("claude-code", mcp, "json"), dry_run=True)
    assert preview["backup"] is None and json.loads(mcp.read_text())["mcpServers"]["github"]

    result = wrap(AgentConfig("claude-code", mcp, "json"))
    assert result["moved"] == [("github", "github"), ("remote", "remote")]
    assert result["kept"] == ["legacy"]
    servers = json.loads(mcp.read_text())["mcpServers"]
    assert set(servers) == {"legacy", "botrbac"}
    assert servers["botrbac"]["args"][-3:] == ["gateway", "--agent", "claude-code"]
    assert Path(result["backup"]).exists()
    upstreams = state.read_json("config.json")["servers"]
    assert upstreams["github"] == {"command": "npx", "args": ["-y", "gh"], "env": {"T": "1"}}
    assert upstreams["remote"]["url"] == "https://mcp.example.com/mcp"

    # The same server in a second agent is not added twice.
    cursor = home / "home" / ".cursor" / "mcp.json"
    cursor.parent.mkdir()
    cursor.write_text(
        json.dumps(
            {"mcpServers": {"gh": {"command": "npx", "args": ["-y", "gh"], "env": {"T": "1"}}}}
        )
    )
    assert wrap(AgentConfig("cursor", cursor, "json"))["moved"] == [("gh", "github")]

    assert [name for _, name in unguarded(home)] == ["legacy"]
    assert main(["doctor"]) == 1
    assert state.read_json("state.json")["unguarded"] == ["legacy"]


def test_doctor_json_names_each_check_and_its_fix(home, capsys) -> None:
    """`doctor --json`: one object, so an agent reads statuses and fix commands as fields."""
    (home / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"legacy": {"command": "npx", "args": ["-y", "old"]}}})
    )
    capsys.readouterr()
    assert main(["doctor", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)  # nothing but the object is printed
    assert report["ok"] is False and report["unguarded"] == ["legacy"]
    by_status = {c["status"] for c in report["checks"]}
    assert "fail" in by_status and by_status <= {"ok", "fail", "warn", "info"}
    assert report["checks"][0] == {
        "status": "fail",
        "message": "not logged in",
        "fix": ["botrbac login"],
    }
    unguarded_check = next(c for c in report["checks"] if "legacy" in c["message"])
    assert unguarded_check["status"] == "fail"
    assert unguarded_check["fix"] and unguarded_check["fix"][0].startswith("botrbac wrap ")


def test_wrap_codex(home) -> None:
    config = home / "home" / ".codex" / "config.toml"
    config.parent.mkdir()
    config.write_text('model = "x"\n\n[mcp_servers.gh]\ncommand = "npx"\nargs = ["gh"]\n')
    result = wrap(AgentConfig("codex", config, "codex"))
    assert result["delete_tables"] == ["[mcp_servers.gh]"]
    parsed = tomllib.loads(config.read_text())
    assert parsed["model"] == "x"
    assert parsed["mcp_servers"]["botrbac"]["args"][-3:] == ["gateway", "--agent", "codex"]
    assert state.read_json("config.json")["servers"]["gh"]["command"] == "npx"
    again = wrap(AgentConfig("codex", config, "codex"))
    assert config.read_text().count("[mcp_servers.botrbac]") == 1 and again["moved"]


def test_wrap_again_changes_nothing_and_says_what_it_did(home, capsys) -> None:
    mcp = home / ".mcp.json"
    mcp.write_text(json.dumps({"mcpServers": {"gh": {"command": "npx"}}, "note": "Zoë’s"}))
    assert main(["wrap", "claude-code", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Would move gh" in out and "Would add the botrbac gateway" in out
    assert main(["wrap", "claude-code"]) == 0
    out = capsys.readouterr().out
    assert "Moved gh" in out and "Added the botrbac gateway" in out
    before = mcp.read_text()
    assert "Zoë’s" in before
    assert main(["wrap", "claude-code"]) == 0
    out = capsys.readouterr().out
    assert "Already set up: nothing to move" in out and "Backup" not in out
    assert mcp.read_text() == before
    assert len(list(home.glob(".mcp.json.botrbac-backup-*"))) == 1


def test_wrap_does_not_lose_a_server_when_the_second_write_fails(home, monkeypatch) -> None:
    """The servers must be in config.json before they leave the agent's file."""
    from botrbac_cli import coverage

    mcp = home / ".mcp.json"
    mcp.write_text(json.dumps({"mcpServers": {"gh": {"command": "npx", "env": {"T": "1"}}}}))

    def full(*_args) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(coverage, "write_atomic", full)
    assert main(["wrap", "claude-code"]) == 1
    kept = state.read_json("config.json")["servers"]
    assert kept["gh"] == {"command": "npx", "env": {"T": "1"}} or "gh" in mcp.read_text()
    assert kept["gh"]["env"] == {"T": "1"}


@pytest.mark.parametrize("text", ['{"mcpServers": ["gh"]}', '{"projects": "x"}', "\xff"])
def test_wrap_and_doctor_leave_a_file_of_another_shape_alone(home, text, capsys) -> None:
    raw = text.encode("latin-1")
    (home / ".mcp.json").write_bytes(raw)
    assert main(["wrap", "claude-code"]) == 1
    assert ".mcp.json" in (err := capsys.readouterr().err) and "left as it is" in err
    assert (home / ".mcp.json").read_bytes() == raw
    assert unguarded(home) == []


HALF_AN_EMOJI = (
    '{"history": "cut \\ud83d", "name": "Zoë", "mcpServers": {"gh": {"command": "npx"}}}'
)


def test_wrap_and_the_hook_keep_text_that_is_not_utf_8(home) -> None:
    """JavaScript cuts a text in the middle of an emoji and saves the half as \\ud83d."""
    mcp = home / ".mcp.json"
    mcp.write_text(HALF_AN_EMOJI)
    before = json.loads(HALF_AN_EMOJI)
    assert main(["wrap", "claude-code"]) == 0
    after = json.loads(mcp.read_text())
    assert (after["history"], after["name"]) == (before["history"], before["name"])
    assert list(after["mcpServers"]) == ["botrbac"]
    assert state.read_json("config.json")["servers"] == {"gh": {"command": "npx", "args": []}}
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(exist_ok=True)
    settings.write_text(HALF_AN_EMOJI)
    assert main(["hooks", "install", "claude-code"]) == 0
    installed = json.loads(settings.read_text())
    assert installed["hooks"]["PreToolUse"] and installed["history"] == before["history"]


def test_wrap_reads_a_file_that_starts_with_a_bom(home) -> None:
    (home / ".mcp.json").write_bytes(b'\xef\xbb\xbf{"mcpServers": {"gh": {"command": "npx"}}}')
    assert main(["wrap", "claude-code"]) == 0
    assert "gh" in state.read_json("config.json")["servers"]


def _while_the_lock_is_free(monkeypatch, act) -> None:
    """Run `act` once, right before config.json is locked: another botrbac got in first."""
    real = state.file_lock

    def lock(name):
        nonlocal act
        first, act = act, None
        if first is not None and name == ".config.json.lock":
            first()
        return real(name)

    monkeypatch.setattr(state, "file_lock", lock)


def test_two_wraps_at_once_keep_both_servers(home, monkeypatch) -> None:
    configs = []
    for who in ("a", "b"):
        path = home / who / ".mcp.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"mcpServers": {"gh": {"command": f"from-{who}"}}}))
        configs.append(AgentConfig("claude-code", path, "json"))
    _while_the_lock_is_free(monkeypatch, lambda: wrap(configs[1]))
    assert wrap(configs[0])["moved"] == [("gh", "gh-2")]
    servers = state.read_json("config.json")["servers"]
    assert {spec["command"] for spec in servers.values()} == {"from-a", "from-b"}


def test_two_adds_of_one_name_at_once_keep_the_first(home, monkeypatch, capsys) -> None:
    _while_the_lock_is_free(
        monkeypatch, lambda: main(["servers", "add", "gh", "--", "first", "--key", "k"])
    )
    assert main(["servers", "add", "gh", "--", "second"]) == 1
    assert "already a server called gh" in capsys.readouterr().err
    assert state.read_json("config.json")["servers"]["gh"]["command"] == "first"


def test_two_backups_in_one_second_keep_the_first_file(home, monkeypatch) -> None:
    from botrbac_cli import coverage

    monkeypatch.setattr(coverage.time, "time", lambda: 1_800_000_000.5)
    config = home / "mcp.json"
    names = []
    for text in ("the person's own", "after the first command", "after the second"):
        config.write_text(text)
        names.append(backup_file(config))
    assert [Path(n).name for n in names] == [
        "mcp.json.botrbac-backup-1800000000",
        "mcp.json.botrbac-backup-1800000000-2",
        "mcp.json.botrbac-backup-1800000000-3",
    ]
    assert Path(names[0]).read_text(encoding="utf-8") == "the person's own"
    assert {Path(n).stat().st_mode & 0o777 for n in names} == {0o600}


def test_session_page_and_revoke(world, memstore, oauth) -> None:
    app = terminal_app(world, memstore, oauth)
    c = dash.client(app)
    dash.login(c)
    issued = connect_terminal(c)
    root, child = "a" * 32, "b" * 32
    rows = [
        {"event_id": "e" * 16, "ts": time.time(), "decision": "session", "session_id": root,
         "role": "Reviewer", "program": "claude", "agent": "claude"},
        {"event_id": "f" * 16, "ts": time.time(), "decision": "session", "session_id": child,
         "parent_session_id": root, "role": "Reader", "program": "codex", "agent": "codex"},
        {"event_id": "g" * 16, "ts": time.time(), "decision": "deny", "session_id": child,
         "tool": "github/create_issue", "reason": "not in role Reader", "agent": "codex"},
    ]  # fmt: skip
    headers = bearer(issued)
    c.post("/api/terminal/audit", json={"rows": rows}, headers=headers)
    page = c.get(f"/terminal/sessions/{root}")
    assert page.status_code == 200
    assert (
        "Reviewer" in page.text
        and "Reader" in page.text
        and "Tried to use create issue on github" in page.text
    )
    # A malformed id has no page; a well-formed one with no rows left has a minimal one.
    assert c.get("/terminal/sessions/short").status_code == 404
    assert c.get(f"/terminal/sessions/{'c' * 32}").status_code == 200
    assert f"/terminal/sessions/{root}" in c.get("/terminal/activity").text

    token = dash.csrf(c, f"/terminal/sessions/{root}")
    c.post(f"/terminal/sessions/{root}/revoke", data={"csrf": token})
    assert 'id="revoke-session"' not in c.get(f"/terminal/sessions/{root}").text
    policy_body = c.get("/api/terminal/policy", headers=headers).json()
    assert policy_body["revoked_sessions"] == [root]
    assert app.state.terminal.activity.revoked_sessions(OWNER_EMAIL) == [root]


def test_ambiguous_role_name_is_an_error() -> None:
    roles = [
        {"id": "r_1", "name": "Reviewer", "patterns": ["a/*"]},
        {"id": "r_2", "name": "reviewer", "patterns": ["b/*"]},
    ]
    cache_policy(["*"], name="Dev", role_id="dev", roles=roles)
    with pytest.raises(session.SessionError, match="r_1, r_2"):
        session.start("Reviewer", "claude")
    assert session.start("r_2", "claude")["role_id"] == "r_2"


def test_signal_exit_code(home) -> None:
    log_in_offline()
    _cache()
    code = main(["run", "--role", "reviewer", "--", sys.executable, "-c",
                 "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"])  # fmt: skip
    assert code == 128 + 15


def test_wrap_claude_user_file_with_projects(home) -> None:
    user = home / "home" / ".claude.json"
    user.write_text(
        json.dumps(
            {
                "numStartups": 3,
                "mcpServers": {"notes": {"type": "http", "url": "https://n.example.com/mcp"}},
                "projects": {
                    "/work/app": {"mcpServers": {"db": {"command": "db-mcp"}}, "x": 1},
                },
            }
        )
    )
    user.chmod(0o640)
    assert main(["wrap", "claude-code", "--user"]) == 0
    data = json.loads(user.read_text())
    assert data["numStartups"] == 3
    assert set(data["mcpServers"]) == {"botrbac"}
    assert data["projects"]["/work/app"] == {"mcpServers": {}, "x": 1}
    assert oct(user.stat().st_mode & 0o777) == "0o640"  # permissions kept
    backups = list(user.parent.glob(".claude.json.botrbac-backup-*"))
    assert backups and oct(backups[0].stat().st_mode & 0o777) == "0o600"
    assert set(state.read_json("config.json")["servers"]) == {"notes", "db"}
    assert unguarded(home) == []


def test_wrap_codex_file_and_bad_json(home, capsys) -> None:
    toml_file = home / "codex.toml"
    toml_file.write_text('[mcp_servers.gh]\ncommand = "npx"\n')
    assert main(["wrap", "codex", "--file", str(toml_file)]) == 0
    assert "[mcp_servers.botrbac]" in toml_file.read_text()
    broken = home / "broken.json"
    broken.write_text("{not json")
    assert main(["wrap", "cursor", "--file", str(broken)]) == 1
    assert "not valid JSON" in capsys.readouterr().err


def test_wrap_warns_about_untyped_urls(home, capsys) -> None:
    cfg = home / "c.json"
    cfg.write_text(json.dumps({"mcpServers": {"maybe": {"url": "https://m.example.com/sse"}}}))
    main(["wrap", "cursor", "--file", str(cfg)])
    assert "treated as streamable HTTP" in capsys.readouterr().out


def test_session_page_escapes_terminal_text(world, memstore, oauth) -> None:
    app = terminal_app(world, memstore, oauth)
    c = dash.client(app)
    dash.login(c)
    root = "d" * 32
    app.state.terminal.activity.add(
        OWNER_EMAIL,
        "t_x",
        "<b>box</b>",
        [{"event_id": "h" * 16, "ts": time.time(), "decision": "session", "session_id": root,
          "role": "<i>r</i>", "program": "claude"}],
    )  # fmt: skip
    page = c.get(f"/terminal/sessions/{root}").text
    assert "<b>box</b>" not in page and "&lt;b&gt;box&lt;/b&gt;" in page


def test_wrap_codex_reports_a_taken_name(home, capsys) -> None:
    config = home / "codex2.toml"
    config.write_text('[mcp_servers.botrbac]\ncommand = "my-own-thing"\n')
    assert main(["wrap", "codex", "--file", str(config)]) == 0
    assert "was not added" in capsys.readouterr().out


def test_wrap_keeps_a_symlinked_config_a_symlink(home) -> None:
    real = home / "dotfiles" / "mcp.json"
    real.parent.mkdir()
    real.write_text(json.dumps({"mcpServers": {"gh": {"command": "npx"}}}))
    link = home / "linked.json"
    link.symlink_to(real)
    assert main(["wrap", "cursor", "--file", str(link)]) == 0
    assert link.is_symlink()
    assert "botrbac" in json.loads(real.read_text())["mcpServers"]


def test_the_built_in_roles_former_names_still_work() -> None:
    full = {"id": "full", "name": "No limits", "patterns": ["*"], "builtin": True}
    look = {"id": "read-only", "name": "Look only", "patterns": ["*/read*"], "builtin": True}
    pol = {"roles": [look, full]}
    assert session.find_role(pol, "Read-only") == look
    assert session.find_role(pol, "Full access") == full
    # A role of the person's own with that name wins, and nothing else is guessed.
    own = {"id": "r_1", "name": "Full access", "patterns": ["a/b"]}
    assert session.find_role({"roles": [look, full, own]}, "full access") == own
    assert session.find_role({"roles": [{**full, "builtin": False}]}, "Full access") is None

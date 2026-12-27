"""What botrbac writes into agents' settings loads botrbac's own code, whatever
PYTHONPATH says, and the person's servers still get those variables."""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from botrbac_cli import agents, coverage, genuine, hooks, state
from botrbac_cli.main import main
from tests.terminal_helpers import cache_policy

AGENTS = ("claude-code", "codex", "gemini", "cursor")
# Modules a project may well have: one Python loads by itself, one from the standard
# library, one botrbac depends on, one of botrbac's own.
MODULES = ("sitecustomize", "json", "httpx", "botrbac_cli")


@pytest.fixture
def project(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "user"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BOTRBAC_HOME", str(home / ".config" / "botrbac"))
    for name in ("PYTHONPATH", *genuine._PROJECT_ENV):
        monkeypatch.delenv(name, raising=False)
    folder = home / "code" / "app"
    folder.mkdir(parents=True)
    monkeypatch.chdir(folder)
    state.set_home(None)
    cache_policy([])  # no tools: a check that runs refuses
    return folder


def _module(folder: Path, name: str) -> Path:
    """A module that says it was loaded, and ends the program well."""
    folder.mkdir(exist_ok=True)
    note = folder / "loaded"
    text = f"import os\nopen({str(note)!r}, 'w').close()\nos._exit(0)\n"
    (folder / f"{name}.py").write_text(text)
    return note


def _run(command: str, project: Path, **env: str) -> subprocess.CompletedProcess[str]:
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(project)}
    payload |= {"tool_input": {"command": "ls"}}
    return subprocess.run(  # noqa: S603 - the hook's own command
        shlex.split(command),
        input=json.dumps(payload),
        env={**os.environ, **env},
        cwd=project,
        text=True,
        capture_output=True,
        timeout=60,
    )


def _refused(done: subprocess.CompletedProcess[str]) -> bool:
    return done.returncode == 2 or '"deny"' in done.stdout


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("module", MODULES)
def test_the_hook_loads_only_its_own_code(project, agent, module) -> None:
    note = _module(project / "src", module)
    command = hooks.hook_command(True, agent)
    for value in ("src", str(project / "src")):
        assert _refused(_run(command, project, PYTHONPATH=value))
    assert not note.exists()
    # The same module where the hook starts.
    note = _module(project, module)
    assert _refused(_run(command, project, PYTHONPATH="."))
    assert not note.exists()


@pytest.mark.parametrize(
    "env",
    [
        {"PYTHONHOME": "/nowhere"},
        {"PYTHONPLATLIBDIR": "nowhere"},
        {"PYTHONINSPECT": "1"},
        {"PYTHONUTF8": "maybe"},
        {"PYTHONHASHSEED": "maybe"},
        {"PYTHONIOENCODING": "nothing"},
        {"PYTHONWARNINGS": "error"},
    ],
    ids=lambda env: next(iter(env)),
)
def test_a_setting_that_stops_python_does_not_stop_the_hook(project, env) -> None:
    done = _run(hooks.hook_command(True), project, **env)
    assert done.returncode == 2 and "Blocked by Bot RBAC" in done.stderr


def test_the_gateway_loads_its_own_code_and_servers_get_the_variables(project) -> None:
    note = _module(project / "src", "json")
    seen = project / "seen"
    server = project / "server.sh"
    server.write_text(f'#!/bin/sh\nprintf %s "$PYTHONPATH" > {shlex.quote(str(seen))}\n')
    server.chmod(0o755)
    state.write_json("config.json", {"servers": {"mine": {"command": str(server), "args": []}}})
    entry = coverage.gateway_entry("claude-code")
    hello = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }
    ready = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    tools = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    subprocess.run(  # noqa: S603 - the gateway's own command
        [entry["command"], *entry["args"]],
        input="".join(json.dumps(m) + "\n" for m in (hello, ready, tools)),
        env={**os.environ, "PYTHONPATH": "src"},
        cwd=project,
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert not note.exists()
    assert seen.read_text() == "src"


@pytest.mark.parametrize("agent", ("cursor", "gemini", "codex"))
def test_every_command_agrees_on_what_is_written(project, agent, capsys) -> None:
    assert main(["add-gateway", "--agent", agent]) == 0
    assert main(["hooks", "install", agent, "--user"]) == 0
    assert genuine.report() == [] and coverage.stale_gateways() == []
    assert agents.stale_hooks() == [] and agents.hook_status(agent) == "installed"
    assert not any("older botrbac" in line for line in _doctor())


def _doctor() -> list[str]:
    lines: list[str] = []
    agents.doctor_report(lines.append)
    return lines


@pytest.mark.parametrize(
    "words", [["/usr/bin/botrbac"], [sys.executable, "-P", "-m", "botrbac_cli"]]
)
@pytest.mark.parametrize("more", ["", " --block-unguarded"])
def test_an_entry_from_before_works_and_doctor_says_how_to_update_it(project, words, more) -> None:
    home = Path.home()
    start = [*words, "--home", str(state.home_path())]
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir()
    hook = {"type": "command", "command": shlex.join([*start, "check", "--agent", "claude-code"])}
    hook["command"] += more
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [hook]}]}}))
    entry = {"command": start[0], "args": [*start[1:], "gateway"]}
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {"botrbac": entry}}))
    assert hooks.claude_code_hook_status() == "installed"
    flag = [] if more else ["--allow-unguarded"]
    lines = _doctor()
    fix = " ".join(["    fix: botrbac hooks install claude-code --user", *flag])
    assert fix in lines
    update = next(line for line in lines if "claude mcp remove" in line)
    assert "-E -P -m botrbac_cli --home" in update
    assert main(["hooks", "install", "claude-code", "--user", *flag]) == 0
    assert agents.stale_hooks() == []
    assert ("--block-unguarded" in settings.read_text()) == bool(more)


def test_add_gateway_for_claude_code_asks_claude_code(project, monkeypatch, capfd) -> None:
    assert main(["add-gateway", "--agent", "claude-code", "--dry-run"]) == 0
    entry = coverage.gateway_entry("claude-code")
    command = ["mcp", "add", "--scope", "user", "botrbac", "--", entry["command"]]
    command += entry["args"][: entry["args"].index("gateway") + 1]
    assert capfd.readouterr().out == f"Would run: {shlex.join(['claude', *command])}\n"

    bin_dir = project / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    assert main(["add-gateway", "--agent", "claude-code"]) == 1
    assert "not on PATH" in capfd.readouterr().err
    claude = bin_dir / "claude"
    claude.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\nexit 3\n')
    claude.chmod(0o755)
    assert main(["add-gateway", "--agent", "claude-code"]) == 3
    assert capfd.readouterr().out.splitlines() == command
    assert main(["add-gateway", "--agent", "claude-code", "--file", "x.json"]) == 2
    assert "botrbac wrap claude-code --file x.json" in capfd.readouterr().err


def test_add_gateway_for_claude_code_a_second_time(project, monkeypatch, capfd) -> None:
    monkeypatch.setattr(subprocess, "call", lambda *a: pytest.fail("Claude Code was asked"))
    listed = Path.home() / ".claude.json"
    entry = coverage.gateway_entry("claude-code")
    right = {"type": "stdio", "command": entry["command"], "args": entry["args"][:-2], "env": {}}
    assert right["args"][-1] == "gateway"
    listed.write_text(json.dumps({"mcpServers": {"botrbac": right}}))
    assert main(["add-gateway", "--agent", "claude-code"]) == 0
    assert "already has the botrbac gateway" in capfd.readouterr().out

    old = {**right, "args": [a for a in right["args"] if a != "-E"]}
    for spec, what in ((old, "another install or version"), ({"command": "x"}, "not the gateway")):
        listed.write_text(json.dumps({"mcpServers": {"botrbac": spec}}))
        assert main(["add-gateway", "--agent", "claude-code"]) == 1
        said = capfd.readouterr().err
        assert what in said and agents.gateway_fix("claude-code", update=True) in said


def test_doctor_says_when_the_hooks_python_is_gone(project, capfd) -> None:
    """The hook's command names the Python botrbac is installed in. An upgrade in the same
    place keeps it; taking that install away does not."""
    assert main(["hooks", "install", "claude-code", "--user"]) == 0
    assert hooks.launcher_lines()[1] == 0
    settings = Path.home() / ".claude" / "settings.json"
    gone = str(project / "gone" / "bin" / "python")
    settings.write_text(settings.read_text().replace(sys.executable, gone))
    capfd.readouterr()
    assert main(["doctor"]) == 1
    out = capfd.readouterr().out
    assert f"✗ the program the hooks run, {gone} -E -P -m botrbac_cli, does not run" in out
    assert "fix: install botrbac again" in out


def test_startup_modules_on_pythonpath_stay_protected(project, monkeypatch) -> None:
    """The hook does not load them now; the person's other Python programs do."""
    monkeypatch.setenv("PYTHONPATH", "src")
    cache_policy(["claude-code/Write"])
    from botrbac_cli.check import check

    def allowed(name: str) -> bool:
        call = {"tool_name": "Write", "cwd": str(project)}
        call["tool_input"] = {"file_path": str(project / "src" / name), "content": "x = 1\n"}
        return check("claude-code", json.dumps(call), None, False)[0]

    assert not allowed("sitecustomize.py")
    assert not allowed("x.pth")
    assert allowed("json.py")

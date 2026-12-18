"""Regressions from the 2026-12-07 audit, Terminal side.

- A read tool handed a folder (Gemini CLI's `read_many_files`) read botrbac's login file
  and signing key under the Read-only role.
- An agent could uninstall botrbac, after which its hook cannot run and most agents let
  every call through.
- `botrbac check` exited 1 with a traceback when its folder could not be used, which
  agents read as "allow".
- One web MCP server that could not be reached took the whole gateway down.
- Cursor's `Read` and Gemini CLI's `glob` were not in the Read-only role.
"""

import io
import shutil
import sys
from contextlib import AsyncExitStack
from pathlib import Path

import pytest

from botrbac_cli import main as cli
from botrbac_cli import policy, protect, state
from botrbac_cli.gateway import Gateway
from botrbac_cli.patterns import matches
from botrbac_cli.protect import refusal
from botrbac_cli.queue import AuditQueue
from scoped_drive_mcp.terminal.roles import BUILTIN, READ_ONLY
from tests.terminal_helpers import cache_policy

FAKE = str(Path(__file__).parent / "fixtures" / "fake_upstream.py")


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    botrbac = home / ".config" / "botrbac"
    botrbac.mkdir(parents=True)
    (botrbac / "credentials.json").write_text("{}")
    (botrbac / "terminal_key.json").write_text("{}")
    proj = tmp_path / "proj"
    (proj / "src").mkdir(parents=True)
    (proj / "src" / "app.py").write_text("")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BOTRBAC_HOME", str(botrbac))
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    monkeypatch.chdir(proj)
    return tmp_path


# ---- reading the login through a folder ------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("read_many_files", {"paths": ["~/.config/botrbac"]}),
        ("gemini/read_many_files", {"paths": ["~/.config/botrbac/"]}),
        ("read_many_files", {"paths": ["src", "~/.config"]}),
        ("read_many_files", {"paths": ["~"]}),
        ("read_many_files", {"paths": ["~/.config/**/*.json"]}),
        ("read_many_files", {"paths": ["~/.config/bot*/**"]}),
        ("read_many_files", {"paths": ["src"], "include": ["../home/.config/botrbac"]}),
        ("mcp__fs__read_multiple_files", {"paths": ["~/.config/botrbac"]}),
        ("Read", {"file_path": "~/.config/botrbac"}),
    ],
)
def test_a_read_tool_is_refused_a_folder_that_holds_the_login(tool, arguments) -> None:
    why = refusal(tool, arguments)
    assert why and "login file" in why


def test_a_glob_from_the_home_folder_is_refused_to_a_tool_that_reads_contents(home) -> None:
    why = refusal("read_many_files", {"paths": ["**/*.json"]}, cwd=str(home / "home"))
    assert why and "login file" in why


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("read_many_files", {"paths": ["src/**/*.py"]}),
        ("read_many_files", {"paths": ["."]}),
        ("Read", {"file_path": "src/app.py"}),
        # What a search looks for is text, not a path.
        ("Grep", {"pattern": "..", "path": "src"}),
        ("Grep", {"pattern": "~", "path": "src"}),
        # Tools that give only names back may still look.
        ("Glob", {"pattern": "**/*", "path": "~"}),
        ("LS", {"path": "~/.config/botrbac"}),
        ("list_directory", {"path": "~/.config"}),
    ],
)
def test_ordinary_reads_and_name_listings_still_pass(tool, arguments) -> None:
    assert refusal(tool, arguments) is None


# ---- taking botrbac itself out ---------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "pip uninstall -y botrbac",
        "pip3 uninstall botrbac",
        "python -m pip uninstall -y scoped-drive-mcp",
        "uv pip uninstall botrbac",
        "uv tool uninstall scoped-drive-mcp",
        "pipx uninstall scoped_drive_mcp",
        "cd /tmp && uv tool uninstall 'scoped-drive-mcp'",
        # The forms that name no package and take every tool out.
        "pipx uninstall-all",
        "uv tool uninstall --all",
    ],
)
def test_uninstalling_botrbac_is_refused(command) -> None:
    why = refusal("Bash", {"command": command})
    assert why and "uninstall botrbac" in why


@pytest.mark.parametrize(
    "command",
    [
        "pip install requests",
        "pip uninstall -y requests",
        "uv remove httpx",
        "uv tool uninstall ruff; echo botrbac",
        "uv tool install --all-extras ruff",
        "uv tool install ruff",
        "uv pip install --force-reinstall requests",
        "pip install --all-releases x; echo uninstall",
    ],
)
def test_other_package_commands_pass(command) -> None:
    assert refusal("Bash", {"command": command}) is None


def test_removing_botrbacs_program_is_refused(home, monkeypatch) -> None:
    venv = home / "tools" / "scoped-drive-mcp"
    (venv / "bin").mkdir(parents=True)
    program = venv / "bin" / "botrbac"
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    link = home / "home" / ".local" / "bin" / "botrbac"
    link.parent.mkdir(parents=True)
    link.symlink_to(program)
    monkeypatch.setattr(shutil, "which", lambda name: str(link) if name == "botrbac" else None)
    monkeypatch.setattr(sys, "argv", ["pytest"])
    for command in (
        f"rm {link}",
        "rm ~/.local/bin/botrbac",
        f"mv {program} /tmp/x",
        f"rm -rf {venv}",
        "rm -rf ~/.local",
    ):
        assert refusal("Bash", {"command": command}), command
    # Running it, or looking at it, is not removing it.
    for command in (f"{link} status", f"ls -l {link}", "rm -rf build", "rm -rf ~/.cache/pip"):
        assert refusal("Bash", {"command": command}) is None, command
    assert {link, program} <= set(protect._program_files())


def test_removing_the_code_botrbac_runs_is_refused() -> None:
    code = Path(protect.__file__).resolve().parent
    assert code in protect._program_files()
    for command in (f"rm -rf {code}", f"rm -rf {code.parent}", f"mv {code} /tmp/x"):
        assert refusal("Bash", {"command": command}), command
    assert refusal("Bash", {"command": f"ls {code}"}) is None


@pytest.mark.parametrize("tool", ["lsp_read", "status_report", "listen_and_read", "statistics"])
def test_a_name_that_only_starts_like_a_listing_is_not_one(tool) -> None:
    # `ls`, `stat` and `list` exempt a tool only as its first whole word.
    if protect.is_read_only(tool):
        assert protect._reads_contents(tool)
    assert not protect._reads_contents("list_directory")
    assert not protect._reads_contents("listFiles")
    assert not protect._reads_contents("stat_file")


# ---- the hook fails closed -------------------------------------------------------------


def test_check_blocks_when_its_folder_cannot_be_used(tmp_path, monkeypatch, capsys) -> None:
    not_a_folder = tmp_path / "afile"
    not_a_folder.write_text("x")
    monkeypatch.setattr("sys.stdin", io.StringIO('{"tool_name": "Read"}'))
    monkeypatch.setattr(state, "_HOME_OVERRIDE", None)  # put back after `--home`
    code = cli.main(["--home", str(not_a_folder), "check", "--agent", "claude-code"])
    assert code == 2
    assert "Blocked by Bot RBAC" in capsys.readouterr().err


def test_check_blocks_on_any_error_and_other_commands_still_raise(monkeypatch, capsys) -> None:
    def boom(*_a, **_k):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr("botrbac_cli.check.run", boom)
    assert cli.main(["check", "--agent", "claude-code"]) == 2
    assert "disk on fire" in capsys.readouterr().err
    monkeypatch.setattr(cli, "cmd_status", boom)
    with pytest.raises(RuntimeError):
        cli.main(["status"])


# ---- one dead web server does not stop the gateway -------------------------------------


@pytest.mark.anyio
async def test_gateway_survives_a_web_server_it_cannot_reach(capfd) -> None:
    cache_policy(["github/get_*"])
    gateway = Gateway(policy.Enforcer(), AuditQueue(), agent="test-agent")
    servers = {
        "web": {"url": "http://127.0.0.1:9/mcp"},
        "github": {"command": sys.executable, "args": [FAKE]},
        "broken": {"command": "/nonexistent/x"},
    }
    async with AsyncExitStack() as stack:
        await gateway.connect(stack, servers)
        assert set(gateway.failed) == {"web", "broken"}
        assert [t.name for t in gateway.visible_tools()] == ["github__get_issue"]
        ok = await gateway.call("github__get_issue", {"number": 7})
        assert not ok.isError and "issue 7" in ok.content[0].text
    assert "could not start web" in capfd.readouterr().err


# ---- the Read-only role covers every agent's file read ---------------------------------


@pytest.mark.parametrize(
    "tool",
    ["cursor/Read", "gemini/glob", "gemini/read_file", "claude-code/Read", "codex/read_file"],
)
def test_read_only_allows_each_agents_file_read(tool) -> None:
    assert any(matches(p, tool) for p in BUILTIN[READ_ONLY].patterns)


@pytest.mark.parametrize("tool", ["cursor/Shell", "cursor/Write", "gemini/write_file"])
def test_read_only_still_refuses_writes_and_the_shell(tool) -> None:
    assert not any(matches(p, tool) for p in BUILTIN[READ_ONLY].patterns)

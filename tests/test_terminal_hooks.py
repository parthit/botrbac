"""Terminal: `botrbac check` for agents' own tools, and hook installation."""

import io
import json
import subprocess
import sys

import pytest

from botrbac_cli import policy, state
from botrbac_cli.check import check, classify, tool_name
from botrbac_cli.hooks import install_claude_code
from botrbac_cli.main import main
from botrbac_cli.queue import AuditQueue
from tests.terminal_helpers import cache_policy


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "botrbac"))
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    cache_policy(["claude-code/Read", "claude-code/Bash", "github/get_*"], name="Coder")
    return tmp_path


def _hook(name: str) -> str:
    return json.dumps({"hook_event_name": "PreToolUse", "tool_name": name, "tool_input": {}})


def _settings(home, folder: str, text: str = "{}"):
    path = home / folder / ".claude" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_text(text)
    return path


def test_tool_name_shapes() -> None:
    assert tool_name({"tool_name": "Bash"}) == "Bash"
    assert tool_name({"toolName": "shell"}) == "shell"
    assert tool_name({"tool": {"name": "edit"}}) == "edit"
    assert tool_name(["x"]) == ""


def test_classify() -> None:
    assert classify("claude-code", "Bash") == ("claude-code/Bash", False)
    assert classify("claude-code", "mcp__botrbac__github__get_issue") == ("", False)
    assert classify("claude-code", "mcp__github__get_issue") == ("github/get_issue", True)
    assert classify("Gemini CLI", "run_shell_command") == ("gemini-cli/run_shell_command", False)


def test_check_decisions() -> None:
    assert check("claude-code", _hook("Bash"), None, False)[0]
    allowed, reason = check("claude-code", _hook("Write"), None, False)
    assert not allowed and "claude-code/Write" in reason and "Coder" in reason
    assert check("claude-code", _hook("mcp__botrbac__github__delete_repo"), None, True)[0]
    assert check("claude-code", _hook("mcp__github__get_issue"), None, False)[0]
    blocked, why = check("claude-code", _hook("mcp__github__get_issue"), None, True)
    assert not blocked and "gateway" in why
    assert not check("claude-code", "not json", None, False)[0]
    assert not check("claude-code", "{}", None, False)[0]
    assert check("codex", "", "Read", False)[0] is False  # codex/Read is not in the role
    assert check("claude-code", "", "Read", False)[0]
    assert not check("claude-code", "", "read", False)[0]  # tool names are case-sensitive

    rows = AuditQueue().pending()
    assert {r["via"] for r in rows} == {"hook"}
    assert [r["decision"] for r in rows] == [
        "allow",
        "deny",
        "allow",
        "deny",
        "deny",
        "allow",
        "deny",
    ]


def test_check_command_exit_codes(monkeypatch, capsys) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(_hook("Read")))
    assert main(["check", "--agent", "claude-code"]) == 0
    monkeypatch.setattr(sys, "stdin", io.StringIO(_hook("Edit")))
    assert main(["check", "--agent", "claude-code"]) == 2
    assert "Blocked by Bot RBAC" in capsys.readouterr().err
    assert main(["check", "--agent", "codex", "--tool", "Edit", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["decision"] == "deny"


def test_check_without_policy_blocks(home) -> None:
    state.remove("policy.json")
    assert not check("claude-code", _hook("Read"), None, False)[0]


def test_install_claude_code_hook(home) -> None:
    settings = _settings(
        home,
        "proj",
        json.dumps(
            {
                "permissions": {"allow": ["Bash(ls)"]},
                "hooks": {
                    "PreToolUse": [
                        {"matcher": "Bash", "hooks": [{"type": "command", "command": "mine"}]}
                    ]
                },
            }
        ),
    )
    first = install_claude_code(settings)
    assert first["changed"] and first["backup"]
    second = install_claude_code(settings)  # again: still one entry, and no new backup
    assert not second["changed"] and second["backup"] is None
    assert len(list(settings.parent.glob("settings.json.botrbac-backup-*"))) == 1
    data = json.loads(settings.read_text())
    assert data["permissions"] == {"allow": ["Bash(ls)"]}
    entries = data["hooks"]["PreToolUse"]
    assert entries[0]["hooks"][0]["command"] == "mine"
    ours = [e for e in entries if "check --agent claude-code" in e["hooks"][0]["command"]]
    assert len(ours) == 1 and ours[0]["matcher"] == "*"
    assert ours[0]["hooks"][0]["command"].endswith("--block-unguarded")


def test_hooks_command(home, monkeypatch, capsys) -> None:
    monkeypatch.chdir(home)
    assert main(["hooks", "install", "claude-code", "--allow-unguarded"]) == 0
    command = json.loads((home / ".claude" / "settings.json").read_text())["hooks"]["PreToolUse"][0]
    assert "--block-unguarded" not in command["hooks"][0]["command"]
    assert main(["hooks", "install", "codex"]) == 0
    codex = json.loads((home / ".codex" / "hooks.json").read_text())["hooks"]["PreToolUse"][0]
    assert "check --agent codex --block-unguarded" in codex["hooks"][0]["command"]
    capsys.readouterr()
    assert main(["hooks", "install", "aider"]) == 2  # nothing installed: not a success
    err = capsys.readouterr().err
    assert "no hook was installed" in err and "botrbac check --agent aider" in err
    assert "--home" in codex["hooks"][0]["command"]


def test_unexpected_error_blocks(monkeypatch, capsys) -> None:
    def boom(*_args, **_kwargs):
        raise OSError("disk")

    monkeypatch.setattr(policy.Enforcer, "decide", boom)
    monkeypatch.setattr(sys, "stdin", io.StringIO(_hook("Read")))
    assert main(["check", "--agent", "claude-code"]) == 2
    assert "check failed" in capsys.readouterr().err


def test_audit_write_failure_keeps_the_decision(monkeypatch, capsys) -> None:
    def broken(self, **_row):
        raise OSError("read-only disk")

    monkeypatch.setattr(AuditQueue, "add", broken)
    assert check("claude-code", _hook("Read"), None, False)[0]
    assert not check("claude-code", _hook("Edit"), None, False)[0]
    assert "could not record" in capsys.readouterr().err


def test_large_payload_is_read_whole(monkeypatch) -> None:
    payload = json.dumps({"tool_name": "Read", "tool_input": {"content": "x" * 3_000_000}})
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    assert main(["check", "--agent", "claude-code"]) == 0


def test_hook_install_user_scope(home, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(home / "h"))
    (home / "h").mkdir()
    assert main(["hooks", "install", "claude-code", "--user"]) == 0
    assert "check" in (home / "h" / ".claude" / "settings.json").read_text()


def test_unrelated_hook_that_mentions_botrbac_is_kept(home) -> None:
    mine = {"type": "command", "command": "echo botrbac check --agent is great"}
    text = json.dumps({"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [mine]}]}})
    settings = _settings(home, "q", text)
    install_claude_code(settings)
    entries = json.loads(settings.read_text())["hooks"]["PreToolUse"]
    assert entries[0]["hooks"][0] == mine and len(entries) == 2


@pytest.mark.parametrize(
    "text",
    ["{oops", json.dumps({"hooks": []}), json.dumps({"hooks": {"PreToolUse": {"matcher": "*"}}})],
)
def test_broken_or_odd_settings_are_left_alone(home, text) -> None:
    settings = _settings(home, "odd", text)
    with pytest.raises(ValueError, match="left as it is"):
        install_claude_code(settings)
    assert settings.read_text() == text


@pytest.mark.parametrize("agent", ["claude-code", "codex", "gemini", "cursor"])
@pytest.mark.parametrize("action", ["install", "remove"])
@pytest.mark.parametrize("raw", [b"{oops", b"[]", b'{"model": "\xff\xfe"}'])
def test_a_file_that_cannot_be_read_is_named_not_a_traceback(
    home, monkeypatch, capsys, agent, action, raw
) -> None:
    from botrbac_cli.agents import hook_file

    monkeypatch.chdir(home)
    path = home / ".claude" / "settings.json" if agent == "claude-code" else hook_file(agent, False)
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(raw)
    assert main(["hooks", action, agent]) == 1
    err = capsys.readouterr().err
    assert path.name in err and "left as it is" in err and len(err.splitlines()) == 1
    assert path.read_bytes() == raw


@pytest.mark.parametrize("agent", ["claude-code", "cursor"])
def test_install_says_when_nobody_is_logged_in_and_keeps_letters(
    home, monkeypatch, capsys, agent
) -> None:
    from botrbac_cli.agents import hook_file

    monkeypatch.chdir(home)
    path = home / ".claude" / "settings.json" if agent == "claude-code" else hook_file(agent, False)
    path.parent.mkdir(exist_ok=True)
    path.write_text('{"greeting": "Grüße, 世界"}', encoding="utf-8")
    assert main(["hooks", "install", agent]) == 0
    assert "until you run" not in capsys.readouterr().out  # logged in: nothing to add
    assert "Grüße, 世界" in path.read_text(encoding="utf-8")
    state.remove("credentials.json")
    assert main(["hooks", "install", agent]) == 0
    out = capsys.readouterr().out
    assert "every tool is blocked until you run: botrbac login" in out


def test_hooks_remove_takes_out_only_ours(home, monkeypatch, capsys) -> None:
    from botrbac_cli.hooks import remove_claude_code

    monkeypatch.chdir(home)
    mine = {"matcher": "Bash", "hooks": [{"type": "command", "command": "mine"}]}
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"model": "x", "hooks": {"PreToolUse": [mine]}}))
    assert main(["hooks", "install", "claude-code"]) == 0
    assert main(["hooks", "remove", "claude-code"]) == 0
    data = json.loads(settings.read_text())
    assert data == {"model": "x", "hooks": {"PreToolUse": [mine]}}
    assert not remove_claude_code(settings)["changed"]  # nothing left to remove
    assert main(["hooks", "remove", "claude-code"]) == 0
    assert "No botrbac hook" in capsys.readouterr().out


def test_hooks_remove_cleans_up_an_emptied_section(home) -> None:
    from botrbac_cli.hooks import remove_claude_code

    settings = _settings(home, "s")
    install_claude_code(settings)
    remove_claude_code(settings)
    assert json.loads(settings.read_text()) == {}


def test_the_hook_does_not_load_the_mcp_sdk():
    # Agents run `botrbac check` before every tool call. Loading the MCP SDK (through
    # `gateway`) cost about half a second each time; the check needs none of it.
    probe = (
        "import sys, botrbac_cli.main, botrbac_cli.check\n"
        "heavy = ('mcp', 'botrbac_cli.gateway', 'pydantic', 'anyio')\n"
        "print(','.join(m for m in heavy if m in sys.modules))"
    )
    out = subprocess.run(  # noqa: S603 - our own interpreter and a fixed script
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == ""

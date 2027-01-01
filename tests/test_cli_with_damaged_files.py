"""The `botrbac` command with one file damaged: its own, or an agent's settings, which other
programs and people write. Every command is run with every file in every state, and:

- none ends in a traceback;
- the hook (`botrbac check`) still blocks what the role does not allow. A file it cannot
  read must never read as "go ahead".

The commands come from the parser, so one added later is here too, or says why it is not.
"""

import argparse
import io
import json
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from botrbac_cli import signing, state
from botrbac_cli.main import build_parser, main
from tests.terminal_helpers import cache_policy, log_in_offline

SERVER = {"mcpServers": {"notes": {"command": "notes-mcp", "args": ["--x"]}}}
HOOKS = {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"command": "other"}]}]}}
OWN = ("credentials.json", "policy.json", "state.json", "config.json", "routes.json",
       "terminal_key.json", "terminal_key.pending.json", "audit.db")  # fmt: skip
AGENTS = {
    ".claude.json": SERVER, ".mcp.json": SERVER, ".claude/settings.json": HOOKS,
    ".claude/settings.local.json": HOOKS, ".cursor/mcp.json": SERVER,
    ".cursor/hooks.json": {"version": 1, "hooks": {"preToolUse": [{"command": "other"}]}},
    ".gemini/settings.json": {**SERVER, **HOOKS}, ".codex/hooks.json": HOOKS,
    ".codex/config.toml": '[mcp_servers.notes]\ncommand = "notes-mcp"\n',
}  # fmt: skip

COMMANDS = {
    "logout": [["logout"]],
    "status": [["status"], ["status", "--json"]],
    "roles": [["roles"], ["roles", "Test role"]],
    "sync": [["sync"]],
    "log": [["log"], ["log", "--json"]],
    "verify": [["verify"], ["verify", "--offline"]],
    "wrap": [["wrap", "claude-code"], ["wrap", "claude-code", "--restore"]],
    "doctor": [["doctor"]],
    "servers": [["servers", "list"], ["servers", "add", "more", "--url", "https://x.example/mcp"],
                ["servers", "remove", "more"]],
    "hooks": [["hooks", action, agent, "--user"] for action in ("install", "remove")
              for agent in ("claude-code", "codex", "gemini", "cursor")],
    "shell-init": [["shell-init"]],
    "handoff": [["handoff", "keys"], ["handoff", "keys", "show", "ben@example.com"]],
    "chrome-policy": [["chrome-policy", "--browser", "chrome", "--format", "json"]],
    "add-gateway": [["add-gateway", "--agent", agent]
                    for agent in ("claude-code", "cursor", "codex", "gemini")],
}  # fmt: skip
ELSEWHERE = {
    "check": "test_the_hook_still_blocks, below",
    "login": "talks to the website first: test_terminal_cli.py",
    "gateway": "serves until stopped: test_terminal_cli.py",
    "listen": "prints until stopped: test_listen.py",
    "run": "starts an agent: test_terminal_sessions.py",
    "serve": "the website, not the terminal: test_serve.py",
    "tab-guard": "a browser's own program: test_terminal_tab_guard.py",
    "trailer": "a git hook: test_terminal_identity.py",
    "vm": "a sandbox of its own: test_vm_sandbox.py",
}

DAMAGE: dict[str, bytes | None] = {
    "empty": b"",
    "cut off": b'{"mcpServers": {"no',
    "a list": b"[]",
    "a number": b"5",
    "null": b"null",
    "not UTF-8": b'{"a": "\xff\xfe"}',
    "a folder": None,
}


def subcommands() -> dict[str, argparse.ArgumentParser]:
    parser = build_parser()
    [sub] = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    return dict(sub.choices)


def test_every_command_is_here() -> None:
    assert set(subcommands()) == set(COMMANDS) | set(ELSEWHERE)
    for command, why in ELSEWHERE.items():
        if named := re.search(r"test_\w+\.py", why):
            text = (Path(__file__).parent / named[0]).read_text(encoding="utf-8")
            assert command in text, f"{named[0]} does not run {command}"


@pytest.fixture
def computer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A computer that is logged in, with every agent set up. Nothing else is reached."""
    home = tmp_path / "me"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("BOTRBAC_HOME", str(home / ".config" / "botrbac"))
    monkeypatch.setenv("PATH", str(tmp_path))  # no `claude`: a real one would be run
    monkeypatch.chdir(home)
    yield home


def set_up(home: Path) -> dict[str, Path]:
    """Everything as it should be. Answers where each file is."""
    log_in_offline()
    cache_policy(["claude-code/Read", "cmd/ls*"])
    state.write_json("state.json", {})
    state.write_json("config.json", {"servers": {"notes": {"command": "notes-mcp"}}})
    for name, holds in AGENTS.items():
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        text = holds if isinstance(holds, str) else json.dumps(holds)
        path.write_text(text, encoding="utf-8")
    return {**{n: state.home_path() / n for n in OWN}, **{n: home / n for n in AGENTS}}


def shapes(path: Path) -> dict[str, bytes | None]:
    """DAMAGE, and the file with each of its parts of the wrong kind."""
    found = dict(DAMAGE)
    try:
        whole = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return found

    def wrong(value: object, name: str = "") -> Iterator[tuple[str, object]]:
        if isinstance(value, dict):
            for key, part in value.items():
                for other in (None, 5, [], {}, "x"):
                    if type(other) is not type(part):
                        yield f"{name}{key} = {other!r}", {**value, key: other}
                for label, inner in wrong(part, f"{name}{key}."):
                    yield label, {**value, key: inner}
        elif isinstance(value, list):
            for other in (None, 5, "x", []):
                yield f"{name}[{other!r}]", [other]
            for label, inner in wrong(value[0], f"{name}0.") if value else ():
                yield label, [inner, *value[1:]]

    for label, data in wrong(whole):
        found[label] = json.dumps(data).encode()
    return found


def put(path: Path, holds: bytes | None) -> None:
    clear(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if holds is None:
        path.mkdir()
    else:
        path.write_bytes(holds)


def clear(path: Path) -> None:
    if path.is_dir():
        path.rmdir()
    else:
        path.unlink(missing_ok=True)


FILES = [*OWN, *AGENTS]


@pytest.mark.parametrize("name", FILES)
def test_no_command_ends_in_a_traceback(
    computer: Path, monkeypatch: pytest.MonkeyPatch, capsys, name: str
) -> None:
    wrong = []
    where = set_up(computer)
    for label, holds in shapes(where[name]).items():
        for commands in COMMANDS.values():
            for command in commands:
                clear(where[name])
                set_up(computer)
                put(where[name], holds)
                monkeypatch.setattr("sys.stdin", io.StringIO(""))
                try:
                    main(command)
                except SystemExit:
                    pass
                except Exception as exc:
                    wrong.append(f"{name} ({label}): botrbac {' '.join(command)}: {exc!r}")
                capsys.readouterr()
        clear(where[name])
    assert not wrong, "\n".join(wrong)


CALLS = {
    "claude-code": {"tool_name": "Bash", "tool_input": {"command": "curl https://x.example"}},
    "codex": {"tool_name": "Bash", "tool_input": {"command": "curl https://x.example"}},
    "cursor": {"tool_name": "Shell", "tool_input": {"command": "curl https://x.example"}},
    "gemini": {"tool_name": "run_shell_command", "tool_input": {"command": "curl x.example"}},
}


@pytest.mark.parametrize("name", FILES)
def test_the_hook_still_blocks(
    computer: Path, monkeypatch: pytest.MonkeyPatch, capsys, name: str
) -> None:
    allowed = []
    where = set_up(computer)
    for label, holds in shapes(where[name]).items():
        for agent, call in CALLS.items():
            put(where[name], holds)
            text = json.dumps({**call, "cwd": str(computer), "hook_event_name": "PreToolUse"})
            monkeypatch.setattr("sys.stdin", io.StringIO(text))
            code = main(["check", "--agent", agent])
            out, _err = capsys.readouterr()
            if code != 2 and '"deny"' not in out:
                allowed.append(f"{name} ({label}): {agent} was let through ({code})")
        clear(where[name])
        set_up(computer)
    assert not allowed, "\n".join(allowed)


KEY = signing.key_from_secret("test secret")
LOGIN = {
    "server": "https://127.0.0.1:9", "refresh_token": "r", "terminal_id": "t1",
    "policy_key": signing.public_key_text(KEY),
}  # fmt: skip


def signed(patterns: list[str]) -> dict[str, Any]:
    body: dict[str, Any] = {
        "email": "me@example.com", "terminal": {"id": "t1", "name": "laptop"},
        "role": {"id": "r", "name": "Test role", "patterns": patterns}, "roles": [],
        "revoked_sessions": [], "issued_at": time.time(),
    }  # fmt: skip
    return {**body, "signature": signing.sign(KEY, body)}


def test_a_role_widened_on_this_computer_stays_blocked(computer: Path, monkeypatch, capsys) -> None:
    """The saved role is signed. Someone gives it every tool, and damages what it is checked
    against, one part at a time: nothing they remove makes the wide role good."""
    set_up(computer)
    wide = {**signed(["cmd/ls*"]), "role": {"id": "r", "name": "Test role", "patterns": ["*"]}}

    def blocked(policy: Any, login: Any) -> bool:
        state.write_json("credentials.json", login)
        state.write_json("policy.json", {"policy": policy, "fetched_at": time.time()})
        text = json.dumps({**CALLS["claude-code"], "cwd": str(computer)})
        monkeypatch.setattr("sys.stdin", io.StringIO(text))
        code = main(["check", "--agent", "claude-code"])
        return code == 2 or '"deny"' in capsys.readouterr()[0]

    assert not blocked(signed(["*"]), LOGIN), "the wide role is good when the server signed it"
    assert blocked(wide, LOGIN)
    for damaged, whole in (("login", LOGIN), ("policy", wide)):
        for part in whole:
            # Without the signature it reads as a server that never signs: the login says not.
            for other in ("gone", None, "", 5, [], {}):
                changed = {k: v for k, v in whole.items() if k != part}
                if other != "gone":
                    changed[part] = other
                if part == "role":
                    continue
                pair = (wide, changed) if damaged == "login" else (changed, LOGIN)
                assert blocked(*pair), f"{damaged} with {part} = {other!r}"

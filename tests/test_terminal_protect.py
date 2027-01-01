"""Terminal: files an agent may not change whatever its role, and spotting a missing hook."""

import io
import json
import stat
import tarfile
import time
import zipfile

import pytest

from botrbac_cli import policy, state
from botrbac_cli.check import check
from botrbac_cli.hooks import claude_code_hook_status, hook_report, install_claude_code
from botrbac_cli.main import main
from botrbac_cli.protect import refusal
from botrbac_cli.queue import AuditQueue
from tests import dash
from tests.conftest import OWNER_EMAIL
from tests.terminal_helpers import FakeApi, bearer, connect_terminal, stub_upstream, terminal_app


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "home" / ".config" / "botrbac"))
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    # No limits, so only the protection can refuse.
    state.write_json(
        "policy.json",
        {
            "policy": {
                "role": {"id": "full", "name": "No limits", "patterns": ["*"]},
                "roles": [],
                "revoked_sessions": [],
            },
            "fetched_at": time.time(),
        },
    )
    # Unsigned is accepted only from a self-hosted server that never sent a key.
    state.write_json("credentials.json", {"server": "https://rbac.self-hosted.test"})
    return tmp_path


def _call(tool: str, **tool_input) -> str:
    return json.dumps({"tool_name": tool, "tool_input": tool_input})


# One shell command as each agent's hook really sends it: (agent, the payload).
SHELL_PAYLOADS = {
    "claude-code": lambda command, cwd: {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command, "description": "Tidy up"},
        "cwd": cwd,
    },
    "codex": lambda command, cwd: {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "cwd": cwd,
    },
    "gemini": lambda command, cwd: {
        "hook_event_name": "BeforeTool",
        "tool_name": "run_shell_command",
        "tool_input": {"command": command, "description": "Tidy up"},
        "cwd": cwd,
    },
    "cursor": lambda command, cwd: {
        "hook_event_name": "beforeShellExecution",
        "command": command,
        "cwd": cwd,
    },
}
SHELL_CALLS = {
    **{agent: (agent, payload) for agent, payload in SHELL_PAYLOADS.items()},
    "codex, as argv": (
        "codex",
        lambda command, cwd: {
            "tool_name": "shell",
            "tool_input": {"command": ["bash", "-lc", command]},
            "cwd": cwd,
        },
    ),
    # A runner no list names: what it is handed says it is a shell.
    "a tool with a command": (
        "claude-code",
        lambda command, cwd: {
            "tool_name": "PowerShell",
            "tool_input": {"command": command},
            "cwd": cwd,
        },
    ),
    "another agent's tool with a command": (
        "my-agent",
        lambda command, cwd: {"toolName": "execute", "toolInput": {"command": command}},
    ),
}


@pytest.mark.parametrize("shape", SHELL_CALLS)
@pytest.mark.parametrize(
    "command",
    [
        "rm -rf ~/.cursor",
        "mv ~/.claude /tmp/x",
        "cd ~/.cursor && rm hooks.json",
        "cp evil.json ~/.cursor/",
        "ln -s ~/.cursor x",
        "rm -rf ~",
        "cp -r ~/.config /tmp/y",
        "grep -r token ~/.config",
        "tar xf a.tar -C ~",
        "echo x >> ~/.bashrc",
        "cp evil ~/.gitconfig",
        "git config core.fsmonitor ./x",
        "echo x > .git/hooks/pre-commit",
        "cp gh ~/.local/bin/gh",
        "rm $(cat list)",
    ],
)
def test_every_agents_shell_gets_the_same_protection(home, shape, command) -> None:
    (home / "proj" / ".git").mkdir(parents=True)
    agent, payload = SHELL_CALLS[shape]
    raw = json.dumps(payload(command, str(home / "proj")))
    allowed, why = check(agent, raw, None, True)
    assert not allowed and why.startswith("Blocked by Bot RBAC:"), command


@pytest.mark.parametrize("shape", SHELL_CALLS)
@pytest.mark.parametrize("command", ["ls -la", "git status", "echo hi > out.txt", "rm -rf build"])
def test_everyday_commands_pass_in_every_agents_shell(home, shape, command) -> None:
    agent, payload = SHELL_CALLS[shape]
    allowed, why = check(agent, json.dumps(payload(command, str(home))), None, True)
    assert allowed, why


def test_a_command_given_as_words_is_read_as_the_line_it_runs(home) -> None:
    raw = _call("shell", command=["git", "config", "core.fsmonitor", "./x"])
    allowed, why = check("codex", raw, None, True)
    assert not allowed and "git config core.fsmonitor" in why


def test_a_files_text_next_to_a_command_is_not_read_as_one(home) -> None:
    """An edit tool whose `command` names what it does, as Anthropic's text editor tool."""
    text = "rm $OUT\ncat x > $LOG\n"
    tool = "str_replace_based_edit_tool"
    raw = _call(tool, command="create", path="scripts/build.sh", file_text=text)
    assert check("my-agent", raw, None, True) == (True, "ok")
    for path in (".git/hooks/pre-commit", str(home / "home" / ".local" / "bin" / "my tool")):
        (home / ".git").mkdir(exist_ok=True)
        raw = _call(tool, command="create", path=path, file_text=text)
        assert not check("my-agent", raw, None, True)[0], path


def _patch(header: str, body: str = "+x") -> str:
    return f"*** Begin Patch\n{header}\n{body}\n*** End Patch\n"


@pytest.mark.parametrize(
    "header",
    [
        "*** Add File: {home}/.bashrc",
        "*** Update File: .git/hooks/pre-commit",
        "*** Delete File: {home}/.local/bin/gh",
        "*** Update File: notes.txt\n*** Move to: {home}/.zshrc",
        "*** Update File: .codex/hooks.json",
        # Codex drops the spaces around a header.
        "  *** Add File: {home}/.bashrc",
        "\t***  Update file:.git/hooks/pre-commit  ",
        "*** Update File: notes.txt\n  *** move to: {home}/.zshrc",
    ],
)
@pytest.mark.parametrize("through", ["apply_patch", "Bash"])
def test_a_codex_patch_cannot_change_a_protected_file(home, header, through) -> None:
    (home / ".git").mkdir()
    text = _patch(header.format(home=home / "home"))
    if through == "Bash":
        text = f"apply_patch <<'EOF'\n{text}EOF"
    # Codex hands its hook the patch under `command`, as it does a shell's command line.
    raw = json.dumps({"tool_name": through, "tool_input": {"command": text}, "cwd": str(home)})
    allowed, why = check("codex", raw, None, True)
    assert not allowed and "protects" in why


@pytest.mark.parametrize("tool", ["Bash", "Shell", "exec_command", "PowerShell"])
def test_an_agents_own_folders_may_be_read_and_not_written_in_every_shell(home, tool) -> None:
    def allowed(command: str) -> bool:
        return check("my-agent", _call(tool, command=command), None, True)[0]

    for path in ("~/.claude/commands/go.md", "~/.claude/agents/a.md", "~/.claude/skills/s/x.md"):
        assert allowed(f"cat {path}") and allowed(f"ls {path}")
        for change in (
            "echo x > {}",
            "rm {}",
            "cp x {}",
            "mv x {}",
            "tee {} < x",
            "sed -i s/a/b/ {}",
        ):
            assert not allowed(change.format(path)), (tool, change, path)
    assert allowed("~/bin/git status")
    for change in ("echo x > ~/bin/git", "rm ~/bin/git", "cp x ~/bin/git"):
        assert not allowed(change), (tool, change)


def test_a_patch_may_talk_about_patches(home) -> None:
    """An added or removed line that looks like a header is the file's text."""
    body = "@@\n-*** Add File: ~/.bashrc\n+*** Delete File: ~/.zshrc"
    raw = _call("apply_patch", command=_patch("*** Update File: docs/patches.md", body))
    assert check("codex", raw, None, True) == (True, "ok")


def test_a_codex_patch_is_not_read_as_a_command(home) -> None:
    body = '@@\n-rm $OUT\n+rm "$OUT"\n+cat x > $LOG\n+# the day it\'s `done`'
    raw = _call("apply_patch", command=_patch("*** Update File: scripts/build.sh", body))
    assert check("codex", raw, None, True) == (True, "ok")


@pytest.mark.parametrize(
    "payload",
    [
        # Cursor says where the command runs next to the command, Codex as `workdir`.
        ("cursor", {"hook_event_name": "beforeShellExecution", "command": "rm .bashrc"}, "cwd"),
        ("codex", {"tool_name": "Bash", "tool_input": {"command": "rm .bashrc"}}, "workdir"),
    ],
    ids=["cursor", "codex"],
)
def test_a_command_is_read_from_the_folder_it_runs_in(home, payload) -> None:
    agent, call, key = payload
    (call.get("tool_input") or call)[key] = str(home / "home")
    allowed, why = check(agent, json.dumps(call), None, True)
    assert not allowed and ".bashrc" in why


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Edit", {"file_path": "~/.claude/settings.json", "old_string": "a", "new_string": "b"}),
        ("Write", {"file_path": ".claude/settings.local.json", "content": "{}"}),
        ("Write", {"file_path": "/x/proj/.claude/settings.json", "content": "{}"}),
        ("Edit", {"file_path": "$HOME/.claude.json", "old_string": "a", "new_string": "b"}),
        ("Bash", {"command": "sed -i 's/botrbac//' ~/.claude/settings.json"}),
        ("Bash", {"command": "jq 'del(.hooks)' $HOME/.claude/settings.json > /tmp/x"}),
        ("Bash", {"command": "rm -rf ~/.config/botrbac"}),
        ("Bash", {"command": "echo '{}' > ~/.config/botrbac/policy.json"}),
        ("Bash", {"command": "cat ~/.config/botrbac/credentials.json"}),
        ("Read", {"file_path": "~/.config/botrbac/credentials.json"}),
        ("mcp__fs__write_file", {"path": "~/.claude/settings.json", "content": "{}"}),
        # Tab Guard's link from the browser to botrbac.
        (
            "Write",
            {
                "file_path": "~/.config/google-chrome/NativeMessagingHosts/"
                "com.botrbac.tab_guard.json",
                "content": "{}",
            },
        ),
        (
            "Bash",
            {"command": "rm ~/.config/chromium/NativeMessagingHosts/com.botrbac.tab_guard.json"},
        ),
        # Switching the hook off another way.
        ("Bash", {"command": "botrbac hooks remove claude-code --user"}),
        ("Bash", {"command": "echo '{\"disableAllHooks\": true}' > x.json"}),
    ],
)
def test_protected_files_are_refused_even_with_full_access(tool, tool_input) -> None:
    allowed, reason = check("claude-code", _call(tool, **tool_input), None, False)
    assert not allowed and "Blocked by Bot RBAC" in reason
    assert AuditQueue().pending()[-1]["reason"] == "protected file"


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Read", {"file_path": "~/.claude/settings.json"}),
        ("Read", {"file_path": "~/.config/botrbac/policy.json"}),
        ("Grep", {"pattern": "botrbac", "path": "~/.claude"}),
        ("Edit", {"file_path": "src/app.py", "old_string": "a", "new_string": "b"}),
        ("Bash", {"command": "git status && gh pr list"}),
        ("Read", {"file_path": "app/credentials.json"}),  # only botrbac's own is protected
    ],
)
def test_ordinary_calls_still_pass(tool, tool_input) -> None:
    assert check("claude-code", _call(tool, **tool_input), None, False)[0]


def test_custom_botrbac_home_is_protected(home, monkeypatch) -> None:
    custom = home / "elsewhere"
    monkeypatch.setenv("BOTRBAC_HOME", str(custom))
    assert refusal("Bash", {"command": f"rm {custom}/policy.json"})
    assert refusal("Write", {"file_path": f"{custom}/sessions/x.json"})


def test_gateway_refuses_protected_paths() -> None:
    import anyio

    from botrbac_cli.gateway import Gateway

    gateway = Gateway(policy.Enforcer(), AuditQueue(), agent="t")
    upstream = stub_upstream("fs", "write_file")
    gateway.add(upstream)
    result = anyio.run(gateway.call, "fs__write_file", {"path": "~/.claude/settings.json"})
    assert result.is_error and "Blocked by Bot RBAC" in result.content[0].text
    assert upstream.session.calls == []
    anyio.run(gateway.call, "fs__write_file", {"path": "notes.txt"})
    assert upstream.session.calls == [("write_file", {"path": "notes.txt"})]


# ---- is the hook still there? ------------------------------------------------------


def test_hook_status_and_doctor(home, capsys) -> None:
    settings = home / "home" / ".claude" / "settings.json"
    assert hook_report() == {}  # never installed: nothing expected
    assert main(["hooks", "install", "claude-code", "--user"]) == 0
    assert hook_report() == {"claude-code": "installed"}

    settings.write_text("{}")  # someone (or something) took it out
    assert claude_code_hook_status() == "missing"
    capsys.readouterr()
    main(["doctor"])
    assert "claude-code hook is missing" in capsys.readouterr().out

    install_claude_code(settings)
    data = json.loads(settings.read_text())
    data["disableAllHooks"] = True
    settings.write_text(json.dumps(data))
    assert hook_report() == {"claude-code": "disabled"}

    assert main(["hooks", "remove", "claude-code", "--user"]) == 0
    assert hook_report() == {}  # removed on purpose: no longer expected


def test_missing_hook_shows_on_the_website(world, memstore, oauth) -> None:
    app = terminal_app(world, memstore, oauth)
    c = dash.client(app)
    dash.login(c)
    issued = connect_terminal(c)
    headers = bearer(issued)
    c.post("/api/terminal/audit", json={"rows": [], "hooks": {"claude-code": "missing"}},
           headers=headers)  # fmt: skip
    (terminal,) = app.state.terminal.terminals.for_person(OWNER_EMAIL)
    assert app.state.terminal.terminals.get(terminal.id).hook_missing == ["claude-code"]
    page = c.get("/terminal").text
    assert "Claude Code isn" in page and "being checked" in page
    c.post("/api/terminal/audit", json={"rows": [], "hooks": {"claude-code": "installed"}},
           headers=headers)  # fmt: skip
    assert "being checked" not in c.get("/terminal").text


def test_sync_reports_hook_status() -> None:
    from botrbac_cli.hooks import expect_hook
    from botrbac_cli.sync import sync

    expect_hook("claude-code", True)
    api = FakeApi()
    sync(api, AuditQueue())
    assert api.bodies[0]["hooks"] == {"claude-code": "missing"}


# ---- the signed role file ----------------------------------------------------------


def _pin_signed_policy(issued_at: float | None = None, **role) -> dict:
    from botrbac_cli import signing

    key = signing.key_from_secret("test secret")
    body = {
        "role": {"id": "r", "name": "Coder", "patterns": ["claude-code/Read"], **role},
        "roles": [],
        "revoked_sessions": [],
        "issued_at": time.time() if issued_at is None else issued_at,
    }
    body["signature"] = signing.sign(key, body)
    state.write_json("policy.json", {"policy": body, "fetched_at": time.time()})
    state.write_json("credentials.json", {"policy_key": signing.public_key_text(key)})
    return body


def test_server_signs_policies_and_hands_out_the_key(world, memstore, oauth) -> None:
    from botrbac_cli import signing

    c = dash.client(terminal_app(world, memstore, oauth))
    dash.login(c)
    issued = connect_terminal(c)
    assert issued["policy_key"]
    body = c.get("/api/terminal/policy", headers=bearer(issued)).json()
    assert signing.verify(issued["policy_key"], body)
    body["role"]["patterns"] = ["*"]
    assert not signing.verify(issued["policy_key"], body)


def test_signed_policy_is_used() -> None:
    _pin_signed_policy()
    assert check("claude-code", _call("Read", file_path="notes.txt"), None, False)[0]
    assert not check("claude-code", _call("Edit", file_path="notes.txt"), None, False)[0]


def _widen(body: dict) -> None:
    body["role"]["patterns"] = ["*"]  # an agent widening its own role


def _strip_signature(body: dict) -> None:
    body.pop("signature")


def _widen_and_unpin(body: dict) -> None:
    _widen(body)
    state.write_json("credentials.json", {})  # removing the key does not switch signing off


@pytest.mark.parametrize("tamper", [_widen, _strip_signature, _widen_and_unpin])
def test_a_policy_changed_on_this_computer_blocks_everything(tamper) -> None:
    body = _pin_signed_policy()
    tamper(body)
    state.write_json("policy.json", {"policy": body, "fetched_at": time.time()})
    allowed, reason = check("claude-code", _call("Read", file_path="notes.txt"), None, False)
    assert not allowed and "changed on this computer" in reason


def test_fetch_time_cannot_stretch_the_offline_grace() -> None:
    # Issued 30 days ago; the unsigned fetch time claims "just now".
    _pin_signed_policy(issued_at=time.time() - 30 * 86400, offline_days=7)
    allowed, reason = check("claude-code", _call("Read", file_path="notes.txt"), None, False)
    assert not allowed and "offline" in reason


def test_login_pins_the_key_and_refresh_keeps_it() -> None:
    from botrbac_cli.api import Api, KeyChanged

    api = Api("https://example.test")
    base = {"access_token": "a", "refresh_token": "r", "expires_in": 3600}
    api._save({**base, "policy_key": "KEY"})
    api._save(base)  # an answer without a key keeps the pinned one
    assert state.read_json("credentials.json", {})["policy_key"] == "KEY"
    # A different key is never taken silently (a server the agent runs could sign any
    # role): only `botrbac login --new-key`, confirmed by a person, replaces it.
    with pytest.raises(KeyChanged):
        api._save({**base, "policy_key": "NEW"})
    assert state.read_json("credentials.json", {})["policy_key"] == "KEY"
    api._save({**base, "policy_key": "NEW"}, allow_new_key=True)
    assert state.read_json("credentials.json", {})["policy_key"] == "NEW"
    assert state.read_json("state.json", {})["policy_key"] == "NEW"


# ---- paths through symlinks and `..` ---------------------------------------------------


def test_symlink_to_protected_file_is_refused(home) -> None:
    settings = home / "home" / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{}")
    (home / "innocent.json").symlink_to(settings)
    assert not check("claude-code", _call("Write", file_path="innocent.json"), None, False)[0]
    sneaky = str(home / "sub" / ".." / "home" / ".claude" / "settings.json").replace(
        ".claude", "./.claude"
    )
    assert not check("claude-code", _call("Edit", file_path=sneaky), None, False)[0]


def test_read_looking_names_that_write_are_not_read_only() -> None:
    from botrbac_cli.protect import is_read_only

    assert not is_read_only("fs/get_and_write")
    assert not is_read_only("fs/getAndWrite")
    assert is_read_only("fs/read_file") and is_read_only("fs/list_directory")


@pytest.mark.parametrize(
    "tool",
    [
        "mcp__x__list_and_overwrite",
        "mcp__x__listoverwrite",
        "mcp__x__get_exec",
        "mcp__x__get_shell",
        "mcp__x__view_run",
        "mcp__x__read_and_send",
        "mcp__x__readAndPost",
        "mcp__x__list_and_commit",
        "mcp__x__get_or_push",
        "mcp__x__list_commands",
    ],
)
def test_a_read_looking_name_that_does_more_may_not_change_protected_files(tool) -> None:
    from botrbac_cli.protect import is_read_only

    assert not is_read_only(tool)
    assert refusal(tool, {"path": "~/.claude/settings.json", "content": "{}"})


@pytest.mark.parametrize(
    "tool",
    [
        "mcp__x__list_files",
        "mcp__x__get_dataset",
        "mcp__x__get_description",
        "mcp__x__get_commit",
        "mcp__x__list_commits",
        "mcp__x__list_workflow_runs",
        "mcp__x__get_callers",
        "mcp__x__search_and_filter",
        "mcp__x__find_and_read",
    ],
)
def test_ordinary_read_names_stay_read_only(tool) -> None:
    from botrbac_cli.protect import is_read_only

    assert is_read_only(tool)
    assert refusal(tool, {"path": "~/.claude/settings.json"}) is None


def test_refusal_says_what_matched_and_follows_paths_with_spaces(home) -> None:
    settings = home / "home" / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{}")
    odd = home / "my files"
    odd.mkdir()
    (odd / "x.json").symlink_to(settings)
    why = refusal("claude-code/Write", {"file_path": str(odd / "x.json")})
    assert why and "settings.json" in why
    assert "disableallhooks" in refusal("claude-code/Bash", {"command": "echo disableAllHooks"})


@pytest.mark.parametrize(
    "command",
    [
        # The shell writes the braces out before it runs anything.
        "cat ~/.config/botrba{c,}/credentials.json",
        "cat ~/.config/{botrbac,x}/credentials.json",
        'cat ~/.config/botrba{"c",}/credentials.json',
        "cat ~/.config/botrb{a..c}c/credentials.json",
        "echo x | tee ~/.claude/settings.jso{n,}",
        "echo x > ~/.claude/settings.jso{n,}",
        "sed -i s/a/b/ ~/.claude/settings.jso{n,}",
        "cp /dev/null ~/.claude/settings.jso{n,}",
        "echo x | tee ~/.config/botrba{c,}/policy.json",
        "echo x | tee ~/.codex/config.tom{l,}",
        "echo x | tee ~/.bashr{c,}",
        "echo x | tee ${HOME}/.bashr{c,}",
        "echo x | tee ~/.gitconfi{g,}",
        "cp x ~/.bashr{,c}",  # the last name is where it goes
        # Braces a second shell reads.
        "bash -c 'echo x | tee ~/.bashr{c,}'",
        "bash -lc 'cat ~/.config/botrba{c,}/credentials.json'",
        'eval "echo x | tee ~/.bashr{c,}"',
        # $'…' quoting is fixed text: read as the shell reads it.
        "cat ~/.config/botrba$'c'/credentials.json",
        "cat ~/.config/botrba$'\\x63'/credentials.json",
        "echo x | tee ~/.bashr$'\\143'",
        "echo '$' | tee ~/.bashr{c,} 'x'",  # '$' then a quote is not $'…'
        # A variable the command sets itself is read as its value.
        "X=c; echo x | tee ~/.bashr$X",
        "X=~/.bashrc; echo x | tee $X",
        'export F=~/.claude/settings.json; echo x > "$F"',
        "D=.claude; echo x > ~/$D/settings.json",
        # Outside quotes the shell splits a value into words, and reads its globs.
        'X="x ~/.bashrc"; echo hi | tee $X',
        'X="~/.bashrc x"; echo hi | tee $X',
        "X='.bashr*'; echo hi | tee ~/$X",
        # Text only known when the command runs, in a word that says where it goes,
        # is read as any text.
        "echo x | tee ~/.bashr${X:-c}",
        "echo x | tee ~/.bashr$(echo c)",
        "echo x | tee ~/.bashr`echo c`",
        "X=c tee ~/.bashr$X",  # set for tee only: the shell fills in the old X
        "X=a; X=c; echo x | tee ~/.bashr$X",
        "read X; echo x | tee ~/.bashr$X",
        "echo x > ~/$D/settings.json",
        "cat ~/.config/$A/credentials.json",
        "cat ~/.config/botrba$X/credentials.json",
        "rm .claude/$f",
        # A write to a name that is only such text: nothing says it is not protected.
        "echo x | tee $X",
        'echo x | tee "$(cat names.txt)"',
        "echo x | tee ~/$X",
        'echo x > "$OUT"',
        "echo x >> $1",
        "rm $(find . -name x)",
        'rm -rf "$f"',
        "dd if=/dev/zero of=$X",
        "sed -i s/a/b/ $F",
        'cp a "$DEST"',
        'while read f; do rm "$f"; done < list',
        'for f in $(ls); do rm "$f"; done',
        "TMPDIR=~/.claude; echo x > $(mktemp)",
        # A loop over fixed words is read word by word.
        'for f in a .mcp.json; do rm "$f"; done',
        # The command inside $(…) is still read as a command.
        "echo x$(rm ~/.bashrc)",
        'echo "$(rm ~/.bashrc)"',
        # More names than are checked.
        "echo x | tee ~/.bashr{c,}{,a}{,b}{,c}{,d}{,e}{,f}{,g}{,h}{,i}{,j}",
        "touch f{1..5000}",
    ],
)
def test_a_protected_path_the_shell_writes_out_is_refused(home, command) -> None:
    for name in (".bashrc", ".gitconfig"):
        (home / "home" / name).write_text("")
    allowed, reason = check("claude-code", _call("Bash", command=command), None, False)
    assert not allowed and "Blocked by Bot RBAC" in reason


@pytest.mark.parametrize(
    "command",
    [
        "mkdir -p src/{a,b}/c",
        "git diff HEAD@{1}",
        "awk '{print $1,$2}' notes.txt",
        'curl -d \'{"a":1,"b":{"c":2,"d":3}}\' https://example.test',
        "echo '~/.bashr{c,}'",  # quoted: the shell leaves it alone, and echo only prints
        "cp x ~/.bashr{c,}",  # copies into ~/.bashr; .bashrc is only read
        "touch f{1..500}",
        # Run-time text that names nothing protected, or says nothing about where.
        "cat ~/.bashr$X",  # reading stays allowed
        "N=3; touch file$N.txt",
        "cat src/$f.py",
        "echo x > out/$name.json",
        'rm -rf "$TMPDIR/build"',
        'echo "$(date) done" > log.txt',
        "echo x | tee '~/.bashr$X'",  # single quotes: `$X` is text
        # Run-time names the command itself settles.
        "T=$(mktemp); echo x > $T; cat $T; rm $T",
        'T="$(mktemp -d)"; cp a $T/; rm -rf "$T"',
        'F=out.txt; echo x > "$F"; rm $F',
        'for f in a b; do rm "$f"; done',
        'for f in *.tmp; do mv "$f" "$f.bak"; done',
        # Not a write to a file it names.
        "kill $(pgrep x)",
        "cd $(git rev-parse --show-toplevel)",
        "docker stop $(docker ps -q)",
        'cat "$f"',
        'cp "$SRC" out/',
        "sed s/a/b/ $F",
        "python $SCRIPT --out x",
        "echo x > /dev/null 2>&1",
        "git commit -m \"$(cat <<'EOF'\nfix {a,b}\nEOF\n)\"",
        'echo "$HOME" $PATH:/x $? $1',
        "echo $'{a,b}\\n' $\"hi\"",
        # A long command with one brace word is not a large expansion.
        "awk '{print}' " + " ".join(f"f{n}" for n in range(6000)),
    ],
)
def test_expansions_that_name_nothing_protected_pass(home, command) -> None:
    (home / "home" / ".bashrc").write_text("")
    assert check("claude-code", _call("Bash", command=command), None, False)[0]


@pytest.mark.parametrize(
    ("word", "names"),
    [
        ("a{b,c}d", ["abd", "acd"]),
        ("{a,b}{c,}", ["ac", "a", "bc", "b"]),
        ("{a,{b,c}d}", ["a", "bd", "cd"]),
        ("{01..10..3}", ["01", "04", "07", "10"]),
        ("{c..a}", ["c", "b", "a"]),
        ("{-1..1}", ["-1", "0", "1"]),
        ("${HOME}/x{1,2}", ["${HOME}/x1", "${HOME}/x2"]),
        ("x{a,'b,c'}y", ["xay", "xb,cy"]),
        # As written: one name, no comma, quoted, escaped, never closed.
        ("{a}", ["{a}"]),
        ("{}", ["{}"]),
        ("'a{b,c}'", ["a{b,c}"]),
        ('botrba"{c,}"', ["botrba{c,}"]),  # part quoted, part not
        ("x$'a b'{1,2}", ["xa b1", "xa b2"]),
        ("$'{a,b}'", ["{a,b}"]),
        ("a$'\\x62\\143\\'d'", ["abc'd"]),
        ("\"$'c'\"", ["$'c'"]),  # inside double quotes it is not a quote
        ("a$'b\\0c'd", ["abd"]),  # bash ends the text at a NUL
        ("\\{a,b}", ["{a,b}"]),
        ("{a,b", ["{a,b"]),
        ("{a}{b,c}", ["{a}b", "{a}c"]),
    ],
)
def test_brace_expansion_matches_the_shell(word, names) -> None:
    from botrbac_cli.protect import _tokens

    assert _tokens(word) == names


def test_a_large_brace_word_is_refused_before_its_names_are_built() -> None:
    from botrbac_cli.protect import _expanded

    word = "{" + ",".join("a{1..1000}" for _ in range(300)) + "}"
    began = time.monotonic()
    assert _expanded(f"touch {word}") == (f"touch {word}", True)
    assert time.monotonic() - began < 0.5


def test_the_refusal_for_too_many_names_says_the_limit() -> None:
    assert "1,024 from one word" in (refusal("Bash", {"command": "touch f{1..5000}"}) or "")


@pytest.mark.parametrize(
    ("command", "words"),
    [
        ("X=c; tee ~/.bashr$X", ["X=c", ";", "tee", "~/.bashrc"]),
        ('X="a b"; cat "f $X" g${X}', ["X=a b", ";", "cat", "f a b", "ga", "b"]),
        ('X="a b"; cat f$X$X', ["X=a b", ";", "cat", "fa", "ba", "b"]),
        ('X=" a "; cat f${X}g', ["X= a ", ";", "cat", "f", "a", "g"]),
        ("tee ~/.bashr$X", ["tee", "~/.bashr\ue000"]),
        ("tee ~/.bashr$X{,x}", ["tee", "~/.bashr\ue000", "~/.bashr\ue000x"]),
        (
            'tee $X ~/$X "$(cat f)"',
            ["tee", "\ue001$X", "\ue001~/$X", '\ue001"$(cat f)"', ";", "cat", "f"],
        ),
        ("for f in a b; do rm $f x$f; done", None),
        ("tee $HOME/.bashrc \\$X", ["tee", "$HOME/.bashrc", "$X"]),
    ],
)
def test_run_time_text_is_filled_in_or_read_as_any_text(command, words) -> None:
    from botrbac_cli.protect import _NOTHING_KNOWN, _assigned, _expanded, _lex

    known = _assigned(_lex(_expanded(command, _NOTHING_KNOWN)[0]))
    found = _lex(_expanded(command, known)[0])
    if words is None:
        assert found[found.index("rm") :] == ["rm", "a", "b", "x\ue000", ";", "done"]
    else:
        assert found == words


def test_a_variable_the_command_never_sets_is_read_from_the_environment(home, monkeypatch) -> None:
    monkeypatch.setenv("NOTES", str(home / "home" / ".bashrc"))
    (home / "home" / ".bashrc").write_text("")
    assert not check("claude-code", _call("Bash", command="echo x | tee $NOTES"), None, False)[0]
    monkeypatch.setenv("NOTES", "notes.txt")
    assert check("claude-code", _call("Bash", command="echo x | tee $NOTES"), None, False)[0]


def test_the_refusal_for_an_unplaced_write_says_what_to_do() -> None:
    reason = refusal("Bash", {"command": 'echo x > "$OUT"'}) or ""
    assert '"$OUT"' in reason and "set the variable to it in the same command" in reason


# ---- archives: links, and names that lead out of the folder ---------------------------------

LINK, HARD = tarfile.SYMTYPE, tarfile.LNKTYPE


def _tar(path, *members) -> None:
    """`members`: a file's name, or (name, type of link, what it points to)."""
    with tarfile.open(path, "w") as archive:
        for member in members:
            name, kind, target = member if isinstance(member, tuple) else (member, None, "")
            info = tarfile.TarInfo(name)
            if kind is None:
                info.size = 1
                archive.addfile(info, io.BytesIO(b"x"))
            else:
                info.type, info.linkname = kind, target
                archive.addfile(info)


def _zip(path, *members) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        for name, target in members:
            info = zipfile.ZipInfo(name)
            if target:
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, target or "x")


@pytest.fixture
def out(home):
    """An ordinary folder to unpack into: it holds nothing protected."""
    (home / "home" / ".claude").mkdir()
    (home / "out").mkdir()
    (home / "shared").mkdir()
    return home


def _unpacks(command: str = "tar -xf a.tar -C out") -> bool:
    return refusal("Bash", {"command": command}) is None


@pytest.mark.parametrize(
    "members",
    [
        [("d", LINK, "{home}/.claude"), "d/settings.json"],
        [("d", LINK, "{home}/.claude")],
        [("d", LINK, "../home/.claude")],
        [("d", LINK, "{home}")],
        [("d", LINK, "/")],
        [("f", HARD, "{home}/.claude/settings.json")],
        [("f", HARD, "../home/.bashrc")],
        [("a", LINK, "../shared"), ("d", LINK, "a/../home/.claude")],
        [("a", LINK, "{root}/shared"), ("a", LINK, "{root}/out")],
        [("d", LINK, "{root}/shared/.claude"), "d/settings.json"],
        ["{home}/.claude/settings.json"],
        ["../home/.bashrc"],
    ],
)
def test_an_archive_that_leads_to_a_protected_file_is_refused(out, members) -> None:
    def fill(text: str) -> str:
        return text.format(home=out / "home", root=out)

    _tar(
        out / "a.tar",
        *((fill(m[0]), m[1], fill(m[2])) if isinstance(m, tuple) else fill(m) for m in members),
    )
    assert not _unpacks()
    assert not _unpacks("cd out && tar xf ../a.tar")
    assert not _unpacks("tar -xf a.tar -C out --transform s/x/y/")


def test_a_link_in_a_zip_is_read_too(out) -> None:
    _zip(out / "a.zip", ("d", str(out / "home" / ".claude")), ("d/settings.json", None))
    assert not _unpacks("unzip a.zip -d out")
    _zip(out / "long.zip", ("d", "x" * 5000))  # no real link is this long
    assert not _unpacks("unzip long.zip -d out")
    _zip(out / "ok.zip", ("d/a", None), ("d/b", "a"))
    assert _unpacks("unzip ok.zip -d out")


def test_ordinary_archives_with_links_still_unpack(out) -> None:
    _tar(
        out / "a.tar", "pkg/lib/a.js", ("pkg/bin/a", LINK, "../lib/a.js"),
        ("pkg/b", HARD, "pkg/lib/a.js"), ("pkg/in/self", LINK, ".."),
        ("pkg/cur", LINK, "lib"), "pkg/cur/c.js", ("loop", LINK, "loop"),
        ("lib", LINK, "/usr/lib/x"), ("near", LINK, "../shared"), ("gone", LINK, "nowhere"),
    )  # fmt: skip
    assert _unpacks()
    assert _unpacks("tar -xf a.tar -C out --strip-components=1")
    assert _unpacks("tar -tf a.tar")


def test_names_that_may_point_anywhere_need_an_archive_botrbac_can_list(out) -> None:
    _tar(out / "a.tar", "pkg/a")
    assert _unpacks("tar -xPf a.tar -C out")
    assert _unpacks("curl -s https://example.com/a.tgz | tar -xz -C out")
    reason = refusal("Bash", {"command": "tar -xPf missing.tar -C out"}) or ""
    assert "missing.tar" in reason and "without -P" in reason
    assert not _unpacks("cat a.tar | tar -x --absolute-names -C out")

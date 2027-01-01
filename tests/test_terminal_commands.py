"""`cmd/<program>` patterns: which programs an agent's shell tool may run."""

import json

import pytest

from botrbac_cli import policy
from botrbac_cli.check import check
from botrbac_cli.patterns import (
    PatternError,
    chain_allows,
    chain_allows_command,
    command_allowed,
    validate,
)
from botrbac_cli.queue import AuditQueue
from botrbac_cli.shellcmd import CommandError, command_text, is_shell_tool, programs
from tests.terminal_helpers import cache_policy


def _role(patterns):
    cache_policy(patterns, name="Coder")


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "botrbac"))
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    _role(["claude-code/Bash", "claude-code/Read", "cmd/gh", "cmd/git"])
    return tmp_path


def _bash(command, tool="Bash"):
    return json.dumps({"tool_name": tool, "tool_input": {"command": command}})


# ---- the grammar -------------------------------------------------------------------


def test_cmd_patterns_validate_and_match() -> None:
    assert validate("cmd/gh") == "cmd/gh"
    assert validate("cmd/*") == "cmd/*"
    assert validate("cmd/git*") == "cmd/git*"
    assert command_allowed(["cmd/gh"], "gh")
    assert not command_allowed(["cmd/gh"], "ghx")
    assert command_allowed(["cmd/git*"], "git-lfs")
    assert command_allowed(["cmd/*"], "rm")
    # Only cmd/ patterns name programs: * and */read* never allow one.
    assert not command_allowed(["*", "*/read*"], "readlink")
    # A list without cmd/ patterns does not limit programs; one with them does.
    assert chain_allows_command([["*"], ["cmd/gh"]], "gh")
    assert not chain_allows_command([["*"], ["cmd/gh"]], "rm")
    assert chain_allows_command([["claude-code/Bash"]], "rm")
    assert not chain_allows_command([], "gh")
    assert chain_allows([["*"]], "github/get_issue")


def test_bare_word_says_use_cmd() -> None:
    with pytest.raises(PatternError, match="To allow the gh command, use cmd/gh."):
        validate("gh")
    with pytest.raises(PatternError, match="not a tool pattern"):
        validate("gh pr list")


# ---- reading commands ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "found"),
    [
        ("gh pr list", ["gh"]),
        ("git status && gh pr view 3", ["git", "gh"]),
        ("FOO=1 gh pr list", ["gh"]),
        ("sudo rm -rf /", ["sudo", "rm"]),
        ("sudo", ["sudo"]),
        ("echo done", ["echo"]),
        ("git commit -m fi && grep -r if .", ["git", "grep"]),
        ('gh issue list --search "for"', ["gh"]),
        ("sudo -u gh rm -rf /", ["sudo", "rm"]),
        ("sudo -Eu root gh", ["sudo", "gh"]),
        ("sudo --user=root -- gh", ["sudo", "gh"]),
        ("xargs -I {} -n 1 rm {}", ["xargs", "rm"]),
        ("env -u HOME -i gh", ["env", "gh"]),
        ("xargs -I A=b rm /tmp/x", ["xargs", "rm"]),
        ("sudo -u A=b rm file", ["sudo", "rm"]),
        ("sudo -u if rm x", ["sudo", "rm"]),
        ("env - gh", ["env", "gh"]),
        ("/usr/bin/gh api x", ["gh"]),
        ("ls | grep x; cat a > out.txt", ["ls", "grep", "cat"]),
        ("env -i A=1 xargs -n1 gh issue view", ["env", "xargs", "gh"]),
        ("gh > out.txt ; rm x", ["gh", "rm"]),
        ("git log || echo none & wait", ["git", "echo", "wait"]),
        ("git status\ngh pr list", ["git", "gh"]),
        ('echo "a; b" 2>&1', ["echo"]),
        ("echo a#b; rm x", ["echo", "rm"]),  # # is not taken as a comment
        # Launchers are wrappers: the program they start is checked too.
        ("nice -n 5 gh pr list", ["nice", "gh"]),
        ("stdbuf -oL rm x", ["stdbuf", "rm"]),
        ("setsid -f rm x", ["setsid", "rm"]),
        ("ionice -c 3 rm x", ["ionice", "rm"]),
        # Some take a word of their own first: the time, the lock file, the CPUs.
        ("timeout 5 rm -rf x", ["timeout", "rm"]),
        ("timeout -k 2 --signal=KILL 5s rm x", ["timeout", "rm"]),
        ("timeout -s KILL -k 1 5 rm x", ["timeout", "rm"]),
        ("timeout -sKILL -k1 5 rm x", ["timeout", "rm"]),
        ("timeout -- 5 rm x", ["timeout", "rm"]),
        ("timeout 5 >f rm x", ["timeout", "rm"]),
        ("timeout 5 sudo -u root rm x", ["timeout", "sudo", "rm"]),
        ("timeout 5; rm x", ["timeout", "rm"]),
        ("flock -n /tmp/lock rm x", ["flock", "rm"]),
        ("flock /tmp/gh rm x", ["flock", "rm"]),
        ("flock 9", ["flock"]),
        ("taskset 0x3 rm x", ["taskset", "rm"]),
        ("taskset -c 0-3 rm x", ["taskset", "rm"]),
        ("unbuffer -p rm x", ["unbuffer", "rm"]),
        ("systemd-run --user --wait -u job rm x", ["systemd-run", "rm"]),
        ("pkexec --user root rm x", ["pkexec", "rm"]),
        ("doas -u root rm x", ["doas", "rm"]),
        ("chroot --userspec=a:b /srv rm x", ["chroot", "rm"]),
        ("busybox rm x", ["busybox", "rm"]),
        ("chronic -e rm x", ["chronic", "rm"]),
    ],
)
def test_programs(command, found) -> None:
    assert programs(command) == found


@pytest.mark.parametrize(
    "command",
    [
        "timeout 5 -k 1 rm x",  # timeout would run `-k`
        "timeout 5 X=1 rm x",
        "timeout $T rm x",
        "timeout {5,} gh rm x",
        "flock /tmp/lock -c 'rm x'",
        "flock -c 'rm x' /tmp/lock",
        "taskset -p 0x3 1234",
        "systemd-run -p ExecStartPre=/tmp/x gh",
        "systemd-run --setenv=LD_PRELOAD=/tmp/x.so gh",
        "systemd-run --shell",
        "timeout 5 bash -c 'rm x'",
        "doas -s",
        "chroot /srv --userspec=a:b rm x",
        "busybox sh -c 'rm x'",
    ],
)
def test_wrapper_words_that_hide_the_program_are_refused(command) -> None:
    with pytest.raises(CommandError):
        programs(command)


@pytest.mark.parametrize(
    "command",
    [
        # Operators stuck to a redirect.
        "gh;>f rm -rf x",
        "gh&&>f rm x",
        "gh |>f rm",
        "gh;<f rm",
        "gh||>>f rm",
        "gh&>f;rm",
        # A file descriptor before a redirect is not the program.
        "2>f rm x",
        "gh; 2>f rm x",
        "gh|&2>f<f rm x",
        # A numeric option value before a redirect is still a value.
        "sudo -u 1 >f rm -rf x",
        "xargs -n 1 >f rm x",
        "xargs -n 1 2>f rm x",
        "sudo 2>f rm",
    ],
)
def test_redirects_never_hide_the_next_program(command) -> None:
    assert "rm" in programs(command)


@pytest.mark.parametrize(
    ("command", "why"),
    [
        ("echo $(gh pr list)", "substitution"),
        ("echo `gh pr list`", "backticks"),
        ("diff <(ls a) b", "process substitution"),
        ("tee >(gh x)", "process substitution"),
        ("bash -c 'gh pr list'", "bash -c"),
        ("sh -c gh", "sh -c"),
        ("bash -lc 'rm x'", "bash -c"),
        ("eval gh pr list", "eval"),
        ("git status; eval x", "eval"),
        ("(gh pr list)", "subshell"),
        ("$CMD x", "which program"),
        ('echo "unclosed', "quotes"),
        ("", "no program"),
        ("if gh; then rm -rf /; fi", "control flow"),
        ("sudo -Q gh", "sudo option"),
        ("sudo - gh", "sudo option"),
        ("env -S 'rm -rf /'", "env option"),
        ("sudo --made-up gh", "sudo option"),
        ("for f in *; do rm $f; done", "control flow"),
        ("while true; do gh x; done", "control flow"),
        ("! rm x", "control flow"),
        ("case x in a) rm y;; esac", "control flow|subshell"),
    ],
)
def test_unreadable_commands_are_refused(command, why) -> None:
    with pytest.raises(CommandError, match=why):
        programs(command)


@pytest.mark.parametrize(
    ("given", "allowed"),
    [
        ({"cmd": "ls -la"}, True),
        ({"cmd": ["bash", "-lc", "ls -la"]}, True),
        ({"cmd": "curl https://x.example"}, False),  # not in the role
        ({"cmd": "ls > ~/.bashrc"}, False),  # a protected file
        ({"cmd": ["bash", "-lc", "cd ~ && ls > .bashrc"]}, False),
        # Two commands: whichever runs, the other one was not it.
        ({"command": "ls", "cmd": "curl https://x.example"}, False),
        ({"command": "curl https://x.example", "cmd": "ls"}, False),
        ({"command": None, "cmd": "curl https://x.example"}, False),
    ],
)
@pytest.mark.parametrize("tool", ["exec_command", "shell", "some_runner"])
def test_a_command_under_cmd_is_checked_like_one_under_command(home, tool, given, allowed) -> None:
    cache_policy(["codex/*", "cmd/ls"])
    raw = json.dumps({"tool_name": tool, "tool_input": given})
    assert check("codex", raw, None, True)[0] is allowed


def test_neither_of_two_commands_may_touch_a_protected_file(home) -> None:
    cache_policy(["*"])
    for given in (
        {"command": "ls", "cmd": ["rm", "~/.bashrc"]},
        {"command": ["rm", "~/.bashrc"], "cmd": "ls"},
        {"command": "ls", "cmd": "cd ~; rm .bashrc"},
    ):
        for tool in ("exec_command", "some_runner"):
            raw = json.dumps({"tool_name": tool, "tool_input": given})
            allowed, why = check("codex", raw, None, True)
            assert not allowed and "protects" in why, (tool, given)


def test_command_text_shapes() -> None:
    assert command_text({"tool_input": {"command": "gh pr list"}}) == "gh pr list"
    assert command_text({"args": {"command": "ls"}}) == "ls"
    # Codex's argv: its own `bash -lc` wrapper is unwrapped, other argv joined.
    assert command_text({"tool_input": {"command": ["bash", "-lc", "gh pr list"]}}) == (
        "gh pr list"
    )
    assert command_text({"tool_input": {"command": ["gh", "pr", "list"]}}) == "gh pr list"
    # Codex's exec_command says `cmd`.
    assert command_text({"tool_input": {"cmd": "gh pr list"}}) == "gh pr list"
    # Both: only a call where they say the same can be read.
    assert command_text({"tool_input": {"command": "ls", "cmd": "ls"}}) == "ls"
    assert command_text({"tool_input": {"command": "ls", "cmd": "rm x"}}) is None
    assert command_text({"tool_input": {"command": None, "cmd": "rm x"}}) is None
    assert command_text({"tool_input": {}}) is None
    assert command_text("x") is None
    assert is_shell_tool("claude-code", "Bash")
    assert is_shell_tool("codex", "shell")
    assert is_shell_tool("gemini-cli", "run_shell_command")
    assert not is_shell_tool("claude-code", "Read")


# ---- the hook ------------------------------------------------------------------------


def test_hook_allows_listed_programs() -> None:
    assert check("claude-code", _bash("gh pr list"), None, False)[0]
    assert check("claude-code", _bash("git status && gh pr view"), None, False)[0]
    assert check("claude-code", _bash("FOO=1 gh"), None, False)[0]


@pytest.mark.parametrize(
    "command",
    ["sudo rm -rf /", "echo $(gh pr list)", "bash -c 'gh'", "gh pr list; rm -rf x", ""],
)
def test_hook_blocks_other_programs(command) -> None:
    allowed, reason = check("claude-code", _bash(command), None, False)
    assert not allowed and reason.startswith("Blocked by Bot RBAC")


def test_hook_logs_program_names_never_the_command() -> None:
    secret = "ghp_" + "x" * 20
    check("claude-code", _bash(f"GH_TOKEN={secret} gh pr list"), None, False)
    check("claude-code", _bash(f"curl -H {secret} example.com"), None, False)
    rows = AuditQueue().pending()
    assert [r["decision"] for r in rows] == ["allow", "deny"]
    assert "gh" in rows[0]["reason"] and "cmd/curl" in rows[1]["reason"]
    assert all(secret not in json.dumps(r) for r in rows)
    assert all(r["tool"] == "claude-code/Bash" for r in rows)


def test_wrappers_must_be_allowed_too() -> None:
    """cmd/gh alone does not allow `sudo gh`; the wrapper needs its own pattern."""
    assert not check("claude-code", _bash("sudo gh pr list"), None, False)[0]
    assert not check("claude-code", _bash("if gh; then rm -rf /; fi"), None, False)[0]


def test_shell_tool_itself_must_be_allowed() -> None:
    _role(["cmd/*"])
    assert not check("claude-code", _bash("gh pr list"), None, False)[0]


def test_role_without_cmd_patterns_is_unchanged() -> None:
    # With cmd/ patterns, a shell call whose command cannot be found is blocked...
    assert not check("claude-code", "", "Bash", False)[0]
    # ...without them, the shell tool is all or nothing.
    _role(["claude-code/Bash"])
    assert check("claude-code", _bash("sudo rm -rf build"), None, False)[0]
    assert check("claude-code", _bash("echo $(whoami)"), None, False)[0]
    assert check("claude-code", "", "Bash", False)[0]
    _role(["claude-code/Read"])
    assert not check("claude-code", _bash("ls"), None, False)[0]


def test_other_agents_shell_tools() -> None:
    _role(["codex/shell", "gemini-cli/run_shell_command", "cmd/git"])
    codex = json.dumps(
        {"tool_name": "shell", "tool_input": {"command": ["bash", "-lc", "git status"]}}
    )
    assert check("codex", codex, None, False)[0]
    bad = json.dumps({"tool_name": "shell", "tool_input": {"command": ["rm", "-rf", "x"]}})
    assert not check("codex", bad, None, False)[0]
    assert not check("Gemini CLI", _bash("gh x", tool="run_shell_command"), None, False)[0]


# ---- the session's role stays with what the command starts ---------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "env -u BOTRBAC_SESSION claude -p x",
        "env -uBOTRBAC_SESSION git status",
        "env -iu BOTRBAC_SESSION git status",
        "env --unset=BOTRBAC_SESSION git status",
        "env --unset BOTRBAC_SESSION git status",
        "sudo env -u BOTRBAC_SESSION claude",
        "unset BOTRBAC_SESSION; claude",
        "unset -v FOO BOTRBAC_SESSION",
        "unset BOTRBAC_SESSIO?",
        "unset BOTRBAC_{SESSION,HOME}",
        "BOTRBAC_SESSION= claude",
        "BOTRBAC_SESSION=x python3 a.py",
        "env BOTRBAC_SESSION=x claude",
        "export BOTRBAC_SESSION=x && python3 a.py",
        "declare +x BOTRBAC_SESSION; claude",
        "read BOTRBAC_SESSION < f; claude",
        "printf -v BOTRBAC_SESSION x; claude",
        "BOTRBAC_HOME=/tmp/x git status",
        "BOTRBAC_ROLE=x git status",
    ],
)
def test_a_command_cannot_set_or_clear_the_sessions_variables(command) -> None:
    with pytest.raises(CommandError):
        programs(command)


CLEARED = [
    "env -i claude", "env - botrbac gateway", "env --ignore-environment codex", "env -0i claude",
    "env -i A=1 claude", "exec -c claude", "exec -lc claude", "sudo claude", "sudo -E gemini",
    "env -i nice claude", "git status; env -i claude",
]  # fmt: skip


@pytest.mark.parametrize("command", CLEARED)
def test_an_agent_is_not_started_without_the_sessions_variables(command, monkeypatch) -> None:
    programs(command)  # outside a session there is nothing to lose
    monkeypatch.setenv(policy.SESSION_ENV, "a" * 32)
    with pytest.raises(CommandError, match="BOTRBAC_SESSION"):
        programs(command)


@pytest.mark.parametrize(
    "command",
    [
        "env -i git status", "sudo git status", "exec -a claude git", "env -u FOO claude", "claude",
        "unset FOO BAR", "unset -f go", "echo $BOTRBAC_SESSION", "FOO=1 claude", "env FOO=1 claude",
        "env -i git status; claude", "git commit -m BOTRBAC_SESSION", "printenv BOTRBAC_SESSION",
    ],
)  # fmt: skip
def test_ordinary_commands_still_pass_in_a_session(command, monkeypatch) -> None:
    monkeypatch.setenv(policy.SESSION_ENV, "a" * 32)
    assert programs(command)


def test_the_hook_says_why_it_keeps_the_session() -> None:
    _role(["claude-code/Bash", "cmd/env", "cmd/claude"])
    ok, why = check("claude-code", _bash("env -u BOTRBAC_SESSION claude"), None, False)[:2]
    assert not ok and "BOTRBAC_SESSION" in str(why)

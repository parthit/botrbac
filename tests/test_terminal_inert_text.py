"""Terminal `cmd/` roles: `$(…)` and backticks that bash never runs.

Text in single quotes is never expanded, and Claude Code writes every commit message as
`git commit -m "$(cat <<'EOF' … EOF\\n)"`, whose quoted heredoc is never expanded either.
Both used to be refused as "command substitution". They pass now, as long as the text is
only handed to a program: in an assignment, or in a command that starts a shell builtin
(bash evaluates some builtins' arguments, as in `test -v 'a[$(…)]'`), it is still refused.
The commit text must also read the same to bash before 4.0, which scans it as shell text
to find the closing `)`: no `$`, backticks or backslashes, balanced quotes and parentheses.
"""

import json
import os
import shutil
import subprocess

import pytest

from botrbac_cli import policy
from botrbac_cli.check import check
from botrbac_cli.shellcmd import CommandError, programs
from tests.terminal_helpers import cache_policy


def commit(body: str, marker: str = "'EOF'", after: str = "") -> str:
    return f'git commit -m "$(cat <<{marker}\n{body}\nEOF\n)"{after}'


@pytest.mark.parametrize(
    ("command", "found"),
    [
        ("echo 'cost: $(5)'", ["echo"]),
        ("echo 'use `ls`'", ["echo"]),
        ("grep -n '$(' src", ["grep"]),
        ("git log --format='%H $(x)'", ["git"]),
        ("echo \\''$(x)'\\'", ["echo"]),  # \' is a literal quote; the middle is quoted
        (
            commit(
                "Fix the login bug\n\nIt's Bob's \"fix\" (see notes).\n\nCo-Authored-By: A <a@b.c>"
            ),
            ["git", "cat"],
        ),
        ("echo '$(x)' && true && pwd", ["echo", "true", "pwd"]),
        (commit(""), ["git", "cat"]),
        (commit("msg", marker='"EOF"'), ["git", "cat"]),
        (commit("msg", marker="'EOF'", after=" && git push"), ["git", "cat"]),
        ("git add . && " + commit("msg"), ["git", "cat"]),
    ],
)
def test_inert_text_passes(command, found) -> None:
    assert programs(command) == found


@pytest.mark.parametrize(
    "command",
    [
        # Bash expands these: not single quotes, or not the commit heredoc's exact shape.
        "echo \"'$(touch PWNED)'\"",
        "echo 'a'$(touch PWNED)'b'",
        "echo '$(x)' # $(touch PWNED)",
        commit("$(touch PWNED)", marker="EOF"),
        "git commit -m \"$(cat <<'EOF' ; touch PWNED\nx\nEOF\n)\"",
        "git commit -m \"$(cat <<'EOF'\nx\nEOF\ntouch PWNED\n)\"",
        "git commit -m \"$(cat <<'EOF'\nx\nEOF\n); touch PWNED; echo \"",
        "git commit -m \"$(cat <<'EOF'\nEOF\ntouch PWNED\nEOF\n)\"",
        # Inside $(…), bash 5 ends the text at a line that only starts with the marker
        # and reads the rest of that line as shell (audit 2026-12-11).
        'git commit -m "$(cat <<\'EOF\'\n(\nEOF)"; touch PWNED; echo "\nEOF\n)"',
        'git commit -m "$(cat <<"EOF"\n(\nEOF)"; touch PWNED; echo "\nEOF\n)"',
        'git commit -m "$(cat <<\'EOF\'\n(\nEOFX)"; touch PWNED; echo "\nEOF\n)"',
        "git commit -m \"$(cat <<-'EOF'\n\tx\n\tEOF\n)\"",
        "git commit -m \"$(cat x <<'EOF'\nmsg\nEOF\n)\"",
        "git commit -m \"$(bash <<'EOF'\ntouch PWNED\nEOF\n)\"",
        commit("x", after=' -m "$(touch PWNED)"'),
        "cat <<'EOF'\n$(touch PWNED)\nEOF",
        # Text an older bash would scan differently when it looks for the closing `)`.
        commit("It used $(x)"),
        commit("It used `x`"),
        commit("It used ${HOME}"),
        commit("a back\\slash"),
        commit("don't"),
        commit("an extra )"),
        commit("an open ("),
        commit('a stray "'),
        commit("Fix it (#123)"),  # a `#` scan reads `#123)` as a comment
        # The heredoc's text as the program.
        "\"$(cat <<'EOF'\ntouch\nEOF\n)\" PWNED",
        "sudo \"$(cat <<'EOF'\ntouch\nEOF\n)\" PWNED",
        # Kept, then run later.
        "X='a[$(touch PWNED)]'; let X",
        "PS4='$(touch PWNED)' set -x; echo",
        "env 'BASH_ENV=$(touch PWNED)' git status",
        "export 'X=$(touch PWNED)'",
        "X=\"$(cat <<'EOF'\na[$(touch PWNED)]\nEOF\n)\"; let X",
        "let 'a[$(touch PWNED)]'",
        "trap '$(touch PWNED)' EXIT; echo",
        "read X <<< 'a[$(touch PWNED)]'; let X",
        "printf -v X '%s' 'a[$(touch PWNED)]'",
        "mapfile X <<< '$(x)'",
        ". '$(x)'",
        "bash script.sh '$(x)'",
        "time read X <<< '$(x)'",
        # Builtins evaluate some arguments themselves.
        "test -v 'a[$(touch PWNED)]'",
        "getopts ab 'a[$(touch PWNED)]'",
        "unset 'a[$(touch PWNED)]'",
        "kill '$(x)'",
        "cd '$(x)'",
        "print '$(x)'",
        "command grep '$(x)' f",
        "/usr/bin/test -v 'a[$(x)]'",
        # A builtin may evaluate a variable's value, and the value can be built without
        # a literal `$(` (audit 2026-12-11).
        'p=\\$; v=a[${p}\\(touch\\ PWNED\\)]; test -v "a[$v]"',
        'p=\\$; v=${p}\\(touch\\ PWNED\\); test -v "a[$v]"',
        'test -v "$v"',
        '[ -v "${v}" ]',
        'let "$v"',
        'read "$v" <<< 1',
        'printf -v "$v" x',
        'declare "$v=1"',
        'local "$v=1"',
        'trap "$v" EXIT',
        'echo ok && test -v "\\\\$v"',
        # Every other form of expansion next to such a builtin is refused too (review of #180).
        'test -v "a[`touch PWNED`]"',
        "test -v $'a[\\x24(touch PWNED)]'",
        'test -v $"a[$v]"',
        'test -v "a[${v}]"',
        'test -v "a[${#v}]"',
        'test -v "a[$1]"',
        # A marker line with a trailing space is not the marker (review of #180).
        'git commit -m "$(cat <<\'EOF\'\n(\nEOF )"; touch PWNED; echo "\nEOF\n)"',
        "git commit -m \"$(cat <<'EOF'\nx\nEOF \n)\"",
    ],
)
def test_text_bash_may_run_is_still_refused(command) -> None:
    with pytest.raises(CommandError):
        programs(command)


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize(
    "command",
    [
        # Opens inside single quotes, so bash pairs the quotes differently from the
        # commit shape: botrbac must see the `touch` bash runs.
        "echo '\"$(cat <<'EOF'\n'; touch PWNED; echo '\nEOF\n)\"'",
        "echo '$(touch PWNED)'",
        "echo '`touch PWNED`'",
        "echo '$('touch PWNED')'",
        "echo \\''$(touch PWNED)'\\'",
        commit("$(touch PWNED) `touch PWNED` ${PWNED:=x}"),
        "echo '$(x)'\ntouch PWNED",
        "test -v 'a[$(touch PWNED)]'",
        "let 'a[$(touch PWNED)]'",
        "read 'a[$(touch PWNED)]' <<< x",
        "echo 'a[$(touch PWNED)]'; true 'a[$(touch PWNED)]'; pwd 'a[$(touch PWNED)]'",
    ],
)
def test_what_bash_runs_is_what_botrbac_found(command, tmp_path) -> None:
    """Run each allowed command in real bash: a file it creates must come from a program
    botrbac listed, never from text it read as inert."""
    try:
        found = programs(command)
    except CommandError:
        return  # refused: nothing runs
    bash = shutil.which("bash")
    assert bash
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path)}
    subprocess.run(  # noqa: S603 - bash with a fixed test command, in a temp folder
        [bash, "-c", command], cwd=tmp_path, env=env, capture_output=True, timeout=20
    )
    if (tmp_path / "PWNED").exists():
        assert "touch" in found


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "botrbac"))
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    return tmp_path


def _bash(command: str) -> str:
    return json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})


def test_the_hook_allows_the_commit_form_only_with_cmd_cat(home) -> None:
    message = commit("Fix the login bug\n\nIt is fixed (finally).")
    cache_policy(["claude-code/Bash", "cmd/git"], name="Git only")
    assert not check("claude-code", _bash(message), None, False)[0]
    cache_policy(["claude-code/Bash", "cmd/git", "cmd/cat"], name="Git and cat")
    assert check("claude-code", _bash(message), None, False)[0]
    # The same role still refuses a heredoc that bash would expand.
    assert not check("claude-code", _bash(commit("$(rm -rf x)", marker="EOF")), None, False)[0]


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_every_bash_builtin_is_known() -> None:
    """Inert text may go to any program botrbac does not know as a builtin. A builtin a
    newer bash adds must be listed in _BUILTINS, or it would count as an external program
    and could evaluate the text (as `test -v 'a[$(…)]'` does)."""
    from botrbac_cli.shellcmd import _BUILTINS

    bash = shutil.which("bash")
    assert bash
    listed = subprocess.run(  # noqa: S603 - bash listing its own builtins
        [bash, "-c", "compgen -b"], capture_output=True, text=True, check=True, timeout=20
    ).stdout.split()
    assert listed, "compgen -b listed nothing"
    assert set(listed) <= _BUILTINS, sorted(set(listed) - _BUILTINS)


@pytest.mark.parametrize(
    ("command", "found"),
    [
        ('cd "$HOME" && git status', ["cd", "git"]),
        ('echo "$HOME"', ["echo"]),
        ('grep "$X" f', ["grep"]),
        ("test -n '$HOME'", ["test"]),
        ('test -n "\\$HOME"', ["test"]),
        ("test -f README.md && echo ok", ["test", "echo"]),
    ],
)
def test_variables_pass_to_programs_and_text_only_builtins(command, found) -> None:
    assert programs(command) == found

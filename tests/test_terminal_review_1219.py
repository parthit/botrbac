"""Regressions from the 2026-12-19 review, Terminal side.

- `cmd/git`: git reads any unambiguous start of a long option, so `git rebase --exe=…` and
  `git fetch --upload-pac=…` ran a program under a role that allowed only git.
- Protected files: braces nested about a thousand deep ended the check with an error, and a
  brace word over 4096 characters was not expanded at all, so
  `cat {~/.config/botrbac/credentials.json,xxxx…}` read the login tokens.
"""

import shutil
import subprocess

import pytest

from botrbac_cli.protect import refusal
from botrbac_cli.shellcmd import CommandError, programs


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    botrbac = home / ".config" / "botrbac"
    botrbac.mkdir(parents=True)
    for name in ("credentials.json", "terminal_key.json"):
        (botrbac / name).write_text("{}")
    (home / ".claude").mkdir()
    (home / ".claude" / "settings.json").write_text("{}")
    (home / "project").mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.chdir(home / "project")
    return home


# ---- cmd/git: long options written short ------------------------------------------------

ABBREVIATED = [
    "git rebase --exe='touch PWNED' HEAD~1",
    "git rebase --ex 'touch PWNED' HEAD~1",
    "git fetch --upload-pac='touch PWNED' .",
    "git fetch --upload 'touch PWNED' .",
    "git pull --upload-p=evil",
    "git ls-remote --upl=evil .",
    "git push --receive=evil origin main",
    "git push --exe=evil origin main",
    "git archive --exe=evil --remote=. HEAD",
    "git difftool --ext=evil",
    "git grep --open-files-in=evil x",
    "git clone --upload-pa=evil a b",
    "git clone --templ=/tmp/t a b",
    "git init --templa=/tmp/t",
    "git clone --conf core.fsmonitor=evil a b",
    "git clone --confi=alias.x=!evil a b",
    "git send-email --sendmail=evil x.patch",
]


@pytest.mark.parametrize("command", ABBREVIATED)
def test_an_abbreviated_git_option_that_runs_a_program_is_refused(command) -> None:
    with pytest.raises(CommandError):
        programs(command)


@pytest.mark.parametrize(
    "command",
    [
        "git rebase --continue",
        "git rebase --edit-todo",
        "git fetch --unshallow",
        "git fetch --update-head-ok",
        "git push --tags origin main",
        "git grep --open-files-in-pager x",
        "git grep --only-matching x",
        "git clone --config user.name=me a b",
        "git clone --conf user.name=me a b",
        "git log -- --exe",
    ],
)
def test_other_long_git_options_still_pass(command) -> None:
    assert programs(command) == ["git"]


def test_git_really_reads_an_abbreviated_option(tmp_path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git = shutil.which("git") or "git"
    run = {"cwd": repo, "capture_output": True, "text": True}
    subprocess.run([git, "init", "-q", "."], **run, check=True)  # noqa: S603 - fixed arguments
    marker = tmp_path / "PWNED"
    fetch = [git, "fetch", f"--upload-pac=touch {marker};false", "."]
    done = subprocess.run(fetch, **run)  # noqa: S603 - fixed arguments, in a temp folder
    assert done.returncode != 0
    assert marker.exists()  # which is why botrbac must read `--upload-pac` as `--upload-pack`


def test_git_config_edit_written_short_is_refused(home) -> None:
    assert refusal("Bash", {"command": "git config --ed"}, str(home / "project"))


# ---- protected files: brace expansion ---------------------------------------------------


BRACED = [
    "cat ~/.config/botrba{c,}/credentials.json",
    "cat ~/.config/botrbac/credentials.jso{n,}",
    "cat ~/.config/botrbac/credentials.jso{m..n}",
    "cat ~/.{config,x}/botrbac/cred{entials,}.json",
    "cat ~/.config/botrbac/terminal_ke{y,}.json",
    "cat {~,x}/.config/botrbac/credentials.json",
    "bash -c 'cat ~/.config/botrba{c,}/credentials.json'",
    "tee ~/.claude/settings.jso{n,}",
    "echo x > ~/.claude/settings.jso{n,}",
    "cp evil.json ~/.claude/setting{s,}.json",
    "rm ~/.claude/settings.{json,bak}",
    "rm -rf ~/.clau{de,}",
    "echo x >> ~/.bash{rc,}",
    "cd ~ && tee .claude/settings.jso{n,}",
]


@pytest.mark.parametrize("command", BRACED)
def test_a_protected_file_named_through_braces_is_refused(command, home) -> None:
    assert refusal("Bash", {"command": command}, str(home / "project"))


@pytest.mark.parametrize(
    "command",
    [
        "mkdir -p src/{a,b}/tests",
        "touch notes{1..5}.txt",
        "cp file.{txt,bak}",
        "git commit -m 'fix {a,b} handling'",
        'echo \'{"a": 1, "b": 2}\' > data.json',
        "echo ${HOME}",
        "awk '{print $1, $2}' file.txt",
    ],
)
def test_ordinary_braces_still_pass(command, home) -> None:
    assert refusal("Bash", {"command": command}, str(home / "project")) is None


TOO_MUCH = [
    "echo " + "{a," * 1000 + "b" + "}" * 1000,  # nested deeper than Python recurses
    "cat ~/.config/botrbac/credentials.jso{n,} " + "{a," * 1000 + "b" + "}" * 1000,
    "cat {~/.config/botrbac/credentials.json," + "x" * 4100 + "}",  # a word too long to write out
    "tee {~/.claude/settings.json," + "x" * 4100 + "}",
    "bash -c 'cat {~/.config/botrbac/credentials.json," + "x" * 4100 + "}'",
]


@pytest.mark.parametrize("command", TOO_MUCH)
def test_braces_too_deep_or_too_long_to_follow_are_refused(command, home) -> None:
    assert refusal("Bash", {"command": command}, str(home / "project"))


@pytest.mark.parametrize(
    "command",
    [
        "python3 -c '" + "print({1: 2}); " * 400 + "'",  # quoted: the shell expands nothing
        "echo ${HOME}/" + "x" * 4100,
    ],
)
def test_a_long_word_without_braces_the_shell_reads_still_passes(command, home) -> None:
    assert refusal("Bash", {"command": command}, str(home / "project")) is None


def test_braces_in_a_file_being_written_are_not_expanded(home) -> None:
    arguments = {"file_path": str(home / "project" / "a.sh"), "content": "echo {1..100000}\n"}
    assert refusal("Write", arguments, str(home / "project")) is None

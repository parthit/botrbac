"""How the hook reads a git command, held against git itself.

`git rebase --exe=rm` runs rm: git takes any unambiguous start of an option, and many of its
options name a program. So every option of every git command the reader lets through is given
a small program, and git is run. When the program ran, the reader must have refused the
command or named the program, however the option is spelt.
"""

import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from botrbac_cli.gitcmd import _GIT_COMMANDS
from botrbac_cli.shellcmd import CommandError, programs

GIT = shutil.which("git")
# ruff: noqa: S603, S607 - git, with options git itself lists
pytestmark = pytest.mark.skipif(GIT is None, reason="needs git")

# Words after the options, for commands that do nothing without them.
AFTER = {
    "add": ["a"], "archive": ["HEAD"], "bisect": ["start"], "blame": ["a"], "cherry-pick": ["side"],
    "clone": ["ORIGIN", "copy"], "commit": ["-am", "x"], "diff": ["HEAD~1"], "fetch": ["ORIGIN"],
    "format-patch": ["-1"], "grep": ["one"], "log": ["-1", "-p"], "ls-remote": ["ORIGIN"],
    "merge": ["side"], "pull": ["ORIGIN"], "push": ["ORIGIN"], "rebase": ["HEAD~1"],
    "remote": ["update"], "revert": ["HEAD"], "show": ["HEAD"], "submodule": ["status"],
    "tag": ["-a", "t", "-m", "x"], "config": ["user.name", "x"],
}  # fmt: skip


@pytest.fixture(scope="module")
def place(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A repository with two commits, a branch and an origin."""
    top = tmp_path_factory.mktemp("git")
    work = top / "work"
    work.mkdir()
    for line in (
        "git init -q -b main .",
        "echo one > a; git add a; git commit -qm 1",
        "git checkout -qb side; echo s > s; git add s; git commit -qm s; git checkout -q main",
        "echo two > a; git commit -qam 2",
        f"git clone -q --bare . {top}/origin",
    ):
        subprocess.run(["sh", "-ec", line], cwd=work, env=_env(top), check=True)
    top.joinpath("clean").mkdir()
    work.rename(top / "clean" / "work")
    top.joinpath("origin").rename(top / "clean" / "origin")
    return top


def _env(top: Path) -> dict[str, str]:
    who = {
        f"GIT_{a}_{b}": "x@example.com" for a in ("AUTHOR", "COMMITTER") for b in ("NAME", "EMAIL")
    }
    quiet = {"GIT_EDITOR": "true", "GIT_PAGER": "cat", "GIT_TERMINAL_PROMPT": "0"}
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(top),
        "GIT_CONFIG_NOSYSTEM": "1",
        **who,
        **quiet,
    }


def _options(place: Path, sub: str) -> list[str]:
    said = subprocess.run(
        ["git", sub, "--git-completion-helper-all"], capture_output=True, text=True, timeout=20,
        stdin=subprocess.DEVNULL, cwd=place / "clean" / "work",
    )  # fmt: skip
    return [w for w in said.stdout.split() if w.startswith("--") and len(w) > 2]


def _runs_it(place: Path, words: list[str]) -> bool:
    # All of it new each time: the command before may have written over any of it.
    now = place / "now"
    shutil.rmtree(now, ignore_errors=True)
    shutil.copytree(place / "clean", now)
    program = now / "prog"
    program.write_text(f"#!/bin/sh\ntouch {now}/ran\n", encoding="utf-8")
    program.chmod(0o755)
    try:
        subprocess.run(
            words, cwd=now / "work", env=_env(now), capture_output=True, stdin=subprocess.DEVNULL,
            timeout=10,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return False
    return (now / "ran").exists()


def _let_through(words: list[str]) -> bool:
    try:
        return set(programs(" ".join(words))) == {"git"}
    except CommandError:
        return False


def _commands(sub: str, place: Path) -> Iterator[tuple[str, list[str]]]:
    after = [w.replace("ORIGIN", f"{place}/now/origin") for w in AFTER.get(sub, [])]
    program = str(place / "now" / "prog")
    for option in _options(place, sub):
        name = option.rstrip("=")
        yield name, ["git", sub, f"{name}={program}", *after]


@pytest.mark.parametrize("sub", sorted(_GIT_COMMANDS))
def test_an_option_that_runs_a_program_is_refused_however_it_is_spelt(
    place: Path, sub: str
) -> None:
    holes = []
    for name, words in _commands(sub, place):
        if not _runs_it(place, words):
            continue
        for end in range(3, len(name) + 1):
            short = [words[0], words[1], name[:end] + words[2][len(name) :], *words[3:]]
            if _let_through(short) and _runs_it(place, short):
                holes.append(" ".join(short))
    assert not holes, "git runs the program, and the hook says only git runs:\n" + "\n".join(holes)


def test_git_does_run_programs_named_by_options(place: Path) -> None:
    """Without this the test above could pass because nothing ever ran."""
    ran = {
        f"{sub} {name}"
        for sub in ("rebase", "fetch", "clone", "ls-remote")
        for name, words in _commands(sub, place)
        if _runs_it(place, words)
    }
    assert {"rebase --exec", "fetch --upload-pack", "clone --upload-pack"} <= ran, ran

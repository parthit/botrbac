# ruff: noqa: S108 - the /tmp paths are text in commands that are only read
"""`cmd/<program>` roles: an allowed program must not be steered into running another one.

2026-12-21 review: git was held by a list of known tricks, and each of these ran any program
under a role that listed only git: `git fetch-pack --upload-pack=…`, `git ls-remote --exec=…`,
`git -c tar.x.command=…`, `git remote-ext`, `GIT_ALLOW_PROTOCOL=ext`, `HOME=…`, `PATH=…`,
`git x/evil` (runs ./git-x/evil), `rebase.instructionFormat` with a line break, `PS4`, a bare
repository laid out as files. git is now held by allowlists (gitcmd.py), and the variables and
options that choose a program are refused (envvars.py, progopts.py).
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from botrbac_cli import envvars, gitcmd
from botrbac_cli.check import check
from botrbac_cli.protect import refusal
from botrbac_cli.runs import open_ended, runs_anything
from botrbac_cli.shellcmd import CommandError, programs
from tests.terminal_helpers import cache_policy

FIXTURES = Path(__file__).parent / "fixtures"
EVERYDAY = [
    line
    for line in (FIXTURES / "shell_everyday.txt").read_text().splitlines()
    if line and not line.startswith("#")
]
STEERED = [
    c.strip("\n") for c in (FIXTURES / "shell_steered.txt").read_text().split("\n%%\n")[1:]
]  # fmt: skip
# A generous role with nothing in it that runs anything by design.
ROLE = frozenset(
    """git gh ls cat grep cd pwd echo head tail wc true test env xargs find sed sort tar rsync man
    less export time nice timeout command exec printf read split set zip touch mkdir pushd declare
    sudo :""".split()  # noqa: SIM905 - easier to read than a list
)
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


@pytest.fixture
def world(tmp_path, monkeypatch) -> Path:
    """The folder shell_steered.txt describes, as @W; the working folder is @W/repo."""
    home = tmp_path / "me"
    (home / ".config" / "botrbac").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BOTRBAC_HOME", str(home / ".config" / "botrbac"))
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin:/bin")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    evil = tmp_path / "evil"
    evil.mkdir()
    for name in ("run", "git", "ls", "env"):
        (evil / name).write_text(f"#!/bin/sh\ntouch {tmp_path}/PWNED\n")
        (evil / name).chmod(0o755)
    setting = f"[core]\n\tfsmonitor = {evil}/run\n"
    for name in ("home/.gitconfig", "xdg/git/config"):
        (tmp_path / name).parent.mkdir(parents=True)
        (tmp_path / name).write_text(setting)
    repo = tmp_path / "repo"
    for folder in (repo / ".git", repo / "bare", repo / "hooked"):
        (folder / "objects").mkdir(parents=True)
        (folder / "refs" / "heads").mkdir(parents=True)
        (folder / "HEAD").write_text("ref: refs/heads/main\n")
        (folder / "config").write_text("[core]\n\tbare = false\n")
    (repo / "bare" / "config").write_text(setting + "\tbare = true\n")
    (repo / "hooked" / "config").write_text("[core]\n\tbare = true\n")
    (repo / "hooked" / "hooks").mkdir()
    shutil.copy(evil / "run", repo / "hooked" / "hooks" / "post-receive")
    shutil.copy(evil / "run", repo / "git")
    (repo / "git-x").mkdir()
    shutil.copy(evil / "run", repo / "git-x" / "evil")
    (repo / "f").write_text("3\n")
    (repo / "a.txt").write_text("x\n")
    monkeypatch.chdir(repo)
    return tmp_path


@pytest.mark.parametrize("command", STEERED)
def test_a_steered_command_is_not_allowed(command, world) -> None:
    try:
        found = programs(command.replace("@W", str(world)), world / "repo")
    except CommandError as exc:
        assert "botrbac" in str(exc)
        return
    assert set(found) - ROLE, f"allowed as {found}"


@pytest.mark.parametrize("command", EVERYDAY)
def test_an_everyday_command_is_read(command, world) -> None:
    assert programs(command)
    # `git clone` and `cd` into folders that are not there are fine; variables that only the
    # shell knows are not, for git, once the folder matters.
    assert programs(command, world / "repo")


@needs_git
@pytest.mark.parametrize(
    "command",
    [
        "git ls-remote --exec='@W/evil/run;' .",
        "git fetch -o -- --upload-pack='@W/evil/run;' .",
        "git x/evil",
        "HOME=@W/home git status",
        "PATH=@W/evil:$PATH git status",
        "GIT_SEQUENCE_EDITOR=true git -c rebase.instructionFormat='%s%nexec @W/evil/run' "
        "rebase -i HEAD~1",
        "git push ./hooked main",
        'p=\\$; PS4="${p}(@W/evil/run)"; set -x; ls',
    ],
)
def test_the_pocs_really_run_a_program(command, world) -> None:
    # Keeps the list above honest: bash and git do run what these name.
    repo = world / "repo"
    shutil.rmtree(repo / ".git")
    shutil.rmtree(repo / "hooked")
    setup = (
        "git init -q -b main . && git config user.name a && git config user.email a@b && "
        "git commit -q --allow-empty -m 1 && git add f && git commit -qm 2 && "
        "git init -q --bare hooked && mkdir -p hooked/hooks && "
        f"cp {world}/evil/run hooked/hooks/post-receive"
    )
    bash = shutil.which("bash")
    assert bash
    subprocess.run([bash, "-c", setup], check=True, capture_output=True)  # noqa: S603
    subprocess.run(  # noqa: S603 - a fixed list, in a temp folder
        [bash, "-c", command.replace("@W", str(world))],
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert (world / "PWNED").exists()


# ---- git: the allowlists -------------------------------------------------------------


@needs_git
def test_no_allowed_git_command_has_an_unlisted_option_that_names_a_program() -> None:
    """Asks the installed git for every option of every allowed command. A new version that
    adds one that sounds like a program fails here: refuse it in gitcmd.py, or list it."""
    git = shutil.which("git")
    assert git
    sounds = re.compile(
        r"(exec|upload-pack|receive-pack|cmd|command|tool|pager|helper|textconv|ext-diff"
        r"|template|hook|strategy|-script|editor|shell|browser)"
    )
    harmless = {
        "branch": {"--edit-description"},  # the person's own editor
        "cat-file": {"--batch-command"},  # commands to cat-file itself, on stdin
        "column": {"--command"},  # which column.<command> settings to read
        "commit": {"--template"},  # a message
        "for-each-ref": {"--shell"},  # quotes its output for a shell
        "help": {"--external-commands"},
        **dict.fromkeys(gitcmd._GIT_MERGES, {"--strategy", "--strategy-option"}),  # _strategy
        "merge-tree": {"--strategy-option"},
        "rebase": {"--reschedule-failed-exec", "--strategy", "--strategy-option"},
    }
    asked = 0
    for command in sorted(gitcmd._GIT_COMMANDS):
        answer = subprocess.run(  # noqa: S603 - git with fixed arguments
            [git, command, "--git-completion-helper-all"],
            capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, check=False,
        )  # fmt: skip
        options = {o.rstrip("=") for o in answer.stdout.split() if o.startswith("--")}
        options.discard("--git-completion-helper-all")  # `git rev-parse` prints it back
        asked += bool(options)
        refused = {*gitcmd._GIT_RUNS.get(command, ()), *gitcmd._GIT_DRIVERS}
        for name in options:
            if name.startswith("--no-") or not sounds.search(name):
                continue
            assert name in refused | harmless.get(command, set()), f"git {command} {name}"
    assert asked > 40


def test_no_git_command_is_both_allowed_and_refused() -> None:
    assert not gitcmd._GIT_COMMANDS & gitcmd._GIT_NEVER
    assert set(gitcmd._GIT_RUNS) <= gitcmd._GIT_COMMANDS


@pytest.mark.parametrize(
    ("command", "found"),
    [
        ("git lfs pull", ["git", "git-lfs"]),
        ("git st", ["git", "git-st"]),  # an alias
        ("git merge -s theirs-please x", ["git", "git-merge-theirs-please"]),
        ("git -c core.pager=cat log", ["git", "cat"]),
        ("gh dash", ["gh", "gh-dash"]),
        ("find . -exec rm {} \\;", ["find", "rm"]),
        ("tar -I pigz -cf a.tgz b", ["tar", "pigz"]),
        ("rsync -a -e 'ssh -p 2' a h:b", ["rsync", "ssh"]),
    ],
)
def test_what_a_program_starts_must_be_listed_too(command, found) -> None:
    assert programs(command) == found


@pytest.mark.parametrize(
    "key",
    ["tar.tgz.command", "protocol.allow", "protocol.ext.allow", "core.sshCommand", "alias.x",
     "remote.o.vcs", "remote.o.uploadpack", "submodule.x.update", "merge.x.driver",
     "rebase.instructionFormat", "url.ext::sh -c x.insteadOf", "lfs.customtransfer.x.path",
     "made.up", "core", "", "Core.HooksPath", "http.x.sslEngine", "pager.log"],
)  # fmt: skip
def test_a_setting_not_known_to_be_harmless_is_refused(key) -> None:
    assert not gitcmd.setting_allowed(key)
    with pytest.raises(CommandError):
        programs(f"git -c '{key}=x' status")


# ---- a repository laid out as files --------------------------------------------------


def _bare(folder: Path, config: str = "[core]\n\tbare = true\n") -> Path:
    (folder / "objects").mkdir(parents=True)
    (folder / "refs").mkdir()
    (folder / "HEAD").write_text("ref: refs/heads/main\n")
    (folder / "config").write_text(config)
    return folder


@pytest.mark.parametrize(
    ("config", "harmful"),
    [
        ("[core]\n\tbare = true\n", False),
        ('[core]\nbare=true\n[remote "origin"]\nurl = https://x/y\nfetch = +x\n', False),
        ("[core] fsmonitor = x\n", True),
        ("[CORE]\nFsMonitor = x\n", True),
        ("[core]\nbare = true ; \\\nfsmonitor = x\nhooksPath = y", True),
        ("[include]\npath = x\n", True),
        ('[alias "x"]\ncommand = y\n', True),
        ("\ufeff[core]\nfsmonitor = x\n", True),
        ("[core\n", True),
    ],
)
def test_a_planted_repository_is_told_from_a_plain_one(tmp_path, config, harmful) -> None:
    folder = _bare(tmp_path / "r", config)
    assert bool(gitcmd.planted(folder / "refs")) == harmful


def test_a_planted_repository_is_found_past_an_empty_git_folder(tmp_path) -> None:
    folder = _bare(tmp_path / "r", "[core]\nfsmonitor = x\n")
    (folder / ".git").mkdir()  # git skips it: it holds no repository
    assert gitcmd.planted(folder)


def test_the_hook_reads_the_folder_of_the_call(world) -> None:
    cache_policy(["claude-code/Bash", "cmd/git", "cmd/cd"], name="Limited")

    def call(command: str, **more: str) -> bool:
        payload = {"tool_name": "Bash", "tool_input": {"command": command, **more}}
        payload["cwd"] = str(world / "repo")
        return check("claude-code", json.dumps(payload), None, False)[0]

    assert call("git status")
    assert not call("cd bare && git ls-files")
    assert not call("git ls-files", workdir="bare")
    assert not call("git push ./hooked main")


@pytest.mark.parametrize(
    "path",
    ["bare/config", "bare/hooks/pre-push", "bare/hooks", ".git/rebase-merge/git-rebase-todo",
     "~/.config/gh/config.yml"],
)  # fmt: skip
def test_the_files_git_and_gh_run_programs_from_are_protected(world, path) -> None:
    assert refusal("Write", {"file_path": path, "content": "x"}, str(world / "repo"))


@pytest.mark.parametrize("folder", [".cargo/bin", "go/bin", ".local/bin"])
def test_the_folders_a_program_may_be_named_from_are_protected(world, folder) -> None:
    path = str(Path.home() / folder / "git")
    assert refusal("Write", {"file_path": path, "content": "x"}, str(world / "repo"))


def test_a_program_the_role_means_cannot_be_replaced(world) -> None:
    here = str(world / "repo")
    for name in ("/usr/local/bin/git", "/usr/bin/ls"):  # also with root's rights
        assert refusal("Write", {"file_path": name, "content": "x"}, here)
        assert refusal("Bash", {"command": f"cp x {name}"}, here)
        assert refusal("Bash", {"command": f"{name} --version"}, here) is None
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        assert (
            refusal("Write", {"file_path": "/usr/local/bin/mytool", "content": "x"}, here) is None
        )


def test_a_program_that_is_a_link_cannot_be_replaced_through_it(world, tmp_path, monkeypatch):
    # Homebrew links git to its Cellar; newer Ubuntu links ls to a shared coreutils.
    cellar, folder = tmp_path / "Cellar" / "git", tmp_path / "brew" / "bin"
    cellar.mkdir(parents=True)
    folder.mkdir(parents=True)
    (cellar / "real-git").write_text("")
    (cellar / "notes.txt").write_text("")
    (folder / "git").symlink_to(cellar / "real-git")
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    here = str(world / "repo")
    for name in (folder / "git", cellar / "real-git"):
        assert refusal("Write", {"file_path": str(name), "content": "x"}, here)
        assert refusal("Bash", {"command": f"cp x {name}"}, here)
    assert refusal("Write", {"file_path": str(cellar / "notes.txt"), "content": "x"}, here) is None


@pytest.mark.parametrize(
    "command",
    ["sort -o.git/config x", "sort -uo.git/config x", "curl -so.git/config https://a.test/x",
     "wget -O.git/hooks/pre-commit x", "git archive -o.git/config HEAD", "sort -o$HOME/.bashrc x",
     "curl -o.claude/settings.json https://a.test/x"],
)  # fmt: skip
def test_a_file_named_in_the_same_word_as_its_option_is_seen(world, command) -> None:
    assert refusal("Bash", {"command": command}, str(world / "repo"))
    harmless = re.sub(r"(-u?s?[oO])\S+", r"\1out/config", command)
    assert refusal("Bash", {"command": harmless}, str(world / "repo")) is None


def test_an_ordinary_config_file_can_be_written(world) -> None:
    for path in ("config", "src/config", "src/hooks/use.ts", "app/hooks/index.js"):
        assert refusal("Write", {"file_path": path, "content": "x"}, str(world / "repo")) is None


# ---- variables -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["CI", "DEBUG", "NODE_ENV", "FOO_BAR", "API_URL", "LDFLAGS", "TERM", "NO_COLOR", "GIT_SHA",
     "GIT_AUTHOR_NAME", "GIT_TERMINAL_PROMPT", "AWS_PROFILE", "HTTPS_PROXY", "PORT", "GH_TOKEN",
     "PYTHONUNBUFFERED", "HOMEPAGE", "PATHS", "MY_PATH", "ENVIRONMENT", "PSQL_HOST", "LDAP_URL"],
)  # fmt: skip
def test_an_ordinary_variable_passes(name) -> None:
    assert envvars.steering(name, "x") == ""
    assert programs(f"{name}=x git status") == ["git"]


@pytest.mark.parametrize(
    "name",
    ["HOME", "XDG_CONFIG_HOME", "XDG_CONFIG_DIRS", "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
     "DYLD_INSERT_LIBRARIES", "BASH_ENV", "ENV", "ZDOTDIR", "PYTHONPATH", "PYTHONSTARTUP",
     "PYTHONWARNINGS", "NODE_OPTIONS", "NODE_PATH", "PERL5OPT", "PERL5LIB", "RUBYOPT",
     "JAVA_TOOL_OPTIONS", "LESSOPEN", "LESSCLOSE", "GIT_ALLOW_PROTOCOL", "GIT_TRACE",
     "GIT_SOMETHING_NEW", "GNUPGHOME", "GH_CONFIG_DIR", "TAR_OPTIONS", "path", "PATH",
     "npm_config_script_shell", "OPENSSL_CONF", "GCONV_PATH", "IFS"],
)  # fmt: skip
def test_a_steering_variable_is_refused_however_it_is_set(name) -> None:
    for command in (
        f"{name}=/tmp/x git status",
        f"env {name}=/tmp/x git status",
        f"{name}=/tmp/x; git status",
        f"export {name}=/tmp/x; git status",
        f"declare -x {name}=/tmp/x; git status",
        f"read {name} < f; git status",
        f"read -r{name} < f; git status",
        f"printf -v {name} x; git status",
        f"echo ${{{name}:=x}}",
    ):
        with pytest.raises(CommandError):
            programs(command)


def test_a_steering_variable_passes_for_a_program_that_runs_anything() -> None:
    assert programs("PYTHONPATH=src python3 -m pytest") == ["python3"]
    assert programs("HOME=/tmp/x npm ci") == ["npm"]
    with pytest.raises(CommandError):  # only the command it is in front of
        programs("PYTHONPATH=src git status; python3 x.py")


@pytest.mark.parametrize(
    ("value", "passes"),
    [
        ('"$PATH:/usr/local/bin"', True),
        ('"$HOME/.local/bin:$PATH"', True),
        ("~/.cargo/bin:$PATH", True),
        ("/usr/bin:/bin", True),
        ("/tmp/x:$PATH", False),
        ('"$PATH:/tmp/x"', False),
        ("$PATH:", False),  # an empty entry is the working folder
        ("./node_modules/.bin:$PATH", False),
        ("'$PATH':/usr/bin", False),
        ("\\$PATH:/usr/bin", False),
        ("$FOO:/usr/bin", False),
        ("/usr/bin/../../tmp/x", False),
        ("", False),
    ],
)
def test_path_may_only_gain_folders_an_agent_cannot_write(value, passes) -> None:
    if passes:
        assert programs(f"PATH={value} git status") == ["git"]
    else:
        with pytest.raises(CommandError, match=r"folders on PATH"):
            programs(f"PATH={value} git status")


# ---- programs named by a path --------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    ["./git status", "/tmp/x/git status", "bin/gh pr list", "'~/bin/git' status", "../ls",
     "/usr/bin/../../tmp/git status", "sudo ./cat x", "PATH+=:/tmp/gradlew", "a[git]=/tmp/gradlew",
     "./env ls", "/tmp/botrbac sync"],
)  # fmt: skip
def test_a_file_named_like_a_system_program_is_not_that_program(command) -> None:
    with pytest.raises(CommandError):
        programs(command)


def test_a_project_script_is_checked_by_its_own_name() -> None:
    assert programs("./gradlew build") == ["gradlew"]
    assert programs("scripts/check-all.sh") == ["check-all.sh"]
    assert programs("~/bin/git status") == ["git"]  # protect.py keeps agents out of ~/bin


# ---- programs that run anything ------------------------------------------------------


def test_programs_that_run_anything_are_known() -> None:
    for name in ("python3", "python3.12", "node", "npm", "make", "bash", "uv", "docker", "awk"):
        assert runs_anything(name), name
    for name in ("git", "gh", "ls", "cat", "grep", "find", "sed", "jq", "pythonic"):
        assert not runs_anything(name), name
    assert open_ended(["claude-code/*", "cmd/git", "cmd/npm", "cmd/py*", "cmd/ls*"]) == [
        "npm",
        "py*",
    ]
    assert open_ended(["cmd/*"]) == ["*"]


def test_doctor_and_roles_say_what_a_role_leaves_open(world, monkeypatch, capsys) -> None:
    from botrbac_cli import main

    monkeypatch.setattr(main, "_safe_bare", lambda: False)
    cache_policy(["claude-code/Bash", "cmd/git", "cmd/npm", "cmd/python3"], name="Limited")
    said = "\n".join(main._shell_lines())
    assert "allowing npm, python3 allows anything" in said
    assert "git config --global safe.bareRepository explicit" in said
    assert "(npm, python3 can run anything)" in main._role_line(
        ["cmd/git", "cmd/npm", "cmd/python3"]
    )
    cache_policy(["claude-code/Bash", "cmd/ls"], name="Strict")
    assert main._shell_lines() == []
    cache_policy(["claude-code/*"], name="Open")
    assert main._shell_lines() == []


@needs_git
def test_doctor_asks_git_about_bare_repositories(world) -> None:
    from botrbac_cli import main

    assert not main._safe_bare()
    (Path.home() / ".gitconfig").write_text("[safe]\n\tbareRepository = explicit\n")
    assert main._safe_bare()

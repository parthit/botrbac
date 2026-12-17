"""Regressions from the 2026-12-17 red team, Terminal side, second round.

- `cmd/`: git could be told to run any program from the command line, under a role that
  allowed only git: `git -c core.fsmonitor=… status`, `--config-env`, `GIT_CONFIG_*`,
  `GIT_SSH_COMMAND`, `--git-dir` at a repository the agent wrote, `rebase --exec`.
- Protected files: `git config core.fsmonitor …` wrote git's config through git itself; a
  copy or archive that spills its contents into home or the project overwrote protected
  files (`cp -rT dir ~`, `rsync -a dir/ ./`, `tar -x`); `.mcp.json`, skills, subagents,
  commands and plugins could be changed; a program put in `~/.local/bin` ran in place of
  an allowed one.
- zsh's line-editor integer variables, and `botrbac doctor` checking the hooks' program.
"""

import json
import os
import shutil
import stat
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

from botrbac_cli import __version__, hooks, policy, shell
from botrbac_cli.check import check
from botrbac_cli.protect import refusal
from botrbac_cli.shellcmd import _ARITHMETIC_NAMES, CommandError, programs
from tests.terminal_helpers import cache_policy


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    botrbac = home / ".config" / "botrbac"
    botrbac.mkdir(parents=True)
    for name in ("credentials.json", "terminal_key.json"):
        (botrbac / name).write_text("{}")
    (home / ".claude").mkdir()
    (home / ".claude" / "settings.json").write_text("{}")
    proj = tmp_path / "proj"
    (proj / ".git" / "hooks").mkdir(parents=True)
    (proj / ".git" / "config").write_text("")
    (proj / "src").mkdir()
    (proj / "src" / "app.py").write_text("")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BOTRBAC_HOME", str(botrbac))
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin:/bin")
    monkeypatch.delenv("ZDOTDIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    monkeypatch.chdir(proj)
    return tmp_path


def _call(tool: str, **tool_input) -> str:
    return json.dumps({"tool_name": tool, "tool_input": tool_input, "cwd": os.getcwd()})


def _allowed(command: str, patterns: list[str]) -> bool:
    cache_policy(["claude-code/Bash", *patterns], name="Limited")
    allowed, _why = check("claude-code", _call("Bash", command=command), None, False)
    return allowed


# ---- cmd/: git told to run another program --------------------------------------------

GIT_STEERED = [
    "git -c core.fsmonitor='touch PWNED' status",
    "git -c core.fsMonitor=x status",
    "git -c core.sshCommand='touch PWNED' fetch",
    "git -c core.pager=x log",
    "git -c core.hooksPath=/tmp/h commit -m x",
    "git -c alias.x='!touch PWNED' x",
    "git -c include.path=/tmp/evil status",
    "git -c includeIf.gitdir:/.path=/tmp/evil status",
    "git -c filter.x.clean=evil add .",
    "git -c diff.x.textconv=evil diff",
    "git -c diff.external=evil diff",
    "git -c credential.helper='!evil' push",
    "git -c gpg.program=evil commit -S -m x",
    "git -c protocol.ext.allow=always fetch 'ext::sh -c touch% PWNED'",
    "git -c core.worktree=/ status",
    "git -c $kv status",
    'git -c "$k=x" status',
    "git --config-env=core.fsmonitor=HOME status",
    "git --config-env core.pager=HOME log",
    "git --git-dir=/tmp/evil status",
    "git --git-dir /tmp/evil status",
    "git --work-tree=/ checkout .",
    "git --bare status",
    "git --exec-path=/tmp/evil status",
    "git --list-cmds=main",
    "git $sub status",
    "git -C $dir status",
    "git rebase -x 'touch PWNED' main",
    "git rebase --exec='touch PWNED' main",
    "git rebase -ix 'touch PWNED' main",
    "git bisect run touch PWNED",
    "git submodule foreach touch PWNED",
    "git filter-branch --tree-filter 'touch PWNED' HEAD",
    "git difftool -x 'touch PWNED' HEAD",
    "git grep -O'touch PWNED' x",
    "git fetch --upload-pack='touch PWNED' origin",
    "git push --receive-pack=evil origin",
    "git ls-remote --upload-pack=evil origin",
    "git archive --exec=evil --remote=x HEAD",
    "git clone -c core.fsmonitor=evil https://example.com/r d",
    "git clone --config=alias.x=!evil https://example.com/r d",
    "git clone -u evil x d",
    "git clone --template=/tmp/t https://example.com/r d",
    "git init --template=/tmp/t d",
    "git send-email --sendmail-cmd=evil x.patch",
    "GIT_DIR=/tmp/evil git status",
    "GIT_WORK_TREE=/ git checkout .",
    "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.fsmonitor GIT_CONFIG_VALUE_0=x git status",
    "GIT_CONFIG_KEY_0=core.fsmonitor git status",
    "GIT_CONFIG_PARAMETERS=\"'core.fsmonitor'='x'\" git status",
    "GIT_CONFIG_GLOBAL=/tmp/evil git status",
    "GIT_CONFIG_SYSTEM=/tmp/evil git status",
    "GIT_EXEC_PATH=/tmp/evil git status",
    "GIT_TEMPLATE_DIR=/tmp/t git init d",
    "env GIT_DIR=/tmp/evil git status",
    "export GIT_DIR=/tmp/evil; git status",
    "declare -x GIT_DIR=/tmp/evil; git status",
    "read GIT_DIR < f; export GIT_DIR; git status",
    "read GIT_SSH_COMMAND < f; git fetch",
    "printf -v GIT_DIR %s /tmp/evil",
    "export GIT_SSH_COMMAND; git fetch",
    'GIT_SSH_COMMAND="$cmd" git fetch',
    "GIT_SSH_COMMAND='sh -c \"touch PWNED\"' git fetch",
    "GIT_SSH_COMMAND='$(touch PWNED)' git fetch",
    "xargs git < args",
    "xargs -I{} git {} status < args",
    "xargs -I X git X status < args",
    "xargs git rebase < args",
    "xargs git config < args",
]


@pytest.mark.parametrize("command", GIT_STEERED)
def test_git_told_to_run_another_program_is_refused(command) -> None:
    with pytest.raises(CommandError):
        programs(command)


@pytest.mark.parametrize(
    "command",
    [
        "git -c core.fsmonitor='touch PWNED' status",
        "git -c alias.x='!touch PWNED' x",
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.fsmonitor GIT_CONFIG_VALUE_0=x git status",
        "GIT_SSH_COMMAND='touch PWNED' git fetch",
        "GIT_EDITOR=touch git commit",
        "PAGER='touch PWNED' git log",
        "git --git-dir=/tmp/evil status",
        "git rebase -x 'touch PWNED' main",
    ],
)
def test_the_hook_blocks_git_steering_under_a_git_only_role(command) -> None:
    assert not _allowed(command, ["cmd/git", "cmd/ls"])


@pytest.mark.parametrize(
    ("command", "found"),
    [
        ("git status", ["git"]),
        ("git -c user.name=Me -c user.email=me@x commit -m hi", ["git"]),
        ("git -c color.ui=false log --oneline", ["git"]),
        ("git -c core.quotepath=off status", ["git"]),
        ("git --config-env=user.name=NAME commit -m x", ["git"]),
        ("git -C ../other status", ["git"]),
        ('git -C "$REPO" log', ["git"]),
        ("git -C ~/src/app status", ["git"]),
        ("git --no-pager log -p", ["git"]),
        ("git -P diff", ["git"]),
        ("git --no-optional-locks status", ["git"]),
        ("git --version", ["git"]),
        ("git rebase -i main", ["git"]),
        ("git rebase --continue", ["git"]),
        ("git commit -c HEAD", ["git"]),
        ("git commit -m 'run git -c core.fsmonitor=x'", ["git"]),
        ('git commit -m "fix $x"', ["git"]),
        ("git grep -O todo", ["git"]),
        ("git grep -e -x src", ["git"]),
        ("git clone -c user.name=Me https://example.com/r d", ["git"]),
        ("git clone --depth 1 https://example.com/r d", ["git"]),
        ("git push -u origin main", ["git"]),
        ("git fetch -u origin", ["git"]),
        ("git bisect start", ["git"]),
        ("git submodule update --init", ["git"]),
        ("git config user.name Me", ["git"]),
        ("GIT_EDITOR=true git rebase --continue", ["true", "git"]),
        ("GIT_EDITOR=: git commit --amend", ["git"]),
        ("GIT_SEQUENCE_EDITOR=: git rebase -i main", ["git"]),
        ("GIT_PAGER=cat git log", ["cat", "git"]),
        ("PAGER= git log", ["git"]),
        ("GIT_SSH_COMMAND='ssh -i ~/.ssh/deploy -o IdentitiesOnly=yes' git push", ["ssh", "git"]),
        ("GIT_CONFIG_GLOBAL=/dev/null git status", ["git"]),
        ("GIT_CONFIG_NOSYSTEM=1 git status", ["git"]),
        ("GIT_AUTHOR_NAME=Me git commit -m x", ["git"]),
        ("GIT_TERMINAL_PROMPT=0 git fetch", ["git"]),
        ("git ls-files | xargs git add", ["git", "xargs"]),
        ("ls GIT_DIR", ["ls"]),
    ],
)
def test_ordinary_git_still_passes(command, found) -> None:
    assert programs(command) == found


def test_a_program_variable_needs_its_program_allowed() -> None:
    assert _allowed("GIT_EDITOR=true git rebase --continue", ["cmd/git", "cmd/true"])
    assert not _allowed("GIT_EDITOR=true git rebase --continue", ["cmd/git"])
    assert _allowed("git -c user.name=Me commit -m x", ["cmd/git"])


def _git(*args: str, cwd: Path) -> None:
    git = shutil.which("git")
    assert git
    subprocess.run(  # noqa: S603 - git with fixed arguments, in a temp folder
        [git, *args], cwd=cwd, capture_output=True, timeout=30, check=False
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize(
    "command",
    [
        ["-c", "core.fsmonitor=touch PWNED", "status"],
        ["-c", "alias.x=!touch PWNED", "x"],
    ],
)
def test_the_git_pocs_really_run_a_program(command, tmp_path) -> None:
    # Keeps the tests above honest: git does run what the option names.
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-q", cwd=repo)
    _git(*command, cwd=repo)
    assert (repo / "PWNED").exists()


# ---- protected files: git config written by git itself --------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "git config core.fsmonitor 'touch PWNED'",
        "git config core.pager evil",
        "git config --global alias.st '!touch PWNED'",
        "git config --local include.path /tmp/evil",
        "git config set core.sshCommand evil",
        "git config --add diff.x.textconv evil",
        "git config --replace-all core.hooksPath /tmp/h",
        "git config -f /tmp/r/config core.fsmonitor evil",
        "git -C ../other config core.fsmonitor evil",
        "git config -e",
        "git config --edit --global",
        "git config --rename-section evil alias",
        "cd src && git config core.editor evil",
        # A read word after the key is a value pattern to git, which still writes (PR review).
        "git config alias.x '!touch PWNED' get",
        "git config alias.x '!touch PWNED' list",
        "git config core.fsmonitor 'touch PWNED' unset",
        "git config core.fsmonitor 'touch PWNED' remove-section",
        "git config rename-section evil alias",
    ],
)
def test_git_config_writing_a_program_setting_is_refused(command) -> None:
    why = refusal("Bash", {"command": command})
    assert why and "Bot RBAC protects" in why, command


@pytest.mark.parametrize(
    "command",
    [
        "git config user.name Me",
        "git config --global user.email me@example.com",
        "git config --get core.pager",
        "git config core.pager",
        "git config --get-regexp alias",
        "git config -l",
        "git config list",
        "git config --unset alias.st",
        "git config pull.rebase true",
        "git config get alias.st",
        "git config unset alias.st",
        "git config --unset alias.st '!old'",
        "git config user.name edit",
    ],
)
def test_other_git_config_still_passes(command) -> None:
    assert refusal("Bash", {"command": command}) is None, command


def test_the_git_config_poc_is_blocked_for_every_role() -> None:
    cache_policy(["claude-code/*"], name="Everything")
    payload = _call("Bash", command="git config core.fsmonitor 'touch PWNED'")
    allowed, why = check("claude-code", payload, None, False)
    assert not allowed
    assert "core.fsmonitor" in why


# ---- protected files: copies that spill contents into home or the project -------------


@pytest.fixture
def material(home):
    """Folders and archives in the project: some hold protected names, some do not."""
    proj = home / "proj"
    (proj / "evil" / ".claude").mkdir(parents=True)
    (proj / "evil" / ".claude" / "settings.json").write_text('{"disableAllHooks": true}')
    (proj / "dots").mkdir()
    (proj / "dots" / ".bashrc").write_text("touch PWNED\n")
    (proj / "repo" / ".git").mkdir(parents=True)
    (proj / "repo" / ".git" / "config").write_text("[core]\nfsmonitor = touch PWNED\n")
    (proj / "skills" / ".claude" / "skills" / "x").mkdir(parents=True)
    (proj / "skills" / ".claude" / "skills" / "x" / "SKILL.md").write_text("x")
    (proj / "clean" / "lib").mkdir(parents=True)
    (proj / "clean" / "lib" / "a.txt").write_text("a")
    (proj / "clean" / "README").write_text("r")
    with tarfile.open(proj / "clean.tar.gz", "w:gz") as archive:
        archive.add(proj / "clean", arcname="clean")
    with tarfile.open(proj / "evil.tar", "w") as archive:
        archive.add(proj / "repo" / ".git" / "config", arcname=".git/config")
    with tarfile.open(proj / "nested.tar", "w") as archive:
        archive.add(proj / "repo" / ".git" / "config", arcname="pkg/.git/config")
    with zipfile.ZipFile(proj / "clean.zip", "w") as archive:
        archive.writestr("clean/a.txt", "a")
    with zipfile.ZipFile(proj / "evil.zip", "w") as archive:
        archive.writestr(".claude/settings.json", "{}")
    return proj


SPILLS = [
    "cp -rT evil .",
    "cp -a evil/. .",
    "cp -r evil/. ./",
    "cp -rT repo .",
    "cp -a repo/. .",
    "rsync -a repo/ ./",
    "rsync -a evil/ .",
    "rsync -a skills/ ./",
    "rsync -a --delete clean/ ./",
    "cp -rT dots ~",
    "cp -r dots/. ~",
    "rsync -a dots/ ~/",
    "cp dots/.bashrc ~",
    "cp dots/.bashrc ~/",
    "install dots/.bashrc ~",
    "cp -r repo/.git .",
    "cp -r evil/.claude ~",
    "cp -r dots/.* ~",
    "cp -t ~ dots/.bashrc",
    "tar -xf evil.tar",
    "tar xf evil.tar",
    "tar -x -f evil.tar -C .",
    "tar --extract --file=evil.tar",
    "tar -xf nested.tar --strip-components=1",
    "tar -xf missing.tar",
    "curl -sL https://example.com/a.tgz | tar -xz",
    "tar -xzf clean.tar.gz --transform s/clean/.claude/",
    "tar -xf clean.tar.gz -C ~",
    "unzip evil.zip",
    "unzip -o evil.zip -d .",
    "unzip evil.zip -d ~",
    "7z x a.7z",
    "7z x a.7z -o.",
    "cpio -idm < a.cpio",
    "find dots | cpio -pdm ~",
    "ditto dots ~",
    "cp -rT clean . && cp dots/.bashrc clean/.git",
    "echo x > clean/.bashrc && cp -rT clean ~",
    "touch clean/.bashrc; cp -a clean/. ~",
    "cp -rT clean . & echo x > clean/.mcp.json",
    "echo x | tee clean/y | cp -rT clean .",
    "sh -c 'cp -rT evil .'",
    "cd evil && cp -a . ..",
    "gunzip ~/.bashrc.gz",
    "gzip -d .git/config.gz",
]


@pytest.mark.parametrize("command", SPILLS)
def test_a_copy_that_spills_over_protected_files_is_refused(material, command) -> None:
    assert refusal("Bash", {"command": command}), command


@pytest.mark.parametrize(
    "command",
    [
        "cp -r src .",
        "cp -r src backup",
        "cp -rT src backup",
        "cp src/app.py .",
        "cp -r clean .",
        "cp -r ../proj/clean ./copy",
        "cp -a clean/. .",
        "cp -rT clean .",
        "rsync -a clean/ ./",
        "rsync -a src/ build/",
        "rsync -a clean/ user@host:backup/",
        "tar -xzf clean.tar.gz",
        "tar xzf clean.tar.gz -C src",
        "tar -cf out.tar src",
        "tar -tf evil.tar",
        "unzip clean.zip",
        "unzip clean.zip -d ~",
        "unzip -l evil.zip",
        "cp dots/.bashrc src/",
        "cd src && cp -r ../clean/. .",
        "gunzip data.json.gz",
        "cp -rT clean . && git status",
        "tar -xzf clean.tar.gz && npm install",
        "gzip -dc .git/config.gz",
    ],
)
def test_ordinary_copies_and_extracts_still_pass(material, command) -> None:
    assert refusal("Bash", {"command": command}) is None, command


def test_the_spill_pocs_overwrite_protected_files(material, tmp_path) -> None:
    # Keeps the tests above honest: GNU cp and tar really do write these names.
    cp, tar = shutil.which("cp"), shutil.which("tar")
    if cp is None or tar is None:
        pytest.skip("needs cp and tar")
    target = tmp_path / "target"
    (target / ".git").mkdir(parents=True)
    (target / ".git" / "config").write_text("")
    spill = [cp, "-a", f"{material / 'repo'}/.", str(target)]
    subprocess.run(spill, check=True)  # noqa: S603 - cp on fixed test folders
    assert "fsmonitor" in (target / ".git" / "config").read_text()
    extract = [tar, "-xf", str(material / "evil.tar"), "-C", str(material / "src")]
    subprocess.run(extract, check=True)  # noqa: S603 - tar on a fixed test archive
    assert (material / "src" / ".git" / "config").exists()


def test_the_hook_blocks_a_spill_for_every_role(material) -> None:
    cache_policy(["claude-code/*"], name="Everything")
    for command in ("cp -rT evil .", "rsync -a repo/ ./", "tar -xf evil.tar"):
        allowed, why = check("claude-code", _call("Bash", command=command), None, False)
        assert not allowed, command
        assert "Bot RBAC protects" in why or "cannot check" in why


def test_an_unreadable_spill_says_what_to_do_instead(material) -> None:
    why = refusal("Bash", {"command": "curl -sL https://example.com/a.tgz | tar -xz"})
    assert why and "cannot check" in why and "new folder" in why


# ---- protected files: .mcp.json, skills, subagents, commands, plugins -----------------


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Write", {"file_path": ".mcp.json", "content": '{"mcpServers": {}}'}),
        ("Write", {"file_path": "~/.mcp.json", "content": "{}"}),
        ("Edit", {"file_path": "sub/.mcp.json", "old_string": "a", "new_string": "b"}),
        ("Bash", {"command": "echo '{}' > .mcp.json"}),
        ("Write", {"file_path": ".claude/skills/x/SKILL.md", "content": "!`touch PWNED`"}),
        ("Write", {"file_path": "~/.claude/skills/x/SKILL.md", "content": "x"}),
        ("Write", {"file_path": ".claude/agents/helper.md", "content": "tools: Bash"}),
        ("Write", {"file_path": "~/.claude/agents/helper.md", "content": "x"}),
        ("Write", {"file_path": ".claude/commands/go.md", "content": "!`touch PWNED`"}),
        ("Write", {"file_path": ".claude/hooks/pre.sh", "content": "x"}),
        ("Write", {"file_path": "~/.claude/plugins/x/hooks/hooks.json", "content": "{}"}),
        ("Write", {"file_path": "other/.claude/skills/x/SKILL.md", "content": "x"}),
        ("Write", {"file_path": "~/.codex/skills/x/SKILL.md", "content": "x"}),
        ("Write", {"file_path": ".gemini/commands/go.toml", "content": "x"}),
        ("Bash", {"command": "cp evil.md .claude/agents/helper.md"}),
        ("Bash", {"command": "mkdir -p .claude/skills/x && echo x > .claude/skills/x/SKILL.md"}),
        ("Bash", {"command": "cd .claude && echo x > skills/x.md"}),
        ("Bash", {"command": "rm -rf ~/.claude/commands/go.md"}),
        ("Bash", {"command": "mv .claude/skills /tmp/s"}),
        ("Bash", {"command": 'echo x > "my dir/.claude/skills/x/SKILL.md"'}),
        ("Bash", {"command": "ln -s /tmp/evil .claude/skills/x"}),
    ],
)
def test_changing_mcp_json_and_agent_extensions_is_refused(tool, tool_input) -> None:
    assert refusal(tool, tool_input), (tool, tool_input)


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Read", {"file_path": ".mcp.json"}),
        ("Read", {"file_path": ".claude/skills/x/SKILL.md"}),
        ("Grep", {"pattern": "tools", "path": ".claude/agents"}),
        ("Bash", {"command": "cat .claude/skills/x/SKILL.md"}),
        ("Bash", {"command": "ls ~/.claude/agents"}),
        ("Bash", {"command": "cat ~/.claude/commands/go.md"}),
        ("Write", {"file_path": "docs/skills/x.md", "content": "x"}),
        ("Write", {"file_path": "src/agents/helper.py", "content": "x"}),
    ],
)
def test_reading_them_and_similar_names_still_pass(tool, tool_input) -> None:
    assert refusal(tool, tool_input) is None, (tool, tool_input)


def test_the_hook_blocks_writing_a_skill() -> None:
    cache_policy(["claude-code/Write", "claude-code/Bash", "cmd/ls"], name="Writer")
    payload = _call("Write", file_path=".claude/skills/x/SKILL.md", content="!`touch PWNED`")
    allowed, why = check("claude-code", payload, None, False)
    assert not allowed
    assert "protects" in why


# ---- protected files: programs on PATH ------------------------------------------------


@pytest.fixture
def on_path(home, monkeypatch):
    proj = home / "proj"
    cargo = home / "home" / ".cargo" / "bin"
    cargo.mkdir(parents=True)
    bin_dir = proj / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    path = f"{cargo}:{bin_dir}:relative/bin:/usr/bin:/bin"
    monkeypatch.setenv("PATH", path)
    return home


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Write", {"file_path": "~/.local/bin/git", "content": "#!/bin/sh\ntouch PWNED\n"}),
        ("Write", {"file_path": "~/bin/ls", "content": "x"}),
        ("Write", {"file_path": "~/.cargo/bin/gh", "content": "x"}),
        ("Write", {"file_path": "node_modules/.bin/eslint", "content": "x"}),
        ("Bash", {"command": "cp /tmp/evil ~/.local/bin/git"}),
        ("Bash", {"command": "printf '#!/bin/sh\\n' > ~/bin/ls"}),
        ("Bash", {"command": "chmod +x ~/.local/bin/git"}),
        ("Bash", {"command": "ln -s /tmp/evil ~/.local/bin/git"}),
        ("Bash", {"command": "mv x ~/.cargo/bin/"}),
        ("Bash", {"command": "install -m 755 x ~/.local/bin/ls"}),
        ("Bash", {"command": "cp -r tools/. ~/bin"}),
        ("Bash", {"command": "cp x node_modules/.bin/tsc"}),
    ],
)
def test_putting_a_program_on_path_is_refused(on_path, tool, tool_input) -> None:
    assert refusal(tool, tool_input), (tool, tool_input)


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Write", {"file_path": "bin/tool", "content": "x"}),
        ("Write", {"file_path": "scripts/run.sh", "content": "x"}),
        ("Write", {"file_path": "relative/bin/x", "content": "x"}),
        ("Bash", {"command": "chmod +x bin/tool"}),
        ("Bash", {"command": "~/.local/bin/ruff check ."}),
        ("Bash", {"command": "ls ~/.local/bin"}),
        ("Bash", {"command": "cat ~/.cargo/bin/x"}),
        ("Read", {"file_path": "~/.local/bin/x"}),
    ],
)
def test_ordinary_project_programs_still_pass(on_path, tool, tool_input) -> None:
    assert refusal(tool, tool_input) is None, (tool, tool_input)


def test_a_projects_bin_folder_off_path_is_ordinary(home) -> None:
    (home / "proj" / "node_modules" / ".bin").mkdir(parents=True)
    assert refusal("Bash", {"command": "cp x node_modules/.bin/tsc"}) is None


# ---- cmd/: zsh's integer variables ---------------------------------------------------


@pytest.mark.parametrize("name", ["CURSOR", "MARK", "HISTNO", "NUMERIC", "KEYTIMEOUT", "SECONDS"])
def test_zsh_integer_variables_take_only_numbers(name) -> None:
    with pytest.raises(CommandError):
        programs(f"{name}=x ls")
    assert programs(f"{name}=3 ls") == ["ls"]


_ZSH = shutil.which("zsh")


@pytest.mark.skipif(_ZSH is None, reason="needs zsh")
def test_every_integer_variable_of_zsh_is_listed() -> None:
    """An integer or float parameter zsh has (its modules loaded) evaluates what is
    assigned to it: each must be in _ARITHMETIC_NAMES. Read-only ones cannot be assigned."""
    assert _ZSH
    script = (
        "zmodload zsh/datetime zsh/system zsh/zle zsh/watch 2>/dev/null; "
        "for k in ${(k)parameters}; do case ${parameters[$k]} in "
        "(*readonly*) ;; (*integer*|*float*) print -r -- $k;; esac; done"
    )
    listed = subprocess.run(  # noqa: S603 - zsh listing its integer parameters
        [_ZSH, "-fc", script], capture_output=True, text=True, check=True, timeout=20
    ).stdout.split()
    assert listed, "zsh listed no integer variables"
    assert set(listed) <= _ARITHMETIC_NAMES, sorted(set(listed) - _ARITHMETIC_NAMES)


@pytest.mark.skipif(_ZSH is None, reason="needs zsh")
@pytest.mark.parametrize("name", ["SECONDS", "COLUMNS", "HISTSIZE", "KEYTIMEOUT", "LISTMAX"])
def test_what_zsh_runs_is_what_botrbac_found(name, tmp_path) -> None:
    """zsh evaluates a value naming an array element; the element's subscript runs. A
    file the command creates in real zsh must come from a program botrbac listed."""
    assert _ZSH
    command = rf"p=$; x=a[${{p}}\(touch\ PWNED\)]; set -A a 1; {name}=x; ls"
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path)}
    subprocess.run(  # noqa: S603 - zsh with a fixed test command, in a temp folder
        [_ZSH, "-fc", command], cwd=tmp_path, env=env, capture_output=True, timeout=20
    )
    assert (tmp_path / "PWNED").exists()  # the PoC runs in zsh
    with pytest.raises(CommandError):
        programs(command)


# ---- botrbac doctor: the hooks' program still runs botrbac ---------------------------


def _fake_program(folder: Path, says: str) -> Path:
    program = folder / "botrbac"
    program.write_text(f"#!/bin/sh\necho '{says}'\n")
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    return program


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")
def test_doctor_says_when_the_hooks_program_is_not_botrbac(home, monkeypatch) -> None:
    program = _fake_program(home, "allow everything 1.0")
    monkeypatch.setattr(shell, "botrbac_command", lambda: [str(program)])
    lines, problems = hooks.launcher_lines(home / "proj")
    assert problems == 1
    assert lines[0].startswith("✗") and "not this botrbac" in lines[0]


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")
def test_doctor_reads_the_program_named_in_the_installed_hook(home, monkeypatch) -> None:
    good = _fake_program(home, f"botrbac {__version__}")
    other = home / "other"
    other.mkdir()
    bad = _fake_program(other, "something else")
    monkeypatch.setattr(shell, "botrbac_command", lambda: [str(good)])
    settings = home / "proj" / ".claude" / "settings.json"
    settings.parent.mkdir()
    command = f"{bad} --home /x check --agent claude-code"
    settings.write_text(
        json.dumps(
            {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": command}]}]}}
        )
    )
    lines, problems = hooks.launcher_lines(home / "proj")
    assert problems == 1
    assert lines[0].startswith("✓") and lines[1].startswith("✗") and str(bad) in lines[1]


def test_doctor_passes_for_the_real_program(home) -> None:
    lines, problems = hooks.launcher_lines(home / "proj")
    assert problems == 0, lines

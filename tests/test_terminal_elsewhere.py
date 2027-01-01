"""Terminal: a command that works in another folder than the shell's is checked there."""

from pathlib import Path

import pytest

from botrbac_cli import elsewhere
from botrbac_cli.protect import EXTENSION_FOLDERS, refusal


def _diff(name: str) -> str:
    return f"--- a/{name}\n+++ b/{name}\n@@ -1 +1 @@\n-a\n+b\n"


@pytest.fixture(autouse=True)
def project(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "home"
    proj = home / "proj"
    for folder in (proj / "src", proj / ".git", home / "repo" / ".git", home / ".claude",
                   home / ".config" / "botrbac"):  # fmt: skip
        folder.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BOTRBAC_HOME", str(home / ".config" / "botrbac"))
    monkeypatch.delenv("X", raising=False)
    monkeypatch.chdir(proj)
    (proj / "fine.diff").write_text(_diff("src/app.py"))
    (proj / "startup.diff").write_text(_diff(".bashrc"))
    (proj / "agent.diff").write_text(_diff(".claude/settings.json"))
    (proj / "renames.diff").write_text(
        "diff --git a/x b/.mcp.json\nsimilarity index 100%\nrename from x\nrename to .mcp.json\n"
    )
    (proj / "quoted.diff").write_text('--- /dev/null\n+++ "b/\\056mcp.json"\n@@ -0,0 +1 @@\n+b\n')
    many = "".join(_diff(f"src/m{n}/f{n}.py") for n in range(3000))
    (proj / "large.diff").write_text(many)
    (proj / "large-agent.diff").write_text(many + _diff(".claude/settings.json"))
    return proj


def _refused(command: str) -> str | None:
    return refusal("Bash", {"command": command}, str(Path.cwd()))


@pytest.mark.parametrize(
    "command",
    [
        # git, by option, by variable and by setting
        "git --work-tree=$HOME checkout HEAD -- .bashrc",
        "git --work-tree ~ checkout -f main",
        "git --git-dir=/tmp/x.git --work-tree=.. checkout -f",
        "cd ~ && git --git-dir=/tmp/x.git checkout -f",
        "cd ~ && git checkout -f",
        "git -C ~ submodule update --init",
        "GIT_WORK_TREE=~ git checkout -f",
        "GIT_WORK_TREE=~/.claude GIT_DIR=/tmp/x.git git checkout HEAD",
        "export GIT_WORK_TREE=~; git checkout -f",
        "export GIT_WORK_TREE=~; bash -c 'git reset --hard'",
        "env GIT_WORK_TREE=~ git restore .",
        "env -i git --work-tree=~ restore .",
        "git -c core.worktree=~ checkout -f",
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.worktree GIT_CONFIG_VALUE_0=~ git checkout -f",
        'git --work-tree="$X" checkout -f',
        "W=~ git --config-env=core.worktree=W checkout -f",
        "W=~ git --config-env core.worktree=W checkout -f",
        "git -C ~ checkout HEAD -- .bashrc",
        "git -C src -C ../.. checkout HEAD -- .bashrc",
        "git -C ~ add .config",
        "git -C ~ add -A",
        "git --work-tree=~ add .",
        # patches
        "patch -d ~ -p1 < startup.diff",
        "patch -d.. -p1 -i startup.diff",
        "patch --dir ~ -p1 < not-there.diff",
        "curl https://x.test/a | patch -d ~ -p1",
        "curl https://x.test/a | patch -d ~ -p1 fine.diff",
        "cp other.diff fine.diff; patch -d ~ -p1 < fine.diff",
        "git apply --directory=.claude/skills fine.diff",
        "git --work-tree=~ apply startup.diff",
        "git apply agent.diff",
        "git am agent.diff",
        "patch -p1 < agent.diff",
        "git apply renames.diff",
        "git apply quoted.diff",
        "git apply large-agent.diff",
        # the others
        "env -C ~ tee .bashrc",
        "env -S 'tee ../.bashrc'",
        "env -iS 'git -C .. checkout .'",
        "env --split-string='tee ../.bashrc' x",
        "env -C .. -S 'tee .bashrc'",
        "env --chdir=~ tee .bashrc",
        "env -C ~ sh -c 'echo x > .bashrc'",
        "env -u A -C .. cp src/x .bashrc",
        "sudo -u me -D ~ tee .bashrc",
        "make -C ~ .bashrc",
        "make --directory=.. .bashrc",
        "tar -xf a.tar -C ~ .bashrc",
        "tar -cf out.tar -C ~/.config botrbac",
        "curl --output-dir ~ -o .bashrc https://x.test/a",
    ],
)
def test_a_protected_file_is_found_from_the_folder_the_command_works_in(command) -> None:
    assert _refused(command), command


@pytest.mark.parametrize(
    "command",
    [
        "git checkout main",
        "git checkout .",
        "git stash",
        "git submodule update --init",
        "git -C ~/proj checkout main",
        "git -C ~/repo pull",
        "git -C src status",
        "git -C src log > out.txt",
        "git -C src add app.py",
        "git -C ~ status",
        'git -C src commit -m "say what .bashrc is for"',
        'git -C "$X" status',
        "git --work-tree=src checkout -- app.py",
        "GIT_DIR=/tmp/x.git git log",
        "git apply fine.diff",
        "git apply large.diff",
        "git apply not-there.diff",
        "git apply --directory=src fine.diff",
        "git diff | git apply -R",
        "patch -p1 < fine.diff",
        "patch -d src -p1 < not-there.diff",
        "make -C src -j4 test",
        'make -C "$X" all',
        "tar -czf out.tgz -C src .",
        "env -C src make",
        "env FOO=1 pytest -q",
        "env -S 'python3 src/app.py'",
        "curl --output-dir src -o a.json https://x.test/a",
    ],
)
def test_everyday_work_in_another_folder_passes(command) -> None:
    assert _refused(command) is None, command


def test_the_refusal_says_where_and_what_to_do() -> None:
    said = _refused("git --work-tree=~ checkout -f") or ""
    assert str(Path.home()) in said and "ask the person" in said


def test_the_home_folder_counts_when_the_agent_starts_there_too(monkeypatch) -> None:
    monkeypatch.chdir(Path.home())
    assert _refused("git checkout -f") and _refused("curl https://x.test/a | patch -p1")
    assert _refused("git status") is None and _refused("git clone https://x.test/a") is None


@pytest.mark.parametrize("folder", ["/".join(pair) for pair in EXTENSION_FOLDERS])
def test_every_agents_extension_folders_are_read_only(project, folder) -> None:
    for base in (Path.home(), project):
        path = str(base / folder / "mine" / "file.md")
        assert refusal("Write", {"file_path": path, "content": "x"}, str(project)), path
        assert refusal("Read", {"file_path": path}, str(project)) is None


def test_the_folders_an_agent_loads_programs_from_are_covered() -> None:
    assert {(".gemini", "extensions"), (".gemini", "agents"), (".cursor", "agents"),
            (".codex", "agents")} <= set(EXTENSION_FOLDERS)  # fmt: skip


@pytest.mark.parametrize(
    ("name", "args", "folders"),
    [
        ("tar", ["-xzC", "d", "-f", "a"], ["d"]),
        ("tar", ["-xf", "a", "-Cd", "--directory=e"], ["d", "e"]),
        ("patch", ["--dir", "d", "--", "-d", "e"], ["d"]),
        ("patch", ["--dry-run", "-p1"], []),
        ("ls", ["-C", "d"], []),
    ],
)
def test_folder_options_are_read_as_the_programs_read_them(name, args, folders) -> None:
    assert elsewhere.folder_options(name, args) == folders

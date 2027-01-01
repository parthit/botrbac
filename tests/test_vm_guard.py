"""Sandbox VM: built-in protection for paths that run code later, hidden secrets, and the list
of recent refusals the agent can read (`botrbac vm why`)."""

import errno
import json
import os
import sys
from pathlib import Path

import pytest

from botrbac_cli.main import main
from botrbac_cli.sandbox import denials
from botrbac_cli.sandbox.denials import Denials
from botrbac_cli.sandbox.fsrules import Access, FileRules, RuleError
from botrbac_cli.sandbox.policyfs import Audit, PolicyOps

ROOT = Path(__file__).resolve().parent.parent


def rules(text: str = "fs/write:**") -> FileRules:
    return FileRules.from_text(text)


# -- write protection --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        ".git/hooks",
        ".git/hooks/pre-commit",
        ".git/config",
        ".git/config.worktree",
        ".git",
        "vendor/lib/.git",  # a `.git` file could point git at a config the agent wrote
        ".git/modules/vendor/lib/hooks/post-checkout",
        ".git/modules/vendor/lib/config",
        ".git/worktrees/wt/config.worktree",
        "vendor/lib/.git/hooks/pre-commit",
        "vendor/lib/.git/config",
        ".gitmodules",
        ".gitattributes",
        "sub/.gitattributes",
        ".claude",
        ".claude/settings.json",
        "pkg/.claude/settings.local.json",
        ".mcp.json",
        "pkg/.mcp.json",
        ".vscode/tasks.json",
        ".vscode/launch.json",
        ".vscode/settings.json",
        ".idea/workspace.xml",
        ".github/workflows/ci.yml",
        "pkg/.github/workflows/ci.yml",
        ".envrc",
        "deep/down/.envrc",
        ".devcontainer/devcontainer.json",
        ".husky/pre-commit",
        ".pre-commit-config.yaml",
        # audit 2026-12-11: the other agents' project settings (MCP servers, hooks), git hook
        # managers, CI that runs on push, and tools that run commands on `cd`
        ".gemini/settings.json",
        "pkg/.gemini/settings.json",
        ".cursor/mcp.json",
        ".cursor/hooks.json",
        ".codex/config.toml",
        ".codex/hooks.json",
        ".git/info/attributes",
        ".githooks/pre-commit",
        "lefthook.yml",
        ".lefthook.yml",
        "lefthook-local.yml",
        ".lefthook-local.yml",
        ".gitlab-ci.yml",
        ".circleci/config.yml",
        "mise.toml",
        ".mise.toml",
        ".mise/config.toml",
        "mise.local.toml",
        "lefthook.toml",
        ".devcontainer.json",
        ".zed/tasks.json",
    ],
)
def test_paths_that_run_code_later_are_read_only(path):
    r = rules()
    assert r.access(path) is Access.READ
    assert r.protected(path) is not None
    assert r.visible(path)


@pytest.mark.parametrize(
    "path",
    [
        ".GIT/Hooks/pre-commit",
        ".Claude/settings.json",
        ".VSCODE/tasks.json",
        ".EnvRC",
        ".GitHub/Workflows/ci.yml",
        ".git/CONFIG",
    ],
)
def test_protection_ignores_case(path):
    assert rules().access(path) is Access.READ


@pytest.mark.parametrize(
    "path",
    [
        "package.json",
        "Makefile",
        "src/app.py",
        ".git/index",
        ".git/HEAD",
        ".git/objects/ab/cdef",
        ".git/refs/heads/main",
        ".git/COMMIT_EDITMSG",
        ".git/config.lock",
        ".github/CODEOWNERS",
        ".github/dependabot.yml",
        ".gitignore",
        "notes/.git-tips.md",
        ".gemini/GEMINI.md",  # instructions, not settings
        ".cursor/rules/style.mdc",
        ".git/info/exclude",
    ],
)
def test_ordinary_project_files_stay_writable(path):
    assert rules().access(path) is Access.WRITE


def test_a_rules_file_cannot_switch_protection_off():
    r = rules("fs/write:.git/hooks/**\nfs/write:.envrc\nfs/write:**")
    assert r.access(".git/hooks/pre-commit") is Access.READ
    assert r.access(".envrc") is Access.READ


def test_protection_grants_nothing():
    r = rules("fs/read:src/**")
    assert r.access(".envrc") is Access.NONE
    assert not r.visible(".claude/settings.json")


def test_explain_names_the_protection():
    r = rules()
    text = r.explain(".git/hooks/pre-commit")
    assert "built-in rule for files that run code later" in text
    assert "**/.git/hooks/**" in text
    assert "fs/write:**" in text
    assert rules("fs/read:**").explain(".envrc") == "read by fs/read:**"


# -- secrets hidden by default -----------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        "app/.env",
        ".env.local",
        "app/.env.production",
        ".ENV",
        "id_rsa",
        "keys/id_rsa.pub",
        "home/id_ed25519",
        "certs/server.pem",
        "certs/server.KEY",
        "a.p12",
        "a.pfx",
        ".netrc",
        "web/.npmrc",
        ".pypirc",
        ".aws",
        ".aws/credentials",
        "home/.ssh/config",
        ".gnupg/pubring.kbx",
    ],
)
def test_secrets_are_hidden_by_default(path):
    r = rules()
    assert r.access(path) is Access.NONE
    assert not r.visible(path)
    assert "built-in rule for secrets" in r.explain(path)


@pytest.mark.parametrize("path", [".env.example", "app/.env.sample", ".env.template", "env.py"])
def test_secret_templates_are_not_hidden(path):
    assert rules().access(path) is Access.WRITE


def test_allow_secret_lifts_the_built_in_rule_only():
    r = rules("fs/read:**\nfs/allow-secret:.env.test\nfs/allow-secret:slides/*.key")
    assert r.access(".env.test") is Access.READ
    assert r.access("slides/talk.key") is Access.READ
    assert r.access(".env") is Access.NONE
    assert r.access("other/talk.key") is Access.NONE


def test_allow_secret_grants_nothing_by_itself_and_deny_still_wins():
    assert rules("fs/allow-secret:.env").access(".env") is Access.NONE
    r = rules("fs/read:**\nfs/allow-secret:**/.env\nfs/deny:**/.env")
    assert r.access(".env") is Access.NONE
    assert rules("fs/read:**\nfs/allow-secret:**/.ENV").access("a/.env") is Access.READ


def test_allow_secret_does_not_lift_protection_or_windows_aliases():
    r = rules("fs/write:**\nfs/allow-secret:**")
    assert r.access(".env") is Access.WRITE
    assert r.access(".envrc") is Access.READ
    assert r.access(".env.") is Access.NONE


def test_allow_secret_is_a_rule_kind():
    with pytest.raises(RuleError):
        rules("fs/allow-secret:")
    assert len(rules("fs/allow-secret:.env").rules) == 1


def test_vm_explain_names_the_built_in_rules(tmp_path, capsys):
    f = tmp_path / "rules.txt"
    f.write_text("fs/write:**\n")
    assert main(["vm", "explain", "--rules", str(f), ".git/hooks/pre-commit", ".env"]) == 0
    out = capsys.readouterr().out
    assert ".git/hooks/pre-commit: protected by the built-in rule for files that run code" in out
    assert ".env: hidden by the built-in rule for secrets (**/.env)" in out


# -- the filesystem ----------------------------------------------------------------------------


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    if sys.platform != "linux":
        pytest.skip("the sandbox filesystem is Linux")
    root = tmp_path / "raw"
    for rel, text in {
        ".git/config": "[core]\n",
        ".git/hooks/pre-commit.sample": "#!/bin/sh\n",
        ".git/index": "",
        ".vscode/settings.json": "{}\n",
        "pkg/.envrc": "use nix\n",
        "pkg/main.py": "x = 1\n",
        "box/.env": "TOKEN=x\n",
        "box/notes.md": "n\n",
        "staging/pre-commit": "#!/bin/sh\n",
        "src/app.py": "print()\n",
    }.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


@pytest.fixture
def denials_file(tmp_path: Path) -> Path:
    return tmp_path / "run" / "denials"


@pytest.fixture
def ops(tree: Path, tmp_path: Path, denials_file: Path) -> PolicyOps:
    denials_file.parent.mkdir()
    return PolicyOps(
        tree,
        lambda: rules("fs/write:**"),
        Audit(tmp_path / "audit.jsonl"),
        denials=Denials(denials_file, interval=0),
    )


def errno_of(fn, *args) -> int:
    with pytest.raises(OSError) as info:
        fn(*args)
    return info.value.errno


def test_protected_files_cannot_be_changed_or_created(ops, tree):
    assert errno_of(ops.open, "/.git/config", os.O_WRONLY) == errno.EACCES
    assert errno_of(ops.truncate, "/.git/config", 0) == errno.EACCES
    assert errno_of(ops.unlink, "/.git/hooks/pre-commit.sample") == errno.EACCES
    assert errno_of(ops.create, "/.git/hooks/pre-commit", 0o755) == errno.EACCES
    assert errno_of(ops.create, "/.envrc", 0o644) == errno.EACCES
    assert errno_of(ops.create, "/pkg/.git", 0o644) == errno.EACCES
    assert errno_of(ops.mkdir, "/.claude", 0o755) == errno.EACCES
    assert errno_of(ops.mkdir, "/.github/workflows", 0o755) == errno.EACCES
    assert errno_of(ops.symlink, "/.mcp.json", "src/app.py") == errno.EACCES
    assert errno_of(ops.chmod, "/pkg/.envrc", 0o755) == errno.EACCES
    # A link left on the person's disk would let their own tools write there.
    assert errno_of(ops.symlink, "/notes", ".git/hooks/pre-commit.sample") == errno.EPERM
    assert errno_of(ops.symlink, "/cfg", ".git/config") == errno.EPERM
    assert errno_of(ops.symlink, "/pkg/env", "../.envrc") == errno.EPERM
    assert not (tree / "notes").is_symlink()
    assert not (tree / ".envrc").exists()
    assert not (tree / ".claude").exists()
    assert not ops.getattr("/.git/config")["st_mode"] & 0o222
    # They stay readable, and ordinary git work inside .git is allowed.
    fh = ops.open("/.git/config", os.O_RDONLY)
    assert ops.read("/.git/config", 100, 0, fh) == b"[core]\n"
    ops.release("/.git/config", fh)
    fh = ops.open("/.git/index", os.O_WRONLY)
    ops.release("/.git/index", fh)
    ops.release("", ops.create("/.git/config.lock", 0o644))


def test_renames_cannot_get_around_protection(ops, tree):
    # Onto a protected name, as git does with config.lock -> config.
    ops.release("", ops.create("/.git/config.lock", 0o644))
    assert errno_of(ops.rename, "/.git/config.lock", "/.git/config") == errno.EACCES
    assert errno_of(ops.rename, "/src/app.py", "/.envrc") == errno.EACCES
    # A folder onto a protected name, or holding protected files.
    assert errno_of(ops.rename, "/staging", "/.git/hooks") == errno.EACCES
    assert errno_of(ops.rename, "/staging", "/.husky") == errno.EACCES
    assert errno_of(ops.rename, "/.vscode", "/vscode-old") == errno.EACCES
    assert errno_of(ops.rename, "/pkg", "/pkg2") == errno.EACCES  # holds .envrc
    assert errno_of(ops.rename, "/.git", "/git-old") == errno.EACCES
    assert (tree / ".git" / "config").read_text() == "[core]\n"
    assert (tree / "pkg" / ".envrc").exists()
    # An ordinary folder still moves.
    ops.rename("/src", "/lib")
    assert (tree / "lib" / "app.py").exists()


def test_secrets_are_hidden_from_the_filesystem(ops):
    assert "box" in ops.readdir("/")
    assert ".env" not in ops.readdir("/box")
    assert errno_of(ops.getattr, "/box/.env") == errno.ENOENT


# -- telling the agent why ---------------------------------------------------------------------


def test_refusals_are_listed_with_op_path_and_rule(ops, denials_file):
    errno_of(ops.open, "/.git/config", os.O_WRONLY)
    errno_of(ops.getattr, "/box/.env")
    text = denials_file.read_text()
    assert text.startswith("# botrbac:")
    write_row = next(line for line in text.splitlines() if '".git/config"' in line)
    assert "EACCES" in write_row and "open" in write_row
    assert "built-in rule for files that run code later (**/.git/config)" in write_row
    hidden_row = next(line for line in text.splitlines() if '"box/.env"' in line)
    assert "ENOENT" in hidden_row and "built-in rule for secrets" in hidden_row
    assert stat_mode(denials_file) == 0o644


def stat_mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def test_a_refused_folder_move_never_names_a_hidden_file(ops, denials_file, tmp_path):
    assert errno_of(ops.rename, "/box", "/box2") == errno.EACCES
    text = denials_file.read_text()
    assert '"box -> box2"' in text
    assert ".env" not in text
    assert "something inside the folder is hidden or read-only" in text
    # The person's audit still has the full reason.
    rows = [json.loads(x) for x in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert any("box/.env" in row.get("reason", "") for row in rows)


def test_a_refused_folder_move_names_a_visible_read_only_file(ops, denials_file):
    assert errno_of(ops.rename, "/pkg", "/pkg2") == errno.EACCES
    assert "pkg/.envrc may not be changed" in denials_file.read_text()


def test_hidden_rows_do_not_depend_on_whether_the_file_exists(ops, denials_file):
    errno_of(ops.getattr, "/box/.env")  # exists
    errno_of(ops.getattr, "/box/.env.local")  # does not
    rows = [line.split("  ", 1)[1] for line in denials_file.read_text().splitlines()[2:]]
    assert rows[0].replace('"box/.env"', "P").replace("(**/.env)", "G") == rows[1].replace(
        '"box/.env.local"', "P"
    ).replace("(**/.env.*)", "G")


def test_denials_keep_the_last_few_and_count_repeats(tmp_path):
    d = Denials(tmp_path / "denials", keep=3, interval=0)
    for i in range(5):
        d.record("open", f"f{i}", "why", errno.EACCES)
    d.record("open", "f4", "why", errno.EACCES)
    rows = [line for line in (tmp_path / "denials").read_text().splitlines() if line[0] != "#"]
    assert [r.split('"')[1] for r in rows] == ["f2", "f3", "f4"]
    assert rows[-1].endswith("(x2)")


def test_denials_escape_control_characters_in_names(tmp_path):
    d = Denials(tmp_path / "denials", interval=0)
    d.record("create", "a\nFAKE ROW", "why", errno.EACCES)
    lines = (tmp_path / "denials").read_text().splitlines()
    assert len(lines) == 3  # two header lines, one row


def test_a_denials_file_that_cannot_be_written_never_breaks_operations(tree, tmp_path):
    ops = PolicyOps(tree, lambda: rules(), denials=Denials(tmp_path / "missing" / "denials"))
    assert errno_of(ops.create, "/.envrc", 0o644) == errno.EACCES


def test_vm_why_prints_recent_refusals(tmp_path, capsys, monkeypatch):
    f = tmp_path / "denials"
    d = Denials(f, interval=0)
    monkeypatch.setenv(denials.ENV, str(f))
    assert main(["vm", "why"]) == 0
    assert "refused nothing" in capsys.readouterr().out
    for i in range(30):
        d.record("open", f"f{i}", "read-only: read by fs/read:**", errno.EACCES)
    assert main(["vm", "why", "--last", "2"]) == 0
    out = capsys.readouterr().out
    assert '"f29"' in out and '"f28"' in out and '"f27"' not in out


def test_vm_why_outside_the_sandbox(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(denials.ENV, str(tmp_path / "nothing"))
    assert main(["vm", "why"]) == 1
    assert "inside the sandbox" in capsys.readouterr().err


def test_the_image_wires_the_denials_file_for_the_agent():
    entry = (ROOT / "vm" / "entrypoint.sh").read_text()
    assert '--denials "$denials"' in entry
    assert 'BOTRBAC_DENIALS="$denials"' in entry
    assert "chmod 755 /run/botrbac" in entry
    assert "botrbac vm why" in (ROOT / "vm" / "Dockerfile").read_text()


def test_gits_own_hard_link_attempts_stay_out_of_the_agents_list(ops, denials_file):
    assert errno_of(ops.link, "/.git/objects/ab/cd", "/.git/objects/tmp_obj") == errno.EPERM
    assert ".git/objects" not in denials_file.read_text()
    assert errno_of(ops.link, "/src/b.py", "/src/app.py") == errno.EPERM
    assert '"src/b.py": hard links are not allowed' in denials_file.read_text()


def test_protected_refusal_reads_plainly(ops, denials_file):
    errno_of(ops.open, "/.git/config", os.O_WRONLY)
    assert (
        '".git/config": read-only: protected by the built-in rule for files that run code later '
        "(**/.git/config); fs/write:** does not apply"
    ) in denials_file.read_text()

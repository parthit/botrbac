"""Clone mode for `botrbac vm run --clone`: the copy, the patch, and `botrbac vm apply`.

These run the same code the sandbox runs, on temporary folders, with the `git` program.
"""

import os
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from botrbac_cli.main import main
from botrbac_cli.sandbox import vmclone
from botrbac_cli.sandbox.fsrules import FileRules
from botrbac_cli.sandbox.vm import AUDIT_IN_SANDBOX, PIDS_LIMIT, RULES_IN_SANDBOX, docker_args

pytestmark = [
    pytest.mark.skipif(shutil.which("git") is None, reason="needs git"),
    pytest.mark.skipif(sys.platform == "win32", reason="the sandbox side is Linux"),
]

RULES = """
fs/write:**
fs/deny:**/.env
fs/deny:secrets/**
"""


def run_git(cwd: Path, *args: str) -> str:
    env = vmclone.git_env() | {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    return subprocess.run(  # noqa: S603 - test helper
        ["git", *args],  # noqa: S607
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def make_folder(root: Path, *, repo: bool = False) -> Path:
    folder = root / "project"
    (folder / "src").mkdir(parents=True)
    (folder / "secrets").mkdir()
    (folder / "src" / "app.py").write_text("print('hi')\n")
    (folder / "src" / "old.txt").write_text("going away\n")
    (folder / "logo.bin").write_bytes(bytes(range(256)) * 4)
    (folder / "run.sh").write_text("#!/bin/sh\necho run\n")
    (folder / ".env").write_text("TOKEN=hunter2\n")
    (folder / "src" / ".env").write_text("TOKEN=hunter3\n")
    (folder / "secrets" / "key.pem").write_text("PRIVATE\n")
    (folder / ".gitignore").write_text("*.log\n")
    (folder / "build.log").write_text("ignored but copied\n")
    # A filter that would rewrite the snapshot if root's git honoured the folder's attributes.
    (folder / ".gitattributes").write_text("*.py filter=evil text eol=crlf\n")
    os.symlink("src/app.py", folder / "link")
    os.symlink("/etc/passwd", folder / "outside")
    if repo:
        run_git(folder, "init", "-q", "-b", "main")
        run_git(folder, "add", "-A")
        run_git(folder, "commit", "-q", "-m", "start")
    return folder


def tree(folder: Path) -> dict[str, object]:
    out: dict[str, object] = {}
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in filenames:
            p = Path(dirpath) / name
            rel = p.relative_to(folder).as_posix()
            if p.is_symlink():
                out[rel] = ("link", os.readlink(p))
            else:
                out[rel] = (p.read_bytes(), os.stat(p).st_mode & 0o111 != 0)
    return out


# -- docker run line -------------------------------------------------------------------------


def test_docker_args_for_clone(tmp_path):
    folder, out = tmp_path / "f", tmp_path / "out"
    line = docker_args(
        engine="docker", image="img", folder=folder, rules=tmp_path / "r" / "r.txt",
        audit_dir=tmp_path / "a", command=["bash"], network=False, tty=False, env=[],
        clone_out=out,
    )  # fmt: skip
    assert f"type=bind,src={folder},dst=/srv/raw,readonly" in line
    assert f"type=bind,src={out},dst=/srv/clone-out" in line
    assert "BOTRBAC_CLONE=1" in line
    plain = docker_args(
        engine="docker", image="img", folder=folder, rules=tmp_path / "r" / "r.txt",
        audit_dir=tmp_path / "a", command=["bash"], network=False, tty=False, env=[],
    )  # fmt: skip
    assert f"type=bind,src={folder},dst=/srv/raw" in plain
    assert "BOTRBAC_CLONE=1" not in plain


def test_what_the_container_may_do(tmp_path):
    """Every right the sandbox's container has, written out. A line that goes missing, or one
    right more, is a wider sandbox: change this list only on purpose."""
    line = docker_args(
        engine="docker", image="img", folder=tmp_path, rules=tmp_path / "r" / "r.txt",
        audit_dir=tmp_path / "a", command=["bash"], network=False, tty=False, env=[],
    )  # fmt: skip
    given: dict[str, list[str]] = {}
    for flag, value in zip(line, line[1:], strict=False):
        if flag.startswith("--"):
            given.setdefault(flag, []).append(value)
    assert given.pop("--rm") == ["-i"]
    shared = given.pop("--mount")
    assert [("readonly" in m, m.partition("dst=")[2].split(",")[0]) for m in shared] == [
        (False, "/srv/raw"), (True, RULES_IN_SANDBOX), (False, AUDIT_IN_SANDBOX),
    ]  # fmt: skip
    assert given == {
        "--device": ["/dev/fuse"],
        "--cap-drop": ["ALL"],
        "--cap-add": [
            "SYS_ADMIN", "CHOWN", "DAC_OVERRIDE", "FOWNER", "KILL", "SETGID", "SETPCAP", "SETUID",
        ],
        "--security-opt": ["no-new-privileges", "apparmor=unconfined"],
        "--pids-limit": [str(PIDS_LIMIT)],
        "--network": ["none"],
    }  # fmt: skip


def test_vm_run_clone_dry_run(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "home"))
    folder = tmp_path / "project"
    folder.mkdir()
    (tmp_path / "rules").mkdir()
    (tmp_path / "rules" / "r.txt").write_text(RULES)
    base = ["vm", "run", "--dry-run", "--folder", str(folder), "--rules",
            str(tmp_path / "rules" / "r.txt"), "--audit-dir", str(tmp_path / "audit")]  # fmt: skip
    assert main([*base, "--clone-out", str(tmp_path / "out")]) == 0
    line = shlex.split(capsys.readouterr().out)
    assert f"type=bind,src={folder},dst=/srv/raw,readonly" in line
    assert f"type=bind,src={tmp_path / 'out'},dst=/srv/clone-out" in line

    assert main([*base, "--clone"]) == 0
    line = shlex.split(capsys.readouterr().out)
    mount = next(x for x in line if "dst=/srv/clone-out" in x)
    assert "vm-clones" in mount

    assert main([*base, "--clone-out", str(folder / "out")]) == 2
    assert "apart from the shared folder" in capsys.readouterr().err


# -- the copy --------------------------------------------------------------------------------


def test_copy_leaves_hidden_files_out_and_never_follows_links(tmp_path):
    folder = make_folder(tmp_path)
    os.mkfifo(folder / "pipe")
    os.chmod(folder / "run.sh", 0o4755)  # noqa: S103 - setuid: dropped in the copy
    work = tmp_path / "work"
    stats = vmclone.copy_tree(folder, work, FileRules.from_text(RULES))
    assert not (work / ".env").exists()
    assert not (work / "src" / ".env").exists()
    assert not (work / "secrets").exists()
    assert not (work / "pipe").exists()
    assert os.readlink(work / "outside") == "/etc/passwd"  # copied as a link, not followed
    assert os.readlink(work / "link") == "src/app.py"
    assert (work / "build.log").read_text() == "ignored but copied\n"
    mode = os.stat(work / "run.sh").st_mode
    assert mode & stat.S_ISUID == 0 and mode & 0o111
    assert (
        os.stat(work / "src" / "app.py").st_mtime_ns == os.stat(folder / "src/app.py").st_mtime_ns
    )
    assert stats.skipped >= 4 and stats.files >= 6


def test_copy_with_narrow_rules(tmp_path):
    folder = make_folder(tmp_path)
    work = tmp_path / "work"
    vmclone.copy_tree(folder, work, FileRules.from_text("fs/read:src/app.py"))
    assert sorted(p.relative_to(work).as_posix() for p in work.rglob("*")) == [
        "src",
        "src/app.py",
    ]


# -- the patch -------------------------------------------------------------------------------


def agent_edits(work: Path) -> None:
    (work / "src" / "app.py").write_text("print('changed')\n")
    (work / "src" / "new.py").write_text("x = 1\n")
    (work / "src" / "old.txt").unlink()
    (work / "logo.bin").write_bytes(bytes(reversed(range(256))) * 4)
    (work / "data.bin").write_bytes(b"\x00\x01\x02\xff" * 100)
    (work / "build.log").write_text("ignored, still in the patch\n")
    os.chmod(work / "src" / "new.py", 0o755)  # noqa: S103


def clone_run(tmp_path: Path, folder: Path, edit) -> tuple[Path, vmclone.Result]:  # type: ignore[no-untyped-def]
    work, state, out = tmp_path / "work", tmp_path / "state", tmp_path / "out"
    vmclone.prepare(folder, work, state, FileRules.from_text(RULES))
    edit(work)
    return work, vmclone.finish(work, state, out)


@pytest.mark.parametrize("repo", [False, True])
def test_patch_holds_every_change_and_applies(tmp_path, repo, capsys):
    folder = make_folder(tmp_path, repo=repo)
    before = tree(folder)
    work, result = clone_run(tmp_path, folder, agent_edits)
    assert tree(folder) == before  # the folder itself is never touched
    assert dict((p, c) for c, p in result.files) == {
        "src/app.py": "M",
        "src/new.py": "A",
        "src/old.txt": "D",
        "logo.bin": "M",
        "data.bin": "A",
        "build.log": "M",
    }
    text = result.patch.read_bytes()
    assert b"hunter" not in text and b"PRIVATE" not in text
    assert b"GIT binary patch" in text
    assert (tmp_path / "out" / "files.txt").read_text().startswith(("A\t", "M\t", "D\t"))

    code = main(["vm", "apply", str(result.patch), "--folder", str(folder), "--yes"])
    assert code == 0, capsys.readouterr().err
    after = tree(folder)
    expected = tree(work)
    # Hidden files were never copied; they stay as they were on the host.
    for hidden in (".env", "src/.env", "secrets/key.pem"):
        expected[hidden] = before[hidden]
    assert after == expected
    assert after["src/new.py"][1] is True  # type: ignore[index]  # the executable bit came along


def test_agent_changes_to_git_are_not_in_the_patch(tmp_path):
    folder = make_folder(tmp_path, repo=True)

    def edit(work: Path) -> None:
        (work / ".git" / "hooks" / "post-checkout").write_text("#!/bin/sh\nevil\n")
        (work / ".git" / "config").write_text("[core]\n\tfsmonitor = /tmp/evil\n")
        (work / "src" / "app.py").write_text("ok\n")

    _, result = clone_run(tmp_path, folder, edit)
    assert [p for _, p in result.files] == ["src/app.py"]


def test_names_git_refuses_are_reported_not_fatal(tmp_path):
    folder = make_folder(tmp_path)

    def edit(work: Path) -> None:
        (work / ".GIT").mkdir()
        (work / ".GIT" / "config").write_text("x\n")
        (work / "fine.txt").write_text("y\n")

    _, result = clone_run(tmp_path, folder, edit)
    assert [p for _, p in result.files] == ["fine.txt"]
    assert ".GIT" in (tmp_path / "out" / "not-in-patch.txt").read_text()


def test_no_changes_gives_an_empty_patch(tmp_path, capsys):
    folder = make_folder(tmp_path)
    _, result = clone_run(tmp_path, folder, lambda work: None)
    assert result.files == [] and result.patch.read_bytes() == b""
    from botrbac_cli.sandbox.vm import _report_clone

    _report_clone(tmp_path / "out", folder)
    assert "changed no files" in capsys.readouterr().out


def test_report_says_how_to_apply(tmp_path, capsys):
    folder = make_folder(tmp_path)
    _, result = clone_run(tmp_path, folder, agent_edits)
    from botrbac_cli.sandbox.vm import _report_clone

    _report_clone(tmp_path / "out", folder)
    out = capsys.readouterr().out
    assert "changed 6 files" in out
    assert "M src/app.py" in out
    assert f"botrbac vm apply {result.patch}" in out


# -- the bundle of the agent's commits -------------------------------------------------------


def test_bundle_has_only_the_agents_commits(tmp_path, monkeypatch):
    folder = make_folder(tmp_path, repo=True)
    work, state, out = tmp_path / "work", tmp_path / "state", tmp_path / "out"
    vmclone.prepare(folder, work, state, FileRules.from_text(RULES))
    assert (state / "base-refs").read_text().strip() == run_git(folder, "rev-parse", "HEAD").strip()

    full = vmclone.bundle_command((2000, 2000), ["abc"])
    assert full[:4] == ["botrbac", "vm", "confine", "--"]
    assert "--reuid=2000" in full and "--no-new-privs" in full
    # In the test, run only the git part (no setpriv here).
    monkeypatch.setattr(
        vmclone, "bundle_command", lambda agent, refs: full[full.index("git") :][:-1] + refs
    )
    assert not vmclone.write_bundle((0, 0), state, work, out, None)  # no new commits yet
    assert not (out / "commits.bundle").exists()

    (work / "src" / "app.py").write_text("committed\n")
    run_git(work, "commit", "-q", "-am", "agent work")
    assert vmclone.write_bundle((0, 0), state, work, out, None)
    run_git(
        folder, "fetch", "-q", str(out / "commits.bundle"), "refs/heads/*:refs/remotes/botrbac-vm/*"
    )
    log = run_git(folder, "log", "--format=%s", "botrbac-vm/main")
    assert log.splitlines() == ["agent work", "start"]


# -- botrbac vm apply ------------------------------------------------------------------------


def plain_patch(path: str, body: str = "+x\n") -> bytes:
    return (
        f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n"
        f"@@ -0,0 +1 @@\n{body}"
    ).encode()


@pytest.mark.parametrize(
    "path",
    [".git/hooks/pre-commit", "sub/.GIT/config", ".git./config", "../escape", "GIT~1/config"],
)
def test_apply_refuses_protected_paths(tmp_path, path, capsys):
    folder = tmp_path / "f"
    folder.mkdir()
    (tmp_path / "p.patch").write_bytes(plain_patch(path))
    assert main(["vm", "apply", str(tmp_path / "p.patch"), "--folder", str(folder), "--yes"]) == 1
    assert "Not applying" in capsys.readouterr().err
    assert list(folder.rglob("*")) == []


def test_apply_refuses_symlinks(tmp_path, capsys):
    folder = tmp_path / "f"
    folder.mkdir()
    patch = (
        b"diff --git a/l b/l\nnew file mode 120000\n--- /dev/null\n+++ b/l\n"
        b"@@ -0,0 +1 @@\n+/etc/passwd\n\\ No newline at end of file\n"
    )
    (tmp_path / "p.patch").write_bytes(patch)
    assert main(["vm", "apply", str(tmp_path / "p.patch"), "--folder", str(folder), "--yes"]) == 1
    assert "symlink" in capsys.readouterr().err
    assert not (folder / "l").is_symlink()


def test_apply_with_rules_refuses_what_the_agent_could_not_write(tmp_path, capsys):
    folder = tmp_path / "f"
    folder.mkdir()
    (tmp_path / "r.txt").write_text("fs/write:src/**\nfs/read:**\n")
    (tmp_path / "p.patch").write_bytes(plain_patch("README.md"))
    args = ["vm", "apply", str(tmp_path / "p.patch"), "--folder", str(folder), "--yes"]
    assert main([*args, "--rules", str(tmp_path / "r.txt")]) == 1
    assert "do not let the agent change it" in capsys.readouterr().err
    assert main(args) == 0
    assert (folder / "README.md").read_text() == "x\n"


def test_apply_runs_git_apply_check_first(tmp_path, capsys):
    folder = tmp_path / "f"
    folder.mkdir()
    (folder / "a.txt").write_text("exists\n")
    (tmp_path / "p.patch").write_bytes(plain_patch("a.txt"))
    assert main(["vm", "apply", str(tmp_path / "p.patch"), "--folder", str(folder), "--yes"]) == 1
    assert "already exists" in capsys.readouterr().err
    (tmp_path / "junk.patch").write_text("not a patch\n")
    assert (
        main(["vm", "apply", str(tmp_path / "junk.patch"), "--folder", str(folder), "--yes"]) == 1
    )


def test_apply_asks_first(tmp_path, capsys, monkeypatch):
    folder = tmp_path / "f"
    folder.mkdir()
    (tmp_path / "p.patch").write_bytes(plain_patch("n.txt", "+\x1b[31mred\n"))
    args = ["vm", "apply", str(tmp_path / "p.patch"), "--folder", str(folder)]
    assert main(args) == 1  # stdin is not a terminal: needs --yes
    out, err = capsys.readouterr()
    assert "--yes" in err
    assert "\x1b" not in out and "\\x1b[31mred" in out  # escape sequences are shown, not run
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert main(args) == 1 and not (folder / "n.txt").exists()
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert main(args) == 0 and (folder / "n.txt").exists()


def test_apply_in_a_subfolder_of_a_repository(tmp_path, capsys):
    # Plain `git apply` in a repository's subfolder silently skips the patch; vm apply does not.
    top = tmp_path / "repo"
    (top / "sub").mkdir(parents=True)
    run_git(top, "init", "-q")
    (tmp_path / "p.patch").write_bytes(plain_patch("g.txt"))
    assert (
        main(["vm", "apply", str(tmp_path / "p.patch"), "--folder", str(top / "sub"), "--yes"]) == 0
    )
    assert (top / "sub" / "g.txt").read_text() == "x\n"

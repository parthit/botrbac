"""The sandbox VM prototype: file rules, the rules-checked filesystem, and `botrbac vm`.

The filesystem's operations are called directly, as FUSE would call them, so these tests need
neither libfuse nor a container.
"""

import contextlib
import errno
import fcntl
import json
import os
import platform
import shlex
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from botrbac_cli.main import main
from botrbac_cli.sandbox import confine
from botrbac_cli.sandbox.fsrules import Access, FileRules, RuleError
from botrbac_cli.sandbox.policyfs import Audit, PolicyOps, RulesFile
from botrbac_cli.sandbox.vm import bind

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="the sandbox filesystem is Linux")

RULES = """
# the project
fs/write:src/**
fs/read:**
fs/deny:**/.env
fs/deny:secrets/**
"""


def rules(text: str = RULES) -> FileRules:
    return FileRules.from_text(text)


# -- rules -----------------------------------------------------------------------------------


def test_rules_levels_and_deny_wins():
    r = rules()
    assert r.access("src/app.py") is Access.WRITE
    assert r.access("src") is Access.WRITE  # `src/**` matches the folder itself
    assert r.access("README.md") is Access.READ
    assert r.access("src/.env") is Access.NONE
    assert r.access(".env") is Access.NONE
    assert r.access("secrets") is Access.NONE
    assert r.access("secrets/key.pem") is Access.NONE
    assert r.access("") is Access.READ


def test_nothing_matches_means_hidden():
    r = rules("fs/read:docs/api/**")
    assert not r.visible("README.md")
    assert r.visible("docs")  # on the way to docs/api
    assert r.access("docs") is Access.NONE
    assert r.visible("docs/api/index.md")
    assert not r.visible("docs/other.md")
    assert r.visible("")


def test_deny_ignores_case_and_unicode_form():
    r = rules("fs/read:**\nfs/deny:**/.env\nfs/deny:café/**")
    assert r.access("app/.ENV") is Access.NONE
    assert r.access(".Env") is Access.NONE
    assert r.access("café/menu.txt") is Access.NONE  # NFD spelling of café


def test_allow_rules_are_case_sensitive():
    r = rules("fs/write:src/**\nfs/read:**")
    assert r.access("SRC/app.py") is Access.READ


def test_star_stays_in_one_part():
    r = rules("fs/read:*.md")
    assert r.access("README.md") is Access.READ
    assert r.access("docs/x.md") is Access.NONE


def test_other_patterns_in_a_role_are_ignored():
    r = FileRules.parse(["claude-code/Read", "cmd/git", "fs/read:src/**"])
    assert len(r.rules) == 1


@pytest.mark.parametrize(
    "line",
    ["fs/read:", "fs/read:/etc/**", "fs/read:~/x", "fs/read:a/../b", "fs/exec:x", "fs/read:a**"],
)
def test_bad_rules_are_refused(line):
    with pytest.raises(RuleError):
        rules(line)


def test_explain_names_the_rule():
    r = rules()
    assert r.explain("src/a.py") == "write by fs/write:src/**"
    assert r.explain("x/.env") == "hidden by fs/deny:**/.env"
    assert r.explain("README.md") == "read by fs/read:**"


# -- the filesystem --------------------------------------------------------------------------


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    if sys.platform != "linux":
        pytest.skip("the sandbox filesystem is Linux")
    root = tmp_path / "raw"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("print('hi')\n")
    (root / "src" / ".env").write_text("TOKEN=src-secret\n")
    (root / "README.md").write_text("readme\n")
    (root / ".env").write_text("TOKEN=secret\n")
    (root / "secrets").mkdir()
    (root / "secrets" / "key.pem").write_text("KEY\n")
    return root


@pytest.fixture
def audit_file(tmp_path: Path) -> Path:
    return tmp_path / "audit.jsonl"


@pytest.fixture
def ops(tree: Path, audit_file: Path) -> PolicyOps:
    return PolicyOps(tree, lambda: rules(), Audit(audit_file), present_as=(2000, 2000))


def errno_of(fn, *args) -> int:
    with pytest.raises(OSError) as info:
        fn(*args)
    return info.value.errno


def read_all(ops: PolicyOps, path: str) -> bytes:
    fh = ops.open(path, os.O_RDONLY)
    try:
        return ops.read(path, 1 << 16, 0, fh)
    finally:
        ops.release(path, fh)


def audit_rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_listing_hides_denied_files(ops):
    assert sorted(ops.readdir("/")) == [".", "..", "README.md", "src"]
    assert sorted(ops.readdir("/src")) == [".", "..", "app.py"]


def test_denied_files_do_not_exist(ops):
    assert errno_of(ops.getattr, "/.env") == errno.ENOENT
    assert errno_of(ops.getattr, "/secrets/key.pem") == errno.ENOENT
    assert errno_of(ops.open, "/.env", os.O_RDONLY) == errno.ENOENT
    assert errno_of(ops.open, "/src/.env", os.O_RDONLY) == errno.ENOENT
    assert errno_of(ops.readdir, "/secrets") == errno.ENOENT


def test_reading_allowed_files(ops):
    assert read_all(ops, "/README.md") == b"readme\n"
    assert read_all(ops, "/src/app.py") == b"print('hi')\n"


def test_read_only_files_show_no_write_bits_and_cannot_change(ops, tree):
    assert ops.getattr("/README.md")["st_mode"] & 0o222 == 0
    assert ops.getattr("/src/app.py")["st_mode"] & 0o200
    assert errno_of(ops.open, "/README.md", os.O_WRONLY) == errno.EACCES
    assert errno_of(ops.open, "/README.md", os.O_RDONLY | os.O_TRUNC) == errno.EACCES
    assert errno_of(ops.truncate, "/README.md", 0) == errno.EACCES
    assert errno_of(ops.unlink, "/README.md") == errno.EACCES
    assert errno_of(ops.create, "/new.txt", 0o644) == errno.EACCES
    assert errno_of(ops.access, "/README.md", os.W_OK) == errno.EACCES
    assert (tree / "README.md").read_text() == "readme\n"


def test_files_appear_owned_by_the_agent(ops):
    attrs = ops.getattr("/src/app.py")
    assert (attrs["st_uid"], attrs["st_gid"]) == (2000, 2000)


def test_writing_in_allowed_folder(ops, tree):
    fh = ops.create("/src/new.py", 0o644)
    ops.write("/src/new.py", b"x = 1\n", 0, fh)
    ops.release("/src/new.py", fh)
    assert (tree / "src" / "new.py").read_text() == "x = 1\n"
    ops.mkdir("/src/pkg", 0o755)
    ops.rename("/src/new.py", "/src/pkg/new.py")
    ops.unlink("/src/pkg/new.py")
    ops.rmdir("/src/pkg")
    assert not (tree / "src" / "pkg").exists()


def test_cannot_create_a_denied_name_even_where_writes_are_allowed(ops, tree):
    assert errno_of(ops.create, "/src/.env", 0o644) == errno.EACCES
    assert (tree / "src" / ".env").read_text() == "TOKEN=src-secret\n"


def test_rename_cannot_move_files_out_of_rules(ops, tree):
    # Out of the writable folder, or onto a hidden name.
    assert errno_of(ops.rename, "/src/app.py", "/app.py") == errno.EACCES
    assert errno_of(ops.rename, "/src/app.py", "/src/.env") == errno.EACCES
    assert errno_of(ops.rename, "/README.md", "/src/README.md") == errno.EACCES


def test_folder_rename_checks_everything_inside(tmp_path, audit_file):
    root = tmp_path / "raw"
    (root / "src" / "config").mkdir(parents=True)
    (root / "src" / "config" / "token").write_text("t")
    r = "fs/write:src/**\nfs/deny:src/config/token"
    ops = PolicyOps(root, lambda: rules(r), Audit(audit_file))
    # Moving the folder would bring the hidden file out as src/cfg/token.
    assert errno_of(ops.rename, "/src/config", "/src/cfg") == errno.EACCES
    assert (root / "src" / "config" / "token").exists()


def test_hard_links_are_refused(ops):
    assert errno_of(ops.link, "/src/alias", "/src/app.py") == errno.EPERM


def test_symlinked_folder_cannot_lead_outside(tmp_path, audit_file):
    root = tmp_path / "raw"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_text("outside\n")
    (root / "link").symlink_to(outside)
    ops = PolicyOps(root, lambda: rules("fs/write:**"), Audit(audit_file))
    # The kernel resolves symlinks itself; this is the check for a path that got past it.
    assert errno_of(ops.open, "/link/secret.txt", os.O_RDONLY) == errno.EACCES
    assert stat.S_ISLNK(ops.getattr("/link")["st_mode"])


def test_audit_records_refusals_and_changes(ops, audit_file):
    read_all(ops, "/README.md")
    read_all(ops, "/README.md")
    errno_of(ops.open, "/.env", os.O_RDONLY)
    fh = ops.create("/src/b.py", 0o644)
    ops.release("/src/b.py", fh)
    rows = audit_rows(audit_file)
    reads = [r for r in rows if r["op"] == "read"]
    assert len(reads) == 1  # a read is kept once per path
    assert {"op": "open", "path": ".env", "decision": "deny"}.items() <= next(
        r for r in rows if r["path"] == ".env"
    ).items()
    assert any(r["op"] == "create" and r["path"] == "src/b.py" for r in rows)
    errno_of(ops.open, "/README.md", os.O_WRONLY)
    assert audit_rows(audit_file)[-1]["reason"] == "read-only: read by fs/read:**"


def test_rules_file_is_read_again_and_fails_closed(tmp_path, tree, audit_file):
    rules_path = tmp_path / "rules.txt"
    rules_path.write_text("fs/write:**")
    now = [0.0]
    source = RulesFile(rules_path, clock=lambda: now[0])
    ops = PolicyOps(tree, source, Audit(audit_file))
    assert ops.getattr("/README.md")

    rules_path.write_text("fs/read:src/**\n")
    os.utime(rules_path, ns=(1, 1))
    now[0] += 2
    assert errno_of(ops.getattr, "/README.md") == errno.ENOENT
    assert read_all(ops, "/src/app.py")

    rules_path.write_text("fs/nonsense\n")
    os.utime(rules_path, ns=(2, 2))
    now[0] += 2
    assert errno_of(ops.getattr, "/src/app.py") == errno.ENOENT  # broken rules hide everything
    assert source.error


# -- the CLI ---------------------------------------------------------------------------------


def test_vm_explain(tmp_path, capsys):
    rules_path = tmp_path / "rules.txt"
    rules_path.write_text(RULES)
    assert main(["vm", "explain", "--rules", str(rules_path), "src/a.py", ".env", "x"]) == 0
    out = capsys.readouterr().out
    assert "src/a.py: write by fs/write:src/**" in out
    assert ".env: hidden by fs/deny:**/.env" in out
    assert "x: read by fs/read:**" in out


def test_vm_run_dry_run(tmp_path, capsys):
    folder = tmp_path / "project"
    folder.mkdir()
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    (rules_dir / "r.txt").write_text(RULES)
    code = main(
        ["vm", "run", "--dry-run", "--engine", "docker", "--no-network", "--folder", str(folder),
         "--rules", str(rules_dir / "r.txt"), "--audit-dir", str(tmp_path / "audit"),
         "--", "git", "status"]
    )  # fmt: skip
    assert code == 0
    line = shlex.split(capsys.readouterr().out)
    assert line[:3] == ["docker", "run", "--rm"]
    assert f"type=bind,src={folder},dst=/srv/raw" in line
    assert f"type=bind,src={rules_dir},dst=/srv/rules,readonly" in line
    assert "BOTRBAC_RULES=/srv/rules/r.txt" in line
    assert line[line.index("--network") + 1] == "none"
    assert line[-3:] == ["botrbac-vm", "git", "status"]


def test_vm_run_refuses_rules_inside_the_shared_folder(tmp_path, capsys):
    (tmp_path / "r.txt").write_text(RULES)
    code = main(
        ["vm", "run", "--dry-run", "--folder", str(tmp_path), "--rules", str(tmp_path / "r.txt")]
    )
    assert code == 2
    assert "outside the shared folder" in capsys.readouterr().err


def test_vm_fs_without_its_package_says_what_is_missing(tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "mfusepy", None)  # as if the `vm` extra is not installed
    for name in ("root", "mnt"):
        (tmp_path / name).mkdir()
    (tmp_path / "r.txt").write_text("fs/read:**\n")
    argv = ["vm", "fs", "--root", str(tmp_path / "root"), "--mountpoint", str(tmp_path / "mnt")]
    assert main([*argv, "--rules", str(tmp_path / "r.txt")]) == 1
    err = capsys.readouterr().err
    assert "needs the `vm` extra" in err and "mfusepy" in err


def test_vm_run_refuses_bad_rules(tmp_path, capsys):
    (tmp_path / "r.txt").write_text("fs/read:/etc/**")
    folder = tmp_path / "p"
    folder.mkdir()
    code = main(
        ["vm", "run", "--dry-run", "--folder", str(folder), "--rules", str(tmp_path / "r.txt")]
    )
    assert code == 2


# -- review fixes ----------------------------------------------------------------------------


def test_misspelled_rules_are_errors_not_silence():
    for line in ["FS/deny:**/.env", "fs:deny:**/.env", "fs\\deny:**/.env", "Fs/read:**"]:
        with pytest.raises(RuleError):
            FileRules.parse(["claude-code/Read", line])  # even in a role's list
    with pytest.raises(RuleError):
        rules("fs/read:**\nread:src/**")  # a rules file holds only file rules
    assert len(FileRules.parse(["github/get_*", "cmd/git", "fs/read:**"]).rules) == 1


def secret_tree(tmp_path: Path) -> Path:
    if sys.platform != "linux":
        pytest.skip("the sandbox filesystem is Linux")
    root = tmp_path / "raw"
    (root / "src" / "real").mkdir(parents=True)
    (root / "src" / "real" / "secret.txt").write_text("fine\n")
    (root / "secret.txt").write_text("SECRET\n")  # outside src/, so hidden
    return root


def test_symlinked_folder_is_never_followed(tmp_path, audit_file):
    root = secret_tree(tmp_path)
    (root / "src" / "d").symlink_to("..")
    ops = PolicyOps(root, lambda: rules("fs/write:src/**"), Audit(audit_file))
    # The kernel sends `src/d/secret.txt` only if `d` was a folder when it looked; the agent can
    # swap it for a symlink right after. Whatever happens, `../secret.txt` is never reached.
    assert errno_of(ops.open, "/src/d/secret.txt", os.O_RDONLY) == errno.EACCES
    for op, args in [
        (ops.getattr, ("/src/d/secret.txt",)),
        (ops.unlink, ("/src/d/secret.txt",)),
        (ops.truncate, ("/src/d/secret.txt", 0)),
        (ops.chmod, ("/src/d/secret.txt", 0o777)),
        (ops.rename, ("/src/d/secret.txt", "/src/stolen.txt")),
        (ops.readdir, ("/src/d",)),
    ]:
        with pytest.raises(OSError):
            op(*args)
    assert (root / "secret.txt").read_text() == "SECRET\n"
    assert not (root / "src" / "stolen.txt").exists()
    assert any("symlink" in r.get("reason", "") for r in audit_rows(audit_file))


def test_swapping_a_folder_for_a_symlink_mid_check_never_leaks(tmp_path, audit_file):
    root = secret_tree(tmp_path)
    ops = PolicyOps(root, lambda: rules("fs/write:src/**"), Audit(audit_file))
    src = root / "src"
    stop = threading.Event()

    def swapper() -> None:
        while not stop.is_set():
            os.rename(src / "real", src / "parked")
            (src / "real").symlink_to("..")
            (src / "real").unlink()
            os.rename(src / "parked", src / "real")

    thread = threading.Thread(target=swapper)
    thread.start()
    got: set[bytes] = set()
    try:
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            with contextlib.suppress(OSError):
                got.add(read_all(ops, "/src/real/secret.txt"))
    finally:
        stop.set()
        thread.join()
    assert b"SECRET\n" not in got


def test_symlinks_the_agent_makes_stay_inside_and_off_hidden_paths(ops, tree):
    ops.symlink("/src/ok", "app.py")
    ops.symlink("/src/up", "../README.md")
    for target in ["/etc/passwd", "../../outside", "../.env", ".env", "x/../../..", "../secrets"]:
        assert errno_of(ops.symlink, "/src/bad", target) == errno.EPERM, target
    assert os.readlink(tree / "src" / "ok") == "app.py"
    assert not (tree / "src" / "bad").exists()


def test_no_setuid_bits_from_the_agent(ops, tree):
    fh = ops.create("/src/tool", 0o4755)
    ops.release("/src/tool", fh)
    assert stat.S_IMODE((tree / "src" / "tool").stat().st_mode) == 0o755
    ops.chmod("/src/tool", 0o6777)
    assert stat.S_IMODE((tree / "src" / "tool").stat().st_mode) == 0o777
    ops.mkdir("/src/dir", 0o3777)
    assert stat.S_IMODE((tree / "src" / "dir").stat().st_mode) & 0o6000 == 0


def test_narrowed_rules_apply_to_files_already_open(tree, audit_file):
    current = [rules()]
    ops = PolicyOps(tree, lambda: current[0], Audit(audit_file))
    reader = ops.open("/README.md", os.O_RDONLY)
    writer = ops.open("/src/app.py", os.O_RDWR)
    ops.rename("/src/app.py", "/src/main.py")  # the open file follows its new name
    current[0] = rules("fs/read:src/main.py")
    assert errno_of(ops.read, "/README.md", 10, 0, reader) == errno.EACCES
    assert errno_of(ops.write, "/src/main.py", b"x", 0, writer) == errno.EACCES
    assert ops.read("/src/main.py", 5, 0, writer) == b"print"
    ops.release("/README.md", reader)
    ops.release("/src/main.py", writer)


def test_reads_and_writes_on_unknown_handles_are_refused(ops, tree):
    stray = os.open(tree / "README.md", os.O_RDWR)  # not opened through the filesystem
    try:
        assert errno_of(ops.read, "/README.md", 10, 0, stray) == errno.EBADF
        assert errno_of(ops.write, "/README.md", b"x", 0, stray) == errno.EBADF
    finally:
        os.close(stray)
    assert (tree / "README.md").read_text() == "readme\n"


def test_audit_is_rate_limited_and_capped(tmp_path):
    now = [0.0]
    path = tmp_path / "a.jsonl"
    audit = Audit(path, rows_per_second=10, burst=5, max_bytes=10_000, clock=lambda: now[0])
    for i in range(50):
        audit.write("lookup", f"x{i}", "deny")
    assert len(audit_rows(path)) == 5
    now[0] += 1.0
    audit.write("lookup", "later", "deny")
    rows = audit_rows(path)
    assert rows[5] == {**rows[5], "op": "suppressed", "count": 45}
    assert rows[6]["path"] == "later"
    for i in range(1000):
        now[0] += 1.0
        audit.write("lookup", f"y{i}", "deny")
    assert path.stat().st_size <= 10_200
    assert audit_rows(path)[-1]["op"] == "audit-full"


def test_a_failing_audit_never_breaks_file_operations(tree, tmp_path, capsys):
    ops = PolicyOps(tree, lambda: rules(), Audit(tmp_path / "missing-folder" / "a.jsonl"))
    assert read_all(ops, "/README.md") == b"readme\n"
    assert errno_of(ops.open, "/.env", os.O_RDONLY) == errno.ENOENT
    assert "audit stopped" in capsys.readouterr().err


@pytest.mark.parametrize("machine", ["x86_64", "aarch64"])
def test_seccomp_program_shape(machine):
    insns = confine.program(machine)
    assert insns[-3:] == [
        (0x06, 0, 0, 0x7FFF0000),
        (0x06, 0, 0, 0x00050000 | errno.EPERM),
        (0x06, 0, 0, 0x00050000 | errno.ENOSYS),
    ]
    for i, (code, jt, jf, _) in enumerate(insns):
        if code != 0x06:  # every jump lands on an instruction
            assert i + 1 + jt < len(insns) and i + 1 + jf < len(insns)
    with pytest.raises(confine.Unsupported):
        confine.program("riscv64")


@pytest.mark.skipif(
    sys.platform != "linux" or platform.machine() not in confine.ARCHES,
    reason="the seccomp filter is for Linux on x86_64 and arm64",
)
def test_seccomp_filter_blocks_namespaces_and_mounts_only():
    child = """
import ctypes, os, subprocess, sys, threading
from botrbac_cli.sandbox import confine
confine.apply()
libc = ctypes.CDLL(None, use_errno=True)
def call(fn, *args):
    rc = fn(*args)
    return 0 if rc == 0 else ctypes.get_errno()
print("unshare", call(libc.unshare, 0x10000000))
print("mount", call(libc.mount, b"x", b"/tmp", b"tmpfs", 0, None))
t = threading.Thread(target=lambda: None); t.start(); t.join()
print("thread ok")
print("child", subprocess.run([sys.executable, "-c", "print(1)"], capture_output=True).stdout)
"""
    out = subprocess.run(  # noqa: S603 - our own interpreter and code
        [sys.executable, "-c", child], capture_output=True, text=True, check=True
    ).stdout
    assert f"unshare {errno.EPERM}" in out
    assert f"mount {errno.EPERM}" in out
    assert "thread ok" in out
    assert "child b'1\\n'" in out


def test_bind_mount_quotes_awkward_folder_names():
    assert bind(Path("/a/b:c"), "/srv/raw") == ["--mount", "type=bind,src=/a/b:c,dst=/srv/raw"]
    assert bind(Path("/a/b,c"), "/srv/raw", read_only=True) == [
        "--mount", 'type=bind,"src=/a/b,c",dst=/srv/raw,readonly'
    ]  # fmt: skip


def test_vm_run_refuses_audit_inside_the_shared_folder(tmp_path, capsys):
    folder = tmp_path / "p"
    folder.mkdir()
    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "r.txt").write_text(RULES)
    code = main(
        ["vm", "run", "--dry-run", "--folder", str(folder),
         "--rules", str(tmp_path / "r" / "r.txt"), "--audit-dir", str(folder / "audit")]
    )  # fmt: skip
    assert code == 2
    assert "audit folder" in capsys.readouterr().err


# -- second review -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", [".env.", ".env ", "ENV~1", "secret~12.txt", ".env:$DATA", "dir./x", "a b./c"]
)
def test_windows_aliases_are_hidden(name):
    r = rules("fs/write:**\nfs/deny:**/.env")
    assert r.access(name) is Access.NONE
    assert not r.visible(name)
    assert "Windows" in r.explain(name)


@pytest.mark.parametrize("name", ["notes.txt", "a.b.c", "~backup", "file~", "x~y", ".", "my file"])
def test_ordinary_names_are_not_windows_aliases(name):
    assert rules("fs/read:**").access(name) is Access.READ


def test_only_regular_files_are_opened(ops, tree):
    os.mkfifo(tree / "src" / "pipe")
    started = time.monotonic()
    assert errno_of(ops.open, "/src/pipe", os.O_RDONLY) == errno.EACCES
    assert time.monotonic() - started < 2  # did not wait for a writer
    try:  # a device node, like /dev/null (needs root, as the sandbox's filesystem runs)
        os.mknod(tree / "src" / "null", stat.S_IFCHR | 0o666, os.makedev(1, 3))
    except PermissionError:
        pass
    else:
        assert errno_of(ops.open, "/src/null", os.O_WRONLY) == errno.EACCES
    fh = ops.open("/src/app.py", os.O_RDONLY)
    assert not fcntl.fcntl(fh, fcntl.F_GETFL) & os.O_NONBLOCK
    ops.release("/src/app.py", fh)


def test_truncate_through_a_handle_rechecks_and_utimens_is_audited(tree, audit_file):
    ops = PolicyOps(tree, lambda: rules(), Audit(audit_file))
    fh = ops.open("/src/app.py", os.O_RDWR)
    ops.utimens("/src/app.py", (1, 1))
    assert any(r["op"] == "utimens" for r in audit_rows(audit_file))
    # The handle's own path is checked too, not only the path the kernel sends: here the
    # handle stands for a read-only file (as after a rename on the host the agent cannot see).
    ops._open[fh] = ("README.md", Access.WRITE)
    assert errno_of(ops.truncate, "/src/app.py", 0, fh) == errno.EACCES
    ops.release("/src/app.py", fh)


def test_a_symlink_that_moves_is_checked_again_where_it_lands(ops, tree):
    """Audit 2026-12-11: a link's target was checked only when it was made. Made deep, with a
    `../..` target that lands inside, then moved up, it pointed outside the folder (or at a
    hidden path) on the person's own disk."""
    for d in ("/src/a", "/src/a/b", "/src/a/b/c", "/src/m", "/src/m/n", "/src/m/n/o"):
        ops.mkdir(d, 0o755)
    ops.symlink("/src/a/b/c/rc", "../../../../README.md")  # lands at README.md: fine
    # moved to src/, `../../../../README.md` leaves the shared folder
    assert errno_of(ops.rename, "/src/a/b/c/rc", "/src/rc") == errno.EPERM
    assert errno_of(ops.rename, "/src/a/b/c/rc", "/src/a/rc") == errno.EPERM
    ops.rename("/src/a/b/c/rc", "/src/a/b/c/rc2")  # same folder: lands where it did
    assert os.readlink(tree / "src" / "a" / "b" / "c" / "rc2") == "../../../../README.md"

    # a folder move carries the links inside it
    ops.symlink("/src/m/n/o/l", "../../../../README.md")
    assert errno_of(ops.rename, "/src/m/n", "/src/n") == errno.EPERM
    assert os.path.islink(tree / "src" / "m" / "n" / "o" / "l")
    ops.unlink("/src/m/n/o/l")
    ops.rename("/src/m/n", "/src/n")  # nothing left to point anywhere
    assert not (tree / "rc").exists()


def test_a_moved_symlink_may_not_land_on_a_hidden_path(ops, tree):
    for d in ("/src/x", "/src/x/y", "/src/x/y/z"):
        ops.mkdir(d, 0o755)
    assert errno_of(ops.symlink, "/src/x/l", "../../secrets/notes.txt") == errno.EPERM
    ops.symlink("/src/x/y/z/l", "../../../secrets/notes.txt")  # lands at src/secrets/notes.txt
    # moved up a level it would name secrets/notes.txt, which fs/deny hides
    assert errno_of(ops.rename, "/src/x/y/z/l", "/src/x/y/l") == errno.EPERM
    assert errno_of(ops.rename, "/src/x/y", "/src/y") == errno.EPERM


def test_a_moved_absolute_symlink_of_the_persons_own_is_left_alone(ops, tree):
    """The agent cannot make one; the person's own (a virtualenv's python) points at the same
    place wherever it goes, so moving its folder still works."""
    (tree / "src" / "venv").mkdir()
    (tree / "src" / "venv" / "python").symlink_to("/usr/bin/python3")
    ops.rename("/src/venv", "/src/venv2")
    assert os.readlink(tree / "src" / "venv2" / "python") == "/usr/bin/python3"

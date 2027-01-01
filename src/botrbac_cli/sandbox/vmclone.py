"""Clone mode for `botrbac vm run --clone`: the agent works on a copy; the person reviews a patch.

    host folder ──read-only bind──► /srv/raw
                                       │  clone-prepare (root): copies what the rules show
                                   /srv/work ──► botrbac vm fs ──► /work (the agent)
                                       │  clone-finish (root), after the agent and the fs end
    host output folder ◄──bind── /srv/clone-out: changes.patch, files.txt, commits.bundle

Root takes a snapshot of the copy before the agent starts, in a git folder of its own
(/srv/clone/base.git, never the copy's own `.git`, which the agent can change). At the end the
same git folder snapshots the copy again and writes the difference as a binary git patch. The
copy's `.git` is never part of the patch (git leaves `.git` out of a tree), so the agent's
commits come back only as file changes, or, as the agent itself, as a git bundle of the new
commits (`clone-bundle`).

On the host, `botrbac vm apply` checks a patch (no path outside the folder, nothing in `.git`,
no symlinks, and with `--rules` only paths the rules let the agent write), shows it, and
applies it after confirmation.

Pure Python plus the `git` program; no FUSE, so the tests run it on temporary folders.
"""

import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .fsrules import Access, FileRules, _fold, split, windows_alias

PATCH = "changes.patch"
FILES = "files.txt"
BUNDLE = "commits.bundle"
SKIPPED = "not-in-patch.txt"
BASE_TREE = "base-tree"
BASE_REFS = "base-refs"
GIT_DIR = "base.git"

# Root's git must not run anything the agent wrote, nor turn file contents into something else:
# no system or user config, and the worktree's .gitattributes overridden (below).
_SAFE_CONFIG = [
    "core.fsmonitor=false",
    "core.hooksPath=/dev/null",
    "core.autocrlf=false",
    "core.safecrlf=false",
    "core.fileMode=true",
    "core.symlinks=true",
    "core.untrackedCache=false",
    "core.quotePath=false",
    "safe.directory=*",
    "diff.noprefix=false",
    "diff.mnemonicPrefix=false",
    "diff.external=",
]
# $GIT_DIR/info/attributes beats any .gitattributes in the copy: no filters, no line-ending
# conversion, no diff drivers, so the snapshot holds the bytes on disk.
_NEUTRAL_ATTRIBUTES = "* !text !eol !filter !ident !diff !merge !working-tree-encoding\n"


def git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_ATTR_NOSYSTEM="1",
        # A partial clone would fetch a missing object, over whatever its config says.
        GIT_NO_LAZY_FETCH="1",
        GIT_ALLOW_PROTOCOL="file",
        LC_ALL="C",
    )
    return env


def git(
    *args: str, git_dir: Path | None = None, work: Path | None = None, **kw: Any
) -> "subprocess.CompletedProcess[bytes]":
    cmd = ["git"]
    for item in _SAFE_CONFIG:
        cmd += ["-c", item]
    if git_dir is not None:
        cmd.append(f"--git-dir={git_dir}")
    if work is not None:
        cmd.append(f"--work-tree={work}")
    kw.setdefault("capture_output", True)
    kw.setdefault("check", True)
    return subprocess.run([*cmd, *args], env=git_env(), **kw)  # noqa: S603, PLW1510 - our own arguments


# -- copy ------------------------------------------------------------------------------------


@dataclass
class CopyStats:
    files: int = 0
    bytes: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)


def copy_tree(src: Path, dst: Path, rules: FileRules) -> CopyStats:
    """Copy what the rules let the agent see from `src` into the new folder `dst`.

    Hidden paths (fs/deny, or no rule) are not copied at all: the filesystem would hide them
    anyway, but a file that is not there cannot leak through a bug in it, nor end up in the
    snapshot or the patch. Symlinks are copied as links, never followed; FIFOs, sockets and
    devices are left out; setuid and setgid bits are dropped. Files keep their mode and times.
    """
    stats = CopyStats()
    dst.mkdir(mode=0o700)
    dirs: list[tuple[Path, os.stat_result]] = [(dst, src.stat())]

    def walk(rel: tuple[str, ...]) -> None:
        here = src.joinpath(*rel)
        target_dir = dst.joinpath(*rel)
        try:
            with os.scandir(here) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            stats.errors.append(f"{'/'.join(rel) or '.'}: {exc.strerror}")
            return
        for entry in entries:
            parts = (*rel, entry.name)
            target = target_dir / entry.name
            try:
                st = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(st.st_mode):
                    if not rules.visible(parts):
                        stats.skipped += 1
                        continue
                    target.mkdir(mode=0o700)
                    dirs.append((target, st))
                    walk(parts)
                elif rules.access(parts) is Access.NONE:
                    stats.skipped += 1
                elif stat.S_ISLNK(st.st_mode):
                    os.symlink(os.readlink(entry.path), target)
                elif stat.S_ISREG(st.st_mode):
                    _copy_file(entry.path, target, st)
                    stats.files += 1
                    stats.bytes += st.st_size
                else:
                    stats.skipped += 1
            except OSError as exc:
                stats.errors.append(f"{'/'.join(parts)}: {exc.strerror}")

    walk(())
    for path, st in reversed(dirs):  # after their contents, so the times stay
        os.chmod(path, stat.S_IMODE(st.st_mode) & 0o1777 | 0o700)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    return stats


def _copy_file(source: str, target: Path, st: os.stat_result) -> None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd_in = os.open(source, flags)
    try:
        fd_out = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with open(fd_in, "rb", closefd=False) as fin, open(fd_out, "wb", closefd=False) as fout:
                shutil.copyfileobj(fin, fout, 1 << 20)
            os.fchmod(fd_out, stat.S_IMODE(st.st_mode) & 0o1777)
            os.utime(fd_out, ns=(st.st_atime_ns, st.st_mtime_ns))
        finally:
            os.close(fd_out)
    finally:
        os.close(fd_in)


# -- snapshots -------------------------------------------------------------------------------


def init_snapshots(state_dir: Path, object_format: str = "sha1") -> Path:
    git_dir = state_dir / GIT_DIR
    git("init", "-q", "--bare", f"--object-format={object_format}", str(git_dir))
    # Snapshots live only as long as the sandbox: store, do not compress (several times faster
    # on a large folder).
    git("config", "core.looseCompression", "0", git_dir=git_dir)
    (git_dir / "info").mkdir(exist_ok=True)
    (git_dir / "info" / "attributes").write_text(_NEUTRAL_ATTRIBUTES, encoding="utf-8")
    (git_dir / "info" / "exclude").write_text("", encoding="utf-8")
    return git_dir


def snapshot(git_dir: Path, work: Path) -> tuple[str, list[str]]:
    """Record every file in `work` (ignored ones too, `.git` never); the tree id, and the
    paths git could not take (such as `.GIT/x`, which git refuses as a name)."""
    added = git("add", "-A", "-f", "--ignore-errors", git_dir=git_dir, work=work, check=False)
    problems = [
        line[len("error: ") :]
        for line in added.stderr.decode(errors="replace").splitlines()
        if line.startswith("error: ") and "unable to add" not in line
    ]
    if added.returncode not in (0, 1):
        raise RuntimeError(added.stderr.decode(errors="replace").strip() or "git add failed")
    tree = git("write-tree", git_dir=git_dir, work=work).stdout.decode().strip()
    return tree, problems


def prepare(src: Path, work: Path, state_dir: Path, rules: FileRules) -> CopyStats:
    """Copy the folder for the agent, then snapshot the copy before the agent starts."""
    stats = copy_tree(src, work, rules)
    state_dir.mkdir(mode=0o700, exist_ok=True)
    git_dir = init_snapshots(state_dir)
    tree, problems = snapshot(git_dir, work)
    (state_dir / BASE_TREE).write_text(tree + "\n", encoding="utf-8")
    (state_dir / BASE_REFS).write_text("\n".join(base_refs(work)) + "\n", encoding="utf-8")
    stats.errors += problems
    return stats


def base_refs(work: Path) -> list[str]:
    """The commits the copy's own repository starts with (the person's repository, before the
    agent ran): a bundle of the agent's commits leaves them out."""
    dot_git = work / ".git"
    if not dot_git.is_dir() or dot_git.is_symlink():
        return []
    done = git(
        "for-each-ref", "--format=%(objectname)", git_dir=dot_git, check=False
    )  # reads refs only: runs no hook, filter or helper
    if done.returncode != 0:
        return []
    return sorted(set(done.stdout.decode().split()))


@dataclass
class Result:
    files: list[tuple[str, str]]  # (status letter, path)
    patch: Path


def finish(work: Path, state_dir: Path, out: Path, owner: tuple[int, int] | None = None) -> Result:
    """Snapshot the copy again and write what changed since the start to `out`."""
    git_dir = state_dir / GIT_DIR
    base = (state_dir / BASE_TREE).read_text(encoding="utf-8").strip()
    tree, problems = snapshot(git_dir, work)
    diff_args = ["--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", base, tree]
    patch_bytes = git(
        "diff", "--binary", "--src-prefix=a/", "--dst-prefix=b/", *diff_args, git_dir=git_dir
    ).stdout
    raw = git("diff", "--name-status", "-z", *diff_args, git_dir=git_dir).stdout.decode(
        errors="surrogateescape"
    )
    fields = raw.split("\0")
    files = [(fields[i], fields[i + 1]) for i in range(0, len(fields) - 1, 2)]
    out.mkdir(parents=True, exist_ok=True)
    patch = out / PATCH
    patch.write_bytes(patch_bytes)
    written = [patch, out / FILES]
    (out / FILES).write_text(
        "".join(f"{code}\t{path}\n" for code, path in files),
        encoding="utf-8",
        errors="surrogateescape",
    )
    if problems:
        (out / SKIPPED).write_text("".join(p + "\n" for p in problems), encoding="utf-8")
        written.append(out / SKIPPED)
    if owner is not None:
        for path in written:
            os.chown(path, *owner)
    return Result(files, patch)


def bundle_command(agent: tuple[int, int], refs: list[str], output: str = "-") -> list[str]:
    """Run as the agent (same confinement), in /work: a bundle of the commits the agent made.

    The copy's `.git` is the agent's to change, so it is read with the agent's rights, not
    root's: whatever its config makes git run, the agent could already run."""
    uid, gid = agent
    return [
        "botrbac", "vm", "confine", "--",
        "setpriv", f"--reuid={uid}", f"--regid={gid}", "--init-groups",
        "--inh-caps=-all", "--bounding-set=-all", "--no-new-privs", "--",
        "git", "-c", "safe.directory=*", "bundle", "create", "-q", output,
        "--branches", "--tags", "--not", *refs,
    ]  # fmt: skip


def write_bundle(
    agent: tuple[int, int], state_dir: Path, work: Path, out: Path, owner: tuple[int, int] | None
) -> bool:
    refs_file = state_dir / BASE_REFS
    refs = refs_file.read_text(encoding="utf-8").split() if refs_file.exists() else []
    if not refs or not (work / ".git").exists():
        return False
    out.mkdir(parents=True, exist_ok=True)
    target = out / BUNDLE
    with open(target, "wb") as handle:
        env = {"HOME": "/home/agent", "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        done = subprocess.run(  # noqa: S603 - our own argument list
            bundle_command(agent, refs),
            cwd=work,
            stdout=handle,
            stderr=subprocess.PIPE,
            env=env,
            check=False,
        )
    if done.returncode != 0 or target.stat().st_size == 0:
        target.unlink()  # no new commits ("refusing to create empty bundle"), or no repository
        return False
    if owner is not None:
        os.chown(target, *owner)
    return True


# -- apply on the host -----------------------------------------------------------------------


_SYMLINK_HEADER = re.compile(
    rb"^(?:new file mode|new mode|index [0-9a-f]+\.\.[0-9a-f]+) 120000\b", re.MULTILINE
)


def _isolated(
    folder: Path, *args: str, stdin: bytes | None = None, check: bool = False
) -> "subprocess.CompletedProcess[bytes]":
    """git apply on `folder` as a plain folder: its own repository (if any), config and
    subfolder position play no part, so patch paths are always relative to `folder`."""
    with tempfile.TemporaryDirectory(prefix="botrbac-apply-") as tmp:
        # Neutral attributes here too: the folder's .gitattributes must not turn the patch's
        # bytes into something else (line endings) on the way in.
        git_dir = init_snapshots(Path(tmp))
        return git(
            "apply", *args, git_dir=git_dir, work=folder, cwd=folder, input=stdin, check=check
        )


def patch_paths(patch: bytes, folder: Path) -> list[str]:
    """Every path the patch touches, as git apply itself reads them."""
    done = _isolated(folder, "--numstat", "-z", "-", stdin=patch)
    if done.returncode != 0:
        raise ValueError(done.stderr.decode(errors="replace").strip() or "not a patch")
    out: list[str] = []
    fields = done.stdout.decode(errors="surrogateescape").split("\0")
    i = 0
    while i < len(fields) and fields[i]:
        _added, _deleted, path = fields[i].split("\t", 2)
        if path:
            out.append(path)
            i += 1
        else:  # a rename or copy: "A\tD\t\0old\0new\0"
            out += [fields[i + 1], fields[i + 2]]
            i += 3
    return out


def protected(path: str) -> str | None:
    """Why a patch may not touch `path`, if it may not."""
    if path.startswith("/") or "\\" in path:
        return "outside the folder"
    parts = path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return "outside the folder"
    for part in parts:
        if _fold(part).rstrip(". ") == ".git":
            return "inside .git (hooks and config there run code)"
        if windows_alias(part):
            return "a name a Windows disk can read as another file"
    return None


def check(
    patch: bytes, folder: Path, rules: FileRules | None = None
) -> tuple[list[str], list[str]]:
    """(paths, problems). No problems means `git apply --check` passed too."""
    try:
        paths = patch_paths(patch, folder)
    except ValueError as exc:
        return [], [f"cannot read the patch: {exc}"]
    problems = []
    for path in paths:
        why = protected(path)
        if why is None and rules is not None and rules.access(split(path)) is not Access.WRITE:
            why = "the rules do not let the agent change it"
        if why:
            problems.append(f"{path}: {why}")
    if _SYMLINK_HEADER.search(patch):
        problems.append("the patch creates or changes a symlink; apply it by hand if you mean to")
    if not paths:
        problems.append("the patch changes nothing")
    if not problems:
        done = _isolated(folder, "--check", "-", stdin=patch)
        if done.returncode != 0:
            problems.append(
                done.stderr.decode(errors="replace").strip() or "git apply --check failed"
            )
    return paths, problems


_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\x80-\x9f]")


def printable(text: str) -> str:
    """Shown on a terminal: the agent wrote this, so no escape sequences get through."""
    return _CONTROL.sub(lambda m: f"\\x{ord(m.group()):02x}", text)


def apply(patch_file: Path, folder: Path, *, yes: bool, rules: FileRules | None) -> int:
    try:
        patch = patch_file.read_bytes()
    except OSError as exc:
        print(f"Cannot read {patch_file}: {exc.strerror}", file=sys.stderr)
        return 2
    paths, problems = check(patch, folder, rules)
    if problems:
        print(f"Not applying {patch_file}:", file=sys.stderr)
        for line in problems:
            print(f"  {printable(line)}", file=sys.stderr)
        return 1
    stat_text = _isolated(folder, "--stat", "--summary", "-", stdin=patch, check=True).stdout
    print(printable(patch.decode("utf-8", errors="replace")))
    print(printable(stat_text.decode("utf-8", errors="replace")))
    if not yes:
        if not sys.stdin.isatty():
            print("Not applied: add --yes to apply without asking.", file=sys.stderr)
            return 1
        answer = input(f"Apply these changes to {len(paths)} files in {folder}? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("Not applied.", file=sys.stderr)
            return 1
    done = _isolated(folder, "-", stdin=patch)
    if done.returncode != 0:
        print(done.stderr.decode(errors="replace").strip(), file=sys.stderr)
        return 1
    print(f"Applied to {folder}.")
    return 0

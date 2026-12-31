"""The git side of a handoff. Nothing of the repository's own ever runs here.

`Scratch` is an empty git folder of our own that borrows the repository's objects and nothing
else: no config, so no hook, filter, alias, diff driver or `core.fsmonitor`, and attributes that
say "as it is on disk". In it whole states of the project are put together and compared, as git
trees. A patch is judged by what git makes of it, not only by what its headers say, and the
person's folder is only read until `put_in_place`.

- `now(paths)`    the state of the person's folder: tracked files, and the untracked ones named
- `tree_of(…)`    the state a bundle describes; refused when it is not the one it says
- `add_worktree`  that state in a new folder on a new branch
- `put_in_place`  the files that came back, written to the person's folder: all of them, or none

The repository itself is asked only where its folders and commits are, and to add or remove a
worktree, with hooks and the person's own git config switched off (`vmclone.git`).
"""

import contextlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import coverage, state
from ..sandbox import vmclone
from .bundle import FILE_MODES, BadBundle, Bundle, Untracked
from .paths import through_link

_COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_DIFF = ("--binary", "--full-index", "--no-renames", "--no-ext-diff", "--no-textconv",
         "--no-color", "--src-prefix=a/", "--dst-prefix=b/")  # fmt: skip
LINK, SUBMODULE = "120000", "160000"


class GitError(Exception):
    """Something git could not do here; the text is safe to print."""


class MissingBase(GitError):
    """The commit a handoff starts from is not in this repository."""

    def __init__(self, commit: str):
        super().__init__(f"this copy of the project does not have commit {commit[:12]}")
        self.commit = commit


class Changed(GitError):
    """The folder is no longer as it was handed over. `files`: what differs; `came`: those of
    them that also came back, so that committing them does not help."""

    def __init__(self, files: Iterable[str], came: Collection[str]):
        self.files = sorted(files)
        self.came = [name for name in self.files if name in came]
        super().__init__("this folder changed since you handed it over")


def _said(done: "subprocess.CompletedProcess[bytes]") -> str:
    lines = done.stderr.decode(errors="replace").strip().splitlines()
    text = lines[0].removeprefix("fatal: ").removeprefix("error: ") if lines else "git failed"
    return "".join(ch if ch.isprintable() else "?" for ch in text)[:300]


# ---- the person's repository -------------------------------------------------------------


@dataclass(frozen=True)
class Repo:
    """A working folder of a repository: its top, and where git keeps its things."""

    top: Path
    git_dir: Path
    common: Path
    format: str

    @classmethod
    def at(cls, folder: Path) -> "Repo":
        def ask(*args: str) -> str:
            done = vmclone.git("-C", str(folder), "rev-parse", *args, check=False)
            if done.returncode != 0:
                raise GitError(f"{folder} is not in a git project with files")
            return done.stdout.decode("utf-8", "surrogateescape").removesuffix("\n")

        top = Path(ask("--show-toplevel"))
        common = Path(ask("--git-common-dir"))
        return cls(
            top,
            Path(ask("--absolute-git-dir")),
            (common if common.is_absolute() else folder / common).resolve(),
            ask("--show-object-format"),
        )

    def git(self, *args: str, check: bool = True) -> str:
        done = vmclone.git("-C", str(self.top), *args, check=False)
        if check and done.returncode != 0:
            raise GitError(_said(done))
        return done.stdout.decode("utf-8", "surrogateescape").strip()

    def commit(self, name: str) -> str:
        found = self.git(
            "rev-parse", "--verify", "-q", "--end-of-options", f"{name}^{{commit}}", check=False
        )
        if not _COMMIT.match(found):
            raise GitError(
                "this project has no commit yet: make one first"
                if name == "HEAD"
                else "no such commit here"
            )
        return found

    def branch(self) -> str:
        return self.git("symbolic-ref", "-q", "--short", "HEAD", check=False)

    def base(self) -> tuple[str, int]:
        """The newest commit of this branch that some remote has too, so that the other side
        can get it, and how many commits here come after it. Without a remote: HEAD."""
        head = self.commit("HEAD")
        if not self.git("for-each-ref", "--count=1", "--format=%(objectname)", "refs/remotes"):
            return head, 0
        ours = set(self.git("rev-list", "HEAD", "--not", "--remotes").split())
        if not ours:
            return head, 0
        for commit in self.git("rev-list", "--first-parent", "HEAD").split():
            if commit not in ours:
                return commit, len(ours)
        return head, 0

    def contains(self, commit: str) -> bool:
        """Is `commit` part of what is checked out here?"""
        done = vmclone.git(
            "-C", str(self.top), "merge-base", "--is-ancestor", commit, "HEAD", check=False
        )
        return done.returncode == 0

    def ignore_files(self) -> list[Path]:
        """The person's ignore lists beside `.gitignore`: so what they ignore stays out."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        done = subprocess.run(  # noqa: S603 - reads one setting; runs nothing
            ["git", "-C", str(self.top), "config", "--path", "--get", "core.excludesFile"],  # noqa: S607
            env=env, capture_output=True, check=False,
        )  # fmt: skip
        named = done.stdout.decode("utf-8", "surrogateescape").strip()
        config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        every = [self.common / "info" / "exclude", Path(named) if named else config / "git/ignore"]
        return [f for f in every if f.is_file()]


# ---- a git folder of our own -------------------------------------------------------------


class Scratch:
    """Use as a context manager: the folder is gone afterwards, whatever happened."""

    def __init__(self, repo: Repo, limit: float | None = None):
        """`limit`: the seconds each step of git may take, on a folder someone else fills."""
        self.repo, self.limit = repo, limit
        self._tmp = tempfile.TemporaryDirectory(prefix="botrbac-handoff-")
        try:
            self.path = Path(self._tmp.name)
            self.dir = vmclone.init_snapshots(self.path, repo.format)
            borrowed = self.dir / "objects" / "info" / "alternates"
            coverage.write_atomic(borrowed, f"{repo.common / 'objects'}\n")
        except UnicodeEncodeError:
            self._tmp.cleanup()
            raise GitError("the way to this project has a name that is not text") from None
        except BaseException:
            self._tmp.cleanup()
            raise

    def __enter__(self) -> "Scratch":
        return self

    def __exit__(self, *_exc: object) -> None:
        self._tmp.cleanup()

    def git(self, *args: str, stdin: bytes | None = None, work: Path | None = None) -> bytes:
        try:
            done = vmclone.git(*args, git_dir=self.dir, work=work, cwd=work, input=stdin,
                               check=False, timeout=self.limit)  # fmt: skip
        except subprocess.TimeoutExpired:
            raise GitError("reading the folder takes too long") from None
        if done.returncode != 0:
            raise GitError(_said(done))
        return bytes(done.stdout)

    # -- trees --

    def has(self, commit: str) -> bool:
        # The name came with the bundle, and git reads much more than ids.
        if not _COMMIT.match(commit):
            return False
        try:
            self.git("cat-file", "-e", f"{commit}^{{commit}}")
        except GitError:
            return False
        return True

    def read(self, tree: str) -> None:
        """Make `tree` the state in hand."""
        self.git("read-tree", tree)

    def write(self) -> str:
        """The id of the state in hand."""
        return self.git("write-tree").decode().strip()

    def tree_of(self, bundle: Bundle, sent: Bundle | None = None) -> str:
        """The state `bundle` describes: on its base, or on what was `sent` for one that came
        back. BadBundle when it does not fit, or git makes anything else of it than it says."""
        if sent is None:
            if not self.has(bundle.base):
                raise MissingBase(bundle.base)
            start = bundle.base
        else:
            if bundle.base != sent.base or bundle.over != sent.tree:
                raise BadBundle("it was not made from what was handed over")
            start = self.tree_of(sent)
        self.read(start)
        if bundle.patch:
            try:
                self.git("apply", "--cached", "--whitespace=nowarn", "-", stdin=bundle.patch)
            except GitError as exc:
                raise BadBundle(f"the patch does not fit: {exc}") from None
        for new in bundle.untracked:
            try:
                there = self.git("ls-files", "-z", "--", f":(literal){new.path}")
                if there:
                    raise BadBundle(f"{new.path}: said to be new, but it is there already")
                self.put(new)
            except GitError as exc:
                raise BadBundle(f"{new.path}: {exc}") from None
        tree = self.write()
        named = {change.path for change in bundle.changes()}
        for path, (mode, _blob) in self.changes(start, tree).items():
            if path not in named or mode not in (*FILE_MODES, "000000"):
                raise BadBundle(f"{path}: git reads the patch in another way than botrbac")
        if tree != bundle.tree:
            raise BadBundle("what it makes is not what it says it makes")
        return tree

    def put(self, new: Untracked) -> None:
        blob = self.git("hash-object", "-w", "--stdin", stdin=new.content).decode().strip()
        self.git("update-index", "--add", "--cacheinfo", f"{new.mode},{blob},{new.path}")

    def changes(self, old: str, new: str) -> dict[str, tuple[str, str]]:
        """Each file that differs, with its mode and blob in `new` ("000000" when removed)."""
        raw = self.git("diff-tree", "-r", "-z", "--no-renames", "--raw", old, new)
        fields = raw.decode("utf-8", "surrogateescape").split("\0")
        out: dict[str, tuple[str, str]] = {}
        for head, path in zip(fields[::2], fields[1::2], strict=False):
            _old, mode, _was, blob, _status = head.lstrip(":").split(" ")
            out[path] = mode, blob
        return out

    def names(self, tree: str) -> list[str]:
        """Every file of a state."""
        raw = self.git("ls-tree", "-r", "-z", "--name-only", tree)
        return [name for name in raw.decode("utf-8", "surrogateescape").split("\0") if name]

    def entry(self, tree: str, path: str) -> tuple[str, bytes] | None:
        """A file's mode and contents in a tree, or None when it is not there."""
        row = self.git("ls-tree", "-z", tree, "--", f":(literal){path}")
        if not row:
            return None
        mode, kind, blob = row.split(b"\t", 1)[0].decode().split(" ")
        return mode, self.blob(blob) if kind == "blob" else b""

    def blob(self, name: str) -> bytes:
        return self.git("cat-file", "blob", name)

    def patch(self, old: str, new: str) -> bytes:
        """The difference, in the one form `bundle.read_patch` reads."""
        return self.git("diff", *_DIFF, old, new)

    # -- the person's folder --

    def now(self, untracked: Collection[str] = ()) -> str:
        """The state of the repository's folder: every tracked file as it is on disk, and the
        untracked ones named here. Reads only."""
        index = self.repo.git_dir / "index"
        if index.is_file():
            # With its times: git tells by them which files it has to read again.
            shutil.copy2(index, self.dir / "index")
            for part in self.repo.git_dir.glob("sharedindex.*"):
                shutil.copy2(part, self.dir / part.name)
        else:
            self.git("read-tree", "--empty")
        return self._take(self.repo.top, untracked)

    def folder(self, top: Path, tree: str, leave: Collection[str] = ()) -> tuple[str, list[str]]:
        """The state of another folder that began as `tree`, with every new file git would not
        ignore. `leave`: files kept as they were. Also the folders that are repositories of
        their own, which no state holds. Nothing in `top/.git` is read: an agent worked there."""
        self.read(tree)
        new = [name for name in self.others(top) if name not in leave]
        nested = [name for name in new if name.endswith("/")]
        self._take(top, [name for name in new if not name.endswith("/")])
        for name in leave:
            was = self.git("ls-tree", "-z", tree, "--", f":(literal){name}")
            if was:
                mode, _kind, blob = was.split(b"\t", 1)[0].decode().split(" ")
                self.git("update-index", "--add", "--cacheinfo", f"{mode},{blob},{name}")
        return self.write(), nested

    def others(self, top: Path) -> list[str]:
        """Files under `top` that are not in the state in hand and that git does not ignore."""
        lists = [f"--exclude-from={f}" for f in self.repo.ignore_files()]
        raw = self.git(
            "ls-files", "-z", "--others", "--exclude-per-directory=.gitignore", *lists, work=top
        )
        return [name for name in raw.decode("utf-8", "surrogateescape").split("\0") if name]

    def _take(self, top: Path, new: Iterable[str]) -> str:
        raw = self.git(
            "diff-files", "-z", "--raw", "--no-ext-diff", "--ignore-submodules=dirty", work=top
        )
        fields = raw.decode("utf-8", "surrogateescape").split("\0")
        names: list[str] = []
        for head, path in zip(fields[::2], fields[1::2], strict=False):
            old, mode, *_ids, status = head.lstrip(":").split(" ")
            shown = "".join(ch if ch.isprintable() else "?" for ch in path)
            if status.startswith("U"):
                raise GitError(f"{shown} has a merge conflict: finish the merge first")
            if SUBMODULE in (old, mode):
                raise GitError(f"{shown} is a submodule that changed, which cannot be handed over")
            names.append(path)
        names += new
        if names:
            listed = "\0".join(names).encode("utf-8", "surrogateescape") + b"\0"
            self.git("update-index", "-z", "--add", "--remove", "--stdin", stdin=listed, work=top)
        return self.write()


# ---- a new folder for the work -----------------------------------------------------------


def place_for(repo: Repo, handoff_id: str) -> Path:
    """`<project>-handoff-<id>` beside the project. Never something that is there already, a
    link, or a folder inside a repository."""
    # The project, also when this very folder is another worktree of it.
    main = repo.common.parent if repo.common.name == ".git" else repo.top
    target = main.parent / f"{main.name}-handoff-{handoff_id[:16]}"
    free(target)
    return target


def free(target: Path) -> None:
    """GitError unless a new worktree can be made at `target`."""
    if os.path.lexists(target):
        raise GitError(f"{target} is there already: move it, or name another folder with --into")
    if not target.parent.is_dir():
        raise GitError(f"there is no folder {target.parent}")
    if target.parent.resolve() != target.parent.absolute():
        raise GitError(f"the way to {target} goes through a link: name another folder with --into")
    found = vmclone.git("-C", str(target.parent), "rev-parse", "--git-dir", check=False)
    if found.returncode == 0:
        raise GitError(
            f"{target.parent} is inside a git project itself: name another folder with --into"
        )


def add_worktree(repo: Repo, bundle: Bundle, target: Path, branch: str) -> None:
    """The state `bundle` describes, in the new folder `target` on the new branch `branch`:
    the last commit is the base, and the unfinished work is there as uncommitted changes. The
    folder this is run from is not touched. When anything fails, nothing of it is left."""
    free(target)
    if repo.git("for-each-ref", "--format=x", f"refs/heads/{branch}"):
        raise GitError(f"there is a branch {branch} already: delete it if it is an old one")
    with Scratch(repo) as scratch:
        tree = scratch.tree_of(bundle)
        try:
            # Empty at first: git would run the repository's filters to fill it.
            repo.git("worktree", "add", "-q", "--no-checkout", "-b", branch, str(target),
                     bundle.base)  # fmt: skip
            if target.is_symlink():
                raise GitError(f"{target} became a link")
            scratch.read(tree)
            scratch.git("checkout-index", "-a", work=target)
            scratch.read(bundle.base)
            # So that `git status` there shows the unfinished work. It says 1 when there is any.
            vmclone.git("update-index", "-q", "--refresh", git_dir=scratch.dir, work=target,
                        cwd=target, check=False)  # fmt: skip
            shutil.copy2(scratch.dir / "index", Repo.at(target).git_dir / "index")
        except BaseException:
            remove_worktree(repo, target, branch)
            raise


def remove_worktree(repo: Repo, target: Path, branch: str) -> None:
    """Take back what `add_worktree` made."""
    repo.git("worktree", "remove", "--force", "--force", str(target), check=False)
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target, ignore_errors=True)
    repo.git("worktree", "prune", check=False)
    repo.git("branch", "-D", "--end-of-options", branch, check=False)


# ---- what came back ----------------------------------------------------------------------


def check_folder(scratch: Scratch, sent: Bundle, back: Iterable[str]) -> None:
    """`Changed` unless the folder still is what was handed over. Work done since is fine when
    it was committed and is in no file that came back (`back`). Handed-over work that is gone,
    stashed for one, is a change like any other."""
    repo = scratch.repo
    if not repo.contains(sent.base):
        raise GitError(
            f"the commit it starts from ({sent.base[:12]}) is not part of what is checked out "
            "here: switch to the branch you handed over"
        )
    now = scratch.now([u.path for u in sent.untracked if (repo.top / u.path).is_file()])
    head, came = repo.commit("HEAD"), set(back)
    committed = scratch.changes(sent.base, head).keys() - scratch.changes(head, now).keys()
    wrong = {p for p in scratch.changes(sent.tree, now) if p in came or p not in committed}
    if wrong:
        raise Changed(wrong, came)


def put_in_place(repo: Repo, sent: Bundle, back: Bundle) -> list[str]:
    """Write the files that came back into the folder. Either all of them, or, after any
    failure, the folder is as it was. Runs nothing, and leaves the index alone. The files."""
    with Scratch(repo) as scratch:
        tree = scratch.tree_of(back, sent)
        files = scratch.changes(sent.tree, tree)
        check_folder(scratch, sent, files)
        for path in files:
            target = repo.top / path
            if through_link(repo.top, path):
                raise GitError(f"{path} is a link here, or behind one")
            if os.path.lexists(target) != (scratch.entry(sent.tree, path) is not None):
                raise Changed([path], files)
        contents: dict[str, tuple[str, bytes] | None] = {
            path: None if mode == "000000" else (mode, scratch.blob(blob))
            for path, (mode, blob) in files.items()
        }
        with _undo(repo.top, files):
            # Removals first: a folder may take the place of a file, or the other way round.
            for path in sorted(files, key=lambda p: contents[p] is not None):
                _write(repo.top, path, contents[path])
            for path, wanted in contents.items():
                if _on_disk(repo.top / path) != wanted:
                    raise GitError(f"{path} could not be written as it came")
    return sorted(files)


def _on_disk(target: Path) -> tuple[str, bytes] | None:
    if not os.path.lexists(target):
        return None
    info = target.lstat()
    if not stat.S_ISREG(info.st_mode):
        return "", b""
    mode = "100755" if info.st_mode & 0o100 else "100644"
    return mode, target.read_bytes()


def _write(top: Path, path: str, wanted: tuple[str, bytes] | None) -> None:
    target = top / path
    if wanted is None:
        target.unlink()
        _tidy(top, target.parent)
        return
    mode, data = wanted
    target.parent.mkdir(parents=True, exist_ok=True)
    before = stat.S_IMODE(target.stat().st_mode) if target.exists() else None
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".botrbac-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp, _mode(before, mode == "100755"))
        os.replace(tmp, target)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def _mode(before: int | None, runs: bool) -> int:
    """The file's own rights as they were, or a new file's, with the one bit git knows."""
    if before is None:
        mask = os.umask(0o077)
        os.umask(mask)
        before = 0o666 & ~mask
    return before | (before & 0o444) >> 2 if runs else before & ~0o111


def _tidy(top: Path, folder: Path) -> None:
    """Remove folders that are empty now, as git does."""
    with contextlib.suppress(OSError):
        while folder != top:
            folder.rmdir()
            folder = folder.parent


@contextlib.contextmanager
def _undo(top: Path, files: Iterable[str]) -> Any:
    """Keep the files as they are; after a failure put them back, with their times."""
    keep = Path(tempfile.mkdtemp(prefix="handoff-undo-", dir=state.home()))
    try:
        kept: dict[str, Path | None] = {}
        for number, path in enumerate(files):
            there = os.path.lexists(top / path)
            kept[path] = keep / str(number) if there else None
            if there:
                shutil.copy2(top / path, keep / str(number), follow_symlinks=False)
        folders = {f for path in kept for f in (top / path).parents if not f.exists()}
        try:
            yield
        except BaseException:
            for path, copy in kept.items():
                if copy is None and os.path.lexists(top / path):
                    (top / path).unlink()
            for folder in sorted(folders, key=lambda f: len(f.parts), reverse=True):
                with contextlib.suppress(OSError):
                    folder.rmdir()
            for path, copy in kept.items():
                if copy is not None:
                    (top / path).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(copy, top / path, follow_symlinks=False)
            raise
    finally:
        shutil.rmtree(keep, ignore_errors=True)

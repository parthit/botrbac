"""A filesystem that checks every file operation against the file rules (sandbox VM prototype).

Inside the sandbox, the person's folder is shared in at a path only root can open (`/srv/raw`).
This filesystem shows it to the agent at `/work`, and checks each lookup, listing, open,
create, rename and delete against `fsrules`, however the agent built the path (`cat`, a script,
`git`, a compiled program): the kernel sends every one of them here.

- A path no rule allows, or a `fs/deny` one, does not exist for the agent (ENOENT); changing it
  is refused (EACCES).
- Read-only paths show without write bits, so tools say "read-only" before trying.
- The rules file is read again when it changes, so a narrower role applies to the next open.
  A file that cannot be read or parsed hides everything (fails closed).
- Every refusal and every change is written to a JSON-lines audit file; a read once per path.

`PolicyOps` holds the logic and does not import FUSE, so tests call it directly. `mount()`
loads mfusepy (the `vm` extra) and libfuse only when the filesystem is really mounted.
"""

import contextlib
import errno
import importlib
import json
import os
import stat
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .fsrules import Access, FileRules, RuleError, split

# A folder rename is checked file by file; past this many entries `mv` is told to copy instead.
RENAME_WALK_LIMIT = 10_000
_SEEN_LIMIT = 100_000


class RulesFile:
    """The rules, read from a file and read again (at most once a second) when it changes."""

    def __init__(self, path: str | Path, clock: Callable[[], float] = time.monotonic) -> None:
        self.path = Path(path)
        self._clock = clock
        self._lock = threading.Lock()
        self._checked = float("-inf")
        self._stamp: tuple[int, int, int] | None = None
        self._rules = FileRules()
        self.error: str | None = None
        self.version = 0

    def current(self) -> FileRules:
        with self._lock:
            now = self._clock()
            if now - self._checked >= 1.0:
                self._checked = now
                self._reload()
            return self._rules

    def _reload(self) -> None:
        try:
            st = self.path.stat()
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            if stamp == self._stamp:
                return
            rules = FileRules.from_text(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, RuleError) as exc:
            if self.error is None or self._stamp is not None:
                print(f"botrbac fs: rules unusable, hiding everything: {exc}", file=sys.stderr)
            self._rules, self._stamp, self.error = FileRules(), None, str(exc)
            self.version += 1
            return
        self._rules, self._stamp, self.error = rules, stamp, None
        self.version += 1


class Audit:
    """JSON lines, one per decision worth keeping."""

    def __init__(self, path: str | Path | None) -> None:
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self._seen: set[tuple[str, str, str]] = set()

    def write(
        self, op: str, path: str, decision: str, reason: str = "", once: bool = False
    ) -> None:
        if self.path is None:
            return
        with self._lock:
            if once:
                key = (op, path, decision)
                if key in self._seen:
                    return
                if len(self._seen) >= _SEEN_LIMIT:
                    self._seen.clear()
                self._seen.add(key)
            row = {"ts": round(time.time(), 3), "op": op, "path": path, "decision": decision}
            if reason:
                row["reason"] = reason
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, sort_keys=True) + "\n")


def _err(code: int) -> OSError:
    return OSError(code, os.strerror(code))


class PolicyOps:
    """The FUSE operations, as plain methods. Paths arrive as '/a/b' relative to the mount."""

    use_ns = True

    def __init__(
        self,
        root: str | Path,
        rules: RulesFile | Callable[[], FileRules],
        audit: Audit | None = None,
        owner: tuple[int, int] | None = None,
        present_as: tuple[int, int] | None = None,
    ) -> None:
        self.root = os.path.realpath(root)
        self._rules = rules.current if isinstance(rules, RulesFile) else rules
        self.audit = audit or Audit(None)
        self.owner = owner  # who new files belong to on the shared disk
        self.present_as = present_as  # who files appear to belong to, for the agent

    # -- checks ---------------------------------------------------------------------------

    def _real(self, rel: str) -> str:
        """The path on the shared disk, refusing one whose folders lead outside it."""
        real = os.path.join(self.root, rel) if rel else self.root
        parent = os.path.realpath(os.path.dirname(real)) if rel else self.root
        if parent != self.root and not parent.startswith(self.root + os.sep):
            raise _err(errno.EACCES)
        return real

    def _need(self, path: str, level: Access, op: str) -> tuple[str, str]:
        """Allow `op` on `path` at `level`, or raise. Returns (relative path, real path)."""
        parts = split(path)
        rel = "/".join(parts)
        rules = self._rules()
        if level is Access.NONE:
            if not rules.visible(parts):
                self.audit.write(op, rel, "deny", rules.explain(rel), once=True)
                raise _err(errno.ENOENT)
        else:
            have = rules.access(parts)
            if have < level:
                why = rules.explain(rel)
                self.audit.write(op, rel, "deny", f"read-only: {why}" if have else why)
                if level is Access.READ and not rules.visible(parts):
                    raise _err(errno.ENOENT)
                raise _err(errno.EACCES)
        try:
            real = self._real(rel)
        except OSError:
            self.audit.write(op, rel, "deny", "a folder on the way leads outside the shared folder")
            raise
        return rel, real

    def _changed(self, op: str, rel: str) -> None:
        self.audit.write(op, rel, "allow")

    def _own(self, real: str) -> None:
        if self.owner is not None:
            # Some shared disks (macOS, Windows) keep their own owner.
            with contextlib.suppress(OSError):
                os.lchown(real, *self.owner)

    # -- looking -------------------------------------------------------------------------

    def getattr(self, path: str, fh: int | None = None) -> dict[str, Any]:
        rel, real = self._need(path, Access.NONE, "lookup")
        st = os.fstat(fh) if fh is not None else os.lstat(real)
        attrs = {
            key: getattr(st, key)
            for key in (
                "st_mode", "st_nlink", "st_uid", "st_gid", "st_size",
                "st_atime_ns", "st_mtime_ns", "st_ctime_ns", "st_ino",
            )
        }  # fmt: skip
        # mfusepy wants the times under their plain names, in nanoseconds with use_ns.
        for key in ("st_atime", "st_mtime", "st_ctime"):
            attrs[key] = attrs.pop(key + "_ns")
        level = self._rules().access(split(rel))
        if level < Access.WRITE:
            attrs["st_mode"] &= ~0o222
        if level is Access.NONE and stat.S_ISDIR(st.st_mode):
            attrs["st_mode"] = stat.S_IFDIR | 0o555
        if self.present_as is not None:
            attrs["st_uid"], attrs["st_gid"] = self.present_as
        return attrs

    def readdir(self, path: str, fh: int = 0) -> list[str]:
        rel, real = self._need(path, Access.NONE, "list")
        rules = self._rules()
        base = split(rel)
        names = [name for name in os.listdir(real) if rules.visible((*base, name))]
        self.audit.write("list", rel, "allow", once=True)
        return [".", "..", *names]

    def readlink(self, path: str) -> str:
        _, real = self._need(path, Access.READ, "readlink")
        return os.readlink(real)

    def access(self, path: str, amode: int) -> int:
        level = Access.WRITE if amode & os.W_OK else Access.NONE
        self._need(path, level, "access")
        return 0

    def statfs(self, path: str) -> dict[str, int]:
        sv = os.statvfs(self.root)
        keys = ("f_bavail", "f_bfree", "f_blocks", "f_bsize", "f_favail", "f_ffree", "f_files",
                "f_flag", "f_frsize", "f_namemax")  # fmt: skip
        return {key: getattr(sv, key) for key in keys}

    # -- files ---------------------------------------------------------------------------

    def open(self, path: str, flags: int) -> int:
        writes = (flags & os.O_ACCMODE) != os.O_RDONLY or flags & (os.O_TRUNC | os.O_APPEND)
        level = Access.WRITE if writes else Access.READ
        rel, real = self._need(path, level, "open")
        fd = os.open(real, (flags & ~os.O_CREAT) | os.O_NOFOLLOW)
        if writes:
            self._changed("open-write", rel)
        else:
            self.audit.write("read", rel, "allow", once=True)
        return fd

    def create(self, path: str, mode: int, fi: Any = None) -> int:
        rel, real = self._need(path, Access.WRITE, "create")
        fd = os.open(real, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, mode & 0o7777)
        self._own(real)
        self._changed("create", rel)
        return fd

    def read(self, path: str, size: int, offset: int, fh: int) -> bytes:
        return os.pread(fh, size, offset)

    def write(self, path: str, data: bytes, offset: int, fh: int) -> int:
        return os.pwrite(fh, data, offset)

    def truncate(self, path: str, length: int, fh: int | None = None) -> int:
        rel, real = self._need(path, Access.WRITE, "truncate")
        if fh is not None:
            os.ftruncate(fh, length)
        else:
            fd = os.open(real, os.O_WRONLY | os.O_NOFOLLOW)
            try:
                os.ftruncate(fd, length)
            finally:
                os.close(fd)
        self._changed("truncate", rel)
        return 0

    def flush(self, path: str, fh: int) -> int:
        return 0

    def fsync(self, path: str, datasync: int, fh: int) -> int:
        if datasync:
            os.fdatasync(fh)
        else:
            os.fsync(fh)
        return 0

    def release(self, path: str, fh: int) -> int:
        os.close(fh)
        return 0

    # -- changing names ------------------------------------------------------------------

    def unlink(self, path: str) -> int:
        rel, real = self._need(path, Access.WRITE, "unlink")
        os.unlink(real)
        self._changed("unlink", rel)
        return 0

    def mkdir(self, path: str, mode: int) -> int:
        rel, real = self._need(path, Access.WRITE, "mkdir")
        os.mkdir(real, mode & 0o7777)
        self._own(real)
        self._changed("mkdir", rel)
        return 0

    def rmdir(self, path: str) -> int:
        rel, real = self._need(path, Access.WRITE, "rmdir")
        os.rmdir(real)
        self._changed("rmdir", rel)
        return 0

    def symlink(self, target: str, source: str) -> int:
        """Make `target` a symlink to `source`. The kernel follows it inside /work, so the
        rules still apply to where it points."""
        rel, real = self._need(target, Access.WRITE, "symlink")
        os.symlink(source, real)
        self._own(real)
        self._changed("symlink", rel)
        return 0

    def link(self, target: str, source: str) -> int:
        # A hard link would give a second name to the same file, possibly under other rules.
        self.audit.write("link", "/".join(split(target)), "deny", "hard links are not allowed")
        raise _err(errno.EPERM)

    def rename(self, old: str, new: str) -> int:
        old_rel, old_real = self._need(old, Access.WRITE, "rename")
        new_rel, new_real = self._need(new, Access.WRITE, "rename")
        if stat.S_ISDIR(os.lstat(old_real).st_mode):
            self._check_folder_move(old_rel, new_rel, old_real)
        os.rename(old_real, new_real)
        self._changed("rename", f"{old_rel} -> {new_rel}")
        return 0

    def _check_folder_move(self, old_rel: str, new_rel: str, old_real: str) -> None:
        """Moving a folder moves everything in it: each entry must be changeable where it is
        and where it lands, or a hidden or read-only file could come out under another name."""
        rules = self._rules()
        seen = 0
        for folder, dirs, files in os.walk(old_real):
            for name in (*dirs, *files):
                seen += 1
                if seen > RENAME_WALK_LIMIT:
                    raise _err(errno.EXDEV)  # `mv` then copies file by file, each one checked
                inner = os.path.relpath(os.path.join(folder, name), old_real).replace(os.sep, "/")
                for base in (old_rel, new_rel):
                    if rules.access(f"{base}/{inner}") < Access.WRITE:
                        self.audit.write(
                            "rename", f"{old_rel} -> {new_rel}", "deny",
                            f"{base}/{inner} may not be changed",
                        )  # fmt: skip
                        raise _err(errno.EACCES)

    # -- attributes ----------------------------------------------------------------------

    def chmod(self, path: str, mode: int) -> int:
        rel, real = self._need(path, Access.WRITE, "chmod")
        os.chmod(real, mode & 0o7777, follow_symlinks=False)
        self._changed("chmod", rel)
        return 0

    def chown(self, path: str, uid: int, gid: int) -> int:
        self._need(path, Access.WRITE, "chown")
        raise _err(errno.EPERM)

    def utimens(self, path: str, times: tuple[int, int] | None = None) -> int:
        _, real = self._need(path, Access.WRITE, "utimens")
        if times is None:
            os.utime(real, follow_symlinks=False)
        else:
            os.utime(real, ns=times, follow_symlinks=False)
        return 0


def mount(ops: PolicyOps, mountpoint: str, *, foreground: bool = True) -> None:
    """Mount `ops` at `mountpoint` and serve until unmounted. Needs the `vm` extra and libfuse."""
    mfusepy: Any = importlib.import_module("mfusepy")

    # mfusepy sets up only the operations a subclass of its Operations overrides.
    fs_class: Any = type("BotrbacFS", (PolicyOps, mfusepy.Operations), {})
    fs = object.__new__(fs_class)
    fs.__dict__.update(ops.__dict__)
    mfusepy.FUSE(
        fs,
        mountpoint,
        foreground=foreground,
        allow_other=True,  # the agent runs as another user than this process
        fsname="botrbac",
        attr_timeout=1.0,
        entry_timeout=1.0,
        negative_timeout=1.0,
    )

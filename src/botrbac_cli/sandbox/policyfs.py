"""A filesystem that checks every file operation against the file rules (sandbox VM prototype).

Inside the sandbox, the person's folder is shared in at a path only root can open (`/srv/raw`).
This filesystem shows it to the agent at `/work`, and checks each lookup, listing, open,
create, rename and delete against `fsrules`, however the agent built the path (`cat`, a script,
`git`, a compiled program): the kernel sends every one of them here.

- A path no rule allows, or a `fs/deny` one, does not exist for the agent (ENOENT); changing it
  is refused (EACCES).
- Read-only paths show without write bits, so tools say "read-only" before trying.
- The rules file is read again when it changes, so a narrower role applies to the next
  operation, including reads and writes on files already open. A file that cannot be read or
  parsed hides everything (fails closed).
- Every refusal and every change is written to a JSON-lines audit file (a read once per path),
  with a size cap and a rate limit, since the agent chooses how many operations it makes.

Paths are never handed back to the kernel as strings. The rules are checked on the path the
kernel sent; the file is then reached from a handle on the shared folder's root, one folder at
a time, refusing symlinks (`O_NOFOLLOW`), and changed with the `*at` calls on that folder's
handle. So an agent that swaps a folder for a symlink between the check and the use (or
leaves one for this process to follow) gets an error, not the file the symlink points at.

`PolicyOps` holds the logic and does not import FUSE, so tests call it directly. `mount()`
loads mfusepy (the `vm` extra) and libfuse only when the filesystem is really mounted. Linux
only: it needs `O_PATH` and `/proc/self/fd`.
"""

import contextlib
import errno
import importlib
import json
import os
import posixpath
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import IO, Any

from .denials import Denials
from .fsrules import Access, FileRules, RuleError, split
from .marks import Marks

# A folder rename is checked file by file; past this many entries `mv` is told to copy instead.
RENAME_WALK_LIMIT = 10_000
# Symlinks made in this session whose target passes through folders (see _passed_through).
LINK_MEMORY_LIMIT = 200_000
_SEEN_LIMIT = 100_000
# Linux only; 0 elsewhere so the module still imports (the CLI imports it lazily anyway).
_O_PATH = getattr(os, "O_PATH", 0)
_DIR = _O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# No setuid or setgid bits on what the agent creates; the sticky bit only on folders.
_FILE_MODE = 0o777
_DIR_MODE = 0o1777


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
    """JSON lines, one per decision worth keeping.

    The agent decides how many operations it makes, and the file is on the person's disk, so:
    at most `rows_per_second` rows (a burst of `burst`), with a `suppressed` row counting the
    rest; nothing past `max_bytes` but one `audit-full` row; and a failing write (disk full)
    is reported once on stderr and never turns into an error on the agent's file operation.
    """

    def __init__(
        self,
        path: str | Path | None,
        *,
        max_bytes: int = 50 * 1024 * 1024,
        rows_per_second: float = 200.0,
        burst: int = 1000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.path = Path(path) if path else None
        self.max_bytes = max_bytes
        self.rate = rows_per_second
        self.burst = burst
        self._clock = clock
        self._tokens = float(burst)
        self._last = clock()
        self._lock = threading.Lock()
        self._seen: set[tuple[str, str, str]] = set()
        self._fh: IO[str] | None = None
        self._size = 0
        self._full = False
        self._broken = False
        self.suppressed = 0
        self.watch: Callable[[str, str, str], None] | None = None

    def write(
        self, op: str, path: str, decision: str, reason: str = "", once: bool = False
    ) -> None:
        if self.watch is not None:
            # The call tracker (calls.py) counts every decision, also ones the file leaves out.
            self.watch(op, path, decision)
        if self.path is None:
            return
        with self._lock:
            if self._full or self._broken:
                return
            if once:
                key = (op, path, decision)
                if key in self._seen:
                    return
                if len(self._seen) >= _SEEN_LIMIT:
                    self._seen.clear()
                self._seen.add(key)
            now = self._clock()
            self._tokens = min(self.burst, self._tokens + (now - self._last) * self.rate)
            self._last = now
            if self._tokens < 1:
                self.suppressed += 1
                return
            self._tokens -= 1
            if self.suppressed:
                self._emit({"op": "suppressed", "count": self.suppressed, "decision": "-"})
                self.suppressed = 0
            row: dict[str, Any] = {"op": op, "path": path, "decision": decision}
            if reason:
                row["reason"] = reason
            self._emit(row)

    def row(self, row: dict[str, Any]) -> None:
        """A row with fields of its own (a finished call, calls.py). Not rate limited: the
        agent's hook makes one per tool call, not one per file operation."""
        if self.path is None:
            return
        with self._lock:
            if not (self._full or self._broken):
                self._emit(dict(row))

    def _emit(self, row: dict[str, Any]) -> None:
        row["ts"] = round(time.time(), 3)
        line = json.dumps(row, sort_keys=True) + "\n"
        try:
            if self._fh is None:
                assert self.path is not None
                self._fh = self.path.open("a", encoding="utf-8", buffering=1)
                self._size = self._fh.tell()
            if self._size + len(line) > self.max_bytes:
                end = {"op": "audit-full", "decision": "-", "ts": row["ts"]}
                self._fh.write(json.dumps(end, sort_keys=True) + "\n")
                self._full = True
                return
            self._fh.write(line)
            self._size += len(line)
        except OSError as exc:
            self._broken = True
            print(f"botrbac fs: audit stopped, cannot write {self.path}: {exc}", file=sys.stderr)


def _err(code: int) -> OSError:
    return OSError(code, os.strerror(code))


def _kind(entry: os.DirEntry[str]) -> int:
    """The type bits of a folder entry, as the folder itself records them (0: unknown)."""
    with contextlib.suppress(OSError):
        if entry.is_symlink():
            return stat.S_IFLNK
        if entry.is_dir(follow_symlinks=False):
            return stat.S_IFDIR
        if entry.is_file(follow_symlinks=False):
            return stat.S_IFREG
    return 0


def _target_path(rel: str, target: str) -> list[tuple[str, ...]]:
    """The paths a relative symlink target walks through below the folder it climbs to with
    its leading `..`s, in the shared folder, ending where it lands: `a/l -> ../b/c/d` gives
    b, b/c, b/c/d. The link's own folders, which the `..`s climb, are left out."""
    if target.startswith("/"):
        return []
    parts = target.split("/")
    ups = 0
    while ups < len(parts) and parts[ups] == "..":
        ups += 1
    names = [p for p in parts[ups:] if p not in ("", ".")]
    base = split(posixpath.dirname(rel))
    base = base[: max(len(base) - ups, 0)]
    return [(*base, *names[:i]) for i in range(1, len(names) + 1)]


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
        denials: Denials | None = None,
        marks: Marks | None = None,
    ) -> None:
        self.root = os.path.realpath(root)
        self._root_fd = os.open(self.root, _DIR & ~os.O_NOFOLLOW)
        self._rules = rules.current if isinstance(rules, RulesFile) else rules
        self.audit = audit or Audit(None)
        self.denials = denials or Denials(None)  # what the agent can read about its refusals
        self.owner = owner  # who new files belong to on the shared disk
        self.present_as = present_as  # who files appear to belong to, for the agent
        # Open files: handle -> (path, what it was opened for), to check again on each use.
        self._open: dict[int, tuple[str, Access]] = {}
        self._open_lock = threading.Lock()
        # Links made or moved in this session whose target passes through folders: link ->
        # (target, those folders), and folder -> the links passing through it.
        self._links: dict[str, tuple[str, list[tuple[str, ...]]]] = {}
        self._through: dict[tuple[str, ...], set[str]] = {}
        self._links_lock = threading.Lock()
        # Marked files (marks.py): reading one narrows the network for the rest of the run.
        self.marks = marks or Marks()
        self._mark_rules: FileRules | None = None
        self._mark_rules_on = False
        self._mark_written: set[int] = set()  # handles whose file is already marked

    # -- checks ---------------------------------------------------------------------------

    def _deny(
        self,
        op: str,
        rel: str,
        reason: str,
        code: int,
        *,
        once: bool = False,
        tell: str = "",
        listed: bool = True,
    ) -> OSError:
        """Record a refusal (audit, and the agent's denials list); returns the error to raise.

        `rel` must be the path the agent asked for. `tell` replaces `reason` in the agent's list
        when the reason names a path the agent may not see."""
        self.audit.write(op, rel, "deny", reason, once=once)
        if listed:
            self.denials.record(op, rel, tell or reason, code)
        return _err(code)

    def _need(self, path: str, level: Access, op: str) -> str:
        """Allow `op` on `path` at `level`, or raise. Returns the relative path."""
        parts = split(path)
        rel = "/".join(parts)
        rules = self._rules()
        if level is Access.NONE:
            if not rules.visible(parts):
                raise self._deny(op, rel, rules.explain(rel), errno.ENOENT, once=True)
        else:
            have = rules.access(parts)
            if have < level:
                why = rules.explain(rel)
                hidden = level is Access.READ and not rules.visible(parts)
                code = errno.ENOENT if hidden else errno.EACCES
                raise self._deny(op, rel, f"read-only: {why}" if have else why, code)
        return rel

    @contextlib.contextmanager
    def _at(self, rel: str, op: str) -> Iterator[tuple[int, str]]:
        """(a handle on the folder holding `rel`, its last name), reached without symlinks."""
        parts = split(rel)
        if not parts:
            yield self._root_fd, "."
            return
        fd = self._root_fd
        try:
            for part in parts[:-1]:
                try:
                    nxt = os.open(part, _DIR, dir_fd=fd)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        why = "a folder on the way is a symlink"
                        raise self._deny(op, rel, why, errno.EACCES) from None
                    raise
                if fd != self._root_fd:
                    os.close(fd)
                fd = nxt
            yield fd, parts[-1]
        finally:
            if fd != self._root_fd:
                os.close(fd)

    def _changed(self, op: str, rel: str) -> None:
        self.audit.write(op, rel, "allow")

    # -- marked files (marks.py) -----------------------------------------------------------

    def _marks_in_rules(self) -> bool:
        """Do the rules in force mark anything? Asked on every read, so remembered per rules
        object (a changed rules file makes a new one)."""
        rules = self._rules()
        if rules is not self._mark_rules:
            self._mark_rules, self._mark_rules_on = rules, rules.has_marks
        return self._mark_rules_on

    def _reads_marked(self, rel: str, op: str) -> None:
        """Before any byte of `rel` is handed out: if it is marked, the run is from now on,
        and the network is narrowed first. Raises when it could not be."""
        marks = self.marks
        if marks.run_marked:
            return
        rule = self._rules().marked(split(rel)) if self._marks_in_rules() else None
        if rule is None and not (marks.store and marks.store.has(rel)):
            return
        why = f"marked by {rule.text}" if rule else "marked: written after a marked file was read"
        if not marks.begin(rel):
            raise self._deny(
                op, rel, f"{why}, and the network could not be narrowed first", errno.EACCES
            )
        self.audit.write(
            "marked", rel, "-", f"{why}; only net/allow-marked hosts are reachable from now on"
        )

    def _wrote_marked(self, fh: int) -> None:
        """A write succeeded while the run is marked: the file carries the mark from now on."""
        if fh in self._mark_written:
            return
        self._mark_written.add(fh)
        with self._open_lock:
            known = self._open.get(fh)
        if known is not None and self.marks.store.add(known[0]):
            self.audit.write("mark-file", known[0], "-", "written after a marked file was read")

    def _own(self, name: str, dir_fd: int) -> None:
        if self.owner is not None:
            # Some shared disks (macOS, Windows) keep their own owner.
            with contextlib.suppress(OSError):
                os.chown(name, *self.owner, dir_fd=dir_fd, follow_symlinks=False)

    # -- looking -------------------------------------------------------------------------

    def getattr(self, path: str, fh: int | None = None) -> dict[str, Any]:
        rel = self._need(path, Access.NONE, "lookup")
        if fh is not None:
            st = os.fstat(fh)
        else:
            with self._at(rel, "lookup") as (dir_fd, name):
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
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
        return [".", "..", *(name for name, _, _ in self.listing(path))]

    def listing(self, path: str) -> list[tuple[str, int, int]]:
        """The names the agent may see in the folder `path`: (name, file type bits, inode)."""
        rel = self._need(path, Access.NONE, "list")
        with self._at(rel, "list") as (dir_fd, name):
            try:
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise _err(errno.ENOTDIR) from None
                raise
            try:
                with os.scandir(fd) as scan:
                    entries = list(scan)
            finally:
                os.close(fd)
        rules = self._rules()
        base = split(rel)
        out = [
            (entry.name, _kind(entry), entry.inode())
            for entry in entries
            if rules.visible((*base, entry.name))
        ]
        self.audit.write("list", rel, "allow", once=True)
        return out

    def readlink(self, path: str) -> str:
        rel = self._need(path, Access.READ, "readlink")
        with self._at(rel, "readlink") as (dir_fd, name):
            return os.readlink(name, dir_fd=dir_fd)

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

    def _remember(self, fd: int, rel: str, level: Access) -> int:
        with self._open_lock:
            self._open[fd] = (rel, level)
        return fd

    def _still(self, fh: int, level: Access, op: str) -> None:
        """A file opened earlier: do the rules (perhaps narrowed since) still allow this?"""
        with self._open_lock:
            known = self._open.get(fh)
        if known is None:
            # Not a handle this filesystem gave out: refuse rather than guess a path.
            raise self._deny(op, "", f"unknown file handle {fh}", errno.EBADF)
        rel = known[0]
        if self._rules().access(split(rel)) < level:
            why = f"the rules changed after the file was opened: {self._rules().explain(rel)}"
            raise self._deny(op, rel, why, errno.EACCES)

    def open(self, path: str, flags: int) -> int:
        writes = (flags & os.O_ACCMODE) != os.O_RDONLY or flags & (os.O_TRUNC | os.O_APPEND)
        level = Access.WRITE if writes else Access.READ
        rel = self._need(path, level, "open")
        if (flags & os.O_ACCMODE) != os.O_WRONLY:
            self._reads_marked(rel, "open")
        # Only regular files are served: a FIFO, socket or device already in the share would be
        # opened as root, and opening a device can have effects of its own. So the type is
        # checked on an O_PATH handle, which opens nothing, and that same file is then reopened
        # through /proc/self/fd: no moment where the name could point at something else.
        with self._at(rel, "open") as (dir_fd, name):
            handle = os.open(name, _O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
        try:
            if not stat.S_ISREG(os.fstat(handle).st_mode):
                raise self._deny("open", rel, "not a regular file", errno.EACCES)
            want = (flags & ~(os.O_CREAT | os.O_NOFOLLOW)) | os.O_CLOEXEC
            fd = os.open(f"/proc/self/fd/{handle}", want)
        finally:
            os.close(handle)
        if writes:
            self._changed("open-write", rel)
        else:
            self.audit.write("read", rel, "allow", once=True)
        return self._remember(fd, rel, level)

    def create(self, path: str, mode: int, fi: Any = None) -> int:
        rel = self._need(path, Access.WRITE, "create")
        with self._at(rel, "create") as (dir_fd, name):
            flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
            fd = os.open(name, flags, mode & _FILE_MODE, dir_fd=dir_fd)
            self._own(name, dir_fd)
        self._changed("create", rel)
        return self._remember(fd, rel, Access.WRITE)

    def read(self, path: str, size: int, offset: int, fh: int) -> bytes:
        self._still(fh, Access.READ, "read")
        if not self.marks.run_marked and self._marks_in_rules():
            # A file opened before a rule marked it: checked on each read until the run is
            # marked. (Marks from earlier runs are checked when the file is opened: no new
            # one appears while the run is unmarked.)
            with self._open_lock:
                known = self._open.get(fh)
            if known is not None:
                self._reads_marked(known[0], "read")
        return os.pread(fh, size, offset)

    def write(self, path: str, data: bytes, offset: int, fh: int) -> int:
        self._still(fh, Access.WRITE, "write")
        done = os.pwrite(fh, data, offset)
        # Only after the write succeeded, as Agent-Warden's return-side hooks do: a refused
        # or failed write marks nothing.
        if self.marks.run_marked and done:
            self._wrote_marked(fh)
        return done

    def truncate(self, path: str, length: int, fh: int | None = None) -> int:
        rel = self._need(path, Access.WRITE, "truncate")
        if fh is not None:
            self._still(fh, Access.WRITE, "truncate")
            os.ftruncate(fh, length)
        else:
            # As in open(): the type is checked on an O_PATH handle first. Opening a FIFO for
            # writing would wait for a reader, and this filesystem runs one operation at a time,
            # so every file operation in the sandbox would hang (audit 2026-12-17).
            with self._at(rel, "truncate") as (dir_fd, name):
                handle = os.open(name, _O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
            try:
                if not stat.S_ISREG(os.fstat(handle).st_mode):
                    raise self._deny("truncate", rel, "not a regular file", errno.EACCES)
                fd = os.open(f"/proc/self/fd/{handle}", os.O_WRONLY | os.O_CLOEXEC)
            finally:
                os.close(handle)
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
        with self._open_lock:
            self._open.pop(fh, None)
        self._mark_written.discard(fh)
        os.close(fh)
        return 0

    # -- changing names ------------------------------------------------------------------

    def unlink(self, path: str) -> int:
        rel = self._need(path, Access.WRITE, "unlink")
        with self._at(rel, "unlink") as (dir_fd, name):
            os.unlink(name, dir_fd=dir_fd)
        self.marks.store.remove(rel)
        self._changed("unlink", rel)
        return 0

    def mkdir(self, path: str, mode: int) -> int:
        rel = self._need(path, Access.WRITE, "mkdir")
        with self._at(rel, "mkdir") as (dir_fd, name):
            os.mkdir(name, mode & _DIR_MODE, dir_fd=dir_fd)
            self._own(name, dir_fd)
        self._changed("mkdir", rel)
        return 0

    def rmdir(self, path: str) -> int:
        rel = self._need(path, Access.WRITE, "rmdir")
        with self._at(rel, "rmdir") as (dir_fd, name):
            os.rmdir(name, dir_fd=dir_fd)
        self._changed("rmdir", rel)
        return 0

    def _link_target_ok(self, rel: str, target: str) -> str | None:
        """Why a symlink at `rel` pointing at `target` is refused, or None.

        The sandbox's kernel applies the rules when it follows a link, but the link is left on
        the person's disk, where their own tools follow it. So it must stay inside the shared
        folder and not point at a hidden path: relative, `..` only at the start (so no symlink
        on the way can turn a `..` into somewhere else), and not landing outside.
        """
        if not target or target.startswith("/"):
            return "a symlink must point inside the shared folder (no absolute paths)"
        parts = target.split("/")
        ups = 0
        while ups < len(parts) and parts[ups] == "..":
            ups += 1
        if ".." in parts[ups:]:
            return "a symlink may use '..' only at the start of its target"
        lands = posixpath.normpath(posixpath.join(posixpath.dirname(rel), target))
        if lands == ".." or lands.startswith("../"):
            return "a symlink must point inside the shared folder"
        rules = self._rules()
        if rules.denied(split(lands)) or rules.access(split(lands)) is Access.NONE:
            # Hidden by a rule, or by no rule allowing it (audit 2026-12-17).
            return "a symlink may not point at a hidden path"
        if rules.protected(split(lands)):
            # Your editor or formatter, following the link on your disk, would write there.
            return "a symlink may not point at a file that runs code later (git hooks, .envrc, ...)"
        # The check above is on the target as written. A symlink on the way (`up -> ..`, then
        # `key -> up/secret/key`) would make it land somewhere else on your disk, so the target
        # is walked in the real folder, and a symlink anywhere on it is refused (audit
        # 2026-12-17). The same trick the other way round, a folder on an earlier link's target
        # turned into a symlink afterwards, is refused by `_passed_through`.
        return (
            self._through_symlink(rel, parts[ups:], ups)
            or self._passed_through(rel)
            or self._no_room(rel, target)
        )

    def _no_room(self, rel: str, target: str) -> str | None:
        """Why one more link cannot be remembered (the agent decides how many it makes)."""
        if len(_target_path(rel, target)) < 2:
            return None  # nothing to remember
        with self._links_lock:
            if len(self._links) >= LINK_MEMORY_LIMIT:
                for link in list(self._links):
                    if self._readlink_quiet(link) != self._links[link][0]:
                        self._drop_link(link)
            if len(self._links) >= LINK_MEMORY_LIMIT:
                return "too many symlinks with folders in their target to keep track of"
        return None

    def _through_symlink(self, rel: str, rest: list[str], ups: int) -> str | None:
        """Why the target (`ups` times `..`, then `rest`) of a link at `rel` is refused because
        the real folder has a symlink on the way to it, or at it; None if it has none."""
        names = [p for p in rest if p not in ("", ".")]
        base = split(posixpath.dirname(rel))
        base = base[: len(base) - ups]
        why = "a symlink may not point through or at another symlink"
        fd = self._root_fd
        try:
            for part in base:  # the link's own folders: _at reached them without symlinks
                try:
                    nxt = os.open(part, _DIR, dir_fd=fd)
                except FileNotFoundError:
                    return None  # a folder being moved there: _check_folder_move checks it
                except OSError:
                    return why
                if fd != self._root_fd:
                    os.close(fd)
                fd = nxt
            for i, part in enumerate(names):
                try:
                    st = os.stat(part, dir_fd=fd, follow_symlinks=False)
                except (FileNotFoundError, NotADirectoryError):
                    return None  # nothing there yet; `_passed_through` keeps it that way
                if stat.S_ISLNK(st.st_mode):
                    return why
                if i == len(names) - 1 or not stat.S_ISDIR(st.st_mode):
                    return None
                try:
                    nxt = os.open(part, _DIR, dir_fd=fd)
                except OSError:
                    return why  # swapped for a symlink since the stat
                if fd != self._root_fd:
                    os.close(fd)
                fd = nxt
            return None
        finally:
            if fd != self._root_fd:
                os.close(fd)

    def _remember_link(self, rel: str, target: str) -> None:
        """Note the folders the target of the link at `rel` passes through, so none of them
        can become a symlink while the link is there (see `_passed_through`)."""
        folders = _target_path(rel, target)[:-1]
        if not folders:
            return  # no folder on the way but the link's own ones
        with self._links_lock:
            self._drop_link(rel)
            self._links[rel] = (target, folders)
            for folder in folders:
                self._through.setdefault(folder, set()).add(rel)

    def _passed_through(self, rel: str) -> str | None:
        """Why no symlink may be put at `rel`: the target of a link made in this session passes
        through that folder, and would then land somewhere its check never saw."""
        with self._links_lock:
            for link in list(self._through.get(split(rel), ())):
                if self._readlink_quiet(link) == self._links[link][0]:
                    return "another symlink's target passes through this path"
                self._drop_link(link)  # gone, or changed since: nothing to protect
        return None

    def _drop_link(self, link: str) -> None:
        _target, folders = self._links.pop(link, ("", []))
        for folder in folders:
            links = self._through.get(folder)
            if links is not None:
                links.discard(link)
                if not links:
                    del self._through[folder]

    def _readlink_quiet(self, rel: str) -> str | None:
        """The target of the symlink at `rel`, reached without symlinks; None if there is none.
        Nothing is recorded: this is bookkeeping, not an agent operation."""
        parts = split(rel)
        if not parts:
            return None
        fd = self._root_fd
        try:
            for part in parts[:-1]:
                nxt = os.open(part, _DIR, dir_fd=fd)
                if fd != self._root_fd:
                    os.close(fd)
                fd = nxt
            return os.readlink(parts[-1], dir_fd=fd)
        except OSError:
            return None
        finally:
            if fd != self._root_fd:
                os.close(fd)

    def symlink(self, target: str, source: str) -> int:
        """Make `target` a symlink to `source`."""
        rel = self._need(target, Access.WRITE, "symlink")
        why = self._link_target_ok(rel, source)
        if why:
            raise self._deny("symlink", rel, why, errno.EPERM)
        with self._at(rel, "symlink") as (dir_fd, name):
            os.symlink(source, name, dir_fd=dir_fd)
            self._own(name, dir_fd)
        self._remember_link(rel, source)
        self._changed("symlink", rel)
        return 0

    def link(self, target: str, source: str) -> int:
        # A hard link would give a second name to the same file, possibly under other rules.
        parts = split(target)
        rel = "/".join(parts)
        # git tries a hard link for each object it writes and renames instead: not worth a row
        # in the agent's list, where it would push out the refusals it needs to hear about.
        listed = ".git" not in parts
        raise self._deny("link", rel, "hard links are not allowed", errno.EPERM, listed=listed)

    def rename(self, old: str, new: str) -> int:
        old_rel = self._need(old, Access.WRITE, "rename")
        new_rel = self._need(new, Access.WRITE, "rename")
        with (
            self._at(old_rel, "rename") as (old_dir, old_name),
            self._at(new_rel, "rename") as (new_dir, new_name),
        ):
            st = os.stat(old_name, dir_fd=old_dir, follow_symlinks=False)
            moved_links: list[tuple[str, str]] = []
            if stat.S_ISDIR(st.st_mode):
                moved_links = self._check_folder_move(old_rel, new_rel, old_dir, old_name)
            elif stat.S_ISLNK(st.st_mode):
                # A relative target means another place once the link moves: `a/b/l -> ../../x`
                # moved to `l` would point outside the folder (audit 2026-12-11).
                target = os.readlink(old_name, dir_fd=old_dir)
                why = self._moved_link_problem(new_rel, target)
                if why:
                    raise self._deny("rename", f"{old_rel} -> {new_rel}", why, errno.EPERM)
                moved_links = [(new_rel, target)]
            carried = self._rule_marked_inside(old_rel, new_rel, old_dir, old_name, st)
            os.rename(old_name, new_name, src_dir_fd=old_dir, dst_dir_fd=new_dir)
        for link, target in moved_links:
            self._remember_link(link, target)
        with self._open_lock:
            for fh, (rel, level) in list(self._open.items()):
                if rel == old_rel or rel.startswith(old_rel + "/"):
                    self._open[fh] = (new_rel + rel[len(old_rel) :], level)
        self.marks.store.rename(old_rel, new_rel)  # the mark stays with the file
        for path in carried:  # so does one an fs/mark rule gave it
            self.marks.store.add(path)
        self._changed("rename", f"{old_rel} -> {new_rel}")
        return 0

    def _rule_marked_inside(
        self, old_rel: str, new_rel: str, dir_fd: int, name: str, st: os.stat_result
    ) -> list[str]:
        """Where the files an fs/mark rule marks under `old_rel` land under `new_rel`."""
        if not self._marks_in_rules():
            return []
        rules = self._rules()
        if not stat.S_ISDIR(st.st_mode):
            return [new_rel] if rules.marked(split(old_rel)) is not None else []
        out = []
        for folder, _dirs, files, _fd in os.fwalk(name, dir_fd=dir_fd, follow_symlinks=False):
            for entry in files:
                inner = posixpath.relpath(posixpath.join(folder, entry), name)
                if rules.marked(split(f"{old_rel}/{inner}")) is not None:
                    out.append(f"{new_rel}/{inner}")
        return out

    def _check_folder_move(
        self, old_rel: str, new_rel: str, dir_fd: int, name: str
    ) -> list[tuple[str, str]]:
        """Moving a folder moves everything in it: each entry must be changeable where it is
        and where it lands, or a hidden or read-only file could come out under another name.
        Returns the symlinks inside, as (where each lands, its target)."""
        rules = self._rules()
        seen = 0
        links: list[tuple[str, str]] = []
        for folder, dirs, files, folder_fd in os.fwalk(name, dir_fd=dir_fd, follow_symlinks=False):
            for entry in (*dirs, *files):
                seen += 1
                if seen > RENAME_WALK_LIMIT:
                    raise _err(errno.EXDEV)  # `mv` then copies file by file, each one checked
                inner = posixpath.relpath(posixpath.join(folder, entry), name)
                target = self._check_moved_link(old_rel, new_rel, inner, folder_fd, entry)
                if target is not None:
                    links.append((f"{new_rel}/{inner}", target))
                for base in (old_rel, new_rel):
                    path = f"{base}/{inner}"
                    if rules.access(path) < Access.WRITE:
                        why = f"{path} may not be changed: {rules.explain(path)}"
                        # The agent hears the inner name only if it can see that file.
                        tell = (
                            why
                            if rules.visible(f"{old_rel}/{inner}")
                            else (
                                "something inside the folder is hidden or read-only; "
                                "move the files one by one"
                            )
                        )
                        moved = f"{old_rel} -> {new_rel}"
                        raise self._deny("rename", moved, why, errno.EACCES, tell=tell)
        # The links were checked against the folder as it is now, where the moved ones are not
        # yet: one of them must not lead through, or to, another one moved with it.
        at = {split(link) for link, _ in links}
        for link, target in links:
            if any(path in at for path in _target_path(link, target)):
                why = f"{link}: a symlink may not point through or at another symlink"
                tell = why if rules.visible(link) else "a symlink inside points through another one"
                raise self._deny("rename", f"{old_rel} -> {new_rel}", why, errno.EPERM, tell=tell)
        return links

    def _moved_link_problem(self, new_rel: str, target: str) -> str | None:
        """Why a symlink with `target` may not land at `new_rel`, or None. An absolute target
        points at the same place wherever the link goes (the agent cannot make one; it is the
        person's own), so only a relative one is checked again."""
        if target.startswith("/"):
            return self._passed_through(new_rel)
        return self._link_target_ok(new_rel, target)

    def _check_moved_link(
        self, old_rel: str, new_rel: str, inner: str, folder_fd: int, entry: str
    ) -> str | None:
        """A symlink inside a moved folder must still point inside, and off hidden paths, from
        where it lands. Returns its target if it is a symlink."""
        try:
            if not stat.S_ISLNK(os.stat(entry, dir_fd=folder_fd, follow_symlinks=False).st_mode):
                return None
            target = os.readlink(entry, dir_fd=folder_fd)
        except OSError:
            return None  # gone since the listing: nothing left to point anywhere
        why = self._moved_link_problem(f"{new_rel}/{inner}", target)
        if why:
            moved = f"{old_rel} -> {new_rel}"
            full = f"{old_rel}/{inner}: {why}"
            tell = full if self._rules().visible(f"{old_rel}/{inner}") else why
            raise self._deny("rename", moved, full, errno.EPERM, tell=tell)
        return target

    # -- attributes ----------------------------------------------------------------------

    def chmod(self, path: str, mode: int) -> int:
        rel = self._need(path, Access.WRITE, "chmod")
        with self._at(rel, "chmod") as (dir_fd, name):
            fd = os.open(name, _O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
        try:
            st = os.fstat(fd)
            if stat.S_ISLNK(st.st_mode):
                raise _err(errno.EOPNOTSUPP)
            keep = _DIR_MODE if stat.S_ISDIR(st.st_mode) else _FILE_MODE
            # The file this handle holds, not whatever the name means by now.
            os.chmod(f"/proc/self/fd/{fd}", mode & keep)
        finally:
            os.close(fd)
        self._changed("chmod", rel)
        return 0

    def chown(self, path: str, uid: int, gid: int) -> int:
        self._need(path, Access.WRITE, "chown")
        raise _err(errno.EPERM)

    def utimens(self, path: str, times: tuple[int, int] | None = None) -> int:
        rel = self._need(path, Access.WRITE, "utimens")
        with self._at(rel, "utimens") as (dir_fd, name):
            if times is None:
                os.utime(name, dir_fd=dir_fd, follow_symlinks=False)
            else:
                os.utime(name, ns=times, dir_fd=dir_fd, follow_symlinks=False)
        self._changed("utimens", rel)
        return 0


def _typed_readdir(self: PolicyOps, path: str, fh: int = 0) -> list[Any]:
    """readdir for mfusepy: each name with its type and inode, so the kernel knows them."""
    entries = [
        (name, {"st_mode": kind, "st_ino": ino}, 0) for name, kind, ino in self.listing(path)
    ]
    return [".", "..", *entries]


# How long the kernel may reuse an answer without asking again: a looked-up name, its
# attributes, or "no such file". The rules file is read again at most once a second, so a
# narrowed rule reaches every path within about 2 s. Keep these at 1 s or less: mfusepy offers
# no way to tell the kernel to forget its answers when the rules change.
KERNEL_CACHE_SECONDS = 1.0

MOUNT_OPTIONS: dict[str, Any] = {
    "allow_other": True,  # the agent runs as another user than this process
    "fsname": "botrbac",
    "attr_timeout": KERNEL_CACHE_SECONDS,
    "entry_timeout": KERNEL_CACHE_SECONDS,
    "negative_timeout": KERNEL_CACHE_SECONDS,
    # The real inode numbers (in stat and listings), as the person's own disk shows them: `git`
    # keeps them in its index and re-reads every file whose number changed.
    "use_ino": True,
    # One thread: the work is Python, which runs one thread at a time anyway, and handing
    # requests between libfuse's threads made every workload measured 2-3 times slower.
    "nothreads": True,
}


def mount(ops: PolicyOps, mountpoint: str, *, foreground: bool = True) -> None:
    """Mount `ops` at `mountpoint` and serve until unmounted. Needs the `vm` extra and libfuse."""
    mfusepy: Any = importlib.import_module("mfusepy")

    # mfusepy sets up only the operations a subclass of its Operations overrides.
    fs_class: Any = type("BotrbacFS", (PolicyOps, mfusepy.Operations), {"readdir": _typed_readdir})
    fs = object.__new__(fs_class)
    fs.__dict__.update(ops.__dict__)
    mfusepy.FUSE(fs, mountpoint, foreground=foreground, **MOUNT_OPTIONS)

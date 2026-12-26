"""Marked files (sandbox VM prototype): once the agent reads one, its network narrows.

An allowed host can receive whatever the agent can read. `fs/mark:<glob>` names files that
must not leave that way. The agent may still read them, but from the first such read the
proxy lets it reach only `net/allow-marked` hosts (the model's API, usually), for the rest of
the run. Connections already open to any other host are closed before the read returns.

The mark follows the data through files, with the rules Agent-Warden uses for process and file
provenance (Cui et al., "Agent-Warden: eBPF-Based Kernel-Native Process-File Provenance
Tracking for LLM Agents", arXiv:2609.38245), applied by the filesystem that already sees every
operation instead of by eBPF probes:

- a read of a marked file marks the reader. The reader here is the whole run: every process in
  the sandbox descends from the agent, and what one of them read can reach the others through
  pipes, memory or `/tmp`, which this filesystem does not see;
- a write that succeeds, made after the run is marked, marks the file written;
- a rename keeps the mark with the file; deleting the file drops it.

So a copy of a marked file is marked too, also for a later run that never opened the
original. That is deliberately wider than what really flowed (the paper calls its own version
conservative for the same reason): after a marked read, every file the agent writes is marked,
`.git` objects included, and a later run that reads one of them narrows as well.
`botrbac vm marks` lists them and `botrbac vm marks clear` forgets them.

Unlike the paper's labels, which live with the kernel's in-memory inode and are lost on a
reboot, these are kept in a file on the person's computer, outside the shared folder, keyed by
path. A file the person renames or copies outside the sandbox therefore loses its mark, and a
mark is never proof that data left or stayed: it is what this filesystem saw.
"""

import contextlib
import json
import os
import socket
import sys
import threading
import unicodedata
from collections.abc import Callable
from pathlib import Path

# Past this many marked paths the whole folder counts as marked (fails closed, stays small).
MAX_MARKS = 200_000
EVERYTHING = "**"
NOTIFY_TIMEOUT = 3.0


def fold(rel: str) -> str:
    """The key a path is kept under: other spellings of a name on a disk that ignores case or
    Unicode form are the same file, so they share a mark."""
    return unicodedata.normalize("NFC", rel.strip("/")).casefold()


class MarkStore:
    """The marked paths of one shared folder, kept as a log of changes (JSON lines).

    `+ path`, `- path`, `> [old, new]`. Read once when the filesystem starts; each change is
    appended, and the file is written afresh when it has grown well past what it holds. A
    write that fails is reported once and the marks stay in memory for this run: the agent's
    file operation never fails because of it."""

    def __init__(self, path: str | Path | None) -> None:
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self._marks: dict[str, str] = {}  # folded path -> the path as first seen
        self._lines = 0
        self._broken = False
        self.everything = False
        self._load()

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except (OSError, UnicodeDecodeError) as exc:
            # Unreadable marks could hide a mark: treat the whole folder as marked.
            print(f"botrbac fs: marks unreadable, marking everything: {exc}", file=sys.stderr)
            self.everything = True
            return
        for line in text.splitlines():
            self._lines += 1
            try:
                change = json.loads(line)
            except ValueError:
                continue
            if not isinstance(change, dict):
                continue
            if isinstance(change.get("+"), str):
                self._add(change["+"])
            elif isinstance(change.get("-"), str):
                self._remove(change["-"])
            elif isinstance(change.get(">"), list) and len(change[">"]) == 2:
                old, new = change[">"]
                if isinstance(old, str) and isinstance(new, str):
                    self._rename(old, new)
        if self._lines > 2 * len(self._marks) + 1000:
            self._rewrite()

    # -- in memory --

    def _add(self, rel: str) -> bool:
        if rel == EVERYTHING:
            self.everything = True
            self._marks.clear()
            return True
        key = fold(rel)
        if self.everything or not key or key in self._marks:
            return False
        if len(self._marks) >= MAX_MARKS:
            self.everything = True
            self._marks.clear()
            return True
        self._marks[key] = rel.strip("/")
        return True

    def _remove(self, rel: str) -> bool:
        return self._marks.pop(fold(rel), None) is not None

    def _rename(self, old: str, new: str) -> bool:
        """The mark goes where the file goes; what was at `new` is replaced, mark included."""
        old_key, new_key = fold(old), fold(new)
        moved = {
            k: v for k, v in self._marks.items() if k == old_key or k.startswith(old_key + "/")
        }
        gone = [k for k in self._marks if k == new_key or k.startswith(new_key + "/")]
        if not moved and not gone:
            return False
        for key in (*gone, *moved):
            self._marks.pop(key, None)
        for _key, shown in moved.items():
            landed = new.strip("/") + shown[len(old.strip("/")) :]
            self._marks[fold(landed)] = landed
        return True

    # -- on disk --

    def _append(self, change: dict[str, object]) -> None:
        if self.path is None or self._broken:
            return
        try:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(change, ensure_ascii=False) + "\n")
            self._lines += 1
        except OSError as exc:
            self._broken = True
            print(f"botrbac fs: marks not saved for later runs: {exc}", file=sys.stderr)

    def _rewrite(self) -> None:
        if self.path is None or self._broken:
            return
        tmp = self.path.with_name(f".{self.path.name}.tmp")
        rows = [{"+": EVERYTHING}] if self.everything else [{"+": p} for p in self.paths()]
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.writelines(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
            os.replace(tmp, self.path)
            self._lines = len(rows)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(tmp)

    # -- what the filesystem asks --

    def __len__(self) -> int:
        return len(self._marks)

    def __bool__(self) -> bool:
        return self.everything or bool(self._marks)

    def paths(self) -> list[str]:
        return sorted(self._marks.values())

    def has(self, rel: str) -> bool:
        return self.everything or fold(rel) in self._marks

    def add(self, rel: str) -> bool:
        with self._lock:
            if not self._add(rel):
                return False
            self._append({"+": EVERYTHING if self.everything else rel.strip("/")})
            return True

    def remove(self, rel: str) -> None:
        with self._lock:
            if self._remove(rel):
                self._append({"-": rel.strip("/")})

    def rename(self, old: str, new: str) -> None:
        with self._lock:
            if self._marks and self._rename(old, new):
                self._append({">": [old.strip("/"), new.strip("/")]})

    def clear(self, rels: list[str] | None = None) -> int:
        """Forget these paths (and what is under them), or every mark. For the person, on
        their own computer: nothing in the sandbox calls it."""
        with self._lock:
            before = len(self._marks) + int(self.everything)
            if rels is None:
                self._marks.clear()
                self.everything = False
            else:
                for rel in rels:
                    key = fold(rel)
                    for found in [k for k in self._marks if k == key or k.startswith(key + "/")]:
                        del self._marks[found]
            self._rewrite()
            return before - len(self._marks) - int(self.everything)


def proxy_notifier(sock_path: str) -> Callable[[str], bool]:
    """Tell the network proxy a marked file is about to be read, and wait for its answer.

    The proxy answers only after it has stopped allowing other hosts and closed the
    connections open to them, so by the time this returns True nothing read afterwards can
    leave through one. False (no answer in time, no proxy) refuses the read."""

    def notify(rel: str) -> bool:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(NOTIFY_TIMEOUT)
                conn.connect(sock_path)
                conn.sendall(json.dumps({"marked": rel[:1000]}).encode() + b"\n")
                return conn.recv(1) == b"K"
        except OSError:
            return False

    return notify


def refuse_reads(_rel: str) -> bool:
    """`--network open`: nothing could narrow the network, so a marked file is not read."""
    return False


class Marks:
    """The run's state: has a marked file been read yet, and which files carry a mark.

    `notify` narrows the network before the first marked read returns; None when the sandbox
    has no network at all, so there is nothing to narrow."""

    def __init__(
        self,
        store: MarkStore | None = None,
        notify: Callable[[str], bool] | None = None,
    ) -> None:
        # Not `store or …`: a store with no marks yet is falsy, and must still be this one.
        self.store = store if store is not None else MarkStore(None)
        self._notify = notify
        self._lock = threading.Lock()
        self.run_marked = False
        self.first = ""

    def begin(self, rel: str) -> bool:
        """A marked file is about to be read. False: the network could not be narrowed, so
        the read must be refused."""
        with self._lock:
            if self.run_marked:
                return True
            if self._notify is not None and not self._notify(rel):
                return False
            self.run_marked, self.first = True, rel
            return True

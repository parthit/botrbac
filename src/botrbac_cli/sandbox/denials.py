"""What the sandbox refused lately, for the agent to read (sandbox VM prototype).

The filesystem answers a refused operation with an error number only: "No such file or
directory" or "Permission denied", which does not say a rule is behind it. So it also keeps the
last few refusals here, and writes them to a small file the agent can read but not change
(`/run/botrbac/denials` in the sandbox, owned by root, outside `/work` and not on the person's
disk). `botrbac vm why` prints it.

Only paths the agent itself named are listed: each row is the path of the operation it asked
for, never a name found by walking the disk. When the reason would name another path (a folder
move refused because of something inside), the caller passes a reason for the agent that
names only what it can already see. Rows do not depend on whether a hidden path exists, so the
list is no way to find out.
"""

import contextlib
import errno
import json
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

DEFAULT_PATH = "/run/botrbac/denials"
ENV = "BOTRBAC_DENIALS"
KEEP = 50
HEADER = (
    "# botrbac: the file operations the sandbox refused lately, newest last.\n"
    "# Paths are relative to /work. The rules are the person's; ask them to change one.\n"
)


def _clean(text: str) -> str:
    """One line, no control characters (a file name may hold a newline)."""
    return "".join(ch if ch.isprintable() else "?" for ch in text)


class Denials:
    """The last `keep` refusals, written to `path` at most every `interval` seconds."""

    def __init__(
        self,
        path: str | Path | None,
        *,
        keep: int = KEEP,
        interval: float = 0.2,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.path = Path(path) if path else None
        self.keep = keep
        self.interval = interval
        self._clock = clock
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._rows: OrderedDict[tuple[str, str, str, int], list[float]] = OrderedDict()
        self._last_write = float("-inf")
        self._timer: threading.Timer | None = None
        self._broken = False
        if self.path is not None:
            self.flush()

    def record(self, op: str, path: str, why: str, code: int) -> None:
        key = (op, path, why, code)
        with self._lock:
            row = self._rows.pop(key, None)
            now = time.time()
            self._rows[key] = [now, (row[1] + 1) if row else 1]
            while len(self._rows) > self.keep:
                self._rows.popitem(last=False)
            if self.path is None or self._broken:
                return
            wait = self.interval - (self._clock() - self._last_write)
            if wait > 0:
                if self._timer is None:
                    self._timer = threading.Timer(wait, self.flush)
                    self._timer.daemon = True
                    self._timer.start()
                return
        self.flush()

    def text(self) -> str:
        with self._lock:
            rows = list(self._rows.items())
        lines = [HEADER]
        for (op, path, why, code), (ts, count) in rows:
            when = time.strftime("%H:%M:%S", time.gmtime(ts))
            name = errno.errorcode.get(code, str(code))
            seen = f" (x{int(count)})" if count > 1 else ""
            quoted = json.dumps(_clean(path), ensure_ascii=False)
            lines.append(f"{when}Z  {name:<6}  {op:<10}  {quoted}: {_clean(why)}{seen}\n")
        return "".join(lines)

    def flush(self) -> None:
        with self._lock:
            self._timer = None
            self._last_write = self._clock()
            if self.path is None or self._broken:
                return
        tmp = self.path.with_name(f".{self.path.name}.tmp")
        with self._write_lock:
            try:
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(self.text())
                os.chmod(tmp, 0o644)
                os.replace(tmp, self.path)
            except OSError:
                # The agent's file operations never fail because this list cannot be written.
                self._broken = True
                with contextlib.suppress(OSError):
                    os.unlink(tmp)


def read(path: str | Path | None = None) -> str | None:
    """The denials file's text, or None if there is none (not inside the sandbox)."""
    target = Path(path or os.environ.get(ENV) or DEFAULT_PATH)
    try:
        return target.read_text(encoding="utf-8")
    except OSError:
        return None

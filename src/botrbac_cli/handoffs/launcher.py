"""How an agent in the sandbox talks to the other side of its handoff.

In there is no login and no way to the website. `botrbac handoff accept`, which started the
sandbox and waits outside it, shares one empty folder with it. `botrbac handoff message`,
`messages` and `return` in the sandbox write a request there as a file; the program outside reads
it, does it for this one handoff with the same checks as anywhere else (`talk.on_behalf`,
giveback.py), and writes the answer. The agent gets no key, no login and no other request, and
it ends with the sandbox.

The folder is the agent's to write, so nothing in it is trusted: only small ordinary files with a
name of the right form are read, links are not followed, and an answer never writes through one.
"""

import contextlib
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from itertools import islice
from pathlib import Path
from typing import Any

from .. import state
from .carry import Stopped

VARIABLE = "BOTRBAC_HANDOFF_TALK"
IN_SANDBOX = "/talk"
EVERY = 0.2
WAIT = 90
WAIT_RETURN = 600  # the folder is copied, checked and sent meanwhile
_ASK = re.compile(r"([0-9a-f]{32})\.ask\Z")
_MOST = 64 * 1024
_READ = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_WRITE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)

Do = Callable[[dict[str, Any]], dict[str, Any]]


def _write(folder: Path, name: str, what: dict[str, Any]) -> None:
    """Whole or not at all: it is there under its name only once it is complete."""
    draft = folder / f"{name}.new"
    with os.fdopen(os.open(draft, _WRITE, 0o644), "w", encoding="utf-8") as file:
        json.dump(what, file)
    os.replace(draft, folder / name)


# ---- outside the sandbox -----------------------------------------------------------------


def _read(path: Path) -> dict[str, Any]:
    with os.fdopen(os.open(path, _READ), "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError("not a file")
        raw = file.read(_MOST + 1)
    asked = json.loads(raw) if len(raw) <= _MOST else None
    if not isinstance(asked, dict):
        raise ValueError("not a request")
    return asked


def answer_all(folder: Path, do: Do) -> None:
    """Answer the requests that are there now, one after the other."""
    with os.scandir(folder) as found:
        names = [one.name for one in islice(found, 200)]
    for name in names:
        match = _ASK.match(name)
        if match is None:
            continue
        with contextlib.suppress(OSError, ValueError, RecursionError):
            try:
                asked = _read(folder / name)
            finally:
                (folder / name).unlink()
            _write(folder, f"{match[1]}.answer", do(asked))


@contextlib.contextmanager
def serving(do: Do) -> Iterator[Path]:
    """The folder to share, answered for as long as this lasts."""
    # The sandbox's user is another one than this, so the folder is open to all, inside one
    # that only this user can enter.
    outer = state.home_path() / "handoff-talk"
    outer.mkdir(exist_ok=True, mode=0o700)
    private = Path(tempfile.mkdtemp(prefix="run-", dir=outer))
    folder, ended = private / "talk", threading.Event()
    folder.mkdir()
    folder.chmod(0o777)

    def serve() -> None:
        while not ended.wait(EVERY):
            with contextlib.suppress(OSError):
                answer_all(folder, do)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield folder
    finally:
        ended.set()
        thread.join(5)
        shutil.rmtree(private, ignore_errors=True)


# ---- in the sandbox ----------------------------------------------------------------------


def outside() -> Path | None:
    """The shared folder, when this runs in a sandbox that was started for a handoff."""
    folder = os.environ.get(VARIABLE)
    return Path(folder) if folder else None


def ask(folder: Path, wait: float = WAIT, **asked: Any) -> dict[str, Any]:
    """Have the program outside do it. Stopped with its words when it refuses."""
    name = secrets.token_hex(16)
    try:
        _write(folder, f"{name}.ask", asked)
        end = time.monotonic() + wait
        while not (folder / f"{name}.answer").exists():
            if time.monotonic() > end:
                raise Stopped("The program that started this sandbox does not answer")
            time.sleep(EVERY)
        answer = _read(folder / f"{name}.answer")
        (folder / f"{name}.answer").unlink()
    except (OSError, ValueError):
        raise Stopped("The way out of this sandbox to the handoff does not work") from None
    if answer.get("ok") is not True:
        raise Stopped("\n".join(answer.get("lines") or ["it was refused"]))
    return answer
